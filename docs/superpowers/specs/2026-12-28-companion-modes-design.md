# Aether companion and modes: see where it acts, choose how much it may do

**Date:** 2026-12-28 · **Status:** Approved by the user on 2026-12-28 ("Run with your design") · **Repo state:** `1.0.0-rc.1` plus Live mode and Speed (branch `claude/serene-clarke-5id9wr`)

## Intent

The user wants Aether to feel like OpenAI Skydive and Freefall. Live mode
(piece 1) made it hands-free and Speed (piece 2) made it quick. This is piece
3: trust. You can see every move before it lands, and you choose how much
control to hand over. Two things get built:

1. A **companion**: a small marker that is always on screen, shows what Aether
   is doing, and flies to the place where it is about to act.
2. One **mode switch** with four positions: Dry-run, Background, Drive, Guide.

## How it works today

- A pointer overlay exists (`macos/.../Overlay/OverlayController.swift`,
  `OverlayGeometry.swift`): an arrow flies to up to 3 targets, then a ring, box
  or scribble with a label. It is used only for pointing (`pointer` events from
  `point_at`, `guide_step`, the `/talk` reply). It fades after 6 s. Nothing
  shows where a real action lands.
- Run events do not say where an action happens. `tool_call` carries step,
  tool and a text description (`describe_call`); the target point is worked
  out later, inside the tool handler (`aether/tools/registry.py`,
  `desktop_tools.py`, `targeting_tools.py`, `aether/effectors/targeting.py`).
  Only `pointer.targets[]` and `guide_step.target` carry coordinates
  (`Target.as_dict`, `aether/perception/pointing.py`: global screen points,
  origin at the top left of the main display).
- Steps of Live tasks, trigger runs and realtime runs are broadcast on the
  app's global event stream (`GET /events`), but the app drops them, so the
  user sees no steps there (`docs/LIVE.md` says so). A streaming `/run` shares
  one subscriber list with `/events`. Instant commands, the fast route, skill
  replay and `/mcp` emit no `tool_call`.
- Tools carry an impact: `read`, `reversible` or `destructive`
  (`ToolSpec.impact`), and the policy works out an impact per call. Careful
  mode (`agent.careful`) asks before every call whose impact is not `read`.
  The app has no way to turn careful mode on.
- There is no dry-run of any kind.
- Guide exists as guide sessions (`POST /guide`, `sidecar/guide_api.py`,
  `aether/guide/`): started only by phrasing ("show me how ..."), they point at
  each step, watch for the user's click and never act. `point_at` lets the
  agent point without acting. Talk mode answers and points.
- Background acting exists per call: the model passes `app=`, and the handler
  tries an accessibility action (AXPress, setting AXValue), then
  `executor.focused_action`, which refuses unless the user has been idle for
  2 s, switches focus for the one action and switches back. Click at a point,
  drag, hover, scroll and keys always use the real pointer and keyboard.
- The app stores no settings besides onboarding and update values. User state
  that the sidecar owns lives as JSON files in the data directory
  (`integrations.json`, `dictation.json`) with their own endpoints.

## What the user gets

### The companion

- A small teardrop marker, about 28 pt, whose tip is the point it shows.
- **Idle:** it rests beside the status panel (top right of the main screen).
  It does not follow the pointer.
- **Before each real action** it flies to the target, lands with a ripple and
  shows a short label under it ("Clicking Save", "Typing 12 characters",
  "Scrolling down"). The action never waits for the flight.
- **States**, each with its own look: idle, listening, thinking, working,
  waiting for you, paused, error, done. Error and done go back to idle after
  4 s.
- It works the same for normal tasks, Live tasks, trigger and realtime runs,
  instant commands and pointing.
- It cannot be clicked (every click goes through it), it respects Reduce
  Motion (no flight, it fades in at the target), and it can be hidden from
  the menu.
- It is left out of every screenshot Aether takes for the model. For other
  apps' screenshots and screen sharing it asks the system to leave it out,
  which newer macOS versions may not honor: best effort.
- Hiding it hides nothing else. Confirmations and questions stay in their own
  panels.
- In Dry-run the label says what would happen ("Would click Save").

### The mode switch

One four-way control in the menu bar menu. The choice is remembered.

| Mode | What Aether does | What it never does |
|---|---|---|
| **Dry-run** | Plans the task, flies the companion to each target, says "would ...", and ends with the list of steps it would take. Steps that would need your OK are marked "would ask". | Anything. No click, key, file change, message or shell command. No confirmation is asked. |
| **Background** | Acts through accessibility where it can, so your pointer stays put. For a step that needs the real pointer or keyboard it waits until you have been still for 2 s, borrows them for that one step and gives them back. | Take the pointer or keyboard while you are using them. |
| **Drive** | Acts with the real pointer and keyboard. This is Aether's behavior today. | (unchanged) |
| **Guide** | Answers, points and tells you the next step. A how-to starts a guide session that follows your clicks. | Act. "Do it for me" offers to switch modes. |

Rules:

- **Default: Drive**, so nothing changes until the user picks another mode.
- The mode is **enforced in code**, at the place where a tool is run. It is
  not a line in the prompt.
- A task keeps the mode it started with. Switching between Background and
  Drive applies to the next task. **Switching to Dry-run or Guide while a task
  runs stops that task** (the same as STOP): someone who flips to a mode that
  never acts expects the acting to end.
- By voice in Live (an open microphone) the mode can only be changed to
  Dry-run or Guide. Background and Drive need the menu or typed text.
- Confirmations are unchanged in Background and Drive. Careful mode stays a
  separate setting and still works in both.

## Goals

- Every real action shows where it lands, before or as it lands, for every
  way a task can start.
- Dry-run and Guide cannot run a tool that changes anything, through any entry
  point.
- Background never takes the pointer or keyboard from a user who is using
  them.
- With the mode left at Drive and the companion hidden, Aether behaves as it
  did before this piece.

## Non-goals

- Sending input straight to one app's process (true background input for
  drags, scrolls and keys). It needs low-level code that cannot be tested
  without a Mac. Background uses accessibility and borrowing instead.
- A Stop button on the companion, dragging it, or a hotkey for the mode.
- Detecting what the user is reading so the companion avoids covering it.
- Stopping a Drive task when the user moves the pointer.
- Changing the status panel's text for Live tasks (the companion label covers
  it).
- Background as the default. That waits until it has been tried on a real Mac.
- Windows and Linux.

## Anti-goals

- A mode that is only a hint to the model.
- An action that waits for an animation.
- The companion appearing in a screenshot the model sees.
- A hidden companion hiding a question.
- A voice raising the mode.
- Dry-run changing anything, on screen or off.

## Constraints

- No Mac and no Swift toolchain in the build environment. Swift is compiled
  and unit-tested only by macOS CI. Nobody will have seen the companion move
  before the user does. So: the Swift is split into pure logic (tested) and
  thin drawing code, and the user guide ends with a real-Mac checklist.
- Python tests run offline with fakes and never act on the real machine.
- Plain language and no em dashes in docs and user-facing text.

## Approaches

**Who works out what the companion shows**

1. *The sidecar sends one normalized `companion` event stream; the app only
   draws.* One place knows the state for every kind of run, Live and instant
   commands included, and the logic is testable in Python. **Picked.**
2. *The app derives the state from raw run events.* The app does not receive
   those events for Live, trigger and realtime runs today, and the logic would
   live in untestable-here Swift.
3. *Reuse the pointer overlay as is.* It clears itself on every show and
   fades; it has no states. It stays for drawing rings and boxes.

**How a mode is enforced**

1. *A gate in code where tools are run, with a second check at the lowest
   common point.* **Picked.**
2. *Tell the model the mode in the prompt.* Not enforceable; listed as an
   anti-goal.

**Background, when a step needs the real pointer or keyboard**

1. *Wait until the user is idle, borrow, give back.* Builds on
   `focused_action`. **Picked by the user.**
2. *Stop and ask to switch to Drive.* Safest, but tasks stall often.
3. *Post input to the app's process.* What Freefall does. A non-goal here.

## Design

### Part 1: the mode

**Values.** `dry_run`, `background`, `drive`, `guide`. Acting modes:
`background`, `drive`. Shown to the user as Dry-run, Background, Drive, Guide.

**Store** (`aether/core/mode.py`, new). The current mode lives in `mode.json`
in the data directory, next to `integrations.json`. First launch or a missing
file: the default from `agent.mode` in `config.yaml` (default `drive`). A file
that cannot be read or parsed, or a stored or configured value that is not one
of the four names, counts as `dry_run`, so a broken setting can never make
Aether act more.

**Endpoints** (sidecar, same auth as the others).
- `GET /mode` → `{"mode": "drive", "modes": [...four...], "default": "drive"}`.
- `PUT /mode` with `{"mode": "guide", "source": "menu"}` → stores it, writes a
  `mode_change` audit record (old, new, source), broadcasts a `mode` event
  `{type: "mode", mode, source}` on `/events`, and, when the new mode is
  `dry_run` or `guide`, stops running tasks. This stop is the one Live uses
  for a spoken "stop" (tasks end, waiting confirmations are declined), not
  the full `POST /stop`: a Live session stays on and keeps listening, now in
  the new mode. `source` is `menu`, `typed`, `voice` or `api`.

**A run's mode.** Each run reads the mode once when it starts and keeps it
(`run_start` carries `mode`; the audit `run_start` record too). The command
line gets `--mode` and reads `agent.mode`.

**By voice or text.** The instant grammar (`aether/core/instant.py`) learns
"dry run mode", "guide mode", "background mode", "drive mode", with an
optional leading "switch to" / "go to" / "turn on". The rule is about speech,
not about Live: **anything spoken can only lower the mode** (to `dry_run` or
`guide`); for the other two the answer is "Use the menu to switch to Drive. I
can't do that by voice." and nothing changes. Typed text can set all four. So
`POST /run` gets a `spoken` flag (the app sets it for push to talk, the wake
word and dictated goals; absent means typed), and Live passes whether a turn
was spoken or typed. A mode command answers in words ("Guide mode. I'll
point, you click.") and is never silent.

Mode commands work in every mode and **while a task is running**: they are
checked before the busy checks that turn other instant commands away (in
`/run`, in the instant runner and in a Live turn), because "guide mode" said
during a task is how the user stops it.

### Part 2: the gate

One rule, checked in two places.

**The rule.** A call is *acting* when its per-call impact (the one the policy
computes, the same one careful mode uses) is not `read`. `finish`, `ask_user`
and `point_at` are never acting. `batch_actions` is judged item by item.

Impact alone is not enough, because a few `read` tools change things. So the
mode module also keeps an explicit list of calls that count as acting whatever
their impact says:
- `watch_app` when it sets a `then_goal` (it leaves a trigger behind);
- every tool that comes from an external MCP server (its impact is only the
  server's own claim);
- `make_tool`, fleet spawn and fleet send.

And one `read` tool changes how it works: `get_selected_text` does not fall
back to pressing ⌘C in Dry-run and Guide (it would rewrite the clipboard); it
reports that it could not read the selection.

**Not covered, on purpose.** What the user types or dictates themselves
(dictation, transforms, chips, pasting from the app) is the user acting, not
Aether, and works in every mode.

**Place 1: the agent loop** (`Agent._execute_call`), after the policy's hard
blocks and before any confirmation. The check sits above every early return
in that function (`make_tool` returns early today), so no tool gets around
it:
- **Dry-run, acting call:** nothing is dispatched and no confirmation is
  asked. The policy is asked whether it *would* confirm. The target is
  resolved without acting where that is possible (`resolve_point_target` and
  its like). A `would_action` audit record is written and the companion is
  told (Part 4). The tool result the model sees is
  `DRY RUN: would <description>. Nothing was done.` plus ` It would ask you
  first.` when that is so. No grant is created.
- **Guide, acting call:** nothing is dispatched. The result is
  `Guide mode: nothing was done. Point at it with point_at and tell the user
  what to do.`
- **Background and Drive:** as today.

**Place 2: the lowest common point** (`Registry.dispatch`). When the context's
mode is `dry_run` or `guide` and the tool's impact is not `read`, dispatch
refuses and returns `Not done: Aether is in <Mode> mode.` This catches every
path that does not go through `_execute_call`: the instant runner, the fast
route, skill replay, `/mcp`. A context that carries no mode reads the store.

**Instant commands.** In Dry-run and Guide the instant runner handles only
mode commands and questions; every other command falls through to the model
path, which then answers in that mode's way ("would scroll down").

**The model is told too,** in the step context, so it plans sensibly: in
Dry-run, "Nothing you do is carried out. Plan as if each step worked. When you
finish, say in a sentence or two what the plan would achieve; the list of steps
is added for you." In Guide, "You may not act. Answer, point with
point_at, or start a guide with start_guide." This is help for the model, not
the enforcement.

**Dry-run's result.** The screen never changes in a dry run, so the model can
only plan as far as it can see. A dry run ends when the model finishes or
after `agent.dry_run_max_steps` (default 12) steps. Its result is the model's
answer followed by a numbered list of the would-steps the sidecar recorded
(description, and "would ask" where it applies), built from the records and
not from the model's words. Each listed step shows the full text a confirmation
would show, with typed text redacted for secrets; the audit record and the event
do not carry typed text. A dry run teaches Aether nothing: no skill, memory
or recipe is saved from it.

**Guide tasks.** In Guide mode the agent gets one more tool, `start_guide`
(impact `read`, offered only in this mode): it starts a guide session for the
goal with the same code `POST /guide` uses and ends the run with "Guiding you:
N steps." Questions are answered directly, with `point_at` where it helps.
"Show me how ..." phrasing keeps starting a guide session directly, in every
mode, as today. When a guide session's "do it for me" arrives while the mode
is Guide or Dry-run, the app does not start an acting run: it shows "Switch to
Background or Drive to let Aether do it?" with the two choices and Cancel.

### Part 3: Background

Applies when the mode is `background`, to agent runs (from `/run`, Live,
triggers), skill replay and `/mcp`. One helper in
`aether/effectors/executor.py` is the only way these reach the real pointer
or keyboard, or change which app is in front.

**Instant commands are the exception.** "Scroll down" is the user telling
Aether to act now on what is in front of them, so in Background an instant
command acts at once, as in Drive, with no wait.

**The working app.** `press_key`, `scroll`, `drag` and `type_text` without
`app` have no target app today; they hit whatever is in front. A Background
run therefore keeps a *working app*: the app that was in front when the run
started, replaced by the last app the run opened, focused or acted on with
`app=`. A borrow brings the working app forward and nothing else. If there is
none, the step is refused ("Background mode does not know which app this is
for").

**Tools that bring an app forward** (`open_app`, `focus_window`,
`finder_go_to`, `safari_open_url`, `mail_compose` and the like): in
Background they open or prepare without activating where the system allows
it, and set the working app. Where a tool cannot work without activating, it
goes through the wait and borrow below. `run_applescript`, the AppleScript
menu fallback and `computer_use_step` always go through the wait and borrow
as one whole action.

1. **Quiet first.** Where a handler has an accessibility route (press an
   element, set a field's value, pick a menu item), it is tried first, also
   for a click given as a point when an element is found at that point.
2. **Borrow.** If the step needs the real pointer or keyboard: wait until
   `user_idle_seconds() >= 2.0`, for at most `agent.background_wait_s`
   (default 20 s). The companion shows *paused* with "Waiting for you to
   pause". Then remember the front app and the pointer position, do the one
   action (the companion shows "Borrowing your pointer"), and put both back.
   The pointer is put back only if the user has not moved it since. `hover`
   is the one action that leaves the pointer where it put it.
3. **Give up politely.** If the wait runs out, the result is
   `ERROR: not done. You were using the Mac, and Background mode does not
   take the pointer from you.` The model can try again or finish with what is
   left.

STOP ends a wait at once. Drive mode does not use this helper and behaves as
today, including today's refusal in `focused_action` for clicks in a
background app.

### Part 4: the companion feed

**Where actions announce themselves.** A tool handler calls
`ctx.announce(target, label)` right before it posts input or performs the
accessibility action, once it knows where. `target` has the shape of
`Target.as_dict` (`kind`, `x`, `y`, `w`, `h`, `label`, `display`; global
screen points, top-left origin). For keys and typing the target is the
focused element's frame when it is cheap to get, and otherwise absent: the
companion then keeps its place and only changes its label. The label is the
existing `describe_call` text (typed text stays a character count). In
Dry-run the same call is made with `would: true`.

**The feed** (`sidecar/companion.py`, new). It turns what happens into one
stream of events on `GET /events`:

```json
{"type": "companion", "seq": 41, "state": "working", "label": "Clicking Save",
 "target": {"x": 812, "y": 440, "w": 64, "h": 22, "display": 0},
 "would": false, "mode": "drive", "run_id": "r_123"}
```

| State | When |
|---|---|
| `thinking` | a run started, or a step is waiting for the model |
| `working` | an action announced itself (or a `tool_call` with no target) |
| `waiting` | a confirmation or a question is open |
| `paused` | Background is waiting for the user to be idle |
| `error` | a run ended with an error |
| `done` | a run finished |
| `idle` | a run was stopped, or nothing is running |

- Every kind of run feeds it: `/run`, Live tasks, trigger and realtime runs,
  instant commands, and pointing (`pointer` and `guide_step` become
  `working` with their first target).
- Companion events go out only on `/events`, never on a run's own stream, so
  each reaches the app once whatever started the run. A streaming `/run`
  shares its subscriber list with `/events` today, so the two are separated
  for this event type.
- `seq` rises by one per event so the app can drop anything out of order.
- `listening` is not sent by the feed. The app knows it from the microphone
  and the Live state.

### Part 5: the companion in the app

New folder `macos/Aether/Sources/Aether/Companion/`:

- `CompanionModel.swift`, pure logic with injected time: merges the feed with
  the app's own listening state, in this priority: waiting, error, working or
  paused, thinking, listening, done, idle. Cuts labels to 28 characters. Turns
  error and done into idle after 4 s. Returns to the rest point 2 s after a
  run ends. Drops events with an old `seq`. Converts targets with the existing
  `OverlayGeometry`.
- `CompanionController.swift`: one transparent panel per screen, made when
  first needed. Above normal windows, click-through, on all Spaces,
  `sharingType = .none`. The marker is drawn on the screen that holds the
  target, or the main screen at rest. Aether's own capture paths (the
  per-step screenshot, `ScreenStream.swift`, which passes
  `excludingWindows: []` today, and the `screencapture` fallback) leave the
  companion's panels out.
- `CompanionView.swift`: the teardrop, the label pill and the look of each
  state. With Reduce Motion there is no flight.

Flight is about 0.3 s along an arc, then a ripple. When the companion is
shown, the pointer overlay does not fly its own arrow; it still draws its
rings, boxes and labels.

**Menu.** The menu bar menu gets the four-way control with one line that
explains the selected mode, and a "Show companion" toggle (saved in
`UserDefaults`, default on). The control reads `GET /mode` at launch, follows
`mode` events and calls `PUT /mode` with source `menu`. While a task runs it
says "Applies to the next task" for Background and Drive.

**Status panel.** It shows the mode's name when the mode is not Drive.

### Config

```yaml
agent:
  mode: drive             # dry_run | background | drive | guide: the mode before the user picks one
  background_wait_s: 20   # Background: how long to wait for the user to be idle before giving up
  dry_run_max_steps: 12   # Dry-run: stop planning after this many steps
```

All three go into `config.yaml` and `configs/config.schema.json`.

### Safety and audit

- The audit log gets `mode_change`, `would_action`, and `mode` on `run_start`.
- A test walks every registered tool: with mode `dry_run` and with `guide`,
  no tool whose impact is not `read` reaches its handler, through
  `_execute_call` and through `Registry.dispatch`.
- A test for each entry point (run, Live task, instant, skill replay, MCP)
  shows it honors the mode.
- Early actions (Speed) go through `_execute_call`, so they meet the gate.

### Docs

`docs/COMPANION.md` (new user guide: the companion, the four modes, what each
never does, the voice rule, a real-Mac checklist), a README row, and the line
in `docs/LIVE.md` about steps not showing is updated.

## Calls made after review

A reviewer read this design as the builder would. These are the answers, all
decided without going back to the user:

1. Background keeps a per-run working app and refuses input when there is
   none (keys, scroll and drag have no target app today).
2. In Background, tools that bring an app forward open without activating
   where possible; AppleScript, the menu fallback and computer-use steps go
   through the wait and borrow.
3. The voice rule is about speech, not Live: anything spoken can only lower
   the mode. `/run` gets a `spoken` flag.
4. Mode commands run ahead of the busy checks. Switching to Dry-run or Guide
   stops tasks but leaves a Live session on.
5. A list of calls counts as acting whatever their impact says (`watch_app`
   with a goal, external MCP tools, `make_tool`, fleet). `get_selected_text`
   loses its ⌘C fallback in Dry-run and Guide.
6. The user's own dictation, transforms and pastes are not covered by the
   mode.
7. Instant commands act at once in Background. Skill replay and `/mcp` wait
   and borrow.
8. A missing `mode.json` means the default; a damaged one means Dry-run.
9. Leaving the companion out of other apps' captures is best effort; leaving
   it out of Aether's own is required.
10. The gate sits above every early return in `_execute_call`, and a dry run
    saves no skill, memory or recipe.

## Corrections after reading the code

An inventory of the code, made before planning, showed where the text above
assumed things the code does not do. **Where this section differs from the
text above, this section wins.**

1. **Where the gate sits.** In `Agent._execute_call` the returns for
   `batch_actions`, `ask_user`, `point_at` and `make_tool` come before the
   hard blocks. So the gate is checked in two spots there: just before
   `make_tool` is handed off, and after the hard blocks, before any
   confirmation. Batch items pass through the function one by one.
2. **Mode commands are not instant commands.** `instant.match` is skipped
   when Aether is in front, when `fast_router` is off, with `careful`, and
   when the instant rate limit is hit. Mode commands get their own small
   matcher in `aether/core/mode.py`, checked first in `POST /run`, in a Live
   turn (above its busy checks, and for text that arrives late), and in the
   app (below).
3. **Who may raise the mode.** Not "spoken or typed" but an *origin*:
   `typed` (the user typed it), `spoken` (push to talk, wake word, a spoken
   Live turn, the first words after "Hey Aether"), `auto` (a goal that came
   from a trigger, a guide handoff, or the model's own `do_task`). Only
   `typed`, the menu and an authenticated API call can set Background or
   Drive. `spoken` and `auto` can only set Dry-run or Guide. `POST /run` gets
   `origin` (absent means `typed`), and `PUT /mode` takes `source`: `menu`,
   `typed`, `voice`, `auto`, `api`.
4. **The app catches mode commands itself.** Sending one through `/run`
   would cancel the running task's stream in the app. So the app has the same
   small matcher in Swift (same phrases, same tests), checks it first in
   `submitGoal` and in `routeSpokenText` (before an open confirmation,
   question or guide gets the words), and calls `PUT /mode`.
5. **Stopping on a switch to Dry-run or Guide.** If anything is running, it
   is stopped the way Live stops tasks (this also ends talk answers and
   fleet agents, which fits a mode that never acts), and then the STOP flag is
   lifted once nothing is active, so a guide started right after is not
   stopped by it. If nothing is running, nothing is stopped.
6. **Calls that count as acting whatever their impact:** `watch_app` with a
   `then_goal`, `unwatch_app`, and every tool whose name starts with `mcp_`.
   (`make_tool` and the fleet tools already have a non-read impact.) The
   fleet endpoints `POST /fleet/spawn` and `POST /fleet/{id}/send` and direct
   skill replay (`POST /skills/{id}/replay`) answer 409 in Dry-run and Guide.
   The fast route inside the agent is skipped in those modes.
7. **The backstop's text** in `Registry.dispatch` is
   `ERROR: not done. Aether is in <Mode> mode.`, so every caller that looks
   for "ERROR" treats it as a failure.
8. **Background without freezing the sidecar.** `/mcp` and direct skill
   replay run on the event loop, so they never wait: they borrow only if the
   user is idle right now, and otherwise refuse at once.
9. **Background and quiet clicks.** "Quiet first" applies where a handler
   already has an accessibility route (an element by index or name, `app=`,
   menu items, setting a value). A click given only as a point always
   borrows. The beta native effector posts input outside the lock today; in
   Background it goes through the borrow helper too.
10. **Being idle after Aether's own input.** It is not known whether input
    Aether posts resets the system's idle time. The helper therefore also
    counts the user as still idle when the idle time matches the time since
    Aether's own last input (within 0.25 s) and the user was idle at the last
    borrow. The pointer is put back with a normal pointer move.
11. **Opening things in Background:** `open_app`, `open_path` and `open_url`
    use the system's open-without-activating form and wait for the app to be
    running, not in front. `focus_window` raises the window without bringing
    its app forward and sets the working app. The tools whose script
    activates an app (`finder_go_to`, `safari_open_url`, `mail_compose`,
    `browser_attach`), `run_applescript`, the menu fallback and
    `computer_use_step` borrow as one whole action.
12. **Guide sessions from the agent.** `start_guide` in `guide_api.py` is one
    endpoint body with no reusable part. It is split into a function the
    endpoint and the agent both call. The agent's `start_guide` tool is
    handled inside the loop (like `ask_user`), through a hook the sidecar
    sets; without the hook (command line) the tool is not offered. Inside a
    Live session a guide follows the user's clicks; spoken "next" and "back"
    for it are not part of this piece.
13. **Handoffs.** The app drops `source` and `guide_id` when it parses
    `run_request`, so a guide handoff and a trigger look the same. Both are
    parsed, and goals from either reach `/run` with origin `auto`.
14. **Dry-run targets** are best effort: element name or index, a point, a
    mark, and whatever a handler's own lookup can give without acting. Where
    finding the target would cost a model call (`click_described`) there is no
    target, only the label.
15. **Labels** are the `describe_call` text with its first letter in upper
    case ("Click 'Save' (button)", "Type 12 chars"), with "Would " in front in
    Dry-run. A target's `x`, `y` is its centre.
16. **The feed does not listen to `/events`.** A streaming `/run` reads and
    re-broadcasts on one queue today, so events there can repeat or go
    missing. The feed is fed at the source: where the sidecar wraps the
    agent's event callback, where a run starts and ends, where a confirmation
    or question opens and closes, and from the instant runner. Companion and
    mode events go to a subscriber list that only `/events` uses.
17. **Screenshots.** Aether's native capture already leaves out all of its
    own windows, and the screen stream sends no image to a model, so nothing
    changes there. The `screencapture` fallback cannot leave a window out;
    there the companion relies on asking the system, which is best effort.
18. **Flight time** is 0.25 to 0.5 s by distance (the pointer overlay's own
    flight is 0.6 to 1.4 s and stays as it is). The rest point follows the
    status panel, which the user can drag.
19. **`mode.json` is written by replacing the file,** so a read during a
    write never looks damaged. Tests get their own data directory.

## Left to the builder

- The exact look of each state, the colors and the ripple.
- File and function names not given here, and how handlers share the
  announce and borrow helpers.
- Which handlers can cheaply give a target for keys and typing.
- The wording of labels and replies, within the plain-language rule.
- How the menu control is laid out.

## Not verifiable here

Everything visual, the feel of Background on a real Mac (how often it has to
borrow, whether putting the pointer back feels right), and guide sessions
started from `start_guide`. `docs/COMPANION.md` carries the checklist.

## Decided while building

Where this list differs from the text above, this list and the code win.

- The companion is one small window that moves in a straight line, not one panel per screen with an arc.
- In a chain of Background actions the user must have been quiet for a full second since Aether's last input, and any sign of the user ends the chain (replaces the 0.25 s tolerance of correction 10).
- The wait to borrow does not hold the input lock. The lock is taken for the last check and the action.
- Inside a borrow, any input since it began stops what has not been posted yet. The front app and pointer go back only if the user did nothing, except that an app brought up for a step that did not run is put away even if the user came back during the switch.
- In Background a target must come from the working app, and a click by bare coordinates needs that app in front.
- The working app is matched by exact name or bundle id, and reading an app does not change it. Opening a file or link sets it to the default handler, or to none.
- `/mcp` and direct skill replay start with no working app and keep it between calls or steps.
- The dry-run list shows the fuller text a confirmation would show, cut past 300 characters. Typed text is shown redacted and cut at 120 characters, and the audit record and event keep only the short form.
- Outside Drive, reading the browser does not bring a tab forward or open one. In Dry-run and Guide, notes and mail searches do not start the app.
- On the command line, `--mode` wins for that run.
- A switch to Dry-run or Guide stops things only when a run is active, and then everything STOP stops. With no run active, coding agents and task graphs go on, and a graph may start its next agents.
- A guide ends only on a STOP that came after it started.
- Quick skills the user starts are outside the mode, even one that writes a file.
- Suggestion chips that start a task count as automatic, and every caller of a goal in the app states its origin.
- The handoff question reads "Switch modes to let Aether do it?", is answered by click only, has its own panel, and is skipped while another question or confirmation is open.
- Retry in the chat counts as typed only if the message was typed in that chat.
- A switch to Dry-run or Guide also closes an open confirmation or question in the app.
- Pointing from talk mode is a one-off in the feed. A guide's pointing lasts until that guide ends. With several runs, the feed shows the one still waiting or last active.
- The first event after a reconnect is not shown if it is done, error or idle, and a lost stream puts the companion at rest.

