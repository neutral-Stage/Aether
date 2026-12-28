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
