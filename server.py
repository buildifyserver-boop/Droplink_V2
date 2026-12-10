
"""DropLink File Server — simplified low-overhead edition.

Retained:
- Telegram file bot and persistent per-user API keys
- POST /api/upload/file and POST /api/upload
- Existing API-key authentication and multipart request format
- Existing success JSON field structure
- Short-link creation and redirect routes
- ImgBB / Catbox / Litterbox upload pipeline

Removed:
- Website publishing
- APK building
- Push notifications
- Daily upload quotas, premium codes, ban/admin controls
- Periodic self-pinging keep-alive task

Run: python server.py
Render: Build Command `pip install -r requirements.txt`; Start Command `python server.py`.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import mimetypes
import re
import secrets
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import aiohttp
import requests
from aiohttp import web
from requests_toolbelt.multipart.encoder import MultipartEncoder, MultipartEncoderMonitor
from telethon import Button, TelegramClient, events
from telethon.errors import FloodWaitError


# Configuration is intentionally hardcoded as requested.
# Keep this source private: it contains bot and browser-session credentials.
BOT_TOKEN = "9176806261:AAEnhTDECoy56lamHVvZIaSz-ROPdpJ-CpU"
API_ID = 38149523
API_HASH = "db90cbbbd596fab9f212bf8e741bbbac"

SESSION_NAME = "/tmp/cloudnest_bot_session"


# Firebase Realtime Database
FIREBASE_CONFIG = {
    "apiKey": "AIzaSyA1xamm1F6qzEAT1TEfNMpF6xD8HYJsNVo",
    "authDomain": "testfirebase-872d3.firebaseapp.com",
    "databaseURL": "https://testfirebase-872d3-default-rtdb.firebaseio.com",
    "projectId": "testfirebase-872d3",
    "storageBucket": "testfirebase-872d3.firebasestorage.app",
    "messagingSenderId": "70746254150",
    "appId": "1:70746254150:web:348b30cf428dd6d9449347",
    "measurementId": "G-PV17LVJRJK",
}
FIREBASE_DB_URL = FIREBASE_CONFIG["databaseURL"].rstrip("/")

# Original source file-এ Firebase database secret-এর value দেওয়া ছিল না; তাই blank রাখা হয়েছে।
# Firebase REST database secret was not present in the supplied source.
# Keep blank unless you have a database secret to paste here.
FIREBASE_DB_SECRET = ""


# API and upload settings. These are per-file/storage constraints, not daily quotas.
API_KEY_PREFIX = "dl_"
API_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{16,80}$")
SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
RESERVED_SLUGS = {"health", "ping", "api", "favicon.ico", "robots.txt"}
PORT = 10000
DEFAULT_SHORTEN = True
REGULAR_STORAGE_LIMIT = 200 * 1_000_000
TEMP_STORAGE_LIMIT = 1000 * 1_000_000
TEMP_STORAGE_LIFETIME = "72h"
REQUEST_TIMEOUT = (30, 1200)
PROGRESS_UPDATE_SECONDS = 5
# One shared slot covers both Telegram and API uploads, reducing peak RAM/CPU use.
# It is a concurrency guard only, not a daily quota or request-rate limit.
MAX_CONCURRENT_UPLOADS = 1

CATBOX_HOME = "https://catbox.moe/"
CATBOX_UPLOAD_URL = "https://catbox.moe/user/api.php"
LITTERBOX_UPLOAD_URL = "https://litterbox.catbox.moe/resources/internals/api.php"

# The successful Reqable capture used an Android Chrome 158 user-agent.
# User-Agent/client-hint values describe the HTTP client; Catbox does not issue them.
# Update this value only after testing a newer browser profile.
CATBOX_CHROME_VERSION = "158"
CATBOX_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) Chrome/{CATBOX_CHROME_VERSION}.0.0.0 Mobile Safari/537.36"
)
CATBOX_CHROME_HINT = (
    f'"Chromium";v="{CATBOX_CHROME_VERSION}", '
    f'"Not.A/Brand";v="24", "Google Chrome";v="{CATBOX_CHROME_VERSION}"'
)

# First request: open Catbox's homepage to let the server issue a fresh session cookie.
# requests.Session keeps Set-Cookie values and sends them automatically on the POST.
CATBOX_PAGE_HEADERS = {
    "User-Agent": CATBOX_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Encoding": "gzip, deflate",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "sec-ch-ua-platform": '"Android"',
    "sec-ch-ua": CATBOX_CHROME_HINT,
    "sec-ch-ua-mobile": "?1",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-User": "?1",
    "Sec-Fetch-Dest": "document",
}

# Second request: mirror the headers in the successful Reqable POST capture.
# Cookie is intentionally NOT hard-coded; the fresh value comes from the session above.
CATBOX_UPLOAD_HEADERS = {
    "User-Agent": CATBOX_USER_AGENT,
    "Accept": "application/json",
    "Accept-Encoding": "gzip, deflate",
    "sec-ch-ua-platform": '"Android"',
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "sec-ch-ua": CATBOX_CHROME_HINT,
    "sec-ch-ua-mobile": "?1",
    "X-Requested-With": "XMLHttpRequest",
    "Origin": "https://catbox.moe",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
    "Referer": CATBOX_HOME,
    "Accept-Language": "en-US,en;q=0.9",
}

# Litterbox is a separate endpoint; requests/urllib3 uses HTTP/1.1 by default.
BROWSER_HEADERS = {
    "User-Agent": CATBOX_USER_AGENT,
    "Accept": "*/*",
}
IMGBB_HOME = "https://imgbb.com/"
IMGBB_UPLOAD_PAGE = "https://imgbb.com/upload"
IMGBB_JSON_URL = "https://imgbb.com/json"
IMGBB_MAX_IMAGE_BYTES = 32 * 1_000_000
IMGBB_TIMEOUT = (25, 180)
IMAGE_EXTENSIONS = {
    ".apng", ".avif", ".bmp", ".gif", ".heic", ".heif",
    ".ico", ".jfif", ".jpe", ".jpeg", ".jpg", ".png",
    ".tif", ".tiff", ".webp",
}
IMGBB_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 11; K) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/156.0.0.0 Mobile Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://imgbb.com",
    "Referer": "https://imgbb.com/",
}
FIREBASE_DB_URL = FIREBASE_CONFIG["databaseURL"].rstrip("/")

BTN_UPLOAD = "📤 Upload File"
BTN_UPLOAD_IMAGE = "🖼 Upload Image"
BTN_DOCS = "📚 API Docs"
BTN_KEY = "🔑 My API Key"
BTN_SHORT_PREFIX = "🔗 Short URL"
MENU_BUTTONS = {BTN_UPLOAD, BTN_UPLOAD_IMAGE, BTN_DOCS, BTN_KEY}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("droplink-server")

upload_semaphore: Optional[asyncio.Semaphore] = None
USER_SHORTEN: dict[int, bool] = {}
SEEN_BASE_URL: Optional[str] = None
_slug_lock: Optional[asyncio.Lock] = None
_account_lock: Optional[asyncio.Lock] = None
_fb_session: Optional[aiohttp.ClientSession] = None
SHORT_LINK_CACHE: dict[str, str] = {}
API_KEY_CACHE: dict[str, int] = {}

# Keep the same response field layout as the old API. The quota feature itself is
# removed; these legacy fields remain and report unlimited access.
UNLIMITED_QUOTA = {"premium": True, "used_today": None, "daily_limit": None}


class StorageUploadError(RuntimeError):
    pass


class ShortLinkError(RuntimeError):
    pass


class FirebaseError(RuntimeError):
    pass


def request_base_url(request: web.Request) -> Optional[str]:
    host = (
        request.headers.get("X-Forwarded-Host") or request.host or ""
    ).split(",")[0].strip()

    if not host or host.startswith(("localhost", "127.", "0.0.0.0")):
        return None

    proto = (
        request.headers.get("X-Forwarded-Proto") or request.scheme or "https"
    ).split(",")[0].strip()

    return f"{proto}://{host}"


def get_base_url() -> Optional[str]:
    # No environment variables: use the public host observed from an incoming request.
    return SEEN_BASE_URL


def parse_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default

    text = str(value).strip().lower()

    if text in ("1", "true", "on", "yes", "y"):
        return True

    if text in ("0", "false", "off", "no", "n"):
        return False

    return default


def safe_filename(name: Optional[str], fallback: str = "file.bin") -> str:
    value = (name or fallback).replace("\\", "/").split("/")[-1]
    value = re.sub(r"[\x00-\x1f\x7f]", "_", value).strip(" .")
    return value or fallback


def human_size(size: int) -> str:
    units = ("B", "KB", "MB", "GB", "TB")
    value = float(size)

    for unit in units:
        if value < 1000 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1000

    return f"{value:.1f} TB"


def get_message_filename(message: Any) -> str:
    media_file = message.file
    original_name = getattr(media_file, "name", None) if media_file else None

    if original_name:
        return safe_filename(original_name)

    extension = getattr(media_file, "ext", None) if media_file else None
    extension = extension or ".bin"

    if message.photo:
        extension = ".jpg"
    elif message.voice:
        extension = ".ogg"

    return safe_filename(f"file_{message.id}{extension}")


def file_size_from_message(message: Any) -> int:
    try:
        return int(message.file.size or 0)
    except (AttributeError, TypeError, ValueError):
        return 0


def slug_from_filename(filename: str, suffix: Optional[Any] = None) -> str:
    """ফাইলের নামটা একটু বদলে (ascii, ছোট হাতের, '-' দিয়ে) slug বানায়।

    যেমন: "My Photo (1).JPG" -> "my-photo-1.jpg"
    নাম আগে থেকে নেওয়া থাকলে শেষে -2, -3 ... যোগ হয়।
    """

    name = safe_filename(filename)
    path = Path(name)
    original_stem = path.stem or "file"
    extension = re.sub(r"[^a-z0-9.]", "", path.suffix.lower())[:12]

    normalized = unicodedata.normalize("NFKD", original_stem)
    ascii_stem = normalized.encode("ascii", "ignore").decode("ascii")

    slug_stem = re.sub(r"[^A-Za-z0-9_-]+", "-", ascii_stem).strip("-_").lower()
    slug_stem = re.sub(r"[-_]{2,}", "-", slug_stem) or "file"

    if suffix is not None:
        ending = f"-{suffix}"
        slug_stem = slug_stem[: max(1, 72 - len(ending))].rstrip("-_") + ending
    else:
        slug_stem = slug_stem[:72].rstrip("-_") or "file"

    return f"{slug_stem}{extension}"[:100]


def slug_key(slug: str) -> str:
    return slug.replace(".", ",")


async def create_short_link(
    file_url: str,
    filename: str,
    owner_id: Optional[int],
    base_url: Optional[str],
) -> str:
    """ফাইলের নাম থেকে অনন্য slug বানিয়ে Firebase-এ সেভ করে; short URL ফেরত দেয়।"""

    global _slug_lock

    if not base_url:
        raise ShortLinkError(
            "The public DropLink URL has not been detected yet. Open the service URL once and try again."
        )

    if _slug_lock is None:
        _slug_lock = asyncio.Lock()

    try:
        async with _slug_lock:
            slug = ""

            for attempt in range(1, 31):
                candidate = slug_from_filename(
                    filename, None if attempt == 1 else attempt
                )

                if candidate.lower() in RESERVED_SLUGS:
                    continue

                existing = await fb_request(
                    "GET", f"short_links/{slug_key(candidate)}"
                )

                if existing is None:
                    slug = candidate
                    break

            if not slug:
                slug = slug_from_filename(filename, secrets.token_hex(3))

            await fb_request(
                "PUT",
                f"short_links/{slug_key(slug)}",
                {
                    "url": file_url,
                    "filename": filename,
                    "owner": int(owner_id) if owner_id else 0,
                    "created_at": int(time.time()),
                },
            )
    except FirebaseError as exc:
        raise ShortLinkError(f"Short link database error: {exc}") from exc

    SHORT_LINK_CACHE[slug] = file_url
    return f"{base_url.rstrip('/')}/{slug}"


async def resolve_short_link(slug: str) -> Optional[str]:
    """slug-এর আসল URL ফেরত দেয়; না থাকলে None। Firebase সমস্যা হলে FirebaseError।"""

    if not SLUG_RE.match(slug) or slug.lower() in RESERVED_SLUGS:
        return None

    cached = SHORT_LINK_CACHE.get(slug)

    if cached:
        return cached

    record = await fb_request("GET", f"short_links/{slug_key(slug)}")

    if isinstance(record, dict):
        target = str(record.get("url") or "")

        if target.startswith(("https://", "http://")):
            SHORT_LINK_CACHE[slug] = target
            return target

    return None


def is_image_file(filename: str, file_path: Optional[Path] = None) -> bool:
    """Identify common image files by extension, then by file signature."""
    if Path(filename).suffix.lower() in IMAGE_EXTENSIONS:
        return True

    if file_path is None:
        return False

    try:
        with file_path.open("rb") as handle:
            head = handle.read(512)
    except OSError:
        return False

    # Common raster image signatures.
    if (
        head.startswith(b"\xff\xd8\xff")                 # JPEG
        or head.startswith(b"\x89PNG\r\n\x1a\n")          # PNG
        or head.startswith((b"GIF87a", b"GIF89a"))        # GIF
        or head.startswith(b"BM")                          # BMP
        or head.startswith((b"II*\x00", b"MM\x00*"))      # TIFF
        or (head.startswith(b"RIFF") and head[8:12] == b"WEBP")
    ):
        return True

    # ISO-BMFF-based image formats (AVIF / HEIC).
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in {b"avif", b"avis", b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"}:
            return True

    return False


def _extract_imgbb_auth_token(page_html: str) -> Optional[str]:
    """Extract the short-lived auth_token embedded in ImgBB website HTML."""
    patterns = (
        r"PF\.obj\.config\.auth_token\s*=\s*[\"']([A-Za-z0-9_-]+)[\"']",
        r"\bauth_token\s*=\s*[\"']([A-Za-z0-9_-]+)[\"']",
        r"[\"']auth_token[\"']\s*:\s*[\"']([A-Za-z0-9_-]+)[\"']",
    )
    for pattern in patterns:
        match = re.search(pattern, page_html or "", flags=re.IGNORECASE)
        if match:
            return match.group(1)
    return None


def get_imgbb_auth_token(session: requests.Session) -> str:
    """Create a website session, retain its cookies, and fetch a fresh token."""
    try:
        # First request creates/refreshes website cookies in this Session.
        home = session.get(IMGBB_HOME, timeout=IMGBB_TIMEOUT)
        home.raise_for_status()

        token = _extract_imgbb_auth_token(home.text)
        if token:
            return token

        # Some page versions expose the token on /upload rather than /.
        upload_page = session.get(IMGBB_UPLOAD_PAGE, timeout=IMGBB_TIMEOUT)
        upload_page.raise_for_status()
        token = _extract_imgbb_auth_token(upload_page.text)
        if token:
            return token

    except requests.RequestException as exc:
        raise StorageUploadError(
            "The DropLink image upload could not be initialized. Please try again later."
        ) from exc

    raise StorageUploadError(
        "The image upload could not be initialized. Please try again later."
    )


def upload_to_imgbb(
    file_path: Path,
    filename: str,
    progress_callback: Optional[Callable[[Any], None]] = None,
) -> str:
    """Upload an image through ImgBB's website JSON endpoint (no API key)."""
    size = file_path.stat().st_size
    if size <= 0:
        raise StorageUploadError("Image file is empty.")
    if size > IMGBB_MAX_IMAGE_BYTES:
        raise StorageUploadError(
            f"The image exceeds the supported size limit. File size: {human_size(size)}."
        )

    mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    if not mime_type.startswith("image/"):
        mime_type = "application/octet-stream"

    session = requests.Session()
    session.headers.update(IMGBB_HEADERS)

    try:
        # The same Session carries PHPSESSID and any other cookies from GET to POST.
        auth_token = get_imgbb_auth_token(session)

        with file_path.open("rb") as file_handle:
            fields = {
                "source": (filename, file_handle, mime_type),
                "type": "file",
                "action": "upload",
                "timestamp": str(int(time.time() * 1000)),
                "auth_token": auth_token,
                "expiration": "",
                "nsfw": "0",
            }
            encoder = MultipartEncoder(fields=fields)
            monitor = MultipartEncoderMonitor(encoder, progress_callback)

            response = session.post(
                IMGBB_JSON_URL,
                data=monitor,
                headers={
                    "Content-Type": monitor.content_type,
                    "Accept": "application/json, text/plain, */*",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Origin": "https://imgbb.com",
                    "Referer": IMGBB_HOME,
                    "sec-ch-ua-platform": "\"Android\"",
                    "sec-ch-ua": "\"Not:A-Brand\";v=\"8\", \"Chromium\";v=\"156\", \"Google Chrome\";v=\"156\"",
                    "sec-ch-ua-mobile": "?0",
                    "sec-fetch-site": "same-origin",
                    "sec-fetch-mode": "cors",
                    "sec-fetch-dest": "empty",
                    "priority": "u=1, i",
                },
                timeout=IMGBB_TIMEOUT,
            )

        if response.status_code != 200:
            raise StorageUploadError(
                f"The DropLink image upload service returned an error (HTTP {response.status_code})."
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise StorageUploadError("The DropLink image upload service returned an invalid response.") from exc

        image_data = payload.get("image") if isinstance(payload, dict) else None
        direct_url = image_data.get("url") if isinstance(image_data, dict) else None
        if not isinstance(direct_url, str) or payload.get("status_code") != 200:
            detail = ""
            if isinstance(payload, dict):
                error_data = payload.get("error")
                if isinstance(error_data, dict):
                    detail = str(error_data.get("message") or error_data.get("code") or "")
                elif error_data:
                    detail = str(error_data)
                if not detail:
                    detail = str(payload.get("status_txt") or "")
            raise StorageUploadError("The DropLink image upload failed. Please try again.")

        parsed = urlparse(direct_url)
        host = (parsed.hostname or "").lower()
        allowed_host = (
            host == "ibb.co"
            or host.endswith(".ibb.co")
            or host == "ibb.co.com"
            or host.endswith(".ibb.co.com")
        )
        if parsed.scheme != "https" or not allowed_host:
            raise StorageUploadError("The DropLink server did not receive a valid image link.")

        return direct_url

    except requests.RequestException as exc:
        raise StorageUploadError(
            "The DropLink image upload service is temporarily unavailable."
        ) from exc
    finally:
        session.close()


def _cookie_names(session: requests.Session) -> list[str]:
    """Return cookie names only; never write cookie values to logs."""
    try:
        return sorted({cookie.name for cookie in session.cookies})
    except Exception:
        return []


def _valid_catbox_url(value: str) -> bool:
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    return (
        parsed.scheme == "https"
        and (host == "catbox.moe" or host.endswith(".catbox.moe"))
        and bool(parsed.path)
    )


def upload_to_storage(
    file_path: Path,
    filename: str,
    progress_callback: Optional[Callable[[Any], None]] = None,
) -> tuple[str, bool]:
    """Upload images to ImgBB, regular files to Catbox, and large files to Litterbox.

    For Catbox, this reproduces the successful Reqable request shape:
    - GET the Catbox homepage first and keep its fresh cookies in one Session;
    - POST multipart/form-data to /user/api.php over HTTP/1.1;
    - send the captured Android Chrome headers and repeated form fields;
    - never hard-code PHPSESSID, because it expires and must be refreshed.

    The caller retries once using a completely new Session if the provider fails.
    """
    size = file_path.stat().st_size

    if size <= 0:
        raise StorageUploadError("The selected file is empty.")
    if size > TEMP_STORAGE_LIMIT:
        raise StorageUploadError(
            f"The maximum file size is 1 GB. Your file is {human_size(size)}."
        )

    if is_image_file(filename, file_path) and size <= IMGBB_MAX_IMAGE_BYTES:
        return upload_to_imgbb(file_path, filename, progress_callback), False

    is_temporary = size > REGULAR_STORAGE_LIMIT or (
        filename.lower().endswith(".gif") and size > 20 * 1_000_000
    )
    mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"

    session = requests.Session()
    try:
        if is_temporary:
            # Litterbox has its own API and expiration field; it does not use the
            # Catbox website session or Catbox PHPSESSID.
            session.headers.update(BROWSER_HEADERS)
            fields = [
                ("reqtype", "fileupload"),
                ("time", TEMP_STORAGE_LIFETIME),
            ]
            upload_url = LITTERBOX_UPLOAD_URL
            upload_headers = {"Accept": "*/*"}
        else:
            # Reqable's cookie is session-specific. Obtain a fresh one for every
            # upload instead of reusing an expired value copied from a capture.
            session.headers.update(CATBOX_PAGE_HEADERS)
            try:
                home = session.get(
                    CATBOX_HOME,
                    timeout=(20, 60),
                    allow_redirects=True,
                )
            except requests.RequestException as exc:
                raise StorageUploadError(
                    f"Catbox session request failed: {type(exc).__name__}: {exc}"
                ) from exc

            if home.status_code < 200 or home.status_code >= 400:
                detail = re.sub(r"\s+", " ", home.text or "").strip()[:500]
                raise StorageUploadError(
                    f"Catbox homepage/session request returned HTTP {home.status_code}. "
                    f"Response: {detail or 'empty response'}"
                )

            cookie_names = _cookie_names(session)
            has_php_session = "PHPSESSID" in cookie_names
            logger.info(
                "Catbox preflight complete: status=%s final_url=%s cookie_names=%s php_session=%s",
                home.status_code,
                home.url,
                cookie_names,
                has_php_session,
            )
            if not has_php_session:
                logger.warning(
                    "Catbox homepage did not issue PHPSESSID; continuing because the API may accept anonymous requests without it."
                )

            # Drop navigation-only headers from the homepage GET. Keep the cookie
            # jar intact, then apply only the XHR headers used by the captured POST.
            session.headers.clear()
            session.headers.update(CATBOX_UPLOAD_HEADERS)

            upload_url = CATBOX_UPLOAD_URL
            # These duplicate fields mirror the Reqable capture provided by the
            # user. Both copies intentionally have identical values.
            fields = [
                ("userhash", ""),
                ("reqtype", "fileupload"),
                ("reqtype", "fileupload"),
                ("userhash", ""),
            ]
            upload_headers = dict(CATBOX_UPLOAD_HEADERS)

        with file_path.open("rb") as file_handle:
            multipart_fields = list(fields)
            multipart_fields.append(
                ("fileToUpload", (filename, file_handle, mime_type))
            )
            encoder = MultipartEncoder(fields=multipart_fields)
            monitor = MultipartEncoderMonitor(encoder, progress_callback)
            upload_headers["Content-Type"] = monitor.content_type

            # requests uses urllib3's HTTP/1.1 transport. The same Session is
            # critical: it automatically attaches the newly acquired PHPSESSID.
            response = session.post(
                upload_url,
                data=monitor,
                headers=upload_headers,
                timeout=REQUEST_TIMEOUT,
                allow_redirects=True,
            )

        body = (response.text or "").strip()
        logger.info(
            "%s upload response: HTTP %s; content_type=%s; body=%s",
            "Litterbox" if is_temporary else "Catbox",
            response.status_code,
            response.headers.get("Content-Type", "unknown"),
            re.sub(r"\s+", " ", body)[:500] or "<empty>",
        )

        if response.status_code != 200:
            detail = re.sub(r"\s+", " ", body).strip()[:900]
            service_name = "Litterbox" if is_temporary else "Catbox"
            raise StorageUploadError(
                f"{service_name} returned HTTP {response.status_code}: "
                f"{detail or 'empty response'}"
            )

        # Catbox returns a plain-text URL, not a JSON document.
        match = re.search(r"https?://[^\s\"'<>]+", body)
        if match:
            direct_url = match.group(0).rstrip(".,);]")
            if is_temporary:
                parsed = urlparse(direct_url)
                if parsed.scheme in ("https", "http") and parsed.netloc:
                    return direct_url, True
            elif _valid_catbox_url(direct_url):
                return direct_url, False

        detail = re.sub(r"\s+", " ", body).strip()[:900]
        if not detail:
            detail = "The storage service returned an empty response."
        service_name = "Litterbox" if is_temporary else "Catbox"
        raise StorageUploadError(
            f"{service_name} did not return a valid file URL. Provider response: {detail}"
        )

    except StorageUploadError:
        raise
    except requests.RequestException as exc:
        service_name = "Litterbox" if is_temporary else "Catbox"
        raise StorageUploadError(
            f"{service_name} network error: {type(exc).__name__}: {exc}"
        ) from exc
    finally:
        session.close()


def get_fb_session() -> aiohttp.ClientSession:
    global _fb_session

    if _fb_session is None or _fb_session.closed:
        _fb_session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20)
        )

    return _fb_session


async def close_fb_session():
    if _fb_session is not None and not _fb_session.closed:
        await _fb_session.close()


async def fb_request(method: str, path: str, data: Any = None) -> Any:
    url = f"{FIREBASE_DB_URL}/{path}.json"
    params = {"auth": FIREBASE_DB_SECRET} if FIREBASE_DB_SECRET else None

    try:
        async with get_fb_session().request(
            method, url, params=params, json=data
        ) as response:
            text = await response.text()

            if response.status != 200:
                raise FirebaseError(
                    f"Firebase HTTP {response.status}: {text[:300]}"
                )

            return json.loads(text) if text else None

    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        raise FirebaseError(f"Firebase request failed: {exc}") from exc


def generate_api_key() -> str:
    return API_KEY_PREFIX + secrets.token_hex(20)


async def get_or_create_account(
    user_id: int,
    username: Optional[str] = None,
    first_name: Optional[str] = None,
) -> str:
    """Return the persistent API key for a Telegram user, creating it once."""
    global _account_lock
    if _account_lock is None:
        _account_lock = asyncio.Lock()

    uid = str(int(user_id))
    async with _account_lock:
        record = await fb_request("GET", f"users/{uid}")
        if isinstance(record, dict):
            existing = str(record.get("api_key") or "")
            if API_KEY_RE.fullmatch(existing):
                API_KEY_CACHE[existing] = int(user_id)
                return existing

        api_key = generate_api_key()
        await fb_request("PUT", f"api_keys/{api_key}", int(user_id))
        await fb_request(
            "PUT",
            f"users/{uid}",
            {
                "api_key": api_key,
                "chat_id": int(user_id),
                "username": username or "",
                "first_name": first_name or "",
                "created_at": int(time.time()),
            },
        )
        API_KEY_CACHE[api_key] = int(user_id)
        logger.info("Created API key for Telegram user %s", uid)
        return api_key


async def verify_api_key(api_key: str) -> Optional[int]:
    """key ঠিক হলে মালিকের chat_id, ভুল হলে None। Firebase সমস্যা হলে FirebaseError।"""

    if not api_key or not API_KEY_RE.match(api_key):
        return None

    cached = API_KEY_CACHE.get(api_key)

    if cached is not None:
        return cached

    owner = await fb_request("GET", f"api_keys/{api_key}")

    if isinstance(owner, int) and not isinstance(owner, bool):
        API_KEY_CACHE[api_key] = owner
        return owner

    return None


def extract_api_key(request: web.Request) -> str:
    key = request.headers.get("X-API-Key", "").strip()

    if not key:
        auth = request.headers.get("Authorization", "").strip()

        if auth.lower().startswith("bearer "):
            key = auth[7:].strip()

    if not key:
        key = request.query.get("api_key", "").strip()

    return key


async def process_file(
    local_path: Path,
    filename: str,
    shorten: bool,
    progress_callback: Optional[Callable[[Any], None]] = None,
    on_shortening: Optional[Callable[[], Any]] = None,
    owner_id: Optional[int] = None,
    base_url: Optional[str] = None,
) -> dict[str, Any]:
    """ফাইল আপলোড করে, shorten=True হলে short link বানায়।

    Storage upload fail করলে StorageUploadError raise হবে।
    Short link fail করলে raise হয় না; direct link-ই ফেরত আসে
    এবং `shorten_error`-এ কারণ থাকে।
    """

    direct_url = ""
    is_temporary = False

    for attempt in (1, 2):
        try:
            direct_url, is_temporary = await asyncio.to_thread(
                upload_to_storage, local_path, filename, progress_callback
            )
            break
        except StorageUploadError as exc:
            if attempt == 2:
                raise
            logger.warning("Storage upload failed (attempt 1): %s", exc)
            await asyncio.sleep(3)

    result: dict[str, Any] = {
        "filename": filename,
        "size": local_path.stat().st_size,
        "temporary": is_temporary,
        "expires_in": TEMP_STORAGE_LIFETIME if is_temporary else None,
        "shortened": False,
        "direct_url": direct_url,
        "short_url": None,
        "url": direct_url,
        "shorten_error": None,
    }

    if shorten:
        if on_shortening:
            try:
                await on_shortening()
            except Exception:
                pass

        try:
            short_url = await create_short_link(
                direct_url, filename, owner_id, base_url or get_base_url()
            )
            result["shortened"] = True
            result["short_url"] = short_url
            result["url"] = short_url
        except ShortLinkError as exc:
            logger.warning("Short URL creation failed: %s", exc)
            result["shorten_error"] = str(exc)[:500]

    return result


PLACEHOLDER_KEY = "YOUR_API_KEY"

RESPONSE_EXAMPLE = """{
  "success": true,
  "filename": "photo.jpg",
  "size": 183422,
  "temporary": false,
  "expires_in": null,
  "shortened": true,
  "url": "https://your-app.onrender.com/photo.jpg",
  "short_url": "https://your-app.onrender.com/photo.jpg",
  "direct_url": "https://your-file-host.example/abc123.jpg",
  "shorten_error": null,
  "quota": {"premium": true, "used_today": null, "daily_limit": null},
  "elapsed_seconds": 1.25
}"""


def curl_example(base: str, api_key: str = PLACEHOLDER_KEY) -> str:
    return (
        f'curl -X POST "{base}/api/upload/file" \\\n'
        f'  -H "X-API-Key: {api_key}" \\\n'
        '  -F "file=@photo.jpg" \\\n'
        '  -F "shorten=true"'
    )


def js_example(base: str, api_key: str = PLACEHOLDER_KEY) -> str:
    return (
        "const fd = new FormData();\n"
        'fd.append("file", fileInput.files[0]);\n'
        'fd.append("shorten", "true"); // false = direct link\n\n'
        f'const res = await fetch("{base}/api/upload/file", {{\n'
        '  method: "POST",\n'
        f'  headers: {{ "X-API-Key": "{api_key}" }},\n'
        '  body: fd\n'
        '});\n'
        'const data = await res.json();\n'
        'console.log(data.url);'
    )


def py_example(base: str, api_key: str = PLACEHOLDER_KEY) -> str:
    return (
        "import requests\n\n"
        f'url = "{base}/api/upload/file"\n'
        f'headers = {{"X-API-Key": "{api_key}"}}\n'
        'with open("photo.jpg", "rb") as f:\n'
        '    r = requests.post(\n'
        '        url,\n'
        '        headers=headers,\n'
        '        files={"file": f},\n'
        '        data={"shorten": "true"},\n'
        '        timeout=1200,\n'
        '    )\n'
        'print(r.json()["url"])'
    )


def render_index_html(base: str) -> str:
    safe_base = html.escape(base)
    endpoint = html.escape(base.rstrip("/") + "/api/upload/file")
    curl_code = html.escape(curl_example(base))
    js_code = html.escape(js_example(base))
    python_code = html.escape(py_example(base))
    response_code = html.escape(RESPONSE_EXAMPLE)
    page = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#f5f8ff">
<title>DropLink — File Hosting</title>
<style>
:root{color-scheme:light;--blue:#2563eb;--blue2:#1d4ed8;--ink:#172033;--muted:#667085;--line:#e5eaf3;--surface:#fff;--soft:#f4f7fc;--green:#07865b;--red:#c93636;}
*{box-sizing:border-box}body{margin:0;background:#f5f7fb;color:var(--ink);font:15px/1.55 Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif}
button,input{font:inherit}button{cursor:pointer}.top{position:sticky;top:0;z-index:5;background:rgba(255,255,255,.92);backdrop-filter:blur(12px);border-bottom:1px solid var(--line)}
.nav{max-width:1080px;margin:auto;padding:14px 20px;display:flex;align-items:center;justify-content:space-between;gap:12px}.brand{display:flex;align-items:center;gap:11px;font-weight:800;font-size:19px;letter-spacing:-.5px}.logo{width:36px;height:36px;border-radius:11px;background:linear-gradient(145deg,#3b82f6,#1d4ed8);display:grid;place-items:center;color:#fff;font-weight:900;box-shadow:0 5px 14px #2563eb35}.nav-right{display:flex;align-items:center;gap:10px}.status{font-size:12px;color:var(--green);font-weight:700;background:#eaf8f1;border-radius:30px;padding:6px 10px}.btn{border:1px solid var(--line);background:#fff;color:var(--ink);border-radius:10px;padding:10px 14px;font-weight:650;display:inline-flex;align-items:center;justify-content:center;gap:8px}.btn:hover{background:#f7f9fd}.btn-primary{background:var(--blue);color:#fff;border-color:var(--blue);box-shadow:0 5px 12px #2563eb25}.btn-primary:hover{background:var(--blue2);color:#fff}.btn:disabled{opacity:.55;cursor:not-allowed}.wrap{max-width:900px;margin:44px auto;padding:0 20px}.intro{text-align:center;margin-bottom:26px}.eyebrow{color:var(--blue);font-size:12px;font-weight:800;letter-spacing:1.4px;text-transform:uppercase}.intro h1{font-size:clamp(28px,5vw,42px);letter-spacing:-1.5px;line-height:1.15;margin:10px 0}.intro p{color:var(--muted);margin:0}.panel{background:var(--surface);border:1px solid var(--line);border-radius:18px;padding:24px;box-shadow:0 12px 38px #10264b0a}.drop{border:1.7px dashed #b9c9e4;background:#f8faff;border-radius:15px;padding:36px 18px;text-align:center;transition:.18s}.drop.drag{background:#edf4ff;border-color:var(--blue)}.upload-icon{width:54px;height:54px;background:#e8f0ff;color:var(--blue);border-radius:16px;display:grid;place-items:center;margin:0 auto 12px}.drop h2{font-size:18px;margin:0 0 5px}.muted{color:var(--muted)}.small{font-size:12px}.fileline{margin-top:13px;font-size:13px;color:#344054;overflow-wrap:anywhere}.controls{display:grid;grid-template-columns:1fr auto;gap:12px;align-items:end;margin-top:19px}.field label{display:block;font-size:13px;font-weight:700;margin-bottom:7px}.field input{width:100%;border:1px solid #d8deea;background:#fff;padding:12px 13px;border-radius:10px;outline:none}.field input:focus{border-color:#78a5ff;box-shadow:0 0 0 3px #2563eb17}.key-help{margin-top:7px;font-size:12px;color:var(--muted)}.key-help code{color:#334155}.options{display:flex;align-items:center;gap:8px;margin-top:16px;color:#475467;font-size:13px}.options input{accent-color:var(--blue);width:16px;height:16px}.progress-wrap{margin-top:18px;display:none}.progress-top{display:flex;justify-content:space-between;font-size:12px;color:#475467;margin-bottom:7px}.bar{height:8px;border-radius:9px;background:#e9edf5;overflow:hidden}.bar>span{display:block;height:100%;width:0;background:linear-gradient(90deg,#60a5fa,#2563eb);transition:width .15s}.result{display:none;margin-top:18px;border:1px solid #ccebdd;background:#f2fbf6;border-radius:13px;padding:15px}.result h3{margin:0 0 10px;color:#08734f;font-size:15px}.result-row{display:flex;gap:8px;align-items:center;margin-top:8px}.result-row input{min-width:0;flex:1;border:1px solid #dce9e2;border-radius:8px;padding:9px;background:#fff;color:#194b3a;font-size:12px}.copy{padding:9px 11px;border-radius:8px;font-size:12px}.error{display:none;margin-top:15px;padding:12px;border:1px solid #f0cccc;background:#fff6f6;color:var(--red);border-radius:10px;font-size:13px;overflow-wrap:anywhere}.foot{text-align:center;color:#98a2b3;font-size:12px;margin:20px 0 34px}.overlay{display:none;position:fixed;inset:0;background:#10182880;z-index:20;padding:20px;overflow:auto}.modal{max-width:850px;margin:35px auto;background:#fff;border-radius:17px;box-shadow:0 24px 80px #10182835;overflow:hidden}.modal-head{display:flex;justify-content:space-between;align-items:center;padding:18px 22px;border-bottom:1px solid var(--line);position:sticky;top:0;background:#fff}.modal-head h2{margin:0;font-size:18px}.modal-body{padding:20px 22px}.doc-block{border:1px solid var(--line);border-radius:12px;margin:13px 0;overflow:hidden}.doc-title{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:10px 13px;background:#f8faff;font-weight:750;font-size:13px}.doc-block pre{margin:0;padding:14px;background:#111827;color:#e5edff;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;font:12px/1.6 ui-monospace,SFMono-Regular,Consolas,monospace}.doc-text{padding:13px;color:#475467;font-size:13px}.endpoint{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.endpoint code{background:#eef4ff;padding:7px 9px;border-radius:7px;overflow-wrap:anywhere}.tag{display:inline-block;padding:3px 8px;background:#eaf1ff;color:#1d4ed8;border-radius:20px;font-size:11px;font-weight:800}.close{font-size:22px;line-height:1;padding:5px 9px}.hidden-input{display:none!important}@media(max-width:650px){.wrap{margin:28px auto}.panel{padding:16px}.controls{grid-template-columns:1fr}.controls .btn{width:100%}.status{display:none}.drop{padding:28px 12px}.modal{margin:0 auto}.overlay{padding:10px}.modal-body{padding:14px}.nav{padding:12px 15px}}
</style>
</head>
<body>
<header class="top"><div class="nav"><div class="brand"><div class="logo">D</div><span>DropLink</span></div><div class="nav-right"><span class="status">● Service online</span><button class="btn" id="settingsBtn" type="button">⚙ Settings & API Docs</button></div></div></header>
<main class="wrap">
<section class="intro"><div class="eyebrow">Simple · Fast · Direct</div><h1>Upload and share files</h1><p>Upload a file and get a shareable link in a few steps.</p></section>
<section class="panel">
<div class="drop" id="dropZone"><div class="upload-icon"><svg width="27" height="27" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 16V4m0 0L7 9m5-5 5 5"/><path d="M20 16.5v2A1.5 1.5 0 0 1 18.5 20h-13A1.5 1.5 0 0 1 4 18.5v-2"/></svg></div><h2>Choose a file to upload</h2><p class="muted small">Select a file or drag and drop it here · Maximum size: 1 GB</p><button class="btn btn-primary" id="chooseBtn" type="button">Choose file</button><input id="fileInput" class="hidden-input" type="file"><div class="fileline" id="fileName">No file selected</div></div>
<div class="controls"><div class="field"><label for="apiKey">Your API Key</label><input id="apiKey" type="password" autocomplete="off" placeholder="Get your API key from the DropLink Telegram bot"><div class="key-help">Use <code>/key</code> in the Telegram bot to get your key.</div></div><button class="btn btn-primary" id="uploadBtn" type="button" disabled>Upload file ↗</button></div>
<label class="options"><input type="checkbox" id="shorten" checked> Create a DropLink short URL when available</label>
<div class="progress-wrap" id="progressWrap"><div class="progress-top"><span id="progressLabel">Preparing upload…</span><strong id="progressPct">0%</strong></div><div class="bar"><span id="progressBar"></span></div></div>
<div class="error" id="errorBox"></div>
<div class="result" id="resultBox"><h3>✓ Upload completed</h3><div class="muted small">Share link</div><div class="result-row"><input id="shareUrl" readonly><button class="btn copy" data-copy-target="shareUrl" type="button">Copy</button></div><div class="muted small" style="margin-top:12px">Direct file link</div><div class="result-row"><input id="directUrl" readonly><button class="btn copy" data-copy-target="directUrl" type="button">Copy</button></div></div>
</section>
<div class="foot">DropLink File Server · <a href="/health" style="color:#667085">System status</a></div>
</main>
<div class="overlay" id="settingsOverlay" role="dialog" aria-modal="true" aria-labelledby="settingsTitle"><section class="modal"><div class="modal-head"><h2 id="settingsTitle">Settings & API Documentation</h2><button class="btn close" id="closeSettings" type="button" aria-label="Close">×</button></div><div class="modal-body"><p class="muted" style="margin-top:0">Use the API key issued by the Telegram bot. Keep it private. API authentication supports the header, Bearer token, or query parameter.</p><div class="endpoint"><span class="tag">POST</span><code>__ENDPOINT__</code><button class="btn copy" id="copyEndpoint" type="button">Copy endpoint</button></div><div class="doc-block"><div class="doc-title"><span>Authentication & request</span><button class="btn copy" data-copy-text="X-API-Key: YOUR_API_KEY&#10;Content-Type: multipart/form-data&#10;Form field: file (required)&#10;Optional: shorten=true or false" type="button">Copy</button></div><div class="doc-text">Header: <code>X-API-Key: YOUR_API_KEY</code> or <code>Authorization: Bearer YOUR_API_KEY</code><br>Body: <code>multipart/form-data</code> with <code>file</code>. Optional <code>shorten=true|false</code>. Alternate endpoint: <code>POST __BASE_URL__/api/upload</code>.</div></div><div class="doc-block"><div class="doc-title"><span>cURL example</span><button class="btn copy" data-copy-source="curlCode" type="button">Copy</button></div><pre id="curlCode">__CURL_CODE__</pre></div><div class="doc-block"><div class="doc-title"><span>JavaScript example</span><button class="btn copy" data-copy-source="jsCode" type="button">Copy</button></div><pre id="jsCode">__JS_CODE__</pre></div><div class="doc-block"><div class="doc-title"><span>Python example</span><button class="btn copy" data-copy-source="pythonCode" type="button">Copy</button></div><pre id="pythonCode">__PYTHON_CODE__</pre></div><div class="doc-block"><div class="doc-title"><span>Success response structure</span><button class="btn copy" data-copy-source="responseCode" type="button">Copy</button></div><pre id="responseCode">__RESPONSE_CODE__</pre></div><button class="btn btn-primary" id="copyAllDocs" type="button" style="width:100%;margin-top:8px">Copy all API documentation</button><p class="muted small">Maximum individual file size: 1 GB. Files routed to temporary storage expire after 72 hours. <code>GET /health</code> checks the service.</p></div></section></div>
<script>
(() => {
 const fileInput=document.getElementById('fileInput'), chooseBtn=document.getElementById('chooseBtn'), uploadBtn=document.getElementById('uploadBtn'), dropZone=document.getElementById('dropZone');
 const fileName=document.getElementById('fileName'), progressWrap=document.getElementById('progressWrap'), progressBar=document.getElementById('progressBar'), progressPct=document.getElementById('progressPct'), progressLabel=document.getElementById('progressLabel');
 const errorBox=document.getElementById('errorBox'), resultBox=document.getElementById('resultBox'), apiKey=document.getElementById('apiKey');
 const baseUrl=__BASE_JSON__, endpoint=baseUrl+'/api/upload/file'; let selectedFile=null;
 function chooseFile(file){ selectedFile=file||null; fileName.textContent=selectedFile?`${selectedFile.name} · ${(selectedFile.size/1e6).toFixed(2)} MB`:'No file selected'; uploadBtn.disabled=!selectedFile; errorBox.style.display='none'; resultBox.style.display='none'; }
 chooseBtn.addEventListener('click',()=>fileInput.click()); dropZone.addEventListener('click',e=>{if(e.target===dropZone||e.target.closest('.upload-icon')||e.target.closest('h2')||e.target.closest('p'))fileInput.click();});
 fileInput.addEventListener('change',()=>chooseFile(fileInput.files[0]));
 ['dragenter','dragover'].forEach(evt=>dropZone.addEventListener(evt,e=>{e.preventDefault();dropZone.classList.add('drag');}));
 ['dragleave','drop'].forEach(evt=>dropZone.addEventListener(evt,e=>{e.preventDefault();dropZone.classList.remove('drag');}));
 dropZone.addEventListener('drop',e=>chooseFile(e.dataTransfer.files[0]));
 uploadBtn.addEventListener('click',()=>{
   if(!selectedFile)return; const key=apiKey.value.trim(); if(!key){errorBox.textContent='Enter your API key first. Get it from the Telegram bot using /key.';errorBox.style.display='block';apiKey.focus();return;}
   if(selectedFile.size>1000000000){errorBox.textContent='The maximum file size is 1 GB.';errorBox.style.display='block';return;}
   const fd=new FormData();fd.append('file',selectedFile,selectedFile.name);fd.append('shorten',document.getElementById('shorten').checked?'true':'false');
   const xhr=new XMLHttpRequest();xhr.open('POST',endpoint,true);xhr.setRequestHeader('X-API-Key',key);xhr.timeout=1200000;
   uploadBtn.disabled=true;progressWrap.style.display='block';errorBox.style.display='none';resultBox.style.display='none';progressBar.style.width='0%';progressPct.textContent='0%';progressLabel.textContent='Uploading…';
   xhr.upload.onprogress=e=>{if(e.lengthComputable){const pct=Math.round(e.loaded/e.total*100);progressBar.style.width=pct+'%';progressPct.textContent=pct+'%';progressLabel.textContent=pct>=100?'Processing on server…':'Uploading file…';}};
   xhr.onload=()=>{uploadBtn.disabled=false;let data={};try{data=JSON.parse(xhr.responseText||'{}')}catch(_){data={error:xhr.responseText||'Invalid server response'}}
     if(xhr.status>=200&&xhr.status<300&&data.success){progressBar.style.width='100%';progressPct.textContent='100%';progressLabel.textContent='Completed';document.getElementById('shareUrl').value=data.url||data.direct_url||'';document.getElementById('directUrl').value=data.direct_url||'';resultBox.style.display='block';}
     else{errorBox.textContent=data.error||data.message||`Upload failed (HTTP ${xhr.status}).`;errorBox.style.display='block';progressLabel.textContent='Upload failed';}}
   ;xhr.onerror=()=>{uploadBtn.disabled=false;errorBox.textContent='Network error. Check the server and try again.';errorBox.style.display='block';progressLabel.textContent='Upload failed';};
   xhr.ontimeout=()=>{uploadBtn.disabled=false;errorBox.textContent='The upload request timed out. Please try again.';errorBox.style.display='block';};xhr.send(fd);
 });
 async function copyText(value,button){try{await navigator.clipboard.writeText(value);const old=button.textContent;button.textContent='Copied ✓';setTimeout(()=>button.textContent=old,1300);}catch(_){const ta=document.createElement('textarea');ta.value=value;document.body.appendChild(ta);ta.select();document.execCommand('copy');ta.remove();button.textContent='Copied ✓';setTimeout(()=>button.textContent='Copy',1300);}}
 document.querySelectorAll('[data-copy-target]').forEach(b=>b.addEventListener('click',()=>copyText(document.getElementById(b.dataset.copyTarget).value,b)));
 document.querySelectorAll('[data-copy-source]').forEach(b=>b.addEventListener('click',()=>copyText(document.getElementById(b.dataset.copySource).textContent,b)));
 document.querySelectorAll('[data-copy-text]').forEach(b=>b.addEventListener('click',()=>copyText(b.dataset.copyText,b)));
 document.getElementById('copyEndpoint').addEventListener('click',e=>copyText(endpoint,e.currentTarget));
 const overlay=document.getElementById('settingsOverlay');document.getElementById('settingsBtn').addEventListener('click',()=>overlay.style.display='block');document.getElementById('closeSettings').addEventListener('click',()=>overlay.style.display='none');overlay.addEventListener('click',e=>{if(e.target===overlay)overlay.style.display='none';});document.addEventListener('keydown',e=>{if(e.key==='Escape')overlay.style.display='none';});
 document.getElementById('copyAllDocs').addEventListener('click',e=>{const all=[`DropLink API Documentation\nBase URL: ${baseUrl}\nUpload endpoint: ${endpoint}\nMethod: POST\nAuthentication: X-API-Key: YOUR_API_KEY\nBody: multipart/form-data; file is required; shorten=true|false is optional`,`cURL\n${document.getElementById('curlCode').textContent}`,`JavaScript\n${document.getElementById('jsCode').textContent}`,`Python\n${document.getElementById('pythonCode').textContent}`,`Success response\n${document.getElementById('responseCode').textContent}`].join('\n\n');copyText(all,e.currentTarget);});
})();
</script>
</body></html>"""
    replacements = {
        "__BASE_URL__": safe_base,
        "__ENDPOINT__": endpoint,
        "__CURL_CODE__": curl_code,
        "__JS_CODE__": js_code,
        "__PYTHON_CODE__": python_code,
        "__RESPONSE_CODE__": response_code,
        "__BASE_JSON__": json.dumps(base.rstrip("/")),
    }
    for marker, value in replacements.items():
        page = page.replace(marker, value)
    return page


CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, X-API-Key, Authorization, Accept",
    "Access-Control-Max-Age": "86400",
}


def json_error(message: str, status: int) -> web.Response:
    return web.json_response(
        {"success": False, "error": message},
        status=status,
        dumps=lambda data: json.dumps(data, ensure_ascii=False),
    )


@web.middleware
async def main_middleware(request: web.Request, handler):
    global SEEN_BASE_URL
    seen = request_base_url(request)
    if seen:
        SEEN_BASE_URL = seen

    if request.method == "OPTIONS":
        response: web.StreamResponse = web.Response(status=204)
    else:
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            if request.path.startswith("/api/"):
                response = json_error(exc.text or exc.reason, exc.status)
            else:
                response = exc
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unhandled server error")
            response = json_error("Internal server error", 500)

    for key, value in CORS_HEADERS.items():
        response.headers[key] = value
    return response


async def handle_index(request: web.Request) -> web.Response:
    base = get_base_url() or request_base_url(request) or "https://YOUR-APP.onrender.com"
    return web.Response(text=render_index_html(base), content_type="text/html")


async def handle_health(request: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "time": int(time.time())})


def get_upload_semaphore() -> asyncio.Semaphore:
    global upload_semaphore
    if upload_semaphore is None:
        upload_semaphore = asyncio.Semaphore(MAX_CONCURRENT_UPLOADS)
    return upload_semaphore


async def handle_api_upload(request: web.Request) -> web.Response:
    api_key = extract_api_key(request)
    if not api_key:
        raise web.HTTPUnauthorized(
            text="API key required. Get your key from the Telegram bot with /start and send it in the X-API-Key header."
        )

    try:
        owner_id = await verify_api_key(api_key)
    except FirebaseError as exc:
        logger.error("API key verification failed: %s", exc)
        return json_error(
            "The DropLink service is temporarily unavailable. Please try again later.", 503
        )

    if owner_id is None:
        raise web.HTTPUnauthorized(text="The API key is invalid.")

    # Quota/premium/admin/ban checks have been removed. The old quota response
    # fields remain in the success body and indicate unlimited usage.
    return await api_upload_body(request, owner_id, dict(UNLIMITED_QUOTA))


async def api_upload_body(
    request: web.Request, owner_id: int, quota: dict[str, Any]
) -> web.Response:
    if not request.content_type.startswith("multipart/"):
        raise web.HTTPBadRequest(
            text="Send multipart/form-data with the file in the `file` field."
        )

    started = time.monotonic()
    async with get_upload_semaphore():
        with tempfile.TemporaryDirectory(prefix="droplink_api_") as temp_dir:
            local_path: Optional[Path] = None
            filename = ""
            size = 0
            fields: dict[str, str] = {}

            try:
                reader = await request.multipart()
            except Exception as exc:
                raise web.HTTPBadRequest(text="Invalid multipart request") from exc

            while True:
                part = await reader.next()
                if part is None:
                    break

                if part.filename and local_path is None:
                    filename = safe_filename(part.filename)
                    local_path = Path(temp_dir) / filename
                    with local_path.open("wb") as handle:
                        while True:
                            chunk = await part.read_chunk(1024 * 1024)
                            if not chunk:
                                break
                            size += len(chunk)
                            if size > TEMP_STORAGE_LIMIT:
                                raise web.HTTPRequestEntityTooLarge(
                                    max_size=TEMP_STORAGE_LIMIT,
                                    actual_size=size,
                                    text="The maximum file size is 1 GB.",
                                )
                            handle.write(chunk)
                else:
                    name = part.name or ""
                    fields[name] = (await part.text())[:200]

            if local_path is None or size == 0:
                raise web.HTTPBadRequest(
                    text="Provide a non-empty file in the `file` field."
                )

            shorten = parse_bool(
                request.query.get("shorten", fields.get("shorten")),
                DEFAULT_SHORTEN,
            )
            logger.info(
                "API upload: user=%s %s (%s) shorten=%s",
                owner_id, filename, human_size(size), shorten,
            )

            try:
                result = await process_file(
                    local_path,
                    filename,
                    shorten,
                    owner_id=owner_id,
                    base_url=get_base_url() or request_base_url(request),
                )
            except StorageUploadError as exc:
                logger.warning("API upload failed: %s", exc)
                # Surface the upstream provider's status/body so the client can
                # distinguish Catbox rejection from a DropLink/hosting network error.
                return json_error(f"Upload failed: {str(exc)[:1200]}", 502)

    result["success"] = True
    result["quota"] = quota
    result["elapsed_seconds"] = round(time.monotonic() - started, 2)
    return web.json_response(
        result, dumps=lambda data: json.dumps(data, ensure_ascii=False)
    )


async def handle_short_redirect(request: web.Request) -> web.Response:
    slug = request.match_info["slug"]
    try:
        target = await resolve_short_link(slug)
    except FirebaseError as exc:
        logger.error("Short-link lookup failed: %s", exc)
        raise web.HTTPServiceUnavailable(
            text="The DropLink service is temporarily unavailable. Please try again later."
        ) from exc
    if not target:
        raise web.HTTPNotFound(text="This DropLink URL was not found or has expired.")
    raise web.HTTPFound(target)


def create_app() -> web.Application:
    app = web.Application(
        middlewares=[main_middleware],
        client_max_size=TEMP_STORAGE_LIMIT + 10_000_000,
    )
    app.router.add_get("/", handle_index)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/ping", handle_health)
    app.router.add_post("/api/upload/file", handle_api_upload)
    app.router.add_post("/api/upload", handle_api_upload)
    app.router.add_get("/{slug}", handle_short_redirect)
    return app


def user_shorten_enabled(user_id: Optional[int]) -> bool:
    return DEFAULT_SHORTEN if user_id is None else USER_SHORTEN.get(user_id, DEFAULT_SHORTEN)


def main_keyboard(shorten: bool):
    short_label = f"{BTN_SHORT_PREFIX}: {'ON ✅' if shorten else 'OFF ❌'}"
    return [
        [Button.text(BTN_UPLOAD, resize=True), Button.text(BTN_UPLOAD_IMAGE, resize=True)],
        [Button.text(BTN_DOCS, resize=True)],
        [Button.text(BTN_KEY, resize=True), Button.text(short_label, resize=True)],
    ]


async def edit_status(status: Any, text: str) -> None:
    try:
        await status.edit(text, link_preview=False)
    except Exception as exc:
        logger.debug("Could not update Telegram status: %s", exc)


def build_progress_callback(status: Any, phase: str) -> Callable[[int, int], None]:
    loop = asyncio.get_running_loop()
    last_update = 0.0

    def callback(current: int, total: int) -> None:
        nonlocal last_update
        now = time.monotonic()
        if total <= 0 or (now - last_update < PROGRESS_UPDATE_SECONDS and current < total):
            return
        last_update = now
        percent = min(100, int((current / total) * 100))
        message = f"{phase}\n\n{percent}% · {human_size(current)} / {human_size(total)}"
        loop.create_task(edit_status(status, message))

    return callback


def build_thread_progress_callback(status: Any) -> Callable[[Any], None]:
    loop = asyncio.get_running_loop()
    last_update = [0.0]

    def callback(monitor: MultipartEncoderMonitor) -> None:
        now = time.monotonic()
        if now - last_update[0] < PROGRESS_UPDATE_SECONDS and monitor.bytes_read < monitor.len:
            return
        last_update[0] = now
        total = monitor.len or 0
        current = min(monitor.bytes_read, total)
        percent = min(100, int((current / total) * 100)) if total else 0
        message = (
            "☁️ Uploading file...\n\n"
            f"{percent}% · {human_size(current)} / {human_size(total)}"
        )
        asyncio.run_coroutine_threadsafe(edit_status(status, message), loop)

    return callback


async def ensure_account_key(event: Any) -> Optional[str]:
    try:
        sender = await event.get_sender()
        return await get_or_create_account(
            event.sender_id,
            getattr(sender, "username", None),
            getattr(sender, "first_name", None),
        )
    except FirebaseError as exc:
        logger.error("API key lookup/creation failed: %s", exc)
        return None


def api_key_message(api_key: Optional[str]) -> str:
    if not api_key:
        return "⚠️ Your API key is temporarily unavailable. Please try again later."
    return (
        "🔑 **Your API key**\n"
        f"`{api_key}`\n\n"
        "Keep this key private. Use it in the `X-API-Key` header for API requests.\n"
        "See 📚 API Docs for examples."
    )


async def show_start(event: Any) -> None:
    api_key = await ensure_account_key(event)
    await event.respond(
        "☁️ **DropLink File Server**\n\n"
        "Send a file, image, video, PDF or ZIP to get a shareable link.\n\n"
        "• Maximum file size: 1 GB\n"
        "• Files above 200 MB use temporary links (72 hours)\n"
        "• Short URL can be turned ON or OFF\n"
        "• No daily upload quota\n\n"
        + api_key_message(api_key)
        + "\n\nChoose an option below.",
        buttons=main_keyboard(user_shorten_enabled(event.sender_id)),
        parse_mode="md",
        link_preview=False,
    )


async def show_api_key(event: Any) -> None:
    api_key = await ensure_account_key(event)
    await event.respond(
        api_key_message(api_key),
        buttons=main_keyboard(user_shorten_enabled(event.sender_id)),
        parse_mode="md",
        link_preview=False,
    )


async def show_api_docs(event: Any) -> None:
    api_key = await ensure_account_key(event)
    base = get_base_url() or "https://YOUR-APP.onrender.com"
    text = (
        "📚 **DropLink Server API**\n\n"
        f"Base URL: `{base}`\n"
        f"Upload: `POST {base}/api/upload/file`\n\n"
        f"API key: `{api_key or PLACEHOLDER_KEY}`\n\n"
        "Authentication: `X-API-Key`, Bearer token, or `api_key` query parameter.\n"
        "Request: `multipart/form-data` with `file`; optional `shorten=true|false`.\n"
        "Maximum file size: 1 GB. `GET /health` checks service status.\n\n"
        "**cURL**\n```bash\n" + curl_example(base, api_key or PLACEHOLDER_KEY) + "\n```\n"
        "**Python**\n```python\n" + py_example(base, api_key or PLACEHOLDER_KEY) + "\n```"
    )
    await event.respond(
        text,
        parse_mode="md",
        link_preview=False,
        buttons=main_keyboard(user_shorten_enabled(event.sender_id)),
    )


async def toggle_shorten(event: Any) -> None:
    user_id = event.sender_id
    enabled = not user_shorten_enabled(user_id)
    if user_id is not None:
        USER_SHORTEN[user_id] = enabled
    await event.respond(
        "🔗 Short URL is now " + ("ON ✅ — you will receive a DropLink short URL." if enabled
                                  else "OFF ❌ — you will receive a direct file link."),
        buttons=main_keyboard(enabled),
    )


async def handle_upload_message(event: Any) -> None:
    message = event.message
    user_id = event.sender_id
    if message is None or message.file is None or user_id is None:
        return

    filename = get_message_filename(message)
    advertised_size = file_size_from_message(message)
    if advertised_size and advertised_size > TEMP_STORAGE_LIMIT:
        await event.respond(
            "❌ The maximum file size is 1 GB.\n"
            f"Your file: {human_size(advertised_size)}"
        )
        return

    async with get_upload_semaphore():
        status = await event.respond("📥 File received. Downloading from Telegram...")
        try:
            with tempfile.TemporaryDirectory(prefix="droplink_bot_") as temp_dir:
                local_path = Path(temp_dir) / filename
                await message.download_media(
                    file=str(local_path),
                    progress_callback=build_progress_callback(status, "📥 Downloading from Telegram..."),
                )
                if not local_path.exists():
                    raise RuntimeError("The file could not be downloaded from Telegram.")
                actual_size = local_path.stat().st_size
                if actual_size <= 0:
                    raise StorageUploadError("The downloaded file is empty.")
                if actual_size > TEMP_STORAGE_LIMIT:
                    raise StorageUploadError("The maximum file size is 1 GB.")

                shorten = user_shorten_enabled(user_id)
                await edit_status(
                    status,
                    "☁️ Uploading through DropLink...\n"
                    f"📄 {filename}\n📦 {human_size(actual_size)}",
                )

                async def on_shortening():
                    await edit_status(status, "🔗 Creating your DropLink short URL...")

                result = await process_file(
                    local_path,
                    filename,
                    shorten,
                    progress_callback=build_thread_progress_callback(status),
                    on_shortening=on_shortening,
                    owner_id=user_id,
                    base_url=get_base_url(),
                )

            expiry = "\n⏳ This temporary link is available for 72 hours." if result["temporary"] else ""
            if shorten and not result["shortened"]:
                await edit_status(
                    status,
                    "⚠️ File uploaded, but short-link creation failed.\n\n"
                    f"📄 {filename}\n📦 {human_size(actual_size)}\n"
                    f"🔗 Direct link: {result['direct_url']}{expiry}",
                )
            else:
                await edit_status(
                    status,
                    "✅ Your link is ready!\n\n"
                    f"📄 {filename}\n📦 {human_size(actual_size)}\n"
                    f"🔗 {result['url']}{expiry}\n\nCopy and share your link.",
                )
        except FloodWaitError as exc:
            logger.warning("Telegram FloodWait: %s seconds", exc.seconds)
            await edit_status(status, f"⏳ Telegram requested a pause. Try again in {exc.seconds} seconds.")
        except (StorageUploadError, ShortLinkError):
            logger.exception("Telegram file upload failed")
            await edit_status(status, "❌ The upload could not be completed. Please try again later.")
        except Exception:
            logger.exception("Could not process Telegram media")
            await edit_status(status, "❌ The file could not be processed. Please try again later.")


async def handle_incoming_message(event: Any) -> None:
    try:
        message = event.message
        if message is None:
            return
        raw_text = (event.raw_text or "").strip()
        command = raw_text.split(maxsplit=1)[0].lower().split("@", 1)[0] if raw_text else ""

        if command in ("/start", "/help"):
            await show_start(event)
            return
        if command in ("/key",) or raw_text == BTN_KEY:
            await show_api_key(event)
            return
        if command in ("/docs",) or raw_text == BTN_DOCS:
            await show_api_docs(event)
            return
        if command in ("/upload",) or raw_text == BTN_UPLOAD:
            await event.respond(
                "📤 Send any file, image or video.",
                buttons=main_keyboard(user_shorten_enabled(event.sender_id)),
            )
            return
        if raw_text == BTN_UPLOAD_IMAGE:
            await event.respond(
                "🖼 Send an image file (JPG, PNG, GIF, WEBP, etc.).",
                buttons=main_keyboard(user_shorten_enabled(event.sender_id)),
            )
            return
        if raw_text.startswith(BTN_SHORT_PREFIX):
            await toggle_shorten(event)
            return
        if message.media:
            await handle_upload_message(event)
            return
        if raw_text and not raw_text.startswith("/"):
            await event.respond(
                "Send a file or use /start, /key, or /docs.",
                buttons=main_keyboard(user_shorten_enabled(event.sender_id)),
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Unhandled Telegram message error")
        try:
            await event.respond("⚠️ Something went wrong. Please try again.")
        except Exception:
            pass


async def run_bot_forever() -> None:
    """Reconnect the Telegram bot when its connection is interrupted."""
    while True:
        client: Optional[TelegramClient] = None
        try:
            client = TelegramClient(
                SESSION_NAME,
                API_ID,
                API_HASH,
                connection_retries=10,
                retry_delay=3,
            )
            await client.start(bot_token=BOT_TOKEN)
            me = await client.get_me()
            logger.info("Telegram bot started as @%s", getattr(me, "username", "unknown"))
            client.add_event_handler(handle_incoming_message, events.NewMessage(incoming=True))
            await client.run_until_disconnected()
            logger.warning("Telegram bot disconnected; reconnecting")
        except asyncio.CancelledError:
            raise
        except FloodWaitError as exc:
            wait_seconds = int(exc.seconds) + 2
            logger.warning("Telegram startup FloodWait: sleeping %s seconds", wait_seconds)
            await asyncio.sleep(wait_seconds)
        except Exception:
            logger.exception("Telegram bot crashed; retrying in 15 seconds")
            await asyncio.sleep(15)
        finally:
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:
                    pass
        await asyncio.sleep(5)


async def main() -> None:
    missing = [
        name for name, value in (
            ("BOT_TOKEN", BOT_TOKEN),
            ("API_HASH", API_HASH),
            ("FIREBASE_DB_URL", FIREBASE_DB_URL),
        ) if not value
    ]
    if BOT_TOKEN == "PASTE_NEW_BOT_TOKEN_HERE":
        missing.append("BOT_TOKEN (paste a newly generated token into server.py)")
    if API_HASH == "PASTE_TELEGRAM_API_HASH_HERE":
        missing.append("API_HASH (paste the Telegram API hash into server.py)")
    if not API_ID:
        missing.append("API_ID")
    if missing:
        raise RuntimeError("Required hardcoded configuration is missing: " + ", ".join(missing))

    runner = web.AppRunner(create_app(), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    logger.info("DropLink API listening on port %s", PORT)

    bot_task = asyncio.create_task(run_bot_forever(), name="telegram-bot")
    try:
        await asyncio.Event().wait()
    finally:
        bot_task.cancel()
        await asyncio.gather(bot_task, return_exceptions=True)
        await close_fb_session()
        await runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Server stopped")
