# 03 — Telemetry & Media Hashing

Design for the media-hash cache and the telemetry/false-positive subsystem. Assumes the
decisions in `00_init.md` and `01_sources.md`. Verified as of: 2026-11-22.

---

## 1. Decisions already made

- **Media hashing — worth it.** Compute a fast hash of the attachment bytes as a first
  layer, *before* the full detect. A hash hit skips detect. It also implements
  per-guild false-positive overrides. (`00_init.md` "Media hashing")
- **Telemetry — opt-in, off by default.** Env flag `TELEMETRY_ENABLED`, default `false`.
  (`00_init.md` "Telemetry")
- **Storage — mounted volume.** Config JSON is the config store (`02_config.md`);
  telemetry is separate append-only data. (`01_sources.md` §6)

---

## 2. Is hashing worth it? (Hash > Detect vs Detect)

**Yes, as a cache index — because hashing is an O(input-size) pass and detect is an
O(frames) decode+color+geometry pass that is strictly more expensive.** The hash is
cheaper to compute than the detect it can save, and the cache lookup is an O(1) dict
check. The win is largest when the same media is posted repeatedly (spam GIFs/videos),
which is the common case.

**Latency comparison (hash vs. `quick=True` detect):** the user's tests put `quick`
detect on triggering media at **~300–800 ms**; blake2b-512 runs ~1–2 GB/s, so the hash of
the same bytes is ~0.05 ms (100 KB GIF) up to ~5 ms (5 MB clip), and the dict comparison
is ~1 µs. That is roughly **100–10,000× faster**. The hash is paid on the miss path
anyway (you have the bytes to detect regardless), so it is near-free there; the win is on
cache *hits*, where it avoids 300–800 ms of detect. On non-triggering media `quick` runs
the *full* scan (even slower), so the save is larger still.

`→ decision`: implement **hash-first**:

```
bytes = fetch(media)                 # attach bytes or downloaded URL bytes
digest = hash(bytes)                 # blake2b-512, stdlib
if digest in override[guild]:       # per-guild false positive -> skip (guild override)
    return
if digest in global_triggers:        # bot-global known-bad -> trust prior, run actions, log
    run_actions(message, prior=True); return
result = analyze_file(tempfile, quick=True)   # see 01_sources.md §2
if result.is_triggering:
    run_actions(message)
    global_triggers.add(digest)               # persist: bot-global, separate file (§4.1)
    log_trigger(message, digest, result)
# safe -> nothing
```

⚠ gotcha — **measure before optimizing**: the cache only helps if detect is slow enough
that saving it matters. For tiny GIFs detect may already be fast; for video the save is
large. **Measure** `time(hash)` and `time(detect)` per media type, then decide whether
the triggering-cache is worth persisting or stays in-memory only.

⚠ gotcha — **hash the raw bytes, not the decoded form.** Hash the attachment bytes
before decode so the key is stable across re-posts even if the client re-encodes the
file. Hash the same bytes you would detect.

---

## 3. Hash algorithm

`→ decision`: **blake2b (512-bit)** from the standard-library `hashlib` — fast, built-in,
no extra dependency. `sha1` is an acceptable fallback if a downstream tool expects it.

```python
import hashlib


def media_hash(data: bytes) -> str:
    return hashlib.blake2b(data, digest_size=64).hexdigest()
```

- Store the digest as a lowercase hex string in config/telemetry files.
- Consistent format everywhere (override, triggering cache, telemetry) so a stored
  hash can be matched across subsystems.

---

## 4. False positives

Two related but distinct mechanisms:

### 4.1 Global trigger cache (bot-global)

Hashes of **known-triggering media are bot-global**, not per-guild, and stored in a
**separate file** — `data/media/known_triggering.json` (a JSON array of lowercase hex
digests). Separate from the per-guild override (§4 item 1) and from the telemetry logs (§5).

`→ decision`: a confirmed-triggering file is triggering everywhere, so a global cache
avoids re-detecting the same spam GIF/video in every guild (the dominant use case) and
keeps moderation consistent across the deployment. The per-guild override stays
per-guild: a false positive is context-dependent and should not silence detection in
guilds that have not opted out.

**Lookup order — guild overrides win over the global trigger cache:**

```
if digest in override[guild]:    # guild said safe for THIS guild -> skip
if digest in global_triggers:     # bot said bad everywhere -> act
# else: detect
```

A guild owner can exempt a specific hash in their own guild (guild-safe), but a guild
cannot override another guild's overrides — only the host edits the global file.
*(Assumption to confirm: guild override wins over the global trigger cache. If confirmed
triggering media must be acted on everywhere regardless of any override, flip the order
so the global trigger check comes first.)*

**Persistence & scale:** load the global file into memory at startup; append new hashes
as they are confirmed. If more than one container runs the bot, the global cache must be a
shared store (all instances read/write the mounted file, or a small shared DB) — an
in-memory copy does not spread across instances.

1. **Per-guild override (persistent).** A hash that has been confirmed safe. Members with
    configure permissions can add/remove hashes; the staff-only report-fp button on the
    #mod-log embed adds them (see item 2). A hash on the override list **skips detect** for
    that guild.
2. **Report false positive (telemetry).** A staff-only button on the #mod-log embed lets
    staff flag media the bot flagged as a false positive. The log embed is where the flagged
    media survives (the original message is deleted by the bot), so it reports by the
    durable media hash rather than a message id. Clicking adds the hash to the guild's
    overrides and appends the hash + reporter to a false-positive log (only when
    `TELEMETRY_ENABLED`). It is a button component, not a slash command — a slash command
    cannot target a message the bot has already deleted (`02_config.md` §6,
    `04_architecture.md` §7). The regular flag-log embed is red (`0xB00020`) and its `Channel` field links the
    origin channel via `<#id>` (not its name), so the on-flag log reads distinctly from the
    yellow `/override request` embed.
3. **Override request (slash command).** `/override request` scans a URL or attachment
   (if none is given, the replied-to message's media) and, if it triggers, posts an
   override review to the log channel — the same log embed + staff "Report false positive"
   button as a flag, minus the channel/actions-taken fields. Ungated and non-config-mutating:
   it never adds the hash to the overrides, so it does not skip detect for future runs, only
   surfacing flagged media for a human review (`02_config.md` §override). The interaction
   is `defer`red before the scan and the outcome delivered as a follow-up, so the slow
   analysis can't time out the command.

`→ decision`: the override is **per-guild only** (a false positive in one guild does not
override it elsewhere). Store per-guild overrides in a top-level `override` field of the
per-guild config file (`02_config.md` §2), mirrored into the in-memory cache for O(1)
lookups. A hash on the override list **skips detect** for that guild.

`→ decision`: **who can act?** Staff-only. The button is gated by the same configure
permission check as the config commands (`02_config.md` §3); a non-staff clicker is told
only staff can mark media as a false positive. This collapses the old "any member reports,
admin promotes" two-tier into one staff-gated action (the button both reports and adds the
override).

---

## 5. Telemetry design

Env: `TELEMETRY_ENABLED` (default `false`). When true, the bot writes to the mounted data
directory.

### 5.1 Triggering log

- **Append-only JSONL**, one object per trigger: `data/telemetry/triggers.jsonl`.
  Never rewrite (crash-safe; just grows — see §6 for optional cap).
- **URL media:** Discord CDN URLs 404 quickly, so store the **file hash** as the key and
  the filename + URL as best-effort metadata only. Do **not** rely on the URL to
  re-fetch.
- **Direct uploads:** bytes are already local; store the hash directly (same value the
  in-memory cache uses).

Object shape (intentionally minimal — no per-message or per-author identity, no detection
internals; `03_telemetry.md` §5.1):

```json
{"ts": "2026-11-22T20:14:03Z", "guild_id": 111,
 "media_hash": "…", "source": "…"}
```

### 5.2 False-positive log

`data/telemetry/false_positives.jsonl`, appended when a staff member clicks the report-fp
button (only when `TELEMETRY_ENABLED`):

```json
{"ts": "2026-11-22T20:40:00Z", "guild_id": 111, "reporter_id": 555,
 "channel_id": 222, "media_hash": "…", "note": "safe looping animation"}
```

---

## 6. Storage & retention

- Telemetry lives under the mounted volume alongside config (`02_config.md` §7), so it
  survives container restarts.
- **Append-only** by design — do not rewrite a telemetry line once written.
- `→ decision`: keep it minimal — append-only JSONL, **no rolling/capping logic now**.
  Add a size cap or rollover only if the host reports disk growth. Document this choice.
- Secrets (bot token) are **never** written to telemetry.

---

## 7. Verification status

- Hash algorithm and `media_hash()` are from the Python stdlib (`hashlib`) — no
  third-party dependency; verified available on 3.14.
- The O(hash) < O(detect) claim is an **engineering estimate** — measure (§2), do not
  assume.
- `TELEMETRY_ENABLED` defaults to false per the brief; confirm the env var is read
  early (before the event loop) so it cannot be toggled at runtime.
