"""The body of an incoming photo or video, held off the heap.

A video can weigh hundreds of megabytes: the body is spooled to a file as it
arrives (memory only up to SPOOL_IN_MEMORY), hashed on the way, and read back
fragment by fragment for the upload. In the container `/tmp` is a tmpfs that
counts against the memory limit, so the spool directory must be on disk
(ONEDRIVE_PHOTOS_SPOOL, a volume in compose.yaml).
"""

from __future__ import annotations

import asyncio
import hashlib
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator
from typing import IO

from onedrive_mcp.photo_checks import HEAD_BYTES, TooLarge

# Below this size a body never touches the disk.
SPOOL_IN_MEMORY = 8 * 1024 * 1024
READ_BYTES = 1024 * 1024
# A sender that goes quiet this long gives its slot back (slow or stuck phone).
IDLE_SECONDS = 30.0


class Stalled(Exception):
    """No byte arrived for IDLE_SECONDS."""


class Payload:
    """Received bytes, their size and SHA-1. Close it (or use `with`) to free the spool."""

    def __init__(self, file: IO[bytes], size: int, sha1: str, head: bytes) -> None:
        self._file = file
        self.size = size
        self.sha1 = sha1
        # The first bytes, enough to tell the kind of file.
        self.head = head

    def stream(self) -> IO[bytes]:
        """The bytes from the start; each call rewinds."""
        self._file.seek(0)
        return self._file

    def read_all(self) -> bytes:
        return self.stream().read()

    def chunks(self, size: int = READ_BYTES) -> Iterator[bytes]:
        stream = self.stream()
        while chunk := stream.read(size):
            yield chunk

    def close(self) -> None:
        self._file.close()

    def __enter__(self) -> Payload:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @classmethod
    def of(cls, data: bytes) -> Payload:
        """A payload already in memory (tests, small bodies)."""
        file = tempfile.SpooledTemporaryFile(max_size=SPOOL_IN_MEMORY)
        file.write(data)
        return cls(file, len(data), hashlib.sha1(data).hexdigest(), data[:HEAD_BYTES])


async def _next(chunks: AsyncIterator[bytes], idle: float) -> bytes | None:
    try:
        async with asyncio.timeout(idle):
            return await anext(chunks)
    except StopAsyncIteration:
        return None
    except TimeoutError as exc:
        raise Stalled() from exc


async def spool(
    chunks: AsyncIterator[bytes],
    declared: int | None,
    limit: int,
    spool_dir: str | None,
    check_head: Callable[[bytes], None] = lambda _head: None,
    idle: float = IDLE_SECONDS,
) -> Payload:
    """Copy `chunks` to a spool file, refusing anything above `limit` bytes.

    `declared` is the Content-Length, when given: refused before reading a byte.
    `check_head` sees the first HEAD_BYTES as soon as they are in (or the whole
    body if shorter) and raises to stop a wrong file before it is all received.
    Raises Stalled when no byte arrives for `idle` seconds.
    """
    if declared is not None and declared > limit:
        raise TooLarge()
    file = tempfile.SpooledTemporaryFile(max_size=SPOOL_IN_MEMORY, dir=spool_dir)
    try:
        digest = hashlib.sha1()
        head = b""
        size = 0
        while (chunk := await _next(chunks, idle)) is not None:
            size += len(chunk)
            if size > limit:
                raise TooLarge()
            if len(head) < HEAD_BYTES:
                head += chunk[: HEAD_BYTES - len(head)]
                if len(head) == HEAD_BYTES:
                    check_head(head)
            digest.update(chunk)
            # Past SPOOL_IN_MEMORY this is a disk write: keep the event loop free.
            await asyncio.to_thread(file.write, chunk)
        if len(head) < HEAD_BYTES:
            check_head(head)
        return Payload(file, size, digest.hexdigest(), head)
    except BaseException:
        file.close()
        raise
