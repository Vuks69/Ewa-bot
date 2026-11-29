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
* `discord.ui.Select` caps at **100 options**. A guild with more roles/channels than that
  cannot be edited through the dropdown; the individual setting commands are the fallback.
  A note appears under such a setting pointing at the fallback command.

## The view (`ewa_bot/app_commands.py`)

`SetupConfigView(discord.ui.View)`, timeout 10 minutes, stores `self._invoker_id`.

Four dropdowns, one per setting, built from the guild and pre-selected with the current
value:

1. **Admin role** — `Select`, `max_values=1`, options from `guild.roles` (non-bot,
   non-`@everyone`), sorted by position desc. Fallback: `/admin-role`.
2. **Bypass role** — `Select`, `max_values=1`, same role list. Fallback: `/bypass-add`.
3. **Log channel** — `Select`, `max_values=1`, options from `guild.text_channels`
   (threads excluded). Fallback: `/config-log`.
4. **Actions** — `Select`, `max_values=len(ACTION_NAMES)`, options from `ACTION_NAMES`,
   pre-selected for every action currently enabled. Always ≤ 6 options.

Two buttons on a second row: **Cancel** (`danger`, `custom_id="setup_cancel"`) and
**Apply** (`primary`, `custom_id="setup_apply"`).

### Callbacks

* Both gate: if `interaction.user.id != self._invoker_id`, reply ephemeral
  "This isn't your setup." and stop.
* **Apply**: read each select's `interaction.data["value"]`, resolve ids via
  `guild.get_role` / `guild.get_channel`, validate (role/channel must exist), build
  `ActionFlags` from the selected actions, save config. Edit the original message to a
  "Configuration saved." embed with the view disabled.
* **Cancel**: edit the original message to a "Cancelled." embed with the view disabled.
* `on_timeout`: disable the view in place (reply ephemeral is unreliable post-timeout).

### The >100-option note

If a dropdown's option list exceeds 100, that dropdown is rendered **disabled** with the
current value shown, and its embed field carries a note: "More than 100 available — set
this with `/admin-role <role>`." The message embed has one field per setting.

### Message

`interaction.response.send_message(embed=..., view=SetupConfigView(...))`. The embed title
"Ewa Bot configuration", one field per setting, value showing the current selection and
the availability count (or the >100 fallback note).

## Validation

* Command tree registers `setup` with no options.
* In a guild, `/setup` sends the embed + view; the invoker's Apply/Cancel mutate and
  re-edit the message; a non-invoker's click is rejected.
* A guild with >100 roles shows the disabled admin/bypass dropdowns + note.
