import AppKit
import SwiftUI

/// A talk request fired speculatively (before push-to-talk was released), on a
/// settled partial transcript. `tokens`/`done` buffer the streamed reply so it
/// can be replayed instantly if the final transcript matches; `task` is the
/// in-flight (or finished) POST /talk request itself.
private struct SpeculativeTalk {
    let id: String
    let text: String
    var tokens: [String] = []
    var done = false
    let task: Task<TalkReply, Error>
}

@MainActor
final class AppState: ObservableObject {
    @Published var goalText = ""
    @Published var showOnboarding = false
    @Published var showMainWindow = false
    @Published var lastResult = ""
    @Published var isPTTHeld = false
    @Published var bargeInEnabled = true
    @Published var ambientActive = false
    @Published var feedbackText = ""
    @Published var fleetSessionStates: [String: String] = [:]
    /// How much Aether may do. The sidecar keeps it and enforces it.
    @Published private(set) var mode: AgentMode = .drive
    /// Counts the requests to change the mode, to tell the answer to the latest one.
    private var modeRequests = 0
    /// Counts the times STOP was pressed.
    private var stops = 0

    var fleetActiveCount: Int {
        fleetSessionStates.values.filter {
            ["starting", "running", "awaiting_input"].contains($0)
        }.count
    }

    private var voiceSettings = VoiceSettings()
    private var betaSettings = BetaSettings()
    @Published private(set) var liveSettings = LiveSettings()
    /// Between asking for Live and connecting to it, while the sidecar is asked for the
    /// disclosure or told of the consent. STOP clears it, and then Live does not start.
    private var liveStarting = false
    /// What Live was last asked to start with, for after the consent sheet.
    private var liveRequest: (source: String, text: String?) = ("menu", nil)
    /// The user said "Not now". Until they accept, "Hey Aether" works as it does without Live.
    private var liveDeclined = false
    /// Turns the wake listener that Live replaced back on.
    private var resumeWake: (() -> Void)?
    private var pendingConfirmId: String? {
        didSet {
            if let old = oldValue, old != pendingConfirmId { clickOnlyConfirms.remove(old) }
        }
    }
    /// Confirmations shown as click only while Live was on. They stay so when it ends.
    private var clickOnlyConfirms: Set<String> = []
    private var pendingQuestionId: String?
    /// Conversation of the last run; a request within `followUpWindow` of it
    /// continues the conversation, so "now do the same for…" has context.
    private var sessionId: String?
    private var lastRunEnded: Date?
    private let followUpWindow: TimeInterval = 600

    let world = WorldModel()
    let client = OrchestratorClient()
    let audio = AudioEngine()
    let stt = STTBridge()
    let tts = TTSBridge()
    lazy var voice = VoicePipeline(audio: audio, stt: stt, tts: tts)
    let wakeWord = WakeWordDetector()
    /// On-device "Hey Aether …" (beta.wake_word_engine: speech).
    lazy var speechWake: SpeechWakeListener = {
        let listener = SpeechWakeListener(stt: stt)
        listener.isBusy = { [weak self] in
            guard let self else { return true }
            return self.isPTTHeld || self.isTalkHeld || self.tts.isSpeaking || self.client.isRunning
                || self.dictation.state != .idle || self.quickSkills.recordingSkillId != nil
        }
        listener.wakeAloneIsEnough = { [weak self] in
            guard let self else { return false }
            return self.wakeStartsLiveNow(engine: "speech")
        }
        listener.onCommand = { [weak self] command in
            guard let self else { return }
            self.world.transcript = command
            self.world.currentStep = "Heard: \(command)"
            self.refreshHUD()
            if self.wakeStartsLiveNow(engine: "speech") {
                self.startLive(source: "wake", text: command.isEmpty ? nil : command)
            } else {
                self.routeSpokenText(command)
            }
        }
        return listener
    }()
    lazy var ambient = AmbientListeningController(audio: audio, wake: wakeWord)
    let hud = HUDPanel()
    let commandBar = CommandBarPanel()
    let confirmation = ConfirmationPanel()
    let questionPanel = QuestionPanel()
    /// The app's own question after "do it for me". Apart from `questionPanel`, which is the
    /// agent's, so that neither closes the other.
    private let handoffPanel = QuestionPanel()
    let overlay = OverlayController()
    private let companion = CompanionController()
    /// What the companion shows. Its rest point is set before it is first drawn.
    private var companionModel = CompanionModel(rest: .zero)
    private var companionTicker: Task<Void, Never>?
    private let talkHotkey = ModifierHoldController()
    @Published var isTalkHeld = false
    private var talkPointer: CGPoint?
    private var talkSessionId: String?
    // Streamed talk answers: spoken clause by clause as talk_token events arrive.
    private var streamingTalkId: String?
    private var talkSplitter = ClauseSplitter()
    private var talkPartial = ""
    private var talkStreamed = false
    private var talkDoneSeen = false
    private var speechChain: Task<Void, Never>?
    private var fillerTask: Task<Void, Never>?
    /// Said when an answer takes a moment to start (synthesized ahead of time).
    static let fillers = ["One moment.", "Let me look.", "Okay, checking."]
    /// Release-of-keys instant, consumed once by the first spoken ANSWER clause
    /// (never a filler) to report `first_audio_ms`; cleared if the round ends
    /// without ever speaking an answer.
    private var pendingTalkReleaseAt: Date?
    /// Bumped on every fresh talk (beginTalk, askTalk/adoptSpeculation start, STOP)
    /// so a reply for a superseded round is dropped instead of shown or spoken.
    private var talkGeneration = 0
    /// Bumped whenever queued speech should go silent (STOP, a new talk or PTT
    /// round starting) so every chained clause — not just the newest — checks
    /// before it speaks.
    private var speechGeneration = 0
    // Talk mode speculation: start the model on a settled partial transcript,
    // before the user releases the talk chord.
    private var talkRecognizer: PartialRecognizer?
    private var speculationPolicy = SpeculationPolicy()
    private var speculationTicker: Task<Void, Never>?
    private var speculation: SpeculativeTalk?
    // An agent run's streamed reply (token events), per step.
    private var streamStep = -1
    private var streamText = ""
    private var activeGuideId: String?
    let nativeEffector = NativeEffectorServer(port: AetherConfig.nativeEffectorPort)
    lazy var stopController = StopController { [weak self] in
        self?.handleStop()
    }
    private let pttHotkey = PTTHotkeyController()
    private let commandBarHotkey = CommandBarHotkeyController()
    /// ⌃⌘A opens the chat window.
    private let chatHotkey = CommandBarHotkeyController(modifiers: [.control, .command], keyCode: 0)
    lazy var chat: ChatStore = {
        let store = ChatStore(client: client)
        store.app = self
        return store
    }()
    private let chatWindow = ChatWindowController()
    /// ⌃⌥D dictates into the focused field; ⌃⌥T rewrites the selection.
    private let dictationHotkey = CommandBarHotkeyController(modifiers: [.control, .option],
                                                             keyCode: 2)
    private let transformHotkey = CommandBarHotkeyController(modifiers: [.control, .option],
                                                             keyCode: 17)
    lazy var dictation = DictationController(audio: audio, client: client)
    /// Quick skills on ⌃⌥1–9 (prompt + capture + destination).
    lazy var quickSkills = QuickSkillsController(client: client, audio: audio)
    /// Screen memory status, pause and delete (menu bar), when it is turned on.
    lazy var screenMemory = ScreenMemoryController(client: client)
    /// Polite proactive hints (hints.enabled), shown top-right with their reason.
    lazy var hints = HintController(client: client)
    /// Meeting notes, started from the menu bar after a consent prompt.
    lazy var meetings = MeetingRecorder(client: client)
    /// The next calendar meeting, shown in the menu bar when Calendar is connected.
    lazy var nextMeeting = NextMeetingController(client: client)
    private let transformPanel = TransformPanel()
    private let chipsPanel = ChipsPanel()
    private let chipsHotkey = CommandBarHotkeyController(modifiers: [.control, .option], keyCode: 8)
    /// ⌃⌥L starts and stops Live.
    private let liveHotkey = CommandBarHotkeyController(modifiers: AetherConfig.liveHotkeyModifiers,
                                                        keyCode: AetherConfig.liveHotkeyKeyCode)
    /// The hands-free session (docs/LIVE.md).
    lazy var live: LiveController = {
        let controller = LiveController()
        controller.aetherAudible = { [weak self] in
            guard let self else { return false }
            return self.tts.isSpeaking
        }
        controller.onChange = { [weak self] in
            guard let self else { return }
            self.updateLivePause()
            self.refreshHUD()
        }
        controller.onTranscript = { [weak self] role, text in
            guard let self else { return }
            if role == "user" {
                self.world.transcript = text
            } else {
                self.world.currentStep = text
            }
            self.refreshHUD()
        }
        controller.onProblem = { [weak self] message in self?.showStatus(message) }
        controller.onEnded = { [weak self] reason, message in self?.liveEnded(reason, message) }
        return controller
    }()
    private let liveConsent = LiveConsentPanel()
    let updateChecker = SparkleUpdateController()
    let sidecar = SidecarSupervisor()
    lazy var realtimeSession = RealtimeVoiceSession()
    private lazy var realtimePlayer = PCMStreamPlayer()
    private lazy var realtimeMic = RealtimeMicStreamer()
    /// Realtime voice replaces the transcribe → run → speak pipeline for push-to-talk.
    private var realtimeActive: Bool {
        voiceSettings.usesRealtimeMode && realtimeSession.isConnected
    }
    lazy var screenStream = ScreenStreamManager()

    init() {
        showOnboarding = !AetherConfig.hasCompletedOnboarding
        overlay.fliesArrow = !companion.isVisible
        voice.configure(energyThreshold: 0.02)
        voice.onMetrics = { [weak self] sttMs, ttsMs, voiceRttMs in
            Task { await self?.client.reportVoiceMetrics(sttMs: sttMs, ttsMs: ttsMs, voiceRttMs: voiceRttMs) }
        }
        pttHotkey.onBegin = { [weak self] in
            Task { @MainActor in self?.beginPTT() }
        }
        pttHotkey.onEnd = { [weak self] in
            Task { @MainActor in await self?.endPTT() }
        }
        talkHotkey.onBegin = { [weak self] point in
            Task { @MainActor in self?.beginTalk(at: point) }
        }
        talkHotkey.onEnd = { [weak self] in
            Task { @MainActor in await self?.endTalk() }
        }
        talkHotkey.onCancel = { [weak self] in
            Task { @MainActor in self?.cancelTalk() }
        }
        commandBarHotkey.onToggle = { [weak self] in
            Task { @MainActor in self?.toggleCommandBar() }
        }
        chatHotkey.onToggle = { [weak self] in
            Task { @MainActor in self?.openChat() }
        }
        dictationHotkey.onToggle = { [weak self] in
            Task { @MainActor in
                guard let self, !self.isPTTHeld else { return }
                await self.dictation.toggle()
            }
        }
        chipsHotkey.onToggle = { [weak self] in
            Task { @MainActor in await self?.showChips() }
        }
        liveHotkey.onToggle = { [weak self] in
            Task { @MainActor in self?.toggleLive(source: "hotkey") }
        }
        transformHotkey.onToggle = { [weak self] in
            Task { @MainActor in
                guard let self else { return }
                await self.transformPanel.begin(client: self.client) { self.showStatus($0) }
            }
        }
        ambient.onWake = { [weak self] in
            Task { @MainActor in await self?.handleWakeWord() }
        }
        wakeWord.onWake = { [weak self] in
            Task { @MainActor in await self?.handleWakeWord() }
        }
    }

    func bootstrap() {
        _ = AuditKeychain.ensureKey()
        sidecar.start()  // launch + supervise our own sidecar (Phase 7)
        // Persistent event stream: proactive triggers can auto-run when idle
        // (Phase 11). Server-side double-gates auto_run, so a run_request here
        // is already approved to execute.
        Task { [weak self] in
            await self?.client.subscribeEvents { event in
                Task { @MainActor in self?.handleBackgroundEvent(event) }
            }
        }
        startCompanionTicker()
        nativeEffector.start()  // loopback capture endpoint for the sidecar
        stopController.isActive = { [weak self] in
            guard let self else { return false }
            return self.client.isRunning || self.activeGuideId != nil || self.streamingTalkId != nil
                || self.tts.isSpeaking || self.overlay.isShowing || self.pendingConfirmId != nil
                || self.live.isOn || self.liveStarting
        }
        stopController.onTripleControl = { [weak self] in self?.toggleAlwaysListening() }
        stopController.start()
        pttHotkey.start()
        talkHotkey.start()
        commandBarHotkey.start()
        chatHotkey.start()
        dictationHotkey.start()
        transformHotkey.start()
        chipsHotkey.start()
        liveHotkey.start()
        // These three report each start and end of a recording, which pauses Live.
        dictation.onStatus = { [weak self] status in
            self?.showStatus(status)
            self?.updateLivePause()
        }
        quickSkills.onStatus = { [weak self] status in
            self?.showStatus(status)
            self?.updateLivePause()
        }
        quickSkills.speak = { [weak self] text in await self?.speakWithBargeIn(text) }
        Task { await quickSkills.reload() }
        screenMemory.onStatus = { [weak self] status in self?.showStatus(status) }
        screenMemory.start()
        hints.isBusy = { [weak self] in
            guard let self else { return true }
            return self.client.isRunning || self.isPTTHeld || self.isTalkHeld || self.tts.isSpeaking
                || self.pendingConfirmId != nil || self.overlay.isShowing
                || self.dictation.state != .idle || self.activeGuideId != nil
        }
        hints.start()
        meetings.onStatus = { [weak self] status in
            self?.showStatus(status)
            self?.updateLivePause()
        }
        nextMeeting.start()
        audio.refreshMicPermission()
        stt.refreshAuthorization()
        Task {
            await client.checkHealth()
            await loadMode()
            if let settings = await client.fetchVoiceConfig() {
                voiceSettings = settings
                bargeInEnabled = settings.bargeIn
                voice.configure(energyThreshold: settings.vadEnergyThreshold)
                tts.voiceSettings = settings
                tts.groqSynthesize = { [weak self] text in
                    guard let self else { return Data() }
                    return try await self.client.synthesize(text: text)
                }
                tts.groqSynthesizeStream = { [weak self] text in
                    guard let self else { return Data() }
                    return try await self.client.synthesizeStream(text: text)
                }
                await tts.prewarm(Self.fillers)
                if settings.usesRealtimeMode {
                    wireRealtime()
                    await realtimeSession.connect()
                }
            }
            if let settings = await client.fetchLiveConfig() {
                liveSettings = settings
            }
            if let beta = await client.fetchBetaConfig() {
                betaSettings = beta
                applyBetaSettings(beta)
            }
            refreshHUD()
            await updateChecker.checkIfNeeded()
        }
    }

    private func applyBetaSettings(_ beta: BetaSettings) {
        // The loopback server always runs (screen capture); click/type through
        // it stays behind the beta flag.
        nativeEffector.allowInvoke = beta.nativeEffectors
        if !nativeEffector.isRunning {
            nativeEffector.start()
        }
        if beta.wakeWord && beta.wakeWordEngine == "speech" {
            // On-device recognizer only: no energy gate, audio stays on the Mac.
            ambientActive = true
            speechWake.start()
        } else if beta.ambientListening || beta.wakeWord {
            ambientActive = true
            startAmbient(beta)
        }
        if beta.continuousScreenStream {
            startScreenStream(fps: beta.screenStreamFPS)
        }
        CrashReporter.installIfEnabled(beta.crashReporting)
    }

    private func startAmbient(_ beta: BetaSettings) {
        // The engine first: `ambient.start` only sets up Porcupine's audio when it is chosen.
        wakeWord.engine = beta.wakeWordEngine == "porcupine" ? .porcupine : .energy
        ambient.start(threshold: voiceSettings.vadEnergyThreshold)
        wakeWord.isListening = beta.wakeWord
    }

    private func startScreenStream(fps: Double) {
        Task {
            await screenStream.start(fps: fps) { [weak self] width, height, hash in
                guard let self else { return }
                Task {
                    await self.client.postScreenPercept(
                        width: width,
                        height: height,
                        fps: fps,
                        note: "frame \(hash)"
                    )
                }
            }
        }
    }

    func toggleCommandBar() {
        let binding = Binding<String>(
            get: { [weak self] in self?.goalText ?? "" },
            set: { [weak self] in self?.goalText = $0 }
        )
        commandBar.toggle(
            goalText: binding,
            isRunning: client.isRunning,
            onSubmit: { [weak self] goal in self?.submitGoal(goal, origin: .typed) }
        )
    }

    func refreshHUD() {
        hud.show(
            world: world,
            audio: audio,
            voice: voice,
            isRunning: client.isRunning,
            sidecarOK: client.healthOK,
            ambientActive: ambientActive && !live.isOn,     // Live turns the wake listener off
            fleetActiveCount: fleetActiveCount,
            liveState: live.state,
            liveSummary: live.summary,
            mode: mode,
            onStop: { [weak self] in self?.handleStop() }
        )
        hud.setClickThrough(!client.isRunning && !audio.isRecording && pendingConfirmId == nil
                            && !live.isOn)
        updateCompanion()
    }

    // MARK: - The mode (docs/superpowers/specs/2026-12-28-companion-modes-design.md)

    /// The mode the sidecar has kept. When it can't be asked, the first event of /events tells it.
    private func loadMode() async {
        do {
            adoptMode(try await client.getMode())
        } catch {
            NSLog("[Aether] could not load the mode: %@", error.localizedDescription)
        }
    }

    /// Change the mode, for `source`: menu, typed, voice or auto. Returns why it was not changed,
    /// which also shows in the HUD, or nil when it was.
    @discardableResult
    func setMode(_ new: AgentMode, source: String) async -> String? {
        modeRequests += 1
        let request = modeRequests
        do {
            let answer = try await client.setMode(new, source: source)
            // The answer to a switch that stops a task can come after that to a later switch.
            if request == modeRequests { adoptMode(answer) }
            return nil
        } catch {
            showStatus(error.localizedDescription)
            return error.localizedDescription
        }
    }

    /// `new` is in effect.
    private func adoptMode(_ new: AgentMode) {
        guard new != mode else { return }
        mode = new
        if new.acts {
            closeHandoffQuestion()     // Aether can act now, so there is nothing left to switch
        } else {
            // The sidecar stopped what was running and answered no to what it asked.
            if pendingConfirmId != nil {
                pendingConfirmId = nil
                confirmation.hide()
            }
            if pendingQuestionId != nil {
                pendingQuestionId = nil
                questionPanel.hide()
            }
        }
        refreshHUD()
    }

    /// "Guide mode": a request that only sets the mode. It starts no run and leaves a running
    /// one to the sidecar. `observer` gets the answer as the end of a run.
    private func runModeCommand(_ new: AgentMode, origin: GoalOrigin,
                                observer: ((SidecarEvent) -> Void)? = nil) {
        Task {
            let problem = await setMode(new, source: origin.modeSource)
            let answer = problem ?? new.announcement
            if problem == nil {
                observer?(.done(result: answer, world: nil))
            } else {
                observer?(.error(answer))
            }
            showStatus(answer)
            if origin == .spoken { await speakWithBargeIn(answer) }
        }
    }

    /// "Do it for me" in a guide, in a mode in which Aether can't. A goal without a guide (a
    /// trigger's) never asks.
    nonisolated static func handoffNeedsPrompt(mode: AgentMode, guideId: String?) -> Bool {
        guideId != nil && !mode.acts
    }

    /// The mode picked in the handoff question. Nil: none, so nothing runs.
    nonisolated static func handoffChoice(_ answer: String?) -> AgentMode? {
        AgentMode.allCases.first { $0.acts && $0.label == answer }
    }

    /// What to answer a new task while one is being followed, or nil: go ahead. Sending it
    /// would take the stream of the running one away, and the sidecar would then turn the new
    /// one down, so the running one would go on unseen and its answer would never arrive.
    nonisolated static func busyAnswer(isRunning: Bool) -> String? {
        isRunning
            ? "Not done. Aether is still working on a task. Say stop first, or ask again when it is done."
            : nil
    }

    /// Not over a confirmation or a question of the agent, which would be hidden behind it.
    nonisolated static func handoffMayAsk(confirmId: String?, questionId: String?) -> Bool {
        confirmId == nil && questionId == nil
    }

    /// Why the handoff question is not shown. The guide is over by then, so "do it for me"
    /// said once more would not reach it.
    private static let handoffNotAsked =
        "Not done. Answer what is open first, then start the guide again."

    private static let handoffQuestion = "Switch modes to let Aether do it?"

    /// The handoff question is about a goal that something newer has taken the place of. Nothing
    /// happens when it is not open, as after a click on one of its own buttons.
    private func closeHandoffQuestion() {
        guard handoffPanel.isVisible else { return }
        handoffPanel.hide()
        if world.currentStep == Self.handoffQuestion { world.currentStep = "" }
    }

    private func askToSwitchModes(for goal: String) {
        guard Self.handoffMayAsk(confirmId: pendingConfirmId, questionId: pendingQuestionId) else {
            showStatus(Self.handoffNotAsked)
            return
        }
        showStatus(Self.handoffQuestion)
        handoffPanel.show(question: Self.handoffQuestion,
                          options: AgentMode.allCases.filter(\.acts).map(\.label),
                          choicesOnly: true) { [weak self] answer in
            guard let self else { return }
            self.showStatus("")
            guard let chosen = Self.handoffChoice(answer) else { return }
            let stopsBefore = self.stops
            Task {
                // The user clicked, which may set any mode.
                guard await self.setMode(chosen, source: "menu") == nil,
                      self.stops == stopsBefore else { return }
                guard !self.client.isRunning else {
                    self.showStatus("Not done, something else is running.")
                    return
                }
                self.submitGoal(goal, origin: .auto)
            }
        }
    }

    // MARK: - The companion

    /// Show or hide the companion. Nothing else in the app depends on it, but that the pointer
    /// overlay's own arrow flies only without it.
    var showsCompanion: Bool {
        get { companion.isVisible }
        set {
            objectWillChange.send()
            companion.isVisible = newValue
            overlay.fliesArrow = !newValue
        }
    }

    /// Whether the app hears the user now, by whichever way.
    nonisolated static func companionListening(pttHeld: Bool, talkHeld: Bool, recording: Bool,
                                               live: LiveState) -> Bool {
        pttHeld || talkHeld || recording || live == .listening || live == .hearing
    }

    /// Some of what the companion shows runs out, and the user can drag the HUD it rests beside.
    private func startCompanionTicker() {
        guard companionTicker == nil else { return }
        companionTicker = Task { @MainActor [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 500_000_000)
                guard let self else { return }
                self.updateCompanion()
            }
        }
    }

    /// Seconds from a fixed start, for everything that `companionModel` is told.
    private var companionClock: TimeInterval { ProcessInfo.processInfo.systemUptime }

    /// Tell the model what the app knows and draw what comes of it. Every change to what counts
    /// as listening is followed by `refreshHUD`, which calls this.
    private func updateCompanion() {
        let now = companionClock
        if let rest = companion.restPoint(beside: hud.frame) { companionModel.setRest(rest) }
        companionModel.setListening(
            Self.companionListening(pttHeld: isPTTHeld, talkHeld: isTalkHeld,
                                    recording: audio.isRecording, live: live.state),
            now: now)
        companionModel.tick(now: now)
        companion.render(companionModel.display, mode: mode)
    }

    /// Triple-tap Control: listen for "Hey Aether …" until tapped again. The on-device
    /// recognizer is used, so audio stays on this Mac; the HUD shows it is listening.
    func toggleAlwaysListening() {
        guard !live.isOn else {
            showStatus("Live is on and listening already")
            return
        }
        if ambientActive {
            speechWake.stop()
            ambient.stop()
            ambientActive = false
            showStatus("Stopped listening")
            return
        }
        stt.refreshAuthorization()
        guard stt.speechAuthorized else {
            showStatus("Allow Speech Recognition in System Settings to use always-on listening")
            return
        }
        ambientActive = true
        speechWake.start()
        showStatus("Listening for “Hey Aether …” · triple-tap Control to stop")
    }

    // MARK: - Live mode (docs/LIVE.md)

    /// Stop Live, or start it, after the consent sheet when that is needed.
    func toggleLive(source: String = "menu") {
        if live.isOn {
            Task { await live.stop() }
        } else {
            startLive(source: source, text: nil)
        }
    }

    /// Whether "Hey Aether" starts Live. Never with the energy engine, which reacts to any
    /// loud noise.
    nonisolated static func wakeMayStartLive(engine: String, settings: LiveSettings) -> Bool {
        settings.enabled && settings.wakeStartsLive && (engine == "speech" || engine == "porcupine")
    }

    /// Not while "Hey Aether, …" has something to answer: a guide, a confirmation, a question.
    /// Nor when the user declined Live, or is about to answer whether to start it.
    private func wakeStartsLiveNow(engine: String) -> Bool {
        !liveDeclined && !liveStarting && !liveConsent.isShowing
            && activeGuideId == nil && pendingConfirmId == nil && pendingQuestionId == nil
            && Self.wakeMayStartLive(engine: engine, settings: liveSettings)
    }

    /// The request that was said to "Hey Aether" and has to run without Live, because Live
    /// did not come on. `endReason` is that of `LiveController.onEnded`, nil when it did not
    /// get to start. Nil when there is none, or when the user stopped it.
    nonisolated static func commandWithoutLive(source: String, text: String?, wasReady: Bool,
                                               endReason: String?) -> String? {
        guard source == "wake", !wasReady, endReason != "user", endReason != "stop",
              let command = text?.trimmingCharacters(in: .whitespacesAndNewlines),
              !command.isEmpty else { return nil }
        return command
    }

    /// The request was not said to what has come up since, and must not answer it. A mode command
    /// answers nothing.
    nonisolated static func mayRunWithoutLive(_ command: String, somethingOpen: Bool) -> Bool {
        !somethingOpen || ModeCommand.parse(command) != nil
    }

    /// Live did not come on: run what "Hey Aether" was asked for as if there was no Live.
    private func runWithoutLive(wasReady: Bool = false, endReason: String? = nil) {
        let command = Self.commandWithoutLive(source: liveRequest.source, text: liveRequest.text,
                                              wasReady: wasReady, endReason: endReason)
        liveRequest = ("menu", nil)
        guard let command else { return }
        let somethingOpen = pendingConfirmId != nil || pendingQuestionId != nil
            || activeGuideId != nil
        guard Self.mayRunWithoutLive(command, somethingOpen: somethingOpen) else {
            showStatus("Not done, please ask again: \(command)")
            return
        }
        routeSpokenText(command)
    }

    /// Live would hear what is being said to push-to-talk too.
    private func pushToTalkBlocksLive() -> Bool {
        guard isPTTHeld else { return false }
        showStatus("Finish push-to-talk first, then start Live")
        return true
    }

    private func startLive(source: String, text: String?) {
        guard liveSettings.enabled, !live.isOn, !liveStarting, !pushToTalkBlocksLive()
        else { return }
        liveStarting = true
        // With the sheet open, "Hey Aether" may have asked for something already: keep that.
        if !liveConsent.isShowing { liveRequest = (source, text) }
        showStatus("Starting Live…")
        Task {
            let disclosure = await client.fetchLiveDisclosure()
            guard liveStarting else { return }     // STOP came in between
            liveStarting = false
            showStatus("")
            if let disclosure, !disclosure.consented {
                askLiveConsent(disclosure)
            } else {
                // With no disclosure Live can't run, and the sidecar's refusal says why.
                await connectLive(summary: disclosure?.summary ?? "")
            }
        }
    }

    private func askLiveConsent(_ disclosure: LiveDisclosure) {
        liveConsent.show(disclosure) { [weak self] accepted in
            guard let self else { return }
            self.liveDeclined = !accepted
            guard accepted else {
                self.runWithoutLive()
                return
            }
            self.liveStarting = true
            Task {
                let saved = await self.client.acceptLiveConsent(key: disclosure.key)
                guard self.liveStarting else { return }     // STOP came in between
                self.liveStarting = false
                guard saved else {
                    self.showStatus("Couldn't save your answer. Try starting Live again.")
                    self.runWithoutLive()
                    return
                }
                await self.connectLive(summary: disclosure.summary)
            }
        }
    }

    private func connectLive(summary: String) async {
        guard !live.isOn else { return }
        guard !pushToTalkBlocksLive() else {
            runWithoutLive()
            return
        }
        // Live hears everything itself.
        if speechWake.isRunning {
            speechWake.stop()
            resumeWake = { [weak self] in self?.speechWake.start() }
        } else if ambient.isActive {
            ambient.stop()
            resumeWake = { [weak self] in
                guard let self else { return }
                self.startAmbient(self.betaSettings)
            }
        }
        live.prepare(summary: summary, energyThreshold: voiceSettings.vadEnergyThreshold)
        await live.start(source: liveRequest.source, text: liveRequest.text)
    }

    private func liveEnded(_ reason: String, _ message: String?) {
        resumeWake?()
        resumeWake = nil
        switch reason {
        case "consent":
            // What Live would send changed since the user accepted.
            Task {
                if let disclosure = await client.fetchLiveDisclosure() {
                    askLiveConsent(disclosure)
                } else {
                    showStatus("Live did not start. Try again.")
                    runWithoutLive()
                }
            }
        case "error":
            showStatus(message ?? "Live ended because of a problem.")
            runWithoutLive(wasReady: live.wasReady, endReason: reason)
        case "idle":
            showStatus("Live ended: nothing was said for a while.")
        default:
            refreshHUD()
        }
    }

    /// While something else records the microphone, its words are not for Live.
    private func updateLivePause() {
        guard live.isOn else { return }
        if isTalkHeld || dictation.state == .recording || quickSkills.recordingSkillId != nil
            || meetings.active != nil {
            live.pause()
        } else {
            live.resume()
        }
    }

    /// A short status line in the HUD (dictation, transform).
    private func showStatus(_ text: String) {
        world.currentStep = text
        refreshHUD()
    }

    /// Open the chat window, optionally on one conversation.
    func openChat(session: String? = nil) {
        chatWindow.show(store: chat)
        if let session { Task { await chat.open(session) } }
    }

    /// Run a request. The chat window passes its conversation and an observer
    /// that receives every run event; other callers continue the last
    /// conversation when it ended recently. `origin` has no default, so that every
    /// caller says where the goal came from: only a typed one may raise the mode.
    func submitGoal(_ goal: String, chatSession: String? = nil, origin: GoalOrigin,
                    observer: ((SidecarEvent) -> Void)? = nil) {
        let trimmed = goal.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        if let new = ModeCommand.parse(trimmed) {
            runModeCommand(new, origin: origin, observer: observer)
            return
        }
        closeHandoffQuestion()
        if GuideIntent.isGuideRequest(trimmed), activeGuideId == nil {
            startGuide(trimmed)
            return
        }
        if let busy = Self.busyAnswer(isRunning: client.isRunning) {
            observer?(.error(busy))
            showStatus(busy)
            if origin == .spoken { Task { await speakWithBargeIn(busy) } }
            return
        }
        world.reset()
        world.goal = trimmed
        world.transcript = trimmed
        world.status = "working"
        refreshHUD()

        var options = RunOptions()
        options.origin = origin
        if observer != nil {
            options.sessionId = chatSession
        } else if let sid = sessionId, let ended = lastRunEnded,
                  Date().timeIntervalSince(ended) < followUpWindow {
            options.sessionId = sid
        }
        client.run(goal: trimmed, options: options) { [weak self] event in
            guard let self else { return }
            observer?(event)
            switch event {
            case .runStart(_, let g):
                self.streamStep = -1
                self.streamText = ""
                self.world.goal = g
                self.world.transcript = g
                self.world.status = "working"
            case .hud(let hud):
                self.world.apply(hud: hud)
            case .say(let text):
                Task { await self.speakWithBargeIn(text) }
            case .done(let result, let snap):
                self.lastRunEnded = Date()
                self.questionPanel.hide()
                self.pendingQuestionId = nil
                self.world.apply(world: snap)
                self.world.status = "idle"
                // An instant command ("scroll down") has no result: its label stays, unspoken.
                if !result.isEmpty {
                    self.lastResult = result
                    self.world.currentStep = result
                    Task { await self.speakWithBargeIn(result) }
                }
            case .error(let msg):
                self.lastRunEnded = Date()
                self.questionPanel.hide()
                self.pendingQuestionId = nil
                self.lastResult = msg
                self.world.status = "idle"
                self.world.currentStep = msg
            case .stopped:
                self.world.status = "stopped"
                self.world.currentStep = "Stopped"
            case .ping:
                break
            case let .confirmRequest(requestId, description, grant, voiceOK):
                if self.pendingConfirmId != requestId {
                    self.showConfirmation(requestId: requestId, description: description,
                                          grant: grant, voiceOK: voiceOK)
                }
            case let .draftRequest(requestId, description, fields, voiceOK):
                if self.pendingConfirmId != requestId {
                    self.showDraft(requestId: requestId, description: description, fields: fields,
                                   voiceOK: voiceOK)
                }
            case .fleet(let payload):
                if let sid = payload["session_id"] as? String,
                   let state = payload["state"] as? String {
                    self.fleetSessionStates[sid] = state
                }
            case .runRequest:
                break  // proactive auto-run is handled by the persistent /events stream
            case .companion, .modeChanged, .eventsStreamOpened, .eventsStreamClosed:
                break  // only on the /events stream
            case .question(let requestId, let question, let options):
                if self.pendingQuestionId != requestId {
                    self.showQuestion(requestId: requestId, question: question, options: options)
                }
            case .session(let sid):
                self.sessionId = sid
            case .pointer(let targets):
                self.overlay.show(targets: targets)
            case .guideStep, .guideDone, .talkToken, .talkDone, .requestOver, .liveTaskDone:
                self.handleBackgroundEvent(event)
            case let .token(step, text):
                // The model's reply as it streams, shown until the next action.
                if step != self.streamStep {
                    self.streamStep = step
                    self.streamText = ""
                }
                self.streamText += text
                self.world.currentStep = self.streamText
                    .trimmingCharacters(in: .whitespacesAndNewlines)
            case .step(let payload):
                if (payload["type"] as? String) == "tool_call",
                   let desc = payload["description"] as? String {
                    self.world.currentStep = desc
                }
            }
            self.refreshHUD()
        }
    }

    private func showDraft(requestId: String, description: String, fields: [DraftField],
                           voiceOK: Bool) {
        pendingConfirmId = requestId
        if live.isOn && !voiceOK { clickOnlyConfirms.insert(requestId) }
        world.currentStep = "Check the draft before it goes out"
        refreshHUD()
        confirmation.showDraft(
            description: description, fields: fields,
            onSend: { [weak self] edits in
                guard let self else { return }
                Task { await self.client.submitConfirmation(requestId: requestId, approved: true,
                                                            edits: edits) }
                self.pendingConfirmId = nil
                self.refreshHUD()
            },
            onDecline: { [weak self] in
                guard let self else { return }
                Task { await self.client.submitConfirmation(requestId: requestId, approved: false) }
                self.pendingConfirmId = nil
                self.refreshHUD()
            })
        // Only Live reads a draft out, and only one that a spoken yes may send.
        if live.isOn && voiceOK {
            Task {
                await speakConfirmationPrompt(requestId: requestId, description: description,
                                              voiceOK: voiceOK)
            }
        }
    }

    private func showConfirmation(requestId: String, description: String, grant: String,
                                  voiceOK: Bool) {
        pendingConfirmId = requestId
        if live.isOn && !voiceOK { clickOnlyConfirms.insert(requestId) }
        world.currentStep = "Confirm: \(description)"
        refreshHUD()
        confirmation.show(
            description: description,
            grant: grant,
            voiceOK: voiceOK || !live.isOn,
            onApprove: { [weak self] remember in
                guard let self else { return }
                Task { await self.client.submitConfirmation(requestId: requestId, approved: true,
                                                            remember: remember) }
                self.pendingConfirmId = nil
                self.refreshHUD()
            },
            onDecline: { [weak self] in
                guard let self else { return }
                Task { await self.client.submitConfirmation(requestId: requestId, approved: false) }
                self.pendingConfirmId = nil
                self.refreshHUD()
            }
        )
        Task {
            await speakConfirmationPrompt(requestId: requestId, description: description,
                                          voiceOK: voiceOK)
        }
    }

    /// Events from the persistent /events stream (proactive runs, guide mode).
    func handleBackgroundEvent(_ event: SidecarEvent) {
        switch event {
        case let .draftRequest(requestId, description, fields, voiceOK):
            guard pendingConfirmId != requestId else { return }
            showDraft(requestId: requestId, description: description, fields: fields,
                      voiceOK: voiceOK)
        case let .confirmRequest(requestId, description, grant, voiceOK):
            // Runs started elsewhere (realtime voice, triggers) ask here too; a run's own
            // stream may deliver the same request, so show it once.
            guard pendingConfirmId != requestId else { return }
            showConfirmation(requestId: requestId, description: description, grant: grant,
                             voiceOK: voiceOK)
        case .requestOver(let requestId):
            // Answered by voice in Live, or timed out: the panel has nothing left to ask.
            if pendingConfirmId == requestId {
                pendingConfirmId = nil
                confirmation.hide()
                refreshHUD()
            }
            if pendingQuestionId == requestId {
                pendingQuestionId = nil
                questionPanel.hide()
                refreshHUD()
            }
        case .liveTaskDone(let result):
            lastResult = result
            showStatus(result)
        case let .question(requestId, question, options):
            guard pendingQuestionId != requestId else { return }
            showQuestion(requestId: requestId, question: question, options: options)
        case let .talkToken(id, text):
            if id == streamingTalkId {
                talkPartial += text
                world.currentStep = talkPartial.trimmingCharacters(in: .whitespacesAndNewlines)
                refreshHUD()
                for clause in talkSplitter.feed(text) { speakInOrder(clause) }
            } else {
                // Not (yet) adopted: buffer it, don't speak it.
                appendSpeculationToken(id: id, text)
            }
        case let .talkDone(id, _):
            if id == streamingTalkId {
                if let rest = talkSplitter.flush() { speakInOrder(rest) }
                talkDoneSeen = true
            } else {
                markSpeculationDone(id: id)
            }
        case let .runRequest(goal, _, guideId):
            if let guideId, guideId == activeGuideId {
                // The guide handed over: it is done, and what is said from now on is not for it.
                activeGuideId = nil
                overlay.clear()
                world.status = "idle"
            }
            guard !client.isRunning else { return }
            if Self.handoffNeedsPrompt(mode: mode, guideId: guideId) {
                askToSwitchModes(for: goal)
            } else {
                submitGoal(goal, origin: .auto)
            }
        case .companion(let event):
            companionModel.apply(event, now: companionClock)
            updateCompanion()
        case let .modeChanged(new, _):
            adoptMode(new)
        case .eventsStreamOpened:
            companionModel.streamReconnected()
        case .eventsStreamClosed:
            companionModel.streamLost()
            updateCompanion()
        case let .guideStep(id, index, total, say, target):
            closeHandoffQuestion()
            activeGuideId = id
            world.status = "guiding"
            world.currentStep = "Step \(index + 1) of \(total): \(say)"
            if let target {
                overlay.show(targets: [target], hold: 300)
            } else {
                overlay.clear()
            }
            refreshHUD()
            Task { await speakWithBargeIn(say) }
        case let .guideDone(id, status):
            guard id == activeGuideId else { return }
            activeGuideId = nil
            overlay.clear()
            world.status = "idle"
            world.currentStep = status == "done" ? "All done." : "Guide stopped."
            refreshHUD()
            if status == "done" { Task { await speakWithBargeIn("All done.") } }
        default:
            break
        }
    }

    func startGuide(_ request: String) {
        world.reset()
        world.goal = request
        world.status = "working"
        world.currentStep = "Working out the steps…"
        refreshHUD()
        Task {
            do {
                activeGuideId = try await client.startGuide(goal: request)
            } catch {
                world.status = "idle"
                world.currentStep = error.localizedDescription
                lastResult = error.localizedDescription
                refreshHUD()
            }
        }
    }

    private func showQuestion(requestId: String, question: String, options: [String]) {
        pendingQuestionId = requestId
        world.currentStep = "Question: \(question)"
        refreshHUD()
        questionPanel.show(question: question, options: options) { [weak self] answer in
            self?.answerQuestion(answer)
        }
    }

    /// Send the answer (typed, picked, or spoken with push-to-talk); nil skips.
    func answerQuestion(_ answer: String?) {
        guard let requestId = pendingQuestionId else { return }
        pendingQuestionId = nil
        questionPanel.hide()
        Task { await client.submitAnswer(requestId: requestId, answer: answer) }
        refreshHUD()
    }

    /// Forget the current conversation; the next request starts a new one.
    func newConversation() {
        sessionId = nil
        lastRunEnded = nil
    }

    nonisolated static func confirmPrompt(description: String, voiceOK: Bool,
                                          liveOn: Bool) -> String {
        liveOn && !voiceOK
            ? "Confirm: \(description). This one needs a click."
            : "Confirm: \(description). Say yes or no."
    }

    private func speakConfirmationPrompt(requestId: String, description: String,
                                         voiceOK: Bool) async {
        // Not over a reply of Live's, but no longer than 5 s.
        for _ in 0 ..< 50 where live.isPlaying {
            try? await Task.sleep(nanoseconds: 100_000_000)
        }
        guard pendingConfirmId == requestId else { return }     // answered or replaced meanwhile
        // Live may have ended during the wait, and what was click only still is.
        let liveOn = live.isOn || clickOnlyConfirms.contains(requestId)
        let played = await tts.speak(Self.confirmPrompt(description: description, voiceOK: voiceOK,
                                                        liveOn: liveOn))
        guard live.isOn && pendingConfirmId == requestId else { return }     // answered meanwhile
        if played {
            // Live takes a spoken answer from here on.
            await live.confirmPromptDone(requestId: requestId)
        } else {
            // The user may not have heard what a yes would approve.
            clickOnlyConfirms.insert(requestId)
            showStatus("Use the panel to confirm.")
        }
    }

    /// Queue speech behind whatever is already being said (streamed talk clauses).
    /// A filler is queued the same way but doesn't count as the answer.
    private func speakInOrder(_ text: String, isAnswer: Bool = true) {
        // The first answer clause of the round (never a filler) consumes the
        // pending release instant, so first_audio_ms measures release → the
        // answer actually starting, not a filler that may have played first.
        let releasedAt: Date? = (isAnswer && !talkStreamed) ? pendingTalkReleaseAt : nil
        if releasedAt != nil { pendingTalkReleaseAt = nil }
        if isAnswer {
            talkStreamed = true
            fillerTask?.cancel()
        }
        let generation = speechGeneration
        let previous = speechChain
        speechChain = Task { @MainActor [weak self] in
            await previous?.value
            guard let self, !Task.isCancelled, generation == self.speechGeneration else { return }
            if let releasedAt {
                self.tts.onPlaybackStart = { [weak self] in
                    let ms = Date().timeIntervalSince(releasedAt) * 1000
                    Task { await self?.client.reportVoiceMetrics(firstAudioMs: ms) }
                }
            }
            await self.speakWithBargeIn(text)
        }
    }

    func speakWithBargeIn(_ text: String) async {
        guard bargeInEnabled else {
            let start = Date()
            await tts.speak(text)
            await client.reportVoiceMetrics(ttsMs: Date().timeIntervalSince(start) * 1000)
            return
        }
        await voice.speakWithBargeIn(text) { [weak self] in
            guard let self else { return }
            self.world.currentStep = "Listening…"
            self.refreshHUD()
        }
        if !voice.partialTranscript.isEmpty {
            world.transcript = voice.partialTranscript
            handleVoiceConfirmation(voice.partialTranscript)
        }
    }

    nonisolated static func voiceMayAnswer(requestId: String, clickOnly: Set<String>) -> Bool {
        !clickOnly.contains(requestId)
    }

    private func handleVoiceConfirmation(_ text: String) {
        // While Live is on, only the sidecar decides what a spoken yes approves.
        guard let requestId = pendingConfirmId, !live.isOn,
              Self.voiceMayAnswer(requestId: requestId, clickOnly: clickOnlyConfirms)
        else { return }
        let lower = text.lowercased()
        if lower.contains("yes") || lower.contains("confirm") || lower.contains("proceed") {
            Task {
                await client.submitConfirmation(requestId: pendingConfirmId!, approved: true)
                pendingConfirmId = nil
                confirmation.hide()
                refreshHUD()
            }
        } else if lower.contains("no") || lower.contains("cancel") || lower.contains("stop") {
            Task {
                await client.submitConfirmation(requestId: pendingConfirmId!, approved: false)
                pendingConfirmId = nil
                confirmation.hide()
                refreshHUD()
            }
        }
    }

    func handleStop() {
        let started = Date()
        stops += 1
        Task {
            _ = await client.stop()
        }
        client.cancelRun()
        liveStarting = false
        liveRequest = ("menu", nil)
        liveConsent.hide()
        Task { await live.stop() }
        voice.stopAll()
        confirmation.hide()
        pendingConfirmId = nil
        questionPanel.hide()
        pendingQuestionId = nil
        handoffPanel.hide()
        lastRunEnded = Date()
        overlay.clear()
        talkGeneration += 1
        speechGeneration += 1
        speechChain?.cancel()
        speechChain = nil
        fillerTask?.cancel()
        pendingTalkReleaseAt = nil
        realtimeMic.stop()
        realtimePlayer.stop()
        dictation.cancel()
        transformPanel.hide()
        chipsPanel.hide()
        hints.dismiss()
        streamingTalkId = nil
        stopSpeculationRecognizer()
        cancelSpeculation()
        if isTalkHeld { cancelTalk() }
        if let guideId = activeGuideId {
            activeGuideId = nil
            Task { await client.controlGuide(id: guideId, action: "stop") }
        }
        world.status = "stopped"
        world.currentStep = "Stopped"
        refreshHUD()
        let localMs = Date().timeIntervalSince(started) * 1000
        if localMs > 200 {
            NSLog("[Aether] STOP local latency %.1f ms (budget 200 ms)", localMs)
        }
    }

    private func wireRealtime() {
        realtimeSession.onAudioDelta = { [weak self] audio, itemId in
            self?.realtimePlayer.append(pcm16: audio, itemId: itemId)
        }
        realtimeSession.onTextDelta = { [weak self] delta in
            guard let self else { return }
            self.world.currentStep = self.realtimeSession.lastTranscript.isEmpty
                ? delta : self.realtimeSession.lastTranscript
            self.refreshHUD()
        }
        realtimeSession.onReplyDone = { [weak self] text in
            guard let self, !text.isEmpty else { return }
            self.lastResult = text
        }
        realtimeMic.onChunk = { [weak self] chunk in
            guard let self, self.isPTTHeld else { return }
            Task { await self.realtimeSession.sendAudio(pcm16: chunk) }
        }
    }

    func beginPTT() {
        // While Live is on it hears everything already.
        guard !isPTTHeld, !live.isOn, dictation.state == .idle, quickSkills.recordingSkillId == nil
        else { return }
        speechGeneration += 1
        if realtimeActive {
            isPTTHeld = true
            if realtimePlayer.isPlaying {
                // Talking over the reply: stop it where the user stopped hearing it.
                let heard = realtimePlayer.heardMs
                let item = realtimePlayer.itemId
                realtimePlayer.stop()
                Task { await realtimeSession.interrupt(itemId: item, audioEndMs: heard) }
            }
            Task { await realtimeSession.clearInput() }
            do {
                try realtimeMic.start()
                world.currentStep = "Listening…"
            } catch {
                world.currentStep = error.localizedDescription
            }
            refreshHUD()
            return
        }
        isPTTHeld = true
        voice.stopAll()
        try? audio.startRecording()
        refreshHUD()
    }

    /// Does nothing after a `beginPTT` that was turned down, as it is while Live is on.
    func endPTT() async {
        guard isPTTHeld else { return }
        if realtimeActive {
            isPTTHeld = false
            realtimeMic.stop()
            world.currentStep = "Thinking…"
            refreshHUD()
            await realtimeSession.commitAudio()
            return
        }
        isPTTHeld = false
        let wav = audio.stopRecording()
        refreshHUD()
        guard !wav.isEmpty else { return }

        let roundStart = Date()
        let sttStart = Date()
        var text = ""
        do {
            text = try await transcribe(wav)
        } catch {
            lastResult = error.localizedDescription
            refreshHUD()
            return
        }

        let sttMs = Date().timeIntervalSince(sttStart) * 1000
        let voiceRttMs = Date().timeIntervalSince(roundStart) * 1000
        await client.reportVoiceMetrics(sttMs: sttMs, voiceRttMs: voiceRttMs)

        world.transcript = text
        wakeWord.processPartialTranscript(text)
        routeSpokenText(text)
    }

    /// What to do with something the user said: set the mode, answer a pending confirmation
    /// or question, steer a guide, stop, or run it as a request.
    private func routeSpokenText(_ text: String) {
        if let new = ModeCommand.parse(text) {
            runModeCommand(new, origin: .spoken)
            return
        }
        if pendingConfirmId != nil {
            handleVoiceConfirmation(text)
            return
        }
        if pendingQuestionId != nil {
            answerQuestion(text)
            return
        }
        if let guideId = activeGuideId {
            if let action = GuideIntent.control(for: text) {
                Task { await client.controlGuide(id: guideId, action: action) }
            } else {
                world.currentStep = "Say next, back, repeat, skip, stop, or do it for me."
                refreshHUD()
            }
            return
        }
        if text.lowercased().contains("stop") {
            handleStop()
            return
        }
        submitGoal(text, origin: .spoken)
    }

    private func transcribe(_ wav: Data) async throws -> String {
        if voiceSettings.prefersGroqSTT, client.healthOK {
            return try await client.transcribe(wavData: wav)
        } else if stt.speechAuthorized {
            return try await stt.transcribe(wavData: wav)
        } else if client.healthOK {
            return try await client.transcribe(wavData: wav)
        }
        return ""
    }

    // MARK: - Talk mode (hold ⌃⌥, ask about what the mouse points at)

    func beginTalk(at point: CGPoint) {
        guard !isPTTHeld, !isTalkHeld, dictation.state == .idle, quickSkills.recordingSkillId == nil
        else { return }
        isTalkHeld = true
        updateLivePause()
        talkGeneration += 1
        speechGeneration += 1
        talkPointer = point
        voice.stopAll()
        overlay.clear()
        try? audio.startRecording()
        world.currentStep = "Listening… release to ask"
        refreshHUD()
        beginSpeculation()
    }

    func cancelTalk() {
        guard isTalkHeld else { return }
        isTalkHeld = false
        updateLivePause()
        stopSpeculationRecognizer()
        cancelSpeculation()
        _ = audio.stopRecording()
        world.currentStep = ""
        refreshHUD()
    }

    func endTalk() async {
        guard isTalkHeld else { return }
        isTalkHeld = false
        updateLivePause()
        stopSpeculationRecognizer()
        let wav = audio.stopRecording()
        guard !wav.isEmpty else { cancelSpeculation(); refreshHUD(); return }
        // First audio: from releasing the keys to the first sound of the ANSWER
        // (consumed once in speakInOrder — never by a filler).
        pendingTalkReleaseAt = Date()
        talkStreamed = false
        fillerTask?.cancel()
        fillerTask = Task { @MainActor [weak self] in
            try? await Task.sleep(nanoseconds: 900_000_000)
            guard let self, !Task.isCancelled, !self.talkStreamed, !self.tts.isSpeaking,
                  let filler = Self.fillers.randomElement() else { return }
            self.speakInOrder(filler, isAnswer: false)
        }
        defer { fillerTask?.cancel() }
        world.currentStep = "Looking…"
        refreshHUD()
        do {
            let question = try await transcribe(wav).trimmingCharacters(in: .whitespacesAndNewlines)
            guard !question.isEmpty else {
                fillerTask?.cancel()
                pendingTalkReleaseAt = nil
                cancelSpeculation()
                world.currentStep = ""
                refreshHUD()
                return
            }
            world.transcript = question
            if question.lowercased() == "stop" {
                fillerTask?.cancel()
                pendingTalkReleaseAt = nil
                cancelSpeculation()
                handleStop()
                return
            }
            if let spec = speculation, SpeculationPolicy.matches(spec.text, question) {
                speculation = nil
                try await adoptSpeculation(spec)
            } else {
                cancelSpeculation()
                try await askTalk(question, at: talkPointer)
            }
        } catch is CancellationError {
            // The talk (speculative or not) was cancelled server-side; nothing to show.
            pendingTalkReleaseAt = nil
        } catch {
            pendingTalkReleaseAt = nil
            cancelSpeculation()
            lastResult = error.localizedDescription
            world.currentStep = error.localizedDescription
            refreshHUD()
        }
    }

    /// Ask about what is on screen (talk mode, or a chip): the answer streams, is
    /// spoken clause by clause, and points at things.
    func askTalk(_ question: String, at point: CGPoint?) async throws {
        talkGeneration += 1
        let generation = talkGeneration
        let talkId = String(UUID().uuidString.lowercased().prefix(12))
        streamingTalkId = talkId
        talkSplitter = ClauseSplitter()
        talkPartial = ""
        talkStreamed = false
        talkDoneSeen = false
        let reply = try await client.talk(question: question, at: point,
                                          sessionId: talkSessionId, talkId: talkId)
        await finishTalk(reply, generation: generation)
    }

    /// Adopt a speculative talk whose buffered text matches what was actually
    /// said: replay its buffered tokens as clauses immediately (instead of
    /// waiting on a fresh request), then the same tail as `askTalk`.
    private func adoptSpeculation(_ spec: SpeculativeTalk) async throws {
        talkGeneration += 1
        let generation = talkGeneration
        streamingTalkId = spec.id
        talkSplitter = ClauseSplitter()
        talkPartial = spec.tokens.joined()
        talkStreamed = false
        talkDoneSeen = spec.done
        for token in spec.tokens {
            for clause in talkSplitter.feed(token) { speakInOrder(clause) }
        }
        let reply = try await spec.task.value
        await finishTalk(reply, generation: generation)
    }

    /// The tail shared by `askTalk` and `adoptSpeculation`: show the overlay and
    /// speak whatever wasn't already streamed — unless a newer talk superseded
    /// this one while the reply was in flight.
    private func finishTalk(_ reply: TalkReply, generation: Int) async {
        guard generation == talkGeneration else {
            pendingTalkReleaseAt = nil
            return
        }
        talkSessionId = reply.sessionId
        lastResult = reply.answer
        world.currentStep = reply.answer
        overlay.show(targets: reply.targets)
        refreshHUD()
        // The streamed events and the reply travel separately: give the last
        // events a moment, then speak whatever did not arrive as a stream.
        for _ in 0 ..< 8 where !talkDoneSeen {
            try? await Task.sleep(nanoseconds: 50_000_000)
        }
        streamingTalkId = nil
        if !talkStreamed {
            speakInOrder(reply.answer)
        } else if !talkDoneSeen, let rest = talkSplitter.flush() {
            speakInOrder(rest)
        }
    }

    // MARK: - Talk mode speculation

    /// Starts a fresh on-device partial recognizer and stability ticker for this
    /// talk hold, when the setting and speech permission allow it. Any prior
    /// speculation is cleared — a new hold is a new question.
    private func beginSpeculation() {
        speculationPolicy = SpeculationPolicy()
        speculation = nil
        guard voiceSettings.speculativeTalk, stt.speechAuthorized else { return }
        let recognizer = stt.makePartialRecognizer()
        talkRecognizer = recognizer
        let contextual = [NSWorkspace.shared.frontmostApplication?.localizedName].compactMap { $0 }
        Task { @MainActor in
            _ = await recognizer.start(contextualStrings: contextual) { [weak self] partial in
                self?.speculationPolicy.observe(partial, at: ProcessInfo.processInfo.systemUptime)
            }
        }
        speculationTicker?.cancel()
        speculationTicker = Task { @MainActor [weak self] in
            while true {
                try? await Task.sleep(nanoseconds: 200_000_000)
                guard let self, !Task.isCancelled, self.isTalkHeld else { return }
                if let text = self.speculationPolicy.fire(at: ProcessInfo.processInfo.systemUptime) {
                    self.speculate(text)
                }
            }
        }
    }

    /// Fires (or re-fires) the model on a settled partial: cancels any earlier
    /// speculation for this hold, then starts a new speculative POST /talk.
    private func speculate(_ text: String) {
        cancelSpeculation()
        let id = String(UUID().uuidString.lowercased().prefix(12))
        let point = talkPointer
        let session = talkSessionId
        let task = Task { @MainActor in
            try await client.talk(question: text, at: point, sessionId: session,
                                  talkId: id, speculative: true)
        }
        speculation = SpeculativeTalk(id: id, text: text, task: task)
    }

    private func appendSpeculationToken(id: String, _ text: String) {
        guard var spec = speculation, spec.id == id else { return }
        spec.tokens.append(text)
        speculation = spec
    }

    private func markSpeculationDone(id: String) {
        guard var spec = speculation, spec.id == id else { return }
        spec.done = true
        speculation = spec
    }

    /// Cancels the current speculation, if any: tells the sidecar (best effort)
    /// and cancels the local task so nobody awaits a stale reply.
    private func cancelSpeculation() {
        guard let spec = speculation else { return }
        speculation = nil
        spec.task.cancel()
        Task { await client.cancelTalk(id: spec.id) }
    }

    private func stopSpeculationRecognizer() {
        speculationTicker?.cancel()
        speculationTicker = nil
        talkRecognizer?.stop()
        talkRecognizer = nil
    }

    // MARK: - Suggestion chips (⌃⌥C)

    func showChips() async {
        let point = NSEvent.mouseLocation                       // for placing the panel
        let pointer = ModifierHoldController.mouseTopLeft()     // for the sidecar
        let selection = TextInsertion.secureInputActive() ? "" : await TextInsertion.selectedText()
        showStatus("Thinking of suggestions…")
        do {
            let chips = try await client.fetchChips(at: pointer, selection: selection)
            showStatus("")
            guard !chips.isEmpty else {
                showStatus("No suggestions here.")
                return
            }
            chipsPanel.show(chips, near: point) { [weak self] chip in
                Task { @MainActor in await self?.runChip(chip, at: pointer) }
            }
        } catch {
            showStatus(error.localizedDescription)
        }
    }

    private func runChip(_ chip: Chip, at pointer: CGPoint) async {
        switch chip.kind {
        case "transform":
            await transformPanel.begin(client: client, instruction: chip.prompt) { [weak self] in
                self?.showStatus($0)
            }
        case "execute":
            submitGoal(chip.prompt, origin: .auto)     // a model wrote it
        default:        // understand, ideate
            do {
                try await askTalk(chip.prompt, at: pointer)
            } catch {
                showStatus(error.localizedDescription)
            }
        }
    }

    private func handleWakeWord() async {
        guard !client.isRunning, !isPTTHeld, !live.isOn, !liveStarting, !liveConsent.isShowing
        else { return }
        // Porcupine without its library or key falls back to the energy engine.
        let engine = wakeWord.porcupineActive ? "porcupine" : "energy"
        if wakeStartsLiveNow(engine: engine) {
            startLive(source: "wake", text: nil)
            return
        }
        world.currentStep = "Wake word — listening…"
        refreshHUD()
        beginPTT()
    }

    func submitFeedback() {
        let msg = feedbackText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !msg.isEmpty else { return }
        Task {
            await client.submitFeedback(message: msg)
            feedbackText = ""
            lastResult = "Feedback sent — thank you!"
            refreshHUD()
        }
    }
}

struct SidecarStatusLabel: View {
    @ObservedObject var supervisor: SidecarSupervisor

    var body: some View {
        Text(label).font(.caption).foregroundStyle(.secondary)
    }

    private var label: String {
        switch supervisor.status {
        case .healthy, .external: return "Sidecar OK"
        case .starting, .idle: return "Starting sidecar…"
        case .failed(let why): return "Sidecar: \(why)"
        }
    }
}

struct MainWindowView: View {
    @ObservedObject var app: AppState

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Aether")
                .font(.title.bold())
            TextField("What should I do?", text: $app.goalText)
                .textFieldStyle(.roundedBorder)
                .onSubmit { app.submitGoal(app.goalText, origin: .typed) }

            Toggle("Barge-in (interrupt speech)", isOn: $app.bargeInEnabled)

            HStack {
                Button("Open Chat (⌃⌘A)") { app.openChat() }
                Spacer()
            }
            DisclosureGroup("About you & things to try") {
                AboutYouView(client: app.client)
            }
            .font(.caption)
            DisclosureGroup("Quick skills (⌃⌥1–9)") {
                QuickSkillsView(controller: app.quickSkills, client: app.client)
            }
            .font(.caption)
            DisclosureGroup("Activity log") {
                AuditView(client: app.client)
            }
            .font(.caption)
            DisclosureGroup("Integrations") {
                IntegrationsView(client: app.client)
            }
            .font(.caption)

            if let update = app.updateChecker.updateAvailable {
                HStack {
                    Text("Update \(update.latestVersion) available")
                        .font(.caption)
                        .foregroundStyle(.orange)
                    Link("Download", destination: update.releaseURL)
                        .font(.caption)
                }
            }

            Text("Global PTT: hold ⌃Space · Command bar: ⌥Space")
                .font(.caption2)
                .foregroundStyle(.secondary)

            if app.ambientActive {
                Label("Ambient listening active", systemImage: "ear")
                    .font(.caption)
                    .foregroundStyle(.orange)
            }

            HStack {
                Button("Run") { app.submitGoal(app.goalText, origin: .typed) }
                    .disabled(app.client.isRunning || app.goalText.isEmpty)
                Button(app.isPTTHeld ? "Release to send" : "Hold to talk") {
                    if app.isPTTHeld {
                        Task { await app.endPTT() }
                    } else {
                        app.beginPTT()
                    }
                }
                .simultaneousGesture(
                    DragGesture(minimumDistance: 0)
                        .onChanged { _ in if !app.isPTTHeld { app.beginPTT() } }
                        .onEnded { _ in Task { await app.endPTT() } }
                )
                Spacer()
                Circle()
                    .fill(app.client.healthOK ? Color.green : Color.orange)
                    .frame(width: 8, height: 8)
                SidecarStatusLabel(supervisor: app.sidecar)
            }

            Divider()
            CatalogView(client: app.client)

            Divider()
            KeysView(onSaved: { app.sidecar.restart() })

            Divider()
            FleetView(client: app.client)

            Divider()
            GraphView(client: app.client)

            Divider()
            MCPSettingsView(client: app.client)

            Divider()
            SkillsView(client: app.client)

            Divider()
            Text("Beta feedback")
                .font(.caption.weight(.semibold))
            TextField("Send feedback…", text: $app.feedbackText)
                .textFieldStyle(.roundedBorder)
            Button("Submit feedback") { app.submitFeedback() }
                .disabled(app.feedbackText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)

            if !app.world.transcript.isEmpty {
                Text("Transcript: \(app.world.transcript)")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
            }

            if !app.lastResult.isEmpty {
                Text(app.lastResult)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(4)
            }

            Text(AccessibilityReader.screenContextSummary(maxElements: 8))
                .font(.caption2.monospaced())
                .foregroundStyle(.tertiary)
                .lineLimit(6)
        }
        .padding()
        .frame(minWidth: 420, minHeight: 360)
    }
}
