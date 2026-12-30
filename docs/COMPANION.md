# The companion and the four modes

Aether can show you where it is about to act, and you choose how much it may do.
This guide covers both.

> **Not tested on a real Mac.** None of this has run on a real Mac yet. The
> Python side is tested with fakes. The app side is compiled and unit tested by
> a build server, but nobody has seen it on a screen. Where this guide says how
> something looks or feels, read "should". Before you rely on it, go through
> [the checklist](#check-it-on-a-real-mac), in order.

## Which mode do I want?

| Mode | Use it when | What Aether does | What it never does |
|---|---|---|---|
| **Dry-run** | You want to see the plan first | Plans the task and lists the steps it would take | Click, press keys, change files, send messages or run shell commands |
| **Guide** | You want to learn, or do it yourself | Answers, points, and walks you through steps | Act for you |
| **Background** | You want to keep using your Mac while it works | Works in one app, and borrows your pointer or keyboard only when you pause | Start a pointer or keyboard step while you are busy with the Mac (see [the limits](#known-limits-of-background)) |
| **Drive** (default) | You are happy to hand over the Mac | Uses the real pointer and keyboard, as Aether always has | Skip the safety checks: confirmations, the policy, the audit log and STOP all still apply |

The mode is enforced by Aether's code, not by asking the model nicely. Instant
commands, such as "scroll down", follow it too (see [Other ways in](#other-ways-in)).

## The companion

The companion is a small teardrop marker. Its tip is the spot it is showing. It
is one small window that moves around your screens. A short label sits next to
it, such as "Click 'Save' (button)" or "Type 12 chars". Typed text is only ever
shown as a count. Long labels are cut at 28 characters.

It should rest just below the lower left corner of Aether's status panel, or at
the top right of the screen when there is no panel. When Aether acts, it should
move to the spot. The action does not wait for it, so it may land just after the
click. Two seconds after a task ends it goes back to rest.

| You see | It means |
|---|---|
| Faint pink marker | Idle. Nothing is going on. |
| Blue with spreading rings | Aether is listening to you |
| Purple, pulsing | Thinking |
| Pink | Working. The label says what it is doing, or "Borrowing your pointer". |
| Orange with "?" | Waiting for you: a confirmation or a question is open |
| Grey with a pause sign, "Waiting for you to pause" | Background is waiting for you to be still |
| Red with "!" | The task ended with an error (clears after 4 seconds) |
| Green with a check mark | Done (clears after 4 seconds) |
| Dashed outline and faded | Dry-run. The label starts with "Would". |

Good to know:

- **Clicks go through it.** You cannot click it or drag it.
- **It may be in the way of pointing.** After it points at something, it sits
  right there for a moment (in a guide, until the step ends). Pointing at that
  spot yourself, in talk mode or with a suggestion chip, may then pick up the
  marker instead. This has not been checked.
- **Sometimes it does not know the spot.** For plain typing, key presses and menu
  items, and some other steps, it stays where it was and only the label changes.
- **Hide it** with **Show companion** in the menu bar menu. It is on by default
  and the choice is remembered. Hiding it hides nothing else. Confirmations and
  questions have their own panels and still appear. With it hidden, the arrow
  that flies to things Aether points at comes back.
- **Reduce Motion:** with the macOS setting on, it should not fly or pulse. It
  fades out and fades back in at the new spot.
- **If the app loses touch with Aether's engine** (the sidecar), the companion
  goes back to rest and shows nothing about tasks. It does not keep showing its
  last state.
- **Screenshots:** Aether's own screenshots should leave it out. It also asks
  macOS to keep it out of other apps' screenshots and screen sharing. That is
  best effort only. Newer macOS versions may show it anyway.

## Dry-run

Nothing is clicked, typed, changed or sent. A step that is held back asks for no
confirmation. Aether may still ask you a question to understand the task. A step
that only reads can also still ask for your OK, in every mode, if what it was
told to read looks like it was planted by a web page or a file. That is rare.

Aether still reads your screen and asks the model, so a cloud model sees your
screen and still costs money. Aether still writes its own audit log and chat
history.

**It can only plan as far as it can see.** The screen never changes in a dry
run, so anything behind the next click is a guess. It stops after 12 rounds of
planning (`agent.dry_run_max_steps`).

The answer ends with a numbered list that starts with "Aether would:". Aether
builds it from its own record of what it held back, not from what the model
says. If it held nothing back, there is no list, only "Aether would do
nothing." For example:

```
Aether would:
1. click the 'Send' control (would ask first)
2. run shell command: rm -rf ~/Desktop/aether-test (would ask first)
```

(The exact wording of each step varies.)

**Do not expect a question before every delete.** `rm -rf` asks. A plain
`rm old.txt` may run without asking.

- "(would ask first)" marks a step that would need your OK.
- Each step shows the fuller text a confirmation would show. It is put on one
  line, and a step longer than 300 characters is cut and ends with "…". A "⏎"
  stands for a line break, so "echo one ⏎ echo two" is two commands.
- Typed text is shown, up to 120 characters. Aether hides secrets it can
  recognise. **A password or card number on its own is not recognised.** It is
  then shown in the list, spoken aloud if speech is on (with a cloud voice it is
  sent to that service) and kept in your chat history.
- A line that mentions a password can be hidden completely, and you cannot tell
  what else was in it. Only typed and copied text is scrubbed. Other things,
  such as a shell command, are shown as they are.
- The typed text in the list is not written to the audit log. It **is** part of
  the answer, so it stays in your chat history.
- A step can be vague: "click element [1]" with no name, or no app named.
- The answer, list included, is spoken if speech is on. With a cloud voice, that
  text leaves your Mac.
- If you press STOP, you get "Stopped by user." and no list.
- Nothing is learned from a dry run: no skill, memory or recipe.

## Guide

Aether answers questions and points at things. It does not click or type.

- **A how-to starts a guide.** For example "show me how to turn on Bluetooth".
  Aether points at one step at a time and watches for your click. A request that
  starts with "show me how", "teach me", "walk me through", "guide me" or "how
  do I" starts a guide from the app in every mode, unless one is already
  running.
- **Other tasks** can start a guide too. You then see "Guiding you: N steps."
- **Controls:** with push to talk, say "next", "back", "repeat", "skip", "stop"
  or "do it for me".
- **"Do it for me"** (or "do it", or "you do it") depends on the mode:
  - In **Drive** and **Background**, Aether **starts doing it right away**. There
    is no extra question. In Drive that means it takes your pointer and
    keyboard. If another task is running, it is not started.
  - In **Dry-run** and **Guide**, you are asked "Switch modes to let Aether do
    it?" with **Background**, **Drive** and **Cancel**. You have to click. If a
    confirmation or another question is open, this one is not shown. The guide
    has ended by then, so answer what is open and then start the guide again.
    This question goes away when you switch to Background or Drive yourself,
    ask for something else or start another guide.
- **While a question from a running task is open**, what you say answers that
  question, not the guide. While a confirmation is open, only a yes or a no
  counts, and "do it for me" does nothing. A mode command, such as "guide mode",
  still switches the mode in both cases.
- **In Live**, a guide follows your clicks. Saying "next" or "back" for it does
  not work yet.
- A step that you do not do within 5 minutes pauses the guide.
- Planning a new guide needs a cloud model key, unless Aether already has a
  written guide for it.
- Searching your notes or mail does not start Notes or Mail. If the app is
  closed, you are told it is not open. (This is so in Dry-run too.)

## Background

Background lets you keep working while Aether works. It has the most rough
edges, so read this part before you use it.

### It works in one app

At the start of a task, that is the app in front. After that it is the last app
Aether opened, focused, or acted on by name. Only looking at an app does not
change it.

If Aether itself is in front when the task starts (you typed in the command bar
or the chat), it has no app yet. A step that needs one is refused until the task
opens or names one. Asking for the app by name helps: "in TextEdit, type ...".

### Quiet steps

Where it can, Aether presses buttons, fills fields and picks menu items through
macOS accessibility. It does this without touching your pointer and without
waiting. It opens apps, files and links behind your window.

**Quiet steps can change the app you are using.** If Aether's app is the one you
are typing in, it can press buttons, pick menu items and set fields there
without waiting for you. **Setting a field replaces everything in it.** Copying
text to the clipboard also happens at once and overwrites what you had there.

So start a Background task from the app you want Aether to work in, then go and
work somewhere else.

### Borrowing

Some steps need the real pointer or keyboard: key presses, scrolling, dragging,
typing with no field named, a right or double click, AppleScript, and some
others. For those, Aether:

1. Waits until you have touched nothing for 2 seconds.
2. Brings its app to the front, and does the one step.
3. Puts your app and your pointer back.

It waits up to 20 seconds (`agent.background_wait_s`). Then it gives up and
tells the model: "You were using the Mac, and Background mode does not take the
pointer from you." The model may try again or finish without that step. STOP
ends a wait at once.

Between steps that follow right after each other, it needs a full quiet second
(not the full 2). If you touched anything, it goes back to 2 seconds.

A hover leaves the pointer where it put it.

### What happens if you touch the Mac mid-step

- While Aether is switching apps, or still looking for the thing to click, the
  step should be dropped and nothing is pressed.
- A step that has already started, such as typing a long sentence, runs to the
  end. Your keys can mix into it.
- Aether then leaves your pointer and apps alone. **Its app may stay in front,
  and your next keys go there until you switch back.** Look before you type.

### What it refuses, on purpose

- A button or field that was read from another app than the one it is working
  in.
- A click by bare screen position when its app is not in front.

Your screen shows your app, not Aether's. A click aimed at one app could land in
another. So in Background Aether sticks to named things, and refuses when it
cannot.

### Instant commands

When no task is running, "scroll down" is you telling Aether to act now, on what
is in front of you. It does not wait for you to pause.

While a task is running, nothing is instant. With the default of one task at a
time, "scroll down" is then turned away, not run. The app follows one task at a
time: a new request while it follows one is not sent. Aether says it is still
working, and the running task goes on. "Stop" and the mode phrases still work.

### When to use Drive instead

- Apps that show little to accessibility, such as games and drawing areas. They
  need clicks by position.
- A long run of typing and key presses that you want done quickly.
- Any time you are not using the Mac anyway.

### Known limits of Background

- **It has never been checked how macOS counts Aether's own input.** The whole
  "wait until you are still" rule rests on it. This is the first thing to test.
- **Typing slowly while it works.** In simulated tests with runs of 20 actions,
  it usually stopped after one or two once you started typing. One case was
  worse, if macOS counts Aether's own input: several long pieces of typing in a
  row, with you pressing a key about every 1.5 seconds. Up to 8 of 20 actions
  got through, and about one in ten runs of that case let more than two through.
- A key you press at almost the same instant as Aether's own (within a
  twentieth of a second) cannot be told apart.
- A click based on an older picture of your screen can get through if Aether's
  app has come to the front since.
- **Replaying a skill directly** can stop early. The click that starts the
  replay counts as you using the Mac, and it never waits. The error does not say
  which step stopped or what was already done. Replay through the agent instead.
- **Long steps hold things up.** A script, a Shortcut (up to 2 minutes) or a
  model call inside a step is not interrupted. After a script, an app that came
  forward by itself may be mistaken for Aether's, and your old app put back over
  it.
- **Shell commands:** if you turned `sandbox.shell` off, a command can bring an
  app forward without waiting.
- **Other programs are not held back.** External MCP tools and coding agents act
  however they act.
- Moving or resizing a window, changing the volume, showing a notification and
  copying to the clipboard do not wait. Neither do the quiet steps above, even
  in the app you are using.
- **Other agents using Aether's tools** (`/mcp`) share one working app. It is
  cleared when a new client connects, when the app quits, or on restart.

## Drive

Drive is Aether as it was before: it uses your real pointer and keyboard. It is
the default, so nothing changes until you pick another mode. Confirmations,
policy checks, the audit log and STOP work as before.

## Changing the mode

The choice is remembered.

**The menu.** Open the menu bar menu and pick **Dry-run**, **Background**,
**Drive** or **Guide**. A line under the picker explains the choice. The status
panel shows the mode's name when it is not Drive.

**Typing it.** Type it in the command bar or the chat. The whole message has to
be the command. In the chat this works while a chat task is running too:

- The mode name followed by "mode": `dry run mode`, `dry-run mode`, `dryrun
  mode`, `background mode`, `drive mode` or `guide mode`.
- You may put "switch to", "go to", "turn on", "enable" or "use" in front.
- "please" may go at the start or the end. Capitals and a full stop do not
  matter.

So "Switch to guide mode" works. "drive mode?" and "set drive mode" do not.

**Saying it.** The same words with push to talk, the wake word, or in Live.
Talk mode (hold Control and Option) does not listen for them, and the realtime
push-to-talk voice (`beta.realtime_voice`) cannot change the mode.

**The rule: only something you typed, or something you click (the menu, or the
"do it for me" question), can switch to Background or Drive.** Anything spoken, a
suggestion chip, a trigger or a handoff can only switch to Dry-run or Guide, so that a voice in the room or text written by a
model can never give Aether more control. If you say "drive mode", you get "Use
the menu to switch to Drive. I can't do that by voice." If you are already in
Drive, that is not refused, and nothing changes. A signed-in program using the
sidecar's API can set any mode.

**Retry** in the chat counts as typed only if the message was typed in that chat.
A message from a reopened conversation counts as automatic, so it cannot switch
to Background or Drive.

### What happens when you switch

| Switch | What happens |
|---|---|
| To Dry-run or Guide **while a task runs** | Everything stops, the same as STOP: the task, open confirmations and questions (answered "no"), spoken answers, a running guide, coding agents and task graphs. A Live session stays on. |
| To Dry-run or Guide with no task running | Nothing is stopped. A guide, coding agents and task graphs that are already going keep going. A graph can still start its next agents. |
| Between Background and Drive | A running task keeps its mode. The new one applies to the next task. When no task is running, instant commands use it at once. |

In Dry-run and Guide, new coding agents and task graphs cannot be started.

## What the mode does not cover

These are you acting, not Aether, so they work in every mode:

- Your own dictation.
- Transforms and pastes you make.
- Quick skills you start with a hotkey or from the menu. A quick skill set to
  write its result to a file **still writes the file**, even in Dry-run.
- Suggestion chips that only copy or paste. A chip that starts a task follows
  the mode.

## Other ways in

| Way in | In Dry-run and Guide |
|---|---|
| Instant commands | When no task is running, only questions like "what app is this" are answered at once. The rest goes to the model. |
| Other agents calling Aether's tools (`/mcp`) | They can read. Actions get "ERROR: not done. Aether is in Dry-run mode." (or "Guide mode"). |
| Replaying a skill directly | Refused. Through the agent, it follows the mode. |
| Starting a coding agent or sending it text | Refused. Stopping one still works. |
| Tools from a plugin you installed | A plugin says for itself whether a tool only reads, and Aether takes its word. A tool that says so runs. |

## Settings

In `config.yaml`, under `agent`:

| Key | Default | What it does |
|---|---|---|
| `mode` | `drive` | The mode until you pick one: `dry_run`, `background`, `drive` or `guide`. |
| `background_wait_s` | `20` | How long Background waits for you to pause, in seconds. |
| `dry_run_max_steps` | `12` | How many rounds of planning a dry run may take. |

- Once you pick a mode, it is saved in `mode.json` in Aether's data folder, and
  that wins over `agent.mode`.
- If that file cannot be read, or a mode name is wrong, Aether uses **Dry-run**
  on purpose. A broken setting should never make it act more.
- If you edit `agent.mode` while Aether is running, restart it so that every
  part of it agrees.
- On the command line, `python run.py --mode guide` sets the mode for that run.
  Without `--mode` it uses the saved one. Typing "guide mode" at the command
  line prompt does not switch.

## Check it on a real Mac

Do these in order. The first ones are the biggest unknowns. Use things you do not
mind losing.

For the Background steps, give the task by push to talk, or name the app in it,
so that Aether knows which app to work in.

1. **Does Aether's own input count as yours?** Type `background mode`. Say "in
   TextEdit, make a new document, type one, two and three, and press Return after
   each". Take your hands off. Every step should run, with short pauses. After the
   first step, the companion should not show "Waiting for you to pause".
2. **Same task, but type slowly in another app** once it starts. It should stop
   borrowing after a step or two, and the companion should show "Waiting for you
   to pause". Count how many steps got through.
3. **Does the companion get in the way of pointing?** Ask a question in talk mode,
   and try a suggestion chip, on something right beside or under the marker. Aether
   should name the thing under the marker, not the marker. Clicks should go through
   it.
4. **Does the tip land on the target?** In Drive, have it click things in the
   middle of the screen, near each edge and on a Dock icon. The tip should be on
   each one.
5. **Dry-run.** Type `dry run mode` and ask for a task with a few steps. Nothing
   on screen should change. The marker should be dashed, labels should start with
   "Would", and the answer should end with "Aether would:".
6. **Drive.** Type `drive mode` and run a task you know well. It should behave as
   it did before.
7. **Guide.** Type `guide mode` and say "show me how to turn on Bluetooth". It
   should point, and move on when you click. It should click nothing itself.
8. **A quiet step in Background.** With another app in front, ask it to press a
   named button in an app behind. Your pointer and window should stay put.
9. **Borrow and give back.** Ask it to press a key in an app behind, then take
   your hands off. After about 2 seconds that app should come forward, then your
   app and pointer should return.
10. **Switch apps while it looks.** In Background, ask it to click something you
    describe in words ("click the blue button near the top") in an app behind. While
    it is still looking, switch to another app. Nothing should be clicked.
11. **Behind your window.** Start typing in one app. Ask Aether, in Background, to
    open another app, then a link, then to press a named button there. Each should
    stay behind, and your typing should keep going where it was.
12. **Touch the Mac during a borrow** without switching apps (move the mouse
    during a long bit of typing). Aether's app may stay in front. Check where
    your next keys go.
13. **STOP during a wait.** Keep moving the mouse until the companion says it is
    waiting, then press STOP. The task should end at once and nothing should
    happen afterwards.
14. **Let a wait run out.** Keep moving the mouse for more than 20 seconds. The
    step should be given up, not forced.
15. **A second display**, placed left of or above the main one. The marker should
    cross to it and land in the right place.
16. **Reduce Motion** on. The marker should fade to new spots without flying or
    pulsing.
17. **Hide the companion with a confirmation open.** Make an empty folder called
    `aether-test` on your Desktop. In Drive, type "run the shell command
    rm -rf ~/Desktop/aether-test". When Aether asks, turn off **Show companion**.
    The confirmation should stay. Turn it back on.
18. **Screenshot.** Take one with Command-Shift-3, and share your screen if you
    can. The companion should not be in either. If it is, that is the best effort
    limit.
19. **A guide right after switching.** Start a long task in Drive, switch to
    Guide in the menu while it runs, then ask "show me how to turn on
    Bluetooth". The task should stop and the guide should start and stay.
20. **Guide with Mail closed** (with the Mail integration on). Quit Mail and ask
    it to search your mail. You should hear it is not open, and Mail should not
    start. Open Mail and ask again.
21. **Voice cannot raise the mode.** In Guide, say "drive mode". It should be
    refused. Then type `drive mode`. It should work.
22. **Lose the sidecar.** Stop it during a task. The companion should go back to
    rest and stop showing the task.
23. **Replay a skill with two clicks directly in Background.** See how far it
    gets.
24. **Quit and reopen the working app** during a Background run. The next step
    should go to the reopened app, or be refused until it is read again.
25. **An app that runs under another name,** such as "Visual Studio Code". Ask for
    it by name in Background. Aether should find it.
26. **Attached Chrome** (`browser.attach_mode: cdp`). In Background, have it open a
    page and fill a field. Chrome should stay behind.
27. **Full screen and other Spaces.** The companion should still show over a full
    screen app and after you switch Spaces.
28. **"Do it for me" in Drive.** Start a guide, say "do it for me". Aether should
    start at once. When it is done, say a new request. It should be treated as a
    new request, not as a guide control.
