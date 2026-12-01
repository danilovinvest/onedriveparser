import asyncio
import base64
import hashlib
import hmac
import io
import json
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import httpx
import pytest
import respx
from starlette.testclient import TestClient

from onedrive_mcp.config import ConfigError
from onedrive_mcp.graph import (
    GRAPH_BASE,
    UPLOAD_CHUNK_BYTES,
    DriveItem,
    GraphClient,
    GraphError,
    _retry_delay,
)
from onedrive_mcp.photo_body import Payload, Stalled, spool
from onedrive_mcp.photo_checks import (
    JWT_SECRET_ENV,
    AccessDenied,
    PhotoError,
    TooLarge,
    caller_id,
    candidate_paths,
    check_content,
    client_label,
    extension_of,
    is_video,
    load_allowed_users,
    load_jwt_secret,
    parse_taken_at,
)
from onedrive_mcp.photos import MAX_PHOTO_BYTES, HashPending, build_app, store_photo

UPLOAD_URL = "https://up.example.1drv.com/up/session123"
SHOT = datetime(2026, 11, 12, 14, 32, 5)
NOW = datetime(2026, 11, 12, 18, 0, 0)
USER = "0b6f3c2e-6b1a-4d4e-9f00-1a2b3c4d5e6f"
JPEG = b"\xff\xd8\xff\xe1" + b"photo"
MP4 = b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00" + b"video"
MOV = b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00" + b"video"
DAY = "Images/Visites/2026-11-12"
CLIENT_DAY = "Images/Visites/2026-11-12 \u2013 Mme Dupont"


SECRET = b"test-secret-of-the-photo-service"
CLOCK = time.time()  # tokens are valid for an hour around it


def _part(obj: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")


def signed(
    claims: dict[str, object],
    secret: bytes = SECRET,
    header: dict[str, object] | None = None,
    digest: str = "sha256",
) -> str:
    head = _part(header if header is not None else {"alg": "HS256", "typ": "JWT"})
    body = f"{head}.{_part(claims)}"
    sig = hmac.new(secret, body.encode(), digest).digest()
    return f"{body}.{base64.urlsafe_b64encode(sig).decode().rstrip('=')}"


def bearer(claims: dict[str, object], **kwargs: object) -> str:
    """A token the CRM would issue: issuer, iat/nbf/exp around CLOCK, then `claims`."""
    base = {"iss": "crm-api", "iat": CLOCK - 10, "nbf": CLOCK - 10, "exp": CLOCK + 3600}
    return "Bearer " + signed({**base, **claims}, **kwargs)  # type: ignore[arg-type]


def make_client() -> GraphClient:
    return GraphClient(lambda: "tok", httpx.AsyncClient(follow_redirects=True))


def item(name: str, data: bytes, folder: bool = False) -> DriveItem:
    raw: dict[str, object] = {"id": "ABC!1", "name": name, "size": len(data), "webUrl": f"https://od/{name}"}
    raw["folder" if folder else "file"] = {} if folder else {
        "hashes": {"sha1Hash": hashlib.sha1(data).hexdigest().upper()}
    }
    return DriveItem.from_graph(raw)


# --- checks -----------------------------------------------------------------


def test_caller_id_requires_listed_unscoped_account() -> None:
    allowed = frozenset({USER})
    assert caller_id(bearer({"sub": USER.upper()}), allowed, SECRET, CLOCK) == USER
    for header in [
        bearer({"sub": USER, "scp": "telegram-webapp"}),
        bearer({"sub": "11111111-1111-1111-1111-111111111111"}),
        bearer({"no": "sub"}),
        "Bearer not-a-jwt",
        "Basic abc",
        "",
    ]:
        with pytest.raises(AccessDenied):
            caller_id(header, allowed, SECRET, CLOCK)


def test_caller_id_accepts_photo_upload_scope() -> None:
    allowed = frozenset({USER})
    assert caller_id(bearer({"sub": USER.upper(), "scp": "photo-upload"}), allowed, SECRET, CLOCK) == USER


def test_caller_id_photo_upload_scope_still_needs_listed_account() -> None:
    other = "11111111-1111-1111-1111-111111111111"
    with pytest.raises(AccessDenied, match="not allowed"):
        caller_id(bearer({"sub": other, "scp": "photo-upload"}), frozenset({USER}), SECRET, CLOCK)


@pytest.mark.parametrize("scope", ["telegram-webapp", "unknown", "photo-upload-x", "Photo-Upload", ["photo-upload"]])
def test_caller_id_refuses_other_scopes(scope: object) -> None:
    with pytest.raises(AccessDenied, match="Restricted token"):
        caller_id(bearer({"sub": USER, "scp": scope}), frozenset({USER}), SECRET, CLOCK)


def _denied(header: str) -> None:
    with pytest.raises(AccessDenied):
        caller_id(header, frozenset({USER}), SECRET, CLOCK)


def test_caller_id_accepts_a_valid_signed_token() -> None:
    assert caller_id(bearer({"sub": USER}), frozenset({USER}), SECRET, CLOCK) == USER


def test_caller_id_refuses_a_bad_signature() -> None:
    _denied(bearer({"sub": USER}, secret=b"another-secret"))
    valid = bearer({"sub": USER})
    _denied(valid[:-2] + ("AA" if not valid.endswith("AA") else "BB"))


def test_caller_id_refuses_alg_none_and_other_algorithms() -> None:
    _denied(bearer({"sub": USER}, header={"alg": "none", "typ": "JWT"}) .rsplit(".", 1)[0] + ".")
    _denied(bearer({"sub": USER}, header={"alg": "none"}))
    _denied(bearer({"sub": USER}, header={"alg": "HS512", "typ": "JWT"}, digest="sha512"))
    _denied(bearer({"sub": USER}, header={"alg": "HS384", "typ": "JWT"}, digest="sha384"))
    _denied(bearer({"sub": USER}, header={"alg": "RS256", "typ": "JWT"}))
    _denied(bearer({"sub": USER}, header={"typ": "JWT"}))


@pytest.mark.parametrize("issuer", ["someone-else", "", None])
def test_caller_id_refuses_a_wrong_issuer(issuer: object) -> None:
    _denied(bearer({"sub": USER, "iss": issuer}))


def test_caller_id_refuses_a_missing_issuer() -> None:
    claims = {"sub": USER, "nbf": CLOCK - 10, "exp": CLOCK + 3600}
    _denied("Bearer " + signed(claims))


def test_caller_id_refuses_an_expired_token_beyond_the_leeway() -> None:
    _denied(bearer({"sub": USER, "exp": CLOCK - 31}))
    assert caller_id(bearer({"sub": USER, "exp": CLOCK - 5}), frozenset({USER}), SECRET, CLOCK) == USER


def test_caller_id_refuses_a_token_without_expiry() -> None:
    claims = {"iss": "crm-api", "sub": USER, "nbf": CLOCK - 10}
    _denied("Bearer " + signed(claims))


def test_caller_id_refuses_a_token_not_valid_yet_beyond_the_leeway() -> None:
    _denied(bearer({"sub": USER, "nbf": CLOCK + 31}))
    assert caller_id(bearer({"sub": USER, "nbf": CLOCK + 5}), frozenset({USER}), SECRET, CLOCK) == USER


@pytest.mark.parametrize("subject", [None, "", 42])
def test_caller_id_refuses_a_missing_subject(subject: object) -> None:
    claims = {"iss": "crm-api", "nbf": CLOCK - 10, "exp": CLOCK + 3600}
    _denied("Bearer " + signed(claims if subject is None else {**claims, "sub": subject}))


def test_load_jwt_secret_fails_closed() -> None:
    assert load_jwt_secret({JWT_SECRET_ENV: "s3cret"}) == b"s3cret"
    for env in ({}, {JWT_SECRET_ENV: ""}, {JWT_SECRET_ENV: "   "}):
        with pytest.raises(ConfigError, match=JWT_SECRET_ENV):
            load_jwt_secret(env)


def test_load_allowed_users() -> None:
    assert load_allowed_users({}) == frozenset()
    assert load_allowed_users({"ONEDRIVE_PHOTOS_ALLOWED_USERS": f" {USER.upper()} ,"}) == {USER}
    with pytest.raises(ConfigError):
        load_allowed_users({"ONEDRIVE_PHOTOS_ALLOWED_USERS": "menzo@icloud.com"})


def test_parse_taken_at() -> None:
    assert parse_taken_at("2026-11-12T14:32:05", NOW) == SHOT
    for bad in [
        "",
        "2026-11-12 14:32:05",
        "2026-11-12T14:32:05Z",
        "2026-11-12T14:32:05\n",
        "2026-13-40T14:32:05",
        "1999-12-31T23:59:59",
        "2026-11-14T10:00:00",
    ]:
        with pytest.raises(PhotoError):
            parse_taken_at(bad, NOW)


def test_extension_of() -> None:
    assert extension_of("IMG_1234.JPEG") == "jpg"
    assert extension_of("a.heic") == "heic"
    assert extension_of("IMG_0042.MOV") == "mov"
    assert extension_of("VID_20261112_143205.mp4") == "mp4"
    assert is_video("mov") and is_video("mp4") and not is_video("heic")
    for bad in ["noext", "x.exe", "photo.jpg.sh", "clip.avi", "clip.mkv"]:
        with pytest.raises(PhotoError):
            extension_of(bad)


def test_check_content_matches_extension() -> None:
    check_content(JPEG, "jpg")
    check_content(b"\x00\x00\x00\x18ftypheic", "heic")
    check_content(b"\x00\x00\x00\x18ftypmif1", "heic")
    check_content(b"RIFF\x00\x00\x00\x00WEBPVP8 ", "webp")
    check_content(MP4, "mp4")
    check_content(MOV, "mov")
    check_content(MP4, "mov")  # a phone may name an MP4 .mov: both are ISO media
    for data, ext in [
        (b"<svg/>", "jpg"),
        (JPEG, "png"),
        (b"", "jpg"),
        (JPEG, "mp4"),  # a photo renamed .mp4
        (b"\x00\x00\x00\x18ftypheic", "mp4"),  # a HEIC still renamed .mp4
        (b"", "mov"),
    ]:
        with pytest.raises(PhotoError):
            check_content(data, ext)


def test_candidate_paths_by_day_then_numbered() -> None:
    paths = candidate_paths("/Images/Visites/", SHOT, "jpg")
    assert paths[0] == f"{DAY}/2026-11-12_14-32-05.jpg"
    assert paths[1] == f"{DAY}/2026-11-12_14-32-05_2.jpg"


def test_candidate_paths_with_client() -> None:
    paths = candidate_paths("Images/Visites", SHOT, "jpg", "Mme Dupont")
    assert paths[0] == f"{CLIENT_DAY}/2026-11-12_14-32-05.jpg"
    assert candidate_paths("Images/Visites", SHOT, "jpg", None)[0].startswith(f"{DAY}/")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Mme Dupont", "Mme Dupont"),
        ("  SCI   Les\tPins \n", "SCI Les Pins"),
        ('A/B\\C:D*E?F"G<H>I|J', "ABCDEFGHIJ"),
        ("Copro\x00\x1f\x7f\u200b Azur", "Copro Azur"),
        ("..Villa. ", "Villa"),
        ("Résidence Côte d\u2019Azur", "Résidence Côte d\u2019Azur"),
        ("", None),
        ("   ", None),
        ("/:*?. .", None),
    ],
)
def test_client_label_sanitises(raw: str, expected: str | None) -> None:
    assert client_label(raw) == expected


def test_client_label_caps_length_without_trailing_dot_or_space() -> None:
    assert client_label("x" * 200) == "x" * 80
    label = client_label("a" * 79 + " b")
    assert label == "a" * 79


# --- store_photo --------------------------------------------------------------


class FakeDrive:
    """In-memory stand-in for GraphClient, keyed by drive path."""

    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.files = dict(files or {})
        self.folders: list[str] = []
        self.large: list[str] = []
        self.conflicts: set[str] = set()
        self.downloads = 0
        self.hashed = True

    async def ensure_folder(self, path: str) -> None:
        self.folders.append(path)

    async def find(self, path: str) -> DriveItem | None:
        data = self.files.get(path)
        if data is None:
            return None
        found = item(path.rsplit("/", 1)[-1], data)
        return found if self.hashed else replace(found, sha1=None)

    async def upload(self, path: str, data: bytes) -> DriveItem:
        if path in self.conflicts:
            raise GraphError(409, "nameAlreadyExists")
        self.files[path] = data
        return item(path.rsplit("/", 1)[-1], data)

    async def upload_large(self, path: str, source: io.BufferedIOBase, size: int) -> DriveItem:
        self.large.append(path)
        return await self.upload(path, source.read(size))

    async def content_sha1(self, item: DriveItem, max_bytes: int) -> str:
        self.downloads += 1
        data = next(d for p, d in self.files.items() if p.endswith("/" + item.name))
        return hashlib.sha1(data).hexdigest()


@pytest.mark.anyio
async def test_store_photo_first_free_name_and_retry_is_duplicate() -> None:
    drive = FakeDrive({f"{DAY}/2026-11-12_14-32-05.jpg": b"other"})
    stored = await store_photo(drive, "Images/Visites", Payload.of(JPEG), SHOT, "jpg")
    assert stored.path == f"{DAY}/2026-11-12_14-32-05_2.jpg"
    assert not stored.duplicate
    assert drive.folders == [DAY]
    again = await store_photo(drive, "Images/Visites", Payload.of(JPEG), SHOT, "jpg")
    assert again.duplicate and again.path == stored.path


@pytest.mark.anyio
async def test_store_photo_in_client_folder() -> None:
    drive = FakeDrive()
    stored = await store_photo(drive, "Images/Visites", Payload.of(JPEG), SHOT, "jpg", "Mme Dupont")
    assert stored.path == f"{CLIENT_DAY}/2026-11-12_14-32-05.jpg"
    assert drive.folders == [CLIENT_DAY]


@pytest.mark.anyio
async def test_same_size_different_content_is_not_a_duplicate() -> None:
    lookalike = b"\xff\xd8\xff\xe1" + b"PHOTO"  # same length as JPEG
    drive = FakeDrive({f"{DAY}/2026-11-12_14-32-05.jpg": lookalike})
    stored = await store_photo(drive, "Images/Visites", Payload.of(JPEG), SHOT, "jpg")
    assert not stored.duplicate and stored.path.endswith("_2.jpg")


@pytest.mark.anyio
async def test_hash_not_computed_yet_falls_back_to_bytes() -> None:
    drive = FakeDrive({f"{DAY}/2026-11-12_14-32-05.jpg": JPEG})
    drive.hashed = False  # just uploaded: OneDrive has no hash yet
    stored = await store_photo(drive, "Images/Visites", Payload.of(JPEG), SHOT, "jpg")
    assert stored.duplicate and drive.downloads == 1
    lookalike = b"\xff\xd8\xff\xe1" + b"PHOTO"
    other = await store_photo(drive, "Images/Visites", Payload.of(lookalike), SHOT, "jpg")
    assert not other.duplicate and other.path.endswith("_2.jpg")


@pytest.mark.anyio
async def test_conflict_during_upload_moves_to_next_name() -> None:
    drive = FakeDrive()
    drive.conflicts.add(f"{DAY}/2026-11-12_14-32-05.jpg")
    stored = await store_photo(drive, "Images/Visites", Payload.of(JPEG), SHOT, "jpg")
    assert stored.path.endswith("_2.jpg")


@pytest.mark.anyio
async def test_store_video_beside_the_photos_of_the_same_second() -> None:
    drive = FakeDrive({f"{DAY}/2026-11-12_14-32-05.jpg": JPEG})
    stored = await store_photo(drive, "Images/Visites", Payload.of(MOV), SHOT, "mov")
    assert stored.path == f"{DAY}/2026-11-12_14-32-05.mov" and not stored.duplicate
    again = await store_photo(drive, "Images/Visites", Payload.of(MOV), SHOT, "mov")
    assert again.duplicate and again.path == stored.path


@pytest.mark.anyio
async def test_store_photo_uses_upload_session_above_4mb() -> None:
    drive = FakeDrive()
    await store_photo(drive, "Images/Visites", Payload.of(JPEG + b"x" * (5 * 1024 * 1024)), SHOT, "jpg")
    assert drive.large == [f"{DAY}/2026-11-12_14-32-05.jpg"]


# --- graph additions ----------------------------------------------------------


@pytest.mark.anyio
@respx.mock
async def test_upload_large_sends_ranges_without_token() -> None:
    create = respx.post(f"{GRAPH_BASE}/me/drive/root:/V/a.jpg:/createUploadSession").mock(
        return_value=httpx.Response(200, json={"uploadUrl": UPLOAD_URL})
    )
    total = UPLOAD_CHUNK_BYTES + 10
    put = respx.put(UPLOAD_URL).mock(
        side_effect=[
            httpx.Response(202, json={"nextExpectedRanges": [f"{UPLOAD_CHUNK_BYTES}-"]}),
            httpx.Response(201, json={"id": "ABC!9", "name": "a.jpg", "size": total, "file": {}}),
        ]
    )
    result = await make_client().upload_large("V/a.jpg", io.BytesIO(b"y" * total), total)
    assert result.id == "ABC!9"
    assert json.loads(create.calls[0].request.content) == {
        "item": {"@microsoft.graph.conflictBehavior": "fail"}
    }
    first, last = (c.request for c in put.calls)
    assert first.headers["Content-Range"] == f"bytes 0-{UPLOAD_CHUNK_BYTES - 1}/{total}"
    assert last.headers["Content-Range"] == f"bytes {UPLOAD_CHUNK_BYTES}-{total - 1}/{total}"
    assert "Authorization" not in first.headers and "Authorization" not in last.headers


@pytest.mark.anyio
@respx.mock
async def test_upload_large_surfaces_conflict() -> None:
    respx.post(f"{GRAPH_BASE}/me/drive/root:/a.jpg:/createUploadSession").mock(
        return_value=httpx.Response(200, json={"uploadUrl": UPLOAD_URL})
    )
    respx.put(UPLOAD_URL).mock(
        return_value=httpx.Response(409, json={"error": {"message": "nameAlreadyExists"}})
    )
    with pytest.raises(GraphError, match="409"):
        await make_client().upload_large("a.jpg", io.BytesIO(b"z"), 1)


@pytest.mark.anyio
@respx.mock
async def test_ensure_folder_creates_only_missing_levels() -> None:
    respx.get(f"{GRAPH_BASE}/me/drive/root:/Images:").mock(
        return_value=httpx.Response(200, json={"id": "A!1", "name": "Images", "folder": {}})
    )
    respx.get(f"{GRAPH_BASE}/me/drive/root:/Images/Visites:").mock(
        return_value=httpx.Response(404, json={"error": {"message": "not found"}})
    )
    created = respx.post(f"{GRAPH_BASE}/me/drive/root:/Images:/children").mock(
        return_value=httpx.Response(201, json={"id": "A!2", "name": "Visites", "folder": {}})
    )
    await make_client().ensure_folder("Images/Visites")
    assert json.loads(created.calls[0].request.content)["name"] == "Visites"


@pytest.mark.anyio
@respx.mock
async def test_ensure_folder_refuses_a_file_in_the_way() -> None:
    respx.get(f"{GRAPH_BASE}/me/drive/root:/Images:").mock(
        return_value=httpx.Response(200, json={"id": "A!1", "name": "Images", "file": {}})
    )
    with pytest.raises(ValueError, match="not a folder"):
        await make_client().ensure_folder("Images/Visites")


@pytest.mark.anyio
@respx.mock
async def test_upload_large_sends_a_fragment_again_after_an_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("onedrive_mcp.graph._retry_delay", lambda _after, _attempt: 0.0)
    respx.post(f"{GRAPH_BASE}/me/drive/root:/a.mov:/createUploadSession").mock(
        return_value=httpx.Response(200, json={"uploadUrl": UPLOAD_URL})
    )
    put = respx.put(UPLOAD_URL).mock(
        side_effect=[
            httpx.Response(503, json={"error": {"message": "busy"}}),
            httpx.ConnectError("reset"),
            httpx.Response(201, json={"id": "ABC!9", "name": "a.mov", "size": 3, "file": {}}),
        ]
    )
    result = await make_client().upload_large("a.mov", io.BytesIO(b"abc"), 3)
    assert result.id == "ABC!9" and put.call_count == 3
    assert {c.request.headers["Content-Range"] for c in put.calls} == {"bytes 0-2/3"}


@pytest.mark.anyio
@respx.mock
async def test_upload_large_gives_up_after_three_tries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("onedrive_mcp.graph._retry_delay", lambda _after, _attempt: 0.0)
    respx.post(f"{GRAPH_BASE}/me/drive/root:/a.mov:/createUploadSession").mock(
        return_value=httpx.Response(200, json={"uploadUrl": UPLOAD_URL})
    )
    put = respx.put(UPLOAD_URL).mock(return_value=httpx.Response(429, json={}))
    with pytest.raises(GraphError, match="429"):
        await make_client().upload_large("a.mov", io.BytesIO(b"abc"), 3)
    assert put.call_count == 3


def test_retry_delay_follows_retry_after_within_bounds() -> None:
    assert _retry_delay("5", 1) == 5.0
    assert _retry_delay("3600", 1) == 30.0
    assert _retry_delay(None, 1) == 2.0 and _retry_delay("soon", 2) == 4.0


@pytest.mark.anyio
@respx.mock
async def test_upload_large_refuses_a_short_source() -> None:
    respx.post(f"{GRAPH_BASE}/me/drive/root:/a.mov:/createUploadSession").mock(
        return_value=httpx.Response(200, json={"uploadUrl": UPLOAD_URL})
    )
    put = respx.put(UPLOAD_URL).mock(return_value=httpx.Response(202, json={}))
    with pytest.raises(ValueError, match="ended"):
        await make_client().upload_large("a.mov", io.BytesIO(b"z" * 10), UPLOAD_CHUNK_BYTES + 10)
    assert put.call_count == 0


@pytest.mark.anyio
@respx.mock
async def test_content_sha1_streams_the_file() -> None:
    data = b"v" * 300_000
    respx.get(f"{GRAPH_BASE}/me/drive/items/ABC!1/content").mock(
        return_value=httpx.Response(200, content=data)
    )
    found = item("a.mov", data)
    assert await make_client().content_sha1(found, len(data)) == hashlib.sha1(data).hexdigest()
    with pytest.raises(ValueError, match="limit"):
        await make_client().content_sha1(found, len(data) - 1)


def test_drive_item_reads_sha1() -> None:
    raw = {"id": "A!1", "name": "a.jpg", "file": {"hashes": {"sha1Hash": "AB12"}}}
    assert DriveItem.from_graph(raw).sha1 == "AB12"
    assert DriveItem.from_graph({"id": "A!2", "name": "b", "file": {}}).sha1 is None


# --- body spool -----------------------------------------------------------------


async def _chunks(*parts: bytes) -> AsyncIterator[bytes]:
    for part in parts:
        yield part


@pytest.mark.anyio
async def test_spool_hashes_and_keeps_the_head(tmp_path: Path) -> None:
    big = b"a" * (9 * 1024 * 1024)  # above SPOOL_IN_MEMORY: rolls over to disk
    with await spool(_chunks(MP4, big), None, 20 * 1024 * 1024, str(tmp_path)) as body:
        assert body.size == len(MP4) + len(big)
        assert body.sha1 == hashlib.sha1(MP4 + big).hexdigest()
        assert body.head == MP4[:16]
        assert b"".join(body.chunks()) == MP4 + big
        assert body.read_all() == MP4 + big  # rewinds each time


@pytest.mark.anyio
async def test_spool_gives_up_on_a_silent_sender() -> None:
    async def silent() -> AsyncIterator[bytes]:
        yield MP4
        await asyncio.sleep(10)
        yield b"never"

    with pytest.raises(Stalled):
        await spool(silent(), None, 1000, None, idle=0.05)


@pytest.mark.anyio
async def test_spool_checks_the_head_before_reading_the_rest() -> None:
    read: list[bytes] = []

    async def body() -> AsyncIterator[bytes]:
        for part in (JPEG + b"x" * 20, b"rest" * 10):
            read.append(part)
            yield part

    def refuse(head: bytes) -> None:
        check_content(head, "mp4")

    with pytest.raises(PhotoError):
        await spool(body(), None, 10_000, None, check_head=refuse)
    assert len(read) == 1  # stopped on the first fragment
    with pytest.raises(PhotoError):  # a body shorter than the head is still checked
        await spool(_chunks(b"\xff"), None, 10, None, check_head=refuse)


@pytest.mark.anyio
async def test_unhashed_video_of_the_same_size_is_not_downloaded() -> None:
    video = MOV + b"v" * MAX_PHOTO_BYTES  # above the photo limit
    drive = FakeDrive({f"{DAY}/2026-11-12_14-32-05.mov": video})
    drive.hashed = False
    with pytest.raises(HashPending):
        await store_photo(drive, "Images/Visites", Payload.of(video), SHOT, "mov")
    assert drive.downloads == 0


@pytest.mark.anyio
async def test_spool_refuses_above_the_limit() -> None:
    with pytest.raises(TooLarge):
        await spool(_chunks(b"x" * 10), 11, 10, None)  # declared length
    with pytest.raises(TooLarge):
        await spool(_chunks(b"x" * 6, b"x" * 6), None, 10, None)  # actual bytes


# --- endpoint -----------------------------------------------------------------


def app_client(drive: FakeDrive, spool_dir: str | None = None) -> TestClient:
    return TestClient(build_app(drive, "Images/Visites", frozenset({USER}), SECRET, spool_dir))


def post(client: TestClient, body: bytes, **headers: str) -> httpx.Response:
    base = {
        "Authorization": bearer({"sub": USER}),
        "X-Taken-At": "2026-11-12T14:32:05",
        "X-File-Name": "IMG%201.jpg",
    }
    return client.post("/photos/upload", content=body, headers={**base, **headers})


def test_endpoint_files_photo_then_reports_retry() -> None:
    client = app_client(FakeDrive())
    first = post(client, JPEG)
    assert first.status_code == 201
    assert first.json()["name"] == "2026-11-12_14-32-05.jpg"
    retry = post(client, JPEG)
    assert retry.status_code == 200 and retry.json()["duplicate"] is True


def test_endpoint_refuses_unlisted_and_scoped_tokens() -> None:
    client = app_client(FakeDrive())
    scoped = bearer({"sub": USER, "scp": "telegram-webapp"})
    assert post(client, JPEG, Authorization=scoped).status_code == 403
    assert post(client, JPEG, Authorization="").status_code == 403


def test_endpoint_refuses_two_authorization_headers() -> None:
    drive = FakeDrive()
    client = app_client(drive)
    forged = bearer({"sub": USER}, secret=b"forged")
    headers = [
        ("Authorization", bearer({"sub": USER})),
        ("Authorization", forged),
        ("X-Taken-At", "2026-11-12T14:32:05"),
        ("X-File-Name", "a.jpg"),
    ]
    assert client.post("/photos/upload", content=JPEG, headers=headers).status_code == 403
    assert client.post("/photos/upload", content=JPEG, headers=headers[::-1]).status_code == 403
    assert post(client, JPEG, Authorization=forged).status_code == 403


def test_endpoint_rejects_bad_requests() -> None:
    client = app_client(FakeDrive())
    assert post(client, JPEG, **{"X-Taken-At": "hier"}).status_code == 400
    assert post(client, JPEG, **{"X-File-Name": "run.sh"}).status_code == 400
    assert post(client, b"<html>", **{"X-File-Name": "a.jpg"}).status_code == 400
    assert post(client, b"").status_code == 400
    assert client.get("/photos/upload").status_code == 405


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (GraphError(503, "down"), 503),
        (GraphError(429, "slow down"), 503),
        (GraphError(400, "bad name"), 422),
        (ValueError("x is not a folder"), 422),
        (httpx.ConnectError("no route"), 503),
    ],
)
def test_endpoint_maps_failures(error: Exception, status: int) -> None:
    class Broken(FakeDrive):
        async def ensure_folder(self, path: str) -> None:
            raise error

    response = post(app_client(Broken()), JPEG)
    assert response.status_code == status
    assert "down" not in response.text and "folder" not in response.text


def test_endpoint_files_under_client_folder() -> None:
    drive = FakeDrive()
    client = app_client(drive)
    response = post(client, JPEG, **{"X-Client": "Mme%20Dupont%20%2F%20SCI"})
    assert response.status_code == 201
    assert response.json()["path"] == "Images/Visites/2026-11-12 \u2013 Mme Dupont SCI/2026-11-12_14-32-05.jpg"
    unnamed = post(client, b"\xff\xd8\xff\xe1other", **{"X-Client": "%20%3A%20"})
    assert unnamed.json()["path"].startswith(f"{DAY}/")


def test_endpoint_files_video(tmp_path: Path) -> None:
    drive = FakeDrive()
    client = app_client(drive, str(tmp_path))
    video = MP4 + b"f" * (5 * 1024 * 1024)  # through an upload session
    response = post(client, video, **{"X-File-Name": "VID_20261112_143205.mp4"})
    assert response.status_code == 201
    assert response.json()["name"] == "2026-11-12_14-32-05.mp4"
    assert drive.files[f"{DAY}/2026-11-12_14-32-05.mp4"] == video
    assert drive.large == [f"{DAY}/2026-11-12_14-32-05.mp4"]


def test_endpoint_size_limit_depends_on_kind() -> None:
    client = app_client(FakeDrive())
    over_photo = JPEG + b"x" * MAX_PHOTO_BYTES
    refused = post(client, over_photo)
    assert refused.status_code == 413 and refused.json()["error"] == "Photo above 40 MB"
    accepted = post(client, MP4 + b"x" * MAX_PHOTO_BYTES, **{"X-File-Name": "a.mp4"})
    assert accepted.status_code == 201
    huge = post(client, b"", **{"X-File-Name": "a.mov", "Content-Length": str(600 * 1024 * 1024)})
    assert huge.status_code == 413 and huge.json()["error"] == "Video above 500 MB"


def test_endpoint_refuses_a_photo_named_as_a_video() -> None:
    response = post(app_client(FakeDrive()), JPEG, **{"X-File-Name": "a.mp4"})
    assert response.status_code == 400


def test_run_refuses_to_start_without_the_jwt_secret() -> None:
    from onedrive_mcp.photos import run

    with pytest.raises(ConfigError, match=JWT_SECRET_ENV):
        run({"ONEDRIVE_PHOTOS_ALLOWED_USERS": USER})
