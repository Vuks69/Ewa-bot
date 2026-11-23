"""Presentation: Discord embeds + Components v2 (``discord.ui.LayoutView``) builders.

Every message the bot sends — the mention action embed, the ``/ping`` command reply, the
log-channel post, the report-fp reply — is a Discord **embed**, never plain text. The embeds carry only *factual detection output*:
the verdict, the library's ``.warnings``, and which actions ran. They never assert an
authoritative medical claim (``01_sources.md`` §2, ``05_actions.md`` §4).

Interactive pieces use Components v2. The report-fp view is a ``LayoutView`` with a
``Section`` (a ``TextDisplay`` + a danger ``Button``); the button callback is bound
manually with ``_ItemCallback`` (see ``_ReportFpView``). The ``on_click`` hook is set by
the caller so this module never imports the command/bot layer.
"""

from __future__ import annotations

import logging
from typing import Optional, Protocol

import discord
from discord.enums import ButtonStyle
from discord.ui import Button, LayoutView, Section, TextDisplay
from discord.ui.item import _ItemCallback

logger = logging.getLogger(__name__)


class OnClick(Protocol):
    async def __call__(self, interaction: discord.Interaction, media_hash: str) -> None: ...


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


def report_confirmation_embed(*, actions_run: list[str]) -> discord.Embed:
    """Confirmation sent when a user reports a false positive."""
    embed = discord.Embed(
        title="\u2705 Received",
        description=(
            "Thanks for the report. It has been logged for review."
            + f" (Actions taken this time: {', '.join(actions_run)}." if actions_run else ""
        )
        + " Thank you for keeping this guild safe.",
        color=0x2ECC71,
    )
    return embed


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


class _ReportFpView(LayoutView):
    """Components v2 view: a report-fp button that dispatches to ``on_click``."""

    def __init__(
        self,
        *,
        guild_id: int,
        media_hash: str,
        reporter_id: int,
        on_click: Optional[OnClick],
        timeout: float = 180.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.guild_id = guild_id
        self.media_hash = media_hash
        self.reporter_id = reporter_id
        self.on_click = on_click

        section = Section(
            TextDisplay(
                "Report this media as a false positive?\n"
                "It will be added to this guild's whitelist so it is no longer flagged here."
            ),
            accessory=Button(
                label="Report false positive",
                style=ButtonStyle.danger,
                custom_id="ewa_report_fp",
            ),
        )
        self.add_item(section)
        button = section.accessory
        button.callback = _ItemCallback(_run_report, self, button)


async def _run_report(view: _ReportFpView, interaction: discord.Interaction, button: Button) -> None:
    if view.on_click:
        await view.on_click(interaction, view.media_hash)


def report_fp_view(
    *,
    guild_id: int,
    media_hash: str,
    reporter_id: int,
    on_click: Optional[OnClick],
    timeout: float = 180.0,
) -> _ReportFpView:
    """Build the report-fp ``LayoutView``. Sent alongside its mention/log embed."""
    return _ReportFpView(
        guild_id=guild_id,
        media_hash=media_hash,
        reporter_id=reporter_id,
        on_click=on_click,
        timeout=timeout,
    )


def _truncate(text: str, limit: int = 1024) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "\u2026"
