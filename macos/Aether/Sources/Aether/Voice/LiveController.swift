import Foundation

extension LiveState {
    /// What the HUD calls it. Empty when Live is off.
    var word: String {
        switch self {
        case .off: return ""
        case .connecting: return "Connecting"
        case .listening: return "Listening"
        case .hearing: return "Hearing you"
        case .thinking: return "Thinking"
        case .speaking: return "Speaking"
        case .working: return "Working"
        }
    }
}

/// Live sessions are long, with stretches in which nothing comes from the sidecar.
private let liveSocketTimeout: TimeInterval = 24 * 3600

/// One Live session with the sidecar (`WS /live`, see docs/LIVE.md): the microphone goes
/// up, reply audio comes back, and the state is published. The conversation itself is the
/// sidecar's.
@MainActor
final class LiveController: ObservableObject {
    @Published private(set) var state: LiveState = .off
    /// Where the microphone and the screen go, e.g. "Mic and screen → OpenAI".
    @Published private(set) var summary = ""
    @Published private(set) var lastAssistantText = ""
    @Published private(set) var lastUserText = ""

    var isOn: Bool { state != .off }
    /// Whether a reply can be heard right now.
    var isPlaying: Bool { isOn && player.isPlaying }

    /// Whether the app itself is speaking. Live's own replies are counted here anyway.
    var aetherAudible: () -> Bool = { false }
    /// The state changed.
    var onChange: (() -> Void)?
    /// Something was said: the role ("user" or "assistant") and the text.
    var onTranscript: ((String, String) -> Void)?
    /// Something went wrong, but Live goes on.
    var onProblem: ((String) -> Void)?
    /// Live is off again: the reason, and a message when there is one to show. The reason
    /// is the sidecar's ("user", "idle", "stop", "consent" or "error"), "user" after
    /// `stop()`, and "error" when the connection or the microphone failed.
    var onEnded: ((String, String?) -> Void)?

    private let urlSession: URLSession = {
        let configuration = URLSessionConfiguration.default
        configuration.timeoutIntervalForRequest = liveSocketTimeout
        return URLSession(configuration: configuration)
    }()
    private var socket: URLSessionWebSocketTask?
    private var sendChain: Task<Void, Never>?
    private lazy var mic = RealtimeMicStreamer()
    private lazy var player = PCMStreamPlayer()
    private var gate = LiveEchoGate(threshold: 0.02)
    private var echoHold = LiveEchoHold()
    /// `session.ready` came: the sidecar takes audio from here on.
    private var isReady = false
    /// Whether the latest session got that far. Unlike `isReady`, it stays so after the end.
    private(set) var wasReady = false
    private var isPaused = false
    private var lastProblem: String?

    /// The one line for the HUD, from the services `session.ready` names.
    nonisolated static func describe(sendsTo: [String]) -> String {
        sendsTo.isEmpty ? "Stays on this Mac"
            : "Mic and screen → " + sendsTo.joined(separator: ", ")
    }

    /// What the next session shows, and `voice.vad_energy_threshold` for its echo gate.
    func prepare(summary: String, energyThreshold: Float) {
        self.summary = summary
        gate = LiveEchoGate(threshold: energyThreshold)
    }

    /// `source` is "menu", "hotkey" or "wake"; `text` is a first request to run.
    func start(source: String, text: String?) async {
        guard !isOn else { return }
        wasReady = false
        let base = AetherConfig.sidecarBaseURL.appendingPathComponent("live")
        var components = URLComponents(url: base, resolvingAgainstBaseURL: false)
        components?.scheme = "ws"
        guard let url = components?.url else {
            onEnded?("error", "Invalid Live WebSocket URL")
            return
        }
        var request = URLRequest(url: url)
        request.timeoutInterval = liveSocketTimeout
        if let token = AetherConfig.sidecarBearerToken {
            request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        }

        lastUserText = ""
        lastAssistantText = ""
        lastProblem = nil
        let ws = urlSession.webSocketTask(with: request)
        // One spoken clause comes as one message, which can pass the default of 1 MB.
        ws.maximumMessageSize = 16 * 1024 * 1024
        socket = ws
        setState(.connecting)
        ws.resume()
        Task { [weak self] in await self?.receiveLoop(ws) }
        await enqueue(LiveMessage.start(source: source, text: text))?.value
    }

    /// End the session. The microphone and the reply go silent at once.
    func stop() async {
        guard let ws = socket else { return }
        // Before `session.ready`, closing the socket says the same.
        let ending = isReady ? enqueue(LiveMessage.end()) : nil
        tearDown()
        onEnded?("user", nil)
        await ending?.value
        ws.cancel(with: .goingAway, reason: nil)
    }

    /// A typed turn.
    func sendText(_ text: String) async {
        await enqueue(LiveMessage.text(text))?.value
    }

    /// The confirmation has been read out: a spoken answer to it counts from here.
    func confirmPromptDone(requestId: String) async {
        await enqueue(LiveMessage.confirmPromptDone(requestId: requestId))?.value
    }

    /// Send silence in place of the microphone while something else records it. Not nothing:
    /// the sidecar has to notice that what the user was saying to Live is over.
    func pause() {
        isPaused = true
    }

    func resume() {
        isPaused = false
    }

    // MARK: - From the sidecar

    /// Ends when `ws` is no longer the current socket.
    private func receiveLoop(_ ws: URLSessionWebSocketTask) async {
        while socket === ws {
            do {
                let message = try await ws.receive()
                guard socket === ws else { return }
                if case .string(let text) = message, let event = LiveEvent.parse(text) {
                    handle(event)
                }
            } catch {
                guard socket === ws else { return }
                let what = isReady ? "Live lost its connection" : "Live could not start"
                finish("error", lastProblem ?? "\(what): \(error.localizedDescription)")
                return
            }
        }
    }

    private func handle(_ event: LiveEvent) {
        switch event {
        case .ready(_, _, let sendsTo):
            isReady = true
            wasReady = true
            if summary.isEmpty {     // the disclosure could not be fetched
                summary = Self.describe(sendsTo: sendsTo)
                onChange?()
            }
            startMic()
        case .state(let new, _):
            // Live got past the last problem: it is not why a later end comes.
            if new != state { lastProblem = nil }
            setState(new)
        case let .transcript(role, text, _):
            if role == "user" {
                lastUserText = text
            } else {
                lastAssistantText = text
            }
            onTranscript?(role, text)
        case let .audio(pcm16, itemId):
            player.append(pcm16: pcm16, itemId: itemId)
        case .interrupt:
            // Read before stopping, which resets both.
            let itemId = player.itemId
            let heardMs = player.heardMs
            player.stop()
            enqueue(LiveMessage.interrupted(itemId: itemId, audioEndMs: heardMs))
        case let .ended(reason, message):
            finish(reason, message)
        case .error(let message):
            lastProblem = message
            onProblem?(message)
        }
    }

    // MARK: - To the sidecar

    private func startMic() {
        mic.onChunk = { [weak self] chunk in
            self?.sendAudio(chunk)
        }
        do {
            try mic.start()
        } catch {
            finish("error", "Can't use the microphone: \(error.localizedDescription)")
        }
    }

    private func sendAudio(_ chunk: Data) {
        guard isReady else { return }
        let audible = echoHold.isAudible(playing: player.isPlaying || aetherAudible(),
                                         at: ProcessInfo.processInfo.systemUptime)
        if isPaused {
            enqueue(LiveMessage.audio(Data(count: chunk.count)))
            return
        }
        enqueue(LiveMessage.audio(gate.filter(chunk, aetherAudible: audible)))
    }

    /// Messages go out in the order they were made. Returns the send, to wait for it.
    @discardableResult
    private func enqueue(_ message: String) -> Task<Void, Never>? {
        guard let ws = socket else { return nil }
        let previous = sendChain
        let task = Task { @MainActor in
            await previous?.value
            do {
                try await ws.send(.string(message))
            } catch {
                // A broken socket ends the session in `receiveLoop`.
            }
        }
        sendChain = task
        return task
    }

    // MARK: - The end

    private func finish(_ reason: String, _ message: String?) {
        guard let ws = socket else { return }
        tearDown()
        ws.cancel(with: .goingAway, reason: nil)
        onEnded?(reason, message)
    }

    /// Everything off, except that the caller closes the socket. Harmless when repeated.
    private func tearDown() {
        mic.stop()
        player.stop()
        socket = nil
        sendChain = nil
        isReady = false
        isPaused = false
        setState(.off)
    }

    private func setState(_ new: LiveState) {
        guard new != state else { return }
        state = new
        onChange?()
    }
}
