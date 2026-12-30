# Live mode

Live is an open conversation with Aether. You talk without holding any keys,
it answers out loud and keeps listening, it sees your screen, and it does
things on your Mac while you go on talking. It is off until you start it, and
the first start asks for your consent.

## Starting and ending

- **Start:** choose **Start Live** in the menu bar, press ⌃⌥L, or say "Hey Aether"
  while wake listening is on. Only the `speech` and `porcupine` wake engines start
  Live. With `speech`, "Hey Aether, open my Downloads" starts Live and runs that
  request. With `porcupine`, say the request once Live is on. The wake word does not
  start Live while Aether shows you how to do something step by step, or while a
  confirmation or question is waiting: "Hey Aether, next" or "Hey Aether, yes" goes to
  that instead. That works for runs that were started elsewhere, such as by a trigger.
  While a run that you started in the app is running, the wake word is off, so answer
  it on its panel or with push-to-talk.
- If Live cannot start, or you choose **Not now**, what you said after "Hey Aether"
  runs as a normal request. After **Not now**, "Hey Aether" does not offer Live again
  until you restart Aether, or start Live from the menu bar or with ⌃⌥L and accept.
- **You can see that it is on:** the menu bar icon is a filled waveform, and the HUD
  shows what Live is doing (Connecting, Listening, Hearing you, Thinking, Speaking or
  Working) and where your voice and screen go, for example "Mic and screen → OpenAI"
  or "Stays on this Mac".
- **Interrupt:** talk over it and it stops speaking.
- **Stop the work:** say "stop". This is the same STOP as everywhere in
  Aether: it halts every run, fleet agent and talk. Live stays on.
  After a STOP, new requests wait up to 15 seconds for the stopped work to wind
  down.
- **End:** say "that's all", "goodbye" or "stop listening", press ⌃⌥L again, or
  choose **Stop Live** in the menu bar. The STOP button, ⌃⇧S and Escape twice
  stop the work and end Live.
- With nothing said and nothing running, it ends by itself after 2 minutes.
- If an answer does not come, or breaks off, the HUD shows "No answer came back. Try
  again." and Live listens again. That is after 60 seconds in which nothing new came
  and nothing was playing.

You can change the [mode](COMPANION.md#changing-the-mode) by voice in Live, but
only to Dry-run or Guide. Switching to one of those while a task runs stops the
task, but Live stays on.

Ending Live does not stop a task that is running. It finishes, and its result
shows in the HUD and in chat. A confirmation that is waiting stays on its
panel and needs a click.

One Live session can be on at a time, and one task can run at a time in it.
Tasks go through the same policy checks, confirmations, audit log and limit
on concurrent runs as any other run.

Push-to-talk (⌃Space) and the wake word are off while Live is on: it hears you
already. While you use talk mode, dictation or a spoken quick skill, or record a
meeting, Live gets silence instead of the microphone, and it listens again
afterwards. A recording longer than the idle time ends Live.

## First run on your Mac

Try the pipeline brain first (`live.brain: pipeline`), with the `voice.stt`,
`voice.tts` and model that you already use. The settings Live uses for OpenAI's
Realtime API are unverified: nobody has run them against the real service yet. With
an OpenAI key set, `auto` picks the realtime brain, so set `pipeline` yourself. Then
go through the checklist at the end of this page.

## The two brains

| | `realtime` | `pipeline` |
|---|---|---|
| What it is | One OpenAI model that hears and speaks | Speech to text, then your model, then text to speech |
| Needs | `OPENAI_API_KEY` | A working `voice.stt`, `voice.tts` and model |
| Can run on this Mac only | No | Yes |

`live.brain: auto` picks `realtime` when an OpenAI key is set, else `pipeline`.

The pipeline brain uses `voice.stt`, `voice.tts` and the `cloud_frontier` model
in `configs/router.yaml`. With `voice.tts: none` it answers in text only. If
something it needs is missing, Live says what and does not start.

For a setup where Live sends nothing off your Mac:

```yaml
# config.yaml
live:
  brain: pipeline
voice:
  stt: local       # pip install mlx-whisper
  tts: macos       # or kokoro
```

and `AETHER_CLOUD_FRONTIER_PROVIDER=ollama_local` in `.env`.

## What is sent where

The first start shows where your voice, your screen and the text of the
conversation go. You accept once for each set of services. If your settings
change so that the set changes, Live asks again. Nothing is recorded or sent
before you accept.

- **`realtime`:** your voice, screenshots and text go to OpenAI. The microphone
  streams the whole time Live is on.
- **`pipeline`:** your voice goes to the speech-to-text service, and only the
  parts where somebody speaks. The text and the screenshots go to your model,
  and the replies go to the text-to-speech service. Services that run on your
  Mac are shown as "this Mac".
- Your model's failover services from `configs/router.yaml` are listed too, if
  they have a key, because Live may have to use them. When the model runs on
  this Mac, Live never fails over to a cloud service.
- **Tasks** are ordinary Aether runs. They use the models your other runs use,
  whichever brain Live has. The list does not cover those. For tasks to stay on
  your Mac too, set `AETHER_VISION_PROVIDER=ollama_local` as well.

Each time you speak, Live attaches a screenshot if the screen changed since the
last one. With `live.screen: on_request` it only looks when it needs to
(`look_at_screen`). Screenshot files are deleted when they are no longer needed.

Before every screenshot in Live, `look_at_screen` included, a privacy gate looks
at the front window, and only at that one. Other windows you can see on the
screen are in the picture, whatever they show.

- **Always left out** when in front: password managers, password fields, and pages whose title
  looks like a sign-in or banking page.
- **Private windows in Chromium browsers** (Chrome, Edge, Brave and so on) are left out
  when the browser answers Aether's question about it. When it does not answer,
  only the window title is checked.
- **Private windows in Safari, Arc, Opera, Orion and DuckDuckGo** cannot be
  detected. They are shared, unless the window title shows that they are private.

The audit log gets `live_start` and `live_end`, with the brain, the reason and
the duration. It never gets what was said.

To take your consent back, delete `live_consent.json` in the data directory, or
send `{"accept": false}` to `POST /live/consent`.

## Confirmations by voice

When a task needs a yes, Aether reads the confirmation out loud and shows its
panel. The same goes for a draft, such as a calendar event, which is approved as shown.
After it has finished reading, say "yes" or "no", or click. A spoken or typed
answer counts for 30 seconds (`live.voice_answer_seconds`). After that, or when the
prompt could not be played to the end, only a click counts. Only a whole
"yes" or "no" counts ("go ahead", "nope" and so on work too). "Yes, but change
the title" is a normal turn, and the confirmation keeps waiting. The model
cannot answer a confirmation.

`live.voice_approval` sets what a spoken yes may approve:

| Level | Voice can approve |
|---|---|
| `safe` | Only steps that are not destructive, such as calendar, reminder and note drafts |
| `most` (default) | Also destructive steps, such as sending a mail or deleting a file |

These always need a click, at both levels: anything that spends money,
anything whose content looks like a prompt injection, tools that Aether wants to
write for itself, and confirmations about sending private data out after reading
untrusted content.

For those, Aether says "This one needs a click." That stays so when Live ends. A
draft that needs a click is only shown, not read out.

The microphone hears everybody in the room. If that worries you, use `safe`.

## Use headphones

On speakers, the microphone picks up Aether's own voice. Live has no true echo
cancellation. While Aether speaks, quiet microphone audio is treated as
silence, so you have to speak up to interrupt it, and loud speakers can still
make it interrupt itself. Headphones avoid both.

## Live does not hear me

Lower `voice.vad_energy_threshold` in `config.yaml` (default `0.02`), for example to
`0.01`. It is how loud sound has to be to count as speech for the pipeline brain. While
Aether speaks, you have to be about 2.5 times louder than that with either brain. A
lower value picks up quiet voices and distant microphones, but also more background
noise, and on speakers more of Aether's own voice.

When speech recognition itself fails twice in a row, such as with a wrong key, the
pipeline brain ends Live and the HUD shows "Speech recognition is not working", with the
reason.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `live.enabled` | `true` | Show the Live control. Nothing listens until you start it. |
| `live.brain` | `auto` | `auto`, `realtime` or `pipeline`. |
| `live.idle_end_seconds` | `120` | End after this long with nothing said. `0` means never. |
| `live.end_of_speech_ms` | `700` | Pipeline only: this much quiet ends what you say. |
| `live.wake_starts_live` | `true` | "Hey Aether" starts Live (`speech` and `porcupine` engines). |
| `live.screen` | `on_turn` | `on_turn`, or `on_request` to only look when needed. |
| `live.voice_approval` | `most` | `safe` or `most`, see above. |
| `live.voice_answer_seconds` | `30` | A spoken or typed yes or no counts this long after the prompt was read out. At least 5. |

The realtime brain also uses `voice.realtime_model` and
`voice.realtime_speaker`. The pipeline brain also uses
`voice.vad_energy_threshold`: raise it if background noise counts as speech.

## Known limits

- **The realtime brain has never run against the live OpenAI API.** Its
  settings (turn detection and the transcription model) and its error handling
  have not been checked against OpenAI's documentation. It is tested with a
  fake server only.
- With a local model that cannot stream, the model call behind a reply you
  interrupted keeps running for up to 30 seconds. The next reply may be slow
  for that long.
- If a spoken turn gets lost on the way, Live ends after 90 seconds with "Lost
  track of the conversation. Start Live again." With the realtime brain, talking
  for more than 90 seconds without a pause does the same.
- While stopped work winds down, a new task is refused, not queued, so ask again.
  After 15 seconds Aether gives up on work that hangs. If that work comes back
  later, it stops before its next step. The step that hung may still have finished.
- The first reply after "stop" waits until the stop has finished, which can
  take a few seconds. If a task takes longer than that to wind down, replies
  from the pipeline brain stay silent until it has, or until Aether gives up on
  it.
- A task that Live started does not show its steps in the HUD, only its result.
  The [companion](COMPANION.md) does show what it is doing, and where.
- Groq's speech has to arrive as 16-bit WAV. A sentence in another format is
  shown but not spoken, and the sidecar log says so.

## For the app: the protocol

`WS /live` carries JSON text frames, with the same authorization header as the
other endpoints. Audio is base64 PCM16, 24 kHz, mono, both ways.

| App sends | |
|---|---|
| `start` `{source, text?}` | `source` is `menu`, `hotkey` or `wake`. `text` is a first request. |
| `input_audio` `{audio}` | All the time, once `session.ready` came. Dropped before that. |
| `input_text` `{text}` | A typed turn. |
| `interrupted` `{item_id, audio_end_ms}` | The answer to `live.interrupt`: how much was heard. |
| `confirm_prompt_done` `{request_id}` | The confirmation has been read out, to the end. Not sent when that failed. |
| `end` | |

| Sidecar sends | |
|---|---|
| `session.ready` `{brain, model, sends_to}` | `sends_to` is empty when everything stays on this Mac. |
| `live.state` `{state, detail?}` | `listening`, `hearing`, `thinking`, `speaking` or `working`. `detail` says what an [instant command](SPEED.md#instant-commands-in-live) just did; the state can be the same as before. |
| `live.transcript` `{role, text, final}` | |
| `response.output_audio.delta` `{delta, item_id}` | Reply audio. |
| `live.interrupt` | Stop playback now. |
| `live.ended` `{reason, message?}` | `user`, `idle`, `stop`, `consent` or `error`. The socket closes after it. |
| `error` `{message}` | Something went wrong, but Live goes on. |

The connection is refused with HTTP 403 when the token is wrong, when
`live.enabled` is off, or when a web page tries to connect. The client cannot
tell which. The app should treat anything that keeps it from getting
`session.ready` as "could not start", and show the `message` if there is one.

| Endpoint | |
|---|---|
| `GET /live/status` | `{active, brain, state, since}` |
| `GET /live/disclosure` | The brain, the model, the destinations, a one-line summary, whether you accepted, and a `key` that names the destinations. 409 with a message when Live cannot run. |
| `POST /live/consent` `{accept, key?}` | Accepts, or takes back, the destinations listed now. 409 when `key` is not the current one. |
| `GET /config/live` | The settings above. |

`/metrics` and `/dashboard` have `live_sessions`, `live_turns`,
`live_session_ms` and `live_first_audio_ms`. `live_turns` is updated when a
session ends. It counts spoken and typed turns, but not noise or speech that the
pipeline brain could not transcribe. For the realtime brain, noise can count,
because the turn comes before its words. `live_first_audio_ms` runs from the end of
your turn to the first audio of the reply. For the pipeline brain the turn ends
once your words are transcribed, so the wait feels longer than the number.

## Checklist for a real Mac

Go through this once with each brain.

- [ ] The first start shows where your voice and screen go. Declining starts nothing.
- [ ] Start from the menu, with ⌃⌥L, and with "Hey Aether, open my Downloads".
- [ ] Ask a question. The answer is spoken, and the HUD shows each state.
- [ ] Ask about something on the screen.
- [ ] Ask for a task, and talk about something else while it runs. The result is spoken.
- [ ] Talk over a reply. It stops at once.
- [ ] Ask for a calendar event, and approve the draft with a spoken "yes".
- [ ] Ask for something that costs money. A spoken "yes" does nothing; it needs a click.
- [ ] Say "stop" during a task. The task stops, Live stays on, and the next question is answered.
- [ ] Say "that's all". Live ends.
- [ ] Start again and say nothing. Live ends after 2 minutes.
- [ ] Unplug the headphones during a session. Aether still hears you.
