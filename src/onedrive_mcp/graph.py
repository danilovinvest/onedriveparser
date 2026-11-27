"""Minimal async Microsoft Graph client for the signed-in user's OneDrive."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import IO, Any
from urllib.parse import quote

import httpx

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
# Personal OneDrive ids look like "ABCDEF0123456789!123"; business ids are
# base32-ish. Anything else is rejected before it reaches a URL.
_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9!._-]{1,256}$")
_ITEM_FIELDS = "id,name,size,file,folder,photo,lastModifiedDateTime,webUrl,parentReference"
_CONFLICT = "@microsoft.graph.conflictBehavior"
# Characters OneDrive refuses in a file or folder name.
_FORBIDDEN_NAME_CHARS = frozenset('"*:<>?/\\|')
# Graph's simple upload (one PUT) is only guaranteed up to 4 MB.
MAX_UPLOAD_BYTES = 4 * 1024 * 1024
# Upload session fragments must be a multiple of 320 KiB; Microsoft advises 5-10 MiB.
UPLOAD_CHUNK_BYTES = 32 * 320 * 1024
# Tries per fragment on throttling, 5xx or a dropped connection, and the longest wait.
FRAGMENT_ATTEMPTS = 3
MAX_RETRY_SECONDS = 30.0
# Bounds of the longest side of a rendered preview, in pixels.
MIN_PREVIEW_SIDE = 64
MAX_PREVIEW_SIDE = 4096


class GraphError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"Graph API error {status}: {message}")
        self.status = status


@dataclass(frozen=True)
class DriveItem:
    id: str
    name: str
    kind: str  # "file" or "folder"
    size: int
    mime_type: str | None
    last_modified: str | None
    web_url: str | None
    parent_path: str | None
    # When the camera took the photo (EXIF), absent for anything else.
    taken_at: str | None = None
    # Content hash, when OneDrive offers it (personal accounts do).
    sha1: str | None = None

    @classmethod
    def from_graph(cls, raw: dict[str, Any]) -> DriveItem:
        return cls(
            id=raw["id"],
            name=raw.get("name", ""),
            kind="folder" if "folder" in raw else "file",
            size=int(raw.get("size", 0)),
            mime_type=(raw.get("file") or {}).get("mimeType"),
            last_modified=raw.get("lastModifiedDateTime"),
            web_url=raw.get("webUrl"),
            parent_path=(raw.get("parentReference") or {}).get("path"),
            taken_at=(raw.get("photo") or {}).get("takenDateTime"),
            sha1=((raw.get("file") or {}).get("hashes") or {}).get("sha1Hash"),
        )


def item_path(item_id: str | None = None, path: str | None = None) -> str:
    """Graph path addressing one item by id, by drive path, or the root."""
    if item_id:
        if not _ITEM_ID_RE.match(item_id) or item_id in (".", ".."):
            raise ValueError(f"Invalid item id: {item_id!r}")
        return f"/me/drive/items/{quote(item_id, safe='!')}"
    segments = [s for s in (path or "").split("/") if s]
    if not segments:
        return "/me/drive/root"
    if any(s in (".", "..") for s in segments):
        raise ValueError("Path must not contain '.' or '..' segments")
    return f"/me/drive/root:/{'/'.join(quote(s, safe='') for s in segments)}:"


def validate_name(name: str) -> str:
    """Check one file or folder name (not a path) before it reaches Graph."""
    if not name.strip() or name in (".", ".."):
        raise ValueError(f"Invalid name: {name!r}")
    if _FORBIDDEN_NAME_CHARS.intersection(name):
        raise ValueError(f"Name must not contain any of \" * : < > ? / \\ |: {name!r}")
    return name


def split_path(path: str) -> tuple[str, str]:
    """Split a drive path into (parent path, validated last segment)."""
    segments = [s for s in path.split("/") if s]
    if not segments:
        raise ValueError("Give a path ending with a file or folder name")
    return "/".join(segments[:-1]), validate_name(segments[-1])


def require_non_root(item_id: str | None, path: str | None) -> None:
    """Changes must target a real item: `root` is also a valid Graph item id."""
    if item_id:
        if item_id.lower() == "root":
            raise ValueError("The drive root cannot be changed")
    elif not (path or "").strip("/"):
        raise ValueError("Give a path or an item_id")


def preview_size(max_side: int) -> str:
    """Graph custom thumbnail size: fits a max_side square, keeps the ratio."""
    if not MIN_PREVIEW_SIDE <= max_side <= MAX_PREVIEW_SIDE:
        raise ValueError(
            f"max_side must be between {MIN_PREVIEW_SIDE} and {MAX_PREVIEW_SIDE}, got {max_side}"
        )
    return f"c{max_side}x{max_side}"


def search_path(query: str) -> str:
    if not query.strip():
        raise ValueError("Search query must not be empty")
    escaped = query.replace("'", "''")  # OData string literal escaping
    return f"/me/drive/root/search(q='{quote(escaped, safe='')}')"


def _require_file(item: DriveItem) -> None:
    if item.kind != "file":
        raise ValueError(f"{item.name!r} is a folder, not a file")


def _retry_delay(retry_after: str | None, attempt: int) -> float:
    """Seconds before sending a fragment again: Retry-After when given, else 2, 4…"""
    if retry_after and retry_after.strip().isdigit():
        return min(float(retry_after.strip()), MAX_RETRY_SECONDS)
    return min(2.0**attempt, MAX_RETRY_SECONDS)


def _error_message(response: httpx.Response) -> str:
    try:
        return response.json()["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return response.text[:200] or response.reason_phrase


class GraphClient:
    def __init__(
        self,
        get_token: Callable[[], str],
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self._get_token = get_token
        self._http = http or httpx.AsyncClient(timeout=30.0, follow_redirects=True)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _headers(self) -> dict[str, str]:
        # msal may hit the network on refresh: keep it off the event loop.
        token = await asyncio.to_thread(self._get_token)
        return {"Authorization": f"Bearer {token}"}

    async def _request(
        self,
        method: str,
        url: str,
        params: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
        content: bytes | None = None,
    ) -> httpx.Response:
        if not url.startswith(GRAPH_BASE + "/"):
            raise GraphError(0, f"Refusing to send token to {url!r}")
        headers = await self._headers()
        if content is not None:
            headers = {**headers, "Content-Type": "application/octet-stream"}
        response = await self._http.request(
            method, url, params=params, json=json, content=content, headers=headers
        )
        if response.status_code >= 400:
            raise GraphError(response.status_code, _error_message(response))
        return response

    async def _get_json(self, url: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        return (await self._request("GET", url, params)).json()

    async def _collect(self, path: str, limit: int) -> list[DriveItem]:
        url: str | None = GRAPH_BASE + path
        params: dict[str, str] | None = {"$select": _ITEM_FIELDS, "$top": str(min(limit, 200))}
        items: list[DriveItem] = []
        while url and len(items) < limit:
            page = await self._get_json(url, params)
            items.extend(DriveItem.from_graph(raw) for raw in page.get("value", []))
            url = page.get("@odata.nextLink")
            params = None  # nextLink already carries the query string
        return items[:limit]

    async def get_item(self, item_id: str | None = None, path: str | None = None) -> DriveItem:
        raw = await self._get_json(
            GRAPH_BASE + item_path(item_id, path), {"$select": _ITEM_FIELDS}
        )
        return DriveItem.from_graph(raw)

    async def list_children(
        self, item_id: str | None = None, path: str | None = None, limit: int = 100
    ) -> list[DriveItem]:
        return await self._collect(item_path(item_id, path) + "/children", limit)

    async def search(self, query: str, limit: int = 25) -> list[DriveItem]:
        return await self._collect(search_path(query), limit)

    async def download(self, item: DriveItem, max_bytes: int) -> bytes:
        _require_file(item)
        if item.size > max_bytes:
            raise ValueError(
                f"{item.name!r} is {item.size} bytes, above the {max_bytes} byte limit"
            )
        return await self._stream(GRAPH_BASE + item_path(item.id) + "/content", item, max_bytes)

    async def preview(self, item: DriveItem, max_side: int, max_bytes: int) -> bytes:
        """JPEG rendering of a photo (HEIC and RAW included) or document page,
        made by OneDrive, longest side at most `max_side` pixels."""
        _require_file(item)
        url = f"{GRAPH_BASE}{item_path(item.id)}/thumbnails/0/{preview_size(max_side)}/content"
        return await self._stream(url, item, max_bytes)

    async def download_url(self, item: DriveItem, max_side: int | None = None) -> str:
        """Short-lived pre-authenticated URL: the original file, or a JPEG
        rendering when `max_side` is given. Anyone holding it can download."""
        _require_file(item)
        base = GRAPH_BASE + item_path(item.id)
        if max_side:
            size = preview_size(max_side)
            sets = (await self._get_json(base + "/thumbnails", {"select": size})).get("value", [])
            url = ((sets[0] if sets else {}).get(size) or {}).get("url")
        else:
            url = (await self._get_json(base)).get("@microsoft.graph.downloadUrl")
        if not url or not url.startswith("https://"):
            kind = "rendering" if max_side else "download URL"
            raise GraphError(404, f"OneDrive offers no {kind} for {item.name!r}")
        return url

    async def _stream(self, url: str, item: DriveItem, max_bytes: int) -> bytes:
        chunks: list[bytes] = []
        received = 0
        # The 302 to the download host drops Authorization (httpx cross-origin rule).
        async with self._http.stream("GET", url, headers=await self._headers()) as response:
            if response.status_code >= 400:
                await response.aread()
                raise GraphError(response.status_code, _error_message(response))
            async for chunk in response.aiter_bytes():
                received += len(chunk)
                if received > max_bytes:
                    raise ValueError(f"{item.name!r} exceeded the {max_bytes} byte limit")
                chunks.append(chunk)
        return b"".join(chunks)

    async def upload(self, path: str, data: bytes, overwrite: bool = False) -> DriveItem:
        """Create the file at `path`, or replace it when `overwrite` is set."""
        parent, name = split_path(path)
        if len(data) > MAX_UPLOAD_BYTES:
            raise ValueError(
                f"Content is {len(data)} bytes, above the {MAX_UPLOAD_BYTES} byte upload limit"
            )
        url = GRAPH_BASE + item_path(path=f"{parent}/{name}") + "/content"
        params = {_CONFLICT: "replace" if overwrite else "fail"}
        response = await self._request("PUT", url, params, content=data)
        return DriveItem.from_graph(response.json())

    async def upload_large(self, path: str, source: IO[bytes], size: int) -> DriveItem:
        """Create the file at `path` through an upload session (any size),
        reading `size` bytes from `source` one fragment at a time.

        Fails with a 409 GraphError when the name is taken. The session URL is
        pre-authenticated: the token must not be sent to it.
        """
        parent, name = split_path(path)
        url = GRAPH_BASE + item_path(path=f"{parent}/{name}") + "/createUploadSession"
        session = (await self._request("POST", url, json={"item": {_CONFLICT: "fail"}})).json()
        upload_url = session.get("uploadUrl", "")
        if not upload_url.startswith("https://"):
            raise GraphError(0, "OneDrive returned no upload URL")
        response: httpx.Response | None = None
        for start in range(0, size, UPLOAD_CHUNK_BYTES):
            chunk = await asyncio.to_thread(source.read, min(UPLOAD_CHUNK_BYTES, size - start))
            if len(chunk) != min(UPLOAD_CHUNK_BYTES, size - start):
                raise ValueError(f"Source ended at byte {start + len(chunk)} of {size}")
            end = start + len(chunk) - 1
            response = await self._put_fragment(upload_url, chunk, f"bytes {start}-{end}/{size}")
        if response is None or response.status_code not in (200, 201):
            raise GraphError(0, "Upload session ended without creating the file")
        return DriveItem.from_graph(response.json())

    async def _put_fragment(self, upload_url: str, chunk: bytes, content_range: str) -> httpx.Response:
        """One fragment of an upload session, sent again on throttling, an outage
        or a dropped connection: the same range is idempotent for the session."""
        for attempt in range(1, FRAGMENT_ATTEMPTS + 1):
            last = attempt == FRAGMENT_ATTEMPTS
            try:
                response = await self._http.put(
                    upload_url, content=chunk, headers={"Content-Range": content_range}
                )
            except httpx.TransportError:
                if last:
                    raise
                await asyncio.sleep(_retry_delay(None, attempt))
                continue
            transient = response.status_code == 429 or response.status_code >= 500
            if transient and not last:
                await asyncio.sleep(_retry_delay(response.headers.get("retry-after"), attempt))
                continue
            if response.status_code >= 400:
                raise GraphError(response.status_code, _error_message(response))
            return response
        raise AssertionError("unreachable")  # the last attempt returns or raises

    async def content_sha1(self, item: DriveItem, max_bytes: int) -> str:
        """SHA-1 of the file's bytes (hex), streamed: never held in memory."""
        _require_file(item)
        if item.size > max_bytes:
            raise ValueError(
                f"{item.name!r} is {item.size} bytes, above the {max_bytes} byte limit"
            )
        url = GRAPH_BASE + item_path(item.id) + "/content"
        digest = hashlib.sha1()
        received = 0
        async with self._http.stream("GET", url, headers=await self._headers()) as response:
            if response.status_code >= 400:
                await response.aread()
                raise GraphError(response.status_code, _error_message(response))
            async for chunk in response.aiter_bytes():
                received += len(chunk)
                if received > max_bytes:
                    raise ValueError(f"{item.name!r} exceeded the {max_bytes} byte limit")
                digest.update(chunk)
        return digest.hexdigest()

    async def find(self, path: str) -> DriveItem | None:
        """The item at `path`, or None when nothing is there."""
        try:
            return await self.get_item(path=path)
        except GraphError as exc:
            if exc.status == 404:
                return None
            raise

    async def ensure_folder(self, path: str) -> None:
        """Create every missing folder of `path`, parents first."""
        segments = [s for s in path.split("/") if s]
        for depth in range(1, len(segments) + 1):
            current = "/".join(segments[:depth])
            existing = await self.find(current)
            if existing is None:
                try:
                    await self.create_folder(current)
                except GraphError as exc:
                    if exc.status != 409:  # created meanwhile by a parallel upload
                        raise
            elif existing.kind != "folder":
                raise ValueError(f"{current!r} exists and is not a folder")

    async def create_folder(self, path: str) -> DriveItem:
        parent, name = split_path(path)
        body = {"name": name, "folder": {}, _CONFLICT: "fail"}
        url = GRAPH_BASE + item_path(path=parent) + "/children"
        return DriveItem.from_graph((await self._request("POST", url, json=body)).json())

    async def update_item(
        self,
        item_id: str | None = None,
        path: str | None = None,
        new_name: str | None = None,
        new_parent_id: str | None = None,
    ) -> DriveItem:
        """Rename and/or move one item; the root itself cannot be changed."""
        require_non_root(item_id, path)
        body: dict[str, Any] = {}
        if new_name:
            body["name"] = validate_name(new_name)
        if new_parent_id:
            body["parentReference"] = {"id": new_parent_id}
        if not body:
            raise ValueError("Give a new name and/or a destination folder")
        url = GRAPH_BASE + item_path(item_id, path)
        return DriveItem.from_graph((await self._request("PATCH", url, json=body)).json())

    async def delete_item(self, item_id: str | None = None, path: str | None = None) -> None:
        """Send one item to the OneDrive recycle bin; refuses the root."""
        require_non_root(item_id, path)
        await self._request("DELETE", GRAPH_BASE + item_path(item_id, path))
