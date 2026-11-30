# Glossary

Canonical terms for the Ewa bot. Every planning doc and the code use these terms; when a
doc uses a different word for one of them, this is the meaning it carries.

## Entities

- **Guild** — a Discord server the bot is installed in. Scanning is per guild; each guild
  has its own configuration.
- **Member** — a person's account in a guild. The *offending member* is the author of media
  that triggers.
- **Staff** — a member authorized to configure the bot for a guild. Staff-only actions
  (the false-positive button) are gated on this.
- **Administrator** — a member who may configure a guild: one holding the Administrator
  permission, one holding any configured admin role, or one with MANAGE_GUILD. This is the
  "who configures" gate, not a moderation authority.

## Media & detection

- **Media** — an animated image or video: a direct upload or a pasted media URL. Only media
  is scanned.
- **Triggering media** — media the detection engine flags as a photoepilepsy risk. A
  verdict is a safety-oriented signal, never a medical determination.
- **Detection (scan)** — running the detection engine over one media item. It is
  recall-biased and early-stopping, so it errs toward flagging borderline content for
  speed.
- **Verdict** — the outcome of a scan: *triggering*, *safe*, *skipped* (a per-guild
  override matched), or *matched* (the media is in the known-triggering set). Both
  *triggering* and *matched* run the configured actions.

## Overrides & the shared index

- **Override** — a per-guild confirmation that a specific piece of media is a false
  positive. Once overridden, that media is skipped for that guild. A false positive in one
  guild affects no other guild.
- **Known-triggering set** — the bot-global collection of media confirmed triggering
  everywhere. Media in it is treated as triggering in every guild and skips re-detection.
  Only the host adds to it; a guild cannot add or remove entries.
- **Precedence** — the order media is checked: an override (per guild) before the
  known-triggering set (bot-global) before running detection.

## Actions

Any subset may be configured per guild; they run independently, so a blocked action does
not stop the others.

- **delete** — remove the offending message.
- **send_warning** — post a warning in the channel (or the mod log).
- **send_warning_private** — DM the offending member.
- **mute** — apply a timed-out-member timeout.
- **kick** — remove the offending member.
- **ban** — ban the offending member.
- **none / log** — log the trigger without acting.

## Logging

Two distinct logs, often confused:

- **Mod log (log channel)** — where the bot posts the embed reporting flagged media. The
  human-facing log; it carries the "Report false positive" button for staff.
- **Telemetry** — the append-only machine log of triggers and reported false positives,
  for host-side analysis. Opt-in; off by default.

## Authority

- **Hierarchy** — the role-rank ordering between the bot and a member. It governs whether
  the bot may mute, kick, or ban a member. It does **not** govern delete or send_warning.
- **Permission** — a bit the bot needs to act (e.g. MANAGE_MESSAGES, MODERATE_MEMBERS).
  It is read accounting for hierarchy and channel overwrites.
