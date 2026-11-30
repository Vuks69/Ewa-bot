# 04 — Bot Architecture

Implementation architecture: framework, module layout, event flow, latency strategy,
and the media-URL detection path. Assumes `00_init.md`, `01_sources.md`, and the config
/telemetry docs (`02_config.md`, `03_telemetry.md`). Verified as of: 2026-11-22.

---

## 1. Framework

`→ decision`: **`discord.appcommands.Bot`** — slash commands only, no prefix. Config and
telemetry commands are application commands registered on `bot.tree`
(`02_config.md` §6, `03_telemetry.md` §4).

```python
import discord
import discord.appcommands as ac

intents = discord.Intents.default()
intents.guild_messages = True  # delivers MESSAGE_CREATE (1<<9)
intents.message_content = True  # privileged — content/embeds/attachments (1<<15)
bot = discord.appcommands.Bot(intents=intents)


@ac.command(name="setup", description="Configure the bot for this guild")
async def setup(interaction: discord.Interaction): ...


bot.tree.command(setup)  # register on the command tree
```

`→ decision`: **`MESSAGE_CONTENT` is used only for scanning, never for command parsing.**
This is required, not optional: Discord's verified privileged-intent policy
(`01_sources.md` §4) states that Message Content must not power prefix/text commands — a
bot relying on it for prefixes "can no longer read the content of messages … the
`content` field is empty, so it never sees the prefix," and such a bot will not be
verified. Slash commands arrive via interactions, not message content, so they need no
privileged intent.

`→ decision`: scanning still runs in a single event hook, so every message — uploads *and*
pasted URLs — flows through one pipeline (`01_sources.md` §5, `03_telemetry.md` §2).

---

## 2. Module layout

Keep it small and explicit. One responsibility per module:

```
ewa_bot/
  __init__.py
  main.py            # load env early (TELEMETRY_ENABLED), configure logging, run bot
  bot.py             # event hooks + the scanning pipeline (wires the modules below)
  app_commands.py    # slash-command definitions (config + diagnostic /ping) + the
                      # staff-only report-fp button on the #mod-log embed;
                      # registered on bot.tree
                      # ``/setup`` editor lives in ``setup_view.py`` (split out - see note below).
                      # ``setup_view.py`` owns the ``/setup`` Components v2 editor: the editor
                      # state machine (pending state, select sync, v2-message edit, timeout),
                      # decoupled from command routing so the router imports it with no cycle.
  config.py          # per-guild JSON load/save, settings dataclass, can_configure()  Owns ``ACTION_NAMES`` (enabled-action flags) shared by the /config actions subcommands and the /setup editor.
  permissions.py     # config gate + action permission bits + role hierarchy
  media.py           # attachment vs pasted-URL classification; media URL sniffing.
                       # Owns the media-collection seam: three public async-generator
                       # entrypoints — `collect_media(message)` (all inputs on a message),
                       # `iter_url_media(url)` (a pasted URL's renditions, lazy), and
                       # `iter_upload(attachment)` (a direct upload) — all funneling into
                       # `MediaItem`. The private `_sniff_url`/`_fetch_attachment`/
                       # `_extract_urls` is a pure URL enumerator: used here and by the pipeline
  scan.py            # analyze_file wrapper + the hash-first `MediaScanner.plan` verdict (decoupled from EwaBot, testable)
  actions.py         # delete/send_warning/send_warning_private/mute/kick/ban, each permission-gated
  presentation.py    # Discord embeds for the send-warning/log/reply messages
  caching.py         # in-memory hash cache (override + triggering); hash()
  telemetry.py       # trigger log, false-positive log (only if TELEMETRY_ENABLED)
  logging_config.py  # discord.py uses stdlib logging — configure here
```

`→ decision`: `scan.py` is deliberately a thin wrapper over the library
(`01_sources.md` §2); keep detection policy in `scan.py` and orchestration in `bot.py`
so the two are independently testable. `MediaScanner.plan` (the hash-first override → known-index → detect decision)
lives in `scan.py` — not as a method on `EwaBot` — so it is tested without a running loop;
`bot._scan_one` is now just a thin adapter over it.

---

## 3. Event flow

`on_message` (the pipeline). Short-circuit early on anything cheap so latency stays low:

```
on_message(message):
  1. if message.author.bot or message.webhook_id is not None: return
  2. if not config[guild].enabled: return
  3. if author in bypass_roles[guild]: return
  4. media = collect_media(message)              # §5 (LAZY)
  5. verdicts = [await scan_media(m) for m in media]  # §6; per pasted URL stop at first trigger — never fetch renditions after it
  6. if any triggering: run_actions(message, verdicts)   # 02_config.md §4-5
  7. if telemetry_enabled: log_trigger(...)      # 03_telemetry.md §5
```

`scan_media(media)`:
```
  bytes = await fetch(media)                      # attach bytes or sniffed URL
  digest = hash(bytes)                            # 03_telemetry.md §3 (blake2b-512)
  if digest in override[guild]: return SKIP       # per-guild known false positive
  if digest in global_triggers:                    # bot-global known-bad -> trust prior, still run actions
      return RECALL_PRIOR
  result = analyze_file(temp, quick=True)         # 01_sources.md §2
  if result.is_triggering:
      global_triggers.add(digest)                 # remember: bot-global, separate file (03_telemetry.md §4.1)
      return TRIGGERING(result)
  return SAFE
```

`→ decision`: `RECALL_PRIOR` skips detect but **still runs the configured actions** for
the current message (a repeat of known-bad media should be cleaned up; use the current
author for send_warning/send_warning_private, not the original poster).

---

## 4. Latency strategy

Latency must be minimized from message receipt to verdict, but (per the project's
position) it does not decide *scope* — every configured media type is still scanned.

- **Quick detect** (`quick=True`) as the default — recall-biased, stops early once a
  triggering prefix is confirmed (`01_sources.md` §2).
- **Early returns** in steps 1–3 so non-media/bots/disabled/bypass messages cost
  almost nothing.
- **Bounded concurrency** — analyze multiple attachments with `asyncio.gather`, but cap
  the fan-out (e.g. ≤4 in flight) and cap attachments per message.
- **Hard timeouts** on downloads (`aiohttp` connect/read) and on the analyzer
  (`epilepsy_warning.AnalysisTimeoutError`) so a slow host cannot stall the handler.
- **Size caps** on downloaded bytes before analysis; skip oversize media rather than
  blocking.
- **Act before rate-limit concerns** — the delete/action happens in the same handler
  pass, before any confirmation message that could trip the gateway rate limit.

`→ decision`: measure the pipeline end-to-end (receive → verdict → action) in a test
guild and log the p50/p95 so regressions are visible.

---

## 5. Media detection input

Two input kinds, handled separately (`01_sources.md` §5, `03_telemetry.md` §2):

- **Direct uploads** — `message.attachments`. Always real files; fetch the CDN
  `proxy_url`/`url`, hash, analyze. No sniffing needed.
- **Pasted URLs** — parsed from `message.content`. Not in `attachments`. Must be
  classified and fetched.

**Media-URL detection is implementation research — there is no official API** for
"is this a media file". Strategy:

1. **Host blocklist first (fast reject).** Reject a small reviewed set of non-media/social
   hosts: youtube.com/youtu.be, twitter.com/x.com, instagram.com, reddit.com, github.com,
   google.com, facebook.com. The set of media providers is unbounded and growing, so this
   is a blocklist (not an allow-list); anything not blocked is still subject to the SSRF
   guard and sniff below.
2. **SSRF guard on every fetch.** Because the bot fetches arbitrary user-provided URLs,
   reject non-http(S) schemes, and reject any host that is an IP literal in / resolves to a
   private, loopback, link-local, reserved, or cloud-metadata range (e.g. 169.254.169.254).
   DNS rebinding is a residual, best-effort risk — this is defence-in-depth.
3. **Sniff actual content — never trust the URL extension.** The suffix is unreliable
   (`convert.avif?url=…mp4` serves AVIF; `01_sources.md` §5 gotcha). Fetch and read the
   magic bytes / `Content-Type` of the returned bytes.
4. **Download only what looks like a file.** A size-capped streaming read before/while
   fetching; skip on mismatch. Cap size (§6).

`→ decision`: treat this as **heuristic and reviewable**, not a contract. Log the
decision (host rejected / sniffed type / skipped) so the blocklist and SSRF guard can be
tuned.

---

## 6. Verified status

- Framework (commands.Bot, intents, `intents.guild_messages`/`message_content`) —
  source-verified (`01_sources.md` §3).
- `analyze_file` + `quick` semantics — source-verified (`01_sources.md` §2). Video bytes
  require a temp file (`analyze_bytes` rejects them); use `scan.py` → `analyze_file`.
- Download/`aiohttp` and timeout behavior — engineering plan; implement with the
  library's `HTTPException`/`asyncio` timeouts and verify against the current
  discord.py client session API.
- Media-URL blocklist + SSRF guard + sniff — open item; verify the blocklist and SSRF guard
  empirically before shipping.

---

## 7. Responses & logging — embeds + Components v2

`→ decision`: embeds for the responses users will actually read — the **send_warning** action,
the **log-channel** post (`05_actions.md`), and non-ephemeral confirmations (`03_telemetry.md`
§4) — carrying the detection verdict, the library's `.warnings` (e.g. `profile_coverage_partial`),
and what action ran. Transient ephemeral acks ("Guild enabled", "Could not find that message")
may be plain text.

Interactive report-fp is a **button on the #mod-log embed** (staff-only), not a slash
command and not a button on the *trigger* embed: a button can't ride on an embed in the
same request (`03_telemetry.md`), and the flagged message is deleted by the bot before
anyone can act on it. The log embed is posted in its own request, so a button rides on it
fine. Components v2 itself (the newer message-components layout Discord shipped) remains
available for future interactive pieces.

**Verified — discord.py supports Components v2.** Per the discord.py changelog
(discordpy.readthedocs.io), **Components v2 landed in discord.py v2.6.0** (GH-10166):

- Implemented via **`discord.ui.LayoutView`**, which requires explicit/manual layouting
  (unlike `ui.View`).
- The v2 `Component` classes map to UI counterparts: `SectionComponent` ↔ `ui.Section`,
  `TextDisplay` ↔ `ui.TextDisplay`, `ThumbnailComponent` ↔ `ui.Thumbnail`,
  `MediaGalleryComponent` ↔ `ui.MediaGallery`, `FileComponent` ↔ `ui.File`,
  `SeparatorComponent` ↔ `ui.Separator`, `Container` ↔ `ui.Container`,
  `ActionRow` ↔ `ui.ActionRow`; **2.7.0** added
  `CheckboxComponent` / `RadioGroupComponent` / `CheckboxGroupComponent` (for modals).
- **Backwards compatible** with everything, including `ui.View` and `ui.DynamicItem`.

`→ decision`: **pin discord.py ≥ 2.6.0**; the run doc targets the latest (2.7.x) with
Python 3.14, so Components v2 is available. Attach a `LayoutView` to a message via the
standard `view=` parameter — `channel.send(view=...)`,
`interaction.response.send_message(view=...)`, `interaction.followup.send(view=...)` — the
same mechanism as `ui.View`.

`→ decision`: build the embed in `presentation.py` so the send_warning and the log post share
a single format. The embed conveys only factual detection output (verdict + warnings +
actions run) — never an authoritative medical claim (`01_sources.md` §2, `05_actions.md` §4).

`→ gotcha`: a `LayoutView` must be sent **with** the message whose components it provides —
it can't be attached to a message the bot didn't send the view with. It must be built from
within the running loop, and the v2 layout is validated server-side, so a malformed
`LayoutView` raises at send time. This is exactly why the report-fp button rides on the
*log* embed (posted in its own request), not the trigger embed (same request as the flag).
