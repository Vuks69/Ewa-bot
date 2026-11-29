"""Slash-command surface: configuration (``02_config.md`` §6). Report-fp is a staff-only
button on the #mod-log embed (see :class:`ReportFalsePositiveView`), not a slash command.

The ``ping`` and ``info`` commands are diagnostics: ``ping`` reports the gateway
heartbeat latency and ``info`` explains the bot, both ungated by
:func:`permissions.can_configure`.

Slash commands are required here (not optional): they arrive via interactions and do
*not* depend on ``MESSAGE_CONTENT``, so they pass Discord's verified privileged-intent
policy. ``MESSAGE_CONTENT`` is used solely for media scanning (``04_architecture.md`` §1).

Every configuration command is gated by :func:`permissions.can_configure`. The report-fp
button reuses that gate, so only staff can mark flagged media as a false positive.

Each configuration command mutates and immediately persists the per-guild config
(``02_config.md`` §6). The command list is exposed via :func:`commands` for the bot to
register on its tree.
"""

from __future__ import annotations

import datetime as _dt
import logging
from typing import Optional

import discord
from discord import app_commands as ac

from .bot import EwaBot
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

# Overrides (`03_telemetry.md` §4.1): how many per page in ``list-overrides``, and how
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
    return can_configure(guild, member, config.admin_role_id)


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


@ac.command(
    name="setup",
    description="Configure the bot for this guild in one go.",
)
async def setup(
    interaction: discord.Interaction,
    *,
    log_channel: Optional[discord.TextChannel] = None,
    admin_role: Optional[discord.Role] = None,
    bypass_role: Optional[discord.Role] = None,
    actions: Optional[str] = None,
) -> None:
    from .config import ActionFlags

    ctx = _authorized(interaction)
    if ctx is None:
        await interaction.response.send_message("Run this in a guild.", ephemeral=True)
        return
    if ctx is not True:
        await interaction.response.send_message(
            "You are not authorized to configure this guild.", ephemeral=True
        )
        return

    bot = _bot(interaction)
    guild = interaction.guild
    config = bot.config_for(guild.id)

    if log_channel is not None:
        config.log_channel_id = log_channel.id
    if admin_role is not None:
        # Validate the role exists before saving (``02_config.md`` §3).
        if guild.get_role(admin_role.id) is None:
            await interaction.response.send_message(
                "That role does not exist in this guild.", ephemeral=True
            )
            return
        config.admin_role_id = admin_role.id
    if bypass_role is not None:
        # Accumulate; use /bypass-add and /bypass-remove for finer control.
        config.bypass_roles.add(bypass_role.id)
    if actions is not None:
        names, err = _parse_actions(actions)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        flags = ActionFlags()
        for name in names:
            setattr(flags, name, True)
        config.actions = flags

    bot.save_config(guild.id, config)
    await interaction.response.send_message("Configuration saved.", ephemeral=True)


# --- config subcommands ----------------------------------------------------


@ac.command(
    name="config-log", description="Set or clear the channel where triggers are logged."
)
async def config_log(
    interaction: discord.Interaction, channel: Optional[discord.TextChannel]
) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message(
            "You are not authorized to configure this guild.", ephemeral=True
        )
        return
    bot = _bot(interaction)
    config = bot.config_for(interaction.guild.id)
    config.log_channel_id = channel.id if channel else None
    bot.save_config(interaction.guild.id, config)
    target = f"<#{channel.id}>" if channel else "cleared"
    await interaction.response.send_message(
        f"Log channel set to {target}.", ephemeral=True
    )


@ac.command(
    name="config-actions",
    description="Set the enabled action subset, e.g. delete,send_warning,send_warning_private.",
)
async def config_actions(interaction: discord.Interaction, actions: str) -> None:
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
    config = bot.config_for(interaction.guild.id)
    flags = ActionFlags()
    for name in names:
        setattr(flags, name, True)
    config.actions = flags
    bot.save_config(interaction.guild.id, config)
    await interaction.response.send_message(
        f"Actions enabled: {', '.join(names)}.", ephemeral=True
    )


@ac.command(name="bypass-add", description="Add a role whose members bypass the scan.")
async def bypass_add(interaction: discord.Interaction, role: discord.Role) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message(
            "You are not authorized to configure this guild.", ephemeral=True
        )
        return
    bot = _bot(interaction)
    config = bot.config_for(interaction.guild.id)
    config.bypass_roles.add(role.id)
    bot.save_config(interaction.guild.id, config)
    await interaction.response.send_message(
        f"<@{role.id}> added to bypass roles.", ephemeral=True
    )


@ac.command(name="bypass-remove", description="Remove a role from the bypass list.")
async def bypass_remove(interaction: discord.Interaction, role: discord.Role) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message(
            "You are not authorized to configure this guild.", ephemeral=True
        )
        return
    bot = _bot(interaction)
    config = bot.config_for(interaction.guild.id)
    config.bypass_roles.discard(role.id)
    bot.save_config(interaction.guild.id, config)
    await interaction.response.send_message(
        f"<@{role.id}> removed from bypass roles.", ephemeral=True
    )


@ac.command(
    name="admin-role",
    description="Set or clear the role that may configure (null clears it).",
)
async def admin_role(
    interaction: discord.Interaction, role: Optional[discord.Role]
) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message(
            "You are not authorized to configure this guild.", ephemeral=True
        )
        return
    if role and interaction.guild.get_role(role.id) is None:
        await interaction.response.send_message(
            "That role does not exist in this guild.", ephemeral=True
        )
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
        await interaction.response.send_message(
            "You are not authorized to configure this guild.", ephemeral=True
        )
        return
    bot = _bot(interaction)
    config = bot.config_for(interaction.guild.id)
    config.enabled = True
    bot.save_config(interaction.guild.id, config)
    await interaction.response.send_message("Scanning enabled.", ephemeral=True)


@ac.command(
    name="disable", description="Disable scanning for this guild (keeps config)."
)
async def disable(interaction: discord.Interaction) -> None:
    if _authorized(interaction) is not True:
        await interaction.response.send_message(
            "You are not authorized to configure this guild.", ephemeral=True
        )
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
        f"Admin role: {'none' if config.admin_role_id is None else f'<@&{config.admin_role_id}>'}",
        f"Actions: {', '.join(flags.enabled()) or 'none'}",
        f"Bypass roles: {len(config.bypass_roles)}",
        f"Overrides: {len(config.override)}",
    ]
    embed = discord.Embed(
        title="Ewa Bot configuration", description="\n".join(fields), color=0x2ECC71
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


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


class _OverridePageView(discord.ui.View):
    """Paginated view of one guild's overrides (used by ``list-overrides``).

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


@ac.command(
    name="list-overrides",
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


@ac.command(
    name="check-override",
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


@ac.command(
    name="remove-override",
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
        info,
        list_overrides,
        check_override,
        remove_override,
    ]
