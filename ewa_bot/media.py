"""Media input collection: direct uploads and pasted URLs.

Two input kinds, handled separately (``01_sources.md`` §5):

* **Direct uploads** appear in ``message.attachments`` as Discord CDN URLs — always
  real files. Fetch the bytes and analyse them; sniffing is optional (the CDN URL is a
  known file).
* **Pasted URLs** arrive in ``message.content`` and are *not* attachments. Discord does
  not classify them, so this is heuristic: a small host **blocklist** rejects a few known
  non-media/spam/social hosts fast, then the actual bytes are sniffed — the URL extension
  is unreliable (``convert.avif?url=…mp4`` serves AVIF, ``01_sources.md`` §5 gotcha), so
  the sniff is the real filter. Fetches are also gated by an SSRF guard below: only
  http(S) and hosts that do not resolve to internal/private ranges are contacted.

Both paths are unified into :class:`scan.MediaItem` and run through the same analysis.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from dataclasses import dataclass
from typing import Optional

from discord import Attachment, Message

from .scan import MediaItem

logger = logging.getLogger(__name__)

URL_RE = re.compile(
    r"(?P<scheme>https?)://(?P<host>[^/]+)(?P<path>/[^\s\x20\"']+)?", re.IGNORECASE
)

# Host blocklist (suffix match). This is a *blocklist*, not an allow-list: the set of
# media providers is unbounded and growing, so we reject a few known non-media/spam/social
# hosts fast and let the sniff do the real filtering (``04_architecture.md`` §5). Anything
# not on this list is still subject to the SSRF guard + sniff below.
HOST_BLOCKLIST: frozenset[str] = frozenset(
    {
        "youtube.com",
        "youtu.be",
        "google.com",
        "facebook.com",
        "fb.com",
        "twitter.com",
        "x.com",
        "instagram.com",
        "tiktok.com",
        "github.com",
        "pinterest.com",
        "reddit.com",
    }
)

# Content-types we are willing to analyse. Everything else (HTML/text/json/xml) is
# rejected after a HEAD/GET-header probe.
MEDIA_CONTENT_TYPES: frozenset[str] = frozenset(
    {
        "image/gif",
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/avif",
        "video/mp4",
        "video/x-mat4",
        "video/x-matroska",
        "video/webm",
        "video/x-flv",
        "video/quicktime",
        "video/x-ms-wmv",
        "audio/mpeg",
        "audio/mp4",
    }
)

# First-byte magic markers for image/video files (defence-in-depth if a server omits
# or misreports the Content-Type).
_MAGIC: dict[bytes, str] = {
    b"GIF87a": "image/gif",
    b"GIF89a": "image/gif",
    b"\x89PNG\r\n\x1a\n": "image/png",
    b"\xff\xd8\xff": "image/jpeg",
    b"RIFF": "video/avi",
    b"moov": "video/quicktime",
    b"ftyp": "video/mp4",
    b"WEBP": "image/webp",
}

_MAX_SNIFF_BYTES = 16  # enough to read the magic markers

# Trailing characters that surrounding text (markdown like ``[text](url)``, angle
# brackets, or a sentence) glues onto a URL. rstrip() only trims the *end* of each
# extracted match, so an in-path ``.`` such as ``image.gif`` is untouched.
_URL_TRAILING_PUNCT = "\"'()[]<>{}.,;:!?"


async def collect_media(
    message: Message,
    *,
    http,
    timeout: float = 10.0,
    max_bytes: int = 25 * 1024 * 1024,
) -> list[MediaItem]:
    """Collect every scannable media input on a message.

    Direct uploads are always collected; pasted URLs are sniffed and only returned when
    the fetched bytes look like media. Failures are logged and skipped, never fatal.
    """
    items: list[MediaItem] = []

    for attachment in message.attachments:
        fetched = await _fetch_attachment(
            attachment, timeout=timeout, max_bytes=max_bytes
        )
        if fetched is not None:
            items.append(
                MediaItem(data=fetched, kind="upload", filename=attachment.filename)
            )

    for url in _extract_urls(message.content):
        sniffed = await _sniff_url(url, http=http, timeout=timeout, max_bytes=max_bytes)
        if sniffed is not None:
            items.append(sniffed)

    return items


async def _fetch_attachment(
    attachment: Attachment,
    *,
    timeout: float,
    max_bytes: int,
) -> Optional[bytes]:
    """Fetch a direct-upload's bytes. Returns ``None`` on failure (logged)."""
    try:
        data = await attachment.read(use_cached=False)
    except Exception as exc:  # noqa: BLE001 - network/read errors are non-fatal
        logger.warning("Failed to read attachment %s: %s", attachment.id, exc)
        return None
    if len(data) > max_bytes:
        logger.warning("Attachment %s (%B) exceeds cap; skipping", attachment.id, data)
        return None
    return data


def _extract_urls(content: Optional[str]) -> list[str]:
    """Pull candidate media URLs out of message text, trimming prose punctuation.

    Discord renders ``[text](https://...)`` markdown links and people often drop a URL
    inside parentheses or angle brackets or after a period. ``URL_RE`` then captures the
    closing ``)`` (etc.) as part of the URL, which 404s on the CDN; rstrip() strips that
    trailing punctuation off the *end* only, so an in-path ``.`` (``image.gif``) stays.
    """
    if not content:
        return []
    return [m.group().rstrip(_URL_TRAILING_PUNCT) for m in URL_RE.finditer(content)]


def _fetch_blocked(url: str) -> bool:
    """True if a pasted URL must be skipped before downloading.

    Rejects: no match, a non-http(S) scheme, a blocklisted host, or a host that is an IP
    literal in / resolves to a private, loopback, link-local, reserved, or otherwise
    unrouteable range. The latter is an SSRF guard so the bot never contacts internal
    services. DNS rebinding is a residual risk; this is best-effort, defence-in-depth.
    """
    match = URL_RE.match(url)
    if not match:
        return True
    if match.group("scheme") not in ("http", "https"):
        return True
    host = _host_only(match.group("host"))
    host = host[4:] if host.startswith("www.") else host
    if _host_in_blocklist(host):
        return True
    if _host_unsafe(host):
        return True
    return False


def _host_only(raw: str) -> str:
    """Strip an optional port / IPv6 brackets from a URL host, returning the bare host."""
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end] if end != -1 else raw[1:]
    if ":" in raw:
        return raw.rsplit(":", 1)[0]
    return raw


def _host_in_blocklist(host: str) -> bool:
    return any(
        host == suffix or host.endswith("." + suffix) for suffix in HOST_BLOCKLIST
    )


def _is_blocked_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_unspecified
        or addr.is_multicast
    ):
        return True
    # Carrier-grade NAT and the cloud-metadata range are unrouteable from the public web.
    if addr in ipaddress.ip_network("100.64.0.0/10"):
        return True
    if addr in ipaddress.ip_network("169.254.0.0/16"):
        return True
    return False


def _host_unsafe(host: str) -> bool:
    """True if the host is a blocked IP literal or DNS-resolves to one."""
    try:
        return _is_blocked_ip(host)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
    except socket.gaierror:
        # Can't resolve now; the fetch will fail later and is non-fatal.
        return False
    return any(_is_blocked_ip(record[2][0]) for record in infos)


async def _sniff_url(
    url: str,
    *,
    http,
    timeout: float,
    max_bytes: int,
) -> Optional[MediaItem]:
    """Fetch a pasted URL, sniff its content, and return a MediaItem if it is media."""
    if _fetch_blocked(url):
        logger.debug("Fetch blocked: %s", url)
        return None

    try:
        async with http.get(url, timeout=_aiohttp_timeout(timeout)) as response:
            if response.status != 200:
                logger.debug("URL status %s: %s", response.status, url)
                return None

            content_type = (
                response.headers.get("Content-Type", "").split(";")[0].strip().lower()
            )
            if content_type and content_type not in MEDIA_CONTENT_TYPES:
                logger.debug("Content-Type reject (%s): %s", content_type, url)
                return None

            # Sniff only enough of the first chunk to read the magic markers (this also lets
            # us reject non-media before downloading the rest). This first chunk is the
            # PREFIX of the file, so it must be kept and joined to the rest below; the
            # streaming reader continues from here, and dropping the prefix would otherwise
            # hand the analyzer a file whose header starts ~64 KB in.
            sniff = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                sniff.extend(chunk)
                if len(sniff) >= _MAX_SNIFF_BYTES:
                    break

            sniffed_type = _magic_type(bytes(sniff))
            if sniffed_type is None and content_type:
                sniffed_type = content_type
            if sniffed_type not in MEDIA_CONTENT_TYPES:
                logger.debug("Sniff reject (%s): %s", sniffed_type, url)
                return None

            # Grab the rest of the file (still capped) now that we know it is media, and
            # join it to the sniff prefix so the bytes are the complete, un-truncated file.
            rest = await _read_full(response, max_bytes - len(sniff))
            if rest is None:
                return None
            data = bytes(sniff) + rest
            return MediaItem(data=data, kind="url", url=url)
    except Exception as exc:  # noqa: BLE001 - a bad/slow URL must not break the pass
        logger.warning("Failed to fetch URL %s: %s", url, exc)
        return None


async def _read_full(response, max_bytes: int) -> Optional[bytes]:
    """Read the remainder of an already-open response, enforcing the byte cap."""
    chunks = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        if len(chunks) + len(chunk) > max_bytes:
            logger.warning("URL exceeds cap after sniff; skipping")
            return None
        chunks.extend(chunk)
    return bytes(chunks)


def _magic_type(data: bytes) -> Optional[str]:
    for marker, kind in _MAGIC.items():
        if data[: len(marker)] == marker:
            return kind
    return None


def _aiohttp_timeout(seconds: float):
    from aiohttp import ClientTimeout

    return ClientTimeout(total=seconds)
