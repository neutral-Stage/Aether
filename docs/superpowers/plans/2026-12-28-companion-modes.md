# Companion and Modes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An always-there on-screen companion that shows what Aether does and where, and one Dry-run / Background / Drive / Guide switch that is enforced in code.

**Architecture:** The mode lives in `aether/core/mode.py` (values, store, command matcher, the "is this call acting" rule) and is enforced by a gate in `Agent._execute_call` plus a backstop in `Registry.dispatch`. Background routes every real-input path through one borrow helper in `aether/effectors/executor.py`. The sidecar turns what happens into one normalized `companion` event stream (`sidecar/companion.py`), fed at the source and sent only on `GET /events`; the app draws it (`macos/.../Companion/`), with all decisions in a pure `CompanionModel`.

**Tech Stack:** Python 3.11+ (FastAPI sidecar, pytest with `asyncio.run`, no pytest-asyncio), Swift 5.9 / SwiftUI / AppKit (SwiftPM, XCTest, compiled only by macOS CI).

**Spec:** `docs/superpowers/specs/2026-12-28-companion-modes-design.md`. Its section "Corrections after reading the code" wins over the text above it.

## Global Constraints

- Modes are exactly `dry_run`, `background`, `drive`, `guide`; acting modes are `background` and `drive`; labels are Dry-run, Background, Drive, Guide. Default `drive`.
- The mode is enforced in code. In `dry_run` and `guide` no acting call reaches a tool handler through any entry: agent loop, early actions, batch items, fast route, instant runner, direct skill replay, `/mcp`, fleet endpoints.
- A call is acting when `mode.is_acting_call(name, impact, args)` is true: per-call impact not `read`, or name starts with `mcp_`, or `unwatch_app`, or `watch_app` with `then_goal`. `finish`, `ask_user`, `point_at`, `start_guide` are never acting; `batch_actions` is judged per item.
- Only sources `menu`, `typed`, `api` may set `background` or `drive`. `voice` and `auto` may only set `dry_run` or `guide`.
- A missing `mode.json` means `agent.mode` (default `drive`); an unreadable file or an unknown value means `dry_run`.
- With mode `drive` and the companion hidden, behavior is what it was before this plan. Confirmations, policy checks, audit and STOP are unchanged in the acting modes.
- Background never posts real input, and never changes the front app, while the user is active. Instant commands are the one exception: they act at once.
- No action ever waits for the companion. Companion and mode events go out only on `GET /events`.
- Python tests run offline with fakes, never act on the real machine, and use an isolated data directory. Baseline: exactly 2 failures, both in `tests/unit/test_applescript.py` (Linux only). `ruff check aether sidecar tests scripts` stays clean.
- Swift cannot be compiled locally. Keep decisions in pure types with XCTests; keep views and panels thin. Existing Swift tests must keep compiling.
- User-facing text and docs: plain language, no em dashes.
- Commits end with the two trailer lines the implementer rules give; no model names anywhere else.

## Review Focus

1. A damaged or half-written `mode.json` while the user is in Dry-run must not become Drive. Pinned by `test_damaged_file_means_dry_run` and `test_store_replaces_the_file` (Task 1).
2. Switching to Guide while a call waits for a confirmation: the confirmation is declined, nothing is dispatched, and a guide started right after is not stopped by a leftover STOP flag. Pinned by `test_switch_to_guide_stops_tasks_and_lifts_stop` (Task 1) and `test_guide_starts_right_after_a_switch` (Task 6).
3. A goal that did not come from the user's keyboard ("drive mode" from a trigger, a guide handoff or the model's `do_task`) must not raise the mode. Pinned by `test_auto_and_voice_cannot_raise` (Task 1) and `test_do_task_goal_cannot_raise_the_mode` (Task 5).
4. Background: the user becomes active again during the wait, or presses STOP. The wait starts over, or ends at once; nothing is posted. Pinned by `test_wait_restarts_when_the_user_moves` and `test_stop_ends_a_wait` (Task 7).
5. The app reconnects to `/events` or the sidecar restarts: sequence numbers start again and the app must not ignore the new stream; a late old event must not move the companion back. Pinned by `test_events_stream_starts_with_mode_and_snapshot` (Task 8), `testOldSequenceIsDropped` and `testSequenceStartsOverOnReconnect` (Task 9).

---

### Task 1: The mode: values, store, rule, endpoints

**Files:**
- Create: `aether/core/mode.py`, `sidecar/mode_api.py`
- Modify: `sidecar/server.py` (include the router, wire hooks, an events-only subscriber list), `config.yaml`, `configs/config.schema.json`, `aether/app.py` (`--mode`), `tests/conftest.py`
- Test: `tests/unit/test_mode.py`, `tests/integration/test_mode_api.py`

**Interfaces:**
- Produces:

```python
# aether/core/mode.py
MODES = ("dry_run", "background", "drive", "guide")
ACTING = frozenset({"background", "drive"})
LABELS = {"dry_run": "Dry-run", "background": "Background", "drive": "Drive", "guide": "Guide"}
RAISING_SOURCES = frozenset({"menu", "typed", "api"})
SOURCES = frozenset({"menu", "typed", "voice", "auto", "api"})
NEVER_ACTING = frozenset({"finish", "ask_user", "point_at", "start_guide", "batch_actions"})
def normalize(value: object) -> str                 # a member of MODES; anything else -> "dry_run"
def acts(mode: str) -> bool
def default_mode(config: "Config | None" = None) -> str   # agent.mode; key absent -> "drive"; unknown -> "dry_run"
def path() -> Path                                   # data_dir() / "mode.json"
def current(config: "Config | None" = None) -> str   # missing file -> default_mode; unreadable or unknown -> "dry_run"
def store(mode: str) -> None                         # write {"mode": mode} to a temp file, os.replace; ValueError if not in MODES
def may_set(new: str, source: str) -> bool           # source in RAISING_SOURCES, or new not in ACTING
def parse_command(text: str) -> str | None
def is_acting_call(name: str, impact: str, args: dict) -> bool
def reply(mode: str) -> str                          # e.g. "Guide mode. I'll point, you click."
def refused(mode: str) -> str                        # "Use the menu to switch to Drive. I can't do that by voice."

# sidecar/mode_api.py
router = APIRouter()
def configure(*, send: Callable[[dict], Awaitable[None]], stop_tasks: Callable[[], Awaitable[None]], audit: Callable[[], AuditLog]) -> None
async def change_mode(new: str, source: str) -> dict   # {"mode": str, "changed": bool, "allowed": bool, "reply": str}
```

- `parse_command`: whole utterance, case and outer punctuation ignored, at most 40 characters, a `?` anywhere means None. Shape: optional lead (`switch to`, `go to`, `turn on`, `enable`, `use`), optional `please` at either end, then `dry run` | `dry-run` | `dryrun` | `background` | `drive` | `guide`, then the word `mode`. "guide" or "drive" without "mode" is None.
- `GET /mode` -> `{"mode", "modes": list(MODES), "default"}`. `PUT /mode` body `{"mode": str, "source": str = "api"}`: 400 for an unknown mode or source; 403 with `refused(mode)` as detail when `may_set` is false; else `change_mode`.
- `change_mode`: no-op when unchanged (`changed: false`, still replies). Otherwise `store`, audit `mode_change` (`extra={"old", "new", "source"}`), send `{"type": "mode", "mode", "source"}`, and when the new mode is not acting, `await stop_tasks()`.
- `server.py`: `_events_only_subscribers` list beside `_event_subscribers`; `_events_stream` registers its queue in both and removes it from both; `async def _send_events_only(event)` puts on the events-only list. `stop_tasks` is a new `async def _stop_for_mode()`: when `_busy()` is true, `await _stop_for_live()` and then lift the STOP flag with the idle-safe clear the instant runner uses; when nothing runs, do nothing.
- Config: `agent.mode: drive`, `agent.background_wait_s: 20`, `agent.dry_run_max_steps: 12` in `config.yaml` (comments in the file's style) and the schema (`mode` enum of the four names, the numbers with minimum 0 and 1).
- `tests/conftest.py`: an autouse fixture that points `mode.path()` at a per-test temp directory, so no test reads the repo's `data/`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/test_mode.py
def test_normalize_unknown_is_dry_run()                 # "Drive", None, 3, "turbo" -> "dry_run"; each of MODES -> itself
def test_missing_file_means_the_configured_default()    # no file, agent.mode "background" -> "background"; key absent -> "drive"
def test_damaged_file_means_dry_run()                   # "", "{", '{"mode": "turbo"}', a directory in its place -> "dry_run"
def test_store_replaces_the_file()                      # after store("guide") the file parses; no temp file is left; store("x") raises
def test_auto_and_voice_cannot_raise()                  # may_set over every (mode, source) pair: the full table
def test_parse_command_table()                          # parametrized: ("guide mode","guide"), ("Switch to dry run mode.","dry_run"),
    # ("please turn on background mode","background"), ("drive mode please","drive"), ("dry-run mode","dry_run"),
    # None for: "guide", "drive to work", "what is guide mode?", "guide mode and open safari", "mode", "" and a 60-char string
def test_is_acting_call_table()                         # ("click","reversible",{}) True; ("screenshot","read",{}) False;
    # ("mcp_x_search","read",{}) True; ("unwatch_app","read",{}) True; ("watch_app","read",{"then_goal":"x"}) True;
    # ("watch_app","read",{}) False; ("finish","reversible",{}) False; ("batch_actions","reversible",{}) False

# tests/integration/test_mode_api.py
def test_get_mode_reports_the_default(sidecar_client)
def test_put_mode_stores_audits_and_sends_an_event(sidecar_client)   # mode event seen on the events-only list, not on _event_subscribers
def test_put_mode_refuses_voice_and_auto_for_acting_modes(sidecar_client)   # 403, mode unchanged
def test_put_unknown_mode_or_source_is_400(sidecar_client)
def test_switch_to_guide_stops_tasks_and_lifts_stop(sidecar_client)  # fake busy run with an open confirmation: stop called, confirmation declined, STOP flag clear after
def test_switch_between_acting_modes_stops_nothing(sidecar_client)
def test_unchanged_mode_sends_nothing(sidecar_client)
```

- [ ] **Step 2: Run** `python -m pytest tests/unit/test_mode.py tests/integration/test_mode_api.py -q -p no:cacheprovider` · Expected: FAIL (module missing).
- [ ] **Step 3: Implement** the two modules, the server wiring, config, schema, `--mode` (sets `cfg.raw["agent"]["mode"]`), and the conftest fixture.
- [ ] **Step 4: Run** the two files, then the full suite and ruff · Expected: PASS, only the 2 known failures.
- [ ] **Step 5: Commit** `feat(modes): the mode store, its rules and /mode`

---

### Task 2: The gate

**Files:**
- Modify: `aether/core/orchestrator.py` (`Agent.__init__`, `_execute_call`, `_try_fast_route` call site), `aether/tools/registry.py` (`AgentContext.mode`, `Registry.dispatch`), `aether/tools/desktop_tools.py` (`get_selected_text` handler), `sidecar/server.py` (`_run_agent_task`, the three `run_start` events)
- Test: `tests/unit/test_mode_gate.py`

**Interfaces:**
- Consumes: Task 1 `mode.*`.
- Produces:

```python
# aether/tools/registry.py
class AgentContext: mode: str | None = None          # None -> Registry.dispatch reads mode.current()
BACKSTOP = "ERROR: not done. Aether is in {label} mode."

# aether/core/orchestrator.py
class Agent:
    mode: str                                        # normalize(config.get("agent", "mode", default="drive")), read once in __init__; also copied to self.ctx.mode
    def _mode_gate(self, name: str, spec: ToolSpec, args: dict, desc: str, *, step: int, rid: str) -> CallOutcome | None
DRY_RESULT = "DRY RUN: would {desc}. Nothing was done."
DRY_WOULD_ASK = " It would ask you first."
GUIDE_RESULT = "Guide mode: nothing was done. Point at it with point_at and tell the user what to do."
```

- `_run_agent_task` writes `cfg.raw["agent"]["mode"] = mode.current(cfg)` with the other run settings, so a run keeps the mode it started with. The three `run_start` events (`server.py`) carry `"mode"`, and the audit `run_start` record gets `extra={"mode": ...}`.
- `_mode_gate` returns None in acting modes and for calls that are not acting (per-call impact from `self.policy.impact_of`). It is called in two spots in `_execute_call`: just before `make_tool` is handed to `_make_tool`, and after the file and shell hard blocks, before grants and confirmation. Dry-run: no dispatch, no confirmation, no grant; the result is `DRY_RESULT` plus `DRY_WOULD_ASK` when `requires_confirm(...)` or the rule-of-two check says it would ask. Guide: `GUIDE_RESULT`. Neither emits `tool_call`.
- `Registry.dispatch`: after the unknown-tool checks, `m = getattr(ctx, "mode", None) or mode.current()`; when `not mode.acts(m)` and `mode.is_acting_call(name, spec.impact, args)`, return `BACKSTOP.format(label=...)` without calling the handler.
- The fast route (`_try_fast_route`) is not tried when the mode is not acting.
- `get_selected_text`: the handler passes `copy_fallback=False` when the mode is not acting.

- [ ] **Step 1: Write the failing tests** (drive the real loop with the scripted-client helpers from `tests/unit/test_early_executor.py`; a recording fake for `registry.dispatch`)

```python
def test_no_acting_tool_reaches_a_handler_in_dry_run_or_guide()
    # every spec in build_default_registry() with is_acting_call(name, impact, {}) true, both modes:
    # through Agent._execute_call the recording dispatch is never called; through Registry.dispatch the handler is never called
def test_read_tools_still_run_in_both_modes()
def test_dry_run_result_text_and_would_ask()             # a destructive call -> DRY_RESULT + DRY_WOULD_ASK; confirm hook never called; no grant
def test_guide_result_text()
def test_hard_blocked_call_stays_blocked_in_dry_run()    # a file path outside the roots reports the block, not "would"
def test_make_tool_is_gated()
def test_batch_items_are_judged_one_by_one()             # [read item, click] in dry_run -> the read runs, the click is a would
def test_early_actions_meet_the_gate()                   # early_actions on, streamed click in dry_run -> not dispatched
def test_fast_route_is_skipped_when_not_acting()
def test_get_selected_text_does_not_copy_in_guide()      # copy_fallback False
def test_drive_and_background_are_untouched()            # same dispatches as before for a scripted reply
def test_run_keeps_the_mode_it_started_with()            # store changes mid-run -> agent.mode unchanged
def test_run_start_carries_the_mode()                    # event and audit record
def test_backstop_reads_the_store_when_the_context_has_no_mode()
```

- [ ] **Step 2: Run** · Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the file, the full suite, ruff · Expected: PASS, only the 2 known failures.
- [ ] **Step 5: Commit** `feat(modes): Dry-run and Guide cannot run a tool that changes anything`

---

### Task 3: What a dry run and a guide run tell the model and the user

**Files:**
- Modify: `aether/core/orchestrator.py` (`_mode_gate`, `_step_notes`, the step loop, the learning block at the end of `_run_async_inner`)
- Test: `tests/unit/test_dry_run.py`

**Interfaces:**
- Consumes: Task 2 `_mode_gate`, `Agent.mode`.
- Produces:

```python
@dataclass
class WouldStep: step: int; tool: str; description: str; would_ask: bool
class Agent:
    would_steps: list[WouldStep]
    def _dry_run_result(self, answer: str) -> str
DRY_NOTE = "Mode: Dry-run. Nothing you do is carried out. Plan as if each step worked, then finish with the steps."
GUIDE_NOTE = "Mode: Guide. You may not act. Answer, point with point_at, or start a guide with start_guide."
```

- Each dry-run would records a `WouldStep`, an audit `would_action` record (`tool`, `summary=description`, `extra={"would_ask"}`) and an event `{"type": "would_action", "step", "tool", "description", "would_ask"}`.
- `_step_notes` adds `DRY_NOTE` or `GUIDE_NOTE` (the same text every step, so the stable prompt placement is not disturbed; with `stable_prompt` off the system prompt gains exactly this line and nothing else changes for acting modes).
- A dry run stops after `agent.dry_run_max_steps` steps as if the model had finished. Its result is `_dry_run_result(answer)`: the answer, a blank line, `Aether would:` and a numbered list (`1. click 'Save' (button)`, with ` (would ask first)` where it applies), or `Aether would do nothing.` when the list is empty.
- No skill, memory trace or knowledge recipe is saved from a run whose mode is not acting.

- [ ] **Step 1: Write the failing tests**

```python
def test_would_steps_are_recorded_audited_and_emitted()
def test_result_lists_the_would_steps_in_order()
def test_result_with_no_steps()
def test_dry_run_stops_at_the_step_limit()               # dry_run_max_steps 2, the model never finishes -> 2 model calls, result has the list
def test_nothing_is_learned_from_a_dry_run()             # memory.store_task_trace, skills.distill_from_trace, _record_pack_learning not called
def test_nothing_is_learned_from_a_guide_run()
def test_the_model_is_told_the_mode()                    # request payload contains DRY_NOTE / GUIDE_NOTE; drive adds nothing
def test_batch_of_three_in_dry_run_gives_three_steps()
```

- [ ] **Step 2: Run** · Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the file, `tests/unit/test_stable_prompt.py`, the full suite, ruff · Expected: PASS.
- [ ] **Step 5: Commit** `feat(modes): a dry run ends with the list of what it would do`

---

### Task 4: Every other way in honors the mode

**Files:**
- Modify: `sidecar/instant_api.py`, `sidecar/mcp_server.py`, `sidecar/server.py` (direct skill replay, the realtime `do_task` entry), `sidecar/fleet_api.py`
- Test: `tests/integration/test_mode_entry_points.py`

**Interfaces:**
- Consumes: `mode.current`, `mode.acts`, `mode.is_acting_call`, `registry.BACKSTOP`.
- Produces: `MODE_409 = "Aether is in {label} mode. Switch to Background or Drive to do this."` (in `sidecar/mode_api.py`).

- Instant runner: `try_run` returns None before planning when the mode is not acting. In `background` it dispatches with a context whose mode is `drive` (instant commands act at once).
- `/mcp` tool call: an acting tool in a non-acting mode returns an error result (`isError` true) with the backstop text; the handler is not called.
- `POST /skills/{id}/replay` in direct mode, `POST /fleet/spawn`, `POST /fleet/{id}/send`: 409 with `MODE_409` in a non-acting mode, before anything else happens (no confirmation is asked).
- Live tasks and the realtime `do_task` run go through `_run_agent_task` and so carry the mode: prove it with a test for each; fix the entry if one does not.

- [ ] **Step 1: Write the failing tests**

```python
def test_instant_runner_declines_in_dry_run_and_guide()   # opt-in runner with fakes: try_run -> None, nothing dispatched; /run then takes the model path
def test_instant_command_acts_at_once_in_background()     # dispatched, context mode "drive"
def test_mcp_refuses_an_acting_tool_in_guide()            # click -> isError, handler not called; screenshot still works
def test_direct_skill_replay_is_409_in_dry_run()          # no confirmation asked, nothing dispatched
def test_fleet_spawn_and_send_are_409_in_guide()
def test_live_task_runs_in_the_stored_mode()              # dry_run: a Live do_task ends with the would list and dispatches nothing
def test_realtime_task_runs_in_the_stored_mode()
def test_all_entry_points_act_in_drive()                  # unchanged behavior, one assertion per entry
```

- [ ] **Step 2: Run** · Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the file, `tests/integration/test_instant_api.py`, `tests/unit/test_mcp_server.py`, `tests/security/test_skill_replay.py`, the full suite, ruff · Expected: PASS.
- [ ] **Step 5: Commit** `feat(modes): instant commands, MCP, skill replay and fleet honor the mode`

---

### Task 5: Changing the mode by text or voice

**Files:**
- Modify: `sidecar/server.py` (`RunRequest.origin`, the `/run` handler), `aether/live/session.py`, `aether/live/brain.py` (only if `Turn` needs a field), `sidecar/live_api.py` (`LiveDeps.set_mode`, the wake start text)
- Test: `tests/integration/test_mode_commands.py`, `tests/unit/test_live_mode_commands.py`

**Interfaces:**
- Consumes: `mode.parse_command`, `mode_api.change_mode`.
- Produces:

```python
# sidecar/server.py
class RunRequest: origin: Literal["typed", "spoken", "auto"] = "typed"
ORIGIN_SOURCE = {"typed": "typed", "spoken": "voice", "auto": "auto"}

# aether/live/session.py
class LiveDeps: set_mode: Callable[[str, str], Awaitable[dict]] | None = None   # (mode, source) -> change_mode's dict
```

- `/run`: right after auth and the empty-goal check, before the instant hook, the rate limits and the run gate: `m = mode.parse_command(goal)`; if set, `await change_mode(m, ORIGIN_SOURCE[body.origin])` and answer as a finished run with no agent: `run_start` and `done` (`"instant": true`, `"label": LABELS[...]`, `result` = the reply, never empty), streamed or JSON as the request asks. It works while another run is active and creates no session.
- Live: a turn whose text is a mode command is handled before the busy checks that turn instant commands away, and also for text that arrives late (where stop and end phrases are caught today). Source is `typed` only for a turn the user typed into Live; a spoken turn and the first words after the wake word are `voice`. The model is not asked to act: the session passes the turn to the brain with a note (`"Aether is now in Guide mode. Say so in one short sentence."`, or for a refused switch `"Switching to Drive is not allowed by voice. Tell the user to use the menu."`), and `live.state` is emitted with the mode label as `detail`.
- `do_task(goal)` in Live with a goal that is a mode command: `set_mode(m, "auto")`, the tool output is the reply or the refusal, and no task starts.

- [ ] **Step 1: Write the failing tests**

```python
# tests/integration/test_mode_commands.py
def test_run_with_a_mode_command_changes_the_mode_and_starts_no_agent(sidecar_client)   # stream and JSON
def test_mode_command_works_while_a_run_is_active(sidecar_client)       # no 409; the run is stopped when the new mode is guide
def test_spoken_origin_cannot_raise(sidecar_client)                     # origin spoken, "drive mode" -> mode unchanged, result is the refusal
def test_auto_origin_cannot_raise(sidecar_client)
def test_typed_origin_can_raise(sidecar_client)
def test_mode_command_is_seen_with_careful_and_with_fast_router_off(sidecar_client)
def test_unknown_origin_is_422(sidecar_client)

# tests/unit/test_live_mode_commands.py   (the Rig from tests/unit/test_live_session.py)
def test_spoken_guide_mode_switches_and_tells_the_brain()
def test_spoken_drive_mode_is_refused_and_the_brain_is_told()
def test_typed_drive_mode_in_live_is_allowed()
def test_wake_words_count_as_spoken()                   # start text "drive mode" from the wake word -> refused
def test_mode_command_during_a_running_task()           # handled, not queued behind the task
def test_late_text_mode_command()                       # realtime late text "dry run mode" -> switched
def test_do_task_goal_cannot_raise_the_mode()           # do_task("drive mode") -> refusal text, no task, mode unchanged
def test_do_task_goal_can_lower_the_mode()
```

- [ ] **Step 2: Run** · Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the two files, `tests/unit/test_live_session.py`, `tests/unit/test_live_instant.py`, `tests/integration/test_live_api.py`, the full suite, ruff · Expected: PASS.
- [ ] **Step 5: Commit** `feat(modes): say or type the mode; only typing can raise it`

---

### Task 6: Guide tasks start a guide session

**Files:**
- Modify: `sidecar/guide_api.py`, `aether/core/orchestrator.py` (`_schemas`, `_execute_call`), `aether/tools/registry.py` or `desktop_tools.py` (the `start_guide` spec), `sidecar/server.py` (`_run_agent_task` sets the hook)
- Test: `tests/unit/test_guide_mode.py`, `tests/integration/test_guide_api_split.py`

**Interfaces:**
- Consumes: Task 2 gate, Task 3 `GUIDE_NOTE`.
- Produces:

```python
# sidecar/guide_api.py
class GuideError(Exception): status: int; detail: str
async def begin_guide(goal: str) -> dict            # the old endpoint body; raises GuideError; start_guide wraps it in HTTPException

# aether/core/orchestrator.py
class Agent:
    start_guide_async: Callable[[str], Awaitable[dict]] | None = None
    async def _start_guide(self, args: dict, *, step: int) -> CallOutcome
```

- A `start_guide` tool spec (`{"goal": string}`, impact `read`) is registered; its plain handler returns `ERROR: start_guide only works inside a Guide mode task.` `_schemas()` offers it only when `self.mode == "guide"` and the hook is set; `/mcp` does not expose it.
- `_execute_call` handles `start_guide` where it handles `ask_user` and `point_at`: outside Guide mode or without the hook it returns the handler's error text. On success the outcome is `finished=True` with `Guiding you: N steps.`; a `GuideError` gives `ERROR: could not start the guide: <detail>` and the run goes on.
- `_run_agent_task` sets `agent.start_guide_async = guide_api.begin_guide`.
- The endpoint's behavior and status codes do not change.

- [ ] **Step 1: Write the failing tests**

```python
def test_endpoint_behaves_as_before()                   # 200 body, 400, 422 and 502 cases through begin_guide + wrapper
def test_start_guide_is_offered_only_in_guide_mode()
def test_start_guide_ends_the_run_with_the_step_count()
def test_start_guide_failure_lets_the_run_continue()
def test_start_guide_outside_guide_mode_is_refused()
def test_guide_starts_right_after_a_switch()            # busy run, change_mode("guide","menu"), then begin_guide: the session is not ended by STOP
def test_no_hook_no_tool()                              # command-line agent in guide mode: not offered
```

- [ ] **Step 2: Run** · Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the files, `tests/unit/test_guide.py`, the full suite, ruff · Expected: PASS.
- [ ] **Step 5: Commit** `feat(modes): a task in Guide mode starts a guide session`

---

### Task 7: Background: quiet first, borrow when idle

**Files:**
- Modify: `aether/effectors/executor.py`, `aether/effectors/apps.py`, `aether/effectors/system.py`, `aether/effectors/windows.py`, `aether/effectors/targeting.py`, `aether/tools/registry.py` (handlers, `AgentContext`, `Registry.dispatch`), `aether/tools/desktop_tools.py`, `aether/tools/targeting_tools.py`, `aether/tools/computer_use.py`, `aether/core/orchestrator.py` (build the borrower for a background run), `sidecar/mcp_server.py`, `sidecar/server.py` (direct replay)
- Test: `tests/unit/test_background_borrow.py`, `tests/unit/test_background_tools.py`

**Interfaces:**
- Produces:

```python
# aether/effectors/executor.py
class Busy(RuntimeError): ...        # str(e) == BUSY_TEXT
class NoWorkingApp(RuntimeError): ...  # str(e) == NO_APP_TEXT
BUSY_TEXT = "ERROR: not done. You were using the Mac, and Background mode does not take the pointer from you."
NO_APP_TEXT = "ERROR: not done. Background mode does not know which app this is for."
class Borrower:
    def __init__(self, *, wait_s: float, notify: Callable[[str, str], None] | None = None,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> None
    working_app: dict | None                                   # {"name", "pid", "bundle"}
    def set_working_app(self, app: dict | None) -> None
    def run(self, fn: Callable[[], T], *, needs_app: bool = True, restore_pointer: bool = True) -> T
def borrow(ctx, fn: Callable[[], T], *, needs_app: bool = True, restore_pointer: bool = True) -> T

# aether/tools/registry.py
class AgentContext: borrower: "executor.Borrower | None" = None
```

- `borrow`: with no borrower on the context it is exactly today's `with HID_LOCK: return fn()`. With one it calls `Borrower.run`.
- `Borrower.run`, under `HID_LOCK`: raise `NoWorkingApp` when `needs_app` and there is none. Wait until the user is idle, polling every 0.1 s, for at most `wait_s`; while waiting call `notify("paused", "Waiting for you to pause")` once; `stop_ctl.check()` each poll; on timeout raise `Busy`. Then `notify("working", "Borrowing your pointer")`, remember the front app and `screen.cursor_position()`, bring the working app forward if it is not in front, run `fn`, bring the remembered app back, and (when `restore_pointer`) move the pointer back with `input.move`. The restore steps run in a `finally`.
- Idle rule: `user_idle_seconds() >= IDLE_THRESHOLD_SEC`, or (the user was idle at this borrower's last borrow and `abs(user_idle_seconds() - seconds_since_own_last_input) <= 0.25`).
- `Registry.dispatch` returns `str(e)` for `Busy` and `NoWorkingApp` (not "ERROR running ...").
- A run in `background` gets `Borrower(wait_s=agent.background_wait_s)` with the front app at run start as its working app. `/mcp` and direct skill replay build `Borrower(wait_s=0)` per call when the stored mode is `background`. Instant commands never get one.
- Every place that posts real input uses `borrow`: the `HID_LOCK` sites in `registry.py` (`_h_click`, `_h_type_text` twice, `_h_press_key`), `desktop_tools.py` (`_h_scroll`, `_h_drag`, `_h_hover`: `restore_pointer=False` for hover), `targeting_tools.py` (`_click_point`), `effectors/targeting.py` (`click_element`), `computer_use.py`, the native-effector branches, and `get_selected_text`'s copy fallback.
- Quiet first stays as the handlers have it (element by index or name, `app=`, menu items, setting a value). `_background_click` and `click_element` use the borrower in place of `focused_action` when there is one.
- Working app: set by `open_app`, `focus_window` and any call with `app=` (`accessibility.resolve_app`).
- In a background run `open_app`, `open_path` and `open_url` open without activating (`open -g`) and wait for the app to be running; `focus_window` raises the window without activating its app. `finder_go_to`, `safari_open_url`, `mail_compose`, `browser_attach`, `run_applescript` and the AppleScript menu fallback run inside `borrow(..., needs_app=False)`.
- Drive (no borrower) is byte for byte today's behavior, including `focused_action`'s refusal.

- [ ] **Step 1: Write the failing tests** (patch `user_idle_seconds`, `_activate`, `frontmost_app`, `cursor_position`, `input.move`; injected clock and sleep)

```python
# tests/unit/test_background_borrow.py
def test_no_borrower_is_todays_path()
def test_idle_user_is_borrowed_at_once_and_everything_is_put_back()    # order: activate working app, fn, activate previous app, move pointer back
def test_wait_then_borrow()                              # idle after 3 s of polling -> runs; notify("paused", ...) once, then ("working", ...)
def test_wait_restarts_when_the_user_moves()             # idle 1.5 s, activity, idle again -> fn runs only after a full 2 s; nothing posted before
def test_gives_up_after_wait_s()                         # raises Busy, str == BUSY_TEXT, fn never called
def test_stop_ends_a_wait()                              # STOP during the wait -> StopRequested at the next poll, fn never called
def test_no_working_app_is_refused()
def test_own_input_does_not_count_as_the_user()          # second borrow 0.5 s after the first, idle time == time since own input -> no wait
def test_real_activity_after_own_input_still_waits()
def test_restore_runs_when_fn_raises()
def test_hover_leaves_the_pointer()
def test_wait_zero_refuses_at_once()

# tests/unit/test_background_tools.py
def test_every_hid_site_goes_through_borrow()            # parametrized over click-at-point, type_text, press_key, scroll, drag, hover, click_text, click_element fallback, computer_use_step
def test_ax_routes_do_not_borrow()                       # click by element index, type_text with app + element_index, menu_item
def test_busy_text_reaches_the_model_unchanged()         # Registry.dispatch returns BUSY_TEXT
def test_open_app_does_not_activate_in_background_and_sets_the_working_app()
def test_app_argument_sets_the_working_app()
def test_scripts_that_activate_borrow_as_one_action()
def test_mcp_and_replay_never_wait()                     # stored mode background, user active -> immediate BUSY_TEXT
def test_drive_run_has_no_borrower()
```

- [ ] **Step 2: Run** · Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the files, `tests/unit/test_executor.py`, `tests/unit/test_background_actions.py`, `tests/unit/test_targeting.py`, `tests/unit/test_desktop_tools.py`, `tests/unit/test_settle.py`, the full suite, ruff · Expected: PASS.
- [ ] **Step 5: Commit** `feat(modes): Background borrows the pointer only when you are idle`

---

### Task 8: The companion feed

**Files:**
- Create: `sidecar/companion.py`
- Modify: `aether/tools/registry.py` (`AgentContext.announce`, `AgentContext.notify`, helpers; handlers call `announce`), `aether/tools/desktop_tools.py`, `aether/tools/targeting_tools.py`, `aether/effectors/targeting.py`, `aether/core/orchestrator.py` (wire `announce`/`notify`, would targets), `sidecar/hud_bridge.py`, `sidecar/server.py` (`_run_agent_task`, `_events_stream`), `sidecar/confirmation.py`, `sidecar/questions.py`, `sidecar/instant_api.py`, `sidecar/guide_api.py`, `sidecar/talk_api.py`
- Test: `tests/unit/test_companion_feed.py`, `tests/unit/test_announce.py`, `tests/integration/test_companion_events.py`

**Interfaces:**
- Consumes: Task 1 events-only list and `_send_events_only`; Task 3 would events; Task 7 `Borrower(notify=...)`.
- Produces:

```python
# aether/tools/registry.py
class AgentContext:
    announce: Callable[[dict | None], None] | None = None     # target dict or None
    notify: Callable[[str, str], None] | None = None          # (state, label)
def announce(ctx, x: float | None = None, y: float | None = None, w: float = 0.0, h: float = 0.0) -> None
    # safe on any context; builds {"x","y","w","h"} (x, y = centre, global screen points) or None when x is None

# sidecar/companion.py
STATES = ("idle", "thinking", "working", "waiting", "paused", "error", "done")
class CompanionFeed:
    def __init__(self, *, send: Callable[[dict], None], mode: Callable[[], str]) -> None
    def run_started(self, run_id: str, mode: str) -> None
    def run_event(self, run_id: str, event: dict) -> None      # tool_call, action_target, would_action, tool_result, pointer, companion_notice
    def waiting(self, run_id: str | None, on: bool, label: str = "") -> None
    def run_ended(self, run_id: str, status: str) -> None      # "done" | "error" | "stopped"
    def instant(self, label: str, target: dict | None = None) -> None
    def pointing(self, targets: list[dict]) -> None
    def snapshot(self) -> dict                                  # the last event sent, or an idle one
def configure(*, send: Callable[[dict], None]) -> None
def feed() -> CompanionFeed
def label_for(description: str, *, would: bool = False) -> str   # first letter upper case; "Would " + lower-case description when would
```

- Event sent: `{"type": "companion", "seq": int, "state", "label", "target": {"x","y","w","h"} | None, "would": bool, "mode", "run_id" | None}`; `seq` rises by one per event from 1.
- The agent sets `ctx.announce` and `ctx.notify`; both emit run events (`action_target` with `step`, `tool`, `description`, `target`; `companion_notice` with `state`, `label`) through `Agent._emit`. A background run's borrower gets `notify=ctx.notify`.
- Handlers call `announce(ctx, x, y, w, h)` right before they act, once they know where: click by point or by element (the element's frame), `click_text`, `click_mark`, `click_described`, `click_element`, `drag` (its start), `scroll` and `hover` (their point), `menu_item` and background clicks where a frame is known. `type_text` and `press_key` announce the focused element's frame when it can be read cheaply, else nothing.
- Dry-run: `_mode_gate` resolves a target without acting where it can (name or index, a point, a mark; never a model call) and emits `action_target` with `"would": true`.
- State rules: `run_started` → `thinking`. `tool_call` → `working` with `label_for(description)` and no target. `action_target` → `working` with the target (and `would`). `would_action` → `working`, `would: true`. `tool_result` → `thinking`. `companion_notice` → its state and label. `waiting(on=True)` → `waiting`; `waiting(on=False)` → `thinking` if that run is still active. `run_ended`: `done` / `error` / `idle` for stopped; ignored while another run is still active except that it leaves the active set. `instant(label, target)` → `working`, then `done`. `pointing(targets)` → `working` with the first target and its label. `pointer` run events go to `pointing`.
- Feeding, each exactly once per happening and never by watching `_broadcast`: `patch_agent_for_sidecar`'s `emit` (hop to the loop with `call_soon_threadsafe`); `_run_agent_task` start and end; `confirmation._request` and `questions.request_answer` (open at the start, close in their `finally`); the instant runner after a command ran (target: the pointer for pointer commands); `guide_api._emit` for `guide_step`; the `/talk` pointer reply.
- `_events_stream` first yields the current `mode` event and `feed().snapshot()`, then streams as today plus the events-only list.

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/test_companion_feed.py
def test_a_run_goes_thinking_working_thinking_done()
def test_action_target_carries_the_centre_and_size()
def test_would_events_are_marked_and_labelled()          # label "Would click 'Save' (button)"
def test_waiting_opens_and_closes()                      # confirm opens -> waiting; closes -> thinking; closes after the run ended -> nothing
def test_paused_notice_from_background()
def test_stopped_run_goes_idle_error_run_goes_error()
def test_two_runs_last_event_wins_and_idle_only_when_both_ended()
def test_instant_is_working_then_done()
def test_pointing_uses_the_first_target()
def test_seq_rises_by_one_and_snapshot_is_the_last_event()
def test_label_for()                                     # "click 'Save'" -> "Click 'Save'"; would -> "Would click 'Save'"

# tests/unit/test_announce.py
def test_announce_is_safe_without_a_hook()               # object() context, None hook
def test_click_announces_before_it_posts()               # recording announce and fake input: order
def test_element_click_announces_the_frame()
def test_typing_without_a_known_field_announces_nothing()
def test_dry_run_announces_a_would_target_without_acting()
def test_dry_run_never_calls_the_vision_locator()

# tests/integration/test_companion_events.py
def test_events_stream_starts_with_mode_and_snapshot()   # drive server._events_stream() directly
def test_companion_events_reach_events_only()            # not _event_subscribers, not a run's SSE queue
def test_a_streamed_run_feeds_each_event_once()          # stub Agent emitting 3 tool_calls -> exactly 3 working events
def test_live_task_feeds_the_companion()
def test_instant_command_feeds_the_companion()
def test_confirmation_and_question_feed_waiting()
```

- [ ] **Step 2: Run** · Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the files, `tests/unit/test_events_stream.py`, `tests/integration/test_sidecar.py`, `tests/integration/test_live_api.py`, the full suite, ruff · Expected: PASS.
- [ ] **Step 5: Commit** `feat(companion): one event stream that says what Aether is doing and where`

---

### Task 9: Swift: modes, events and the companion's logic

**Files:**
- Create: `macos/Aether/Sources/Aether/Companion/AgentMode.swift`, `Companion/CompanionModel.swift`, `macos/Aether/Tests/AetherTests/CompanionTests.swift`
- Modify: `macos/Aether/Sources/Aether/Core/OrchestratorClient.swift` (`SidecarEvent`, `subscribeEvents`, `RunOptions`, `streamRun`, mode calls), `macos/Aether/Tests/AetherTests/AetherSmokeTests.swift` (parse tests)

**Interfaces:**
- Consumes: Task 1 `/mode`, Task 5 `origin`, Task 8 `companion` and `mode` events.
- Produces:

```swift
enum AgentMode: String, CaseIterable { case dryRun = "dry_run", background, drive, guide
    var label: String; var blurb: String; var acts: Bool }
enum ModeCommand { static func parse(_ text: String) -> AgentMode? }      // same phrases as mode.parse_command
enum GoalOrigin: String { case typed, spoken, auto
    var modeSource: String }                                              // "typed", "voice", "auto"
enum CompanionState: String { case idle, listening, thinking, working, waiting, paused, error, done }
struct CompanionEvent: Equatable { let seq: Int; let state: CompanionState; let label: String
    let target: CGRect?; let would: Bool; let mode: AgentMode?; let runId: String?
    init?(json: [String: Any]) }                                          // target: centre x,y + w,h -> CGRect in global top-left points
struct CompanionDisplay: Equatable { let state: CompanionState; let label: String; let tip: CGPoint; let atRest: Bool; let would: Bool }
struct CompanionModel {
    init(rest: CGPoint)
    mutating func apply(_ event: CompanionEvent, now: TimeInterval)
    mutating func setListening(_ on: Bool, now: TimeInterval)
    mutating func setRest(_ point: CGPoint)
    mutating func streamReconnected()
    mutating func tick(now: TimeInterval)
    var display: CompanionDisplay { get }
    static func cut(_ label: String, to limit: Int = 28) -> String        // longer text ends with "…"
    static func flightDuration(distance: CGFloat) -> TimeInterval         // 0.25 ... 0.5
}
// SidecarEvent gains:
case companion(CompanionEvent)
case modeChanged(AgentMode, source: String)
case runRequest(goal: String, source: String?, guideId: String?)          // replaces runRequest(goal:)
// OrchestratorClient gains:
func getMode() async throws -> AgentMode
func setMode(_ mode: AgentMode, source: String) async throws -> AgentMode // 403 -> throws ModeError.refused(String)
// RunOptions gains: var origin: GoalOrigin = .typed   (sent as "origin")
```

- Model rules: events with `seq` not above the last seen are dropped; `streamReconnected()` forgets the last `seq`. Shown state by priority: waiting, error, working or paused, thinking, listening, done, idle (listening comes from `setListening`, never from the feed). `error` and `done` turn into `idle` 4 s after they arrived (`tick`). The tip is the target's centre while a target is shown; an event with no target keeps the last tip; 2 s after the feed last said `done`, `error` or `idle`, the tip returns to the rest point. Labels are cut to 28 characters.
- `subscribeEvents` forwards `companion` and `mode` and keeps forwarding what it forwards today; `run_request` keeps its `source` and `guide_id`.

- [ ] **Step 1: Write the failing tests** (`CompanionTests.swift`; times are passed in, nothing sleeps)

```swift
func testModeCommandTable()                 // the same table as tests/unit/test_mode.py::test_parse_command_table
func testOriginSources()
func testCompanionEventParses()             // centre 812,440 size 64x22 -> rect origin 780,429; missing target -> nil; unknown state -> nil
func testOldSequenceIsDropped()
func testSequenceStartsOverOnReconnect()
func testPriorityWaitingBeatsListening()
func testListeningShowsWhenNothingStrongerIsShown()   // feed idle or done -> listening; feed thinking or working -> not listening
func testErrorAndDoneExpireAfterFourSeconds()
func testTipFollowsTargetsAndKeepsItsPlaceWithoutOne()
func testTipReturnsToRestTwoSecondsAfterTheRunEnds()
func testWouldIsCarriedToTheDisplay()
func testLabelIsCutTo28()
func testFlightDurationBounds()
func testRestPointChangeMovesAnIdleCompanion()
// AetherSmokeTests.swift, SidecarEventParseTests:
func testParsesCompanionAndModeEvents()
func testRunRequestKeepsSourceAndGuideId()
```

- [ ] **Step 2: Implement.** There is no local Swift toolchain: read the neighbouring code for the exact patterns (`OverlayTarget.init?(json:)`, the `parse` switch, `postJSON`), add a small PUT helper next to `postJSON`, and keep every new type free of AppKit views.
- [ ] **Step 3: Check by reading** that every `switch` over `SidecarEvent` in the app still compiles with the new and changed cases (`grep -rn "runRequest" macos/`), and that the test file only uses `@testable import Aether` types.
- [ ] **Step 4: Commit** `feat(companion): the app's mode and companion logic`

---

### Task 10: Swift: the companion on screen, the switch in the menu

**Files:**
- Create: `macos/Aether/Sources/Aether/Companion/CompanionController.swift`, `Companion/CompanionView.swift`, `Companion/ModeMenu.swift`
- Modify: `macos/Aether/Sources/Aether/AppState.swift`, `AetherApp.swift`, `HUD/HUDPanel.swift`, `HUD/HUDView.swift`, `Overlay/OverlayController.swift`, `Core/Config.swift` (the defaults key), `macos/Aether/Tests/AetherTests/CompanionTests.swift`

**Interfaces:**
- Consumes: Task 9 types and client calls.
- Produces:

```swift
@MainActor final class CompanionController {
    init(); var isVisible: Bool { get set }               // saved under UserDefaults key "companion.visible", default true
    func render(_ display: CompanionDisplay, mode: AgentMode)
    func hide() }
struct ModeMenu: View                                       // four-way control + one blurb line + "Show companion" toggle
// AppState gains:
@Published var mode: AgentMode
func setMode(_ mode: AgentMode, source: String)
func submitGoal(_ goal: String, chatSession: String? = nil, origin: GoalOrigin = .typed, observer: ...)
nonisolated static func handoffNeedsPrompt(mode: AgentMode, guideId: String?) -> Bool
nonisolated static func companionListening(pttHeld: Bool, talkHeld: Bool, recording: Bool, live: LiveState) -> Bool
// HUDPanel gains: var frame: CGRect? { get }
// OverlayController gains: var fliesArrow: Bool   (false while the companion is visible)
```

- Panels: one per screen, made when first needed, like the overlay's (`ignoresMouseEvents`, `.canJoinAllSpaces`, `sharingType = .none`), at a level above normal windows. The marker is drawn on the screen that holds the tip. Flight uses `CompanionModel.flightDuration`; with Reduce Motion it fades in at the target. A ripple on landing. The look of each state is the builder's.
- AppState: owns a `CompanionModel` and the controller; feeds `.companion` events, `setListening(companionListening(...))` whenever those inputs change, `streamReconnected()` when `subscribeEvents` reconnects, a 0.5 s timer for `tick`, and the rest point from `HUDPanel.frame` (just below its lower left corner; top right of the main screen when unknown). Loads the mode with `getMode()` in `bootstrap()` and follows `.modeChanged`.
- Mode commands: `submitGoal` and `routeSpokenText` check `ModeCommand.parse` first (in `routeSpokenText` before the open confirmation, question and guide get the words) and call `setMode(_, source: origin.modeSource)`; a refusal is shown with `showStatus` and spoken when the request was spoken. `routeSpokenText` passes `origin: .spoken`; `.runRequest` passes `.auto`.
- Handoff: on `.runRequest` with a `guideId` while the mode does not act, the app asks "Switch modes to let Aether do it?" with Background, Drive and Cancel (reuse the question panel), sets the mode with source `menu` on a choice and then runs the goal; otherwise it runs as today.
- Menu: `ModeMenu` sits in the `MenuBarExtra` content above the divider before STOP. While `client.isRunning` and the selected mode acts, it shows "Applies to the next task".
- Status panel: shows the mode's label when the mode is not Drive.
- Overlay: `fliesArrow` is false while the companion is visible, so only the companion flies; rings, boxes and labels are drawn as today.

- [ ] **Step 1: Write the failing tests** (add to `CompanionTests.swift`)

```swift
func testHandoffNeedsPromptOnlyWhenTheModeDoesNotAct()
func testHandoffWithoutGuideIdNeverPrompts()
func testCompanionListeningTable()          // PTT held, talk held, recording, Live hearing/listening -> true; Live off and nothing held -> false
```

- [ ] **Step 2: Implement.** Follow `OverlayController` for panels and `LiveMenu` for the menu view.
- [ ] **Step 3: Check by reading**: every call site of `submitGoal` still compiles (the new parameter has a default); `overlay.isShowing` users (`stopController.isActive`, `hints.isBusy`) are not affected by the companion being visible.
- [ ] **Step 4: Commit** `feat(companion): the companion on screen and the mode switch in the menu`

---

### Task 11: The guide for people

**Files:**
- Create: `docs/COMPANION.md`
- Modify: `README.md` (feature table row), `docs/LIVE.md` (the paragraph that says steps do not show), `docs/SPEED.md` (instant commands and the modes), `sidecar/README.md` (the `companion` and `mode` events, `/mode`, `origin`)

- `docs/COMPANION.md`: what the companion shows (states, labels, where it rests, hiding it); the four modes with what each does and never does; how to switch (menu, typed, voice and why voice can only lower); what stops when you switch; Background in plain words (what borrowing is, the 20 s wait, the working app, what still needs Drive); Dry-run's limits (it plans only as far as it can see); Guide inside Live; the config keys; a real-Mac checklist of at least 12 numbered steps covering each mode, the borrow, STOP during a wait, a second display, Reduce Motion, hiding the companion while a confirmation is open, and a screenshot that must not show the companion.
- Every statement is checked against the code as built (state names, texts, defaults, endpoint shapes).

- [ ] **Step 1: Write the docs.**
- [ ] **Step 2: Check** `grep -n "—" docs/COMPANION.md` prints nothing; every config key and endpoint named exists in the code (`grep`).
- [ ] **Step 3: Commit** `docs(companion): user guide for the companion and the four modes`
