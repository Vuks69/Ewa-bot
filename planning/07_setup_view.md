# `/setup` as a Components v2 message view

Recorded: 2026-11-29. Supersedes the parameter-based `/setup` (see `02_config.md` §6).

## Why the change

The parameter-based `/setup` could set admin role, bypass role, log channel, and
actions — but `actions` was a free-text field, not a multiple-choice list, and the
whole command relied on the removed `interaction.options` API (fixed once for the
single-value params; the multi-select `actions` could never be expressed there).

The user wants one **message** (not a modal) showing the current settings, editable via
dropdowns, with **Cancel** and **Apply** buttons usable only by the invoker.

## Key constraints (verified against the installed discord.py 2.7.1 fork)

* `interaction.response.modal` does not exist — the modal method is
  `send_modal`. A message view is shown with `interaction.response.send_message(view=...)`.
* `discord.ui.Select` supports `min_values` / `max_values`, so a multi-select `actions`
  dropdown works inside a view.
* `discord.SelectOption` is the option type (imported from top-level `discord`, not
  `discord.ui`). It carries `default=True` for pre-selection.
* `discord.ui.View` has **no** `check` param and no built-in user gating — the callback
  must gate on `interaction.user.id`.
* A message view's **top level** only accepts container/layout types: `action_row`(1),
   `section`(9), `text_display`(10), `media_gallery`(12), `file`(13), `separator`(14),
   `container`(17). Individual widgets (`button`(2), `select`(3), `label`(18), …) are
   **not** valid at the top level. `LayoutView.to_components()` dumps its children flat,
   so every widget here must live **nested inside** a `Container` or `ActionRow`. This is
   the constraint that broke the first attempt.
* `Container` (17) may contain `ActionRow`, `TextComponent` (`TextDisplay`/`Label`),
   `Section`, `MediaGallery`, `File`, `Separator`, `Thumbnail`; an `ActionRow` (1) may
   contain a `Select`/`Button`/`TextInput`. So the per-setting block
   `Container(TextDisplay + Actionrow(select))` is schema-valid. `Label` (18) is
   modal-only and is **not** used in the message.
* A v2 view (a `LayoutView`) sets `MessageFlags.IS_COMPONENTS_V2`, and Discord
   rejects an `embed`/`embeds` sent together with that flag (HTTP 400, error 50035).
   So the `/setup` message carries its instruction as plain **content**, never as an
   embed — unlike every other message in this file, which uses an embed.
* `discord.ui.Select` caps at **100 options**. A guild with more roles/channels than that
  cannot be edited through the dropdown; the individual setting commands are the fallback.
  A note appears in such a dropdown's disabled placeholder, pointing at the fallback command.

## The view (`ewa_bot/app_commands.py`)

`SetupConfigView(discord.ui.LayoutView)`, timeout 10 minutes, stores `self._invoker_id`.
`LayoutView` (message-based, not a `Modal`) is the base.

Four dropdowns, one per setting, built from the guild and pre-selected with the current
value. Each is nested in a `Container` with a `TextDisplay` label + description **right
above it** (via `SetupConfigView._add_setting`): the text block shows the purpose, the
`Actionrow(select)` below carries the current selection. The two buttons live in their own
top-level `Actionrow`.

1. **Admin role** — `TextDisplay` ("**Admin role**\nRoles that can configure this bot.") +
   multi-select `Select` (`min_values=0`, `max_values=<#options>`) so a guild can have
   several admin roles. Pre-selects the current `admin_roles` set. Fallback:
   `/admin-role` (add a role; clears the set with no argument) and `/admin-remove`.
2. **Bypass role** — `TextDisplay` ("**Bypass role**\nMembers with this role are never
   scanned.") + multi-select `Select`, toggling membership of the bypass set. Fallback:
   `/bypass-add` / `/bypass-remove`.
3. **Log channel** — `TextDisplay` ("**Log channel**\nWhere the bot posts triggered-media
   logs.") + `Select`, `max_values=1`, options from `guild.text_channels` (threads
   excluded). Fallback: `/config-log`.
4. **Actions** — `TextDisplay` ("**Actions**\nWhat the bot does when it flags media.") +
   multi-select `Select` (`min_values=0`, `max_values=len(ACTION_NAMES)`, options from
   `ACTION_NAMES`, pre-selected for every action currently enabled. Always <= 6 options.

Two buttons on a second row: **Cancel** (`danger`, `custom_id="setup_cancel"`) and
**Apply** (`primary`, `custom_id="setup_apply"`).

### Callbacks

* Both gate: if `interaction.user.id != self._invoker_id`, reply ephemeral
  "This isn't your setup." and stop.
* **Apply**: read each select's value(s), resolve ids via `guild.get_role` /
  `guild.get_channel`, validate (role/channel must exist), build `ActionFlags` from the
  selected actions, save config. Edit the original message to a "Configuration saved."
  embed with the view disabled. Admin/bypass are multi-select and store their pick as a
  set of ints; an empty pick clears that set.
* **Cancel**: edit the original message to a "Cancelled." embed with the view disabled.
* On each admin/bypass/actions change, the pending set is replaced with the current pick
  (as integers). `_sync_selects()` then re-syncs every selector's shown selection to the
  pending state — via each option's `default` flag, because this fork serialises a select
  from its **options**, not `values` (see the constraint note) — and the view re-renders in
  place. Untouched dropdowns keep their seeded current value.
* `on_timeout`: disable the view in place (reply ephemeral is unreliable post-timeout).

### The >100-option note

If a dropdown's option list exceeds 100, that dropdown is rendered **disabled** with
the current selection shown and a placeholder that says so. The note reads exactly as
``More than <N> — set with ` <fallback>` `` — e.g. "More than 105 — set with
`/admin-role`", or ``/bypass-add`` / ``/bypass-remove``. It appears only when there
is a valid current selection to show; the message itself stays a single instruction
line, so the note lives in the disabled selector's placeholder, not in the message.

### Message

`interaction.response.send_message(content=SetupConfigView._instruction(),
view=SetupConfigView(...), ephemeral=True)`. Because a v2 view sets
`MessageFlags.IS_COMPONENTS_V2`, the message must carry the instruction as plain
content, not an embed (see the constraint note). The content is a header line
("Ewa Bot configuration") plus "Edit the dropdowns below, then **Apply**. Only you can
use this." — the selectors carry the current selection (or, when unset, the
placeholder describing what they control), so nothing is duplicated.

## Validation

* Command tree registers `setup` with no options.
* In a guild, `/setup` sends the content + view; the invoker's Apply/Cancel mutate and
  re-edit the message; a non-invoker's click is rejected.
* A guild with >100 roles shows the disabled admin/bypass dropdowns + note.
