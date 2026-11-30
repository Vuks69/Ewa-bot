"""Per-guild configuration: JSON on disk, one file per guild (``02_config.md`` §2).

No database — the on-disk JSON is the single source of truth. A freshly joined guild
gets default settings (enabled, no actions) and scans nothing until an admin configures
it. Writes are atomic (temp file + ``os.replace``) so a killed container cannot corrupt
config.

JSON schema (version 2):

    {
      "schema_version": 2,
      "enabled": true,
      "admin_roles": [111111111111111111, 222222222222222222],
      "bypass_roles": [111111111111111111],
      "log_channel_id": 333333333333333333,
      "override": ["<hex>", "..."],
      "actions": {"delete": true, "send_warning": false, "send_warning_private": false, "mute": false,
                  "kick": false, "ban": false}
    }

Snowflakes are stored as JSON integers. Python's ``json`` handles 64-bit ints natively;
non-Python readers need big-int support (``02_config.md`` §2 ⚠).
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 2
CONFIG_DIRNAME = "config"


@dataclass
class ActionFlags:
    """Which moderation actions are enabled for a guild (``02_config.md`` §4).

    All ``False`` by default: a freshly joined guild scans nothing until an admin
    configures it (``02_config.md`` §7). ``delete`` is the primary action but is not
    enabled until an admin turns it on.
    """

    delete: bool = False
    send_warning: bool = False
    send_warning_private: bool = False
    mute: bool = False
    kick: bool = False
    ban: bool = False

    def enabled(self) -> list[str]:
        """Names of the enabled actions, in a stable order."""
        return [
            name
            for name, value in (
                ("delete", self.delete),
                ("send_warning", self.send_warning),
                ("send_warning_private", self.send_warning_private),
                ("mute", self.mute),
                ("kick", self.kick),
                ("ban", self.ban),
            )
            if value
        ]

    def is_empty(self) -> bool:
        return not any(self.__dict__.values())


# The enabled action flags, in a stable order (mirrors ``ActionFlags`` field order).
# Shared by the ``/config actions`` subcommands and the ``/setup`` editor.
ACTION_NAMES: tuple[str, ...] = (
    "delete",
    "send_warning",
    "send_warning_private",
    "mute",
    "kick",
    "ban",
)


@dataclass
class GuildConfig:
    """Everything configured for one guild."""

    enabled: bool = True
    log_channel_id: int | None = None
    admin_roles: set[int] = field(default_factory=set)
    bypass_roles: set[int] = field(default_factory=set)
    override: set[str] = field(default_factory=set)
    actions: ActionFlags = field(default_factory=ActionFlags)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "enabled": self.enabled,
            "admin_roles": sorted(self.admin_roles),
            "bypass_roles": sorted(self.bypass_roles),
            "log_channel_id": self.log_channel_id,
            "override": sorted(self.override),
            "actions": asdict(self.actions),
        }
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GuildConfig:
        actions_raw = data.get("actions", {}) or {}
        actions = ActionFlags(
            delete=bool(actions_raw.get("delete", False)),
            send_warning=bool(actions_raw.get("send_warning", False)),
            send_warning_private=bool(actions_raw.get("send_warning_private", False)),
            mute=bool(actions_raw.get("mute", False)),
            kick=bool(actions_raw.get("kick", False)),
            ban=bool(actions_raw.get("ban", False)),
        )
        # Migration: schema v1 stored a single ``admin_role_id``; v2 stores
        # ``admin_roles``. Preserve a v1 admin role so an on-disk config survives the
        # field rename.
        admin_ids = _as_ids(data.get("admin_roles"))
        if not admin_ids:
            legacy = _as_id(data.get("admin_role_id"))
            if legacy is not None:
                admin_ids = [legacy]
        return cls(
            enabled=bool(data.get("enabled", True)),
            log_channel_id=_as_id(data.get("log_channel_id")),
            admin_roles={i for i in admin_ids},
            bypass_roles={i for i in _as_ids(data.get("bypass_roles"))},
            override={h.strip().lower() for h in data.get("override", []) if h},
            actions=actions,
        )


def _as_id(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except TypeError, ValueError:
        logger.warning("Ignoring invalid ID %r", value)
        return None


def _as_ids(values: Any) -> list[int]:
    if not values:
        return []
    if isinstance(values, (list, tuple, set)):
        out: list[int] = []
        for value in values:
            as_id = _as_id(value)
            if as_id is not None:
                out.append(as_id)
        return out
    as_id = _as_id(values)
    return [as_id] if as_id is not None else []


class ConfigStore:
    """Load, hold, and persist per-guild config on a mounted data volume."""

    def __init__(self, data_dir: os.PathLike[str] | str) -> None:
        self._data_dir = Path(data_dir)
        self._config_dir = self._data_dir / CONFIG_DIRNAME
        self._config_dir.mkdir(parents=True, exist_ok=True)
        self._cache: dict[int, GuildConfig] = {}

    def _path(self, guild_id: int) -> Path:
        return self._config_dir / f"{guild_id}.json"

    def load(self, guild_id: int) -> GuildConfig:
        """Load (or fabricate) a guild's config. Cached in memory."""
        cached = self._cache.get(guild_id)
        if cached is not None:
            return cached

        path = self._path(guild_id)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            config = GuildConfig()
        except json.JSONDecodeError, OSError:
            logger.warning("Corrupt config for %s; using defaults", guild_id)
            config = GuildConfig()
        else:
            config = GuildConfig.from_dict(payload)
        self._cache[guild_id] = config
        return config

    def save(self, guild_id: int, config: GuildConfig) -> None:
        """Atomically persist a guild's config and refresh the cache."""
        self._cache[guild_id] = config
        path = self._path(guild_id)
        tmp = path.with_name(f"{path.name}.tmp")
        try:
            tmp.write_text(
                json.dumps(config.to_dict(), indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp, path)
        except OSError as exc:
            logger.warning("Could not save config for %s: %s", guild_id, exc)
            tmp.unlink(missing_ok=True)

    def reset(self, guild_id: int) -> GuildConfig:
        """Reset a guild to defaults (and drop it from the cache)."""
        config = GuildConfig()
        self._cache[guild_id] = config
        path = self._path(guild_id)
        path.unlink(missing_ok=True)
        return config
