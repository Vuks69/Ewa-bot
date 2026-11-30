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

import discord
from discord import app_commands as ac

from .bot import EwaBot
from .caching import media_hash
from .config import ACTION_NAMES
from .scan import MediaItem, MediaVerdict
from .setup_view import SetupConfigView

logger = logging.getLogger(__name__)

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


def _member(interaction: discord.Interaction) -> discord.Member | None:
    """The invoking member, or ``None`` if the command ran outside a guild.

    ``Interaction`` has no ``member`` attribute in discord.py >= 2.x; the invoker is
    ``interaction.user``, which discord.py constructs as a :class:`~discord.Member` when
    the interaction is in a guild (populated from the interaction's ``member`` payload)
    and as a :class:`~discord.User` otherwise.
    """
    user = interaction.user
    return user if isinstance(user, discord.Member) else None


def _authorized(interaction: discord.Interaction) -> bool | None:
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
    interaction: discord.Interaction, role: discord.Role | None = None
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
    return _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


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
    hash_value: str | None = None,
    url: str | None = None,
    attachment: discord.Attachment | None = None,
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
    hash: str | None = None,
    url: str | None = None,
    attachment: discord.Attachment | None = None,
) -> None:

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
    hash: str | None = None,
    url: str | None = None,
    attachment: discord.Attachment | None = None,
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
    hash: str | None = None,
    url: str | None = None,
    attachment: discord.Attachment | None = None,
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
    url: str | None = None,
    attachment: discord.Attachment | None = None,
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

    triggering: MediaVerdict | None = None
    for item in items:
        verdict = await bot._scan_one(item, config, guild_id)
        if verdict.triggering or verdict.matched_cache:
            triggering = verdict
            break

    if triggering is None:
        await interaction.followup.send("No triggering media found.", ephemeral=True)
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


def commands() -> list[ac.Command | ac.Group]:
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
