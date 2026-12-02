# AGENTS.md — ewa-bot

Conventions for agents working in this repo. This is a **plan-first** repo: every
implementation decision is recorded in `docs/plan/`. When you change behaviour, update the
relevant planning doc alongside the code.

## Commit messages

Single line, no body, no trailers. The subject is the whole commit message:

- Imperative sentence, lowercase (except names and acronyms), no trailing period.

## What this is

A minimalistic Discord bot that scans messages for **photoepilepsy-triggering media** using
the [`epilepsy-warning`](https://github.com/Vuks69/epilepsy-warning) library. It runs in a
Docker/Podman container, is slash-command based, and is built for minimal latency from
message receipt to verdict/action.

Full context: `docs/plan/00_init.md`. Authoritative decisions: `04_architecture.md`,
`05_actions.md`; config: `02_config.md`; telemetry: `03_telemetry.md`; deps & container:
`06_run.md`; sources: `01_sources.md`.

## Tooling & setup

- **uv** throughout — do **not** use `pip`. Dependencies live in `pyproject.toml`
  (`[[tool.uv.sources]]`) plus a committed `uv.lock`; **no** `requirements.txt`.
- **Python 3.14** (pinned in `.python-version` and `[tool.uv]` in `pyproject.toml`).
- Local: `uv sync` then `uv run python -m ewa_bot.main`. Container builds **frozen**:
  `uv sync --frozen`.

## Linting

- **Run `uvx ruff check` and `uvx ruff format` after every change, and commit when both are
  clean.** Both are in the justfile as `just ruff-check` and `just format`. This repo has
  **no `[tool.ruff]` config**, so ruff runs against its own defaults; keep the check output
  clean and the layout formatted. `ruff check` enforces the style rules this repo uses;
  `ruff format` owns line layout — run it so diffs stay small.
- This applies to **code blocks in documentation** too (markdown). If you add or edit a
  Python code block in `AGENTS.md` or `docs/plan/*.md`, that snippet should still pass
  `ruff check` — ruff only lints real `.py` files, so verify doc snippets by hand or by
  copying them into a temp file.

## Dependencies

Declared in `pyproject.toml` (dependencies + the `[[tool.uv.sources]]` git pin — see
`06_run.md` §2). Key constraints worth remembering here:

- **`discord.py`** — framework (slash commands, gateway delivery, HTTP fetches). The pinned
  floor is the earliest build exposing **Components v2** (`discord.ui.LayoutView`); the exact
  pin is in `pyproject.toml`.
- **`epilepsy-warning`** — the only detection engine. **Not on PyPI** (Cloudflare challenge);
  installed from a **pinned GitHub commit** (`[[tool.uv.sources]]`). Keep the version pin and
  the `rev` together — one logical pin, both in `pyproject.toml`.

## Framework rules (non-negotiable)

- **Slash commands only** — `discord.appcommands.Bot`. No prefix/text commands.
- **`MESSAGE_CONTENT` is used *only* for scanning, never for command parsing.** A bot that
  parses prefixes from message content will not be verified (Discord privileged-intent
  policy — see `01_sources.md` §4). Slash commands arrive via interactions.
- **Embeds for what users read; plain text is fine for acks.** Embeds carry the factual
  verdict + library `.warnings` + actions run for the responses users will actually look
  at — the send_warning action, the log-channel post, and non-ephemeral confirmations.
  Transient ephemeral acks ("Guild enabled", "Could not find that message") may be plain
  text. Interactive pieces use **Components v2** (`discord.ui.LayoutView`). Built in
  `ewa_bot/presentation.py`.
- Embeds convey **factual detection output only — never an authoritative medical claim**.
- **Enable `MESSAGE_CONTENT` in two places** — toggled in the Developer Portal *and* passed
  in-code (no env var), or the gateway rejects the connection with `DisallowedIntents` (4014).

## Detection

- Wrapper `ewa_bot/scan.py` calls `epilepsy_warning.analyze_file(..., AnalysisOptions(quick=True))`.
- `quick=True` (recall-biased, early-stop) is the **default** for low latency.
- Video bytes require a **temp file** (`analyze_bytes` rejects video) — `scan.py` →
  `analyze_file`.

## Pipeline (`ewa_bot/bot.py`, `on_message`)

Short-circuit early to keep latency low:

```
1. if message.author.bot or message.webhook_id is not None: return
2. if not config[guild].enabled: return
3. if author in bypass_roles[guild]: return
4. media = collect_media(message)               # attachments + sniffed pasted URLs (LAZY)
5. verdicts = [await scan_media(m) for m in media]   # stop per URL at first trigger; never fetch the renditions after it
6. if any triggering: run_actions(message, verdicts)   # permission-gated
7. if telemetry_enabled: log_trigger(...)
```

- **Two media inputs:** direct uploads (`message.attachments`, real files) and **pasted URLs**
  (parsed from `message.content`). Pasted-URL detection is heuristic — **sniff actual bytes**,
  never trust the URL extension (`convert.avif?url=…mp4` serves AVIF). Host blocklist (plus an SSRF guard on every fetch)
  rejecting non-media hosts fast. Then sniff the actual bytes — the sniff is the real filter.
- **Early returns** (steps 1–3) plus bounded concurrency, hard download/analysis timeouts,
  and size caps keep the handler fast. Act in the same pass, before rate-limit concerns.
- **Actions** (`05_actions.md`): `mute` is **`MODERATE_MEMBERS` (1<<40)**, not legacy
  `MUTE_MEMBERS` (1<<22) — the usual mistake. Check via `channel.permissions_for(guild.me)`
  + role **hierarchy** (applies channel **overwrites**); never raw bits. Actions are
  **independent/non-blocking** (a failed one is logged, not fatal), `delete` runs first, and
  `send_warning_private` can still fail with `Forbidden` (Discord privacy) — catch and continue.

## Config & data

- **Per-guild JSON config** — no database. Load/save + settings dataclass in `ewa_bot/config.py`.
- **Media hashing**: blake2b-512 as first layer; known-triggering hashes are **bot-global, not
  per-guild**, in a **separate file** `data/media/known_triggering.json` (JSON array of
  lowercase hex). Per-guild **overrides win over** the global triggering cache.
- **Telemetry** is **off by default** (`TELEMETRY_ENABLED=false`), read once before the event
  loop — not runtime-toggleable. Append-only JSONL, **hash-first** (CDN URLs 404).
- `ewa_bot/main.py` loads env early (telemetry) and configures logging.
- **64-bit IDs in JSON.** Guild snowflakes exceed `2**53`, unsafe as JSON numbers under a
  53-bit parser (e.g. default JS). Python's `json` handles them natively — keep them `int`,
  but external readers need big-int support (`02_config.md` §2).

## Module layout (target)

Code is planned, not yet implemented — build from `docs/plan/04_architecture.md`. Layout:

```
ewa_bot/
  __init__.py
  main.py          # load env, logging, run
  bot.py           # event hooks + scanning pipeline
  app_commands.py  # slash commands (config + diagnostic /ping) + the staff-only
                   # report-fp button on the #mod-log embed
  config.py        # per-guild JSON load/save, settings, can_configure();
                   # owns `ACTION_NAMES` (enabled-action flags shared by /config and /setup)
  permissions.py   # config gate + permission bits + role hierarchy
  media.py         # attachment vs pasted-URL classification; URL sniffing
  scan.py          # thin wrapper over epilepsy_warning.analyze_file
  actions.py       # delete/send_warning/send_warning_private/mute/kick/ban, permission-gated
  presentation.py  # embeds + Components v2 (LayoutView) builders
  setup_view.py    # the `/setup` Components v2 message editor (state machine, split out
                   # from app_commands.py; see docs/plan/07_setup_view.md)
  caching.py       # in-memory hash cache + hash()
  telemetry.py     # trigger log, false-positive log (if enabled)
  logging_config.py
```

## Container

- Multi-stage `uv` builder + `python:3.14-slim` runtime (see `06_run.md` §5). Build **frozen**.
- Needs network at build for PyPI + the pinned git commit; `imageio-ffmpeg` bundles ffmpeg, so
  no runtime download for video. For air-gapped builds, vendor `epilepsy-warning` (path
  source) and pre-populate the uv cache.
- Mount a volume at `/app/data` for config + telemetry; **never bake secrets** into an image
  layer — mount `DISCORD_TOKEN` as a secret/file/env at run time.

## Env vars

| Variable               | Required | Default   | Notes |
| ---------------------- | -------- | --------- | ----- |
| `DISCORD_TOKEN`        | yes      | —         | Bot token — mount as secret/file at run time. |
| `TELEMETRY_ENABLED`    | no       | `false`   | Opt-in; read before the loop. |
| `DATA_DIR`             | no       | `/app/data` | Config JSON + telemetry JSONL location. |
| `DISCORD_APPLICATION_ID` | no     | —         | Only for OAuth **app-style** installs (non-bot token). Commands are registered globally at startup, deriving the ID from `DISCORD_TOKEN`. |

## References

- discord.py docs: **https://discordpy.readthedocs.io/en/stable/**
- `epilepsy-warning` source (source of truth for the lib): `docs/plan/01_sources.md`.
- Components v2 landed in discord.py v2.6.0 (`discord.ui.LayoutView`); 2.7.0 added the
  modal component classes.
