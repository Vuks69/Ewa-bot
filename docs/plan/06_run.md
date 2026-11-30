# 06 — Dependencies & Run Configuration

What the bot needs to run and how to build/run it in a container. Assumes every decision
in `00_init.md`–`05_actions.md`. Verified as of: 2026-11-23 (commands executed against
`uv 0.13.7` on Python 3.14 — see §8).

---

## 1. Dependencies (and why)

Two first-party dependencies, resolved by **uv** (not pip). Everything else is a
transitive dependency that uv resolves automatically.

| Dependency        | Source                                   | Why it is needed                                             |
| ----------------- | ---------------------------------------- | ---------------------------------------------------------- |
| `discord.py`      | PyPI (`>=2.6.0`)                         | The framework: slash-command tree (`discord.appcommands`), the gateway event delivery for scanning (`MESSAGE_CREATE`), and HTTP for fetching pasted-media URLs. `>=2.6.0` is the **floor** — Components v2 (`discord.ui.LayoutView`) landed there (`04_architecture.md` §7). |
| `epilepsy-warning`| GitHub, pinned commit (see §2)           | The only detection engine. On **PyPI? No** — its distribution JSON `Not Found` behind a Cloudflare challenge, so it must be installed from source/GitHub (`01_sources.md` §3). |
| imageio, imageio-ffmpeg, numpy, Pillow | transitive (from `epilepsy-warning`) | Image/video decode the detection library needs. `imageio-ffmpeg` supplies the ffmpeg binary for **video** analysis (`analyze_file` on `.mp4`/`.gif` video). |
| aiohttp/aiohappy  | transitive (from `discord.py`)           | discord.py's async HTTP client — used to fetch pasted-media URL bytes. |

`→ decision`: **record dependencies in `pyproject.toml` for uv, not in a `requirements.txt`**
(a requirements file cannot express the pinned GitHub install cleanly under uv's source
table, and uv's canonical project format is `pyproject.toml` + `uv.lock`). The pinned
commit lives in `[[tool.uv.sources]]` so the lock is reproducible.

---

## 2. `pyproject.toml` (canonical, verified)

`→ decision`: the exact file. The `epilepsy-warning` pin is a uv **source** pointing at a
**specific commit `rev`** (not a branch tag), so a rebuild resolves byte-identical code.

```toml
[project]
name = "ewa-bot"
version = "0.1.0"
description = "Minimalistic Discord bot that scans messages for photoepilepsy-triggering media using epilepsy-warning."
requires-python = ">=3.14"
license = "AGPL-3.0-or-later"
readme = "README.md"

dependencies = [
    # Discord framework: slash commands (no MESSAGE_CONTENT for parsing) + scanning.
    # >=2.6.0 is the floor — Components v2 (discord.ui.LayoutView) landed there.
    "discord.py>=2.6.0",
    # Detection engine. NOT on PyPI; installed from a pinned GitHub commit so builds are reproducible.
    # Version pinned to match the pinned rev; bump both together.
    "epilepsy-warning==0.2.0",
]

[[tool.uv.sources]]
epilepsy-warning = { git = "https://github.com/Vuks69/epilepsy-warning", rev = "5dafb75793ec14bf9b0ac69c00be75874353e109" }

[project.scripts]
ewa = "ewa_bot.main:main"

[tool.uv]
# Interpreter pin (parallel to .python-version); uv selects 3.14 from this / the file.
python = "3.14"
```

Notes:
- **No `[build-system]` is required.** `ewa_bot/` sits at the project root and uv makes it
  importable in `sync`/`run` mode (verified: `uv run -m ewa_bot.main` imports both
  `ewa_bot` and the git-installed `epilepsy_warning`). Adding a build backend would only
  matter if this became a published package.
- **Pin `epilepsy-warning==0.2.0` and the `rev` together** — they are one logical pin. If
  you change the commit, regenerate the lock (§4) and update the version.
- Alternative to the git URL when building off-machine: vendor the local clone and use a
  path source, `epilepsy-warning = { path = "/abs/path/to/epilepsy-warning" }` (or a
  relative `./epilepsy-warning` vendored dir) — useful for air-gapped builds. The git form
  is documented as primary because the container builds fresh.

---

## 3. Local install / dev

```bash
# one-time: pin interpreter + create .venv from .python-version
uv python install 3.14

# resolve + install (writes uv.lock on first run)
uv sync

# run the bot
uv run python -m ewa_bot.main
```

- `python` is pinned by `.python-version` (`3.14`); `uv` selects it automatically.
- `--dev` adds the library's dev extras if you want to run epilepsy-warning's own tests;
  the bot itself does not need them.

---

## 4. Reproducible builds — use the lockfile

`uv.lock` is committed. In the container and in CI always build **frozen** so the exact
locked versions (including the pinned git commit) are used:

```bash
uv sync --frozen          # fail if uv.lock is out of date — enforce reproducibility
```

Regenerate after changing `pyproject.toml`:

```bash
uv lock                     # rewrite uv.lock from pyproject + resolved sources
```

`→ decision`: **commit `uv.lock` and build with `--frozen`**. Never `uv sync` without it in
a container — an unpinned sync could pull a newer `discord.py` that drops Components v2 or
a different `epilepsy-warning` commit.

---

## 5. Container

### 5.1 `.dockerignore`

Keeps the context small and prevents the local `.venv` / caches from being copied (they
would shadow the build's).

```
.venv
__pycache__
*.pyc
.git
.github
docs/plan
tests
*.prof
data/
.env
```

### 5.2 `Dockerfile` (multi-stage, uv builder + slim runtime)

```dockerfile
# syntax=docker/dockerfile:1

# ---- build stage: resolve dependencies with uv ----
FROM ghcr.io/astral-sh/uv:0.13.7 AS builder

# select the pinned interpreter (also driven by .python-version)
RUN uv python install 3.14

WORKDIR /app

# copy manifests first for layer caching
COPY pyproject.toml .python-version uv.lock ./

# resolve dependencies into /app/.venv using the committed lock
RUN uv sync --no-cache --frozen

# copy the rest of the app and re-sync with source in place (still frozen)
COPY . .
RUN uv sync --frozen

# ---- runtime stage ----
FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TELEMETRY_ENABLED=false \
    DATA_DIR=/app/data

# bring the resolved venv from the builder
COPY --from=builder /app/.venv /app/.venv

# project metadata + source (waits on .dockerignore to stay lean)
COPY --from=builder /app/pyproject.toml ./pyproject.toml
COPY --from=builder /app/ewa_bot ./ewa_bot

ENV PATH="/app/.venv/bin:$PATH"
WORKDIR /app

# config (per-guild JSON) and telemetry live here, mounted at runtime, never baked in.
RUN mkdir -p /app/data
VOLUME ["/app/data"]

EXPOSE 8080
CMD ["python", "-m", "ewa_bot.main"]
```

`→ decision`: a **two-stage** image — the heavy `uv` build happens in the first stage and
the final image only carries the resolved `.venv` + source. Build args:

```bash
docker build -t ewa-bot .
docker run -d --name ewa-bot \
  -e DISCORD_TOKEN='...' \
  -e TELEMETRY_ENABLED=true \
  -v "$PWD/data:/app/data" \
  ewa-bot
```

`→ gotcha`: the build **needs network** to fetch PyPI + the git commit. For a fully
air-gapped build, vendor `epilepsy-warning` (path source) and pre-populate the uv cache
(`uv pip download` / `uv sync` on a machine with network, then copy `uv.lock` + cache).
`imageio-ffmpeg` bundles its ffmpeg binary, so no runtime download is required for video.

### 5.3 Graceful shutdown (signals)

`→ decision`: the bot tears down cleanly on both **SIGINT** (`Ctrl-C`) and **SIGTERM**
(Docker's default stop signal), closing the aiohttp session created for pasted-URL fetches.

- `discord.py`'s `bot.run()` only turns **SIGINT** into `KeyboardInterrupt`, which flows
  through the `async with self:` → `close()` teardown. It does **not** handle **SIGTERM**,
  so a `docker stop` would kill the loop before teardown and leave the session open.
  `EwaBot.install_signal_handlers()` (called from `main.py` before `bot.run()`) forwards
  SIGTERM to SIGINT, routing it through the same `close()`.
- `EwaBot.close()` overrides discord.py's `close()` to close `self._http` **first**. This is
  necessary because discord.py never dispatches the `on_close` event (it is not wired into
  `close()`), so the previous `on_close`-based teardown never ran and left the session open
  — the `Unclosed client session` warning on stop. `close()` is the hook discord.py actually
  invokes on every shutdown path, so the aiohttp teardown now runs there; `super().close()`
  then closes discord.py's own transport (gateway + HTTPClient).

---

## 6. Environment variables

| Variable                | Required | Default   | Purpose / notes |
| ----------------------- | -------- | --------- | --------------- |
| `DISCORD_TOKEN`         | yes      | —         | Bot token. Prefer mounting as a secret/file rather than hard-coding; a plain env var is the minimal option. |
| `TELEMETRY_ENABLED`     | no       | `false`   | Opt-in telemetry (`03_telemetry.md` §5). Read before the event loop — cannot be toggled at runtime. |
| `DATA_DIR`              | no       | `/app/data` | Where config JSON + telemetry JSONL are stored. Mount a volume here (`02_config.md` §7). |
| `DISCORD_APPLICATION_ID`| no       | —         | Only needed for OAuth **app-style** installs where the token is not a bot token. Global command registration (done at startup, `04_architecture.md`) uses the application ID derived from `DISCORD_TOKEN`. |

`→ decision`: **gateway intents are set in code** (`discord.Intents`, `04_architecture.md`
§1) — there is no intent env var. `MESSAGE_CONTENT` must be enabled in **both** the
Developer Portal *and* code, or the gateway rejects the connection (`DisallowedIntents`,
4014).

⚠ gotcha: `DISCORD_TOKEN` is a secret — do not bake it into an image layer. Mount it as a
Docker secret, a read-only bind mount of a file, or an environment variable at `run` time.

---

## 7. Verification status

- **`uv add "git+https://github.com/Vuks69/epilepsy-warning@5dafb75…"`** resolves and
  installs on Python 3.14, yielding `discord.py==2.7.1` (satisfies `>=2.6.0`) and
  `epilepsy-warning==0.2.0` from the pinned commit, with `imageio 2.38.2`,
  `imageio-ffmpeg 0.8.1`, `numpy 2.5.5`, `Pillow 13.0.0`.
- **uv canonical source form** (verified in the generated `uv.lock`):
  `epilepsy-warning = { git = "https://github.com/Vuks69/epilepsy-warning", rev =
  "5dafb75793ec14bf9b0ac69c00be75874353e109" }`.
- **App layout** (root `ewa_bot/`, no `[build-system]`, `uv sync` + `uv run -m
  ewa_bot.main`) verified working.
- **`imageio-ffmpeg`** provides the ffmpeg binary for video; bundling means no runtime
  network for the decode, but the **build** still needs network for PyPI + git.

Re-check before shipping: confirm the pinned `rev` still points at `epilepsy-warning`
`0.2.0` on GitHub (commits are mutable to maintainers on a branch; a pinned immutable commit
is safer long-term — consider a GitHub tag instead of a raw commit `rev`).
