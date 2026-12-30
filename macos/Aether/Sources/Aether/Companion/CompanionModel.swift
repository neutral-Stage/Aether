import CoreGraphics
import Foundation

enum CompanionState: String {
    case idle, listening, thinking, working, waiting, paused, error, done
}

/// One event of the sidecar's companion feed (sidecar/companion.py): what Aether does now.
struct CompanionEvent: Equatable {
    /// Rises by one per event. Starts again when the sidecar does.
    let seq: Int
    let state: CompanionState
    let label: String
    /// Where it acts, in global top-left screen points. Of zero size when only a point is known,
    /// nil when no place is.
    let target: CGRect?
    /// Dry-run: it would do this, and does not.
    let would: Bool
    /// The mode of the run, which can differ from the one that is set now.
    let mode: AgentMode?
    let runId: String?

    init?(json: [String: Any]) {
        guard json["type"] as? String == "companion",
              let seq = (json["seq"] as? NSNumber)?.intValue,
              let state = (json["state"] as? String).flatMap(CompanionState.init(rawValue:)),
              state != .listening       // the feed has no such state: the app knows it itself
        else { return nil }
        self.seq = seq
        self.state = state
        label = json["label"] as? String ?? ""
        target = (json["target"] as? [String: Any]).flatMap(OverlayTarget.init(json:)).map {
            CGRect(x: $0.center.x - $0.size.width / 2, y: $0.center.y - $0.size.height / 2,
                   width: $0.size.width, height: $0.size.height)
        }
        would = json["would"] as? Bool ?? false
        mode = (json["mode"] as? String).flatMap(AgentMode.init(rawValue:))
        runId = json["run_id"] as? String
    }
}

/// What to draw.
struct CompanionDisplay: Equatable {
    let state: CompanionState
    let label: String
    /// The point it shows, in global top-left screen points.
    let tip: CGPoint
    /// It is at its rest point, not at something on the screen.
    let atRest: Bool
    let would: Bool
}

/// Decides what the companion shows, from the sidecar's feed and from whether the app listens.
/// It has no clock: whatever depends on time takes `now`, in seconds from any fixed start.
///
/// All points are global top-left screen points, as the sidecar sends them. The rest point too.
struct CompanionModel {
    private static let endShows: TimeInterval = 4       // "done" and "error"
    private static let endStays: TimeInterval = 2       // at the last target after the end

    private var rest: CGPoint
    /// The last target's centre. Nil: at the rest point.
    private var place: CGPoint?
    private var listening = false

    /// Nil until the first event of a stream, which is a snapshot: what was so before it opened.
    private var lastSeq: Int?
    // What the feed said last.
    private var state = CompanionState.idle
    private var label = ""
    private var would = false

    /// When "done" or "error" turns into idle.
    private var idleAt: TimeInterval?
    /// When it goes back to the rest point.
    private var returnAt: TimeInterval?

    init(rest: CGPoint) {
        self.rest = rest
    }

    /// Takes the events of the feed. One that is not newer than the last is dropped. When the
    /// first of a stream tells of something that is over, that may be long ago: it does not show.
    mutating func apply(_ event: CompanionEvent, now: TimeInterval) {
        if let lastSeq, event.seq <= lastSeq { return }
        tick(now: now)
        let isSnapshot = lastSeq == nil
        lastSeq = event.seq
        if isSnapshot, [.done, .error, .idle].contains(event.state) {
            forgetFeed()
            return
        }
        state = event.state
        label = event.label
        would = event.would
        if let target = event.target { place = CGPoint(x: target.midX, y: target.midY) }
        let failedOrDone = state == .error || state == .done
        idleAt = failedOrDone ? now + Self.endShows : nil
        returnAt = failedOrDone || state == .idle ? now + Self.endStays : nil
    }

    /// Whether the microphone listens to the user. The feed does not know that.
    mutating func setListening(_ on: Bool, now: TimeInterval) {
        tick(now: now)
        listening = on
    }

    /// Where it stays while nothing goes on.
    mutating func setRest(_ point: CGPoint) {
        rest = point
    }

    /// A new /events stream: its events count from the start again.
    mutating func streamReconnected() {
        lastSeq = nil
    }

    /// The /events stream ended. Until there is a new one nobody knows what Aether does, so
    /// nothing of what it did last stays on the screen.
    mutating func streamLost() {
        lastSeq = nil
        forgetFeed()
    }

    /// Idle, at the rest point.
    private mutating func forgetFeed() {
        state = .idle
        label = ""
        would = false
        place = nil
        idleAt = nil
        returnAt = nil
    }

    /// Call it regularly: some of what shows runs out.
    mutating func tick(now: TimeInterval) {
        if let at = idleAt, now >= at {
            idleAt = nil
            state = .idle
            label = ""
            would = false
        }
        if let at = returnAt, now >= at {
            returnAt = nil
            place = nil
        }
    }

    /// By priority: waiting, error, working or paused, thinking, listening, done, idle. The feed
    /// has one state at a time, so all there is to decide is whether listening goes before it.
    var display: CompanionDisplay {
        let hears = listening && (state == .done || state == .idle)
        return CompanionDisplay(state: hears ? .listening : state,
                                label: hears ? "" : Self.cut(label),
                                tip: place ?? rest, atRest: place == nil,
                                would: !hears && would)
    }

    /// At most `limit` characters. Longer text ends with "…".
    static func cut(_ label: String, to limit: Int = 28) -> String {
        label.count <= limit ? label : String(label.prefix(max(limit - 1, 0))) + "…"
    }

    /// Flight time grows with distance: 0.25 s to 0.5 s.
    static func flightDuration(distance: CGFloat) -> TimeInterval {
        min(max(0.25 + Double(distance) / 4000.0, 0.25), 0.5)
    }
}
