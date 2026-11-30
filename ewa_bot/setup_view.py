"""The ``/setup`` settings editor — a Components v2 message view.

Split out of :mod:`ewa_bot.app_commands` (deepening candidate #1 in the architecture
review): this module owns the full editor state machine — pending state, select sync,
v2-message editing, and timeout — while :mod:`ewa_bot.app_commands` keeps slash-command
routing and the lighter views.

The view opens a message showing the guild's current settings as editable dropdowns
(admin role, bypass role, log channel, actions) plus Cancel/Apply buttons usable only by
the invoker (see ``docs/plan/07_setup_view.md``). A ``discord.ui.Select`` caps at 100
options, so any setting whose dropdown would exceed that is shown disabled with a pointer
to its dedicated command.

Depends only on :mod:`ewa_bot.config` and ``discord``; it does not import the command
router, so importing it from :mod:`ewa_bot.app_commands` introduces no import cycle.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING

import discord

from .config import ACTION_NAMES, ActionFlags, GuildConfig

if TYPE_CHECKING:
    from .bot import EwaBot

logger = logging.getLogger(__name__)

#
# ``/setup`` is a Components v2 message view (see ``docs/plan/07_setup_view.md``), not a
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
    guild: discord.Guild, current_id: int | None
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
        self._message: discord.Message | None = None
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
        select: discord.ui.Select | None,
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
    ) -> discord.ui.Select | None:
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
        self, placeholder: str, current_id: int | None
    ) -> discord.ui.Select | None:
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
        except Exception:  # noqa: BLE001, S110 - best-effort re-render; a deleted message is expected after timeout
            pass
        await super().on_timeout()
