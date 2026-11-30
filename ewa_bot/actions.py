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

        The ordered ``(name, perform, target)`` table below is the only place the action
        set and its execution order are declared; :meth:`_execute` shares the
        gate+run+log logic for every row, so adding an action is one table entry, not a
        copied block (``05_actions.md`` §4/§7).
        """
        steps = [
            ("delete", self._delete, "message"),
            ("send_warning", self._send_warning, "message"),
            ("send_warning_private", self._send_warning_private, "author"),
            ("mute", self._mute, "author"),
            ("kick", self._kick, "author"),
            ("ban", self._ban, "author"),
        ]
        actions_run: list[str] = []
        for name, perform, target in steps:
            if await self._execute(name, perform, target, message, author):
                actions_run.append(name)
        return actions_run

    async def _execute(
        self, name: str, perform, target: str, message: discord.Message, author
    ) -> bool:
        """Gate, run, and log one action; return True if it ran.

        Shared by every row of :meth:`run`. ``perform`` is the action's bound method;
        ``target`` selects which of ``run``'s inputs it operates on (``message`` or
        ``author``). The gate always uses ``author`` (``05_actions.md`` §3/§6).
        """
        if not getattr(self.actions, name):
            return False
        receiver = message if target == "message" else author
        reason = self.permissions.skip_reason(name, author)
        if reason:
            logger.info("action skipped (%s): %s", name, reason)
            return False
        return await perform(receiver)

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
        # A timed mute takes an absolute deadline; kick/ban take only a reason. Shared by
        # the three member mutations below (``05_actions.md`` §4) so the boilerplate lives
        # in one place.
        return await self._member_mutation(
            author,
            op="timeout",
            reason_until=MUTE_DURATION,
            no_perm_msg="No permission to mute",
        )

    async def _kick(self, author: discord.Member) -> bool:
        return await self._member_mutation(
            author, op="kick", no_perm_msg="No permission to kick"
        )

    async def _ban(self, author: discord.Member) -> bool:
        return await self._member_mutation(
            author, op="ban", no_perm_msg="No permission to ban"
        )

    async def _member_mutation(
        self,
        author: discord.Member,
        *,
        op: str,
        reason_until: _dt.timedelta | None = None,
        no_perm_msg: str,
    ) -> bool:
        """Apply ``timeout``/``kick``/``ban`` to ``author`` as one gated operation.

        The three mutations share the same exception handling (``05_actions.md`` §5/§6), so
        they funnel here — deleting a new action is a one-line change in :meth:`run`.
        """
        try:
            if op == "timeout":
                await author.timeout(
                    _dt.datetime.now(_dt.UTC) + reason_until,
                    reason="Flagged for triggering media",
                )
            else:
                await getattr(author, op)(reason="Flagged for triggering media")
        except discord.Forbidden:
            logger.debug("%s; skipping", no_perm_msg)
        except discord.NotFound:
            logger.debug("Member no longer in guild; skipping")
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s failed: %s", op, exc)
        else:
            return True
        return False
