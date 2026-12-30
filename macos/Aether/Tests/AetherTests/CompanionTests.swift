import CoreGraphics
import XCTest
@testable import Aether

final class AgentModeTests: XCTestCase {
    /// The rows of `test_parse_command_table` in tests/unit/test_mode.py. Keep them the same.
    func testModeCommandTable() {
        let tooLong = "guide mode " + String(repeating: "x", count: 49)
        let table: [(text: String, expected: AgentMode?)] = [
            ("guide mode", .guide),
            ("Switch to dry run mode.", .dryRun),
            ("please turn on background mode", .background),
            ("drive mode please", .drive),
            ("dry-run mode", .dryRun),
            ("dryrun mode", .dryRun),
            ("go to drive mode", .drive),
            ("enable guide mode!", .guide),
            ("  Use  Background Mode  ", .background),
            ("\"Guide mode.\"", .guide),
            ("Drive mode, please.", .drive),
            ("Guide mode, please.", .guide),
            ("please, drive mode", .drive),
            ("dry run mode, please", .dryRun),
            ("drive, mode", nil),
            ("guide mode, open safari", nil),
            ("guide", nil),
            ("drive to work", nil),
            ("what is guide mode?", nil),
            ("guide mode?", nil),
            ("guide mode and open safari", nil),
            ("turbo mode", nil),
            ("switch guide mode", nil),
            ("mode", nil),
            ("", nil),
            (tooLong, nil),
            ("please switch to background mode please.", .background),    // 40 characters
            ("please switch to background mode please!!", nil),           // 41 characters
        ]
        for row in table {
            XCTAssertEqual(ModeCommand.parse(row.text), row.expected, row.text)
        }
    }

    /// Where a port could easily differ. The expected values are those of the Python matcher.
    func testModeCommandReadsOddCharactersLikeTheSidecar() {
        let table: [(text: String, expected: AgentMode?)] = [
            ("please use guide mode", .guide),
            ("use please guide mode", .guide),
            ("please please guide mode", .guide),
            ("guide mode please please", nil),
            ("guide\tmode\n", .guide),
            ("guide\u{00A0}mode", .guide),               // no-break space
            ("guide\u{001C}mode", .guide),               // a space for Python
            ("guide\u{200B}mode", nil),                  // zero width: not a space
            ("\u{201C}Guide mode\u{201D}\u{2026}", .guide),
            ("- guide mode -", .guide),
            ("guide mode \u{2014}", nil),                // a long dash is not outer punctuation
            ("guide mode\u{FF1F}", nil),                 // full-width question mark
            ("?guide mode", nil),
            ("guide mode\u{0301}", nil),                 // an accent on the last letter
            ("BAC\u{212A}GROUND MODE", .background),     // the Kelvin sign is a k in lower case
        ]
        for row in table {
            XCTAssertEqual(ModeCommand.parse(row.text), row.expected, row.text)
        }
    }

    func testOriginSources() {
        XCTAssertEqual(GoalOrigin.typed.modeSource, "typed")
        XCTAssertEqual(GoalOrigin.spoken.modeSource, "voice")
        XCTAssertEqual(GoalOrigin.auto.modeSource, "auto")
        XCTAssertEqual(GoalOrigin.spoken.rawValue, "spoken")      // what POST /run takes
        XCTAssertEqual(RunOptions().origin, .typed)
    }

    func testModes() {
        XCTAssertEqual(AgentMode.allCases.map(\.rawValue),
                       ["dry_run", "background", "drive", "guide"])
        XCTAssertEqual(AgentMode.allCases.map(\.label),
                       ["Dry-run", "Background", "Drive", "Guide"])
        XCTAssertEqual(AgentMode.allCases.filter(\.acts), [.background, .drive])
        XCTAssertEqual(AgentMode(reported: "guide"), .guide)
        XCTAssertEqual(AgentMode(reported: "turbo"), .dryRun)
        XCTAssertEqual(AgentMode(reported: nil), .dryRun)
    }

    func testAnnouncementNamesTheMode() {
        XCTAssertEqual(AgentMode.guide.announcement,
                       "Guide mode. Never acts. Points and tells you what to do.")
        for mode in AgentMode.allCases {
            XCTAssertTrue(mode.announcement.hasPrefix(mode.label + " mode. "), mode.rawValue)
        }
    }
}

final class CompanionTests: XCTestCase {
    private let rest = CGPoint(x: 1400, y: 60)
    private let save = CGPoint(x: 812, y: 440)

    /// An event as the sidecar sends it, with a target of 64 x 22 around `centre`.
    private func event(_ seq: Int, _ state: String, label: String = "", at centre: CGPoint? = nil,
                       would: Bool = false) throws -> CompanionEvent {
        var json: [String: Any] = ["type": "companion", "seq": seq, "state": state,
                                   "label": label, "target": NSNull(), "would": would,
                                   "mode": "drive", "run_id": "r1"]
        if let centre {
            json["target"] = ["x": Double(centre.x), "y": Double(centre.y), "w": 64.0, "h": 22.0]
        }
        return try XCTUnwrap(CompanionEvent(json: json))
    }

    /// A model that has had its first event, the snapshot that every stream begins with.
    private func startedModel() throws -> CompanionModel {
        var model = CompanionModel(rest: rest)
        model.apply(try event(0, "idle"), now: 0)
        return model
    }

    private func parse(_ text: String) throws -> CompanionEvent? {
        let obj = try JSONSerialization.jsonObject(with: Data(text.utf8))
        return CompanionEvent(json: try XCTUnwrap(obj as? [String: Any]))
    }

    // MARK: - Events

    func testCompanionEventParses() throws {
        let full = try XCTUnwrap(parse(#"""
        {"type": "companion", "seq": 3, "state": "working", "label": "Click 'Save' (button)",
         "target": {"x": 812.0, "y": 440.0, "w": 64.0, "h": 22.0}, "would": true,
         "mode": "background", "run_id": "3f2a9c1b7d10"}
        """#))
        XCTAssertEqual(full.seq, 3)
        XCTAssertEqual(full.state, .working)
        XCTAssertEqual(full.label, "Click 'Save' (button)")
        XCTAssertEqual(full.target, CGRect(x: 780, y: 429, width: 64, height: 22))
        XCTAssertTrue(full.would)
        XCTAssertEqual(full.mode, .background)
        XCTAssertEqual(full.runId, "3f2a9c1b7d10")

        let snapshot = try XCTUnwrap(parse(#"""
        {"type": "companion", "seq": 0, "state": "idle", "label": "", "target": null,
         "would": false, "mode": "turbo", "run_id": null}
        """#))
        XCTAssertEqual(snapshot.seq, 0)
        XCTAssertEqual(snapshot.state, .idle)
        XCTAssertNil(snapshot.target)
        XCTAssertFalse(snapshot.would)
        XCTAssertNil(snapshot.mode)
        XCTAssertNil(snapshot.runId)

        let point = try XCTUnwrap(parse(#"""
        {"type": "companion", "seq": 1, "state": "done",
         "target": {"x": 400.0, "y": 300.0, "w": 0.0, "h": 0.0}}
        """#))
        XCTAssertEqual(point.target, CGRect(x: 400, y: 300, width: 0, height: 0))

        let bare = try XCTUnwrap(parse(#"{"type": "companion", "seq": 1, "state": "thinking"}"#))
        XCTAssertNil(bare.target)
        XCTAssertEqual(bare.label, "")

        let rejected = [
            #"{"type": "companion", "seq": 1, "state": "dancing"}"#,
            #"{"type": "companion", "seq": 1, "state": "listening"}"#,     // only the app knows
            #"{"type": "companion", "seq": 1}"#,
            #"{"type": "companion", "state": "idle"}"#,
            #"{"type": "mode", "seq": 1, "state": "idle"}"#,
            #"{"seq": 1, "state": "idle"}"#,
        ]
        for text in rejected { XCTAssertNil(try parse(text), text) }
    }

    func testOldSequenceIsDropped() throws {
        var model = CompanionModel(rest: rest)
        model.apply(try event(5, "working", label: "New", at: save), now: 1)
        let shown = model.display
        model.apply(try event(4, "waiting", label: "Old", at: CGPoint(x: 10, y: 20)), now: 2)
        XCTAssertEqual(model.display, shown)
        model.apply(try event(5, "done"), now: 2)           // the same one again
        XCTAssertEqual(model.display, shown)
        model.apply(try event(6, "thinking"), now: 2)
        XCTAssertEqual(model.display.state, .thinking)
    }

    func testSequenceStartsOverOnReconnect() throws {
        var model = CompanionModel(rest: rest)
        model.apply(try event(41, "working", label: "Before", at: save), now: 1)
        model.streamReconnected()
        XCTAssertEqual(model.display.state, .working)       // nothing changes until the snapshot
        model.apply(try event(0, "idle"), now: 2)
        XCTAssertEqual(model.display.state, .idle)
        model.apply(try event(1, "working", label: "After"), now: 3)
        XCTAssertEqual(model.display.label, "After")
        model.apply(try event(1, "done"), now: 3)           // the new stream counts by itself
        XCTAssertEqual(model.display.state, .working)
    }

    /// The snapshot after a reconnect may tell of something that was over long ago.
    func testSnapshotOfSomethingOverIsNotShown() throws {
        let atRest = CompanionDisplay(state: .idle, label: "", tip: rest, atRest: true, would: false)
        for state in ["done", "error", "idle"] {
            // The first event since the app started.
            var fresh = CompanionModel(rest: rest)
            fresh.apply(try event(7, state, label: "Old", at: save, would: true), now: 1)
            XCTAssertEqual(fresh.display, atRest, state)

            // After a reconnect, also when something was going on before.
            var model = try startedModel()
            model.apply(try event(1, "working", label: "Before", at: save), now: 1)
            model.streamReconnected()
            model.apply(try event(9, state, label: "Old", at: save, would: true), now: 2)
            XCTAssertEqual(model.display, atRest, state)

            // It counts as the first event all the same: the next one shows as always.
            model.apply(try event(9, "working", label: "Again", at: save), now: 3)
            XCTAssertEqual(model.display, atRest, state)
            model.apply(try event(10, "done", label: "New", at: save), now: 3)
            XCTAssertEqual(model.display.state, .done, state)
            XCTAssertEqual(model.display.tip, save, state)
        }
    }

    func testSnapshotOfSomethingGoingOnIsShown() throws {
        for state in ["working", "waiting", "paused", "thinking"] {
            var model = try startedModel()
            model.streamReconnected()
            model.apply(try event(3, state, label: "Now", at: save), now: 1)
            XCTAssertEqual(model.display.state.rawValue, state)
            XCTAssertEqual(model.display.label, "Now", state)
            XCTAssertEqual(model.display.tip, save, state)
            XCTAssertFalse(model.display.atRest, state)
        }
    }

    func testLostStreamShowsIdleAtRest() throws {
        let atRest = CompanionDisplay(state: .idle, label: "", tip: rest, atRest: true, would: false)
        for state in ["working", "waiting", "done", "error"] {
            var model = try startedModel()
            model.apply(try event(5, state, label: "Last", at: save, would: true), now: 1)
            XCTAssertEqual(model.display.tip, save, state)
            model.streamLost()
            XCTAssertEqual(model.display, atRest, state)
            model.tick(now: 100)
            XCTAssertEqual(model.display, atRest, state)
            // The new stream may count from the start again.
            model.streamReconnected()
            XCTAssertEqual(model.display, atRest, state)
            model.apply(try event(1, "working", label: "New", at: save), now: 101)
            XCTAssertEqual(model.display.label, "New", state)
            XCTAssertEqual(model.display.tip, save, state)
        }

        // Whether the app listens has nothing to do with the stream.
        var model = try startedModel()
        model.setListening(true, now: 1)
        model.streamLost()
        XCTAssertEqual(model.display.state, .listening)
    }

    // MARK: - What shows

    func testPriorityWaitingBeatsListening() throws {
        var model = CompanionModel(rest: rest)
        model.setListening(true, now: 1)
        model.apply(try event(1, "waiting", label: "Waiting for your OK"), now: 2)
        XCTAssertEqual(model.display.state, .waiting)
        XCTAssertEqual(model.display.label, "Waiting for your OK")
        model.setListening(false, now: 3)
        model.setListening(true, now: 4)
        XCTAssertEqual(model.display.state, .waiting)
    }

    func testListeningShowsWhenNothingStrongerIsShown() throws {
        var model = CompanionModel(rest: rest)
        model.setListening(true, now: 0)
        XCTAssertEqual(model.display.state, .listening)     // before any event

        let table: [(feed: String, shown: CompanionState)] = [
            ("idle", .listening), ("done", .listening), ("thinking", .thinking),
            ("working", .working), ("paused", .paused), ("waiting", .waiting), ("error", .error),
        ]
        for (i, row) in table.enumerated() {
            model.apply(try event(i + 1, row.feed, label: "Label", would: true), now: 1)
            XCTAssertEqual(model.display.state, row.shown, row.feed)
            // What the feed says goes with the feed's state only.
            let heard = row.shown == .listening
            XCTAssertEqual(model.display.label, heard ? "" : "Label", row.feed)
            XCTAssertEqual(model.display.would, !heard, row.feed)
        }

        model.apply(try event(20, "done", label: "Scrolled down"), now: 2)
        model.setListening(false, now: 3)
        XCTAssertEqual(model.display.state, .done)
        XCTAssertEqual(model.display.label, "Scrolled down")
    }

    func testErrorAndDoneExpireAfterFourSeconds() throws {
        for state in ["error", "done"] {
            var model = try startedModel()
            model.apply(try event(1, state, label: "Over", would: true), now: 10)
            model.tick(now: 13.9)
            XCTAssertEqual(model.display.state.rawValue, state)
            XCTAssertEqual(model.display.label, "Over")
            model.tick(now: 14)
            XCTAssertEqual(model.display, CompanionDisplay(state: .idle, label: "", tip: rest,
                                                           atRest: true, would: false))
        }
        // Nothing else runs out, and what follows a "done" is not cut short by it.
        for state in ["thinking", "working", "waiting", "paused"] {
            var model = try startedModel()
            model.apply(try event(1, "done"), now: 10)
            model.apply(try event(2, state), now: 11)
            model.tick(now: 1000)
            XCTAssertEqual(model.display.state.rawValue, state)
        }
        // While it listens an error still shows, and then gives way.
        var model = try startedModel()
        model.setListening(true, now: 0)
        model.apply(try event(1, "error"), now: 10)
        XCTAssertEqual(model.display.state, .error)
        model.tick(now: 14)
        XCTAssertEqual(model.display.state, .listening)
    }

    func testTipFollowsTargetsAndKeepsItsPlaceWithoutOne() throws {
        var model = CompanionModel(rest: rest)
        XCTAssertEqual(model.display.tip, rest)
        XCTAssertTrue(model.display.atRest)
        model.apply(try event(1, "working", label: "Type 12 chars"), now: 1)    // no place known
        XCTAssertEqual(model.display.tip, rest)
        XCTAssertTrue(model.display.atRest)
        model.apply(try event(2, "working", label: "Click 'Save'", at: save), now: 2)
        XCTAssertEqual(model.display.tip, save)
        XCTAssertFalse(model.display.atRest)
        for (i, state) in ["paused", "thinking", "waiting", "working"].enumerated() {
            model.apply(try event(3 + i, state), now: 3)
            model.tick(now: 100)
            XCTAssertEqual(model.display.tip, save, state)
            XCTAssertFalse(model.display.atRest, state)
        }
        let next = CGPoint(x: 10, y: 20)
        model.apply(try event(7, "working", at: next), now: 101)
        XCTAssertEqual(model.display.tip, next)
    }

    func testTipReturnsToRestTwoSecondsAfterTheRunEnds() throws {
        for state in ["done", "error", "idle"] {
            var model = CompanionModel(rest: rest)
            model.apply(try event(1, "working", at: save), now: 1)
            model.apply(try event(2, state), now: 10)
            model.tick(now: 11.9)
            XCTAssertEqual(model.display.tip, save, state)
            model.tick(now: 12)
            XCTAssertEqual(model.display.tip, rest, state)
            XCTAssertTrue(model.display.atRest, state)
            XCTAssertEqual(model.display.state.rawValue, state)     // the state has its own time
        }

        // A talk answer that points: working, then done, with the same target.
        var model = CompanionModel(rest: rest)
        model.apply(try event(1, "working", label: "Bluetooth", at: save), now: 1)
        model.apply(try event(2, "done", label: "Bluetooth", at: save), now: 1)
        XCTAssertEqual(model.display.tip, save)
        // Something goes on within the two seconds: it stays where it is.
        model.apply(try event(3, "thinking"), now: 2)
        model.tick(now: 50)
        XCTAssertEqual(model.display.tip, save)
        // An event after the two seconds starts from the rest point, even without a tick between.
        model.apply(try event(4, "done"), now: 60)
        model.apply(try event(5, "thinking"), now: 70)
        XCTAssertEqual(model.display.tip, rest)
        XCTAssertEqual(model.display.state, .thinking)
    }

    func testWouldIsCarriedToTheDisplay() throws {
        var model = CompanionModel(rest: rest)
        model.apply(try event(1, "working", label: "Would click 'Save'", at: save, would: true),
                    now: 1)
        XCTAssertEqual(model.display, CompanionDisplay(state: .working, label: "Would click 'Save'",
                                                       tip: save, atRest: false, would: true))
        model.apply(try event(2, "working", label: "Click 'Save'", at: save), now: 2)
        XCTAssertFalse(model.display.would)
    }

    func testLabelIsCutTo28() throws {
        let exact = String(repeating: "a", count: 28)
        XCTAssertEqual(CompanionModel.cut(exact), exact)
        XCTAssertEqual(CompanionModel.cut(exact + "b"), String(repeating: "a", count: 27) + "…")
        XCTAssertEqual(CompanionModel.cut(""), "")
        XCTAssertEqual(CompanionModel.cut("abcdef", to: 4), "abc…")

        var model = CompanionModel(rest: rest)
        model.apply(try event(1, "working", label: "Click 'Save changes to disk' (button)"), now: 1)
        XCTAssertEqual(model.display.label, "Click 'Save changes to disk…")
        XCTAssertEqual(model.display.label.count, 28)
    }

    func testFlightDurationBounds() {
        XCTAssertEqual(CompanionModel.flightDuration(distance: 0), 0.25, accuracy: 1e-9)
        XCTAssertEqual(CompanionModel.flightDuration(distance: 5000), 0.5, accuracy: 1e-9)
        let short = CompanionModel.flightDuration(distance: 200)
        let long = CompanionModel.flightDuration(distance: 600)
        XCTAssertGreaterThan(short, 0.25)
        XCTAssertGreaterThan(long, short)
        XCTAssertLessThan(long, 0.5)
    }

    func testRestPointChangeMovesAnIdleCompanion() throws {
        var model = CompanionModel(rest: rest)
        let moved = CGPoint(x: 300, y: 200)
        model.setRest(moved)
        XCTAssertEqual(model.display.tip, moved)
        XCTAssertTrue(model.display.atRest)
        // At a target it stays there, and then goes to where the rest point is by now.
        model.apply(try event(1, "working", at: save), now: 1)
        model.setRest(rest)
        XCTAssertEqual(model.display.tip, save)
        model.apply(try event(2, "idle"), now: 2)
        model.tick(now: 4)
        XCTAssertEqual(model.display.tip, rest)
    }
}

/// What the user is told when the sidecar refuses a request. The bodies are those that
/// tests/integration/test_mode_api.py and test_mode_entry_points.py pin.
final class SidecarRefusalTests: XCTestCase {
    private func message(_ body: String) -> String {
        OrchestratorClient.errorMessage(fromBody: Data(body.utf8), fallback: "It failed.")
    }

    func testARefusedModeSwitchIsItsSentence() {
        let body = "{\"ok\":false,\"error\":{\"code\":\"http_403\",\"message\":"
            + "\"Use the menu to switch to Drive. I can't do that by voice.\"},\"status_code\":403}"
        XCTAssertEqual(message(body), "Use the menu to switch to Drive. I can't do that by voice.")
    }

    func testARequestRefusedByTheModeIsItsSentence() {
        let body = "{\"ok\":false,\"error\":{\"code\":\"http_409\",\"message\":"
            + "\"Aether is in Guide mode. Switch to Background or Drive to do this.\"},"
            + "\"status_code\":409}"
        XCTAssertEqual(message(body),
                       "Aether is in Guide mode. Switch to Background or Drive to do this.")
    }

    func testADetailIsUsedWithoutAnErrorMessage() {
        XCTAssertEqual(message("{\"detail\":\"Not found\"}"), "Not found")
        XCTAssertEqual(message("{\"error\":{\"code\":\"x\"},\"detail\":\"Not found\"}"), "Not found")
        XCTAssertEqual(message("{\"error\":{\"message\":\"First\"},\"detail\":\"Second\"}"), "First")
    }

    func testTheBodyItselfIsNeverShown() {
        for body in ["", "<html>Bad gateway</html>", "{\"error\":", "[1, 2]", "{}",
                     "{\"detail\":[{\"msg\":\"field required\"}]}", "{\"error\":\"boom\"}",
                     "{\"error\":{\"message\":\"\"}}"] {
            XCTAssertEqual(message(body), "It failed.", body)
        }
    }
}

/// What the app decides around the companion and the mode (`AppState`, `ModeMenu`).
final class CompanionAppTests: XCTestCase {
    func testHandoffNeedsPromptOnlyWhenTheModeDoesNotAct() {
        XCTAssertTrue(AppState.handoffNeedsPrompt(mode: .guide, guideId: "g1"))
        XCTAssertTrue(AppState.handoffNeedsPrompt(mode: .dryRun, guideId: "g1"))
        XCTAssertFalse(AppState.handoffNeedsPrompt(mode: .background, guideId: "g1"))
        XCTAssertFalse(AppState.handoffNeedsPrompt(mode: .drive, guideId: "g1"))
    }

    func testHandoffWithoutGuideIdNeverPrompts() {
        for mode in AgentMode.allCases {
            XCTAssertFalse(AppState.handoffNeedsPrompt(mode: mode, guideId: nil), mode.rawValue)
        }
    }

    func testHandoffChoiceIsAnActingModeOrNothing() {
        XCTAssertEqual(AppState.handoffChoice("Background"), .background)
        XCTAssertEqual(AppState.handoffChoice("Drive"), .drive)
        XCTAssertNil(AppState.handoffChoice(nil))           // Cancel
        XCTAssertNil(AppState.handoffChoice("Guide"))
        XCTAssertNil(AppState.handoffChoice(""))
    }

    /// A second task is not sent while one is followed: that one would lose its stream.
    func testASecondTaskWaitsForTheRunningOne() {
        XCTAssertNil(AppState.busyAnswer(isRunning: false))
        let answer = AppState.busyAnswer(isRunning: true)
        XCTAssertNotNil(answer)
        XCTAssertTrue(answer?.contains("still working") ?? false)
    }

    /// The app is free for the next task from a run's last event on.
    func testARunIsOverAtItsLastEvent() {
        XCTAssertTrue(SidecarEvent.done(result: "ok", world: nil).endsRun)
        XCTAssertTrue(SidecarEvent.error("no model").endsRun)
        XCTAssertTrue(SidecarEvent.stopped.endsRun)
        XCTAssertFalse(SidecarEvent.ping.endsRun)
        XCTAssertFalse(SidecarEvent.say("hello").endsRun)
        XCTAssertFalse(SidecarEvent.runStart(runId: "r1", goal: "do it").endsRun)
    }

    /// A stream that ended late must not say "not running" about the one after it.
    func testOnlyTheLatestStreamMayEndRunning() {
        var turns = StreamTurns()
        let first = turns.begin()
        XCTAssertTrue(turns.isLatest(first))
        let second = turns.begin()
        XCTAssertFalse(turns.isLatest(first))
        XCTAssertTrue(turns.isLatest(second))
    }

    func testHandoffWaitsForNoOpenQuestion() {
        XCTAssertTrue(AppState.handoffMayAsk(confirmId: nil, questionId: nil))
        XCTAssertFalse(AppState.handoffMayAsk(confirmId: "c1", questionId: nil))
        XCTAssertFalse(AppState.handoffMayAsk(confirmId: nil, questionId: "q1"))
        XCTAssertFalse(AppState.handoffMayAsk(confirmId: "c1", questionId: "q1"))
    }

    /// Live did not start, and something has come up since "Hey Aether, …".
    func testOnlyAModeCommandGoesPastWhatIsOpen() {
        XCTAssertTrue(AppState.mayRunWithoutLive("open my Downloads", somethingOpen: false))
        XCTAssertFalse(AppState.mayRunWithoutLive("open my Downloads", somethingOpen: true))
        XCTAssertFalse(AppState.mayRunWithoutLive("yes", somethingOpen: true))
        XCTAssertTrue(AppState.mayRunWithoutLive("guide mode", somethingOpen: true))
        XCTAssertTrue(AppState.mayRunWithoutLive("guide mode", somethingOpen: false))
    }

    func testCompanionListeningTable() {
        func listening(ptt: Bool = false, talk: Bool = false, recording: Bool = false,
                       live: LiveState = .off) -> Bool {
            AppState.companionListening(pttHeld: ptt, talkHeld: talk, recording: recording,
                                        live: live)
        }
        XCTAssertFalse(listening())
        XCTAssertTrue(listening(ptt: true))
        XCTAssertTrue(listening(talk: true))
        XCTAssertTrue(listening(recording: true))
        let states: [(state: LiveState, hears: Bool)] = [
            (.off, false), (.connecting, false), (.listening, true), (.hearing, true),
            (.thinking, false), (.speaking, false), (.working, false),
        ]
        for row in states {
            XCTAssertEqual(listening(live: row.state), row.hears, row.state.rawValue)
            XCTAssertTrue(listening(ptt: true, live: row.state), row.state.rawValue)
        }
    }

    func testMenuSaysWhenAChoiceAppliesLater() {
        for mode in AgentMode.allCases {
            XCTAssertEqual(ModeMenu.appliesLater(isRunning: true, selected: mode), mode.acts,
                           mode.rawValue)
            XCTAssertFalse(ModeMenu.appliesLater(isRunning: false, selected: mode), mode.rawValue)
        }
    }

    func testCompanionShowsUntilTurnedOff() {
        let key = "companion.visible"
        let saved = UserDefaults.standard.object(forKey: key)
        defer { UserDefaults.standard.set(saved, forKey: key) }
        UserDefaults.standard.removeObject(forKey: key)
        XCTAssertTrue(AetherConfig.companionVisible)
        AetherConfig.companionVisible = false
        XCTAssertFalse(AetherConfig.companionVisible)
        AetherConfig.companionVisible = true
        XCTAssertTrue(AetherConfig.companionVisible)
    }
}

/// Where a chat message came from, and what a mode command leaves in the chat.
final class ChatModeTests: XCTestCase {
    /// Retry sends a goal with the origin of its message, which only the chat field makes typed.
    func testOnlyAMessageSentFromTheChatIsTyped() {
        var t = ChatTranscript()
        t.send("drive mode", origin: .typed)
        XCTAssertEqual(t.messages[1].goal, "drive mode")
        XCTAssertEqual(t.messages[1].origin, .typed)

        // A stored conversation may be that of a trigger or of something said.
        t.load(turns: [["goal": "drive mode", "result": "No network", "status": "error"]])
        XCTAssertEqual(t.messages.count, 2)
        XCTAssertEqual(t.messages[1].goal, "drive mode")
        XCTAssertEqual(t.messages[1].status, .failed)
        XCTAssertEqual(t.messages[1].origin, .auto)

        // A retry of it that fails too does not become typed.
        t.send(t.messages[1].goal, origin: t.messages[1].origin)
        t.apply(.error("No network"))
        XCTAssertEqual(t.messages[3].status, .failed)
        XCTAssertEqual(t.messages[3].origin, .auto)
    }

    func testModeCommandIsAnsweredInTheChat() {
        var t = ChatTranscript()
        t.send("guide mode", origin: .typed)
        t.apply(.done(result: AgentMode.guide.announcement, world: nil))
        XCTAssertEqual(t.messages.count, 2)
        XCTAssertEqual(t.messages[0].text, "guide mode")
        XCTAssertEqual(t.messages[1].text, AgentMode.guide.announcement)
        XCTAssertEqual(t.messages[1].status, .done)
        XCTAssertFalse(t.isWorking)

        let refusal = "Use the menu to switch to Drive. I can't do that by voice."
        t.send("drive mode", origin: .auto)
        t.apply(.error(refusal))
        XCTAssertEqual(t.messages[3].text, refusal)
        XCTAssertEqual(t.messages[3].status, .failed)
        XCTAssertFalse(t.isWorking)
    }

    /// Typed while a task runs: the answer is a note, and the task's reply goes on.
    func testModeCommandDuringATaskIsANote() {
        var t = ChatTranscript()
        t.send("open my downloads", origin: .typed)
        t.noteAnswer(.done(result: "Guide mode.", world: nil))
        XCTAssertTrue(t.isWorking)
        XCTAssertEqual(t.messages.count, 3)
        XCTAssertEqual(t.messages[2].role, .note)
        XCTAssertEqual(t.messages[2].text, "Guide mode.")
        t.noteAnswer(.error("No network"))
        XCTAssertEqual(t.messages[3].text, "No network")
        t.noteAnswer(.ping)
        XCTAssertEqual(t.messages.count, 4)

        t.apply(.stopped)
        XCTAssertEqual(t.messages[1].status, .stopped)
        XCTAssertEqual(t.messages[1].text, "Stopped.")
        XCTAssertFalse(t.isWorking)
    }
}

/// Where the companion is drawn, and how it gets there.
final class CompanionLayoutTests: XCTestCase {
    private func look(_ state: CompanionState, would: Bool = false,
                      mode: AgentMode = .drive) -> CompanionLook {
        CompanionLook(CompanionDisplay(state: state, label: "", tip: .zero, atRest: false,
                                       would: would), mode: mode)
    }

    func testScreenThatHoldsTheTip() {
        let frames = [CGRect(x: 0, y: 0, width: 1440, height: 900),
                      CGRect(x: 1440, y: -100, width: 1920, height: 1080)]
        let table: [(tip: CGPoint, index: Int, shown: CGPoint)] = [
            (CGPoint(x: 700, y: 400), 0, CGPoint(x: 700, y: 400)),
            (CGPoint(x: 1500, y: 50), 1, CGPoint(x: 1500, y: 50)),
            // On no screen: the nearest one, at its edge.
            (CGPoint(x: -20, y: 300), 0, CGPoint(x: 0, y: 300)),
            (CGPoint(x: 2000, y: 2000), 1, CGPoint(x: 2000, y: 980)),
        ]
        for row in table {
            let found = CompanionLayout.screen(for: row.tip, frames: frames)
            XCTAssertEqual(found?.index, row.index, "\(row.tip)")
            XCTAssertEqual(found?.tip, row.shown, "\(row.tip)")
        }
        XCTAssertNil(CompanionLayout.screen(for: .zero, frames: []))
    }

    func testRestPointIsBelowTheStatusPanel() {
        let visible = CGRect(x: 0, y: 0, width: 1440, height: 875)
        func rest(_ panel: CGRect?) -> CGPoint {
            CompanionLayout.rest(panel: panel, visible: visible, primaryHeight: 900)
        }
        XCTAssertEqual(rest(CGRect(x: 1080, y: 700, width: 340, height: 160)),
                       CGPoint(x: 1090, y: 204))
        XCTAssertEqual(rest(nil), CGPoint(x: 1406, y: 49))      // top right
        // At the lower left edge the marker stays in sight.
        XCTAssertEqual(rest(CGRect(x: -50, y: 0, width: 340, height: 160)),
                       CGPoint(x: 10, y: 872))
    }

    func testLabelStaysInsideTheVisibleFrame() {
        let visible = CGRect(x: 0, y: 25, width: 1440, height: 835)
        func pill(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
            CompanionLayout.pill(tip: CGPoint(x: x, y: y), size: CGSize(width: 100, height: 23),
                                 visible: visible)
        }
        XCTAssertEqual(pill(700, 400), CGPoint(x: 700, y: 444.5))     // under the marker
        XCTAssertEqual(pill(700, 830), CGPoint(x: 700, y: 813.5))     // no room there: above
        XCTAssertEqual(pill(5, 400).x, 58)
        XCTAssertEqual(pill(1438, 400).x, 1382)
    }

    private let screen = CGRect(x: 0, y: 0, width: 1440, height: 900)
    private let visible = CGRect(x: 0, y: 25, width: 1440, height: 835)

    private func place(_ x: CGFloat, _ y: CGFloat, width: CGFloat = 100) -> CompanionPlacement {
        CompanionLayout.place(tip: CGPoint(x: x, y: y), pillSize: CGSize(width: width, height: 23),
                              screen: screen, visible: visible)
    }

    func testPanelStaysOnTheScreenAtTheFourEdges() {
        // Away from the edges: the label under the marker.
        XCTAssertEqual(place(700, 400),
                       CompanionPlacement(origin: CGPoint(x: 540, y: 348),
                                          tipOffset: CGPoint(x: 160, y: 52),
                                          pill: CGPoint(x: 160, y: 96.5)))
        // Right: tip at the right of the panel, label shifted left.
        XCTAssertEqual(place(1430, 400),
                       CompanionPlacement(origin: CGPoint(x: 1120, y: 348),
                                          tipOffset: CGPoint(x: 310, y: 52),
                                          pill: CGPoint(x: 262, y: 96.5)))
        // Left: the label shifted right.
        XCTAssertEqual(place(5, 400),
                       CompanionPlacement(origin: CGPoint(x: 0, y: 348),
                                          tipOffset: CGPoint(x: 5, y: 52),
                                          pill: CGPoint(x: 58, y: 96.5)))
        // Top, in the menu bar.
        XCTAssertEqual(place(700, 2),
                       CompanionPlacement(origin: CGPoint(x: 540, y: 0),
                                          tipOffset: CGPoint(x: 160, y: 2),
                                          pill: CGPoint(x: 160, y: 46.5)))
        // Bottom, in the Dock: the label above, over the Dock.
        XCTAssertEqual(place(700, 890),
                       CompanionPlacement(origin: CGPoint(x: 540, y: 772),
                                          tipOffset: CGPoint(x: 160, y: 118),
                                          pill: CGPoint(x: 160, y: 68.5)))
    }

    func testPanelHoldsTipAndLabelWhereverTheTipIs() {
        let panel = CGRect(origin: .zero, size: CompanionLayout.panel)
        for x in stride(from: CGFloat(0), through: 1440, by: 45) {
            for y in stride(from: CGFloat(0), through: 900, by: 45) {
                let short = place(x, y)
                let long = place(x, y, width: CompanionLayout.longestPill.width)
                XCTAssertEqual(short.origin, long.origin, "\(x), \(y)")   // a label moves nothing
                let frame = CGRect(origin: long.origin, size: CompanionLayout.panel)
                XCTAssertTrue(screen.contains(frame), "\(x), \(y)")
                let label = CGRect(x: long.pill.x - 110, y: long.pill.y - 11.5, width: 220,
                                   height: 23)
                XCTAssertTrue(panel.contains(label), "\(x), \(y)")
                XCTAssertTrue(visible.contains(label.offsetBy(dx: frame.minX, dy: frame.minY)),
                              "\(x), \(y)")
                XCTAssertEqual(long.origin.x + long.tipOffset.x, x, accuracy: 1e-6)
                XCTAssertEqual(long.origin.y + long.tipOffset.y, y, accuracy: 1e-6)
            }
        }
    }

    func testPanelSitsOnWholePoints() {
        let placed = place(700.3, 400.7)
        XCTAssertEqual(placed.origin, CGPoint(x: 540, y: 348))
        XCTAssertEqual(placed.tipOffset.x, 160.3, accuracy: 1e-6)
        XCTAssertEqual(placed.tipOffset.y, 52.7, accuracy: 1e-6)
    }

    func testPanelOriginPutsTheTipOnTheTarget() {
        func origin(_ tip: CGPoint) -> CGPoint {
            CompanionController.panelOrigin(tip: tip, tipOffset: CGPoint(x: 160, y: 52),
                                            panelSize: CGSize(width: 320, height: 128),
                                            primaryHeight: 900)
        }
        // The panel's top is 52 above the tip, its origin 128 below that top.
        XCTAssertEqual(origin(CGPoint(x: 700, y: 400)), CGPoint(x: 540, y: 424))
        // A second screen, to the left of the main one and above it.
        XCTAssertEqual(origin(CGPoint(x: -1000, y: -100)), CGPoint(x: -1160, y: 924))
    }

    func testFliesToANewPlaceAndLandsOnTargetsOnly() {
        func next(_ old: CompanionContent?, _ x: CGFloat, atRest: Bool = false,
                  label: String = "", reduceMotion: Bool = false) -> CompanionContent {
            CompanionLayout.content(after: old, tip: CGPoint(x: x, y: 400),
                                    placement: place(x, 400), atRest: atRest, label: label,
                                    look: look(.working), reduceMotion: reduceMotion)
        }
        let first = next(nil, 1000, atRest: true)       // just appears
        XCTAssertEqual(first.flight, 0)
        XCTAssertEqual(first.landing, 0)

        let target = next(first, 400)
        XCTAssertEqual(target.flight, CompanionModel.flightDuration(distance: 600))
        XCTAssertEqual(target.landing, 1)

        let labelled = next(target, 400, label: "Click")    // same place: goes on as it was
        XCTAssertEqual(labelled.label, "Click")
        XCTAssertEqual(labelled.flight, target.flight)
        XCTAssertEqual(labelled.landing, 1)

        let back = next(labelled, 1000, atRest: true)
        XCTAssertGreaterThan(back.flight, 0)
        XCTAssertEqual(back.landing, 1)
        XCTAssertEqual(next(back, 400).landing, 2)

        // Reduce Motion: no flight.
        let still = next(back, 400, reduceMotion: true)
        XCTAssertEqual(still.flight, 0)
        XCTAssertTrue(still.still)
    }

    func testEveryStateHasItsOwnLook() {
        let states: [CompanionState] = [.idle, .listening, .thinking, .working, .waiting, .paused,
                                        .error, .done]
        for (i, a) in states.enumerated() {
            for b in states[(i + 1)...] {
                XCTAssertNotEqual(look(a), look(b), "\(a) and \(b)")
            }
        }
        XCTAssertFalse(look(.working).dashed)
        XCTAssertTrue(look(.working, would: true).dashed)
        XCTAssertTrue(look(.idle, mode: .dryRun).dashed)
        XCTAssertFalse(look(.idle, mode: .guide).dashed)
    }

    func testPhaseRunsFromZeroToOne() {
        XCTAssertEqual(CompanionLook.phase(at: 0, period: 2), 0, accuracy: 1e-9)
        XCTAssertEqual(CompanionLook.phase(at: 5, period: 2), 0.5, accuracy: 1e-9)
        XCTAssertEqual(CompanionLook.phase(at: -0.5, period: 2), 0.75, accuracy: 1e-9)
    }
}
