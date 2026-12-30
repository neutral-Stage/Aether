import Foundation

/// What a Live session is doing. `off` and `connecting` are the app's own: the
/// sidecar never sends them.
enum LiveState: String {
    case off, connecting, listening, hearing, thinking, speaking, working
}

/// An event from the sidecar's `WS /live` (see `sidecar/live_api.py`).
enum LiveEvent: Equatable {
    case ready(brain: String, model: String, sendsTo: [String])
    case state(LiveState, detail: String?)
    case transcript(role: String, text: String, final: Bool)
    /// Reply audio (24 kHz mono PCM16) and the id of the reply it belongs to.
    case audio(Data, itemId: String?)
    /// Stop playback now.
    case interrupt
    case ended(reason: String, message: String?)
    case error(String)

    /// Nil for anything that isn't a complete event of a known type.
    static func parse(_ json: String) -> LiveEvent? {
        guard let data = json.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let type = obj["type"] as? String else { return nil }

        switch type {
        case "session.ready":
            guard let brain = obj["brain"] as? String,
                  let model = obj["model"] as? String,
                  let sendsTo = obj["sends_to"] as? [String] else { return nil }
            return LiveEvent.ready(brain: brain, model: model, sendsTo: sendsTo)
        case "live.state":
            guard let name = obj["state"] as? String,
                  let state = LiveState(rawValue: name),
                  state != .off, state != .connecting else { return nil }
            return LiveEvent.state(state, detail: obj["detail"] as? String)
        case "live.transcript":
            guard let role = obj["role"] as? String,
                  let text = obj["text"] as? String,
                  let isFinal = obj["final"] as? Bool else { return nil }
            return LiveEvent.transcript(role: role, text: text, final: isFinal)
        case "response.output_audio.delta":
            guard let delta = obj["delta"] as? String,
                  let audio = Data(base64Encoded: delta) else { return nil }
            return LiveEvent.audio(audio, itemId: obj["item_id"] as? String)
        case "live.interrupt":
            return LiveEvent.interrupt
        case "live.ended":
            guard let reason = obj["reason"] as? String else { return nil }
            return LiveEvent.ended(reason: reason, message: obj["message"] as? String)
        case "error":
            guard let message = obj["message"] as? String else { return nil }
            return LiveEvent.error(message)
        default:
            return nil
        }
    }
}

/// Keeps Aether from hearing itself on speakers: while it is audible, only audio
/// clearly louder than ordinary speech detection needs is let through.
struct LiveEchoGate {
    /// `voice.vad_energy_threshold` from the config.
    var threshold: Float
    var factor: Float = 2.5

    /// The PCM16 chunk to send: the input, or silence of the same length when Aether
    /// is audible and the chunk is quieter than `threshold * factor`. Silence is sent
    /// rather than nothing, so the sidecar's sense of time keeps running.
    func filter(_ pcm16: Data, aetherAudible: Bool) -> Data {
        if !aetherAudible || LiveEchoGate.rms(pcm16) >= threshold * factor {
            return pcm16
        }
        return Data(count: pcm16.count)
    }

    /// Loudness of little-endian mono PCM16, 0...1. An odd last byte is ignored.
    static func rms(_ pcm16: Data) -> Float {
        let count = pcm16.count / 2
        guard count > 0 else { return 0 }
        var sum: Double = 0
        pcm16.withUnsafeBytes { (raw: UnsafeRawBufferPointer) in
            for i in 0 ..< count {
                let sample = Int16(littleEndian: raw.loadUnaligned(fromByteOffset: i * 2, as: Int16.self))
                let value = Double(sample) / 32768.0
                sum += value * value
            }
        }
        return Float((sum / Double(count)).squareRoot())
    }
}

/// Aether is still heard for a moment after its audio stopped here: outputs such as Bluetooth
/// play late.
struct LiveEchoHold {
    static let seconds: TimeInterval = 0.3
    private var lastAudible: TimeInterval?

    /// Whether to treat Aether as audible at `time`, given whether it plays right now.
    mutating func isAudible(playing: Bool, at time: TimeInterval) -> Bool {
        if playing {
            lastAudible = time
            return true
        }
        guard let lastAudible else { return false }
        return time - lastAudible < Self.seconds
    }
}

/// The app's messages to `WS /live`, each as a JSON string.
enum LiveMessage {
    /// `source` is "menu", "hotkey" or "wake"; `text` is a first request to run.
    static func start(source: String, text: String?) -> String {
        var message: [String: Any] = ["type": "start", "source": source]
        if let text { message["text"] = text }
        return encode(message)
    }

    /// Microphone audio: 24 kHz mono PCM16.
    static func audio(_ pcm16: Data) -> String {
        encode(["type": "input_audio", "audio": pcm16.base64EncodedString()])
    }

    /// A typed turn.
    static func text(_ text: String) -> String {
        encode(["type": "input_text", "text": text])
    }

    /// The answer to `live.interrupt`: how much of the reply the user heard.
    static func interrupted(itemId: String?, audioEndMs: Int) -> String {
        var message: [String: Any] = ["type": "interrupted", "audio_end_ms": audioEndMs]
        if let itemId { message["item_id"] = itemId }
        return encode(message)
    }

    /// The spoken confirmation prompt finished playing; a spoken answer counts from here.
    static func confirmPromptDone(requestId: String) -> String {
        encode(["type": "confirm_prompt_done", "request_id": requestId])
    }

    static func end() -> String {
        encode(["type": "end"])
    }

    private static func encode(_ message: [String: Any]) -> String {
        // Only strings and integers go in, so encoding can't fail.
        guard let data = try? JSONSerialization.data(withJSONObject: message),
              let json = String(data: data, encoding: .utf8) else { return "{}" }
        return json
    }
}
