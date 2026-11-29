"""Permissions: who may configure, and what the bot may do.

Two distinct permission regimes (``02_config.md`` §3-5):

* **Config access** — Administrator OR MANAGE_GUILD, or a configured admin role. The
  raw Administrator bit is fine here (it ignores hierarchy by design).
* **Moderation actions** — gated on the permission bit *and*, for mute/kick/ban only,
  the bot's role sitting above the target's highest role. Message deletion (Manage
  Messages) and mentions (Send Messages) do **not** obey the role hierarchy — Discord's
  permission hierarchy applies only to role grants/edits/sort and to kick/ban/nickname
  changes (topics/permissions: *otherwise, permissions do not obey the role hierarchy*),
  so they gate on the bit alone. Bit checks ignore hierarchy and channel overwrites, so
  we use the *computed* values from ``channel.permissions_for(bot)`` and role positions,
  not raw ``Permissions`` flags.

Mute is ``MODERATE_MEMBERS`` (1<<40), not legacy ``MUTE_MEMBERS`` (1<<22).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

import discord
from discord import Guild, Member, Permissions
from discord.abc import GuildChannel

logger = logging.getLogger(__name__)


# --- config access -------------------------------------------------------


def can_configure(
    guild: Guild, member: Member, admin_role_ids: Optional[set[int]]
) -> bool:
    """Whether ``member`` may run configuration commands (``02_config.md`` §3).

    A member is authorized if they hold Administrator or MANAGE_GUILD, or if they hold
    **any** of the configured admin roles.
    """
    if member.bot:
        return False
    permissions = member.guild_permissions
    if permissions.administrator or permissions.manage_guild:
        return True
    if admin_role_ids and any(
        _member_has_role(member, role_id) for role_id in admin_role_ids
    ):
        return True
    return False


def _member_has_role(member: Member, role_id: int) -> bool:
    return any(role.id == role_id for role in member.roles)


# --- moderation actions --------------------------------------------------


@dataclass
class PermissionContext:
    """Bundles everything an action check needs, so checks stay pure and testable."""

    channel: GuildChannel
    guild_me: Member
    guild: Guild

    def channel_permissions(self) -> Permissions:
        """Bot's effective permissions in the channel (hierarchy + overwrites applied)."""
        return self.channel.permissions_for(self.guild_me)

    def bot_rank(self) -> int:
        return self.guild_me.top_role.position

    def target_rank(self, target: Member) -> int:
        return target.top_role.position

    def ranked_above(self, target: Member) -> bool:
        """Bot's role sits above the target's highest role (hierarchy check)."""
        return self.bot_rank() > target.top_role.position

    def has_bit(self, bit: Permissions) -> bool:
        # A bitwise test, not ``bit in perms``: BaseFlags has no __contains__ and its
        # __iter__ yields ``(name, bool)`` tuples, so ``bit in perms`` is always False.
        return bool(bit.value & self.channel_permissions().value)


class ActionPermissions:
    """Evaluate the permission+hierarchy gate for each action."""

    def __init__(self, context: PermissionContext) -> None:
        self._ctx = context

    def delete(self, author: Member) -> bool:
        # Deleting another user's message needs only MANAGE_MESSAGES; Manage Messages
        # does NOT obey the role hierarchy (topics/permissions). No hierarchy check.
        return self._ctx.has_bit(Permissions(manage_messages=True))

    def send_warning(self) -> bool:
        return self._ctx.has_bit(Permissions(send_messages=True))

    def send_warning_private(self) -> bool:
        # No permission bit governs DMing; Discord privacy may still block it, caught at
        # send time by actions.py.
        return True

    def mute(self, author: Member) -> bool:
        return self._ctx.has_bit(
            Permissions(moderate_members=True)
        ) and self._ctx.ranked_above(author)

    def kick(self, author: Member) -> bool:
        return self._ctx.has_bit(
            Permissions(kick_members=True)
        ) and self._ctx.ranked_above(author)

    def ban(self, author: Member) -> bool:
        return self._ctx.has_bit(
            Permissions(ban_members=True)
        ) and self._ctx.ranked_above(author)

    def skip_reason(self, action: str, author: Member) -> str:
        """Why ``action`` was blocked ("" when allowed). Drives the ``05_actions.md`` §7
        skip log so a blocked action is never silently swallowed. Keeps the reason in one
        place; couples to the bool gates above."""
        if action == "delete":
            return "" if self.delete(author) else "bot lacks MANAGE_MESSAGES"
        if action == "send_warning":
            return "" if self.send_warning() else "bot lacks SEND_MESSAGES"
        if action == "send_warning_private":
            return ""  # send_warning_private is always gate-allowed
        if action == "mute":
            bit, missing = (
                Permissions(moderate_members=True),
                "bot lacks MODERATE_MEMBERS",
            )
        elif action == "kick":
            bit, missing = Permissions(kick_members=True), "bot lacks KICK_MEMBERS"
        else:  # ban
            bit, missing = Permissions(ban_members=True), "bot lacks BAN_MEMBERS"
        if not self._ctx.has_bit(bit):
            return missing
        if not self._ctx.ranked_above(author):
            return "bot below target in role hierarchy"
        return ""
