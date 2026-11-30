# 01 — Sources & References

Documentation sources and verified, current facts for implementing the Ewa bot.
Everything below is a live link or a fact checked against source, not recalled
from memory. Where a fact is decision-relevant it is tagged.

Cross-reference: open questions and recommended decisions are in `00_init.md`.
Prefer the source a fact is tagged with if a future reader finds a conflict.

Verified as of: 2026-11-22.

---

## 0. How to use this document

- Each section lists the authoritative source(s), then the facts that matter for
  this bot, then gotchas that have bitten people before.
- Decision-relevant facts and gotchas are marked:
  - `→ decision` — a fact that should drive a design choice.
  - `⚠ gotcha` — a common failure mode.
- When in doubt, read the linked source directly. Library internals change; the
  links are pinned to versions where noted.

---

## 1. Tooling: `uv` (Python interpreter + pip)

`uv` manages both the Python interpreter and the pip installs for this project.
Docs: https://docs.astral.sh/uv/

- **Python versions** — uv installs and manages its own "managed" Python and
  auto-downloads a version when the host lacks it (`uv python install`,
  `.python-version` file, `uv venv --python 3.14`). It targets **Python 3.14+**
  for this project. uv also supports free-threaded 3.14+ interpreters if a later
  latency optimization needs them.
  Source: https://docs.astral.sh/uv/concepts/python-versions/
- **Package install** — `uv pip install <spec>`. Git references:
  - `uv pip install "git+https://github.com/<owner>/<repo>"` (default branch)
  - `...@<tag>`, `...@<commit-sha>`, `...@<branch>` (pinned reference)
  Source: https://docs.astral.sh/uv/pip/packages/#installing-a-package
- **Docker/Podman** — see §5; uv has a first-party Docker integration guide.
  Source: https://docs.astral.sh/uv/guides/integration/docker/

`→ decision`: use `uv` throughout (local dev + container build). Pin a
`.python-version` to `3.14` (or a specific patch) so environments are consistent.

---

## 2. Core detection library: `epilepsy-warning`

Author: Vuks69. This project's own dependency.

- Repository (source of truth): https://github.com/Vuks69/epilepsy-warning
- PyPI: **NOT published** (verified 2026-11-22 — PyPI JSON API returns `Not Found`;
  the HTML page returns a Cloudflare challenge, not a package page).
  ⚠ gotcha: `pip install epilepsy-warning` will not work.
- Local clone used for verification: `/home/vuks/src/epilepsy-warning/`
- Version in use: **0.2.0** (declared in `pyproject.toml`).

### Install from GitHub (via uv — there is no PyPI package)

```bash
# Request Python 3.14; uv downloads a managed copy if the host lacks it
uv venv --python 3.14
. .venv/bin/activate

# Install the detection library straight from GitHub
uv pip install "git+https://github.com/Vuks69/epilepsy-warning@<commit-sha>"
```

- Runtime deps (from `pyproject.toml`): `imageio>=2.31`, `imageio-ffmpeg>=0.4.9`
  (bundles its own ffmpeg binary — no system ffmpeg needed), `numpy>=1.24`,
  `Pillow>=10.0`. License: AGPL-3.0-or-later. `requires-python >= 3.9`.
- CLI entry point: `epilepsy-scan = "epilepsy_warning.cli:main"` (see `pyproject.toml`).

`→ decision` (install): pin to an exact **commit SHA**, not `main`, for reproducible
container builds:
`git+https://github.com/Vuks69/epilepsy-warning@<commit-sha>`. Alternatively vendor
the local clone in-repo (`uv pip install -e "<path-to-clone>"` or a path URL) to avoid
any network access at build time.

### Python API (verified from `src/epilepsy_warning/api.py` and `__init__.py`)

Stable entry points, all accept an optional `AnalysisOptions`:

```python
from epilepsy_warning import (
    analyze_file,
    analyze_bytes,
    analyze_frames,
    AnalysisOptions,
)

# File on disk — streamed frame by frame, no temp file, no network.
result = analyze_file(path, options=None)

# Still image / GIF bytes in memory. VIDEO BYTES ARE REJECTED — the decoder
# needs a seekable file, so write video to a temp path and call analyze_file.
result = analyze_bytes(data, options=None)

# Caller-supplied decoded frames: (frames, timestamps[, durations], options)
result = analyze_frames(frames, timestamps, durations=None, options=None)
```

- `AnalysisOptions(standard="wcag22", display=..., quick=False, ...)` and
  `DisplayGeometry(screen_diagonal_in=, viewing_distance_cm=, aspect_ratio=)`.
- Default profile is `wcag22` (WCAG 2.2 SC 2.3.1). `available_profiles()` lists them.
- Result fields: `.is_triggering` (bool), `.risk` (`"triggering" | "none" |
  "inconclusive"`), `.standard.id`, `.standard.profile_coverage`,
  `.measurements`, `.assumptions`, `.media`, `.warnings`, `.analyzer`
  (name+version), `.quick` (bool), `.inconclusive` (bool), `.reasons`.
  `.to_dict()` (JSON-serializable schema v2) and `.to_json()` for serialization.

`→ decision` (latency + correctness trade-off):
- `quick=True` probes after every frame and stops as soon as a triggering prefix
  is confirmed. It **never misses** content a full scan would flag, but it **can
  over-report** fast-flashing content a full scan would clear (it errs toward
  flagging). On media a full scan would *clear*, quick mode actually runs the full
  scan plus a recall-biased guard (measurably slower on safe media).
  For a moderation scanner that would rather remove borderline content fast,
  `quick=True` matches the stated minimal-latency goal. The result carries
  `.quick = True` and an `"analysis_early_stopped"` warning.
- Video bytes must be written to disk first (`analyze_bytes` rejects them), then
  `analyze_file`. This affects the direct-upload path (see §4).

### CLI (useful for tests, subprocess fallback, or offline checks)

```bash
epilepsy-scan examples/triggering/1.gif      # -> TRIGGERING
epilepsy-scan --json examples/triggering/1.gif
epilepsy-scan --quick clip.mp4
epilepsy-scan --list-standards
```

Exit codes: `0` safe, `1` triggering, `2` error/inconclusive. `--quick` short-circuits
on triggering media. `--json` emits one object per file (array for multiple files).

### Platform notes

- Runs fully offline and deterministically; no platform, Discord, network, or
  temp-file dependencies in the core.
- Video decode uses the bundled imageio-ffmpeg. GIF transparency is composited over
  white; looping GIFs < 1s are analyzed across repeated cycles.

`→ decision`: the library is a safety aid, not a medical device and does not
certify compliance. Surface the `.warnings` (e.g. `profile_coverage_partial`,
`analysis_incomplete`) rather than trusting a single boolean.

---

## 3. discord.py

Docs (current stable, verified reachable 2026-11-22): https://discordpy.readthedocs.io/en/stable/
- Intro / concepts / bot account / invite: https://discordpy.readthedocs.io/en/stable/intro.html
- Full API reference (models, Intents, Permissions, events): https://discordpy.readthedocs.io/en/stable/api.html
- Commands framework (`discord.ext.commands`) and logging setup: under the API index.

Verified facts:
- Python 3.8+ per current docs; depends on `aiohttp`. Install:
  `python3 -m pip install -U discord.py`. The library requires ≥3.9, so the project
  targets **Python 3.14** via `uv` (§1). Verify the exact floor on the
  `version_guarantees` page for the pinned discord.py version.
- Intents are enabled by subclassing and setting flags:
  ```python
  intents = discord.Intents.default()
  intents.message_content = True  # privileged — see Discord API §4
  client = discord.Client(intents=intents)  # `intents` is required in 2.0+
  ```
- `discord.Permissions` holds the permission bits; use
  `channel.permissions_for(member)` / `guild.me.check_permission(...)` to test
  whether the bot may act (see Discord API §4 for the actual bits).
- The `Message` model exposes `.content`, `.attachments` (list of `Attachment`),
  `.author`, `.channel`, `.guild`, `.mentions`, and message-snapshot helpers;
  `Attachment` exposes `.url`, `.proxy_url`, `.width`, `.height`, `.size`,
  `.is_spoiler`, `.filename`, and format hints — the primary input for media
  detection (see §5).

⚠ gotcha: event handlers must be coroutines; the library uses Python's `logging`
module, so configure logging early (see the logging page) or nothing is emitted.

---

## 4. Discord API (intents, permissions, gateway) — current 2026 docs

The Discord developer docs moved from `discord.com/developers/docs` to
`docs.discord.com`. Current, verified 2026-11-22:

- Master index: https://docs.discord.com/llms.txt (use to discover every page)
- Permissions topic: https://docs.discord.com/developers/topics/permissions.md
- Gateway (intents list, lifecycle, sharding): https://docs.discord.com/developers/events/gateway.md
- Gateway events (MESSAGE_CREATE etc.): https://docs.discord.com/developers/events/gateway-events.md
- Privileged Intent Review (threshold + annual re-review):
  https://docs.discord.com/developers/gateway/getting-started-with-privileged-intent-review.md
- "You might not need a privileged intent":
  https://docs.discord.com/developers/gateway/you-might-not-need-a-privileged-intent.md

### Intents (verified from the intents list on gateway.md)

```
GUILD_MESSAGES        (1 << 9)   -> MESSAGE_CREATE, MESSAGE_UPDATE, ...
...
MESSAGE_CONTENT       (1 << 15)  privileged — affects content fields, not an event
```

- `MESSAGE_CONTENT (1 << 15)` is **privileged** and does not map to a single event;
  it gates the `content`, `embeds`, `attachments`, `components`, and `poll` fields
  across message objects everywhere. `GUILD_MESSAGES (1 << 9)` is what actually
  delivers `MESSAGE_CREATE`. `→ decision`: enable `GUILD_MESSAGES` + `MESSAGE_CONTENT`.
  (discord.py maps these to `intents.guild_messages()` / `intents.message_content()`.)
- `GUILD_MODERATION (1 << 2)` delivers `GUILD_BAN_ADD`/`GUILD_BAN_REMOVE` (used for
  the ban action).

### Permissions (verified from permissions.md, current bitfield)

Map the plan's requirements to current bits:

| Plan requirement           | Current flag                 | Value          |
| -------------------------- | ---------------------------- | -------------- |
| Read channel               | `VIEW_CHANNEL`               | `1 << 10`      |
| Manage messages (delete)   | `MANAGE_MESSAGES`            | `1 << 13`      |
| Timeout members (mute)     | `MODERATE_MEMBERS`           | `1 << 40`      |
| Kick members               | `KICK_MEMBERS`               | `1 << 1`       |
| Ban members                | `BAN_MEMBERS`                | `1 << 2`       |
| Send message (log/reply)   | `SEND_MESSAGES`              | `1 << 11`      |

`→ decision`: "mute" maps to **`MODERATE_MEMBERS`** (the modern timed-out-member
permission), **not** the legacy voice `MUTE_MEMBERS` (`1 << 22`, now vestigial).
The bot's role must sit **above** the target members' highest role to kick/ban/mute
(see the "Permission Hierarchy" section of permissions.md).

⚠ gotcha: overwrites and role hierarchy complicate plain bit checks — read the
`compute_permissions` algorithm and the "Permission Overwrites" / "Implicit
Permissions" sections when deciding whether an action is allowed.

### Privileged-intent access (critical, recently changed — verified 2026-11-22)

- Threshold is now **10,000 unique users** who can see your app across all servers
  it is in (was "100 guilds"). Below that you can toggle intents in the Developer
  Portal; above it you must submit for review.
- **Annual re-application** for continued access is now required.
- **Two places** to enable a privileged intent, and both are required or you get a
  `DisallowedIntents` error / `4014` close code:
  1. Developer Portal → **Bot** tab → **Privileged Gateway Intents**.
  2. In code → pass the intent in the `IDENTIFY` `intents` bitmask.
- **Slash commands, not prefix commands.** Message Content must **not** be used to parse
  prefix/text commands. Discord's verified policy states a bot relying on Message Content
  for prefixes "can no longer read the content of messages … the `content` field is
  empty," and such a bot **will not be verified**. Slash commands arrive via interactions
  and require no privileged intent. `→ decision`: all bot commands are slash commands
  (`discord.appcommands`), and `MESSAGE_CONTENT` is used **only** for scanning
  (`04_architecture.md` §1, `02_config.md` §6).
- `→ decision`: document the moderation use case now (specific, not "scan messages"),
  request only `MESSAGE_CONTENT` (not `GUILD_MEMBERS`/`GUILD_PRESENCES`), and describe
  in-memory processing + retention, because review asks for exactly this.

### Rate limits & gateway housekeeping

- Gateway: 120 events/60s per connection; `IDENTIFY` capped at 1000/24h globally
  (resetting a token terminates all sessions). Read the gateway.md "Rate Limiting"
  and "Identifying" sections.
- `→ decision`: keep latency low by acting on `MESSAGE_CREATE` before any rate-limit
  concern; never spam confirmation messages.

---

## 5. Media detection input: URL attachments vs. direct uploads

Discord gives the bot the message object only (with `MESSAGE_CONTENT`); it does not
classify "is this a media URL". The bot must decide.

Sources:
- discord.py `Attachment` model (media URL, format, size): https://discordpy.readthedocs.io/en/stable/api.html (Discord Models → Attachment)
- discord.py `Message.attachments`: same page (Discord Models → Message)
- Discord Message object (`attachments` field requires `MESSAGE_CONTENT`):
  https://docs.discord.com/developers/resources/message.md#message-object

### Taxonomy of media inputs

How the media reaches the bot determines how (and whether) it must be fetched:

- **Direct uploads** (user attaches a file) appear in `message.attachments` as a Discord
  CDN URL. They are always real files; extension varies (`.gif`/`.mp4`/`.avif`, often an
  animated `a/` prefix) but they are files regardless. `→ decision`: analyze the CDN URL
  directly — no sniffing needed, but do not trust the extension to tell you the format.
- **Pasted media URLs** (user pastes a link, e.g. below) arrive as a link in
  `message.content` and are **not** in `message.attachments`; Discord may embed them.
  `→ decision`: these must be fetched and sniffed to be analyzed, since the bot cannot
  otherwise tell a media file from a player/embed page.

`→ decision`: **both** are in scope — the bot scans direct uploads (in
`message.attachments`) *and* pasted media URLs (in `message.content`). Latency is a
concern but does not decide what gets scanned, so neither path is dropped. The former
is always a file (analyze the CDN URL), the latter requires fetch-then-sniff. Keep the
two paths separate in code but run both through the same analysis step.

### ⚠ Gotcha: URL extensions are not a reliable signal

The suffix in a URL's path does **not** reliably indicate the content Discord serves or
that you will fetch. Canonical example:

```
https://gifconvert.vxtwitter.com/convert.avif?url=https://video.twimg.com/tweet_video/HTdxEmoW8AArKBs.mp4
```

The path ends in `.mp4` (copied from the original Twitter video URL in the `url=`
parameter) yet is actually served as an **AVIF** that Discord embeds as a GIF. The
opposite also occurs — a `.avif`/`.gif` suffix does not guarantee that format either.
`→ decision`: do not classify media-type by the URL's extension. The only reliable
signal is the actual content — fetch and sniff the magic bytes / `Content-Type`.

**Latency strategy (pasted URLs only):** since URLs are in scope but latency matters,
reject obvious non-media by **a small host blocklist** before any download (e.g. skip YouTube,
twitter.com/x.com status pages, other embed/player domains), then by an SSRF guard (reject
non-http(S) hosts and any host that is / resolves to a private, loopback, or cloud-metadata
range). For a URL that passes both, fetch and sniff the actual content (extension is
unreliable). For direct
uploads there is no host check needed — they are already files; just analyze (sniffing
is optional, since the CDN URL is a known file). Cap the download size and add a request
timeout so a slow URL cannot blow the latency budget.

URLs are pulled out of `message.content` with a single `https?://…` regex. Prose
punctuation glued around a link — markdown `[text](https://…)`, surrounding parentheses or
`<…>`, or a sentence-ending period/comma — is `rstrip()`ed off the *end* of each match
before it is fetched, because a glued `)` (etc.) 404s on the CDN. An in-path `.` is left
intact (`…image.gif`), so the trim only affects the trailing run.

### ⚠ Gotcha: WebP is sometimes a RIFF container, not a `WEBP` magic prefix

A URL ending in `.webp` is not guaranteed to start with the `WEBP` magic marker.
GIPHY (among others) serves **WebP in a `RIFF` container**: `RIFF` + a 4-byte file
size + `WEBP` + a `VP8`/`VP8L`/`VP8X` chunk. A naive magic sniff that only looks for a
`WEBP` prefix (or that lumps every `RIFF` file into `video/avi`) would misclassify this
as a non-media video and drop it — even though the `Content-Type` correctly says
`image/webp`.
`→ decision`: when sniffing, if the bytes begin `RIFF`, inspect the container id at
offset 8 (`WEBP` → `image/webp`, `WEBM` → `video/webm`) *before* falling back to the
bare-marker table, so a RIFF-wrapped WebP/WebM is recognized as the media it is.

**Unfurling (pages whose real media is linked, not the URL itself):** some hosts serve a
beautified/link URL (e.g. `giphy.com/gifs/<code>`, or `giphy.com/gifs/<slug>-<code>`)
that resolves to an **HTML page**, not the media file — so the URL has no media extension,
yet it *is* media. Two things make detection work:
- Crawl with Discord's own user agent, `Discordbot/2.0`, so the page serves its standard
  preview metadata (Open Graph / Twitter Cards / oEmbed / Schema.org JSON-LD) instead of a
  JavaScript shell. This is how Discord itself builds the preview card.
- When the fetched response is an HTML page rather than media bytes, read a bounded slice
  of the body, prioritizing the page's own hero content first — on Next.js-style embed pages
  the real media is referenced via `<link rel="preload" as="image">` in `<head>`, ahead of the
  social cover — then mine the body for the media it embeds: og:image/og:video,
  `twitter:image`/`twitter:player`, JSON-LD `image`/`thumbnailUrl`/`contentUrl`, then a
  media-extension fallback — and **fetch + sniff each candidate's bytes** (never trust the
  appearance). Candidates are re-guarded (SSRF) and de-duplicated across the walk; the
  first that sniffs as media wins — the set is bounded (`_MAX_MEDIA_CANDIDATES`): a page
  advertises a social-cover thumbnail first that does *not* trigger, while the real content
  is a later rendition. Fetching is **lazy** (`_sniff_url` and `_mine_page` are async
  generators that yield one candidate at a time): the bot consumes candidates and breaks at
  the first that triggers, so a triggering link **never fetches** the renditions that come
  after its own — only the HTML crawl plus the media needed to reach that first trigger are
  downloaded. Without this, every beautified link paid for all ~12 candidate fetches even
  though it stopped at candidate 1 (1.6s -> 0.6s observed on a giphy embed page).
  renditions of one pasted link count as one trigger, reported once via `source_url`. The
  media host itself (e.g. `media*.giphy.com`) is
  served directly with a media `Content-Type`, so no further page mining is needed. The
  media-extension **fallback** is deliberately conservative: it skips obvious site chrome
  (`/static/`, `favicon`, `apple-touch-icon`, `/icons/`, `.ico`) so a page logo, favicon,
  or app icon is never mistaken for the embedded media.

- **`klipy.com` is GIPHY's embed domain** (`static.klipy.com` / `static2.klipy.com` its CDN;
  `giphy.com` the main site). A page like `klipy.com/gifs/<slug-or-code>` serves ~270 media
  renditions in **rotation** ("rendition roulette"): the social `og:image` thumbnail (a
  400x270 compressed `.webp`/`.gif`) does *not* trigger, while the actual GIF (e.g.
  `G6MFHGtp.gif`, 400x270) does, and `og:video` (an `.mp4`) fails to decode. No single
  position in the candidate list is stable, and no cheap signal (size, MIME, frame count)
  reliably separates a triggering rendition from a decoy — you must analyze bytes.
- **Gotcha (head is inside the first 64 KB):** the hero preload sits at ~1 KB and `og:image`
  at ~7 KB, but `_sniff_url` sniffed via `iter_chunked(64 * 1024)`, which pulls the whole
  first 64 KB block before `_read_html_body` runs from the advanced offset (~64 KB) — past
  both the hero and the `og:image`. The hero therefore never reached `_mine_page`, so the bot
  only ever saw the rotating thumbnail. **Fix:** sniff in tiny chunks (`iter_chunked(16)`) so
  the `<head>` reaches the miner; then the hero (`G6MFHGtp.gif`) sorts first and the bounded
  candidate scan triggers reliably (observed 16/16 for `klipy.com/gifs/lights-flashing-1`,
  with no regression on `giphy.com` pages, whose `og:image` already triggers).

- **Gotcha (a flickering social cover on a clean post): a "scan-until-trigger" that also
  scans the `og:image`/`og:video` *covers* false-positives on "rendition roulette" — the
  cover can flicker while the hero the page actually plays is clean
  (`klipy.com/gifs/cyber-monday-cyber-sale`: covers `aRlcKGPK.webp` + `2tyAWaKs.gif`
  trigger, the hero `x7vKTvTP.gif` does not). The hero preload is "the page's own content —
  distinct from the social `og:image` cover", so on Next.js/klipy pages (hero preload
  present) it is the ONLY thing scanned and the covers merely *name the directory*; on
  hero-less pages (giphy, where `og:image` is the content) the covers are scanned as before.
  Observed after the fix: cyber-monday yields only the clean hero (no flag); lights-flashing-1
  still flags on its hero.**

Verified facts and open investigation items:

- `message.attachments` is populated for **direct uploads** (and some rich media); the
  attachment `url`/`proxy_url` is what you analyze. Pasted URLs in `message.content`
  are **not** attachments (see the taxonomy above). `→ decision`: iterate
  `message.attachments` for direct uploads as the primary detection input, and handle
  pasted media URLs in `message.content` as a separate fetch-then-sniff path.
- `Attachment` carries `.filename` and `.url`/`.proxy_url` and (for images)
  `.width`/`.height`. Discord hosts media on `cdn.discordapp.com`,
  `media.discordapp.com`, and `cdn.discordattachments.com`; **animated** attachments
  use an `a/` prefix with `.gif`/`.mp4` (and now `.avif`) extensions. External links
  (youtube, etc.) are **not** in `attachments`.
- **Open question (needs verification in implementation):** how to tell, from a URL
  alone, whether fetching it returns the file vs. an embed/player page. Approaches to
  evaluate: (a) a small host blocklist (NOT extension — see the gotcha above); (b) fetch and
  sniff the magic bytes / `Content-Type` (the only reliable signal); (c) `Content-Type`
  from a HEAD/GET alone. Weigh against the latency budget — ideally reject obvious
  non-media by host before downloading.
- **Direct uploads:** `MESSAGE_CONTENT` is required to read the `attachments` field,
  which the bot has. Video bytes cannot be analyzed with `analyze_bytes` (the decoder
  needs a seekable file) — write to a temp path and call `analyze_file` (see §2).
  `→ decision`: unify the code path as "download attachment bytes → temp file →
  `analyze_file`", covering both URL and upload cases, and cap size/time to bound latency.

---

## 6. Containerization (uv + Docker/Podman)

Use `uv` inside the image. Best practice is a multi-stage build: sync dependencies
in one stage, then copy the project and sync again for build caching.
Reference: https://docs.astral.sh/uv/guides/integration/docker/

- **Base image** — `python:3.14-slim` (or `uv`'s own
  `ghcr.io/astral-sh/uv:python3.14-*` images). Copy the `uv` binary from
  `ghcr.io/astral-sh/uv:<version>` and pin it (prefer a SHA256 for reproducible builds).
- **Python** — 3.14 (the project target); uv fetches a managed copy if the host lacks it.
- **Deps before the project** (intermediate layers) for cache efficiency:

  ```dockerfile
  FROM python:3.14-slim AS builder
  COPY --from=ghcr.io/astral-sh/uv:<version> /uv /uvx /bin/
  WORKDIR /app
  ENV UV_COMPILE_BYTECODE=1
  RUN uv sync --frozen --no-install-project            # deps only (uv.lock mounted as cache)
  COPY . /app
  RUN uv sync --locked --no-editable                   # project, non-editable

  FROM python:3.14-slim
  COPY --from=builder /app/.venv /app/.venv            # carry the env, not the source
  WORKDIR /app
  ENV DATA_DIR=/app/data
  RUN mkdir -p "$DATA_DIR"
  CMD ["uv", "run", "python", "-m", "ewa_bot"]
  ```

- `.dockerignore` must exclude `.venv/` (platform-specific; rebuilt in the image).
- **Persistence** — mount one volume at the data dir so per-guild JSON config +
  telemetry logs survive restarts (`-v $PWD/data:/app/data`). `→ decision`: a single
  mounted volume holding the JSON store and, when enabled, telemetry + false-positive
  logs.
- **Podman** — a Dockerfile builds/runs under `podman build` / `podman run` (OCI
  images); see https://containers.org/getting-started/basic/.
- **Secrets** — mount the bot token via env var or mounted file; never bake it in.
- **`imageio-ffmpeg`** — its bundled ffmpeg binary ships with the wheel, so no system
  ffmpeg is required in the base image (verify the pinned version's binary links
  against the slim image's glibc).

---

## 7. Configuration, permissions-to-act, and telemetry design

Sources that should anchor these decisions:
- discord.py `Permissions` / `check_permission`: §3, §4.
- Discord developer policy on data use (for the intent review write-up):
  https://support-dev.discord.com/hc/en-us/articles/8563934450327-Discord-Developer-Policy

Decision-relevant points:
- `→ decision` (who can configure) — the plan lists Administrator / Manage Server /
  optional role. Implement as: **Administrator** OR **MANAGE_GUILD**, OR an explicit
  configurable "admin" role id. Validate the configured role id exists before saving.
- `→ decision` (config backend) — **pure JSON, no database** (project decision). One
  JSON file per guild id, in the mounted volume (§6); fields = log channel id, trigger
  actions (any subset), bypass role ids, optional admin role id. A future DB layer can
  be added on top, but keep the on-disk format as the single source of truth.
- `→ decision` (media hashing) — cheap and worth it. Compute `blake2b-512` of the raw
  attachment bytes as a first layer (see `03_telemetry.md` §3): if the digest matches a
  per-guild override or the bot-global known-triggering index, skip the full detect;
  otherwise run detect. This also implements per-guild false-positive overrides. Confirm
  the cost/benefit empirically — hashing is fast, but the real question is whether detect
  is slow enough that the cache hit matters (measure, then decide the cache window).
- Telemetry env flag `TELEMETRY_ENABLED` default false (from the plan). If enabled:
  - Log all triggering media in the mounted data dir. For **URL media**, Discord CDN
    URLs can 404 quickly; store the **file hash** (and filename/URL as best-effort
    metadata) rather than relying on the URL. For **direct uploads**, the bytes are
    already local, so store the hash directly.
  - Add a "report false positive" command that appends to a false-positive log.

---

## 8. Verification status & what to re-check

Verified live on 2026-11-22: `uv` docs (pip packages, Python versions, Docker
integration), epilepsy-warning repo + local source, PyPI absence, discord.py docs on
readthedocs, Discord API docs on docs.discord.com (intents, permissions, gateway,
privileged-intent review).

Re-check before implementing:
- Exact discord.py Python floor and PyPI availability for the pinned version
  (`version_guarantees` page).
- The "is this a media URL" detection approach (§5) — no official API exists; this
  is implementation research, not a documented contract.
- Whether `imageio-ffmpeg`'s bundled binary needs a specific glibc version in the
  slim container base image to run (verify against the pinned imageio-ffmpeg release).
