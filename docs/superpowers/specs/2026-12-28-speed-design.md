# Aether speed: instant commands, acting while the model writes, less waiting

**Date:** 2026-12-28 · **Status:** Approved by the user on 2026-12-28 ("Run with your design") · **Repo state:** `1.0.0-rc.1` plus Live mode (branch `claude/serene-clarke-5id9wr`)

## Intent

The user wants Aether to feel like OpenAI Skydive and Freefall. Live mode (piece
1) made it hands-free. This is piece 2: make it feel quick. Simple things
should happen at once, and bigger tasks should start moving while the model is
still thinking. Piece 3 (an on-screen companion and a mode switch) is not part
of this.

## How it works today

- Every task is a loop: read the screen, ask the model, wait for the whole
  reply, run its tool calls, repeat (`Agent.run_async`,
  `aether/core/orchestrator.py`). Tool calls run only after the reply is
  complete, even when several arrive in one reply or inside `batch_actions`.
- A few requests skip the model (`aether/core/fast_router.py`): open or quit an
  app, open a folder, volume, mute, "what app is this". They still pay for
  building a whole `Agent` first (registry, plugins, memory, router), because
  the fast route runs inside `run_async`.
- "Scroll down", "next tab", "go back", "press command T", "type hello",
  "click" all need a model call.
- Tool handlers sleep after acting so the screen can settle before the agent
  re-reads it (`press_key` 0.2 s, `click` 0.3 s, `scroll` 0.25 s, `open_app`
  1.0 s, and others in `aether/tools/registry.py`, `desktop_tools.py`,
  `targeting_tools.py`). An instant command has no re-read after it, so for it
  the sleep is pure delay.
- The system prompt is rebuilt every step and ends with the current screen
  context (`_system_prompt`). Because the system prompt comes before the
  conversation, any change in it makes a local model re-read the whole
  conversation on every step instead of reusing its cache.
- The local Qwen brain (`ollama_local`, Ollama's OpenAI-compatible API) already
  streams. Only the small `local_fast` client (`LocalHTTPClient`) does not.
- A cold local model pays its load time on the first request.
- Nothing measures the time from a request to the first action.

## What the user gets

- **Instant commands.** Said, typed or spoken in Live, these run with no model:
  scroll (a bit, a page, to the top or bottom), next and previous tab, new tab,
  back, forward, reload, find, zoom in and out, undo, redo, copy, paste, select
  all, "press command T", click, double click and right click at the pointer,
  "type hello", and "again" or "a little more" after a scroll. Anything that
  reads like a task ("type a reply to Anna") still goes to the model. They are
  silent: the HUD shows what was done, nothing is spoken.
- **Acting while the model writes.** When a reply holds several actions, each
  starts as soon as the model has finished writing it.
- **Less waiting.** Instant commands skip the settle pause that follows an
  action, and opening an app returns as soon as its window is there.
- **A faster local brain.** The fixed part of the prompt stays the same through
  a run, so the model reuses its cache, and it is warmed up before the first
  request.
- **Numbers.** "Time to first action" and friends on `/dashboard`, and an
  offline speed test.

## Goals

1. An instant command is dispatched in well under 100 ms after its text is
   known, with no model call, no `Agent` built and no settle pause after it.
2. In a multi-action reply, the first action starts before the reply ends,
   when the provider streams tool calls one by one.
3. Settle pauses belong to the agent loop, not to the tool handlers.
4. With a local model, a step's prompt shares its prefix with the step before
   it up to the end of that step's last message (except on the rare step where
   old tool output is collapsed or old images are pruned).
5. Speed is visible: metrics, a dashboard section, an offline benchmark.
6. Safety is unchanged: every action still goes through the same policy gate,
   confirmations, audit log and STOP.

## Non-goals

- A separate fast decision model, continuous screen streaming, a pointer
  model, Swift-side effectors (Freefall has these; they are bigger bets).
- Changing what the model is allowed to do, or its tools.
- Reusing `Agent` objects across runs (measured first, see Numbers).
- The on-screen companion and mode switch (piece 3).
- Streaming for the `local_fast` client: it only produces tool calls, so
  streaming buys nothing there.

## Anti-goals

- An action running that the sequential loop would not have run.
- An action running twice (for example after a provider failover).
- A stray phrase turning into a harmful instant command.
- Faster by skipping verification the agent relies on.

## Constraints

- No Swift toolchain in the build session; Swift is checked only by macOS CI.
  This piece makes one small Swift change (see "Calls made after review", 12).
- No real Mac and no real model here. Real timings come from the user's Mac.
  The offline benchmark uses a fake streaming model and fake tools.
- The work lands on `claude/serene-clarke-5id9wr`, which has an open pull
  request for Live mode. The user did not approve a second branch.

## Approaches considered

1. **Copy Freefall's design:** a planner that writes one text command per line,
   a line parser, a decision model. Fastest in theory, but it replaces
   Aether's tool-calling loop, policy integration and verify-after-act, and
   cannot be validated without a Mac.
2. **Tune the existing loop (picked):** keep native tool calls and the policy
   gate; add a model-free command layer in front, start tool calls as they
   finish streaming, replace sleeps with checks, make the prompt cache
   friendly, and measure. Each part is separate, switchable and testable
   offline.
3. **Only instant commands.** Smallest, but leaves every model task as slow as
   today.

Picked: 2. Claude's call; the user approved the outline and left the how open.

## Design

### Part 1: instant commands

**Grammar** (`aether/core/instant.py`, pure): `match(text, *, source,
front_bundle, last) -> Instant | None`, where an `Instant` is a list of
`(tool, args)` plus a short HUD label. `fast_router.match` stays for its
existing intents and is called from the same place.

| Say | Becomes |
|---|---|
| scroll up / down [a bit / N / a page / half a page / N pages], page up / down | `scroll` at the pointer |
| scroll to the top / bottom | `press_key` cmd+up / cmd+down |
| next tab, previous tab | `press_key` ctrl+tab, ctrl+shift+tab |
| new tab, go back, go forward, reload / refresh, find | `press_key` cmd+t, cmd+[, cmd+], cmd+r, cmd+f; only when the front app is a known browser |
| zoom in, zoom out | `press_key` cmd+=, cmd+- |
| undo, redo, copy, paste, select all | `press_key` cmd+z, cmd+shift+z, cmd+c, cmd+v, cmd+a |
| press <chord> ("press command T", "press escape") | `press_key` |
| click, double click, right click | `click` at the pointer |
| type <text> | `type_text` |
| again, a little more (within 15 s of an instant scroll) | the same scroll, or half of it |

Rules:

- The whole utterance must match after stripping polite words ("please",
  "hey Aether", "can you"). No partial matches. Text longer than 60 characters
  (80 for "type") never matches.
- **These act on the app in front, so they are for voice.** When Aether itself
  is the front app (the command bar and the chat window bring it forward), the
  commands in the table do not match and the request goes to the model as
  today. The existing fast intents (open or quit an app, folders, volume) work
  from anywhere, as now.
- **Not while a task runs.** If any run is active, or a stopped run is still
  winding down, the commands in the table do not match: keystrokes must not
  interleave with the agent's.
- **Source.** `source` is `"run"` (push to talk, wake word, anything through
  `/run`) or `"live"` (Live's open microphone). With `"live"`, some kinds are
  not instant, because a stray voice could trigger them: `click` in any form,
  "press return" / "press enter", "press space", `type`, and a letter or digit
  key unless cmd is held. They go to the brain as today.
- "type" is instant only for short plain text that does not read like a task:
  no leading article ("a", "an", "the", "my"), none of the words `and then to
  for with into about`, no comma or question mark, unless the text is quoted.
- "press" refuses chords that close, quit, delete, lock or send: cmd+q, cmd+w,
  cmd+shift+w, cmd+option+w, any chord with delete or backspace plus a
  modifier, cmd+option+esc, ctrl+cmd+q, cmd+shift+q, cmd+return, cmd+enter,
  cmd+shift+d. Those go to the model path, where the policy decides.
- A click at the pointer carries no label, so the policy cannot tell "Send"
  from "Cancel". That is accepted for a deliberate "click" said while holding
  push to talk or after the wake word, and is the reason clicks are not
  instant in Live.
- Every action goes through the same registry tool and policy check as the
  loop. If the policy would ask for confirmation, or the tool fails, the
  request falls through to the model path, as the fast route does today.
- `scroll` and `click` are given the pointer's position (`screen.
  cursor_position()`); without it `scroll` would move the mouse to the window
  centre and `click` would be refused.

**Settle pauses move out of the handlers.** `ToolSpec` gains `settle: float`
(seconds). The handlers of `press_key`, `click`, `scroll`, `type_text` and the
other UI tools lose their trailing `time.sleep`, and `Agent._dispatch` sleeps
`spec.settle` after the handler returns, so the agent loop and
`batch_actions` behave exactly as before. The instant runner dispatches
without the pause.

**Runner** (`sidecar/instant_api.py`): one warm `InstantRunner` per sidecar
holding a tool registry, policy, focus tracker, audit log and the last scroll.
It does not build an `Agent`. `/run` and skill replay try it first, and it also
serves the existing fast intents (so "open Safari" no longer builds an agent).
On a match it records the action in the audit log and emits the usual
`run_start` / `done` events. STOP: it goes through the same gate as a run
(refused while a stopped run winds down) and, like a run starting with nothing
else active, clears a stale stop flag before acting.

**What is silent.** For the new action commands the `done` event carries an
empty `result` (the app speaks a run's result, and speaks nothing for an empty
one) and the label goes out as a `hud` event, which the app already shows.
`"instant": true` and `"label"` are added to `run_start` and `done` for other
clients. The existing fast intents keep their result text, so "open Safari"
and "what app is this" are spoken as today. The "On it." acknowledgement is a
sidecar `say` event from the agent, so skipping the agent already removes it.
One small Swift change is needed (see "Calls made after review", 12).

**Live.** `LiveSession` tries the instant runner (`LiveDeps.instant`, source
`"live"`) on a turn's text after the stop and end checks and before asking the
brain, when no task is running. On a match there is no `brain.respond`; the
brain is told what happened with `add_context(..., respond=False)`. Questions
("what app is this") are left to the brain. With the realtime brain the text
arrives after the reply was requested, so there `do_task` tries the instant
runner first and returns its result as the tool output ("Done: scrolled
down."), with no task started.

### Part 2: acting while the model writes

- **Clients.** `step_with_tokens` gains `on_tool_call(call)`. The
  OpenAI-compatible client fires it when a streamed tool call is complete
  (the next call index starts, or the stream ends); the Anthropic client when
  a `tool_use` block ends. Clients that cannot stream never fire it. Asking for
  `on_tool_call` turns streaming on by itself (today a client streams only when
  a token listener exists), and the callback passes through
  `FailoverLLMClient` and `VisionLLM`.
- **Batches.** For a `batch_actions` call, the `actions` array is parsed as it
  streams, and each complete item is handed over through
  `on_batch_item(call_id, index, item)`.
- **One batch rule for both paths.** Today a batch with more than 5 actions, or
  with broken JSON, runs nothing. Early items would already have run by the
  time that is known. So the rule changes for early and normal execution
  alike: a batch runs its well-formed leading items, at most 5, and reports
  the rest as not run. The same incremental parser reads the array in both
  paths, so the two cannot disagree.
- **Early executor** (in the orchestrator): runs handed-over calls in the
  order written, one at a time, through the unchanged `_execute_call` (policy,
  confirmation, audit, STOP, stop generation). When the reply ends, the loop
  uses the results already produced and runs only what has not run. The
  result of a step is the same as without it; only the timing changes.
- **Never twice, never extra.**
  - Once any call of a reply has started, that reply is final: no provider
    failover and no retry of the model call (the failover guard today only
    looks at streamed text; it must also see a started call). If the stream
    then fails, the step continues with what was received (an assistant turn
    built from the completed calls, plus their results).
  - A batch item starts early only if the batch would accept it: the tool is
    in `BATCHABLE_TOOLS`, and the batch stops at the first failed, blocked or
    declined item, exactly as `_execute_batch` does.
  - A call that needs confirmation waits for it, and later calls wait behind
    it.
  - `finish`, `ask_user` and `make_tool` never start early.
  - STOP ends the stream and the executor at once.
- **Switch.** `agent.early_actions: true` (default). Off gives today's
  behavior, apart from the batch rule above.
- **Prompt.** The system prompt keeps "look at the result before the next
  call" and widens the batch hint with two more certain sequences. No push
  toward long blind sequences.
- **What to expect.** A reply with one action gains nothing here. The gain is
  on replies with several actions, and only with providers that stream tool
  calls as they are written. Some deliver each call whole at the end (Ollama's
  compatible API may; Z.ai may need a request flag). The `early_actions`
  metric shows whether the user's provider does. This is why this part is
  built last.

### Part 3: less waiting

- `aether/effectors/settle.py`: `wait_until(check, *, timeout, interval=0.03,
  hold=0.0)` returns once `check()` has been true for `hold` seconds, at the
  latest after `timeout`.
- `open_app` (a fixed 1.0 s today) returns once the app is frontmost and has a
  window, held for 0.2 s, with 1.0 s as the timeout. A window is required
  because the agent's verify step re-reads the screen right after and expects
  the new app's content.
- Nothing else changes: `quit_app` and `finder_go_to` have no fixed sleep,
  `safari_open_url` already polls, and the settle pauses after keys, clicks
  and scrolls are what verification relies on. They cannot be tuned safely
  without a Mac. `docs/SPEED.md` lists them with their values so they can be
  tuned later with the new numbers.

### Part 4: a faster local brain

- **Stable prompt** (`agent.stable_prompt: auto | on | off`, default `auto` =
  on when the brain's endpoint is a loopback URL). When on:
  - The system prompt is built once per run from the parts that depend only on
    the goal: base prompt, user profile, memory, skills.
  - Everything that can change between steps goes into one "context" text
    block: the screen context block, the knowledge pack slice and verified
    recipe for the front app, the operator line, the fleet line, the budget
    note, the correction and replan notes, and the vision or OCR context. It
    is wrapped and redacted exactly as today.
  - That block is appended to the last message **of the request only**. It is
    never stored in the conversation. So each request ends with a fresh
    context block, the history never holds old ones, and the tokens before it
    are the same as last time.
  - Untrusted-content tagging (`note_untrusted`) is unchanged.
  - Collapsing old tool output and pruning old images still rewrite earlier
    messages when the budget is hit; the cache is rebuilt from that point on
    those steps.
- **Warm-up.** When the brain is local, the sidecar sends one tiny request at
  startup and when Live starts, in the background, so the model is loaded.
  Never for a cloud brain. `agent.warm_local: true`.

### Part 5: numbers

- Metrics: `instant_ms` (text to action dispatched), `first_action_ms` (run
  start to first tool dispatch), `agent_init_ms`, `model_first_token_ms`,
  `model_total_ms`, `early_actions` (count), `stable_prompt_steps` (count). On `/metrics` and
  a "Speed" section of `/dashboard`.
- `scripts/bench_speed.py` (+ `make bench-speed`): offline, a fake streaming
  model with a set delay per token and fake tools with a set delay. It prints
  time to first action and total time for an instant command, one action, and
  a three-action batch, with early actions on and off.
- `docs/SPEED.md`: the commands, the switches, how to read the numbers, and
  what to try on a real Mac.

### Config

```yaml
agent:
  fast_router: true        # existing; also turns instant commands on or off
  early_actions: true      # start tool calls while the reply is still streaming
  stable_prompt: auto      # auto | on | off
  warm_local: true         # load a local model before the first request
```

### Testing

- Python, offline: the grammar (every row, the refusals, the tasky cases, the
  source and front-app rules), the settle move (the agent still pauses, the
  runner does not), the runner (policy fall-through, the run gate, STOP,
  audit), the Live hook, streaming clients with fake streams, the batch rule,
  the early executor (order, batch stop, confirmation, failover off after a
  start, stream failure, STOP, switch off), `wait_until`, the stable prompt
  (same prefix across steps, context only in the request, redacted), warm-up
  only for loopback, the metrics, the benchmark runs.
- Manual checklist in `docs/SPEED.md` for the user's Mac.

## Left to the builder

- Exact phrase lists and synonyms, scroll amounts, the HUD labels.
- Which apps count as browsers and as tabbed (reuse `screen_memory/browsers.py`
  and the knowledge packs).
- How the batch `actions` array is parsed incrementally.
- Module boundaries beyond the files named above.

## Calls made after review

A reviewer read this against the code. These were settled by Claude, not the
user, and are open to change:

1. Front-app instant commands do not run when Aether itself is in front, so
   typed requests go to the model as today.
2. They do not run while a task is running.
3. In Live, "click", "press return" and "type" are not instant.
4. Send chords join the refused list.
5. The new action commands are silent (an empty result and a HUD line, with
   one small Swift change, see 12); the existing fast intents are spoken as today.
6. Settle pauses move from the tool handlers to the agent loop.
7. A batch now runs its well-formed leading items (at most 5) and reports the
   rest, where it used to run nothing.
8. The context block is added to the request only and never stored.
9. Skipping the screen re-read after read-only steps was dropped: the gain is
   small and a stale screen is a real risk.
10. Part 3 shrank to `open_app`: the other pauses protect verification.
11. Acting while the model writes is built last and stays on by default; its
    gain depends on the provider.

These were decided while building, or in the reviews of the build:

12. One small Swift change was made: the app keeps the label of a silent command
    on the HUD, and drops the placeholder reply in the chat.
13. In Live, "press space", a letter or digit on its own, and ctrl or option
    with a letter or digit are not instant either. A letter or digit needs cmd.
    Ctrl+M and ctrl+J stay refused even with cmd. Table commands that use ctrl,
    such as "next tab", are not affected.
14. A command of several steps that fails part way returns a partial result that
    says how far it got. The model never tries it again.
15. In Live, notes about commands done without the brain go along with the next
    reply request and with tool outputs.
16. When a reply fails after something was handed over but nothing had started,
    the model is asked once more, without the callbacks.
17. A call id that repeats within one reply is not run again.
18. A one-step request with a spoken or written answer, sent as the first
    message, creates a session, as any first message does. A silent command, or
    one that was stopped, creates none.
19. A command with a question mark ("undo?") is not instant.
20. When a run ends in an error, it first waits for a tool that is already
    running, so its result is recorded. Nothing else starts.
21. The audit log gets one record per instant command with what was said and
    where it came from.
