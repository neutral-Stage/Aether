import AVFoundation
import XCTest
@testable import Aether

final class LiveProtocolTests: XCTestCase {
    // MARK: - Events

    func testParseEvents() {
        XCTAssertEqual(
            LiveEvent.parse(#"{"type":"session.ready","brain":"realtime","model":"m1","sends_to":["OpenAI"]}"#),
            LiveEvent.ready(brain: "realtime", model: "m1", sendsTo: ["OpenAI"]))
        XCTAssertEqual(
            LiveEvent.parse(#"{"type":"session.ready","brain":"pipeline","model":"m2","sends_to":[]}"#),
            LiveEvent.ready(brain: "pipeline", model: "m2", sendsTo: []))

        let states: [(String, LiveState)] = [
            ("listening", .listening), ("hearing", .hearing), ("thinking", .thinking),
            ("speaking", .speaking), ("working", .working),
        ]
        for (name, state) in states {
            XCTAssertEqual(LiveEvent.parse("{\"type\":\"live.state\",\"state\":\"\(name)\"}"),
                           LiveEvent.state(state, detail: nil))
        }
        XCTAssertEqual(
            LiveEvent.parse(#"{"type":"live.state","state":"working","detail":"Opening Mail"}"#),
            LiveEvent.state(.working, detail: "Opening Mail"))

        XCTAssertEqual(
            LiveEvent.parse(#"{"type":"live.transcript","role":"user","text":"hi","final":true}"#),
            LiveEvent.transcript(role: "user", text: "hi", final: true))
        XCTAssertEqual(
            LiveEvent.parse(#"{"type":"live.transcript","role":"assistant","text":"He","final":false}"#),
            LiveEvent.transcript(role: "assistant", text: "He", final: false))

        // "AQID" is the bytes 1, 2, 3.
        XCTAssertEqual(
            LiveEvent.parse(#"{"type":"response.output_audio.delta","item_id":"item_1","delta":"AQID"}"#),
            LiveEvent.audio(Data([1, 2, 3]), itemId: "item_1"))
        XCTAssertEqual(
            LiveEvent.parse(#"{"type":"response.output_audio.delta","delta":"AQID"}"#),
            LiveEvent.audio(Data([1, 2, 3]), itemId: nil))

        XCTAssertEqual(LiveEvent.parse(#"{"type":"live.interrupt"}"#), LiveEvent.interrupt)
        XCTAssertEqual(LiveEvent.parse(#"{"type":"live.ended","reason":"idle"}"#),
                       LiveEvent.ended(reason: "idle", message: nil))
        XCTAssertEqual(
            LiveEvent.parse(#"{"type":"live.ended","reason":"error","message":"Live is already on."}"#),
            LiveEvent.ended(reason: "error", message: "Live is already on."))
        XCTAssertEqual(LiveEvent.parse(#"{"type":"error","message":"No reply"}"#),
                       LiveEvent.error("No reply"))

        let rejected = [
            #"{"type":"something.new"}"#,
            #"{"state":"listening"}"#,
            "not json",
            "",
            "[]",
            #"{"type":"session.ready","brain":"realtime","model":"m1"}"#,
            #"{"type":"live.state"}"#,
            #"{"type":"live.state","state":"dancing"}"#,
            // The app's own states never come from the sidecar.
            #"{"type":"live.state","state":"off"}"#,
            #"{"type":"live.state","state":"connecting"}"#,
            #"{"type":"live.transcript","role":"user","text":"hi"}"#,
            #"{"type":"response.output_audio.delta","item_id":"item_1"}"#,
            #"{"type":"response.output_audio.delta","delta":"not base64!"}"#,
            #"{"type":"live.ended"}"#,
            #"{"type":"error"}"#,
        ]
        for json in rejected {
            XCTAssertNil(LiveEvent.parse(json), json)
        }
    }

    // MARK: - Echo gate

    /// Little-endian PCM16 at a constant amplitude, so its RMS is amplitude / 32768.
    private func pcm16(amplitude: Int16, samples: Int = 480) -> Data {
        var data = Data()
        for _ in 0 ..< samples {
            let bits = UInt16(bitPattern: amplitude)
            data.append(UInt8(bits & 0xFF))
            data.append(UInt8(bits >> 8))
        }
        return data
    }

    func testEchoGateSilencesQuietAudioWhilePlaying() {
        let gate = LiveEchoGate(threshold: 0.02)
        let quiet = pcm16(amplitude: 983)
        XCTAssertEqual(LiveEchoGate.rms(quiet), 0.03, accuracy: 0.0001)
        XCTAssertEqual(gate.filter(quiet, aetherAudible: true), Data(count: quiet.count))
        XCTAssertEqual(gate.filter(quiet, aetherAudible: false), quiet)
    }

    func testEchoGatePassesLoudAudioWhilePlaying() {
        let gate = LiveEchoGate(threshold: 0.02)
        let loud = pcm16(amplitude: -6554)
        XCTAssertEqual(LiveEchoGate.rms(loud), 0.2, accuracy: 0.0001)
        XCTAssertEqual(gate.filter(loud, aetherAudible: true), loud)
    }

    func testEchoGateKeepsLength() {
        let gate = LiveEchoGate(threshold: 0.02)
        XCTAssertEqual(LiveEchoGate.rms(Data()), 0)
        XCTAssertEqual(gate.filter(Data(), aetherAudible: true).count, 0)

        // An odd last byte doesn't count towards the loudness, and isn't dropped.
        var odd = pcm16(amplitude: 100, samples: 3)
        odd.append(0x7F)
        XCTAssertEqual(LiveEchoGate.rms(odd), 100.0 / 32768.0, accuracy: 0.0001)
        XCTAssertEqual(gate.filter(odd, aetherAudible: true), Data(count: 7))
        XCTAssertEqual(gate.filter(odd, aetherAudible: false), odd)
    }

    // MARK: - Messages

    private func decode(_ json: String) throws -> [String: Any] {
        let object = try JSONSerialization.jsonObject(with: Data(json.utf8))
        return try XCTUnwrap(object as? [String: Any])
    }

    func testMessagesAreValidJSON() throws {
        let start = try decode(LiveMessage.start(source: "wake", text: "open \"Mail\"\nplease"))
        XCTAssertEqual(start["type"] as? String, "start")
        XCTAssertEqual(start["source"] as? String, "wake")
        XCTAssertEqual(start["text"] as? String, "open \"Mail\"\nplease")

        let bareStart = try decode(LiveMessage.start(source: "menu", text: nil))
        XCTAssertEqual(bareStart["type"] as? String, "start")
        XCTAssertNil(bareStart["text"])

        let audio = try decode(LiveMessage.audio(Data([1, 2, 3])))
        XCTAssertEqual(audio["type"] as? String, "input_audio")
        XCTAssertEqual(audio["audio"] as? String, "AQID")

        let text = try decode(LiveMessage.text("hello"))
        XCTAssertEqual(text["type"] as? String, "input_text")
        XCTAssertEqual(text["text"] as? String, "hello")

        let interrupted = try decode(LiveMessage.interrupted(itemId: "item_1", audioEndMs: 1200))
        XCTAssertEqual(interrupted["type"] as? String, "interrupted")
        XCTAssertEqual(interrupted["item_id"] as? String, "item_1")
        XCTAssertEqual(interrupted["audio_end_ms"] as? Int, 1200)

        let nothingPlayed = try decode(LiveMessage.interrupted(itemId: nil, audioEndMs: 0))
        XCTAssertEqual(nothingPlayed["type"] as? String, "interrupted")
        XCTAssertNil(nothingPlayed["item_id"])
        XCTAssertEqual(nothingPlayed["audio_end_ms"] as? Int, 0)

        let promptDone = try decode(LiveMessage.confirmPromptDone(requestId: "req_1"))
        XCTAssertEqual(promptDone["type"] as? String, "confirm_prompt_done")
        XCTAssertEqual(promptDone["request_id"] as? String, "req_1")

        let end = try decode(LiveMessage.end())
        XCTAssertEqual(end["type"] as? String, "end")
    }

    // MARK: - Microphone

    func testStreamerRebuildsConverterOnFormatChange() throws {
        let f48k = AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 1)!
        let f16k = AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1)!
        let stereo = AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 2)!
        XCTAssertTrue(RealtimeMicStreamer.needsRebuild(current: nil, incoming: f48k))
        XCTAssertFalse(RealtimeMicStreamer.needsRebuild(current: f48k, incoming: f48k))
        XCTAssertTrue(RealtimeMicStreamer.needsRebuild(current: f48k, incoming: f16k))
        XCTAssertTrue(RealtimeMicStreamer.needsRebuild(current: f48k, incoming: stereo))

        // One second at each rate must come out as about one second at 24 kHz. The
        // resampler holds a little back; a stale 48 kHz converter would give a third.
        let target = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 24_000,
                                   channels: 1, interleaved: true)!
        let converter = RealtimeMicConverter(target: target)
        for format in [f48k, f16k] {
            let frames = AVAudioFrameCount(format.sampleRate)
            let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frames)!
            buffer.frameLength = frames
            let data = try XCTUnwrap(converter.convert(buffer))
            let samples = data.count / 2
            XCTAssertTrue(abs(samples - 24_000) <= 2_400,
                          "expected ~24000 samples from \(format.sampleRate) Hz, got \(samples)")
        }
    }
}
