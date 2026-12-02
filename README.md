# Ewa Bot

A minimalistic Discord bot that scans messages for **photoepilepsy-triggering
media** using the
[`epilepsy-warning`](https://github.com/Vuks69/epilepsy-warning) library. It
runs in a Docker/Podman container, is slash-command based, and is built for
minimal latency from message receipt to verdict/action.

## What it does

On every message in a configured guild the bot:

1. Skips bots/webhooks, disabled guilds, and bypass-role members (cheap early
   returns).
2. Collects every **media input** — direct uploads in `message.attachments` and
   **pasted media URLs** parsed from `message.content`.
3. Runs the detection engine (`quick=True`, recall-biased, early-stopping) on
   each media item after a cheap **blake2b hash** first-layer check.
4. On a triggering verdict, runs the configured, permission-gated actions
   (delete / send_warning / send_warning_private / mute / kick / ban) — any independent combo — in the
   same pass, before any rate-limit concerns.
5. Optionally appends to an append-only telemetry log when `TELEMETRY_ENABLED`.

Detection is a **safety aid, not a medical device**. The embeds the bot posts
carry only factual detection output (verdict + library `.warnings`) and never an
authoritative medical claim.

See the authoritative design in [`docs/plan/`](./docs/plan) (this is a
plan-first repo).

## Layout

```
ewa_bot/
  main.py            # load env early (TELEMETRY_ENABLED), configure logging, run bot
  bot.py             # event hooks + the scanning pipeline (wires the modules below)
  app_commands.py    # slash-command definitions (config + diagnostic /ping) + the
                     # staff-only report-fp button on the #mod-log embed
  config.py          # per-guild JSON load/save, settings dataclass, can_configure()
  permissions.py     # config gate + action permission bits + role hierarchy
  media.py           # attachment vs pasted-URL classification; media URL sniffing
  scan.py            # thin wrapper: analyze_file(path, AnalysisOptions(quick=True))
  actions.py         # delete/send_warning/send_warning_private/mute/kick/ban, each permission-gated
  presentation.py    # Discord embeds + Components-v2 (LayoutView) builders
  caching.py         # in-memory hash cache (override + triggering); hash()
  telemetry.py      # trigger log, false-positive log (only if TELEMETRY_ENABLED)
  logging_config.py  # discord.py uses stdlib logging — configure here
```

## Requirements

- Python **3.14** (managed by `uv`).
- `discord.py >= 2.6.0` (Components v2) — PyPI.
- `epilepsy-warning == 0.3.0` — **not on PyPI**; installed from a pinned GitHub
  commit via `[[tool.uv.sources]]` (`pyproject.toml`).

## Local run

```bash
uv python install 3.14          # one-time: pin the interpreter
uv sync                         # resolve + install (writes uv.lock on first run)

# required at runtime:
export DISCORD_TOKEN="your-bot-token"
export TELEMETRY_ENABLED=true   # optional, opt-in telemetry (default: false)
# DATA_DIR defaults to /app/data

uv run python -m ewa_bot.main   # or: ewa  (console script)
```

Slash commands are registered **globally** on startup (see `bot.py`), so they are
available in every guild and the profile shows the "Supports Commands" badge. Global
registration needs the `application.commands` OAuth2 scope enabled on the app;
`DISCORD_APPLICATION_ID` is only needed for OAuth app-style installs.

## Configuration

All configuration is slash commands gated by `can_configure` (Administrator OR
`MANAGE_GUILD` OR a configured admin role). Everything lives under a single `/config`
command group with subcommand groups:

- `/config setup` — set log channel, action flags, bypass roles, admin role.
- `/config show` — show the current per-guild config.
- `/config log set <#channel>` / `/config log clear` — set/clear the log channel.
- `/config actions add <delete,send_warning,...>` / `/config actions remove <...>` — mutate the enabled subset.
- `/config bypass add <role>` / `/config bypass remove <role>`.
- `/config admin add <role>` / `/config admin remove <role>` — set/clear the configurable admin role(s) (validated; `/config admin` with no argument clears the set).
- `/config scan enable` / `/config scan disable`.

When a message is flagged, a log is posted to the log channel. That embed (red, `0xB00020`,
title "Media flagged") carries the origin channel as a `<#id>` link, the author, the media,
and the actions taken — distinct from the yellow `/override request` embed.

Overrides live under a single `/override` command group (replacing the old flat
`list-overrides` / `check-override` / `remove-override` names, with a new `add` to match
`remove`, and `/override request` to request a staff review):

- `/override list` — list this guild's overrides (paginated, ◀/▶ + page select). Gated.
- `/override check [--hash <hex>] [--url <url>] [--attachment <media>]` — check whether a
  hash, URL, attachment, or the replied-to message's media is overridden. Permissive.
- `/override add [--hash <hex>] [--url <url>] [--attachment <media>]` — add media to this
  guild's overrides (false positives) by hash, URL, attachment, or the replied-to
  message's media. Gated. Idempotent per hash.
- `/override remove [--hash <hex>] [--url <url>] [--attachment <media>]` — remove an
  override by hash, URL, attachment, or the replied-to message's media. Gated.
- `/override request [--url <url>] [--attachment <media>]` — scan media (URL or
  attachment only; if neither is given, the replied-to message's media) and, if it
  triggers, post an override review request to the log channel (same log embed + staff
  "Report false positive" button as a flag, minus the channel/actions-taken fields). The
  embed is titled "Request to override flagged media" and names who ran the command.
  Ungated — anyone may run it. Does not mutate config. Acks via follow-up.

Config is stored as one JSON file per guild at `data/config/<guild_id>.json`
(schema version `2`). IDs are 64-bit snowflakes kept as JSON integers.

## Data & persistence

- `data/config/<guild_id>.json` — per-guild config + overrides.
- `data/media/known_triggering.json` — bot-global cache of known-triggering
  media hashes (array of lowercase hex).
- `data/telemetry/triggers.jsonl` — append-only trigger log (if enabled).
- `data/telemetry/false_positives.jsonl` — append-only false-positive log
  (if enabled).

Mount a volume at the data dir so config + telemetry survive restarts. Secrets
(`DISCORD_TOKEN`) are mounted at runtime, never baked into the image.

## Container

Builds frozen from a committed `uv.lock`:

```bash
docker build -t ewa-bot .
docker run -d --name ewa-bot \
  -e DISCORD_TOKEN='...' \
  -e TELEMETRY_ENABLED=true \
  -v "$PWD/data:/app/data" \
  ewa-bot
```

See [`docs/plan/06_run.md`](./docs/plan/06_run.md).

## Intents & permissions

- **Intents (in code):** `GUILD_MESSAGES` + `MESSAGE_CONTENT`. `MESSAGE_CONTENT`
  is privileged — enable it in the Developer Portal **and** in code, or the
  gateway rejects the connection (`DisallowedIntents`, 4014). It is used **only
  for scanning**, never for command parsing (slash commands arrive via
  interactions).
- **Bot role** needs at least `VIEW_CHANNEL`, `SEND_MESSAGES`, `MANAGE_MESSAGES`,
  `MODERATE_MEMBERS` (mute — the modern timed-out permission, *not* legacy
  `MUTE_MEMBERS`), `KICK_MEMBERS`, `BAN_MEMBERS`. The bot's role must sit above
  the target members' highest role for mute/kick/ban — but **not** for delete
  (`MANAGE_MESSAGES`) or `send_warning` (`SEND_MESSAGES`), which ignore role
  hierarchy (`docs/plan/05_actions.md`).

## License

AGPL-3.0-or-later.
