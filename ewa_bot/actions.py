"""Moderation actions: delete / send_warning / send_warning_private / mute / kick / ban (``05_actions.md``).

Actions are **independent and non-blocking** — if one fails (missing bit, hierarchy,
overwrite, ``Forbidden``), the others still run and the failure is logged, never fatal.
Each is gated by its permission bit *and* (where it affects another person) role
hierarchy, evaluated by :class:`permissions.ActionPermissions`.

Execution order is fixed (``05_actions.md`` §4):

    delete -> send_warning -> send_warning_private -> mute -> kick -> ban

``delete`` is the primary action (removes the content) and runs first; the others are
best-effort and never slow or block it. Actions run in the same ``on_message`` pass so
they land before any rate-limit concerns (``04_architecture.md`` §4).
"""

from __future__ import annotations

import datetime as _dt
import logging
from dataclasses import dataclass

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

    async def run(
        self,
        *,
        message: discord.Message,
        author: discord.Member,
    ) -> list[str]:
        """Run enabled actions that pass their gate; return the ones that ran.

        Actions blocked by a permission/hierarchy gate are logged with their reason
        (``05_actions.md`` §7) rather than silently skipped.
        """
        actions_run: list[str] = []

        if self.actions.delete:
            reason = self.permissions.skip_reason("delete", author)
            if not reason and await self._delete(message):
                actions_run.append("delete")
            elif reason:
                logger.info("action skipped (delete): %s", reason)

        if self.actions.send_warning:
            reason = self.permissions.skip_reason("send_warning", author)
            if not reason and await self._send_warning(message):
                actions_run.append("send_warning")
            elif reason:
                logger.info("action skipped (send_warning): %s", reason)

        if self.actions.send_warning_private:
            reason = self.permissions.skip_reason("send_warning_private", author)
            if not reason and await self._send_warning_private(author):
                actions_run.append("send_warning_private")
            elif reason:
                logger.info("action skipped (send_warning_private): %s", reason)

        if self.actions.mute:
            reason = self.permissions.skip_reason("mute", author)
            if not reason and await self._mute(author):
                actions_run.append("mute")
            elif reason:
                logger.info("action skipped (mute): %s", reason)

        if self.actions.kick:
            reason = self.permissions.skip_reason("kick", author)
            if not reason and await self._kick(author):
                actions_run.append("kick")
            elif reason:
                logger.info("action skipped (kick): %s", reason)

        if self.actions.ban:
            reason = self.permissions.skip_reason("ban", author)
            if not reason and await self._ban(author):
                actions_run.append("ban")
            elif reason:
                logger.info("action skipped (ban): %s", reason)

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

    async def _send_warning(self, message: discord.Message) -> bool:
        # Header + footer only — no body, no medical claim. The report-fp
        # false-positive flow is a staff-only button on the #mod-log embed
        # (`03_telemetry.md` §4.1), not a slash command.
        embed = presentation.trigger_embed()
        try:
            await message.channel.send(embed=embed)
        except Exception as exc:  # noqa: BLE001
            logger.warning("send_warning failed: %s", exc)
        else:
            return True
        return False

    async def _send_warning_private(self, author: discord.Member) -> bool:
        try:
            await author.send(presentation.trigger_embed())
        except discord.Forbidden:
            logger.debug(
                "send_warning_private to %s blocked by privacy settings; skipping",
                author.id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("send_warning_private failed: %s", exc)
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
