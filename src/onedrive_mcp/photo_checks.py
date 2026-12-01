"""Pure checks on an incoming site-visit photo or video: who sends it, when
it was taken, for which client, what it is, and where it goes on the drive."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import time
import unicodedata
from collections.abc import Mapping
from datetime import datetime, timedelta

from onedrive_mcp.config import ConfigError

ALLOWED_USERS_ENV = "ONEDRIVE_PHOTOS_ALLOWED_USERS"
JWT_SECRET_ENV = "CRM_JWT_SECRET"
# What the CRM signs (api/internal/auth/token.go): HS256 only, issuer "crm-api".
JWT_ALGORITHM = "HS256"
JWT_ISSUER = "crm-api"
# Clock skew tolerated on exp and nbf, in seconds (the CRM's own check has none).
JWT_LEEWAY = 30
# The only token scope allowed to send photos: the CRM's 72 h upload token.
PHOTO_UPLOAD_SCOPE = "photo-upload"
# Same second, different photo (burst): <name>_2 … <name>_N.
MAX_SAME_SECOND = 20
EXTENSIONS = {
    "jpg": "jpg",
    "jpeg": "jpg",
    "png": "png",
    "heic": "heic",
    "heif": "heif",
    "webp": "webp",
    "mp4": "mp4",
    "mov": "mov",
}
VIDEO_EXTENSIONS = frozenset({"mp4", "mov"})
# ISO media brands of still images (HEIF family, AVIF); any other brand is a video.
_IMAGE_BRANDS = frozenset(
    {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs", b"mif1", b"msf1", b"avif", b"avis"}
)
# Bytes of a body needed to tell its kind.
HEAD_BYTES = 16
EARLIEST_SHOT = datetime(2000, 1, 1)
# Phone clocks and time zones: accept up to a day ahead of the server.
FUTURE_SLACK = timedelta(days=1)
_TAKEN_AT_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
_USER_ID_RE = re.compile(r"[0-9a-fA-F-]{36}")
# Characters OneDrive refuses in a file or folder name.
_FORBIDDEN_IN_NAME = frozenset('"*:<>?/\\|')
MAX_CLIENT_CHARS = 80
# Between the day and the client in a folder name (U+2013 EN DASH).
CLIENT_SEPARATOR = " \u2013 "


class PhotoError(ValueError):
    """The request cannot be turned into a photo on the drive (400)."""


class TooLarge(PhotoError):
    """The body is above the size limit (413)."""


def is_video(ext: str) -> bool:
    """`ext` is an `extension_of` result."""
    return ext in VIDEO_EXTENSIONS


class AccessDenied(PermissionError):
    """The caller may not send photos (403)."""


def load_allowed_users(env: Mapping[str, str]) -> frozenset[str]:
    """CRM user ids allowed to send photos; empty means nobody (fail closed)."""
    ids = [s.strip().lower() for s in env.get(ALLOWED_USERS_ENV, "").split(",") if s.strip()]
    bad = [s for s in ids if not _USER_ID_RE.fullmatch(s)]
    if bad:
        raise ConfigError(f"{ALLOWED_USERS_ENV} must list CRM user ids (UUID), got {bad!r}")
    return frozenset(ids)


def load_jwt_secret(env: Mapping[str, str]) -> bytes:
    """The CRM's HMAC secret; missing or blank is a startup error (fail closed)."""
    secret = env.get(JWT_SECRET_ENV, "").strip()
    if not secret:
        raise ConfigError(f"{JWT_SECRET_ENV} must be set to the CRM's JWT secret")
    return secret.encode()


def _b64url(segment: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
    except (binascii.Error, ValueError) as exc:
        raise AccessDenied("Unreadable token") from exc


def _json_object(segment: str) -> dict[str, object]:
    try:
        value = json.loads(_b64url(segment))
    except ValueError as exc:
        raise AccessDenied("Unreadable token") from exc
    if not isinstance(value, dict):
        raise AccessDenied("Unreadable token")
    return value


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _token_claims(authorization: str, secret: bytes, now: float) -> dict[str, object]:
    """Claims of a bearer token the CRM signed, valid at `now` (epoch seconds).

    Mirrors the CRM's `Parse`: HS256 only (`none`, other HMAC sizes and RSA
    are refused), issuer `crm-api`, `exp` and `nbf` checked with JWT_LEEWAY
    seconds of slack. `exp` is required here (the CRM always sets it).
    """
    scheme, _, token = authorization.partition(" ")
    parts = token.split(".")
    if scheme.lower() != "bearer" or len(parts) != 3:
        raise AccessDenied("No bearer token")
    if not secret:
        raise AccessDenied("Token cannot be verified")
    if _json_object(parts[0]).get("alg") != JWT_ALGORITHM:
        raise AccessDenied("Unexpected token algorithm")
    expected = hmac.new(secret, f"{parts[0]}.{parts[1]}".encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(expected, _b64url(parts[2])):
        raise AccessDenied("Invalid token signature")
    claims = _json_object(parts[1])
    if claims.get("iss") != JWT_ISSUER:
        raise AccessDenied("Unexpected token issuer")
    exp, nbf = claims.get("exp"), claims.get("nbf")
    if not _is_number(exp) or now > exp + JWT_LEEWAY:  # type: ignore[operator]
        raise AccessDenied("Token expired")
    if nbf is not None and (not _is_number(nbf) or now < nbf - JWT_LEEWAY):  # type: ignore[operator]
        raise AccessDenied("Token not valid yet")
    return claims


def caller_id(authorization: str, allowed: frozenset[str], secret: bytes, now: float | None = None) -> str:
    """CRM user id of the caller, if allowed to send photos.

    The token's signature, issuer and validity are verified here with the
    CRM's secret, so this service does not depend on what sits in front of it
    (Caddy `forward_auth`, a second Authorization header, a direct local call).
    On top of what the CRM's `/v1/auth/me` checks: no restricted scope
    (a Telegram form token passes `/me`) and an explicit list of accounts.
    A token without `scp` or with `scp == "photo-upload"` (the CRM's 72 h
    upload token) is accepted; any other scope is refused. The account list
    applies to both.
    """
    claims = _token_claims(authorization, secret, time.time() if now is None else now)
    scope = claims.get("scp")
    if scope and scope != PHOTO_UPLOAD_SCOPE:
        raise AccessDenied("Restricted token")
    subject = claims.get("sub")
    if not isinstance(subject, str) or subject.lower() not in allowed:
        raise AccessDenied("Account not allowed to send photos")
    return subject.lower()


def parse_taken_at(raw: str, now: datetime) -> datetime:
    """Local wall-clock time of the shot, `YYYY-MM-DDTHH:MM:SS` (EXIF has no zone)."""
    if not _TAKEN_AT_RE.fullmatch(raw):
        raise PhotoError("X-Taken-At must look like 2026-11-12T14:32:05")
    try:
        taken_at = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise PhotoError(f"X-Taken-At is not a real date: {raw!r}") from exc
    if not EARLIEST_SHOT <= taken_at <= now + FUTURE_SLACK:
        raise PhotoError(f"X-Taken-At is out of range: {raw!r}")
    return taken_at


def extension_of(file_name: str) -> str:
    ext = file_name.rsplit(".", 1)[-1].lower() if "." in file_name else ""
    if ext not in EXTENSIONS:
        raise PhotoError(f"Unsupported photo or video type: {file_name!r}")
    return EXTENSIONS[ext]


def _media_kind(head: bytes, ext: str) -> str | None:
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp":
        # ISO media. A .heic keeps accepting any brand, as before videos came.
        if ext in ("heic", "heif") or head[8:12] in _IMAGE_BRANDS:
            return "heif"
        return "video"  # MP4 (isom, mp41, mp42…) or QuickTime (qt)
    return None


def check_content(head: bytes, ext: str) -> None:
    """The first bytes must be a photo or video of the type the extension claims."""
    kind = _media_kind(head, ext)
    expected = "heif" if ext in ("heic", "heif") else "video" if is_video(ext) else ext
    if kind != expected:
        noun = "video" if is_video(ext) else "image"
        raise PhotoError(f"Content is not a {ext} {noun}")


def _name_char(ch: str) -> str:
    """Control characters and forbidden ones go; any whitespace becomes a space."""
    if ch.isspace():
        return " "
    if ch in _FORBIDDEN_IN_NAME or unicodedata.category(ch) in ("Cc", "Cf"):
        return ""
    return ch


def client_label(raw: str) -> str | None:
    """Client name made safe for a OneDrive folder name; None when nothing is left.

    `raw` is already URI-decoded. Whitespace is collapsed, forbidden and
    control characters dropped, leading/trailing dots and spaces trimmed
    (OneDrive refuses them), and the result capped at MAX_CLIENT_CHARS.
    """
    cleaned = " ".join("".join(_name_char(ch) for ch in raw).split())
    label = cleaned.strip(". ")[:MAX_CLIENT_CHARS].rstrip(". ")
    return label or None


def candidate_paths(root: str, taken_at: datetime, ext: str, client: str | None = None) -> list[str]:
    """Drive paths to try in order: the plain name first, then numbered ones.

    The day folder is `<day>` or, for a known client, `<day> – <client>`;
    `client` must come from `client_label`.
    """
    day = taken_at.strftime("%Y-%m-%d")
    stem = taken_at.strftime("%Y-%m-%d_%H-%M-%S")
    folder_name = f"{day}{CLIENT_SEPARATOR}{client}" if client else day
    folder = f"{root.strip('/')}/{folder_name}"
    names = [f"{stem}.{ext}"] + [f"{stem}_{n}.{ext}" for n in range(2, MAX_SAME_SECOND + 1)]
    return [f"{folder}/{name}" for name in names]
