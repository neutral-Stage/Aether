import Foundation

/// How much Aether may do on its own. The sidecar keeps the mode and enforces it
/// (aether/core/mode.py); the app shows it and asks for changes.
enum AgentMode: String, CaseIterable {
    case dryRun = "dry_run", background, drive, guide

    /// The mode in an answer or event of the sidecar. What can't be read counts as Dry-run,
    /// as it does there.
    init(reported value: Any?) {
        self = (value as? String).flatMap(AgentMode.init(rawValue:)) ?? .dryRun
    }

    var label: String {
        switch self {
        case .dryRun: return "Dry-run"
        case .background: return "Background"
        case .drive: return "Drive"
        case .guide: return "Guide"
        }
    }

    /// One line that explains the mode.
    var blurb: String {
        switch self {
        case .dryRun: return "Plans and shows each step. Does nothing."
        case .background:
            return "Works without taking your pointer. Borrows it only when you are still."
        case .drive: return "Uses the real pointer and keyboard."
        case .guide: return "Never acts. Points and tells you what to do."
        }
    }

    var acts: Bool { self == .background || self == .drive }

    /// What to tell the user once a typed or spoken command has set the mode.
    var announcement: String { "\(label) mode. \(blurb)" }
}

/// Why the mode was not changed.
enum ModeError: LocalizedError, Equatable {
    /// The source may not set this mode. Carries what to tell the user.
    case refused(String)

    var errorDescription: String? {
        switch self {
        case .refused(let text): return text
        }
    }
}

/// "Switch to guide mode": a request that is nothing but a mode command.
///
/// Must agree with `parse_command` in aether/core/mode.py on every text. It works on Unicode
/// scalars, not on Characters, because that is what Python counts and compares.
enum ModeCommand {
    private static let maxLength = 40
    private static let outer = Set(
        " \t\r\n.,;:!\"'()[]-\u{2026}\u{201C}\u{201D}\u{2018}\u{2019}".unicodeScalars)
    private static let pattern =
        "\\A(?:please,? )?(?:(?:switch to|go to|turn on|enable|use) )?(?:please,? )?"
        + "(dry run|dry-run|dryrun|background|drive|guide) mode(?:,? please)?\\z"
    private static let command = try? NSRegularExpression(pattern: pattern)

    static func parse(_ text: String) -> AgentMode? {
        let said = trim(Array(text.unicodeScalars), of: isSpace)
        guard said.count <= maxLength, !said.contains(where: { $0 == "?" }) else { return nil }
        let bare = trim(said, of: { outer.contains($0) })
        let words = String(String.UnicodeScalarView(bare)).lowercased().unicodeScalars
            .split(whereSeparator: isSpace)
            .map { String($0) }
            .joined(separator: " ")
        let whole = NSRange(words.startIndex..., in: words)
        guard let match = command?.firstMatch(in: words, range: whole),
              let range = Range(match.range(at: 1), in: words) else { return nil }
        let name = String(words[range])
        return name.hasPrefix("dry") ? .dryRun : AgentMode(rawValue: name)
    }

    private static func trim(_ text: [Unicode.Scalar],
                             of unwanted: (Unicode.Scalar) -> Bool) -> [Unicode.Scalar] {
        guard let first = text.firstIndex(where: { !unwanted($0) }),
              let last = text.lastIndex(where: { !unwanted($0) }) else { return [] }
        return Array(text[first ... last])
    }

    /// What Python's `str.strip()` and `str.split()` take for a space.
    private static func isSpace(_ c: Unicode.Scalar) -> Bool {
        c.properties.isWhitespace || (0x1C ... 0x1F).contains(c.value)
    }
}

/// Where a goal came from. Only a typed one can switch to a mode that acts.
/// The raw value is the `origin` of POST /run.
enum GoalOrigin: String {
    case typed, spoken, auto

    /// The same as the `source` of a mode change.
    var modeSource: String { self == .spoken ? "voice" : rawValue }
}
