"""Entry point: load env early (telemetry), configure logging, run the bot (``04_architecture.md``).

``TELEMETRY_ENABLED`` is read here, before the event loop starts, so it cannot be
toggled at runtime. ``DISCORD_TOKEN`` is mounted as a secret/env at run time — never
baked into the image. See ``AGENTS.md`` §Env vars and ``06_run.md``.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from ewa_bot.bot import EwaBot
from ewa_bot.logging_config import configure
from ewa_bot.scan import ScanPolicy

logger = logging.getLogger(__name__)


def _data_dir() -> str:
    """Config + telemetry live under the mounted data volume (default ``/app/data``)."""
    return os.environ.get("DATA_DIR", "/app/data")


def _telemetry_enabled() -> bool:
    """Opt-in telemetry. Read before the loop; not runtime-toggleable."""
    return os.environ.get("TELEMETRY_ENABLED", "false").lower() in {
        "true",
        "1",
        "yes",
        "on",
    }


def _token() -> str:
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        raise RuntimeError(
            "DISCORD_TOKEN is required (mount it as a secret/env at run time)"
        )
    return token


def main() -> None:
    # Logging must be configured before the event loop (discord.py routes diagnostics here).
    configure(logging.INFO)

    data_dir = _data_dir()
    Path(data_dir).mkdir(parents=True, exist_ok=True)

    logger.info("Telemetry: %s", "enabled" if _telemetry_enabled() else "disabled")
    logger.info("Data directory: %s", data_dir)

    bot = EwaBot(
        data_dir=data_dir,
        telemetry_enabled=_telemetry_enabled(),
        policy=ScanPolicy(),
    )
    # Graceful shutdown. discord.py's ``run()`` only handles SIGINT; route SIGTERM
    # (Docker's default stop signal) through the same path so the aiohttp session is
    # torn down cleanly instead of logging ``Unclosed client session``.
    bot.install_signal_handlers()
    bot.run(_token())


if __name__ == "__main__":
    main()
