"""Media scanning: a thin wrapper over the ``epilepsy-warning`` detection engine.

Detection policy lives here (quick/bounded scan); orchestration lives in
``bot.py`` so the two stay independently testable.

The library exposes three entry points:

* ``analyze_file(path, options)`` — decode a file on disk frame by frame. Required
  for video (the decoder needs a seekable file) and works for GIFs too.
* ``analyze_bytes(data, options)`` — decode bytes in memory. **Rejects video**, so
  video is always written to a temp path and analysed with :func:`analyze_file`.
* ``analyze_frames(...)`` — caller-supplied decoded frames (unused here).

A scan never blocks the event loop: it runs on a worker thread and is bounded by a
hard timeout so a slow/decoy file cannot stall the handler (``04_architecture.md`` §4).
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import epilepsy_warning
from epilepsy_warning import AnalysisOptions, AnalysisResult, analyze_file
from epilepsy_warning.errors import AnalysisTimeoutError

if TYPE_CHECKING:
    from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class MediaItem:
    """One media input to scan: raw bytes plus provenance for logging."""

    data: bytes
    kind: str = "upload"  # "upload" | "url"
    filename: str = ""
    url: Optional[str] = None
    # The sniffed media type (``image/gif``, ``video/mp4``, …) — the *sniff*, not the
    # URL extension (``01_sources.md`` §5 gotcha). Carried so the analysis temp file is
    # written with the correct extension: imageio's ffmpeg backend refuses to open media
    # under an unknown extension such as ``.bin`` (tenor's mp4/webm are fetched to a
    # ``.bin`` temp and would otherwise fail with "Could not find a backend").
    content_type: Optional[str] = None
    # The pasted link a URL-kind media was mined from, when it came from crawling an
    # embed page (``""``/``None`` for direct uploads). Lets the bot treat the media
    # renditions of one pasted link as a single unit when reporting a trigger.
    source_url: Optional[str] = None

    def source(self) -> str:
        """A short, human-readable label for telemetry/embeds."""
        if self.filename:
            return self.filename
        if self.url:
            return self.url
        return f"{self.kind}-media"


@dataclass
class MediaVerdict:
    """Outcome of scanning a single :class:`MediaItem`."""

    item: MediaItem
    triggering: bool = False
    matched_cache: bool = False  # bot-global known-triggering index
    skipped_override: bool = False  # per-guild override
    result: Optional[AnalysisResult] = None
    error: Optional[str] = None
    digest: str = ""  # blake2b-512 of the raw bytes, for logging/telemetry

    @property
    def analysis(self) -> Optional[AnalysisResult]:
        """The library result for this media (or ``None`` if skipped/errored)."""
        return self.result


@dataclass
class ScanPolicy:
    """Detection knobs shared by every scan."""

    quick: bool = True
    analysis_timeout_seconds: float = 30.0
    download_timeout_seconds: float = 10.0
    max_bytes: int = 25 * 1024 * 1024  # skip anything larger than this

    def options(self) -> AnalysisOptions:
        return AnalysisOptions(quick=self.quick)


async def analyze(
    item: MediaItem,
    *,
    policy: Optional[ScanPolicy] = None,
) -> Optional[AnalysisResult]:
    """Detect ``item`` and return the library result, or ``None`` if it could not run.

    Writes the bytes to a temp file and calls ``analyze_file`` (covers both video and
    images) inside a worker thread bounded by a hard timeout. Analysis errors and
    timeouts are swallowed here and reported as ``None`` so the caller can log; the
    caller decides whether an un-analysable file counts as "safe" for the current pass.
    """
    policy = policy or ScanPolicy()

    async def _run(path: str) -> Optional[AnalysisResult]:
        coro = asyncio.to_thread(
            analyze_file,
            path,
            policy.options(),
        )
        try:
            async with asyncio.timeout(policy.analysis_timeout_seconds):
                return await coro
        except (AnalysisTimeoutError, asyncio.TimeoutError) as exc:
            logger.warning("Analysis timeout for %s: %s", item.source(), exc)
            return None
        except Exception as exc:  # noqa: BLE001 - report and treat as non-triggering
            if "max_pixels" in str(exc):
                # A frame too large to decode (e.g. a large static thumbnail) carries no
                # temporal flicker, so it cannot trigger; report at INFO rather than a
                # WARNING, and treat it as non-triggering.
                logger.info("Skipped oversized media for %s: %s", item.source(), exc)
                return None
            logger.warning("Analysis failed for %s: %s", item.source(), exc)
            return None

    # tempfile is opened in binary; write the bytes and close before analysing. The temp
    # extension comes from the sniffed media type so imageio's ffmpeg backend accepts it.
    fd, path = tempfile.mkstemp(prefix="ewa-", suffix=_temp_extension(item))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(item.data)
        return await _run(path)
    finally:
        _unlink_quietly(path)


# Sniffed media type -> file extension imageio's decoders accept. This is the *content*
# the bytes actually are (``01_sources.md`` §5), not a URL extension: tenor serves a
# ``video/webm`` under a URL whose path ends ``…/steal-meme.webm`` but a ``video/mp4``
# under ``…/steal-meme.mp4``; ``convert.avif?url=…mp4`` serves AVIF. The sniff is what
# names the temp file so the ffmpeg backend does not reject an unknown ``.bin`` suffix.
_CONTENT_TYPE_EXT: dict[str, str] = {
    "image/gif": ".gif",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/avif": ".avif",
    "video/mp4": ".mp4",
    "video/x-mat4": ".mp4",
    "video/webm": ".webm",
    "video/x-matroska": ".mkv",
    "video/x-flv": ".flv",
    "video/quicktime": ".mov",
    "video/x-ms-wmv": ".wmv",
}


def _temp_extension(item: MediaItem) -> str:
    """Extension for the analysis temp file, from the sniffed content type (preferred),
    then the real filename, then ``.bin``. Drives imageio's decoders, so correctness here
    matters more than a human-readable name."""
    content_type = (item.content_type or "").split(";")[0].strip().lower()
    if content_type in _CONTENT_TYPE_EXT:
        return _CONTENT_TYPE_EXT[content_type]
    for candidate in (
        ".mp4",
        ".gif",
        ".avif",
        ".webp",
        ".png",
        ".jpg",
        ".jpeg",
        ".webm",
        ".mkv",
        ".mov",
        ".flv",
    ):
        if item.filename.endswith(candidate):
            return candidate
    return ".bin"


def _unlink_quietly(path: str) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass
