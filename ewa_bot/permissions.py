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

from discord import Guild, Member, Permissions
from discord.abc import GuildChannel

logger = logging.getLogger(__name__)


# --- config access -------------------------------------------------------


def can_configure(
    guild: Guild, member: Member, admin_role_ids: set[int] | None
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
    return bool(
        admin_role_ids
        and any(_member_has_role(member, role_id) for role_id in admin_role_ids)
    )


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


# Permission bits for the moderation actions (``05_actions.md`` §2). Mute is the modern
# ``MODERATE_MEMBERS`` (1<<40), not the legacy voice ``MUTE_MEMBERS`` (1<<22).
MANAGE_MESSAGES = Permissions(manage_messages=True)
SEND_MESSAGES = Permissions(send_messages=True)
MODERATE_MEMBERS = Permissions(moderate_members=True)
KICK_MEMBERS = Permissions(kick_members=True)
BAN_MEMBERS = Permissions(ban_members=True)


@dataclass(frozen=True)
class _ActionSpec:
    """Gate for one moderation action (``05_actions.md`` §2/§3).

    ``bit`` is the permission flag that governs the action (``None`` when no bit governs
    it — e.g. DMing, which Discord only blocks at send time); ``missing`` is the reason
    text returned when the bot lacks the bit; ``needs_hierarchy`` is True only for the
    role-restricted actions (mute/kick/ban).
    """

    bit: Permissions | None
    missing: str
    needs_hierarchy: bool = False


# The moderation gate, in one place. Message actions gate on the bit only, because
# Manage Messages / Send Messages do not obey the role hierarchy; mute/kick/ban additionally
# require the bot's role to sit above the target's. ``send_warning_private`` has no
# governing bit — Discord privacy blocks it only at send time (caught in actions.py).
ACTION_SPECS: dict[str, _ActionSpec] = {
    "delete": _ActionSpec(MANAGE_MESSAGES, "bot lacks MANAGE_MESSAGES"),
    "send_warning": _ActionSpec(SEND_MESSAGES, "bot lacks SEND_MESSAGES"),
    "send_warning_private": _ActionSpec(None, ""),
    "mute": _ActionSpec(MODERATE_MEMBERS, "bot lacks MODERATE_MEMBERS", True),
    "kick": _ActionSpec(KICK_MEMBERS, "bot lacks KICK_MEMBERS", True),
    "ban": _ActionSpec(BAN_MEMBERS, "bot lacks BAN_MEMBERS", True),
}


class ActionPermissions:
    """Evaluate the permission+hierarchy gate for each action."""

    def __init__(self, context: PermissionContext) -> None:
        self._ctx = context

    def skip_reason(self, action: str, author: Member) -> str:
        """Why ``action`` was blocked ("" when allowed). Drives the ``05_actions.md`` §7
        skip log so a blocked action is never silently swallowed. The gate is a single
        data-driven table (``ACTION_SPECS``) instead of one method per action."""
        spec = ACTION_SPECS[action]
        if spec.bit is not None and not self._ctx.has_bit(spec.bit):
            return spec.missing
        if spec.needs_hierarchy and not self._ctx.ranked_above(author):
            return "bot below target in role hierarchy"
        return ""
