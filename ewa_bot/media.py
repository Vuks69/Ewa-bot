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

import ipaddress
import json
import logging
import re
import socket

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

# A page's own hero/main content, referenced via ``<link rel="preload" as="image">`` on
# Next.js-style embed pages (e.g. ``klipy.com`` embeds). This is the media the page
# actually renders, so it takes precedence over ``og:image`` below — whose social-cover
# thumbnail embed hosts commonly compress to 400x270 and which therefore lacks the flicker
# the detector needs (``01_sources.md`` §5 gotcha). Attribute values are matched precisely
# (not a loose ``"image"`` substring) so a preload whose href merely mentions "image" is
# not mistaken for one that is literally ``as="image"``.
_HERO_PRELOAD_REL_RE = re.compile(r'\brel\s*=\s*["\']preload["\']', re.IGNORECASE)
_HERO_AS_IMAGE_RE = re.compile(r'\bas\s*=\s*["\']image["\']', re.IGNORECASE)
_HERO_HREF_RE = re.compile(r'\bhref\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
_LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE | re.DOTALL)

# Cap on how many media renditions a single pasted link yields (``01_sources.md`` §5).
# Embed pages advertise a social-cover thumbnail as the first candidate that does *not*
# trigger; the actual content is a later rendition. We gather several bounded candidates
# instead of only the first, and let the bot scan them until one actually triggers.
_MAX_MEDIA_CANDIDATES = 12


async def iter_url_media(
    url: str,
    *,
    http,
    timeout: float = 10.0,
    max_bytes: int = 25 * 1024 * 1024,
):
    """Async generator yielding the media a single pasted URL carries.

    The one public entrypoint for a *single* URL's renditions (``collect_media`` is the
    message-scoped entrypoint). It wraps the private :func:`_sniff_url` and sets
    ``source_url`` here — so that provenance is attached exactly once, in one place, not
    scattered across each caller (the old code set ``item.source_url = url`` in every call
    site). Consumers stop at the first rendition they need (the scanning pipeline stops at
    the first trigger), so the renditions after it are never fetched (laziness).
    """
    async for item in _sniff_url(url, http=http, timeout=timeout, max_bytes=max_bytes):
        item.source_url = url
        yield item


async def iter_upload(
    attachment: Attachment,
    *,
    timeout: float = 10.0,
    max_bytes: int = 25 * 1024 * 1024,
):
    """Async generator yielding the media a single direct upload carries.

    The entrypoint for a *single* :class:`~discord.Attachment` (``collect_media`` is the
    message-scoped one; ``iter_url_media`` handles pasted URLs). Returns nothing if the
    attachment could not be read. Wraps the private :func:`_fetch_attachment`.
    """
    try:
        data = await _fetch_attachment(attachment, timeout=timeout, max_bytes=max_bytes)
    except Exception as exc:  # noqa: BLE001 - a read that raises must not break the pass
        logger.warning(
            "Failed to read attachment %s: %s",
            getattr(attachment, "id", "?"),
            exc,
        )
        return
    if data is None:
        return
    yield MediaItem(data=data, kind="upload", filename=attachment.filename)


async def collect_media(
    message: Message,
    *,
    http,
    timeout: float = 10.0,
    max_bytes: int = 25 * 1024 * 1024,
):
    """Async generator yielding every scannable media input on a message.

    The message-scoped entrypoint: uploads and pasted URLs funnel here (each via
    :func:`iter_upload` / :func:`iter_url_media`) and become ``MediaItem``s that run through
    the same analysis. This materializes everything, so it is used by callers that need all
    of a message's media (e.g. override lookups).

    The hot scanning pipeline instead consumes the granular, breakable generators
    (:func:`iter_upload` / :func:`iter_url_media`) directly so it can stop fetching a pasted
    URL's renditions once that URL triggers — :func:`collect_media` yields all of a URL's
    renditions, so it cannot express per-URL stop. Direct uploads are always yielded (one
    item each); pasted URLs are sniffed and their media yielded only when the fetched bytes
    actually look like media. Per-item failures are logged and skipped, never fatal.
    """
    for attachment in message.attachments:
        async for item in iter_upload(attachment, timeout=timeout, max_bytes=max_bytes):
            yield item

    for url in _extract_urls(message.content):
        async for item in iter_url_media(
            url, http=http, timeout=timeout, max_bytes=max_bytes
        ):
            yield item


async def _fetch_attachment(
    attachment: Attachment,
    *,
    timeout: float,
    max_bytes: int,
) -> bytes | None:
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


def _extract_urls(content: str | None) -> list[str]:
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
    host = host.removeprefix("www.")
    if _host_in_blocklist(host):
        return True
    return bool(_host_unsafe(host))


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
    return addr in ipaddress.ip_network("169.254.0.0/16")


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
    _seen: set[str] | None = None,
):
    """Async generator yielding the media a pasted URL yields, in document order.

    Yields nothing when the URL is blocked, is not media, or fails. A beautified link such
    as ``giphy.com/gifs/<code>`` resolves to an HTML page, not the media itself, so when the
    first bytes/content-type are not media we treat the response as a page and mine it for
    the media it embeds (Open Graph / Twitter Cards / oEmbed / Schema.org JSON-LD),
    recursively sniffing each candidate (``01_sources.md`` §5).

    This is a generator on purpose: a page advertises a social-cover thumbnail first that
    does *not* trigger, while the real content is a later rendition. The caller consumes the
    items and stops at the first that triggers, so the fetches are lazy — a consumer that
    breaks after the first trigger never fetches the renditions it will never analyze
    (:func:`_mine_page` fetches candidates one at a time).
    """
    if _fetch_blocked(url):
        logger.debug("Fetch blocked: %s", url)
        return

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
                return

            content_type = (
                response.headers.get("Content-Type", "").split(";")[0].strip().lower()
            )

            # Sniff only a small prefix (enough to read the magic markers, _MAX_SNIFF_BYTES).
            # Read it in tiny chunks: iter_chunked(64 KiB) would pull the whole first 64 KiB
            # block even though we keep only 16 bytes, and the HTML <head> we later mine for
            # embed pages — the hero preload (~1 KB in) and og:image (a few KB in) — sit inside
            # that first block. Swallowing it would make _read_html_body start past the head, so
            # the hero would never reach _mine_page. The prefix is the file's PREFIX: it is kept
            # and joined to the rest below, so the streaming reader just continues from here.
            sniff = bytearray()
            async for chunk in response.content.iter_chunked(_MAX_SNIFF_BYTES):
                sniff.extend(chunk)
                if len(sniff) >= _MAX_SNIFF_BYTES:
                    break

            sniffed_type = _magic_type(bytes(sniff))
            if sniffed_type is None and content_type:
                sniffed_type = content_type

            # Fast path: the response already IS the media. Content-Type and/or magic
            # markers agree, so download the rest and yield it (sniff the actual bytes,
            # never the URL extension, ``01_sources.md`` §5).
            if sniffed_type in MEDIA_CONTENT_TYPES:
                rest = await _read_full(response, max_bytes - len(sniff))
                if rest is None:
                    return
                yield MediaItem(
                    data=bytes(sniff) + rest,
                    kind="url",
                    url=url,
                    content_type=sniffed_type,
                )
                return

            # Not media as fetched. If it looks like an HTML page, mine it for the media it
            # embeds and sniff those instead — a beautified/extension-less URL is exactly
            # this case. Each candidate is re-guarded, re-tracked (via ``seen``), and
            # re-sniffed; yielding lazily lets a caller stop before the renditions it will
            # never analyze.
            if _looks_like_html(content_type, bytes(sniff)):
                page = await _read_html_body(response, max_bytes)
                async for item in _mine_page(page, url, seen, http, timeout, max_bytes):
                    yield item
                return
            return
    except Exception as exc:  # noqa: BLE001 - a bad/slow URL must not break the pass
        logger.warning("Failed to fetch URL %s: %s", url, exc)
        return


async def _mine_page(
    page: bytes,
    source_url: str,
    seen: set[str],
    http,
    timeout: float,
    max_bytes: int,
):
    """Async generator yielding the media an embed page yields, one at a time.

    Candidates come in document order (hero preload first, then og/:twitter meta, then a
    media-extension fallback), bounded by ``_MAX_MEDIA_CANDIDATES``. Each is re-sniffed via
    :func:`_sniff_url` — which also handles oEmbed-style ``twitter:player`` iframes and any
    nested page — and the set is deduplicated across the walk via ``seen``. Fetching each
    candidate lazily is what lets a caller stop at the first trigger without fetching the
    renditions it would never analyze (``01_sources.md`` §5).
    """
    count = 0
    for media_url in _extract_embedded_media(page, source_url, seen):
        if count >= _MAX_MEDIA_CANDIDATES:
            break
        async for item in _sniff_url(
            media_url, http=http, timeout=timeout, max_bytes=max_bytes, _seen=seen
        ):
            yield item
            count += 1
            if count >= _MAX_MEDIA_CANDIDATES:
                break


async def _read_full(response, max_bytes: int) -> bytes | None:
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


def _media_directory(url: str) -> str:
    """The folder an asset's renditions share: ``scheme://host/path-to-parent-of-file``.

    One gif's gif/webp/mp4/webm all live under this directory (klipy's ``…/<hash>/<xx>/yy``);
    an unrelated grid gif shares the host but not the directory, so it is excluded. Used to
    scope a page's collected media to the post's own asset rather than its related grid."""
    match = URL_RE.match(url)
    if not match:
        return ""
    scheme = match.group("scheme")
    host = match.group("host")
    path = match.group("path") or ""
    dir_path = path.rsplit("/", 1)[0] if "/" in path else ""
    return f"{scheme}://{host}{dir_path}"


def _looks_like_html(content_type: str, prefix: bytes) -> bool:
    """Whether an otherwise-non-media response should be treated as a page to mine."""
    if content_type == "text/html":
        return True
    if content_type:
        # A known non-media content-type (text/plain, application/json, …) is not a page.
        return False
    # Unknown content-type: only a page if the bytes open like HTML.
    trimmed = prefix.lstrip(b"< \t\r\n").lower()
    return trimmed.startswith((b"<html", b"<!doctype"))


def _attr(tag: str, name: str) -> str | None:
    """Value of an HTML attribute (``attr="v"`` / ``attr='v'``) within a tag string."""
    m = re.search(rf'{name}\s*=\s*["\']([^"\']+)["\']', tag, re.IGNORECASE)
    return m.group(1).strip() if m else None


def _extract_hero_preloads(text: str) -> list[str]:
    """Media URLs a page preloads as its hero content (``<link rel="preload" ...>``).

    Next.js-style embed pages emit the main image this way in ``<head>`` in render order, so
    the first match is the hero the page actually shows (``01_sources.md`` §5). This is the
    page's own content — distinct from the social ``og:image`` cover pulled separately.
    """
    heroes: list[str] = []
    for tag in _LINK_TAG_RE.findall(text):
        if _HERO_PRELOAD_REL_RE.search(tag) and _HERO_AS_IMAGE_RE.search(tag):
            mobj = _HERO_HREF_RE.search(tag)
            if mobj:
                heroes.append(mobj.group(1))
    return heroes


def _extract_embedded_media(html: bytes, source_url: str, seen: set[str]) -> list[str]:
    """Pull candidate media URLs out of an HTML page, most-likely first.

    Mirrors what Discord's crawler does when unfurling a link (``01_sources.md`` §5):
    hero preloads, then the social meta tags (og:image/twitter:image/og:video), then
    Schema.org JSON-LD, then a media-extension fallback. Deduplicated; callers still sniff
    each candidate (``01_sources.md`` §5 gotcha — the URL is never trusted by appearance).

    Which candidate is *scanned* as the post's own content depends on the page (see the body
    below): Next.js/klipy embed pages carry a ``<link rel="preload" as="image">`` hero that
    is the actual content the page plays, so only the hero is scanned there and the social
    covers only name the directory — a flickering "rendition-roulette" cover on an otherwise
    clean post (``klipy.com/gifs/cyber-monday-cyber-sale``) must not flag it. Other embed
    pages (giphy, no hero preload) use the social cover as the content. Either way results
    are scoped to the post's own asset: on klipy the hero cache and the JSON-LD/body fallback
    also carry *related-grid* gifs from other posts, which the directory scope drops.
    """
    text = html.decode("utf-8", errors="replace")

    # Canonical primary media (og:video / og:image / twitter:image): the declared asset of
    # THIS post — its animation (og:video) plus its preview (og:image/twitter:image). These
    # reliably name the directories the post's own renditions share. Hero preloads are
    # deliberately excluded: on klipy they also warm the related-grid cache, so the grid's
    # directories would leak in.
    canonical: list[str] = []
    for meta in _META_TAG_RE.findall(text):
        tag_name = _attr(meta, "property") or _attr(meta, "name") or ""
        # ``twitter:player``/``twitter:player:stream`` are the *player page* (HTML) or a
        # non-URL card param, not media — keeping them lets that page's directory
        # self-anchor into the primary set. Only og:video/og:image/twitter:image anchor.
        if tag_name.startswith("twitter:player"):
            continue
        if tag_name not in _MEDIA_META_PREFIXES and not any(
            tag_name.startswith(p) for p in _MEDIA_META_PREFIXES
        ):
            continue
        value = _attr(meta, "content")
        if value and "://" in value:
            canonical.append(value)

    # Directories the post's own asset lives under. Anything not under one of these (a
    # related-grid gif's media, a hero-preloaded grid item, a body fallback) is scoped out.
    primary_dirs = {_media_directory(u) for u in canonical if _media_directory(u)}

    # Next.js/klipy-style embed pages carry a `<link rel="preload" as="image">` hero that is
    # the actual content the page plays — "the page's own content, distinct from the social
    # og:image cover" (``01_sources.md`` §5). The covers (og:image/og:video) there are only
    # the *social cover*: on "rendition roulette" a cover can flicker while the hero is clean
    # (``klipy.com/gifs/cyber-monday-cyber-sale``), so scanning a flickering cover would flag
    # a post whose actual content is clean. On those pages the hero is the ONLY thing scanned;
    # the covers only name the directory. Scope heroes to the post's own directory so the
    # related-grid preloads (which warm a different dir) are dropped, not the post's own hero.
    heroes = [
        url for url in _extract_hero_preloads(text) if not _PAGE_ASSET_RE.search(url)
    ]
    if heroes:
        heroes = [h for h in dict.fromkeys(heroes) if h not in seen]
        seen.add(source_url)
        if primary_dirs:
            heroes = [h for h in heroes if _media_directory(h) in primary_dirs]
        return heroes

    # No hero preload (giphy and other embed pages): the social cover IS the content. Scan the
    # canonical covers plus the JSON-LD/body fallback, scoped to the post's own directory.
    candidates: list[str] = list(canonical)

    # 0. Schema.org JSON-LD image/media fields (scoped by primary_dirs below).
    for block in _LD_BLOCK_RE.findall(text):
        _collect_jsonld_images(json.loads(block), candidates)

    # 1. Fallback: any in-body URL ending in a media extension, skipping site chrome
    #    (favicon / icons / logos / static assets) that would otherwise look like media.
    for u in _MEDIA_URL_RE.findall(text):
        if not _PAGE_ASSET_RE.search(u):
            candidates.append(u)

    seen.add(source_url)
    candidates = [c for c in dict.fromkeys(candidates) if c not in seen]

    # Scope to the post's own asset. Keep only media under the canonical primary dirs; this
    # drops related-grid gifs whose media lives elsewhere (klipy/tenor), so the scan stops
    # at the post's own content and never attributes a grid item's trigger to the post.
    if primary_dirs:
        candidates = [c for c in candidates if _media_directory(c) in primary_dirs]

    return candidates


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


def _magic_type(data: bytes) -> str | None:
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
