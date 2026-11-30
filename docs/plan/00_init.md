# Primary goal
A minimalistic discord bot written in python with one and only purpose - scanning Discord messages using MESSAGE_CONTENT intent and the epilepsy-warning python library (https://github.com/Vuks69/epilepsy-warning).
It should be well-suited to running in a Docker/Podman container. It needs to use the quick option for minimal latency.

## Requirements
- discord.py
- minimal latency from message receipt to verdict (and action if configured)
- actions (any combo)
  - delete offending message
  - mention user
  - DM user
  - mute
  - kick
  - nothing (log only/debug mode)

  Canonical action keys (used throughout the planning docs and the code): `delete`,
  `send_warning` (in-channel mention/reply), `send_warning_private` (DM), `mute`, `kick`,
  `ban`. "mention user" and "DM user" above map to `send_warning` and `send_warning_private`
  respectively (see `../GLOSSARY.md`).
- analysis of media URLs (how to determine if URL that would embed a GIF or video in discord will give us the file as well? how to determine if it's not a media url?)
- analysis of direct file uploads via discord (is MESSAGE_CONTENT enough for that?)

## Required intents
MESSAGE_CONTENT - privileged, required for receiving content of messages to scan

## Required permissions
- Read channel
- Manage messages (for deleting)
- Timeout members (for muting users)
- Kick members
- Ban members
- Send message (in log channel and in same channel as offending message if configured to reply)

## Configuration
choice: per-guild JSON file, mysql, some other database thing? container persistence via volume/mount?

Per-guild:
- log channel
- action to execute on trigger
- bypass roles

Who can configure the bot?
- Administrator permissions
- Manage Server permissions
- Extra configurable role?

## Media hashing
Is it worth hashing media? This would allow for checking the hash first, before running the full detection if miss. Time of Hash > Detect vs Detect?
Also would allow server administration to flag media as false-positives (per-guild only) thus overriding the media on future detections.

## Telemetry
Startup env TELEMETRY_ENABLED, default false.
If enabled:
- preserves a log in the persistent data directory of all media that was deemed triggering
  - what about direct media uploads? discord's hosting isn't reliable, that URL may as well turn into a 404 within minutes. save a file hash?
- enables a "report false positive" flow (a staff-only button on the #mod-log embed,
  `03_telemetry.md` §4.1) that lets staff mark flagged media as a false positive; when
  `TELEMETRY_ENABLED` it also appends to a false-positive log for analysis by the bot hoster.
