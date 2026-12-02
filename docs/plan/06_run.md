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

## 2. `pyproject.toml` (canonical)

`→ decision`: the authoritative dependency + source config lives in `pyproject.toml`
(project metadata, the `discord.py` floor, and the `epilepsy-warning` pin). Open the file
rather than reading a copy here — this doc is not maintained in lockstep with it. The
`epilepsy-warning` pin is a uv **source** pointing at a **specific commit `rev`** (not a
branch tag), so a rebuild resolves byte-identical code.

Notes:
- **No `[build-system]` is required.** `ewa_bot/` sits at the project root and uv makes it
  importable in `sync`/`run` mode (verified: `uv run -m ewa_bot.main` imports both
  `ewa_bot` and the git-installed `epilepsy_warning`). Adding a build backend would only
  matter if this became a published package.
- **Pin the version and the `rev` together** — they are one logical pin (both in
  `pyproject.toml`). If you change the commit, regenerate the lock (§4).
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

The real file (repository root) keeps the build context small and prevents the local
`.venv` / caches from being copied — they would shadow the build's own. It excludes what uv
rebuilds anyway (`.venv`, `__pycache__`, `*.pyc`, `.git`, `data/`) plus secrets (`.env`).

### 5.2 `Dockerfile` (multi-stage, uv builder + slim runtime)

The build spec lives in the root `Dockerfile` — open it directly rather than read a copy
here that would drift. The committed file also installs `git` (needed for the git-source
build) and sets `UV_COMPILE_BYTECODE` / `UV_LINK_MODE`, which this doc does not repeat.

`→ decision`: a **two-stage** image — the heavy `uv` build happens in the first stage and
the final image only carries the resolved `.venv` + source. Build/run:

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

- **Dependency resolution** was verified on Python 3.14: `uv add` from the pinned GitHub
  commit resolves and installs, and `uv sync` + `uv run -m ewa_bot.main` boots the app. The
  exact locked versions — the `epilepsy-warning` pin and its transitive deps
  (`imageio`, `imageio-ffmpeg`, `numpy`, `Pillow`) — live in `uv.lock`; read them there
  rather than here, since they move when the pin moves.
- **`uv` canonical source form** (declared in `pyproject.toml`, reflected in `uv.lock`): the
  `epilepsy-warning` pin is a git source at a specific `rev` (not a branch tag), so a
  rebuild resolves byte-identical code.
- **`imageio-ffmpeg`** ships its own ffmpeg binary for video, so there is no runtime
  download for the decode — but the **build** still needs network for PyPI + the git commit.

Re-check before shipping: confirm the pinned `rev` in `pyproject.toml` still resolves on
the target Python, and that `uv.lock` is current (see §4). A pinned immutable commit is safer
than a branch long-term — consider a GitHub tag.
