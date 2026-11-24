"""Slash-command surface: configuration + report-fp (``02_config.md`` §6).

The ``ping`` command is a diagnostic: it reports the gateway heartbeat latency and is not
gated by :func:`permissions.can_configure`.

Slash commands are required here (not optional): they arrive via interactions and do
*not* depend on ``MESSAGE_CONTENT``, so they pass Discord's verified privileged-intent
policy. ``MESSAGE_CONTENT`` is used solely for media scanning (``04_architecture.md`` §1).

Every configuration command is gated by :func:`permissions.can_configure`. The
``report-fp`` command is permissive (any member) and appends to the false-positive log,
which is telemetry-gated.

Each command mutates and immediately persists the per-guild config (``02_config.md`` §6).
The command list is exposed via :func:`commands` for the bot to register on its tree.
"""

from __future__ import annotations

import datetime as _dt
import logging
from typing import Optional

import discord
from discord import app_commands as ac

from .caching import media_hash
from .config import ActionFlags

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


def _bot(interaction: discord.Interaction) -> "EwaBot":  # type: ignore[name-defined]  # noqa: F821
    """Resolve the running :class:`EwaBot` from the interaction (lazy import)."""
    from .bot import EwaBot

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
    return can_configure(guild, member, config.admin_role_id)


def _parse_actions(value: str) -> tuple[list[str], str]:
    """Parse a comma-separated action string. Returns (names, error)."""
    names: list[str] = []
    for raw in value.split(","):
        name = raw.strip().lower()
        if not name:
            continue
        if name not in ACTION_NAMES:
            return [], f"Invalid action '{raw.strip()}'. Valid: {', '.join(ACTION_NAMES)}"
        if name in names:
            continue
        names.append(name)
    if not names:
        return [], "No actions given."
    return names, ""


# --- setup -----------------------------------------------------------------


@ac.command(
    name="setup",
    description="Configure the bot for this guild in one go.",
)
async def setup(interaction: discord.Interaction) -> None:
    from .config import ActionFlags

    ctx = _authorized(interaction)
    if ctx is None:
        await interaction.response.send_message("Run this in a guild.", ephemeral=True)
        return
    if ctx is not True:
        await interaction.response.send_message("You are not authorized to configure this guild.", ephemeral=True)
        return

    bot = _bot(interaction)
    guild = interaction.guild
    config = bot.config_for(guild.id)

    if interaction.options.get("log_channel"):
        config.log_channel_id = interaction.options["log_channel"].id
    if interaction.options.get("admin_role"):
        role = interaction.options["admin_role"]
        # Validate the role exists before saving (``02_config.md`` §3).
        if guild.get_role(role.id) is None:
            await interaction.response.send_message("That role does not exist in this guild.", ephemeral=True)
            return
        config.admin_role_id = role.id
    if interaction.options.get("bypass_roles"):
        config.bypass_roles = {r.id for r in interaction.options["bypass_roles"]}
    if interaction.options.get("actions"):
        names, err = _parse_actions(interaction.options["actions"])
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        flags = ActionFlags()
        for name in names:
            setattr(flags, name, True)
        config.actions = flags

    bot.save_config(guild.id, config)
    await interaction.response.send_message(
        "Configuration saved.", ephemeral=True
    )


# --- config subcommands ----------------------------------------------------


@ac.command(name="config-log", description="Set or clear the channel where triggers are logged.")
async def config_log(interaction: discord.Interaction, channel: Optional[discord.TextChannel]) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message("You are not authorized to configure this guild.", ephemeral=True)
        return
    bot = _bot(interaction)
    config = bot.config_for(interaction.guild.id)
    config.log_channel_id = channel.id if channel else None
    bot.save_config(interaction.guild.id, config)
    target = f"<#{channel.id}>" if channel else "cleared"
    await interaction.response.send_message(f"Log channel set to {target}.", ephemeral=True)


@ac.command(name="config-actions", description="Set the enabled action subset, e.g. delete,send_warning,send_warning_private.")
async def config_actions(interaction: discord.Interaction, actions: str) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message("You are not authorized to configure this guild.", ephemeral=True)
        return
    names, err = _parse_actions(actions)
    if err:
        await interaction.response.send_message(err, ephemeral=True)
        return
    bot = _bot(interaction)
    config = bot.config_for(interaction.guild.id)
    flags = ActionFlags()
    for name in names:
        setattr(flags, name, True)
    config.actions = flags
    bot.save_config(interaction.guild.id, config)
    await interaction.response.send_message(f"Actions enabled: {', '.join(names)}.", ephemeral=True)


@ac.command(name="bypass-add", description="Add a role whose members bypass the scan.")
async def bypass_add(interaction: discord.Interaction, role: discord.Role) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message("You are not authorized to configure this guild.", ephemeral=True)
        return
    bot = _bot(interaction)
    config = bot.config_for(interaction.guild.id)
    config.bypass_roles.add(role.id)
    bot.save_config(interaction.guild.id, config)
    await interaction.response.send_message(f"<@{role.id}> added to bypass roles.", ephemeral=True)


@ac.command(name="bypass-remove", description="Remove a role from the bypass list.")
async def bypass_remove(interaction: discord.Interaction, role: discord.Role) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message("You are not authorized to configure this guild.", ephemeral=True)
        return
    bot = _bot(interaction)
    config = bot.config_for(interaction.guild.id)
    config.bypass_roles.discard(role.id)
    bot.save_config(interaction.guild.id, config)
    await interaction.response.send_message(f"<@{role.id}> removed from bypass roles.", ephemeral=True)


@ac.command(name="admin-role", description="Set or clear the role that may configure (null clears it).")
async def admin_role(
    interaction: discord.Interaction, role: Optional[discord.Role]
) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message("You are not authorized to configure this guild.", ephemeral=True)
        return
    if role and interaction.guild.get_role(role.id) is None:
        await interaction.response.send_message("That role does not exist in this guild.", ephemeral=True)
        return
    bot = _bot(interaction)
    config = bot.config_for(interaction.guild.id)
    config.admin_role_id = role.id if role else None
    bot.save_config(interaction.guild.id, config)
    if role:
        await interaction.response.send_message(
            f"Admin role updated to <@&{role.id}>.", ephemeral=True
        )
    else:
        await interaction.response.send_message("Admin role cleared.", ephemeral=True)


@ac.command(name="enable", description="Enable scanning for this guild.")
async def enable(interaction: discord.Interaction) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message("You are not authorized to configure this guild.", ephemeral=True)
        return
    bot = _bot(interaction)
    config = bot.config_for(interaction.guild.id)
    config.enabled = True
    bot.save_config(interaction.guild.id, config)
    await interaction.response.send_message("Scanning enabled.", ephemeral=True)


@ac.command(name="disable", description="Disable scanning for this guild (keeps config).")
async def disable(interaction: discord.Interaction) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message("You are not authorized to configure this guild.", ephemeral=True)
        return
    bot = _bot(interaction)
    config = bot.config_for(interaction.guild.id)
    config.enabled = False
    bot.save_config(interaction.guild.id, config)
    await interaction.response.send_message("Scanning disabled.", ephemeral=True)


@ac.command(name="status", description="Show the current per-guild configuration.")
async def status(interaction: discord.Interaction) -> None:
    bot = _bot(interaction)
    config = bot.config_for(interaction.guild.id)
    flags = config.actions
    fields = [
        f"Enabled: {config.enabled}",
        f"Log channel: {'none' if config.log_channel_id is None else f'<#{config.log_channel_id}>'}",
        f"Admin role: {'none' if config.admin_role_id is None else f'<@{config.admin_role_id}>'}",
        f"Actions: {', '.join(flags.enabled()) or 'none'}",
        f"Bypass roles: {len(config.bypass_roles)}",
        f"Whitelisted hashes: {len(config.whitelist)}",
    ]
    embed = discord.Embed(title="Ewa Bot configuration", description="\n".join(fields), color=0x2ECC71)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@ac.command(name="ping", description="Report the bot's gateway heartbeat latency.")
async def ping(interaction: discord.Interaction) -> None:
    from . import presentation

    bot = _bot(interaction)
    # ``Client.latency`` is the gateway (WebSocket) heartbeat in seconds, or nan until the
    # first heartbeat ack; ``ping_embed`` formats both cases.
    embed = presentation.ping_embed(latency=bot.latency)
    await interaction.response.send_message(embed=embed)


@ac.command(name="report-fp", description="Flag media in the target message as a false positive (logged for review).")
async def report_fp(
    interaction: discord.Interaction,
    message_id: Optional[int] = None,
) -> None:
    from . import media as media_module

    # Telemetry-gated: the false-positive log only exists when telemetry is enabled.
    if not _bot(interaction)._telemetry.enabled:
        await interaction.response.send_message(
            "False-positive reporting requires telemetry (`TELEMETRY_ENABLED`).", ephemeral=True
        )
        return

    bot = _bot(interaction)
    # Any member may report (it only adds to a log).
    if interaction.guild is None:
        await interaction.response.send_message("Run this in a guild.", ephemeral=True)
        return

    target = interaction.message
    if message_id is not None:
        try:
            target = await interaction.channel.fetch_message(message_id)
        except discord.HTTPException:
            await interaction.response.send_message("Could not find that message.", ephemeral=True)
            return

    items = await media_module.collect_media(target, http=bot._http)
    if not items:
        await interaction.response.send_message("No media found in that message to report.", ephemeral=True)
        return

    for item in items:
        bot._telemetry.log_false_positive(
            {
                "ts": _now_iso(),
                "guild_id": interaction.guild.id,
                "reporter_id": interaction.user.id,
                "channel_id": interaction.channel_id,
                "media_hash": media_hash(item.data),
                "source": item.source(),
            }
        )

    await interaction.response.send_message(
        f"Reported {len(items)} media as a false positive for review.", ephemeral=True
    )


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- registration ----------------------------------------------------------


def commands() -> list[ac.Command]:
    """The slash commands, in registration order, for the bot to register on its tree."""
    return [
        setup,
        config_log,
        config_actions,
        bypass_add,
        bypass_remove,
        admin_role,
        enable,
        disable,
        status,
        ping,
        report_fp,
    ]
