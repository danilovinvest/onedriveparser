"""HTTP endpoint receiving site-visit photos and videos and filing them on OneDrive.

The visit app (rdv.omptinfrastructure.online) posts each original file here.
Files land in `<root>/<date>/<date>_<HH-MM-SS>.<ext>`, named after the moment
the photo was taken or the video started, so a report writer can line them up
with the Plaud recording of the visit. With an `X-Client` header (URI-encoded client name),
the day folder becomes `<date> – <client>`.

Access: the service verifies the CRM's bearer token itself (HS256 signature
with CRM_JWT_SECRET, issuer, exp/nbf), whatever Caddy did before; it refuses a
request carrying several Authorization headers. `caller_id` then refuses
restricted-scope tokens and accounts missing from ONEDRIVE_PHOTOS_ALLOWED_USERS.

Status codes, read by the app: 201 filed, 200 already there (retried upload),
400/413/422 this file can never be filed, 403 account refused, 503 try later.
Bodies are spooled to ONEDRIVE_PHOTOS_SPOOL (see photo_body), never held whole.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import IO, Protocol
from urllib.parse import unquote

import httpx
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from onedrive_mcp.config import ConfigError
from onedrive_mcp.graph import MAX_UPLOAD_BYTES, DriveItem, GraphClient, GraphError
from onedrive_mcp.photo_body import Payload, Stalled, spool
from onedrive_mcp.photo_checks import (
    MAX_SAME_SECOND,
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

ROOT_ENV = "ONEDRIVE_PHOTOS_ROOT"
HOST_ENV = "ONEDRIVE_PHOTOS_HOST"
PORT_ENV = "ONEDRIVE_PHOTOS_PORT"
SPOOL_ENV = "ONEDRIVE_PHOTOS_SPOOL"
DEFAULT_ROOT = "Images/Visites"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000
MAX_PHOTO_BYTES = 40 * 1024 * 1024
# About eight minutes of 1080p from a phone.
MAX_VIDEO_BYTES = 500 * 1024 * 1024
# Files received or uploaded at once, each spooled to disk up to its limit:
# at most 4 × 500 MB on the spool volume.
MAX_PARALLEL_BODIES = 4

log = logging.getLogger(__name__)


class PhotoDrive(Protocol):
    """The part of GraphClient this module needs."""

    async def ensure_folder(self, path: str) -> None: ...
    async def find(self, path: str) -> DriveItem | None: ...
    async def upload(self, path: str, data: bytes) -> DriveItem: ...
    async def upload_large(self, path: str, source: IO[bytes], size: int) -> DriveItem: ...
    async def content_sha1(self, item: DriveItem, max_bytes: int) -> str: ...


class HashPending(Exception):
    """A large file of the same size is there, and OneDrive has not hashed it yet."""


@dataclass(frozen=True)
class StoredPhoto:
    name: str
    path: str
    web_url: str | None
    # True when the very same file was already there (a retried upload).
    duplicate: bool


async def _same_file(client: PhotoDrive, existing: DriveItem, body: Payload) -> bool:
    """Same content, proven by hash. OneDrive computes hashes a few moments
    after an upload: until then, hash a photo's bytes here. A video is not
    downloaded again under the drive lock: the sender is told to come back."""
    if existing.size != body.size:
        return False
    if existing.sha1 is None and body.size > MAX_PHOTO_BYTES:
        raise HashPending()
    sha1 = existing.sha1 or await client.content_sha1(existing, MAX_PHOTO_BYTES)
    return sha1.lower() == body.sha1


async def _put(client: PhotoDrive, path: str, body: Payload) -> DriveItem:
    if body.size <= MAX_UPLOAD_BYTES:
        return await client.upload(path, body.read_all())
    return await client.upload_large(path, body.stream(), body.size)


async def store_photo(
    client: PhotoDrive,
    root: str,
    body: Payload,
    taken_at: datetime,
    ext: str,
    customer: str | None = None,
) -> StoredPhoto:
    """Upload `body` (a photo or a video) under the first free name. The same
    content already at a candidate name is this very file uploaded before
    (client retry). `customer` is a `client_label` result, or None for the
    plain day folder."""
    paths = candidate_paths(root, taken_at, ext, customer)
    await client.ensure_folder(paths[0].rsplit("/", 1)[0])
    for path in paths:
        existing = await client.find(path)
        if existing is not None:
            if await _same_file(client, existing, body):
                return StoredPhoto(existing.name, path, existing.web_url, duplicate=True)
            continue
        try:
            item = await _put(client, path, body)
        except GraphError as exc:
            if exc.status == 409:  # taken between find and upload: next name
                continue
            raise
        return StoredPhoto(item.name, path, item.web_url, duplicate=False)
    raise PhotoError(f"More than {MAX_SAME_SECOND} different files taken in the same second")


def size_limit(ext: str) -> int:
    return MAX_VIDEO_BYTES if is_video(ext) else MAX_PHOTO_BYTES


async def read_body(request: Request, ext: str, spool_dir: str | None) -> Payload:
    """The body of a photo or video of type `ext`, within its size limit."""
    declared = request.headers.get("content-length", "")
    limit = size_limit(ext)
    try:
        return await spool(
            request.stream(),
            int(declared) if declared.isdigit() else None,
            limit,
            spool_dir,
            check_head=lambda head: check_content(head, ext),
        )
    except TooLarge as exc:
        noun = "Video" if is_video(ext) else "Photo"
        raise TooLarge(f"{noun} above {limit // (1024 * 1024)} MB") from exc


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _graph_status(exc: GraphError) -> int:
    """Throttling, expired OneDrive sign-in and outages pass; the rest is this file."""
    transient = exc.status in (0, 401, 429) or exc.status >= 500
    return 503 if transient else 422


@dataclass(frozen=True)
class UploadRequest:
    user: str
    taken_at: datetime
    ext: str
    customer: str | None


def parse_request(request: Request, allowed: frozenset[str], secret: bytes) -> UploadRequest:
    credentials = request.headers.getlist("authorization")
    if len(credentials) > 1:
        raise AccessDenied("Several Authorization headers")
    user = caller_id(credentials[0] if credentials else "", allowed, secret)
    taken_at = parse_taken_at(request.headers.get("x-taken-at", ""), datetime.now())
    ext = extension_of(unquote(request.headers.get("x-file-name", "")))
    customer = client_label(unquote(request.headers.get("x-client", "")))
    return UploadRequest(user, taken_at, ext, customer)


def build_app(
    client: PhotoDrive, root: str, allowed: frozenset[str], secret: bytes, spool_dir: str | None = None
) -> Starlette:
    bodies = asyncio.Semaphore(MAX_PARALLEL_BODIES)
    # One upload at a time per shot second keeps "first free name" decisions
    # race-free, without a long video holding up the photos of another second.
    # Lock per first candidate path, with the number of requests using it.
    name_locks: dict[str, tuple[asyncio.Lock, int]] = {}

    async def store_locked(body: Payload, req: UploadRequest) -> StoredPhoto:
        key = candidate_paths(root, req.taken_at, req.ext, req.customer)[0]
        lock, users = name_locks.get(key, (asyncio.Lock(), 0))
        name_locks[key] = (lock, users + 1)
        try:
            async with lock:
                return await store_photo(client, root, body, req.taken_at, req.ext, req.customer)
        finally:
            lock, users = name_locks[key]
            if users == 1:
                del name_locks[key]
            else:
                name_locks[key] = (lock, users - 1)

    async def upload(request: Request) -> JSONResponse:
        try:
            req = parse_request(request, allowed, secret)
            async with bodies:
                with await read_body(request, req.ext, spool_dir) as body:
                    stored = await store_locked(body, req)
        except ClientDisconnect:
            log.info("Phone disconnected during an upload")
            return _error(400, "Upload interrupted")
        except AccessDenied as exc:
            return _error(403, str(exc))
        except Stalled:
            return _error(408, "No data received for a while, send the file again")
        except HashPending:
            return _error(503, "The same file is still being processed by OneDrive, try later")
        except TooLarge as exc:
            return _error(413, str(exc))
        except PhotoError as exc:
            return _error(400, str(exc))
        except GraphError as exc:
            log.warning("OneDrive refused the file: %s", exc)
            return _error(_graph_status(exc), "OneDrive refused the file")
        except ValueError as exc:  # e.g. a file where the day folder should be
            log.warning("File cannot be filed: %s", exc)
            return _error(422, "The file cannot be filed on OneDrive")
        except httpx.HTTPError as exc:
            log.warning("OneDrive unreachable: %s", exc)
            return _error(503, "OneDrive unreachable")
        log.info("%s filed for %s", stored.path, req.user)
        return JSONResponse(asdict(stored), status_code=200 if stored.duplicate else 201)

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    return Starlette(
        routes=[
            Route("/photos/upload", upload, methods=["POST"]),
            Route("/photos/health", health, methods=["GET"]),
        ]
    )


def load_root(env: Mapping[str, str]) -> str:
    root = env.get(ROOT_ENV, "").strip().strip("/") or DEFAULT_ROOT
    if any(s in (".", "..") for s in root.split("/")):
        raise ConfigError(f"{ROOT_ENV} must not contain '.' or '..' segments")
    return root


def load_spool(env: Mapping[str, str]) -> str | None:
    """Directory for bodies above SPOOL_IN_MEMORY; None: the system temp dir."""
    raw = env.get(SPOOL_ENV, "").strip()
    if not raw:
        return None
    if not os.path.isdir(raw) or not os.access(raw, os.W_OK):
        raise ConfigError(f"{SPOOL_ENV} must be a writable directory, got {raw!r}")
    return raw


def load_port(env: Mapping[str, str]) -> int:
    raw = env.get(PORT_ENV, "").strip()
    if not raw:
        return DEFAULT_PORT
    if not raw.isdigit() or not 0 < int(raw) < 65536:
        raise ConfigError(f"{PORT_ENV} must be a TCP port, got {raw!r}")
    return int(raw)


def run(env: Mapping[str, str] | None = None) -> None:
    import uvicorn

    from onedrive_mcp.auth import TokenProvider
    from onedrive_mcp.config import load_settings

    env = os.environ if env is None else env
    secret = load_jwt_secret(env)  # before anything else: no secret, no service
    allowed = load_allowed_users(env)
    if not allowed:
        log.warning("ONEDRIVE_PHOTOS_ALLOWED_USERS is empty: every upload will be refused")
    provider = TokenProvider(load_settings(dict(env)))
    provider.get_token()  # fail at start, not on the first photo, when signed out
    client = GraphClient(provider.get_token)
    app = build_app(client, load_root(env), allowed, secret, load_spool(env))
    host = env.get(HOST_ENV, "").strip() or DEFAULT_HOST
    uvicorn.run(app, host=host, port=load_port(env), log_level="info")
