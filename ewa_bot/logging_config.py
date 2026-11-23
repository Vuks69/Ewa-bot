"""Configure the stdlib logging used throughout the bot.

discord.py (and imageio) route their diagnostics through the stdlib ``logging``
module, so logging must be configured before the event loop starts.
"""

from __future__ import annotations

import logging

_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"


def configure(level: int = logging.INFO) -> None:
    """Configure a single stream handler once. Idempotent."""
    root = logging.getLogger()
    if root.handlers:
        return

    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(_FORMAT))
    root.addHandler(handler)
    root.setLevel(level)

    # Keep third-party noise down without silencing our own warnings.
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    logging.getLogger("imageio").setLevel(logging.WARNING)
    logging.getLogger("discord").setLevel(level)
