"""Telemetry: append-only JSONL logs (``03_telemetry.md`` §5).

Opt-in via ``TELEMETRY_ENABLED`` (default false). Two logs live under the mounted data
volume:

* ``triggers.jsonl`` — one object per triggering verdict.
* ``false_positives.jsonl`` — one object per reported false positive.

Media is logged **hash-first**: Discord CDN URLs 404 quickly, so the file hash is the
stable key and the URL/filename is best-effort metadata only. Secrets are never written.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
TELEMETRY_DIRNAME = "telemetry"


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime(TIMESTAMP_FORMAT)


class Telemetry:
    """Write-only telemetry sink. Enabled state is fixed at construction."""

    def __init__(self, data_dir: os.PathLike[str] | str, enabled: bool) -> None:
        self.enabled = enabled
        if not enabled:
            return
        telemetry_dir = Path(data_dir) / TELEMETRY_DIRNAME
        telemetry_dir.mkdir(parents=True, exist_ok=True)
        self._triggers = telemetry_dir / "triggers.jsonl"
        self._false_positives = telemetry_dir / "false_positives.jsonl"

    # Public appenders -----------------------------------------------------

    def log_trigger(self, payload: dict[str, Any]) -> None:
        if not self.enabled:
            return
        self._append(self._triggers, payload)

    def log_false_positive(self, payload: dict[str, Any]) -> None:
        if not self.enabled:
            return
        self._append(self._false_positives, payload)

    # Internals ------------------------------------------------------------

    def _append(self, path: Path, payload: dict[str, Any]) -> None:
        try:
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.warning("Could not write telemetry %s: %s", path.name, exc)
