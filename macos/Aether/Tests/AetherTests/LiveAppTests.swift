import XCTest
@testable import Aether

/// The decisions behind Live in the app (docs/LIVE.md): copy, wake, and what is decoded.
final class LiveAppTests: XCTestCase {
    func testConfirmPromptCopy() {
        XCTAssertEqual(AppState.confirmPrompt(description: "send mail", voiceOK: true, liveOn: true),
                       "Confirm: send mail. Say yes or no.")
        XCTAssertEqual(AppState.confirmPrompt(description: "pay $5", voiceOK: false, liveOn: true),
                       "Confirm: pay $5. This one needs a click.")
        XCTAssertEqual(AppState.confirmPrompt(description: "x", voiceOK: false, liveOn: false),
                       "Confirm: x. Say yes or no.")
    }

    func testClickOnlyConfirmationsTakeNoSpokenAnswer() {
        XCTAssertFalse(AppState.voiceMayAnswer(requestId: "r1", clickOnly: ["r1", "r2"]))
        XCTAssertTrue(AppState.voiceMayAnswer(requestId: "r3", clickOnly: ["r1", "r2"]))
        XCTAssertTrue(AppState.voiceMayAnswer(requestId: "r1", clickOnly: []))
    }

    func testWakeMayStartLive() {
        let on = LiveSettings()
        XCTAssertTrue(AppState.wakeMayStartLive(engine: "speech", settings: on))
        XCTAssertTrue(AppState.wakeMayStartLive(engine: "porcupine", settings: on))
        XCTAssertFalse(AppState.wakeMayStartLive(engine: "energy", settings: on))
        XCTAssertFalse(AppState.wakeMayStartLive(
            engine: "speech", settings: LiveSettings(enabled: false, wakeStartsLive: true)))
        XCTAssertFalse(AppState.wakeMayStartLive(
            engine: "speech", settings: LiveSettings(enabled: true, wakeStartsLive: false)))
    }

    func testWakeCommandRunsWithoutLiveWhenLiveDoesNotComeOn() {
        func command(_ text: String?, source: String = "wake", wasReady: Bool = false,
                     endReason: String? = nil) -> String? {
            AppState.commandWithoutLive(source: source, text: text, wasReady: wasReady,
                                        endReason: endReason)
        }
        XCTAssertEqual(command("open my Downloads"), "open my Downloads")     // "Not now"
        XCTAssertEqual(command("open my Downloads", endReason: "error"), "open my Downloads")
        // Live has it, or the user stopped it.
        XCTAssertNil(command("open my Downloads", wasReady: true, endReason: "error"))
        XCTAssertNil(command("open my Downloads", endReason: "user"))
        XCTAssertNil(command("open my Downloads", endReason: "stop"))
        // Nothing was asked for.
        XCTAssertNil(command(nil))
        XCTAssertNil(command("  "))
        XCTAssertNil(command(nil, source: "hotkey"))
    }

    func testConfirmRequestParsesVoiceOK() {
        XCTAssertEqual(voiceOK(["voice_ok": true]), true)
        XCTAssertEqual(voiceOK(["voice_ok": false]), false)
        XCTAssertEqual(voiceOK([:]), false)

        let draft: [[String: Any]] = [["key": "title", "value": "Lunch"]]
        XCTAssertEqual(voiceOK(["voice_ok": true, "draft": draft], isDraft: true), true)
        XCTAssertEqual(voiceOK(["draft": draft], isDraft: true), false)
    }

    /// `voiceOK` of the event a confirm_request becomes; nil when it is the wrong kind.
    private func voiceOK(_ extra: [String: Any], isDraft: Bool = false) -> Bool? {
        var obj: [String: Any] = ["type": "confirm_request", "request_id": "r1", "description": "x"]
        for (key, value) in extra { obj[key] = value }
        let event = SidecarEvent.parse(obj, fallbackGoal: "").first
        if isDraft {
            guard case let .draftRequest(_, _, _, ok)? = event else { return nil }
            return ok
        }
        guard case let .confirmRequest(_, _, _, ok)? = event else { return nil }
        return ok
    }

    func testLiveSettingsDecode() {
        let off = Data("""
        {"enabled": false, "brain": "pipeline", "idle_end_seconds": 5, "end_of_speech_ms": 700,
         "wake_starts_live": false, "screen": "on_turn", "voice_approval": "most"}
        """.utf8)
        XCTAssertEqual(LiveSettings.parse(off), LiveSettings(enabled: false, wakeStartsLive: false))
        XCTAssertEqual(LiveSettings.parse(Data("{}".utf8)), LiveSettings())
        XCTAssertNil(LiveSettings.parse(Data("nope".utf8)))
    }

    func testLiveDisclosureDecode() throws {
        let json = Data("""
        {"brain": "pipeline", "model": "m1",
         "destinations": [{"name": "this Mac", "gets": ["voice"], "local": true},
                          {"name": "OpenAI", "gets": ["screen", "text"], "local": false}],
         "consented": false, "summary": "Mic and screen → OpenAI", "key": "OpenAI:screen,text"}
        """.utf8)
        let disclosure = try XCTUnwrap(LiveDisclosure.parse(json))
        XCTAssertEqual(disclosure.brain, "pipeline")
        XCTAssertEqual(disclosure.summary, "Mic and screen → OpenAI")
        XCTAssertFalse(disclosure.consented)
        XCTAssertEqual(disclosure.key, "OpenAI:screen,text")
        XCTAssertEqual(disclosure.destinations.count, 2)
        XCTAssertEqual(disclosure.destinations[0].name, "this Mac")
        XCTAssertTrue(disclosure.destinations[0].local)
        XCTAssertEqual(disclosure.destinations[1].name, "OpenAI")
        XCTAssertEqual(disclosure.destinations[1].gets, ["screen", "text"])
        XCTAssertFalse(disclosure.destinations[1].local)
        XCTAssertEqual(LiveDisclosure.describe(["voice", "screen", "text"]),
                       "Your voice, your screen, the text of the conversation")

        // A destination that can't be read must not go missing from the sheet unseen.
        let broken = #"{"brain":"b","summary":"s","key":"k","consented":true,"destinations":[{"gets":["voice"]}]}"#
        XCTAssertNil(LiveDisclosure.parse(Data(broken.utf8)))
        // Without its key, a yes could count for other destinations.
        let noKey = #"{"brain":"b","summary":"s","consented":true,"destinations":[]}"#
        XCTAssertNil(LiveDisclosure.parse(Data(noKey.utf8)))
    }

    func testSummaryFromTheServicesOfASession() {
        XCTAssertEqual(LiveController.describe(sendsTo: ["Groq", "OpenAI"]),
                       "Mic and screen → Groq, OpenAI")
        XCTAssertEqual(LiveController.describe(sendsTo: []), "Stays on this Mac")
    }

    func testLiveStateWords() {
        let words: [(LiveState, String)] = [
            (.off, ""), (.connecting, "Connecting"), (.listening, "Listening"),
            (.hearing, "Hearing you"), (.thinking, "Thinking"), (.speaking, "Speaking"),
            (.working, "Working"),
        ]
        for (state, word) in words {
            XCTAssertEqual(state.word, word)
        }
    }

    func testARunsNextEventMeansItsRequestIsOver() {
        var waiting = WaitingRequests()
        XCTAssertNil(waiting.observe(["type": "tool_result", "run_id": "live-1"]))
        XCTAssertNil(waiting.observe(["type": "confirm_request", "run_id": "live-1",
                                      "request_id": "r1"]))
        XCTAssertNil(waiting.observe(["type": "done", "run_id": "other"]))
        XCTAssertNil(waiting.observe(["type": "hud"]))
        XCTAssertEqual(waiting.observe(["type": "tool_call", "run_id": "live-1"]), "r1")
        XCTAssertNil(waiting.observe(["type": "tool_result", "run_id": "live-1"]))

        // A new request of the same run replaces the one before it.
        XCTAssertNil(waiting.observe(["type": "question", "run_id": "live-1", "request_id": "q1"]))
        XCTAssertEqual(waiting.observe(["type": "confirm_request", "run_id": "live-1",
                                        "request_id": "r2"]), "q1")
        // The agent's own copy of a question has no id.
        XCTAssertNil(waiting.observe(["type": "question", "run_id": "live-1"]))
        XCTAssertEqual(waiting.observe(["type": "done", "run_id": "live-1"]), "r2")
    }

    func testOnlyLiveTasksGiveALiveResult() {
        XCTAssertEqual(SidecarEvent.liveTaskResult(["type": "done", "run_id": "live-1",
                                                    "result": "Sent."]), "Sent.")
        XCTAssertEqual(SidecarEvent.liveTaskResult(["type": "error", "run_id": "live-1",
                                                    "message": "No network"]), "No network")
        XCTAssertNil(SidecarEvent.liveTaskResult(["type": "done", "run_id": "ab12", "result": "x"]))
        XCTAssertNil(SidecarEvent.liveTaskResult(["type": "tool_call", "run_id": "live-1"]))
    }
}
