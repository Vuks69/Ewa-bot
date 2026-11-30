# 05 — Actions

Implementation deep-dive on the moderation actions: the permission each needs, how to
check it correctly, execution order, and the edge cases that quietly break naive code.
Assumes `00_init.md`, `01_sources.md`, and `02_config.md`. Verified as of: 2026-11-22.

---

## 1. Action set

Any subset of these may be configured per guild (`02_config.md` §2/§4):

| Action        | Result                                    |
| ------------- | ----------------------------------------- |
| `delete`      | Delete the offending message.             |
| `send_warning`     | Send a message in-channel (or log channel). |
| `send_warning_private` | DM the offending member.                |
| `mute`        | Apply a timed-out-member timeout.         |
| `kick`        | Kick the offending member.                |
| `ban`         | Ban the offending member.                 |
| none / log    | Log only (no action) — "debug mode".      |

`→ decision`: actions are **independent** — if one cannot run, the others still run. A
failed action is logged, not fatal (`05_actions.md` §5).

---

## 2. Permission bits (source-verified)

| Action        | discord.py flag       | Current bit             |
| ------------- | --------------------- | ----------------------- |
| `delete`      | `manage_messages`     | `MANAGE_MESSAGES` 1<<13 |
| `send_warning`     | `send_messages`   | `SEND_MESSAGES` 1<<11  |
| `send_warning_private` | *(none)* | —                      |
| `mute`        | `moderate_members`    | `MODERATE_MEMBERS` 1<<40|
| `kick`        | `kick_members`        | `KICK_MEMBERS` 1<<1     |
| `ban`         | `ban_members`         | `BAN_MEMBERS` 1<<2      |

(From `02_config.md` §4.) The mute bit is the modern `MODERATE_MEMBERS`, **not** the
legacy voice `MUTE_MEMBERS` (1<<22).

---

## 3. Checking permissions correctly

Do **not** read raw `Permissions` flags. Use the computed values, which apply role
hierarchy **and** channel overwrites:

```python
from discord import Guild


def bot_has(channel, flag: discord.PermissionsFlag) -> bool:
    return flag in channel.permissions_for(guild.me)


def bot_ranked_above(member: "Member") -> bool:
    # guild.me is sorted highest -> lowest
    return guild.me.position > member.position
```

`→ decision`: an action requires **both** the permission bit *and* (for mute/kick/ban
only) the bot's role sitting above the target member's highest role. **Message deletion
(`delete`) and `send_warning` (Send Messages) do not obey the role hierarchy** (Discord
topics/permissions: *otherwise, permissions do not obey the role hierarchy*), so they gate
on the bit alone. Gate each action on both before attempting it.

`→ decision`: for the guild-level actions (mute/kick/ban) compute the hierarchy against
`guild.me`; for `delete` and `send_warning` also verify the *channel* (an action in a channel
where the bot lacks the bit — e.g. a forum post vs. the main channel — must be skipped).

---

## 4. Execution order & semantics

`→ decision`: run actions in a fixed order so the outcome is predictable and fast:

```
run_actions(message, verdict):
  if delete: attempt_delete(message)          # primary — remove the content
  if send_warning: attempt_send_warning(message)     # in-channel or log channel
  if send_warning_private: attempt_send_warning_private(author)
  if mute:   attempt_mute(author)
  if kick:   attempt_kick(author)
  if ban:    attempt_ban(author)
```

- **delete** — `await message.delete()`. Deleting a member's *own* message only needs
  `MANAGE_MESSAGES`; deleting *another* member's message needs `MANAGE_MESSAGES` too, but
  Manage Messages does **not** obey the role hierarchy (topics/permissions), so there is no
  hierarchy check — only the bit. (kick/ban/mute *do* require the bot to sit above the
  target, see §5.)
- **send_warning** — send a short **Discord embed** (header + footer only) via
  `channel.send(embed=...)`. It is **not** a medical claim — `01_sources.md` §2.
  ⚠ **Do not** authoritatively assert the media "would cause seizures". Report a
  false positive via the staff-only "Report false positive" **button on the #mod-log
  embed** — the flagged message is deleted before anyone can act, so the button rides
  on the log embed (its own request), not the trigger embed (`04_architecture.md` §7).
  The embed is built by `presentation.py`.
- **send_warning_private** — `await author.send(...)`. No permission bit, but see §6.
- **mute/kick/ban** — `await member.timeout(...)` / `member.kick()` / `member.ban()`.
  Requires the bit *and* hierarchy (§3).

`→ decision`: **delete is the primary action** and is what the latency budget in
`04_architecture.md` §6 targets. Non-delete actions are best-effort and must not block or
slow the delete.

---

## 5. Edge cases that break naive code

⚠ gotcha — **role hierarchy applies only to kick, ban, and role/nickname operations**,
NOT to message deletion or `send_warning`. Discord's topics/permissions state *otherwise,
permissions do not obey the role hierarchy*: a member with `MANAGE_MESSAGES` but a
*higher* role than the bot **can** still have their messages deleted. Gate only
mute/kick/ban on `bot_ranked_above(member)` as well as the bit; `delete` and `send_warning`
gate on the bit alone.

⚠ gotcha — **channel overwrites:** an explicit deny (or ungranted allow) overrides the
role's default bit. `channel.permissions_for(bot)` applies the `compute_permissions`
algorithm including overwrites — use it, not the raw flags. Test against a guild with a
deny overwrite before shipping mute/kick/ban (`02_config.md` §8).

⚠ gotcha — **delete of a bot/webhook message:** skip the whole pipeline for
`message.author.bot`/`message.webhook_id` (`04_architecture.md` §3 step 1); they are not "members".

⚠ gotcha — **message already gone:** the message may have been deleted/edited between
detection and action. Catch `NotFound`/`Forbidden` on delete and treat it as handled
(log), not an error.

⚠ gotcha — **self-deletion:** a member can delete their own message; ensure the bot does
not try to delete a message it did not post unless it has `MANAGE_MESSAGES` for it, and
never delete another member's message without the hierarchy check.

⚠ gotcha — **action feedback loop:** if the bot mentions/DMs in the same channel, it will
trigger `MESSAGE_CREATE` again — but bot/webhook messages are filtered in step 1, so no
loop. Confirm the bot ignores its own and other bots' messages.

⚠ gotcha — **rate limits:** mute/kick/ban and channel sends are rate limited
(`01_sources.md` §4). Throttle actions per channel; a burst of triggering messages must
not trip the gateway limit.

---

## 6. send_warning_private gotcha

There is **no permission bit** for DMing a member, but Discord privacy settings can block
the DM anyway (e.g. "Direct Messages from all members" is off). An `author.send()` can
fail with `Forbidden` even though the action is "permitted".

`→ decision`: catch `Forbidden` on the send_warning_private and **skip it gracefully** (log), continuing
with any remaining actions. Never let a failed send_warning_private fail delete/send_warning/mute/kick/ban.

---

## 7. When no action can run

If the bot lacks the bits/hierarchy for *every* configured action (or none are
configured), the trigger is still logged (`03_telemetry.md` §5) but nothing is acted on.

`→ decision`: if `send_warning`/`delete` are configured but the bot is permission-blocked, log a
`action_skipped` entry with the reason (missing bit / hierarchy / overwrite) so an admin
can see why moderation did not occur. Do **not** silently swallow — this is the failure
mode worth alerting on.

---

## 8. Verification status

- Permission bits and bit values — source-verified (`02_config.md` §4, `01_sources.md`
  §4).
- `mute = MODERATE_MEMBERS` (1<<40), not legacy `MUTE_MEMBERS` (1<<22) — verified.
- `compute_permissions` (hierarchy + overwrites) — engineering implementation; test the
  deny-overwrite path before shipping (§5).
- DM-blocking behavior — Discord API/privacy design; the `Forbidden` fallback is the
  safe default (§6).
