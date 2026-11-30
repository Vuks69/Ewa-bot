"""Slash-command surface: configuration (``02_config.md`` §6). Report-fp is a staff-only
button on the #mod-log embed (see :class:`ReportFalsePositiveView`), not a slash command.

Commands are organised as a tree. The ``/config`` group (see :data:`config`) carries all
per-guild configuration: two direct subcommands (``setup`` — the dropdowns editor, and
``show`` — a status summary) plus subcommand groups ``admin`` / ``bypass`` / ``actions``
/ ``scan`` / ``log`` for the settings that take an argument. The former flat names are
now nested under it, matching the intent of each:

* ``admin-role`` -> ``/config admin add`` (no argument still clears the set),
  ``admin-remove`` -> ``/config admin remove``.
* ``bypass-add`` / ``bypass-remove`` -> ``/config bypass add`` / ``/config bypass remove``.
* ``config-actions`` -> ``/config actions add`` / ``/config actions remove`` (the old
  single command replaced the whole set; the two now mutate it incrementally).
* ``enable`` / ``disable`` -> ``/config scan enable`` / ``/config scan disable``.
* ``config-log`` -> ``/config log set`` / ``/config log clear``.
* ``setup`` -> ``/config setup`` and ``status`` -> ``/config show``.

The ``ping`` and ``info`` commands are diagnostics: ``ping`` reports the gateway
heartbeat latency and ``info`` explains the bot, both ungated by
:func:`permissions.can_configure`. The ``/override`` group manages overrides
(``add`` / ``list`` / ``check`` / ``remove``), all gated by `can_configure` except
``check`` (permissive, it only reads config); ``/override request`` is ungated too, but
instead of mutating config it scans media and, if it triggers, posts an override review
request to the log channel (see :func:`override_request`).

Slash commands are required here (not optional): they arrive via interactions and do
*not* depend on ``MESSAGE_CONTENT``, so they pass Discord's verified privileged-intent
policy. ``MESSAGE_CONTENT`` is used solely for media scanning (``04_architecture.md`` §1).

Every configuration subcommand is gated by :func:`permissions.can_configure`. The report-fp
button reuses that gate, so only staff can mark flagged media as a false positive.

Each configuration command mutates and immediately persists the per-guild config
(``02_config.md`` §6). The top-level commands are exposed via :func:`commands` for the bot
to register on its tree; the ``/config`` subcommands are registered as part of the group.
"""

from __future__ import annotations

import datetime as _dt
import io
import logging
from typing import Iterable, Optional, Union

import discord
from discord import app_commands as ac

from .bot import EwaBot
from .caching import media_hash
from .config import ActionFlags, GuildConfig
from .scan import MediaItem, MediaVerdict

logger = logging.getLogger(__name__)

# Valid action flags, in config order.
ACTION_NAMES: tuple[str, ...] = (
    "delete",
    "send_warning",
    "send_warning_private",
    "mute",
    "kick",
    "ban",
)

# Overrides (`03_telemetry.md` §4.1): how many per page in ``/override list``, and how
# wide a window of page numbers the page-select may offer (Discord caps selects at 100).
OVERRIDE_PAGE_SIZE = 10
_MAX_PAGE_OPTIONS = 25


def _bot(interaction: discord.Interaction) -> EwaBot:
    """Resolve the running :class:`EwaBot` from the interaction."""
    bot = interaction.client
    if not isinstance(bot, EwaBot):  # pragma: no cover - defensive
        raise TypeError("interaction is not bound to an EwaBot")
    return bot


def _member(interaction: discord.Interaction) -> Optional[discord.Member]:
    """The invoking member, or ``None`` if the command ran outside a guild.

    ``Interaction`` has no ``member`` attribute in discord.py >= 2.x; the invoker is
    ``interaction.user``, which discord.py constructs as a :class:`~discord.Member` when
    the interaction is in a guild (populated from the interaction's ``member`` payload)
    and as a :class:`~discord.User` otherwise.
    """
    user = interaction.user
    return user if isinstance(user, discord.Member) else None


def _authorized(interaction: discord.Interaction) -> Optional[bool]:
    """``True``/``False`` if the invoker is authorized; ``None`` if not a guild member."""
    from .permissions import can_configure

    guild = interaction.guild
    member = _member(interaction)
    if guild is None or member is None:
        return None
    config = _bot(interaction).config_for(guild.id)
    return can_configure(guild, member, config.admin_roles)


def _parse_actions(value: str) -> tuple[list[str], str]:
    """Parse a comma-separated action string. Returns (names, error)."""
    names: list[str] = []
    for raw in value.split(","):
        name = raw.strip().lower()
        if not name:
            continue
        if name not in ACTION_NAMES:
            return (
                [],
                f"Invalid action '{raw.strip()}'. Valid: {', '.join(ACTION_NAMES)}",
            )
        if name in names:
            continue
        names.append(name)
    if not names:
        return [], "No actions given."
    return names, ""


# --- setup -----------------------------------------------------------------
#
# ``/setup`` is a Components v2 message view (see ``planning/07_setup_view.md``), not a
# parameter command. It opens a message showing the guild's current settings as editable
# dropdowns, with Cancel/Apply buttons usable only by the invoker. A ``discord.ui.Select``
# caps at 100 options, so any setting whose dropdown would exceed that is shown disabled
# with a pointer to its dedicated command.
_MAX_SELECT_OPTIONS = 100


def _option_values(data: dict) -> list[str]:
    """Values chosen in a dropdown, from the singular (single-select) or plural
    (multi-select) key — this fork's interaction payload uses either."""
    value = data.get("value")
    if value is None:
        value = data.get("values")
    if value is None:
        return []
    return [str(v) for v in value] if isinstance(value, (list, tuple)) else [value]


def _role_is_bot(role: discord.Role) -> bool:
    """Whether ``role`` represents the bot itself.

    The removed ``role.bot`` attribute identified the role tagged with the bot's user
    ID. This fork exposes that via ``RoleTags.bot_id`` (and ``Role.is_bot_managed()``),
    so read the underlying tag directly — robust even if ``is_bot_managed()`` is absent.
    """
    tags = getattr(role, "tags", None)
    if tags is None:
        return False
    return getattr(tags, "bot_id", None) is not None


def _role_options(
    guild: discord.Guild, current_ids: Iterable[int]
) -> list[discord.SelectOption]:
    """Role dropdown options: non-bot, non-``@everyone``, most significant first.

    ``current_ids`` are pre-selected (``default=True``) for the admin/bypass multi-select
    dropdowns. The option *list* is independent of the selection, so its length is the
    "N available" figure used for the >100-option fallback note.
    """
    current_ids = set(current_ids)
    roles = [
        role for role in guild.roles if not _role_is_bot(role) and role.id != guild.id
    ]
    roles.sort(key=lambda role: (-role.position, role.name.lower()))
    return [
        discord.SelectOption(
            label=role.name,
            value=str(role.id),
            description=f"@{role.name}",
            default=role.id in current_ids,
        )
        for role in roles
    ]


def _channel_options(
    guild: discord.Guild, current_id: Optional[int]
) -> list[discord.SelectOption]:
    """Text-channel options the bot can view (threads excluded), most significant first."""
    channels = [
        channel
        for channel in guild.text_channels
        if not isinstance(channel, discord.Thread)
    ]
    channels.sort(key=lambda channel: (-channel.position, channel.name))
    return [
        discord.SelectOption(
            label=channel.name or "(untitled)",
            value=str(channel.id),
            default=current_id == channel.id,
        )
        for channel in channels
    ]


def _action_options(config: GuildConfig) -> list[discord.SelectOption]:
    """Action dropdown options; the currently enabled ones are pre-selected."""
    flags = config.actions
    return [
        discord.SelectOption(
            label=name,
            value=name,
            default=getattr(flags, name),
        )
        for name in ACTION_NAMES
    ]


class SetupConfigView(discord.ui.LayoutView):
    """The ``/setup`` message: four dropdowns (admin role, bypass role, log channel,
    actions) plus Cancel/Apply, usable only by the invoker.

    Each dropdown is shown inside a ``Container`` with a ``TextDisplay`` label + description
    right above it, so the selectors carry their own purpose and the message need not
    repeat it. Each dropdown's value is captured on its own interaction (where
    ``interaction.data`` is valid) and stored as pending state; ``Apply`` commits it.
    Untouched dropdowns keep their current value. A dropdown that would exceed the
    100-option cap is rendered disabled.
    """

    def __init__(
        self, *, bot: EwaBot, guild: discord.Guild, config: GuildConfig, invoker_id: int
    ) -> None:
        super().__init__(timeout=600)
        self.bot = bot
        self.guild = guild
        self._invoker_id = invoker_id
        self._message: Optional[discord.Message] = None
        # Set once the editor is replaced by a terminal result (Apply/Cancel/fail) so the
        # timeout path does not re-edit a message that already carries the result.
        self._finished = False

        # Pending state, seeded with the current config so untouched dropdowns are no-ops.
        self._admin_roles: set[int] = set(config.admin_roles)
        self._log_channel_id = config.log_channel_id
        self._bypass_roles: set[int] = set(config.bypass_roles)
        self._actions: set[str] = set(config.actions.enabled())

        self.admin_role = self._role_select(
            "Admin role", config.admin_roles, "/config admin"
        )
        self.bypass_role = self._role_select(
            "Bypass role", config.bypass_roles, "/config bypass"
        )
        self.log_channel = self._channel_select("Log channel", config.log_channel_id)
        self.actions = discord.ui.Select(
            placeholder="Actions",
            options=_action_options(config),
            min_values=0,
            max_values=len(ACTION_NAMES),
        )
        if self.admin_role is not None:
            self.admin_role.callback = self._on_admin
        if self.bypass_role is not None:
            self.bypass_role.callback = self._on_bypass
        if self.log_channel is not None:
            self.log_channel.callback = self._on_log
        self.actions.callback = self._on_actions

        # The instruction line is a top-level TextDisplay — a v2 message carries its text
        # as components, never as message `content` (see `_instruction`). It renders above
        # the settings; each selector shows its own label + description right above it.
        self.add_item(discord.ui.TextDisplay(self._instruction()))

        # Each dropdown is grouped in a Container with its purpose (label + description) as
        # a TextDisplay right above it. The v2 message API only accepts container/layout
        # types at the top level, so every widget lives nested inside a Container/ActionRow.
        settings = discord.ui.Container()
        self._add_setting(
            settings,
            self.admin_role,
            "Admin role",
            "Roles that can configure this bot.",
        )
        self._add_setting(
            settings,
            self.bypass_role,
            "Bypass role",
            "Members with this role are never scanned.",
        )
        self._add_setting(
            settings,
            self.log_channel,
            "Log channel",
            "Where the bot posts triggered-media logs.",
        )
        self._add_setting(
            settings,
            self.actions,
            "Actions",
            "What the bot does when it flags media.",
        )
        self.add_item(settings)

        # Buttons live in their own top-level ActionRow.
        cancel = discord.ui.Button(
            label="Cancel", style=discord.ButtonStyle.danger, custom_id="setup_cancel"
        )
        cancel.callback = self._on_button
        apply = discord.ui.Button(
            label="Apply", style=discord.ButtonStyle.primary, custom_id="setup_apply"
        )
        apply.callback = self._on_button
        self.add_item(discord.ui.ActionRow(cancel, apply))

    def _add_setting(
        self,
        container: discord.ui.Container,
        select: Optional[discord.ui.Select],
        label: str,
        description: str,
    ) -> None:
        # Skip silently when there is no dropdown to show (e.g. no roles in the guild).
        if select is None:
            return
        container.add_item(discord.ui.TextDisplay(f"**{label}**\n{description}"))
        container.add_item(discord.ui.ActionRow(select))

    def _role_select(
        self,
        placeholder: str,
        current_ids: Iterable[int],
        fallback: str,
    ) -> Optional[discord.ui.Select]:
        options = _role_options(self.guild, current_ids)
        if len(options) > _MAX_SELECT_OPTIONS:
            # Too many roles for one dropdown: show the current selection as a disabled
            # widget and point at the fallback command.
            chosen = {str(i) for i in current_ids}
            selected = [o for o in options if o.value in chosen]
            if not selected:
                return None
            return self._disabled(
                f"More than {len(options)} — set with `{fallback}`",
                selected,
                len(selected),
            )
        if not options:
            return None
        return discord.ui.Select(
            placeholder=placeholder,
            options=options,
            min_values=0,
            max_values=len(options),
        )

    def _channel_select(
        self, placeholder: str, current_id: Optional[int]
    ) -> Optional[discord.ui.Select]:
        options = _channel_options(self.guild, current_id)
        if len(options) > _MAX_SELECT_OPTIONS:
            channel = self.guild.get_channel(current_id)
            if channel is None:
                return None
            return self._disabled(
                placeholder,
                [
                    discord.SelectOption(
                        label=channel.name or "(untitled)",
                        value=str(current_id),
                        default=True,
                    )
                ],
                1,
            )
        if not options:
            return None
        return discord.ui.Select(
            placeholder=placeholder, options=options, min_values=1, max_values=1
        )

    @staticmethod
    def _disabled(
        placeholder: str,
        options: list[discord.SelectOption],
        max_values: int,
    ) -> discord.ui.Select:
        return discord.ui.Select(
            placeholder=placeholder,
            options=options,
            min_values=0,
            max_values=max_values,
            disabled=True,
        )

    def _instruction(self) -> str:
        # The selectors carry their own label + description, so the message carries just
        # this instruction line, rendered as a top-level TextDisplay (see
        # `07_setup_view.md`). It must be a component, not message `content`: a v2
        # LayoutView sets MessageFlags.IS_COMPONENTS_V2, and the API rejects `content`
        # (and `embeds`) on such a message (HTTP 400, error 50035); TextDisplay is the
        # documented replacement for message text.
        return "Ewa Bot configuration\nEdit the dropdowns below, then **Apply**."

    async def _ack(self, interaction: discord.Interaction) -> None:
        # Re-render in place so the toggled selector reflects the pick. The instruction is
        # a TextDisplay inside the view and the selectors are the only live display, so the
        # message is re-sent with the view only — a v2 view carries its text as components,
        # never as message `content` (see `_instruction`).
        self._sync_selects()
        await interaction.response.edit_message(view=self)

    def _sync_selects(self) -> None:
        # Keep each widget's shown selection in sync with pending state. This fork
        # serialises a select from its options' ``default`` flags (not ``values``), so a
        # toggle only re-renders correctly if the option defaults are updated too.
        self._set_defaults(self.admin_role, {str(i) for i in self._admin_roles})
        self._set_defaults(self.bypass_role, {str(i) for i in self._bypass_roles})
        self._set_defaults(
            self.log_channel,
            {str(self._log_channel_id)} if self._log_channel_id is not None else set(),
        )
        self._set_defaults(self.actions, set(self._actions))

    @staticmethod
    def _set_defaults(select: discord.ui.Select, values: set[str]) -> None:
        for option in select.options:
            option.default = option.value in values

    async def _on_admin(self, interaction: discord.Interaction) -> None:
        # Multi-select: replace the pending set with the current pick (as ints).
        self._admin_roles = {int(raw) for raw in _option_values(interaction.data)}
        await self._ack(interaction)

    async def _on_bypass(self, interaction: discord.Interaction) -> None:
        # Multi-select toggle, like Actions: replace the pending set with the pick.
        self._bypass_roles = {int(raw) for raw in _option_values(interaction.data)}
        await self._ack(interaction)

    async def _on_log(self, interaction: discord.Interaction) -> None:
        values = _option_values(interaction.data)
        self._log_channel_id = int(values[0]) if values else None
        await self._ack(interaction)

    async def _on_actions(self, interaction: discord.Interaction) -> None:
        self._actions = set(_option_values(interaction.data))
        await self._ack(interaction)

    async def _on_button(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self._invoker_id:
            await interaction.response.send_message(
                "This isn't your setup.", ephemeral=True
            )
            return
        if interaction.data.get("custom_id") == "setup_apply":
            await self._on_apply(interaction)
        else:
            await self._on_cancel(interaction)

    async def _on_apply(self, interaction: discord.Interaction) -> None:
        config = self.bot.config_for(self.guild.id)
        for rid in self._admin_roles:
            if self.guild.get_role(rid) is None:
                return await self._fail(
                    interaction, "An admin role does not exist in this guild."
                )
        if (
            self._log_channel_id is not None
            and self.guild.get_channel(self._log_channel_id) is None
        ):
            return await self._fail(
                interaction, "That log channel does not exist in this guild."
            )
        for rid in self._bypass_roles:
            if self.guild.get_role(rid) is None:
                return await self._fail(
                    interaction, "A bypass role does not exist in this guild."
                )
        invalid = {name for name in self._actions if name not in ACTION_NAMES}
        if invalid:
            return await self._fail(
                interaction, "Unknown action(s): " + ", ".join(sorted(invalid)) + "."
            )

        config.admin_roles = set(self._admin_roles)
        config.log_channel_id = self._log_channel_id
        config.bypass_roles = set(self._bypass_roles)
        flags = ActionFlags()
        for name in ACTION_NAMES:
            setattr(flags, name, name in self._actions)
        config.actions = flags
        self.bot.save_config(self.guild.id, config)
        await self._finish(
            interaction, "Configuration saved", self._summary_text(config), 0x2ECC71
        )

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        await self._finish(interaction, "Cancelled", "No changes were saved.", 0x9B59B6)

    async def _fail(self, interaction: discord.Interaction, message: str) -> None:
        await self._finish(interaction, "Could not save", message, 0xB00020)

    async def _finish(
        self,
        interaction: discord.Interaction,
        title: str,
        description: str,
        colour: int,
    ) -> None:
        # Terminal state. The setup message carries the permanent v2 flag, so it can never
        # be edited to hold an embed or content -- a v2 message accepts only components
        # (see `_instruction`). Edit it in place to a non-interactive result rendered as a
        # TextDisplay inside an accent-coloured Container, rather than sending a new message
        # and deleting the editor.
        self._finished = True
        result = discord.ui.Container(accent_colour=colour)
        result.add_item(discord.ui.TextDisplay(f"**{title}**\n{description}"))
        self.clear_items()
        self.add_item(result)
        try:
            await interaction.response.edit_message(view=self)
        except Exception:
            logger.exception("failed to edit setup message after %s", title)

    def _summary_text(self, config: GuildConfig) -> str:
        admin_label = (
            ", ".join(
                f"<@&{rid}>"
                for rid in sorted(config.admin_roles)
                if self.guild.get_role(rid) is not None
            )
            or "none"
        )
        return "\n".join(
            (
                f"Admin roles: {admin_label}",
                f"Bypass roles: {len(config.bypass_roles)}",
                f"Log channel: {'yes' if config.log_channel_id else 'none'}",
                f"Actions: {', '.join(config.actions.enabled()) or 'none'}",
            )
        )

    async def on_timeout(self) -> None:
        if self._finished:
            # The editor was already replaced in place by a terminal Apply/Cancel/fail
            # result; leaving it as-is and not re-editing the v2 message again.
            return
        try:
            if self._message is not None:
                # Leave the view's components disabled in place (reply ephemeral is
                # unreliable post-timeout). A v2 view carries its text as components, so we
                # re-render the view with each interactive item disabled instead of editing.
                for item in self.walk_children():
                    if item.is_dispatchable():
                        item.disabled = True
                await self._message.edit(view=self)
        except Exception:
            pass
        await super().on_timeout()


# --- /config tree ----------------------------------------------------------
#
# All configuration now lives under a single ``/config`` command group with five
# subcommand groups (``admin`` / ``bypass`` / ``actions`` / ``scan`` / ``log``) and two
# direct subcommands (``setup`` / ``show``). Each subcommand is gated by
# :func:`_authorized` (``can_configure``) and persists the per-guild config. The tree is
# registered as one top-level command: Discord discovers the subcommands from the group,
# so ``commands()`` returns only :data:`config` (plus the diagnostics / override
# commands).

config = ac.Group(name="config", description="Configure this bot's per-guild settings.")
cfg_log = ac.Group(name="log", description="Set or clear the trigger log channel.")
cfg_admin = ac.Group(
    name="admin", description="Manage roles that may configure this bot."
)
cfg_bypass = ac.Group(
    name="bypass", description="Manage roles whose members bypass the scan."
)
cfg_actions = ac.Group(
    name="actions", description="Manage which actions run on a trigger."
)
cfg_scan = ac.Group(
    name="scan", description="Enable or disable scanning for this guild."
)
config.add_command(cfg_log)
config.add_command(cfg_admin)
config.add_command(cfg_bypass)
config.add_command(cfg_actions)
config.add_command(cfg_scan)


@config.command(
    name="setup",
    description="Open the settings editor (dropdowns, then Apply).",
)
async def config_setup(interaction: discord.Interaction) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message(
            "Run this in a guild as an admin."
            if _authorized(interaction) is None
            else "You are not authorized to configure this guild.",
            ephemeral=True,
        )
        return

    bot = _bot(interaction)
    guild = interaction.guild
    guild_config = bot.config_for(guild.id)
    view = SetupConfigView(
        bot=bot, guild=guild, config=guild_config, invoker_id=interaction.user.id
    )
    message = await interaction.response.send_message(view=view, ephemeral=True)
    view._message = message


@config.command(name="show", description="Show the current per-guild configuration.")
async def config_show(interaction: discord.Interaction) -> None:
    bot = _bot(interaction)
    guild_config = bot.config_for(interaction.guild.id)
    flags = guild_config.actions
    fields = [
        f"Enabled: {guild_config.enabled}",
        f"Log channel: {'none' if guild_config.log_channel_id is None else f'<#{guild_config.log_channel_id}>'}",
        f"Admin roles: {', '.join(f'<@&{rid}>' for rid in sorted(guild_config.admin_roles)) or 'none'}",
        f"Actions: {', '.join(flags.enabled()) or 'none'}",
        f"Bypass roles: {len(guild_config.bypass_roles)}",
        f"Overrides: {len(guild_config.override)}",
    ]
    embed = discord.Embed(
        title="Ewa Bot configuration",
        description="\n".join(fields),
        color=0x2ECC71,
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


# --- log -------------------------------------------------------------------


@cfg_log.command(name="set", description="Set the channel where triggers are logged.")
async def log_set(
    interaction: discord.Interaction, channel: discord.TextChannel
) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message(
            "You are not authorized to configure this guild.", ephemeral=True
        )
        return
    bot = _bot(interaction)
    guild_config = bot.config_for(interaction.guild.id)
    guild_config.log_channel_id = channel.id
    bot.save_config(interaction.guild.id, guild_config)
    await interaction.response.send_message(
        f"Log channel set to <#{channel.id}>.", ephemeral=True
    )


@cfg_log.command(name="clear", description="Clear the trigger log channel.")
async def log_clear(interaction: discord.Interaction) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message(
            "You are not authorized to configure this guild.", ephemeral=True
        )
        return
    bot = _bot(interaction)
    guild_config = bot.config_for(interaction.guild.id)
    if guild_config.log_channel_id is None:
        await interaction.response.send_message(
            "No log channel to clear.", ephemeral=True
        )
        return
    guild_config.log_channel_id = None
    bot.save_config(interaction.guild.id, guild_config)
    await interaction.response.send_message("Log channel cleared.", ephemeral=True)


# --- admin -----------------------------------------------------------------


@cfg_admin.command(
    name="add",
    description="Add a role that may configure; with no argument, clears the set.",
)
async def admin_add(
    interaction: discord.Interaction, role: Optional[discord.Role] = None
) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message(
            "You are not authorized to configure this guild.", ephemeral=True
        )
        return
    bot = _bot(interaction)
    guild_config = bot.config_for(interaction.guild.id)
    if role is None:
        if not guild_config.admin_roles:
            await interaction.response.send_message(
                "No admin roles to clear.", ephemeral=True
            )
            return
        guild_config.admin_roles = set()
        bot.save_config(interaction.guild.id, guild_config)
        await interaction.response.send_message("Admin roles cleared.", ephemeral=True)
        return
    if interaction.guild.get_role(role.id) is None:
        await interaction.response.send_message(
            "That role does not exist in this guild.", ephemeral=True
        )
        return
    guild_config.admin_roles.add(role.id)
    bot.save_config(interaction.guild.id, guild_config)
    await interaction.response.send_message(
        f"<@&{role.id}> added to admin roles.", ephemeral=True
    )


@cfg_admin.command(
    name="remove",
    description="Remove a role from the set that may configure.",
)
async def admin_remove(interaction: discord.Interaction, role: discord.Role) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message(
            "You are not authorized to configure this guild.", ephemeral=True
        )
        return
    bot = _bot(interaction)
    guild_config = bot.config_for(interaction.guild.id)
    if role.id not in guild_config.admin_roles:
        await interaction.response.send_message(
            f"<@&{role.id}> is not an admin role.", ephemeral=True
        )
        return
    guild_config.admin_roles.discard(role.id)
    bot.save_config(interaction.guild.id, guild_config)
    await interaction.response.send_message(
        f"<@&{role.id}> removed from admin roles.", ephemeral=True
    )


# --- bypass -----------------------------------------------------------------


@cfg_bypass.command(name="add", description="Add a role whose members bypass the scan.")
async def bypass_add(interaction: discord.Interaction, role: discord.Role) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message(
            "You are not authorized to configure this guild.", ephemeral=True
        )
        return
    bot = _bot(interaction)
    guild_config = bot.config_for(interaction.guild.id)
    guild_config.bypass_roles.add(role.id)
    bot.save_config(interaction.guild.id, guild_config)
    await interaction.response.send_message(
        f"<@{role.id}> added to bypass roles.", ephemeral=True
    )


@cfg_bypass.command(name="remove", description="Remove a role from the bypass list.")
async def bypass_remove(interaction: discord.Interaction, role: discord.Role) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message(
            "You are not authorized to configure this guild.", ephemeral=True
        )
        return
    bot = _bot(interaction)
    guild_config = bot.config_for(interaction.guild.id)
    guild_config.bypass_roles.discard(role.id)
    bot.save_config(interaction.guild.id, guild_config)
    await interaction.response.send_message(
        f"<@{role.id}> removed from bypass roles.", ephemeral=True
    )


# --- actions -----------------------------------------------------------------


@cfg_actions.command(
    name="add",
    description=(
        "Add enabled actions, e.g. delete,send_warning (mutates the current set)."
    ),
)
async def actions_add(interaction: discord.Interaction, actions: str) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message(
            "You are not authorized to configure this guild.", ephemeral=True
        )
        return
    names, err = _parse_actions(actions)
    if err:
        await interaction.response.send_message(err, ephemeral=True)
        return
    bot = _bot(interaction)
    guild_config = bot.config_for(interaction.guild.id)
    flags = guild_config.actions
    for name in names:
        setattr(flags, name, True)
    guild_config.actions = flags
    bot.save_config(interaction.guild.id, guild_config)
    await interaction.response.send_message(
        f"Actions enabled: {', '.join(names)}.", ephemeral=True
    )


@cfg_actions.command(
    name="remove",
    description=("Remove enabled actions, e.g. delete (mutates the current set)."),
)
async def actions_remove(interaction: discord.Interaction, actions: str) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message(
            "You are not authorized to configure this guild.", ephemeral=True
        )
        return
    names, err = _parse_actions(actions)
    if err:
        await interaction.response.send_message(err, ephemeral=True)
        return
    bot = _bot(interaction)
    guild_config = bot.config_for(interaction.guild.id)
    flags = guild_config.actions
    for name in names:
        setattr(flags, name, False)
    guild_config.actions = flags
    bot.save_config(interaction.guild.id, guild_config)
    await interaction.response.send_message(
        f"Actions removed: {', '.join(names)}.", ephemeral=True
    )


# --- scan -------------------------------------------------------------------


@cfg_scan.command(name="enable", description="Enable scanning for this guild.")
async def scan_enable(interaction: discord.Interaction) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message(
            "You are not authorized to configure this guild.", ephemeral=True
        )
        return
    bot = _bot(interaction)
    guild_config = bot.config_for(interaction.guild.id)
    guild_config.enabled = True
    bot.save_config(interaction.guild.id, guild_config)
    await interaction.response.send_message("Scanning enabled.", ephemeral=True)


@cfg_scan.command(
    name="disable",
    description="Disable scanning for this guild (keeps config).",
)
async def scan_disable(interaction: discord.Interaction) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message(
            "You are not authorized to configure this guild.", ephemeral=True
        )
        return
    bot = _bot(interaction)
    guild_config = bot.config_for(interaction.guild.id)
    guild_config.enabled = False
    bot.save_config(interaction.guild.id, guild_config)
    await interaction.response.send_message("Scanning disabled.", ephemeral=True)


@ac.command(name="ping", description="Report the bot's gateway heartbeat latency.")
async def ping(interaction: discord.Interaction) -> None:
    from . import presentation

    bot = _bot(interaction)
    # ``Client.latency`` is the gateway (WebSocket) heartbeat in seconds, or nan until the
    # first heartbeat ack; ``ping_embed`` formats both cases.
    embed = presentation.ping_embed(latency=bot.latency)
    await interaction.response.send_message(embed=embed)


@ac.command(
    name="info",
    description="Show what the bot is, where it lives, and how it's licensed.",
)
async def info(interaction: discord.Interaction) -> None:
    from . import presentation

    # Non-ephemeral and ungated: anyone can ask what the bot does.
    await interaction.response.send_message(embed=presentation.info_embed())


class ReportFalsePositiveView(discord.ui.View):
    """The "Report false positive" button on a #mod-log embed (staff-only).

    The flagged message is deleted by the bot before anyone can act on it, so the only
    surviving copy of the media is this log embed. The button reports by the durable
    ``digest`` (blake2b-512) captured when the embed was posted — not by a message id.
    Marking a false positive adds the digest to the guild's overrides, so a staff click
    resolves it in one step (``03_telemetry.md`` §4.1).
    """

    def __init__(self, *, bot: EwaBot, guild_id: int, digest: str) -> None:
        super().__init__(timeout=None)  # never expires; the log entry persists
        self.bot = bot
        self.guild_id = guild_id
        self.digest = digest
        button = discord.ui.Button(
            label="Report false positive",
            style=discord.ButtonStyle.primary,
            custom_id="fp_report",
        )
        button.callback = self._on_button
        self.add_item(button)

    async def _on_button(self, interaction: discord.Interaction) -> None:
        # Staff-only: adding to the overrides is a config op (`03_telemetry.md` §4.1).
        if _authorized(interaction) is not True:
            await interaction.response.send_message(
                "Only staff can mark this media as a false positive.", ephemeral=True
            )
            return

        config = self.bot.config_for(self.guild_id)
        config.override.add(
            self.digest
        )  # idempotent; also records the first occurrence
        self.bot.save_config(self.guild_id, config)

        # Append to the false-positive telemetry log when telemetry is enabled (optional).
        if self.bot._telemetry.enabled:
            self.bot._telemetry.log_false_positive(
                {
                    "ts": _now_iso(),
                    "guild_id": self.guild_id,
                    "reporter_id": interaction.user.id,
                    "media_hash": self.digest,
                }
            )

        # Disable the button so a successful report can't be repeated, then re-edit the
        # log message to persist the disabled state. `edit_message` is the response and
        # edits the message the button was on; the ack is a separate ephemeral follow-up.
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        await interaction.response.edit_message(view=self)
        await interaction.followup.send(
            f"Marked as a false positive. "
            f"This guild now has {len(config.override)} override(s).",
            ephemeral=True,
        )


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- overrides -----------------------------------------------------------


# Overrides are managed under a single ``/override`` command group with five direct
# subcommands: ``add`` (add media to the overrides), ``list`` (paginated overrides),
# ``check`` (permissive verdict), ``remove`` (remove an override), and ``request`` (scan
# media and post an override review to the log channel if it triggers). The former flat
# names ``list-overrides`` / ``check-override`` / ``remove-override`` are now nested under
# it; ``add`` is the new companion to ``remove``, and ``request`` is the companion to the
# report-fp button. Four are gated by ``can_configure``; ``check`` and ``request`` are
# ungated. Registered as one top-level command, like ``/config``.

override = ac.Group(
    name="override",
    description="Manage this guild's overridden media and request an override review.",
)


class _OverridePageView(discord.ui.View):
    """Paginated view of one guild's overrides (used by ``/override list``).

    Two navigation buttons (previous/next) plus a page-number select. Every navigation
    rebuilds the view for the new page and edits the message in place.
    """

    def __init__(
        self,
        *,
        bot: EwaBot,
        guild_id: int,
        hashes: set[str],
        page: int,
    ) -> None:
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.hashes = sorted(hashes)
        self.total_pages = max(
            1, (len(self.hashes) + OVERRIDE_PAGE_SIZE - 1) // OVERRIDE_PAGE_SIZE
        )
        self.page = max(1, min(page, self.total_pages))

        self.prev = discord.ui.Button(
            emoji="\u25c0", label="Previous", style=discord.ButtonStyle.primary
        )
        self.prev.custom_id = "ov_prev"
        self.prev.callback = self._on_button
        self.add_item(self.prev)

        self.next = discord.ui.Button(
            emoji="\u25b6", label="Next", style=discord.ButtonStyle.primary
        )
        self.next.custom_id = "ov_next"
        self.next.callback = self._on_button
        self.add_item(self.next)

        self.select = discord.ui.Select(
            placeholder="Go to a page", options=self._page_options()
        )
        self.select.callback = self._on_select
        self.add_item(self.select)

    def _slice(self) -> list[str]:
        start = (self.page - 1) * OVERRIDE_PAGE_SIZE
        return self.hashes[start : start + OVERRIDE_PAGE_SIZE]

    def _page_options(self) -> list[discord.SelectOption]:
        # A centered window of page numbers, always exposing the first and last pages.
        lo = max(1, self.page - _MAX_PAGE_OPTIONS)
        hi = min(self.total_pages, self.page + _MAX_PAGE_OPTIONS)
        options: list[discord.SelectOption] = [
            discord.SelectOption(label=str(p), value=str(p)) for p in range(lo, hi + 1)
        ]
        if 1 < lo:
            options.insert(0, discord.SelectOption(label="1", value="1"))
        if self.total_pages > hi:
            options.append(
                discord.SelectOption(
                    label=str(self.total_pages), value=str(self.total_pages)
                )
            )
        for option in options:
            if option.value == str(self.page):
                option.default = True
        return options

    def _embed(self) -> discord.Embed:
        page = self._slice()
        body = (
            "\n".join(f"• {h}" for h in page)
            if page
            else "_None — this guild has no overrides._"
        )
        return discord.Embed(
            title="Overrides",
            description=f"```txt\n{body}\n```",
            color=0x9B59B6,
        ).set_footer(
            text=f"Page {self.page} / {self.total_pages} — {len(self.hashes)} override(s)"
        )

    async def _change(self, interaction: discord.Interaction, page: int) -> None:
        page = max(1, min(page, self.total_pages))
        view = _OverridePageView(
            bot=self.bot, guild_id=self.guild_id, hashes=self.hashes, page=page
        )
        await interaction.response.edit_message(embed=view._embed(), view=view)

    async def _on_button(self, interaction: discord.Interaction) -> None:
        step = -1 if interaction.data.get("custom_id") == "ov_prev" else 1
        await self._change(interaction, self.page + step)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        await self._change(interaction, int(interaction.data["value"]))


@override.command(
    name="list",
    description="List this guild's overridden hashes (paginated).",
)
async def list_overrides(interaction: discord.Interaction) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message(
            "You are not authorized to manage overrides for this guild.", ephemeral=True
        )
        return
    bot = _bot(interaction)
    guild_id = interaction.guild.id
    hashes = bot.config_for(guild_id).override
    if not hashes:
        await interaction.response.send_message(
            "This guild has no overrides.", ephemeral=True
        )
        return
    view = _OverridePageView(bot=bot, guild_id=guild_id, hashes=hashes, page=1)
    await interaction.response.send_message(
        embed=view._embed(), view=view, ephemeral=True
    )


async def _resolve_media_digests(
    interaction: discord.Interaction,
    *,
    bot: EwaBot,
    hash_value: Optional[str] = None,
    url: Optional[str] = None,
    attachment: Optional[discord.Attachment] = None,
) -> list[tuple[str, str]]:
    """Resolve override inputs to ``(digest, source)`` pairs (``02_config.md`` §6).

    The three inputs are mutually exclusive; the first provided wins:

    * ``hash_value`` — used verbatim; it is already a digest, never re-hashed.
    * ``url`` — fetched and sniffed with the same SSRF/blocklist/sniff guard the scanning
      pipeline uses, returning only media.
    * ``attachment`` — its bytes are fetched and hashed.
    * none given — every scannable input on the reply message is collected.
    """
    from . import media as media_module

    if hash_value:
        return [(hash_value.strip().lower(), "hash")]
    if url:
        # ``_sniff_url`` is an async generator over a URL's renditions; a URL's first
        # rendition is enough to answer a hash lookup, so take just the first.
        async for item in media_module._sniff_url(
            url,
            http=bot._http,
            timeout=bot._policy.download_timeout_seconds,
            max_bytes=bot._policy.max_bytes,
        ):
            return [(media_hash(item.data), item.source())]
        return []
    if attachment is not None:
        data = await media_module._fetch_attachment(
            attachment,
            timeout=bot._policy.download_timeout_seconds,
            max_bytes=bot._policy.max_bytes,
        )
        if data is None:
            return []
        return [(media_hash(data), attachment.filename or "attachment")]
    items = [
        item
        async for item in media_module.collect_media(
            interaction.message, http=bot._http
        )
    ]
    return [(media_hash(item.data), item.source()) for item in items]


@override.command(
    name="check",
    description="Check whether a hash, URL, or attachment is overridden.",
)
async def check_override(
    interaction: discord.Interaction,
    hash: Optional[str] = None,
    url: Optional[str] = None,
    attachment: Optional[discord.Attachment] = None,
) -> None:
    from . import media as media_module

    # Permissive: it only reads config (``03_telemetry.md`` §4.1).
    bot = _bot(interaction)
    if interaction.guild is None:
        await interaction.response.send_message("Run this in a guild.", ephemeral=True)
        return

    overrides = bot.config_for(interaction.guild.id).override
    results = await _resolve_media_digests(
        interaction,
        bot=bot,
        hash_value=hash,
        url=url,
        attachment=attachment,
    )
    if not results:
        await interaction.response.send_message(
            "No media found to check.", ephemeral=True
        )
        return
    lines = []
    for digest, source in results:
        verdict = "overridden" if digest in overrides else "not overridden"
        lines.append(f"`{digest}` — {verdict} ({source})")
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


@override.command(
    name="add",
    description="Add media to the overrides (false positives) by hash, URL, or attachment.",
)
async def add_override(
    interaction: discord.Interaction,
    hash: Optional[str] = None,
    url: Optional[str] = None,
    attachment: Optional[discord.Attachment] = None,
) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message(
            "You are not authorized to manage overrides for this guild.", ephemeral=True
        )
        return
    bot = _bot(interaction)
    if interaction.guild is None:
        await interaction.response.send_message("Run this in a guild.", ephemeral=True)
        return
    guild_id = interaction.guild.id
    config = bot.config_for(guild_id)
    results = await _resolve_media_digests(
        interaction,
        bot=bot,
        hash_value=hash,
        url=url,
        attachment=attachment,
    )
    added = 0
    for digest, _source in results:
        if digest not in config.override:
            config.override.add(digest)
            bot._cache.add_override(guild_id, digest)
            added += 1
    if added:
        bot.save_config(guild_id, config)
        await interaction.response.send_message(
            f"Added {added} override(s) to this guild's overrides.",
            ephemeral=True,
        )
    elif results:
        await interaction.response.send_message(
            "All of that input's media are already overridden.", ephemeral=True
        )
    else:
        await interaction.response.send_message(
            "No media found to add.", ephemeral=True
        )


@override.command(
    name="remove",
    description="Remove an override by hash, URL, attachment, or this message's media.",
)
async def remove_override(
    interaction: discord.Interaction,
    hash: Optional[str] = None,
    url: Optional[str] = None,
    attachment: Optional[discord.Attachment] = None,
) -> None:
    from . import media as media_module

    if _authorized(interaction) is not True:
        await interaction.response.send_message(
            "You are not authorized to manage overrides for this guild.", ephemeral=True
        )
        return
    bot = _bot(interaction)
    if interaction.guild is None:
        await interaction.response.send_message("Run this in a guild.", ephemeral=True)
        return
    guild_id = interaction.guild.id
    config = bot.config_for(guild_id)
    results = await _resolve_media_digests(
        interaction,
        bot=bot,
        hash_value=hash,
        url=url,
        attachment=attachment,
    )
    removed = 0
    for digest, _source in results:
        if digest in config.override:
            config.override.discard(digest)
            bot._cache.remove_override(guild_id, digest)
            removed += 1
    if removed:
        bot.save_config(guild_id, config)
        await interaction.response.send_message(
            f"Removed {removed} override(s) from this guild's overrides.",
            ephemeral=True,
        )
    elif results:
        await interaction.response.send_message(
            "None of that input's media are in this guild's overrides.", ephemeral=True
        )
    else:
        await interaction.response.send_message(
            "No media found to remove.", ephemeral=True
        )


@override.command(
    name="request",
    description="Scan media (URL or attachment) and request an override review if flagged.",
)
async def override_request(
    interaction: discord.Interaction,
    url: Optional[str] = None,
    attachment: Optional[discord.Attachment] = None,
) -> None:
    """Scan media and, if it triggers, post an override review to the log channel.

    Ungated like the diagnostics: anyone may run it. It does not mutate config — unlike
    ``add``/``list``/``remove`` it is not gated by ``can_configure``. Only ``url`` /
    ``attachment`` are accepted (not ``hash``); if neither is given, the media in the
    replied-to message is scanned. A trigger (or a bot-global known trigger) posts an
    override request — the same log embed + staff "Report false positive" button as a
    normal flag, but without the channel/actions-taken fields (``presentation``).

    Acked with ``defer`` up front: the scan can take a while, so the interaction is
    acknowledged immediately and the outcome is delivered as a follow-up, never via a late
    primary response (which would 404 or time out).
    """
    from . import media as media_module
    from . import presentation

    bot = _bot(interaction)
    if interaction.guild is None:
        await interaction.response.send_message("Run this in a guild.", ephemeral=True)
        return
    if url is None and attachment is None:
        await interaction.response.send_message(
            "Provide a URL or an attachment.", ephemeral=True
        )
        return

    # Ack now so the interaction never times out while we fetch + scan (up to ~40 s). After
    # deferring, all outcome messages come through ``followup.send``.
    await interaction.response.defer(ephemeral=True)

    guild_id = interaction.guild.id
    config = bot.config_for(guild_id)

    # Collect the media into MediaItems (URLs are sniffed, uploads are hashed) then scan
    # hash-first like the message pipeline, stopping at the first trigger so we never fetch
    # renditions we'll never analyze.
    items: list[MediaItem] = []
    if url:
        async for item in media_module._sniff_url(
            url,
            http=bot._http,
            timeout=bot._policy.download_timeout_seconds,
            max_bytes=bot._policy.max_bytes,
        ):
            item.source_url = url
            items.append(item)
    else:
        data = await media_module._fetch_attachment(
            attachment,
            timeout=bot._policy.download_timeout_seconds,
            max_bytes=bot._policy.max_bytes,
        )
        if data is None:
            await interaction.followup.send(
                "Couldn't fetch that media.", ephemeral=True
            )
            return
        items.append(
            MediaItem(
                data=data,
                kind="upload",
                filename=attachment.filename or "attachment",
            )
        )

    if not items:
        await interaction.followup.send("No media found.", ephemeral=True)
        return

    triggering: Optional[MediaVerdict] = None
    for item in items:
        verdict = await bot._scan_one(item, config, guild_id)
        if verdict.triggering or verdict.matched_cache:
            triggering = verdict
            break

    if triggering is None:
        await interaction.followup.send(
            "No triggering media found.", ephemeral=True
        )
        return

    # Triggering: post an override review to the log channel. This is a review request, so
    # the embed carries only the requester + media line + footer — no origin channel, no
    # actions taken.
    if config.log_channel_id is None:
        await interaction.followup.send(
            "No log channel configured for this guild.", ephemeral=True
        )
        return
    channel = bot.get_channel(config.log_channel_id)
    if channel is None:
        await interaction.followup.send(
            "That log channel couldn't be found.", ephemeral=True
        )
        return

    item = triggering.item
    media = item.source()
    media_url = item.url if item.kind == "url" else None
    files = (
        [discord.File(io.BytesIO(item.data), item.filename or "media", spoiler=True)]
        if item.kind == "upload"
        else None
    )
    view = ReportFalsePositiveView(bot=bot, guild_id=guild_id, digest=triggering.digest)
    try:
        await channel.send(
            files=files,
            embed=presentation.log_request_embed(
                author_id=interaction.user.id,
                media=media,
                media_url=media_url,
            ),
            view=view,
        )
    except discord.HTTPException as exc:
        logger.warning("Override request post failed: %s", exc)
        await interaction.followup.send(
            "Posted the request, but something went wrong sending it.", ephemeral=True
        )
    else:
        await interaction.followup.send(
            "Posted an override request for review.", ephemeral=True
        )


# --- registration ----------------------------------------------------------


def commands() -> list[Union[ac.Command, ac.Group]]:
    """The top-level slash commands, in registration order, for the bot to register on its
    tree. ``/config`` carries all configuration subcommands; the rest are diagnostics
    (``ping`` / ``info``) and the ``/override`` group (``add`` / ``list`` /
    ``check`` / ``remove``)."""
    return [
        config,
        ping,
        info,
        override,
    ]
