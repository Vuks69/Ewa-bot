"""The bot: event hooks plus the scanning pipeline (``04_architecture.md``).

``EwaBot`` wires the modules together. Detection policy lives in ``scan.py``; the
orchestration below just collects media, hashes it, decides whether to detect, and
runs the resulting actions.

Pipeline (``04_architecture.md`` §3, ``03_telemetry.md`` §2):

    1. cheap short-circuits (bots/webhooks, disabled, bypass)
    2. collect media (uploads + pasted URLs)
    3. hash-first: override → global trigger → detect
    4. run permission-gated actions on any triggering verdict
    5. log the trigger to telemetry when enabled
"""

from __future__ import annotations

import datetime as _dt
import io
import logging
import signal
from typing import Optional

import aiohttp
import discord
from discord.ext import commands

from . import actions as actions_module
from . import media as media_module
from . import presentation
from .caching import Cache, media_hash
from .config import ConfigStore, GuildConfig
from .permissions import ActionPermissions, PermissionContext
from .scan import MediaItem, MediaVerdict, ScanPolicy
from .scan import analyze
from .telemetry import Telemetry

logger = logging.getLogger(__name__)


class EwaBot(commands.Bot):
    """Slash-command bot: scan messages, act on triggering media."""

    def __init__(
        self,
        *,
        data_dir: str,
        telemetry_enabled: bool = False,
        policy: Optional[ScanPolicy] = None,
    ) -> None:
        intents = discord.Intents.default()
        intents.guild_messages = True  # MESSAGE_CREATE
        intents.message_content = True  # privileged — used for scanning only
        intents.members = True  # resolve author roles/hierarchy
        super().__init__(command_prefix=[], help_command=None, intents=intents)

        self._config = ConfigStore(data_dir)
        self._cache = Cache(data_dir)
        self._telemetry = Telemetry(data_dir, telemetry_enabled)
        self._policy = policy or ScanPolicy()
        self._http: Optional[aiohttp.ClientSession] = None

    # --- lifecycle -------------------------------------------------------

    async def on_ready(self) -> None:
        logger.info("Ready as %s (%d guilds)", self.user, len(self.guilds))
        # Mirror per-guild overrides from config into the cache for O(1) lookups.
        for guild in self.guilds:
            config = self._config.load(guild.id)
            self._cache.load_overrides(guild.id, config.override)
        # Slash commands only — register globally. Global commands are available in every
        # guild and this is what earns the "Supports Commands" profile badge.
        await self._register_commands()

        # aiohttp session for pasted-URL fetches. Created in on_ready so the event loop
        # exists; closed in close() (see below).
        self._http = aiohttp.ClientSession()

    async def close(self) -> None:
        """Tear down the aiohttp session before discord.py closes its transport.

        discord.py's ``Client.close()`` (and ``commands.Bot.close()``) does not
        dispatch ``on_close`` — that event is never fired. A SIGINT/SIGTERM shutdown
        therefore ran ``close()`` without ever closing this session, which logged
        ``Unclosed client session``. ``close()`` is the hook discord.py actually
        invokes on every shutdown path (``async with self:`` -> ``close()``), so the
        teardown lives here. discord.py's own transport (gateway + HTTPClient) is
        closed by ``super().close()`` afterwards.
        """
        http = self._http
        self._http = None
        if http is not None:
            try:
                await http.close()
            except Exception as exc:  # noqa: BLE001 - teardown must not raise
                logger.warning("Error closing HTTP session: %s", exc)
        await super().close()

    def install_signal_handlers(self) -> None:
        """Route SIGTERM through the same graceful shutdown as SIGINT.

        ``bot.run()`` only converts SIGINT into ``KeyboardInterrupt``; a container stop
        (Docker's default) sends SIGTERM, which would otherwise kill the loop before
        ``close()`` runs and the aiohttp session is torn down. Forward SIGTERM to
        SIGINT so it flows through the same ``run()`` path. Guarded: ``signal.signal``
        requires the main thread, so skip in non-main contexts (e.g. tests).
        """

        def _handle(signum: int, frame: object) -> None:
            logger.info(
                "Received %s; shutting down gracefully", signal.Signals(signum).name
            )
            signal.raise_signal(signal.SIGINT)

        try:
            signal.signal(signal.SIGTERM, _handle)
        except (ValueError, RuntimeError) as exc:
            logger.debug("Could not install SIGTERM handler: %s", exc)

    # --- config accessors (used by the slash-command layer) --------------

    def config_for(self, guild_id: int) -> GuildConfig:
        return self._config.load(guild_id)

    def save_config(self, guild_id: int, config: GuildConfig) -> None:
        self._config.save(guild_id, config)
        self._cache.load_overrides(guild_id, config.override)

    async def _register_commands(self) -> None:
        # Imported here to avoid a circular import at module load.
        from . import app_commands

        # Register globally. Global commands are available in every guild, and a globally
        # registered command is what earns the "Supports Commands" profile badge.
        # We intentionally do NOT also register per-guild: Discord shows a globally registered
        # command in every guild by default, so a per-guild registration of the same names
        # would show up twice in each guild's command list.
        commands = app_commands.commands()
        for command in commands:
            self.tree.add_command(command)

        await self._sync_global()

    async def _sync_global(self) -> None:
        try:
            synced = await self.tree.sync()
        except discord.HTTPException as exc:
            # A 403 here means the `application.commands` OAuth2 scope is missing. With
            # global-only registration nothing is registered at all, so surface it clearly.
            code = getattr(exc, "code", None) or getattr(exc, "status", None)
            logger.warning(
                "Could not register global slash commands (HTTP %s): %s "
                "(enable the `application.commands` OAuth2 scope for the profile badge)",
                code,
                exc,
            )
        except Exception:  # noqa: BLE001 - command sync must never break on_ready
            logger.exception("Unexpected error registering global slash commands")
        else:
            logger.info(
                "Registered %d global slash commands: %s",
                len(synced),
                ", ".join(c.name for c in synced),
            )

    # --- scanning pipeline ----------------------------------------------

    async def on_message(self, message: discord.Message) -> None:  # noqa: C901 - short-circuit pipeline
        # 1. Cheap short-circuits: ignore bots/webhooks (message.author.bot / webhook_id;
        #    the old is_bot()/is_webhook() helpers do not exist in this discord.py).
        if message.author.bot or message.webhook_id is not None:
            return
        if not isinstance(message.guild, discord.Guild):
            return

        config = self._config.load(message.guild.id)
        if not config.enabled:
            return
        if message.author.id in config.bypass_roles:
            return

        if self._http is None:
            logger.debug("No HTTP session yet; skipping media for %s", message.id)
            return

        # 2. 3. Collect + scan media (uploads + pasted URLs), short-circuiting per pasted URL
        #    so we never fetch renditions we will never analyze. A single pasted link can
        #    yield several media renditions (``01_sources.md`` §5): scan them in order and
        #    stop at the first that triggers, so the renditions of one link count as one
        #    trigger. Direct uploads are one fetch each (no fan-out).
        triggering: list[MediaVerdict] = []
        triggered_sources: set[str] = set()

        # Direct uploads: one fetch each, no candidate fan-out.
        for attachment in message.attachments:
            try:
                data = await media_module._fetch_attachment(
                    attachment,
                    timeout=self._policy.download_timeout_seconds,
                    max_bytes=self._policy.max_bytes,
                )
            except Exception as exc:  # noqa: BLE001 - a bad attachment must not break the pass
                logger.warning("Failed to read attachment for %s: %s", message.id, exc)
                data = None
            if data is None:
                continue
            verdict = await self._scan_one(
                MediaItem(data=data, kind="upload", filename=attachment.filename),
                config,
                message.guild.id,
            )
            if verdict.triggering or verdict.matched_cache:
                triggering.append(verdict)

        # Pasted URLs: consume candidates lazily and stop fetching a URL's renditions once it
        # triggers (so a triggering link never pays for the renditions after its own).
        for url in media_module._extract_urls(message.content):
            try:
                async for item in media_module._sniff_url(
                    url,
                    http=self._http,
                    timeout=self._policy.download_timeout_seconds,
                    max_bytes=self._policy.max_bytes,
                ):
                    item.source_url = url
                    if item.source_url in triggered_sources:
                        continue
                    verdict = await self._scan_one(item, config, message.guild.id)
                    if verdict.triggering or verdict.matched_cache:
                        triggered_sources.add(item.source_url)
                        triggering.append(verdict)
                        break  # stop fetching this link's remaining renditions
            except Exception as exc:  # noqa: BLE001 - a bad URL must not break the pass
                logger.warning("Failed to scan URL %s: %s", message.id, exc)

        # 4. 5. Run actions and log — act before any rate-limit concerns (same pass).
        for verdict in triggering:
            actions_run = await self._run_actions(message, config, verdict)
            self._log_trigger(message, verdict)
            await self._post_log(message, config, verdict, actions_run)

    async def _scan_one(
        self, item: MediaItem, config: GuildConfig, guild_id: int
    ) -> MediaVerdict:
        """Hash-first decision for one media item (``03_telemetry.md`` §2)."""
        verdict = MediaVerdict(item=item)
        digest = media_hash(item.data)
        verdict.digest = digest

        # 3a. Per-guild override wins over the global trigger cache.
        if digest in config.override:
            verdict.skipped_override = True
            return verdict

        # 3b. Bot-global known trigger — trust the prior, run actions, skip detect.
        if self._cache.is_known_trigger(digest):
            verdict.matched_cache = True
            return verdict

        # 3c. Detect.
        result = await analyze(item, policy=self._policy)
        if result is not None and result.is_triggering:
            self._cache.remember_trigger(digest)
            verdict.triggering = True
            verdict.result = result
        return verdict

    async def _run_actions(
        self, message: discord.Message, config: GuildConfig, verdict: MediaVerdict
    ) -> list[str]:
        """Run the enabled, permission-gated actions for one verdict."""
        if message.guild is None or message.guild.me is None:
            return []

        ctx = PermissionContext(
            channel=message.channel,
            guild_me=message.guild.me,
            guild=message.guild,
        )

        runner = actions_module.ActionRunner(
            permissions=ActionPermissions(ctx),
            actions=config.actions,
        )
        return await runner.run(
            message=message,
            author=message.author,
        )

    # --- telemetry -------------------------------------------------------

    def _log_trigger(self, message: discord.Message, verdict: MediaVerdict) -> None:
        """Append a minimal trigger entry to telemetry (hash-first).

        Deliberately lean — ``03_telemetry.md`` §5.1 keeps only what is needed to triage a
        trigger: when, which guild, which media. No per-message or per-author identity and
        no detection internals.
        """
        if not self._telemetry.enabled:
            return
        payload = {
            "ts": _now_iso(),
            "guild_id": message.guild.id,
            "media_hash": verdict.digest,
            "source": verdict.item.source(),
        }
        self._telemetry.log_trigger(payload)

    async def _post_log(
        self,
        message: discord.Message,
        config: GuildConfig,
        verdict: MediaVerdict,
        actions_run: list[str],
    ) -> None:
        """Post a detection log to the configured log channel (``02_config.md`` §field).

        Independent of moderation actions: a detected trigger is logged whenever a log
        channel is configured, even if no action flags are set. Sends an embed (never
        plain text); failures are logged, not fatal.
        """
        if config.log_channel_id is None:
            return
        channel = self.get_channel(config.log_channel_id)
        if channel is None:
            logger.debug(
                "Log channel %s not found; skipping log post", config.log_channel_id
            )
            return
        item = verdict.item
        media = item.source()
        media_url = item.url if item.kind == "url" else None
        files = (
            [
                discord.File(
                    io.BytesIO(item.data), item.filename or "media", spoiler=True
                )
            ]
            if item.kind == "upload"
            else None
        )
        # Staff-only "Report false positive" button on the log embed (`03_telemetry.md` §4.1).
        # The flagged message is gone by the time anyone acts, so this is the only surviving
        # copy; it reports by the durable ``verdict.digest`` captured here.
        from . import app_commands

        view = app_commands.ReportFalsePositiveView(
            bot=self, guild_id=message.guild.id, digest=verdict.digest
        )
        try:
            await channel.send(
                files=files,
                embed=presentation.log_embed(
                    channel_link=f"<#{message.channel.id}>",
                    author_id=message.author.id,
                    media=media,
                    media_url=media_url,
                    actions_run=actions_run,
                ),
                view=view,
            )
        except discord.HTTPException as exc:
            logger.warning("Log post to %s failed: %s", config.log_channel_id, exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Log post failed: %s", exc)


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
