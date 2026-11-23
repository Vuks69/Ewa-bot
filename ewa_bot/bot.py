"""The bot: event hooks plus the scanning pipeline (``04_architecture.md``).

``EwaBot`` wires the modules together. Detection policy lives in ``scan.py``; the
orchestration below just collects media, hashes it, decides whether to detect, and
runs the resulting actions.

Pipeline (``04_architecture.md`` §3, ``03_telemetry.md`` §2):

    1. cheap short-circuits (bots/webhooks, disabled, bypass)
    2. collect media (uploads + pasted URLs)
    3. hash-first: whitelist → global trigger → detect
    4. run permission-gated actions on any triggering verdict
    5. log the trigger to telemetry when enabled
"""

from __future__ import annotations

import datetime as _dt
import logging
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

# Attach the report-fp ``LayoutView`` to the mention embed for that long.
_REPORT_FP_TIMEOUT = 180.0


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
        # Mirror per-guild whitelists from config into the cache for O(1) lookups.
        for guild in self.guilds:
            config = self._config.load(guild.id)
            self._cache.load_whitelist(guild.id, config.whitelist)
        # Slash commands only — register on each guild (global sync needs an application id).
        await self._register_commands()

        # aiohttp session for pasted-URL fetches. Created in on_ready so the event loop
        # exists; closed in on_close.
        self._http = aiohttp.ClientSession()

    # --- config accessors (used by the slash-command layer) --------------

    def config_for(self, guild_id: int) -> GuildConfig:
        return self._config.load(guild_id)

    def save_config(self, guild_id: int, config: GuildConfig) -> None:
        self._config.save(guild_id, config)
        self._cache.load_whitelist(guild_id, config.whitelist)

    async def on_close(self) -> None:
        if self._http is not None:
            await self._http.close()

    async def _register_commands(self) -> None:
        # Imported here to avoid a circular import at module load.
        from . import app_commands

        commands = app_commands.commands()
        # Each command must be scoped to the guild when it is added. discord.py only reads a
        # guild's commands from its own map during ``sync(guild=...)``; adding without
        # ``guild=`` registers *global* commands that this per-guild sync would never see.
        # That mismatch is why the first run reported "Synced 0" and nothing showed up.
        for guild in self.guilds:
            for command in commands:
                self.tree.add_command(command, guild=guild)
            logger.info("Added %d slash commands to guild %s", len(commands), guild.id)
            try:
                synced = await self.tree.sync(guild=guild)
            except discord.HTTPException as exc:
                # Surface the HTTP status code so a missing `application.commands` scope
                # (403) is distinguishable from other network failures.
                code = getattr(exc, "code", None) or getattr(exc, "status", None)
                logger.warning(
                    "Could not sync commands to guild %s (HTTP %s): %s",
                    guild.id,
                    code,
                    exc,
                )
            except Exception:  # noqa: BLE001 - command sync must never break on_ready
                logger.exception("Unexpected error syncing commands to guild %s", guild.id)
            else:
                logger.info(
                    "Synced %d slash commands to guild %s: %s",
                    len(synced),
                    guild.id,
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

        # 2. Collect media (uploads + pasted URLs).
        try:
            items = await media_module.collect_media(
                message,
                http=self._http,
                timeout=self._policy.download_timeout_seconds,
                max_bytes=self._policy.max_bytes,
            )
        except Exception as exc:  # noqa: BLE001 - media collection must never break the loop
            logger.warning("Media collection failed for %s: %s", message.id, exc)
            return

        # 3. Hash-first scan; keep only verdicts that should trigger actions.
        triggering: list[MediaVerdict] = []
        for item in items:
            verdict = await self._scan_one(item, config, message.guild.id)
            if verdict.triggering or verdict.matched_cache:
                triggering.append(verdict)

        # 4. 5. Run actions and log — act before any rate-limit concerns (same pass).
        for verdict in triggering:
            actions_run = await self._run_actions(message, config, verdict)
            self._log_trigger(message, verdict, actions_run)

    async def _scan_one(
        self, item: MediaItem, config: GuildConfig, guild_id: int
    ) -> MediaVerdict:
        """Hash-first decision for one media item (``03_telemetry.md`` §2)."""
        verdict = MediaVerdict(item=item)
        digest = media_hash(item.data)
        verdict.digest = digest

        # 3a. Per-guild whitelist wins over the global trigger cache.
        if digest in config.whitelist:
            verdict.skipped_whitelist = True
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
        warnings = self._warnings(verdict.result)
        reasons = self._reasons(verdict.result)
        digest = verdict.digest

        runner = actions_module.ActionRunner(
            permissions=ActionPermissions(ctx),
            actions=config.actions,
            on_report_fp=self._on_report_fp_click,
        )
        return await runner.run(
            message=message,
            author=message.author,
            source=verdict.item.source(),
            warnings=warnings,
            reasons=reasons,
            media_hash=digest,
        )

    # --- telemetry -------------------------------------------------------

    def _log_trigger(
        self, message: discord.Message, verdict: MediaVerdict, actions_run: list[str]
    ) -> None:
        """Append a trigger entry to telemetry (hash-first)."""
        if not self._telemetry.enabled:
            return
        payload = {
            "ts": _now_iso(),
            "guild_id": message.guild.id,
            "channel_id": message.channel.id,
            "author_id": message.author.id,
            "message_id": message.id,
            "media_hash": verdict.digest,
            "source": verdict.item.source(),
            "kind": verdict.item.kind,
            "action": ", ".join(actions_run),
            "quick": self._policy.quick,
            "warnings": self._warnings(verdict.result),
            "matched_cache": verdict.matched_cache,
            "skipped_whitelist": verdict.skipped_whitelist,
        }
        self._telemetry.log_trigger(payload)

    # --- report false positive (button) ----------------------------------

    async def _on_report_fp_click(
        self, interaction: discord.Interaction, media_hash: str
    ) -> None:
        """Button on the mention embed: add the hash to the guild whitelist."""
        guild_id = interaction.guild.id
        config = self._config.load(guild_id)
        promoted = False
        if media_hash:
            if media_hash not in config.whitelist:
                config.whitelist.add(media_hash)
                self._cache.load_whitelist(guild_id, config.whitelist)
                self._config.save(guild_id, config)
                promoted = True
            if self._telemetry.enabled:
                self._telemetry.log_false_positive(
                    {
                        "ts": _now_iso(),
                        "guild_id": guild_id,
                        "reporter_id": interaction.user.id,
                        "channel_id": interaction.channel_id,
                        "media_hash": media_hash,
                    }
                )

        try:
            await self._confirm(interaction, promoted=promoted)
        except discord.HTTPException as exc:  # pragma: no cover - already-acknowledged
            logger.debug("Report-fp confirmation failed: %s", exc)

    async def _confirm(
        self, interaction: discord.Interaction, promoted: bool
    ) -> None:
        embed = presentation.report_confirmation_embed(actions_run=[])
        if promoted:
            embed.set_footer(text="Whitelisted for this guild")
        if interaction.response.is_finished():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    # --- analysis-result helpers -----------------------------------------

    @staticmethod
    def _warnings(result) -> list[str]:
        warnings = getattr(result, "warnings", None) if result is not None else None
        return list(warnings) if warnings else []

    @staticmethod
    def _reasons(result) -> list[str]:
        reasons = getattr(result, "reasons", None) if result is not None else None
        return list(reasons) if reasons else []


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
