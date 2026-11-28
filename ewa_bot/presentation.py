"""Presentation: Discord embeds for the bot's messages.

Every embed the bot sends — the send_warning action embed, the ``/ping`` command reply, and the
log-channel post — carries only factual detection output, never an authoritative medical claim
(``01_sources.md`` §2, ``05_actions.md`` §4).

Interactive actions (reporting a false positive) are button components on the
#mod-log embed (see ``app_commands.ReportFalsePositiveView``), not slash commands.
"""

from __future__ import annotations

import logging
from typing import Optional

import discord

logger = logging.getLogger(__name__)


def trigger_embed() -> discord.Embed:
    """Embed posted on the send-warning action: header + footer only, not a medical claim."""
    return discord.Embed(
        title="\u26a0\ufe0f Media flagged as a potential photosensitive epilepsy trigger",
        color=0xB00020,
    ).set_footer(
        text="If you believe the flag is wrong, please ask server staff to override it."
    )


def ping_embed(*, latency: float) -> discord.Embed:
    """Embed for the ``/ping`` command. Reports the gateway (WebSocket) heartbeat latency."""
    if latency != latency:  # float('nan'): heartbeat not yet measured
        value = "n/a (heartbeat not yet measured)"
    else:
        value = f"{latency * 1000:.1f} ms"
    return discord.Embed(
        title="Ping",
        description=f"Gateway heartbeat: **{value}**",
        color=0x2ECC71,
    )


_LOG_FOOTER = (
    "If you believe the media should not have been flagged, please override it and "
    "alert the bot developer."
)


def log_embed(
    *,
    channel_name: str,
    author_id: int,
    media: str,
    media_url: Optional[str] = None,
    actions_run: list[str],
    footer_text: str = _LOG_FOOTER,
) -> discord.Embed:
    """Embed posted to the log channel: header + newline body + footer, not a medical claim.

    ``media_url`` is only set for pasted-URL media (rendered as ``Media: [url](url)``);
    direct uploads have no URL to link, so just the filename is shown, and the file is
    attached spoilered by ``bot._post_log``.
    """
    description = "\n".join(
        (
            f"Channel: {channel_name}",
            f"Author: <@{author_id}>",
            f"Media: [source]({media_url})"
            if media_url
            else f"Media: {_truncate(media)}",
            f"Actions taken: {', '.join(actions_run) or 'none'}",
        )
    )
    embed = discord.Embed(
        title="Media flagged",
        description=description,
        color=0xF1C409,
    )
    embed.set_footer(text=footer_text)
    return embed


def _truncate(text: str, limit: int = 1024) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "\u2026"
