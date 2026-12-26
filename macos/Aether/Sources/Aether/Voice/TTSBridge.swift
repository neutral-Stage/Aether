import AVFoundation
import Foundation

struct VoiceSettings: Equatable {
    var stt: String = "groq"
    var sttModel: String = "whisper-large-v3-turbo"
    var tts: String = "groq"
    var ttsModel: String = "canopylabs/orpheus-v1-english"
    var ttsVoice: String = "troy"
    var ttsStream: Bool = true
    var mode: String = "pipeline"
    var realtimeProvider: String = "openai"
    var realtimeVoice: Bool = false
    var bargeIn: Bool = true
    var vadEnergyThreshold: Float = 0.02
    var speculativeTalk: Bool = true

    var prefersGroqSTT: Bool { stt == "groq" }
    var prefersGroqTTS: Bool { tts == "groq" }
    var prefersStreamingTTS: Bool { ttsStream }
    var usesRealtimeMode: Bool { mode == "realtime" && realtimeVoice }
}

/// Low-latency TTS via AVSpeechSynthesizer with barge-in duck/stop (§6.1).
@MainActor
final class TTSBridge: NSObject, ObservableObject, AVSpeechSynthesizerDelegate {
    @Published var isSpeaking = false

    private let synthesizer = AVSpeechSynthesizer()
    private var finishContinuation: CheckedContinuation<Bool, Never>?
    /// Changes with every `speak` and `stop`, so that a speech can tell it has been cut.
    private var speechNumber = 0
    private var baseVolume: Float = 1.0
    private var currentUtterance: AVSpeechUtterance?

    override init() {
        super.init()
        synthesizer.delegate = self
    }

    /// Returns true only when all of it was played: not when it failed, or was cut by `stop()`
    /// or by another `speak`.
    @discardableResult
    func speak(_ text: String, rate: Float = AVSpeechUtteranceDefaultSpeechRate, volume: Float = 1.0) async -> Bool {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return false }
        stop()
        let number = speechNumber
        baseVolume = volume
        isSpeaking = true

        if let cached = phraseCache[trimmed] {
            return await play(cached)
        }
        if voiceSettings.prefersGroqTTS, let synthesize = groqSynthesize {
            if voiceSettings.prefersStreamingTTS, let stream = groqSynthesizeStream {
                if let played = await speakGroqStream(trimmed, number: number, stream: stream) {
                    return played
                }
            }
            return await speakGroq(trimmed, number: number, synthesize: synthesize)
        }

        let utterance = AVSpeechUtterance(string: trimmed)
        utterance.voice = AVSpeechSynthesisVoice(language: "en-US")
        utterance.rate = rate
        utterance.volume = volume
        currentUtterance = utterance
        return await withCheckedContinuation { (cont: CheckedContinuation<Bool, Never>) in
            finishContinuation = cont
            firePlaybackStart()
            synthesizer.speak(utterance)
        }
    }

    /// Called once when sound actually starts (first-audio latency), then cleared.
    var onPlaybackStart: (() -> Void)?
    /// Short phrases synthesized ahead of time (fillers), played without a round trip.
    private var phraseCache: [String: Data] = [:]

    private func firePlaybackStart() {
        let callback = onPlaybackStart
        onPlaybackStart = nil
        callback?()
    }

    /// Synthesize phrases now so they play instantly later (network voices only;
    /// the system voice is already instant).
    func prewarm(_ phrases: [String]) async {
        guard voiceSettings.prefersGroqTTS, let synthesize = groqSynthesize else { return }
        for phrase in phrases where phraseCache[phrase] == nil {
            if let data = try? await synthesize(phrase), !data.isEmpty {
                phraseCache[phrase] = data
            }
        }
    }

    /// Returns whether it was played to the end.
    private func play(_ data: Data) async -> Bool {
        let number = speechNumber
        do {
            let player = try AVAudioPlayer(data: data)
            player.prepareToPlay()
            audioPlayer = player
            return await withCheckedContinuation { (cont: CheckedContinuation<Bool, Never>) in
                finishContinuation = cont
                firePlaybackStart()
                let started = player.play()
                let duration = player.duration
                DispatchQueue.main.asyncAfter(deadline: .now() + max(duration, 0.1)) {
                    Task { @MainActor in
                        // When it was cut, another speech may be playing by now.
                        guard self.speechNumber == number else { return }
                        self.audioPlayer = nil
                        self.finish(played: started)
                    }
                }
            }
        } catch {
            isSpeaking = false
            print("[TTS play error: \(error)]")
            return false
        }
    }

    /// When set, Groq TTS audio is fetched from the sidecar `/tts` endpoint.
    var groqSynthesize: ((String) async throws -> Data)?
    /// Streaming TTS via sidecar `POST /tts/stream` (Phase 10).
    var groqSynthesizeStream: ((String) async throws -> Data)?
    var voiceSettings = VoiceSettings()

    private var audioPlayer: AVAudioPlayer?
    private var streamEngine: AVAudioEngine?
    private var streamPlayer: AVAudioPlayerNode?

    /// Whether it was played to the end, or nil when there is nothing to play: fall back.
    private func speakGroqStream(
        _ text: String,
        number: Int,
        stream: (String) async throws -> Data
    ) async -> Bool? {
        do {
            let data = try await stream(text)
            guard speechNumber == number else { return false }     // cut meanwhile
            guard !data.isEmpty else { return nil }
            _ = try AVAudioPlayer(data: data)     // not playable → fall back to /tts
            return await play(data)
        } catch {
            guard speechNumber == number else { return false }
            print("[TTS stream error: \(error)] falling back to /tts")
            return nil
        }
    }

    private func speakGroq(_ text: String, number: Int,
                           synthesize: (String) async throws -> Data) async -> Bool {
        do {
            let data = try await synthesize(text)
            guard speechNumber == number else { return false }     // cut meanwhile
            guard !data.isEmpty else {
                isSpeaking = false
                return false
            }
            return await play(data)
        } catch {
            print("[TTS groq error: \(error)] \(text)")
            if speechNumber == number { isSpeaking = false }
            return false
        }
    }

    func duckVolume(to level: Float) {
        currentUtterance?.volume = level
    }

    func restoreVolume() {
        currentUtterance?.volume = baseVolume
    }

    func stop() {
        speechNumber += 1
        if synthesizer.isSpeaking {
            synthesizer.stopSpeaking(at: .immediate)
        }
        audioPlayer?.stop()
        audioPlayer = nil
        streamPlayer?.stop()
        streamEngine?.stop()
        streamEngine = nil
        streamPlayer = nil
        currentUtterance = nil
        finish(played: false)
    }

    nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
        let id = ObjectIdentifier(utterance)
        Task { @MainActor in self.utteranceEnded(id, played: true) }
    }

    nonisolated func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
        let id = ObjectIdentifier(utterance)
        Task { @MainActor in self.utteranceEnded(id, played: false) }
    }

    /// Not when the utterance was cut: `stop()` has ended that one, and this comes later.
    private func utteranceEnded(_ id: ObjectIdentifier, played: Bool) {
        guard let current = currentUtterance, ObjectIdentifier(current) == id else { return }
        finish(played: played)
    }

    /// The speech under way is over: let `speak` return.
    private func finish(played: Bool) {
        isSpeaking = false
        let continuation = finishContinuation
        finishContinuation = nil
        continuation?.resume(returning: played)
    }
}
