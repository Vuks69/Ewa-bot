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
import json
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

# User agent used to crawl pasted URLs. Discord's own crawler uses ``Discordbot/2.0``;
# matching it means pages serve their standard preview metadata (Open Graph / Twitter
# Cards / oEmbed / Schema.org JSON-LD) rather than a JavaScript shell (``01_sources.md``
# §5 unfurling). A beautified link like ``giphy.com/gifs/<code>`` resolves to an HTML
# page whose *real* media is named in those tags.
_CRAWLER_USER_AGENT = "Discordbot/2.0"

# Max bytes of an HTML response scanned for embedded media before giving up. Social meta
# tags live in <head>, so this is generous without paying for the whole page.
_MAX_HTML_SCAN = 256 * 1024

# <meta> attribute + value pairs.
_META_TAG_RE = re.compile(r"<meta\b[^>]+>", re.IGNORECASE)
_ATTR_RE = re.compile(r'\b(?:property|name)\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
_CONTENT_RE = re.compile(r'\bcontent\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)

# Open Graph / Twitter Cards that name the media a page embeds (plus the oEmbed-style
# ``twitter:player`` iframe). ``og:image``/``twitter:image`` carry the real file.
_MEDIA_META_PREFIXES = (
    "og:image",
    "og:image:url",
    "og:video",
    "og:video:url",
    "twitter:image",
    "twitter:image:src",
    "twitter:player",
)

# Schema.org JSON-LD fields that name an image/media, in nested/list forms.
_LD_IMAGE_KEYS = ("image", "thumbnailUrl", "contentUrl", "url")
_LD_BLOCK_RE = re.compile(
    r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)

# Fallback: any in-body URL ending in a media extension. This is only a *candidate*
# filter — every candidate is still sniffed, never trusted by extension
# (``01_sources.md`` §5 gotcha).
_MEDIA_URL_RE = re.compile(
    r"https?://[^\s\"'>)]+\.(?:gif|png|jpe?g|webp|avif|mp4|m4v|mov|mkv|webm|flv|quicktime)"
    r"(?:\?[^\s\"'>]*)?",
    re.IGNORECASE,
)

# URLs that are site chrome rather than the embedded media: favicons, app icons, logos,
# and other static image assets (e.g. ``…/static/img/giphy-logo.webp``). Applied only to
# the *fallback* scan — the og:/twitter meta tags above are trusted regardless.
_PAGE_ASSET_RE = re.compile(
    r"(?:/static/|/favicon\.|apple-touch-icon|/icons?/|\.ico$)", re.IGNORECASE
)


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
    _seen: Optional[set[str]] = None,
) -> Optional[MediaItem]:
    """Fetch a pasted URL, sniff its content, and return a MediaItem if it is media.

    A beautified link such as ``giphy.com/gifs/<code>`` resolves to an HTML page, not the
    media itself, so when the first bytes/content-type are not media we treat the response
    as a page and mine it for the media it embeds (Open Graph / Twitter Cards / oEmbed /
    Schema.org JSON-LD), sniffing each candidate's bytes (``01_sources.md`` §5).
    """
    if _fetch_blocked(url):
        logger.debug("Fetch blocked: %s", url)
        return None

    seen = _seen if _seen is not None else set()
    seen.add(url)

    try:
        async with http.get(
            url,
            timeout=_aiohttp_timeout(timeout),
            headers={"User-Agent": _CRAWLER_USER_AGENT},
        ) as response:
            if response.status != 200:
                logger.debug("URL status %s: %s", response.status, url)
                return None

            content_type = (
                response.headers.get("Content-Type", "").split(";")[0].strip().lower()
            )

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

            # Fast path: the response already IS the media. Content-Type and/or magic
            # markers agree, so download the rest and return it (sniff the actual bytes,
            # never the URL extension, ``01_sources.md`` §5).
            if sniffed_type in MEDIA_CONTENT_TYPES:
                rest = await _read_full(response, max_bytes - len(sniff))
                if rest is None:
                    return None
                return MediaItem(data=bytes(sniff) + rest, kind="url", url=url)

            # Not media as fetched. If it looks like an HTML page, mine it for the media it
            # embeds and sniff those instead — a beautified/extension-less URL is exactly
            # this case. Each candidate is re-guarded, re-tracked (via ``seen``), and
            # re-sniffed; the first that is media wins.
            if _looks_like_html(content_type, bytes(sniff)):
                page = await _read_html_body(response, max_bytes)
                for media_url in _extract_embedded_media(page, url, seen):
                    item = await _sniff_url(
                        media_url,
                        http=http,
                        timeout=timeout,
                        max_bytes=max_bytes,
                        _seen=seen,
                    )
                    if item is not None:
                        return item
            return None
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


async def _read_html_body(response, max_bytes: int) -> bytes:
    """Read a bounded slice of an HTML response for embedded-media extraction.

    Stops early once a media-bearing meta tag appears (they live in <head>), so a large
    page is not fully downloaded just to find one ``og:image``. Capped by ``max_bytes``.
    """
    scanned = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        scanned.extend(chunk)
        if len(scanned) > 1024 and b"og:image" in scanned:
            break
        if len(scanned) >= min(_MAX_HTML_SCAN, max_bytes):
            break
    return bytes(scanned)


def _looks_like_html(content_type: str, prefix: bytes) -> bool:
    """Whether an otherwise-non-media response should be treated as a page to mine."""
    if content_type == "text/html":
        return True
    if content_type:
        # A known non-media content-type (text/plain, application/json, …) is not a page.
        return False
    # Unknown content-type: only a page if the bytes open like HTML.
    trimmed = prefix.lstrip(b"< \t\r\n").lower()
    return trimmed.startswith(b"<html") or trimmed.startswith(b"<!doctype")


def _attr(tag: str, name: str) -> Optional[str]:
    """Value of an HTML attribute (``attr="v"`` / ``attr='v'``) within a tag string."""
    m = re.search(rf'{name}\s*=\s*["\']([^"\']+)["\']', tag, re.IGNORECASE)
    return m.group(1).strip() if m else None


def _extract_embedded_media(
    html: bytes, source_url: str, seen: set[str]
) -> list[str]:
    """Pull candidate media URLs out of an HTML page, most-likely first.

    Mirrors what Discord's crawler does when unfurling a link (``01_sources.md`` §5):
    social meta tags (og:image/twitter:image/oEmbed) first, then Schema.org JSON-LD, then
    a media-extension fallback. Deduplicated and excluding the source/already-tracked URL;
    callers still sniff each candidate (``01_sources.md`` §5 gotcha — never trusted by
    appearance).
    """
    candidates: list[str] = []
    text = html.decode("utf-8", errors="replace")

    # 1. Social meta tags (Open Graph + Twitter Cards).
    for meta in _META_TAG_RE.findall(text):
        tag_name = _attr(meta, "property") or _attr(meta, "name") or ""
        if not any(tag_name == p or tag_name.startswith(p) for p in _MEDIA_META_PREFIXES):
            continue
        value = _attr(meta, "content")
        if value and "://" in value:
            candidates.append(value)

    # 2. Schema.org JSON-LD image/media fields.
    for block in _LD_BLOCK_RE.findall(text):
        _collect_jsonld_images(json.loads(block), candidates)

    # 3. Fallback: any in-body URL ending in a media extension, skipping site chrome
    #    (favicon / icons / logos / static assets) that would otherwise look like media.
    for u in _MEDIA_URL_RE.findall(text):
        if not _PAGE_ASSET_RE.search(u):
            candidates.append(u)

    seen.add(source_url)
    return [c for c in dict.fromkeys(candidates) if c not in seen]


def _collect_jsonld_images(obj, items: list[str]) -> None:
    """Recurse a parsed JSON-LD blob, appending image/media URLs (list/nested forms)."""
    if isinstance(obj, dict):
        for key, val in obj.items():
            if key.startswith("@"):  # skip @context/@type/@id boilerplate
                continue
            if key in _LD_IMAGE_KEYS:
                _emit_media_urls(val, items)
            elif isinstance(val, (dict, list)):
                _collect_jsonld_images(val, items)
    elif isinstance(obj, list):
        for item in obj:
            _collect_jsonld_images(item, items)


def _emit_media_urls(value, items: list[str]) -> None:
    """Append media URLs from a JSON-LD value that may be a str, list, or nested dict."""
    if isinstance(value, str):
        items.append(value)
    elif isinstance(value, list):
        for v in value:
            _emit_media_urls(v, items)
    elif isinstance(value, dict):
        for key in _LD_IMAGE_KEYS:
            if key in value:
                _emit_media_urls(value[key], items)
                return


def _magic_type(data: bytes) -> Optional[str]:
    # RIFF container: "RIFF" + 4-byte size at offset 4 + payload id at offset 8. WebP
    # (image/webp) and WebM (video/webm) both live here, so the bare "RIFF" marker below
    # would otherwise mislabel a WebP as a video/avi. Check the container id first.
    if len(data) >= 12 and data[:4] == b"RIFF":
        container = data[8:12]
        if container == b"WEBP":
            return "image/webp"
        if container == b"WEBM":
            return "video/webm"
    for marker, kind in _MAGIC.items():
        if data[: len(marker)] == marker:
            return kind
    return None


def _aiohttp_timeout(seconds: float):
    from aiohttp import ClientTimeout

    return ClientTimeout(total=seconds)
