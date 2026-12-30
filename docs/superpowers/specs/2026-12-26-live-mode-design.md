# Aether Live mode: a hands-free voice and screen session

**Date:** 2026-12-26 · **Status:** Approved by the user on 2026-12-26 · **Repo state:** `1.0.0-rc.1`

## Intent

The user wants Aether to feel like a personal Jarvis, in the way OpenAI Skydive
and Freefall (the open-source Skydive alternative,
github.com/walidboulanouar/freefall) do: you talk, it talks back, it sees your
screen and works your Mac, with voice as the main way in.

Aether already has the parts (push to talk, talk and point, wake word, barge-in,
a speech-to-speech bridge, an agent with confirmations). What it lacks is the
one thing that makes those products feel alive: a session that stays open. Today
every request needs a held key or a fresh "Hey Aether", the speech-to-speech
path only hears you while keys are held, and it only sees the screen when it
asks for a screenshot.

Live mode is that open session. It is the first of three pieces agreed with the
user. The other two (acting faster, and an on-screen companion with a mode
switch) come later and are out of scope here.

## What the user gets

- **Start:** click **Live** in the menu bar, press ⌃⌥L, or say "Hey Aether"
  while wake listening is on. "Hey Aether, open my Downloads" starts Live and
  runs that request. Only the `speech` and `porcupine` wake engines start
  Live. The `energy` engine reacts to any loud noise, so it never does.
- **Talk normally.** No keys. Aether hears the end of each sentence by itself,
  answers out loud, and keeps listening for the next thing you say.
- **Interrupt.** Talk over it and it stops speaking at once.
- **It sees the screen.** Each time you speak, it gets the current screen if the
  screen changed since it last looked.
- **It acts.** "Reply to that email saying I'll be late" runs through the normal
  agent. You can keep talking while it works. "Stop" stops the work.
- **Spoken confirmations.** When an action needs a yes, Aether asks out loud and
  the usual panel shows too. Say "yes" or "no", or click. Risky actions need a
  click (see Confirmations by voice).
- **End:** say "that's all", "goodbye" or "stop listening", click Live again, or
  press Escape twice. After 2 minutes with nothing said and nothing running it
  ends by itself.
- **You always know it is on.** The menu bar icon changes and the HUD shows
  Live with its state (Listening, Thinking, Speaking, Working) and where your
  voice and screen go, for example "Mic and screen → OpenAI" or "Stays on this
  Mac".
- **Off until you turn it on.** The first start shows one screen that says what
  is sent and to whom. You accept once per destination.

## Goals

1. One hands-free session with automatic turn taking, barge-in, screen awareness,
   acting, spoken confirmations and a clear end.
2. Works with two brains behind one protocol:
   - **realtime:** the OpenAI Realtime speech-to-speech model (needs an OpenAI key).
   - **pipeline:** speech to text, then the configured model, then text to
     speech. Works with any provider, including the fully local setup
     (`ollama_local` + local STT + local TTS), where nothing leaves the Mac.
   - `auto` (default) picks realtime when an OpenAI key is present, else pipeline.
3. Everything Live does goes through the same policy gate, confirmations, audit
   log and STOP as any other run.
4. Brain logic lives in Python where it can be tested offline. The Swift side
   stays thin: stream the mic, play audio, show state.

## Non-goals

- Running actions line by line as the model writes them, and a bigger set of
  no-model instant commands (piece 2).
- The always-there on-screen companion and the Dry-run / Background / Drive /
  Guide switch (piece 3).
- Gemini Live or other realtime providers. `voice.realtime_provider` stays `openai`.
- True acoustic echo cancellation. See Constraints.
- Streaming every screen frame to the model. Frames go once per turn at most.
- Changing push to talk, talk and point, dictation or meeting notes. They keep
  working and are paused only while Live holds the conversation.

## Anti-goals

- Listening or sharing the screen without a visible sign, or before consent.
- A voice from a video, a call or another person approving a risky action.
- Live quietly costing money: an idle session must end.
- A second microphone engine. Live subscribes to `MicHub` like everything else.

## Constraints

- **No Swift toolchain in the build session.** Swift is checked only by CI
  (`.github/workflows/ci.yml` runs `swift build` and `swift test` on macOS for
  `claude/**` pushes). The real microphone test happens on the user's Mac.
- **The Realtime path has never run against the live API** (`docs/VOICE.md`
  says so). Live inherits that: it is built against the GA event shapes already
  used in `aether/voice/realtime.py` and tested with fakes.
- **Echo.** On speakers, Aether's own voice reaches the mic. Live uses the
  existing gate idea: while reply audio plays, mic audio quieter than
  `vad_energy_threshold × 2.5` is sent as silence. Headphones are recommended
  and the docs say so.
- Config changes must pass `configs/config.schema.json`.

## Approaches considered

1. **Grow the existing realtime path only.** Make `/voice/realtime` always-on
   with server-side turn detection. Smallest change, closest to Skydive, but
   OpenAI-only: no local brain, and the user's validated setup is local Qwen
   through Ollama.
2. **Live loop in the Swift app.** The app does turn detection, calls `/stt`,
   `/run` or `/talk`, and `/tts`. Reuses the most code, but puts the hard logic
   where it cannot be compiled or tested in the build session, and gives two
   very different code paths for the two brains.
3. **One Live session in the sidecar with two brains (picked).** A new
   `WS /live` endpoint owns the session. The app streams microphone audio in and
   plays audio out. Behind it sit a realtime brain and a pipeline brain that
   emit the same events. One Swift path, logic testable in Python, local and
   cloud both work.

Picked: 3. The user chose Live mode first and left the how to the builder; this
was Claude's call for the reasons above.

## Design

### Pieces

| Piece | Where | Job |
|---|---|---|
| `LiveSession` | `aether/live/session.py` | State machine, turn handling, tools, idle end, confirmations, phrases. Brain-agnostic. |
| `RealtimeBrain` | `aether/live/realtime_brain.py` | Wraps `RealtimeSession` with server turn detection. |
| `PipelineBrain` | `aether/live/pipeline_brain.py` | Endpointer → STT → model with tools (streamed) → clause TTS → PCM. |
| `Endpointer` | `aether/live/vad.py` | Energy VAD over PCM16: speech start, speech end after a quiet gap. |
| Phrase matching | `aether/live/phrases.py` | Strict yes / no / stop / end matching on a whole utterance. |
| `WS /live`, `GET /live/status`, `GET /live/disclosure`, `POST /live/consent` | `sidecar/live_api.py` | Bridge to the app, consent store. |
| `LiveController` | `macos/.../Voice/LiveController.swift` | Mic in (via `RealtimeMicStreamer`, with the echo gate), audio out (`PCMStreamPlayer`), state for HUD and menu. |
| Menu item, ⌃⌥L, HUD state, consent sheet | `AetherApp.swift`, `AppState.swift`, `HUD/` | Start, stop, show. |

### Wire protocol (`WS /live`, JSON text frames, same auth as `/voice/realtime`)

App → sidecar:

- `start` `{source: "menu"|"hotkey"|"wake", text?}`: `text` is a first request to run.
- `input_audio` `{audio}`: base64 PCM16, 24 kHz mono, sent the whole time Live is on.
- `input_text` `{text}`: a typed turn.
- `interrupted` `{item_id, audio_end_ms}`: the app's answer to `live.interrupt`.
- `end` `{}`.

Sidecar → app:

- `session.ready` `{brain, model, sends_to: [..]}`
- `live.state` `{state: "listening"|"hearing"|"thinking"|"speaking"|"working", detail?}`
- `live.transcript` `{role: "user"|"assistant", text, final}`
- `response.output_audio.delta` `{delta, item_id}`: base64 PCM16 24 kHz, same as today.
- `live.interrupt` `{}`: stop playback now.
- `live.ended` `{reason: "user"|"idle"|"stop"|"error"|"consent", message?}`
- `error` `{message}`

The socket closing ends the session. One Live session at a time; a second
`start` gets `live.ended` with reason `error`.

### A turn

1. Speech starts. If Aether is speaking: `live.interrupt`, the reply is cut at
   what was heard (realtime: `conversation.item.truncate`; pipeline: the
   unspoken clauses are dropped from history).
2. Speech ends (realtime: the server commits the turn, with automatic response
   creation turned off so the sidecar decides; pipeline: the endpointer closes
   the utterance after 0.7 s of quiet and it goes to STT).
3. The turn's text is checked, in this order:
   - a confirmation from one of this session's tasks is waiting and the text is
     a whole yes or no → see Confirmations by voice; no model call;
   - a question (`ask_user`) from one of this session's tasks is waiting → the
     text is its answer; no model call;
   - a stop phrase → STOP (see Stop); no model call;
   - an end phrase → `live.ended` reason `user`;
   - otherwise it is a normal turn.
   For the realtime brain the text arrives slightly after the commit. The
   sidecar waits for it (up to 1.5 s) only while a confirmation is pending;
   otherwise it requests the response at once and applies stop / end phrases
   when the text lands. The realtime model also gets `end_session` and
   `stop_task` tools so "okay I'm done, thanks" works without an exact phrase.
4. Normal turn: if the screen changed since the last frame this session sent,
   attach a fresh screenshot, then ask the brain for a reply.
5. The reply streams back as audio and transcript. Tools may run.

### Tools the brain has

- `look_at_screen`: as today.
- `do_task {goal}`: starts a normal agent run (`_run_agent_task`, `narrate`
  off) **without blocking the conversation**. It returns at once with "started";
  when the run ends, its result is given to the brain as a new item and the
  brain says it. One task at a time: a second `do_task` while one runs is
  refused with a message the brain can say. State shows `working`.
  - Every task of one Live session shares one conversation `session_id`, so
    follow-ups have context and rule-of-two grants work as in chat.
  - It goes through the same concurrency cap as `/run` (`_run_gate`). When the
    cap is reached the brain is told Aether is busy.
- `stop_task`: the same as a spoken "stop" (see Stop).
- `end_session`: ends Live.

There is no tool that answers a confirmation. The model can never approve.

### Confirmations by voice

Today a `confirm_request` event carries only a description: the hooks in
`sidecar/hud_bridge.py` drop the run id and tool, and the orchestrator passes
only text. Live needs to know whose confirmation it is and how risky, so the
event gains `run_id`, `tool`, `impact` (the policy's **per-call** impact from
`policy.impact_of`, not the tool's declared one) and `voice_ok`.

- **Who speaks the prompt.** The app already speaks "Confirm: <description>.
  Say yes or no." with its own TTS for every confirmation
  (`AppState.showConfirmation`). That stays the only spoken prompt, for both
  brains: it is the exact validated text, never a model's paraphrase. When
  `voice_ok` is false the app says "Confirm: <description>. This one needs a
  click." The Live brain does not speak the prompt. It is told, as context,
  that a confirmation is waiting and that it must not answer for the user.
- **When a voice answer counts.** Only for a confirmation of a task this Live
  session started, only when `voice_ok` is true, and only after the app reports
  the prompt finished playing (`confirm_prompt_done {request_id}` on the Live
  socket). The echo gate also applies while the app's own TTS speaks.
- **What counts.** Only an utterance that is, as a whole, a yes or no phrase
  ("yes", "yeah", "yes please", "go ahead", "do it", "send it", "confirm" /
  "no", "nope", "don't", "cancel"). "I know" or "yes but change the title" do
  not: they are a normal turn, and the brain can answer (for example read the
  draft back) while the confirmation keeps waiting.
- **`voice_ok` rule** (`live.voice_approval`):
  - `safe`: voice can approve only when the per-call impact is not
    destructive. With careful mode off that means the calendar, reminder and
    note drafts; with careful mode on, every ordinary step. Anything the policy
    calls destructive (sends, deletes, risky shell commands, money) needs a
    click.
  - `most` (default, the user's choice): voice can also approve destructive actions, **except** money
    actions (`policy.is_money_action`), confirmations raised because of
    injection-flagged arguments, and rule-of-two grant confirmations. Those
    always need a click.
  - An editable draft approved by voice is approved as shown, with no edits.
- No answer keeps the existing timeout behavior (decline).
- The loose substring matching in `AppState.handleVoiceConfirmation` is left as
  it is for push to talk. While Live is on, the app does not use it: yes and no
  are decided in the sidecar.

### Stop

- STOP today is one process-wide panic button (`stop_ctl.trigger`): it halts
  every run, fleet agents and talks, and the flag stays set until the next run
  starts. Live keeps that meaning. A spoken "stop" and the `stop_task` tool
  trigger the same global STOP, then Live stays on and keeps listening.
  Per-run cancel is out of scope.
- Because the flag is sticky, Live clears it before its next model call, the
  way a run does when it starts. Otherwise the pipeline brain's next reply
  would abort.
- The STOP button, ⌃⇧S and Escape twice do the same and also end Live.

### Ending with work in flight

- The idle clock only runs while Live is listening with no task running and no
  confirmation waiting.
- Ending Live (end phrase, the Live control, the socket closing) does not stop
  a running task. It finishes like any run and its result shows in the HUD and
  chat, unspoken. A waiting confirmation stays on its panel and can only be
  clicked. To stop the work, say "stop" or use STOP.

### Privacy and consent

- `GET /live/disclosure` returns, from the current config, the brain that
  would run and a list of destinations with what each gets (voice, screen,
  request text). Local destinations are named as "this Mac".
- Consent is stored per destination set in `<data dir>/live_consent.json`.
  `start` without consent for the current set ends with reason `consent`, and
  the app shows the sheet. `POST /live/consent` records the yes.
- While Live is on, the menu bar icon and HUD show it. The macOS mic indicator
  is on because the mic really is open.
- **Frames Live attaches by itself are gated.** Runs have no private-window
  check today; only screen memory and hints do (`aether/screen_memory/gate.py`).
  Before Live attaches a per-turn frame it asks that gate about the front
  window and skips the frame when it is a private browser window, a password
  manager, or a sign-in or banking page. The brain is told the screen was not
  shared and why. Screen memory's per-app exclusion list (which leaves out all
  of Safari by default) is **not** applied: the user turned Live on to share
  the screen. `look_at_screen` and screenshots inside tasks are unchanged.
- Secrets redaction and the audit log apply as they do for any run.
  `live_start` and `live_end` are audit events.

### Config

```yaml
live:
  enabled: true            # show the Live control; nothing listens until started
  brain: auto              # auto | realtime | pipeline
  idle_end_seconds: 120    # end after this long with nothing said (0 = never)
  end_of_speech_ms: 700    # pipeline endpointer quiet gap
  wake_starts_live: true   # "Hey Aether" starts Live (speech and porcupine engines only)
  screen: on_turn          # on_turn | on_request (only via look_at_screen)
  voice_approval: most     # safe | most (see Confirmations by voice)
```

Live does not depend on `beta.realtime_voice` or `voice.mode`. Those keep
governing push to talk exactly as today.

### How it sits with the rest

- While Live is on, the wake listener is paused (Live already hears
  everything) and push to talk sends its audio into the Live session as a turn.
- STOP and a spoken "stop": see Stop.
- `RealtimeMicStreamer` builds its converter once at start, but `MicHub`
  re-taps at a new format when a headset is plugged in. For an always-on
  stream the streamer has to rebuild its converter when the format changes.
- Dictation, meeting notes and talk-and-point pause Live's listening while
  they record, then it resumes.
- Metrics: `live_sessions`, `live_session_ms`, `live_turns`,
  `live_first_audio_ms` (end of speech to first reply audio), on `/metrics`
  and `/dashboard`.

### Testing

- Python unit tests, offline, with fake brains, fake sockets and synthetic
  PCM: endpointer, phrases, turn order, barge-in, non-blocking `do_task`,
  confirmation rules (including the click-only cases), idle end, consent,
  brain selection, the `/live` protocol.
- Swift: pure logic (echo gate, state mapping, event decoding) in XCTest;
  CI builds the rest.
- A manual checklist in `docs/LIVE.md` for the real-Mac test, both brains.

## Left to the builder

- Exact phrase lists, HUD and menu wording, the menu bar icon.
- Whether the realtime brain uses `server_vad` or `semantic_vad`, and the
  transcription model, checked against the GA shapes in `realtime.py`.
- How pipeline TTS output from each backend (Groq, Kokoro, macOS `say`) becomes
  24 kHz PCM16, and clause splitting.
- Module and class boundaries beyond the table above.
- Docs: `docs/LIVE.md`, updates to `docs/VOICE.md`, `README.md` feature table.

## Calls made after review

A reviewer read this against the code. These were settled by Claude, not the
user, and are open to change:

1. Voice approval has two levels, `safe` and `most`. The user chose `most` as
   the default.
2. The app's existing spoken prompt is the only confirmation prompt; the model
   never speaks or answers it.
3. A spoken "stop" is the global STOP and leaves Live on.
4. Ending Live leaves a running task running; idle end waits for work in flight.
5. Per-turn frames are gated for private windows, password managers and
   sign-in or banking pages, without screen memory's per-app list.
6. Wake start needs the `speech` or `porcupine` engine.
7. Live tasks share one conversation id and respect the run cap.
