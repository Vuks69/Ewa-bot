# 02 — Configuration & Permissions-to-Act

Design and implementation notes for configuration storage, who may configure the bot,
and the permissions required for each action. This document assumes the decisions in
`00_init.md` and `01_sources.md`; cross-references point to the source-verified facts.
Verified as of: 2026-11-22.

---

## 1. Decisions already made (do not re-litigate)

- **Backend — pure JSON, no database.** One file per guild, in the mounted data volume
  (`01_sources.md` §6/§7). No MySQL/DB layer now; the on-disk JSON is the single source
  of truth and a DB could layer on top later without changing the format.
- **Persistence — mounted volume.** `-v $PWD/data:/app/data` (or Podman equivalent) so
  config survives restarts. Secrets (bot token) are mounted separately, never baked in.
  (`01_sources.md` §6)
- **Config surface is per-guild.** Each guild has its own log channel, actions, bypass
  roles, and optional admin role.

---

## 2. Per-guild JSON schema

Current schema version is **2**. Include a `schema_version` field so future migrations
are safe. All Discord IDs are **snowflakes (64-bit)**.

```json
{
  "schema_version": 2,
  "enabled": true,
  "admin_roles": [111111111111111111, 222222222222222222],
  "bypass_roles": [111111111111111111, 222222222222222222],
  "log_channel_id": 333333333333333333,
  "override": ["<hex>", "..."],
  "actions": {
    "delete": true,
    "send_warning": false,
    "send_warning_private": false,
    "mute": false,
    "kick": false,
    "ban": false
  }
}
```

### Field reference

| Field            | Type              | Required | Default  | Meaning |
| ---------------- | ----------------- | -------- | -------- | ------- |
| `schema_version` | int               | yes      | `2`      | Schema revision for forward-compatible migrations. Written as `2` on save (`02_config.md` §7). |
| `enabled`        | bool              | no       | `true`   | Toggle scanning for the guild without wiping config. |
| `admin_roles`    | int[]             | no       | `[]`     | Role IDs that may also configure this guild. A member holding **any** of them is authorized (see `02_config.md` §3). `[]` → fall back to Administrator / MANAGE_GUILD. |
| `bypass_roles`   | int[]             | no       | `[]`     | Role IDs whose members are scanned by no one (bypass filter). |
| `log_channel_id` | int \| null       | no       | `null`   | Where the mod-log embed is posted. `null` → log in-channel if configured. |
| `override`       | string[]          | no       | `[]`     | Per-guild false-positive hashes (lowercase hex). A digest here **skips detect** for this guild (see `03_telemetry.md` §4). |
| `actions`        | object of bools   | no       | all false | Any subset of `delete`/`send_warning`/`send_warning_private`/`mute`/`kick`/`ban` enabled = the actions run on a trigger. No flags set = log-only. See §4. |

`→ decision`: `actions` is a **boolean object**, not a list, so "any combo" is a matter
of setting the relevant flags. The `"none"` / log-only case is simply *no action flags
set* (plus logging).

### ⚠ Gotcha — 64-bit IDs and JSON

Snowflakes exceed `2**53`, so they are **not** safe as JSON numbers under a 53-bit-precision
parser (e.g. default JavaScript). Python's `json` reads/writes 64-bit ints natively, so a
Python-only toolchain is fine — but if any non-Python tool ever reads the config file, use a
big-int-aware parser or store IDs as strings. **Recommendation:** keep them as integers in
Python; document that external readers need big-int support.

---

## 3. Who may configure — "permissions to act" (config commands)

A user may run config/bypass commands if **all** of:
- they are a real member (not a bot/webhook), and
- they are authorized: **Administrator** OR **MANAGE_GUILD** permission, OR they hold
  **any** of the roles in `admin_roles` (a set), and
- every id in `admin_roles` exists in the guild.

`→ decision`: implement as a helper `can_configure(guild, member, admin_roles) -> bool`
(`ewa_bot/permissions.py`):

```python
from discord import Member


def can_configure(guild: "Guild", member: Member, admin_roles: set[int]) -> bool:
    if member.is_gateway_bot():
        return False  # never trust bots/webhooks to configure
    if member.admin:
        return True
    if member.permissions_in(guild.primary_channel).manage_guild:
        return True
    if any(
        guild.get_role(rid) is not None and member.roles_by_id(rid)
        for rid in admin_roles
    ):
        return True
    return False
```

`→ decision`: **validate the configured `admin_roles` ids exist before saving**; reject
unknown role IDs so a typo silently disables the "role can configure" path instead of
failing later. Multiple admin roles are additive — a member holding any one of them is
authorized. The `/setup` admin dropdown and the `/config admin add` / `/config admin
remove` commands keep the set in sync.

⚠ gotcha: `member.admin` is the raw Administrator bit and is **not** affected by role
hierarchy — a low-role admin is still an admin. Combined with `manage_guild`, these are
fine for *config* access. But for **bot actions** (deleting/muting/etc.) you must honor
role hierarchy — see §5.

---

## 4. Actions and their permission bits

Each action maps to exactly one Discord permission bit (verified against the current
permission topic in `01_sources.md` §4). The bot checks the bit *for itself* before
acting — it does not assume the configured role grants it.

| Action        | discord.py flag            | Current bit              | Notes |
| ------------- | -------------------------- | ------------------------ | ----- |
| `delete`      | `manage_messages`          | `MANAGE_MESSAGES` 1<<13  | Deletes the offending message. |
| `send_warning`     | `send_messages`            | `SEND_MESSAGES` 1<<11    | Reply in-channel (or send in the log channel). |
| `send_warning_private` | *(no permission bit)*  | —                        | DMs the member; no server permission needed. See gotcha. |
| `mute`        | `moderate_members`         | `MODERATE_MEMBERS` 1<<40 | Timed-out member. **Not** the legacy voice `MUTE_MEMBERS` (1<<22). |
| `kick`        | `kick_members`             | `KICK_MEMBERS` 1<<1      | |
| `ban`         | `ban_members`              | `BAN_MEMBERS` 1<<2       | |

`→ decision`: implement one checker per action that asks the channel/guild for the bot's
own permission, e.g.:

```python
perms = channel.permissions_for(guild.me)
if actions.mute and not perms.moderate_members:
    # skip mute (and log the skipped action) — do not raise
```

⚠ gotcha (send_warning_private): **no permission bit** governs DMing a member, but Discord's privacy
settings can block the DM anyway (e.g. "Direct Messages from all members" is off and the
member servers-with-the-bot is a member, not a friend). A DM action can fail at send
time; catch and log it rather than failing the whole action set.

⚠ gotcha (hierarchy): deleting a message a member **posted themselves** only needs
`MANAGE_MESSAGES`. Deleting *another member's* message needs `MANAGE_MESSAGES` **and**
the bot's role above that member's role. Muting/kicking/banning additionally require the
bot's role to sit **above** the target member's highest role. See §5.

---

## 5. Role hierarchy & overwrite gotchas

`→ decision`: before any permission-based action, confirm the bot's role rank is above
the target member's highest role. `discord.Guild.me.roles` is sorted highest→lowest; the
bot is above a member if `guild.me.position > member.position` (or the member is not in a
role, or role equals).

⚠ gotcha: plain permission *bit* checks ignore two things that can quietly revoke
ability:
- **Role hierarchy** — a member with `MANAGE_MESSAGES` but a higher role than the bot can
  still not have their messages deleted / cannot be kicked.
- **Channel overwrites** — an explicit deny (or an allow that hasn't been granted to the
  bot role) overrides the role's default bits. Use `channel.permissions_for(bot)` /
  `guild.permissions_for(member)` (which apply the `compute_permissions` algorithm
  including overwrites), not the raw `Permissions` flags.

Read the "Permission Overwrites" and "Permission Hierarchy" sections of the Discord
permissions topic (`01_sources.md` §4) when implementing the checks.

---

## 6. Config command surface

All commands are **slash commands** (`discord.appcommands`), registered on
`bot.tree` (see `04_architecture.md` §1). Slash commands are required here, not
optional: they do not depend on `MESSAGE_CONTENT`, and a prefix-command bot relying on
Message Content for parsing is not verifiable (`04_architecture.md` §1). In discord.py,
`interaction.user` is the invoking member, so the config gate reuses `can_configure`:

```python
@ac.command(name="setup", description="Configure the bot for this guild")
async def setup(interaction: discord.Interaction):
    if not can_configure(interaction.guild, interaction.user):
        await interaction.response.send_message("Missing permissions", ephemeral=True)
        return
    ...
```

Recommended commands (all gated by `can_configure`, unless noted). Everything
configuration-related lives under a single `/config` command group with subcommand groups
(`log` / `admin` / `bypass` / `actions` / `scan`) and two direct subcommands (`setup`,
`show`). The tree is registered as one top-level command; Discord discovers the
subcommands from the group.

- `/config setup` — Open the settings editor (four dropdowns + Apply): sets the log
  channel, action flags, bypass roles, and admin roles in one go.
- `/config show` — Show the current per-guild config.
- `/config log set <#channel>` / `/config log clear` — set or clear the log channel
  (replaces the old `config-log`).
- `/config admin add [<role>]` — add a role to the `admin_roles` set; with no argument,
  clears it. `/config admin remove <role>` removes one (validate exists). (Replaces
  `admin-role` / `admin-remove`.)
- `/config bypass add <role>` / `/config bypass remove <role>` — edit `bypass_roles`
  (add/remove; can also be toggled in `/config setup`). (Replaces `bypass-add` /
  `bypass-remove`.)
- `/config actions add <delete,send_warning,...>` / `/config actions remove <...>` — add
  to / remove from the enabled action subset (mutate the current set; the old
  `config-actions` replaced the whole set).
- `/config scan enable` / `/config scan disable` — toggle `enabled` (replaces
  `enable` / `disable`).

Overrides live under a single `/override` command group (replacing the old flat
`list-overrides` / `check-override` / `remove-override` names, with a new `add` to match
`remove`, and `/override request` to request a staff review):
- `/override list` — list this guild's overrides, paginated (◀/▶ buttons + page select).
  Gated.
- `/override check [--hash <hex>] [--url <url>] [--attachment <media>]` — check whether a
  hash, a URL, or an attachment is overridden. If none is given, the media in the
  replied-to message is checked. Permissive.
- `/override add [--hash <hex>] [--url <url>] [--attachment <media>]` — add media to this
  guild's overrides (false positives); or, if none is given, the media in the replied-to
  message. Gated. Idempotent per hash.
- `/override remove [--hash <hex>] [--url <url>] [--attachment <media>]` — remove an
  override by hash, URL, or attachment; or, if none is given, by the media in the
  replied-to message. Gated.
- `/override request [--url <url>] [--attachment <media>]` — scan media (URL or
  attachment only; if none is given, the replied-to message's media) and, if it triggers,
  post an override review request to the log channel: the same log embed + staff "Report
  false positive" button as a normal flag, minus the channel/actions-taken fields. The log
  embed is titled "Request to override flagged media" and names the member who ran the
  command. Ungated — anyone may run it; it does not mutate config. Acking: the interaction
  is `defer`red up front (the scan can take a while), then the outcome is delivered as a
  follow-up, never a late primary response (which would 404 or time out).
- `ewa report-fp` — **button on the #mod-log embed** (not a slash command; see
  `03_telemetry.md` §4.1 item 2): staff mark flagged media as a false positive, which adds
  the media hash to this guild's overrides. Staff-only (gated by `can_configure`).

`→ decision`: commands mutate and immediately persist the per-guild file (§2 + §7); no
commit step, no staging.

---

## 7. Storage implementation

- **Layout:** `data/config/<guild_id>.json`. One file per guild, inside the mounted
  volume (`01_sources.md` §6).
- **Cache:** keep an in-memory dict of `guild_id -> settings` for the live guild; write
  through on change. Reload from disk on startup and on `GUILD_CREATE` (guild join).
- **Load path:** if the file is missing, return the **default settings** (all actions
  off, `enabled: true`, no admin/bypass roles) — a freshly joined guild scans nothing
  until configured.
- **Atomic writes:** write to a temp file and `os.replace` over the target so a crash
  mid-write cannot corrupt config. (Good hygiene for a container that may be killed.)
- **Validation on save:** reject unknown `admin_roles`/role references if resolvable;
  coerce IDs to int; bump `schema_version` only under an explicit migration.

`→ decision`: no database, no migration tooling — a single guarded `upgrade_schema`
function is enough if a later schema version appears.

**Migration v1 → v2 (`GuildConfig.from_dict`):** v1 stored a single `admin_role_id`; v2
stores `admin_roles` (a set) to support multiple admin roles. On load, if `admin_roles`
is absent but a legacy `admin_role_id` is present, lift that single value into `admin_roles`.
Existing on-disk v1 configs therefore survive the field rename with their admin role intact.
`schema_version` is only bumped when the new field is first written on save.

---

## 8. Verification status

Cross-checked against `01_sources.md` §4 (permission bits) and §6/§7 (container config
storage). The permission bits (`MODERATE_MEMBERS` 1<<40, `MANAGE_MESSAGES` 1<<13,
`SEND_MESSAGES` 1<<11, `KICK_MEMBERS` 1<<1, `BAN_MEMBERS` 1<<2) are source-verified.
The send_warning_private action has no permission bit by design of the Discord API.

Re-check before implementing: confirm `discord.Member.permissions_in`/`guild.me` reflect
overwrites the way the `compute_permissions` algorithm specifies (test against a guild
with a deny overwrite before shipping the mute/kick/ban paths).
