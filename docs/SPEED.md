# Speed

This guide covers what makes Aether quick, how to see how quick it is, and what
to try on your Mac.

## What got faster

- **Instant commands.** Simple things like "scroll down" or "next tab" run with
  no model at all, and with no settle pause after them. The HUD shows what was done and
  nothing is spoken.
- **One-step requests.** Opening or quitting an app, opening a folder, volume,
  mute and "what app is this" now run the same way, without building an agent
  first.
- **Opening apps.** `open_app` used to wait a full second. Now it goes on once
  the app is in front and has a window (held for 0.2 s), and waits at most 1 s.
- **Numbers.** `/dashboard` has a Speed section, and there is an offline
  benchmark.
- **A faster local brain.** A model on your Mac no longer reads the whole
  conversation again at every step, and it is loaded before your first request.
  See [A local brain](#a-local-brain).
- **Acting while the model writes.** When a reply holds several actions, the
  first one starts while the model is still writing the others. See
  [Acting while the model writes](#acting-while-the-model-writes).

## Instant commands

Say one of these with push to talk or after the wake word, or send it to `/run`.
Most of them also work in Live (see [Instant commands in Live](#instant-commands-in-live)).

| Say | What happens |
|---|---|
| scroll up, scroll down | scrolls 10 lines at the pointer |
| scroll down a bit (or a little) | 3 lines |
| scroll down half a page | 15 lines |
| scroll down a page, page down, page up | 30 lines |
| scroll down 3 pages | 30 lines, 3 times (5 pages at most) |
| scroll down 4 | 20 lines (5 for each step, 50 at most) |
| scroll to the top, scroll to the bottom | ⌘↑, ⌘↓ |
| again, a little more | the last instant scroll again, or half of it, within 15 s |
| next tab, previous tab | ⌃Tab, ⌃⇧Tab |
| new tab | ⌘T (browsers only) |
| go back, go forward | ⌘[, ⌘] (browsers only) |
| reload, refresh | ⌘R (browsers only) |
| find | ⌘F (browsers only) |
| zoom in, zoom out | ⌘=, ⌘- |
| undo, redo | ⌘Z, ⌘⇧Z |
| copy, paste, select all | ⌘C, ⌘V, ⌘A |
| press command T, press escape | that key or chord |
| click, double click, right click | at the pointer |
| type hello | types "hello" |

And the one-step requests:

| Say | What happens |
|---|---|
| open Safari, switch to Mail | opens or switches to an installed app |
| quit Safari, close Notes | quits it |
| open my Downloads, go to the desktop | shows the folder in Finder |
| volume 30, louder, turn the volume down | changes the volume |
| mute, unmute | mutes or unmutes |
| what app is this | tells you the front app |

"Browsers only" means the front app has to be a browser Aether knows, such as
Safari, Chrome, Edge, Brave, Firefox or Arc.

### The rules

- **The whole sentence has to be the command.** "Please", "can you", "Hey
  Aether" and "thanks" are fine around it. "Scroll down and click the first
  link" goes to the model.
- **No question marks.** "Undo?" goes to the model. (The one-step requests, such as
  "what app is this?", are fine with one.)
- **Short only.** A command can be up to 60 characters. For "type", the text can
  be up to 80.
- **The first table is for voice.** Those commands act on the app in front.
  When Aether itself is in front (you typed into the command bar or the chat),
  they go to the model. The one-step requests work from anywhere.
- **Not while a task runs.** While any task is running, or a stopped one is
  still winding down, nothing is instant, so keystrokes never mix with the
  agent's.
- **"type" is for plain dictation.** If it reads like a task, it goes to the
  model: text that starts with words like "a", "an", "the" or "my", text with
  "and", "then", "to", "for", "with", "into" or "about", a comma or a question
  mark, more than one sentence, or words like "press", "click" or "send". Put
  the text in quotes to type it exactly. Without quotes, a final full stop is
  dropped.
- **Some chords are never instant:** ⌘Q, ⌘W, ⌘Return and ⌘Enter (with or
  without more modifiers), ⌘⇧D, ⌘⌥Esc, and Delete or Backspace with any
  modifier. They go to the model, where the usual policy decides.
- **In the chat history.** A one-step request sent as the first message starts a
  conversation, like any other first message. A silent command starts none, but
  it is added to the conversation it was sent in.
- **No model key needed.** An instant command uses no model, so it works even
  when no key is set up. Everything else still needs one, or a local model.
- **Same safety.** An instant command uses the same tools, policy check, audit
  log and STOP as a task. The audit log also gets what you said, as an
  `instant_command` record. If the policy would ask you first (careful mode, for
  example), or the tool fails, the request goes to the model as usual. If a
  later page of "scroll down 3 pages" fails, the command ends there and the HUD
  says how far it got.

### Instant commands and the modes

When no task is running, instant commands act at once in Drive and Background
mode. In Background they do not wait for you to pause, because you asked for it
just now. In Dry-run and Guide only questions, such as "what app is this", are
answered instantly. Everything else goes to the model, which answers in that
mode's way. While a task runs, nothing is instant in any mode. In Live,
questions already go to Live's brain. See
[the companion and the modes](COMPANION.md).

### Instant commands in Live

The first table also works in Live, except for what is listed below. The command
runs at once, nothing is spoken, and the brain is told what was done, so you can
refer to it later. The sidecar sends the app the label of what was done, but the
HUD does not show it in Live yet. The [companion](COMPANION.md) does.

- **Refused in Live.** Live's microphone is open, so a stray voice must not act:
  "click" in any form, "press return", "press enter", "press space", "type", and
  any letter or digit unless ⌘ is held. So "press command T" works, but "press T",
  "press control C" and "press option X" do not, because in a terminal or a text
  field those can end a job or delete text. ⌃M and ⌃J, which a terminal reads as
  Return, stay refused with ⌘ too. All of these go to Live's brain, and so do the
  one-step requests and questions like "what app is this". Commands from the table
  that use ⌃, such as "next tab", still work.
- **Your words come first for other things.** An answer to a waiting
  confirmation or question, "stop" and "goodbye" are never taken as a command.
- **Stopping one.** A spoken "stop" is handled once the running command has ended
  (commands are short). The STOP hotkey and button act at once.
- **Not while a task runs.** The brain gets the command then. It also does when
  you went on talking, or when an earlier question still waits for its answer.
- **The two brains differ.** The pipeline brain has your words before it answers,
  so it is skipped. The realtime brain starts to answer before your words arrive
  as text. It asks for a task instead, and if that task is an instant command, it
  runs right away and no task is started. This takes a little longer, and the
  brain may say a few words about it.

## Switches

In `config.yaml`, under `agent`:

| Switch | Default | What it does |
|---|---|---|
| `fast_router` | `true` | Instant commands and one-step requests. Off sends everything to the model. |
| `early_actions` | `true` | Start a reply's tool calls while the model is still writing the rest of it. Off waits for the whole reply. |
| `stable_prompt` | `"auto"` | Keep the system prompt the same through a run so a local model reuses its cache: `"auto"` (only when the brain runs on this Mac), `"on"` or `"off"`. |
| `warm_local` | `true` | Load a local model when the sidecar starts and when Live starts. Does nothing for a cloud model. |

## Acting while the model writes

A model writes its reply bit by bit. Before, the agent waited for the whole reply and
then ran its tool calls. With `agent.early_actions`, each call starts as soon as it is
completely written, and so does each action inside a `batch_actions` call.

**When it helps.** On replies with several calls, or with a batch such as "click the
field, type, press return". The more there is still to write, the bigger the gain.

**When it does nothing, or next to nothing:**

- A reply with one call. That call is usually the last thing the model writes.
- A model or provider that does not stream, or that sends its calls whole at the end.
- `finish`, `ask_user` and `make_tool`. They wait for the whole reply, and so does
  everything written after them. Calls after a batch wait too.

**What stays the same.** Calls run one at a time, in the order written, with the same
policy check, confirmations, audit log and STOP. A call that waits for your answer
holds up the ones after it. After a call that fails, is blocked or is declined, nothing
more starts early: the rest is handled when the reply is complete, as before. The
model gets the same results either way.

**When the connection breaks in the middle of a reply.** If an action had already
started, the request is not sent again, to any model, so nothing is done twice. The
agent goes on with the next step and tells the model what ran and what did not. If
nothing had started, it works as before. A reply that was cut off reports no token
usage, so it does not count toward the cost cap (`cost_cap_usd`).

In the audit log and the step list, the first actions of a reply can now come before
the model's decision or text, because those are recorded when the reply is complete.

With the switch on, replies stream even when nothing shows the text, such as in
command-line runs.

## A local brain

### The stable prompt

A local model server such as Ollama keeps what it has read. On the next request
it reads again only from the first word that differs. The system prompt comes
first, and it used to end with what is on the screen right now, so the model read
everything again at every step.

With the stable prompt, the system prompt is built once per run from what cannot
change: the base prompt, your profile, your memories and the learned skills. What
can change goes into one block at the very end of each request: the front app and
how to work it, the screen summary, running agents, and notes about the budget or a
failed action. The block is never saved in the conversation, so each step reads
only that block and what is new since the last step. Secrets are hidden and screen
text is marked as untrusted as before.

`"auto"` looks at the main brain once, when a run starts. That is the first
provider of the `cloud_frontier` role in `configs/router.yaml` that has a key or
runs on this Mac (or the small local model, with `local_only` and no other brain
set up). If its address is `localhost` or another address of this Mac, the stable
prompt is on for the whole run, whichever model takes a single step. With a cloud
brain the requests are what they were.

It covers the steps of a task. The optional planner (`explicit_planner`), talk mode
and Live's own replies build their prompts as before.

The model still reads part of the conversation again when older messages are
rewritten: when old tool output is shortened (`context_budget_chars`), and when a
new screenshot replaces an old one, because only the newest two are kept. The cache
is good up to the first message that changed. A tool added during a run also
changes the start of the prompt.

To check that it helps, run the same task of a few steps twice with the local
model, once as it is and once with `agent.stable_prompt: "off"`. Restart the sidecar
in between, so the numbers start fresh. On `/dashboard`, `stable_prompt_steps`
should go up by one per step in the first run and stay 0 in the second. Then compare
`model_first_token_ms` and `model_total_ms`. The gain grows with the number of steps.

### The warm-up

The first request to a local model waits for the model to load. With `warm_local`,
the sidecar asks for a single word at startup and when a Live session starts, in the
background, so the loading happens before you ask for something. It is only sent
when the main brain runs on this Mac, and never to the cloud models that stand in
for it. If the model server is not running, nothing happens. Ollama unloads a model
that has not been used for a while (5 minutes unless you changed it), so a request
after a long break can still be slow.

## The numbers

Open `/dashboard` on the sidecar (normally `http://127.0.0.1:8765/dashboard`)
and look at **Speed**. The same values are in `/metrics` under `speed`. If you
set `AETHER_SIDECAR_TOKEN`, both need it:

```bash
curl -s -H "Authorization: Bearer $AETHER_SIDECAR_TOKEN" http://127.0.0.1:8765/metrics
```

| Name | What it measures |
|---|---|
| `first_action_ms` | From the start of a task to its first tool. Includes reading the screen, the model, and any time you took to confirm. One per task; a task that uses no tool has none. |
| `instant_ms` | From the text of an instant command to its last action sent. |
| `agent_init_ms` | Setting up the agent before a task starts. |
| `model_first_token_ms` | From asking the model to its first piece of text. A reply with no text (only tool calls), or from a model that does not stream, counts the whole call. |
| `model_total_ms` | One whole model call. A call that fails or is stopped is not counted. |
| `early_actions` | Tool calls, and actions inside a batch, started before the reply was complete. If it stays 0, the model does not stream its calls. A single call that is the last thing in a reply can count too, though it saves almost nothing. |
| `stable_prompt_steps` | Model steps that used the stable prompt. Stays 0 with a cloud brain. A call that fails or is stopped is not counted. |

`model_first_token_ms` is recorded only when something is listening for tokens
(the app, Live), so command-line runs add no samples to it.

How to read them:

- **p50** is the typical case: half were faster. **p95** is the slow end.
- The times cover the last 200 samples since the sidecar started. Restarting
  clears them.
- Instant commands are not in `first_action_ms`. Compare it with `instant_ms`
  to see what skipping the model saves.
- A first task that is much slower than the rest is usually a cold start: a
  local model loading, or files read for the first time.

## Pauses that remain

There are two kinds of waiting. Read them apart before you tune anything.

### Settle pauses, after an action

After some actions the agent waits a moment so the screen can settle before it
looks again. Instant commands skip these. They are left as they were because
checking the result depends on them; tune them once you have numbers from a
real Mac.

| Tool | Pause | Why |
|---|---|---|
| `press_key` | 0.2 s | the app reacts to the key |
| `scroll` | 0.25 s | the view moves |
| `click` (at a point) | 0.3 s | the app reacts to the click |
| `click` (native effector, beta) | 0.2 s | same, on the newer path |
| `click_element`, `click_text`, `click_mark`, `click_described` | 0.3 s | same |
| `drag` | 0.3 s | the drop lands |
| `menu_item` | 0.4 s | the menu closes and the command runs |
| `focus_window` | 0.4 s | the window comes forward |

There is no settle pause after a failed action. `click` also has none when it
names a background app, or when it names an element by index and accessibility
can press it with a single left click. A double click, a right click or an
element that can't be pressed that way is clicked at its point, with the 0.3 s.

### Waits inside a tool

These are part of doing the action, so instant commands wait for them too. An
instant "open Safari" still waits for the window, and that time counts in
`instant_ms`. An instant "type" with an emoji in it still pastes.

| Tool | Wait | Why |
|---|---|---|
| `open_app` | until the app is in front with a window (held 0.2 s), 1 s at most | the next look must see the new app |
| `open_url`, `open_path` | 0.5 s | the app that opens gets a moment |
| `type_text` by paste (over 200 characters, or emoji) | about 0.65 s | 0.05 s before ⌘V, then 0.6 s before your clipboard is put back |
| `type_text` typed key by key | 0.005 s a character | apps keep up with the keys |
| `click` in a background app, by x and y | 0.4 s | the app comes forward before the click |
| any click at a point | 0.02 s a click | the click registers |
| `scroll` | 0.02 s, then 0.01 s for every 10 lines | the pointer arrives and apps keep up |
| `drag` | 0.03 s, then the drag itself (0.5 s, or 0.1 to 3 s as asked) | the app sees a real drag |
| `get_selected_text` | 0.25 s, only when it has to copy with ⌘C | the clipboard fills |
| `safari_open_url` | checks every 0.2 s for a page title, about 5 s at most | the page loads |
| `browser_attach` | 1.5 s, then checks every 0.5 s for about 8 s | Chrome quits and starts again |
| `hover` | what was asked (0.2 to 5 s) | the hover lasts that long |
| `wait` | what was asked, 30 s at most | it is the wait tool |
| `computer_use_step` (beta) | what the model asks, 5 s at most | only when its step is a wait |

The `browser_*` tools also wait for the page or the element they need, as long
as that takes, up to their own time limits.

## Offline benchmark

```bash
make bench-speed
# or: python scripts/bench_speed.py --runs 5 --token-delay-ms 20 --tool-delay-ms 20
```

It uses a fake model that writes at a set speed and fake tools that take a set
time, so it needs no network and no Mac. It shows the typical time to the first
action and to the end for:

- `instant`: "scroll down"
- `one_action`: a task with one tool call
- `batch_of_three_off` and `batch_of_three_on`: three actions in one reply, with
  early actions off and on (with it on, the first action starts much sooner)

Use it to compare the scenarios and to catch regressions. It does not tell you
what your Mac will do. It leaves out reading the screen, the settle pauses and
building the agent.

## Check it on a real Mac

1. Restart the sidecar, open `/dashboard` and note the Speed section.
2. With push to talk, with a browser in front, say: scroll down, again, a little
   more, page up, scroll to the top, scroll to the bottom, new tab, next tab,
   previous tab, go back, go forward, reload, find, zoom in, zoom out.
3. In a text editor, say: type hello, select all, copy, paste, undo, redo,
   press command T, press escape, click, double click, right click.
4. Say: open Safari, quit Safari, open my Downloads, volume 30, mute, unmute,
   what app is this. After "open Notes", check that Notes has a window before
   Aether goes on.
5. Say "type a reply to Anna". It should go to the model, not be typed.
6. In Live, with a browser in front, say: scroll down, again, next tab, go back.
   With the pipeline brain each should act at once, with nothing spoken. With the
   realtime brain it goes through the brain, which may say a few words. Then ask
   "what did you just do?": the brain should know. Say "click", "press return"
   and "type hello": they should go to the brain. Start a task and say "scroll
   down" while it runs: that should go to the brain too.
7. Run a three-step task with a cloud model, for example "open Notes, make a new
   note and write milk and eggs". Then run it with the local model.
8. With the local model, run a task in an app that shows little to accessibility
   (a canvas or a game), so that screenshots are sent. Watch the sidecar log and the
   model server's log for a chat template error, such as "roles must alternate". If
   there is one, set `agent.stable_prompt: "off"` and report it.
9. Check acting while the model writes. In a text editor, ask for something that takes
   a few sure steps, for example "select all, copy it, open a new document and paste".
   `early_actions` should go up on `/dashboard`, and each action should happen once. Do
   it again and press STOP after the first action: nothing more should happen. Then set
   `agent.early_actions: false`, restart the sidecar, run the first task again and
   compare `first_action_ms`.
10. Read the Speed section again and compare `first_action_ms`,
   `model_first_token_ms`, `model_total_ms` and `instant_ms` for the two models.
