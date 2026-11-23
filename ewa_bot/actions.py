"""Moderation actions: delete / mention / dm / mute / kick / ban (``05_actions.md``).

Actions are **independent and non-blocking** — if one fails (missing bit, hierarchy,
overwrite, ``Forbidden``), the others still run and the failure is logged, never fatal.
Each is gated by its permission bit *and* (where it affects another person) role
hierarchy, evaluated by :class:`permissions.ActionPermissions`.

Execution order is fixed (``05_actions.md`` §4):

    delete -> mention -> dm -> mute -> kick -> ban

``delete`` is the primary action (removes the content) and runs first; the others are
best-effort and never slow or block it. Actions run in the same ``on_message`` pass so
they land before any rate-limit concerns (``04_architecture.md`` §4).
"""

from __future__ import annotations

import datetime as _dt
import logging
from dataclasses import dataclass
from typing import Optional

import discord

from . import presentation
from .permissions import ActionPermissions

logger = logging.getLogger(__name__)

# Timed-out (mute) duration. MODERATE_MEMBERS mutes a member; this bounds how long.
MUTE_DURATION = _dt.timedelta(hours=1)


@dataclass
class ActionRunner:
    """Run the enabled actions for one triggering verdict."""

    permissions: ActionPermissions
    actions: object  # config.ActionFlags
    on_report_fp: object = None

    async def run(
        self,
        *,
        message: discord.Message,
        author: discord.Member,
        source: str,
        warnings: Optional[list[str]] = None,
        reasons: Optional[list[str]] = None,
        media_hash: str = "",
    ) -> list[str]:
        """Run enabled actions that pass their gate; return the ones that ran."""
        actions_run: list[str] = []

        if self.actions.delete and self.permissions.delete(author) and await self._delete(message):
            actions_run.append("delete")

        if self.actions.mention and self.permissions.mention() and await self._mention(
            message, source, warnings, reasons, media_hash
        ):
            actions_run.append("mention")

        if self.actions.dm and self.permissions.dm() and await self._dm(author, source, warnings, reasons):
            actions_run.append("dm")

        if self.actions.mute and self.permissions.mute(author) and await self._mute(author):
            actions_run.append("mute")

        if self.actions.kick and self.permissions.kick(author) and await self._kick(author):
            actions_run.append("kick")

        if self.actions.ban and self.permissions.ban(author) and await self._ban(author):
            actions_run.append("ban")

        return actions_run

    # --- individual actions (already permission-gated by the caller) ---

    async def _delete(self, message: discord.Message) -> bool:
        try:
            await message.delete()
        except discord.Forbidden:
            logger.debug("No permission to delete; skipping")
        except discord.NotFound:
            logger.debug("Message already gone; skipping")
        except Exception as exc:  # noqa: BLE001
            logger.warning("delete failed: %s", exc)
        else:
            return True
        return False

    async def _mention(
        self,
        message: discord.Message,
        source: str,
        warnings: Optional[list[str]],
        reasons: Optional[list[str]],
        media_hash: str = "",
    ) -> bool:
        embed = presentation.trigger_embed(
            warnings=warnings,
            reasons=reasons,
            actions_run=self.actions.enabled(),
            source=source,
        )
        view = None
        if self.on_report_fp is not None:
            view = presentation.report_fp_view(
                guild_id=message.guild.id,
                media_hash=media_hash,
                reporter_id=message.author.id,
                on_click=self.on_report_fp,
            )
        try:
            if view is not None:
                await message.channel.send(embed=embed, view=view)
            else:
                await message.channel.send(embed=embed)
        except Exception as exc:  # noqa: BLE001
            logger.warning("mention failed: %s", exc)
        else:
            return True
        return False

    async def _dm(
        self,
        author: discord.Member,
        source: str,
        warnings: Optional[list[str]],
        reasons: Optional[list[str]],
    ) -> bool:
        try:
            await author.send(
                presentation.trigger_embed(
                    warnings=warnings,
                    reasons=reasons,
                    actions_run=self.actions.enabled(),
                    source=source,
                )
            )
        except discord.Forbidden:
            logger.debug("DM to %s blocked by privacy settings; skipping", author.id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("dm failed: %s", exc)
        else:
            return True
        return False

    async def _mute(self, author: discord.Member) -> bool:
        until = _dt.datetime.now(_dt.timezone.utc) + MUTE_DURATION
        try:
            await author.timeout(until, reason="Flagged for triggering media")
        except discord.Forbidden:
            logger.debug("No permission to mute; skipping")
        except discord.NotFound:
            logger.debug("Member no longer in guild; skipping")
        except Exception as exc:  # noqa: BLE001
            logger.warning("mute failed: %s", exc)
        else:
            return True
        return False

    async def _kick(self, author: discord.Member) -> bool:
        try:
            await author.kick(reason="Flagged for triggering media")
        except discord.Forbidden:
            logger.debug("No permission to kick; skipping")
        except discord.NotFound:
            logger.debug("Member no longer in guild; skipping")
        except Exception as exc:  # noqa: BLE001
            logger.warning("kick failed: %s", exc)
        else:
            return True
        return False

    async def _ban(self, author: discord.Member) -> bool:
        try:
            await author.ban(reason="Flagged for triggering media")
        except discord.Forbidden:
            logger.debug("No permission to ban; skipping")
        except discord.NotFound:
            logger.debug("Member no longer in guild; skipping")
        except Exception as exc:  # noqa: BLE001
            logger.warning("ban failed: %s", exc)
        else:
            return True
        return False
