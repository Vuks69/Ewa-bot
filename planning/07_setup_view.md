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
* A v2 view (a `LayoutView`) sets `MessageFlags.IS_COMPONENTS_V2`, and Discord rejects
   an `embed`/`embeds` **and** `content` sent together with that flag (HTTP 400, error
   50035). `content` is forbidden too, not just `embeds`: a v2 message carries its text
   as **components** only. So the message's text — the instruction, each selector's
   purpose, and the terminal saved/cancelled state — is rendered as `TextDisplay`
   components, never as message `content` or as an embed.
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
   `/config admin add` (add a role; clears the set with no argument) and
`/config admin remove`.
2. **Bypass role** — `TextDisplay` ("**Bypass role**\nMembers with this role are never
   scanned.") + multi-select `Select`, toggling membership of the bypass set. Fallback:
   `/config bypass add` / `/config bypass remove`.
3. **Log channel** — `TextDisplay` ("**Log channel**\nWhere the bot posts triggered-media
   logs.") + `Select`, `max_values=1`, options from `guild.text_channels` (threads
   excluded). Fallback: `/config log set` / `/config log clear`.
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
  selected actions, save config. Then _finish (see below) edits this message in place to a "Configuration
  saved." result rendered as components. Admin/bypass/actions are multi-select and
  store their pick as a set of ints; an empty pick clears that set.
* **Cancel**: _finish edits this message in place to a "Cancelled." result
  rendered as components.
* On each admin/bypass/actions change, the pending set is replaced with the current pick
  (as integers). `_sync_selects()` then calls _ack, which re-syncs every selector's shown selection to the
  pending state — via each option's `default` flag, because this fork serialises a select
  from its **options**, not `values` (see the constraint note) — and
  re-renders in place with `interaction.response.edit_message(view=self)` (no
  `content`, no embed), because this message carries its text as components.
  Untouched dropdowns keep their seeded current value.
* `on_timeout`: re-render the view in place with each interactive item disabled,
  via `interaction.message.edit(view=self)`. Reply ephemeral is unreliable
  post-timeout, and the message is a v2 view, so the disabled state is
  carried by setting each dispatchable item disabled before re-rendering;
  there is no message `content` to fall back on.
* _finish(interaction, title, description, colour): build a non-interactive
  result -- a `Container` with an `accent_colour` holding a `TextDisplay`
  (``**{title}**\n{description}``) -- then edit this message in place via
  ``interaction.response.edit_message(view=self)``. The original message carries
  the permanent `IS_COMPONENTS_V2` flag, so it can only ever be edited with
  components -- a v2 message accepts no `content` or `embed`. The editor is
  therefore rewritten in place: no fresh message is sent and it is not deleted.
  `self._finished` then guards `on_timeout` so it does not re-edit the terminal message.

### The >100-option note

If a dropdown's option list exceeds 100, that dropdown is rendered **disabled** with
the current selection shown and a placeholder that says so. The note reads exactly as
``More than <N> — set with ` <fallback>` `` — e.g. "More than 105 — set with
`/config admin`", or ``/config bypass`` / ``/config bypass remove``. It appears only when there
is a valid current selection to show; the message itself stays a single instruction
line, so the note lives in the disabled selector's placeholder, not in the message.

### Message

`interaction.response.send_message(view=SetupConfigView(...), ephemeral=True)` —
no `content`. The message's text is a top-level `TextDisplay` (the instruction
line, via `_instruction()`), rendered as a component (see the constraint note;
a v2 view accepts no `content` or `embeds`). The instruction is "Ewa Bot
configuration\nEdit the dropdowns below, then **Apply**."
— the selectors carry their own label + description and the current selection
(or, when unset, a placeholder describing what they control), so nothing is
duplicated.

## Validation

* Command tree registers `setup` with no options.
* In a guild, `/setup` sends the view (top-level instruction `TextDisplay` +
  settings containers); the invoker's per-setting toggle re-renders in place via
  `edit_message(view=self)`, Apply/Cancel edit the message in place to a terminal result,
  and a non-invoker's click is rejected.
* A guild with >100 roles shows the disabled admin/bypass dropdowns + note.
