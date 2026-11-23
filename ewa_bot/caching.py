"""In-memory media hash cache plus the bot-global known-triggering index.

Two independent indexes:

* **Per-guild whitelist** — hashes a guild has confirmed safe (false positives).
  Stored in the per-guild config file; mirrored here for O(1) lookups. A
  whitelist in one guild does *not* affect another guild.
* **Bot-global known-triggering set** — hashes confirmed triggering everywhere.
  Loaded from and persisted to ``data/media/known_triggering.json`` (a JSON
  array of lowercase hex digests). Shared across all instances, so it lives on
  the mounted volume, not just in memory.

The whitelist overrides the global trigger cache: a guild can exempt a hash for
itself, but cannot override another guild's or the host's global decision.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Iterable

# blake2b-512 -> 64-byte digest -> 128-char lowercase hex string.
_DIGEST_BYTES = 64

KNOWN_TRIGGERING_FILE = "media/known_triggering.json"


def media_hash(data: bytes) -> str:
    """Return the stable lowercase-hex blake2b-512 digest of ``data``."""
    return hashlib.blake2b(data, digest_size=_DIGEST_BYTES).hexdigest()


def normalize_hashes(iterable: Iterable[object]) -> set[str]:
    """Coerce and validate an iterable of hashes into a lowercase-hex set."""
    out: set[str] = set()
    for value in iterable:
        if isinstance(value, str):
            digest = value.strip().lower()
            if digest:
                out.add(digest)
    return out


class Cache:
    """Hash cache: per-guild whitelist (in memory) + bot-global trigger index."""

    def __init__(self, data_dir: os.PathLike[str] | str) -> None:
        self._data_dir = Path(data_dir)
        self._known_triggering: set[str] = self._load_known_triggering()
        self._whitelisted: dict[int, set[str]] = {}

    # ---- bot-global known-triggering index ----

    def _known_triggering_path(self) -> Path:
        return self._data_dir / KNOWN_TRIGGERING_FILE

    def _load_known_triggering(self) -> set[str]:
        path = self._known_triggering_path()
        if not path.exists():
            return set()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, ValueError):
            return set()
        if isinstance(payload, list):
            return normalize_hashes(payload)
        return set()

    def _save_known_triggering(self) -> None:
        """Atomically rewrite the global trigger index."""
        path = self._known_triggering_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(sorted(self._known_triggering), indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def is_known_trigger(self, digest: str) -> bool:
        return digest in self._known_triggering

    def remember_trigger(self, digest: str) -> bool:
        """Add ``digest`` to the global index if new; persist. Returns added?"""
        if digest not in self._known_triggering:
            self._known_triggering.add(digest)
            self._save_known_triggering()
            return True
        return False

    # ---- per-guild whitelist (in memory; mirrored from config) ----

    def load_whitelist(self, guild_id: int, hashes: Iterable[object]) -> None:
        self._whitelisted[guild_id] = normalize_hashes(hashes)

    def is_whitelisted(self, guild_id: int, digest: str) -> bool:
        return digest in self._whitelisted.get(guild_id, ())

    def add_whitelisted(self, guild_id: int, digest: str) -> None:
        self._whitelisted.setdefault(guild_id, set()).add(digest)

    def remove_whitelisted(self, guild_id: int, digest: str) -> None:
        self._whitelisted.get(guild_id, set()).discard(digest)

    def reset_whitelist(self, guild_id: int) -> None:
        self._whitelisted.pop(guild_id, None)

    @property
    def whitelisted(self) -> dict[int, set[str]]:  # pragma: no cover - inspection aid
        return self._whitelisted
