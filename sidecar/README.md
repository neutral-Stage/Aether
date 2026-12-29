# Aether Python Sidecar

The sidecar exposes the Phase 2 Python agent loop over HTTP so the native Swift shell can own UX (HUD, voice, permissions) while reusing tools, routing, and memory unchanged.

## Install

From the repo root (with the main venv active):

```bash
pip install -r requirements.txt
pip install -r requirements-sidecar.txt
```

Export tool schemas (once, or after registry changes):

```bash
python scripts/export_tool_schemas.py
```

## Run

```bash
# From repo root
python -m sidecar.server
```

Default bind: `http://127.0.0.1:8765`

## Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/health` | Liveness probe |
| GET | `/status` | Current run + world snapshot |
| GET | `/tools/schemas` | Tool manifest (`shared/tool_schemas/`) |
| POST | `/run` | Start agent (`{"goal":"..."}`); SSE when `stream: true` |
| POST | `/stop` | Global STOP (mirrors Python `stop_ctl`) |
| POST | `/stt` | Transcribe base64 WAV (`{"audio_base64":"..."}`) |
| GET | `/mode` | The [mode](../docs/COMPANION.md) in effect |
| PUT | `/mode` | Change the mode |
| GET | `/events` | Stream of events that belong to no one request, with `mode` and `companion` |

### Example

```bash
curl -s http://127.0.0.1:8765/health

curl -N -X POST http://127.0.0.1:8765/run \
  -H 'Content-Type: application/json' \
  -H 'Accept: text/event-stream' \
  -d '{"goal":"Open Finder","stream":true,"local_only":false}'

curl -X POST http://127.0.0.1:8765/stop
```

## Mode

`GET /mode` answers:

```json
{"mode": "drive", "modes": ["dry_run", "background", "drive", "guide"], "default": "drive"}
```

`default` is `agent.mode` from the config, read when the sidecar started.

`PUT /mode` takes `{"mode": "guide", "source": "menu"}`. `source` is `menu`,
`typed`, `voice`, `auto` or `api` (the default). It answers:

```json
{"mode": "guide", "changed": true, "allowed": true, "reply": "Guide mode. I'll point, you click."}
```

- Only `menu`, `typed` and `api` may set `background` or `drive`. `voice` and
  `auto` may only set `dry_run` or `guide`. Otherwise the answer is HTTP 403, and
  the error message says to use the menu. Asking for the mode that is already in
  effect is never refused.
- An unknown mode or source is HTTP 400.
- A change to `dry_run` or `guide` stops what is running, if a run is active.
- In `dry_run` and `guide`, `POST /fleet/spawn`, `POST /fleet/{id}/send` and
  `POST /skills/{id}/replay` without `via_orchestrator` answer HTTP 409.

`POST /run` takes `origin`: `typed`, `spoken` or `auto`. Absent means `typed`. It
matters when the goal is a mode command such as "guide mode": `spoken` and `auto`
cannot set `background` or `drive`. A client that sends speech or text written by
a model must say so. A refused command through `/run` answers 200 with the
refusal as its result. The answer to a mode command (the JSON, or the `done`
event) also has `mode`, the mode in effect, `allowed` and `changed`.

## Events on `/events`

A new listener first gets a `mode` event and the latest `companion` event
(`seq` 0 when there was none). After that, a `mode` event follows each change:

```json
{"type": "mode", "mode": "guide", "source": "menu"}
```

A `companion` event says what Aether does and where. These go out only on
`/events`:

```json
{"type": "companion", "seq": 3, "state": "working", "label": "Click 'Save' (button)", "target": {"x": 812.0, "y": 440.0, "w": 64.0, "h": 22.0}, "would": false, "mode": "background", "run_id": "3f2a9c1b7d10"}
```

- `state` is `idle`, `thinking`, `working`, `waiting`, `paused`, `error` or `done`.
- `seq` rises by one per event and starts again when the sidecar restarts. Drop
  an event that is not newer than the last on the same connection.
- `x`, `y` is the centre of the target, in global screen points from the top left
  of the main display. `w` and `h` are 0 when only a point is known. A `target`
  of `null` on `working` means the place is not known.
- `would` is true in a dry run. `mode` is that of the run. `run_id` is `null` for
  what belongs to no run.

## SSE event types

- `run_start` — `{run_id, goal}`
- `hud` — `{goal, step, status, last_action, ...}`
- `say` — `{text}` (Swift TTS should speak this)
- `done` — `{result, world}`
- `error` — `{message}`
- `stopped` — user STOP

Every event of a run carries its `run_id` (`stopped` lists the runs it stopped in `run_ids`).
The stream of `POST /run` sends that run's events and what belongs to no run. It ends on that
run's `done` or `error`, or on a `stopped` that names it. Another run's events are not on it.
`GET /events` sends the events of every run.

## MLX / local ML hooks

Configure `configs/router.yaml` and `config.yaml` as in Phase 2. The sidecar does not duplicate ML logic — it loads the same `Agent` class as `python run.py`.

Optional future flag: `voice.stt: mlx` (not implemented in Phase 3; use Apple Speech in Swift or OpenAI via `/stt`).

## Notes

- Only one agent run at a time.
- Python TTS is disabled in sidecar mode; the Swift app speaks `say` events.
- The CLI (`python run.py`) is unchanged and does not require the sidecar.
