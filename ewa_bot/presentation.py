"""Presentation: Discord embeds for the bot's messages.

Every embed the bot sends — the mention action embed, the ``/ping`` command reply, and the
log-channel post — carries only *factual detection output*: the verdict, the library's
``.warnings``, and which actions ran. None of them asserts an authoritative medical claim
(``01_sources.md`` §2, ``05_actions.md`` §4).

Interactive actions (reporting a false positive) are slash commands, not button components.
"""

from __future__ import annotations

import logging
from typing import Optional

import discord

logger = logging.getLogger(__name__)


def trigger_embed(
    *,
    warnings: Optional[list[str]] = None,
    reasons: Optional[list[str]] = None,
    actions_run: list[str],
    source: str = "",
) -> discord.Embed:
    """Embed posted on the mention action. Factual verdict + warnings, not a medical claim."""
    warnings = warnings or []
    embed = discord.Embed(
        title="\u26a0\ufe0f Media flagged for triggering patterns",
        description=(
            "This media was flagged by the detection scan "
            + f"({', '.join(actions_run)})." if actions_run else "This media was flagged by the detection scan."
        ),
        color=0xB00020,
    )
    embed.set_footer(text="Safety aid, not a medical device")
    embed.add_field(name="Source", value=_truncate(source) or "unknown", inline=True)
    if reasons:
        embed.add_field(name="Why", value=_truncate("; ".join(reasons)), inline=False)
    if warnings:
        embed.add_field(name="Scan notes", value=_truncate(", ".join(sorted(set(warnings)))), inline=False)
    return embed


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


def log_embed(
    *,
    guild_name: str,
    channel_name: str,
    author_name: str,
    source: str,
    warnings: Optional[list[str]] = None,
    reasons: Optional[list[str]] = None,
    actions_run: list[str],
) -> discord.Embed:
    """Embed posted to the log channel."""
    embed = discord.Embed(
        title="Media flagged",
        description=f"Triggering media in [{channel_name}]({channel_name})",
        color=0xF1C409,
    )
    embed.add_field(name="Guild", value=_truncate(guild_name), inline=True)
    embed.add_field(name="Author", value=_truncate(author_name), inline=True)
    embed.add_field(name="Media", value=_truncate(source), inline=True)
    embed.add_field(name="Actions", value=", ".join(actions_run) or "none", inline=False)
    embed.set_footer(text="Ewa Bot")
    return embed


def _truncate(text: str, limit: int = 1024) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "\u2026"
