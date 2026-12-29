@testable import AudioCore
import AVFoundation
import Foundation

@MainActor
private final class VocabCheckingSocket: DashScopeSocket {
    var response: HTTPURLResponse?
    private(set) var lastRunTaskParameters: [String: Any]?
    private var runTaskWaiter: CheckedContinuation<Void, Never>?
    private var inbox: [URLSessionWebSocketTask.Message] = []
    private var waiter: CheckedContinuation<URLSessionWebSocketTask.Message, Error>?
    private var closed = false

    func waitForRunTask() async {
        if lastRunTaskParameters != nil { return }
        await withCheckedContinuation { runTaskWaiter = $0 }
    }

    func send(_ message: URLSessionWebSocketTask.Message) async throws {
        if case let .string(json) = message,
           let obj = try JSONSerialization.jsonObject(with: Data(json.utf8)) as? [String: Any],
           let header = obj["header"] as? [String: Any],
           (header["action"] as? String) == "run-task",
           let payload = obj["payload"] as? [String: Any] {
            lastRunTaskParameters = payload["parameters"] as? [String: Any]
            runTaskWaiter?.resume()
            runTaskWaiter = nil
            let taskID = header["task_id"] as? String ?? ""
            let started = try JSONSerialization.data(withJSONObject: ["header": ["task_id": taskID, "event": "task-started"]])
            let msg = URLSessionWebSocketTask.Message.data(started)
            if let waiter { self.waiter = nil; waiter.resume(returning: msg) } else { inbox.append(msg) }
        }
    }

    func receive() async throws -> URLSessionWebSocketTask.Message {
        if closed { throw URLError(.networkConnectionLost) }
        if !inbox.isEmpty { return inbox.removeFirst() }
        return try await withCheckedThrowingContinuation { waiter = $0 }
    }

    func close() {
        closed = true
        waiter?.resume(throwing: URLError(.networkConnectionLost))
        waiter = nil
    }
}

private func makeSineBuffer(amplitude: Float, frequency: Float = 800, sampleRate: Double = 16_000, frames: Int = 1600) -> AVAudioPCMBuffer {
    let format = AVAudioFormat(standardFormatWithSampleRate: sampleRate, channels: 1)!
    let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(frames))!
    buffer.frameLength = AVAudioFrameCount(frames)
    let samples = buffer.floatChannelData![0]
    for i in 0..<frames {
        samples[i] = amplitude * sinf(2 * .pi * frequency * Float(i) / Float(sampleRate))
    }
    return buffer
}

@main
@MainActor
enum RealtimeASREnhancementSmoke {
    // Exercise the real VAD -> temp WAV -> recognition -> stop path.  Only the
    // local worker reply is substituted; a withheld reply ignores cancellation.
    private static func qwenStopReceipt(delayed: Bool) async throws {
        var parked: CheckedContinuation<String, Never>?
        var requests = 0, finals: [String] = [], gaps: [ClosedRange<Int>] = []
        let recognition = LiveCaptureRecognition(
            config: .init(meetingID: "fixture", sources: [.system]), speech: .localQwen(), lease: nil, makeSocket: nil,
            transcribeQwen: { request in
                let wav = try AVAudioFile(forReading: request.audioURL)
                precondition(wav.length >= 2_400)
                requests += 1
                if delayed { return await withCheckedContinuation { parked = $0 } }
                return "本场测试"
            },
            onEvent: { type, _, _, _, _, interval in
                if type == "asr.gap", let interval { gaps.append(interval) }
            },
            onChange: { change, _ in if change.type == "transcript.final" { finals.append(change.text) } }
        )
        recognition.beginStandaloneQwen()
        for _ in 0..<4 { recognition.receive(makeSineBuffer(amplitude: 0.2), voiced: true) }
        let start = ContinuousClock.now
        await recognition.finish(graceful: true, deadline: start.advanced(by: delayed ? .milliseconds(180) : .seconds(1)))
        precondition(requests == 1)
        if delayed {
            precondition(ContinuousClock.now - start < .seconds(1))
            precondition(parked != nil && finals.isEmpty && gaps.count == 1 && gaps[0].upperBound == 400)
            parked?.resume(returning: "迟到的结果"); parked = nil
            try await Task.sleep(for: .milliseconds(40))
            precondition(finals.isEmpty && gaps.count == 1)
        } else {
            precondition(finals == ["本场测试"] && gaps.isEmpty)
        }
    }

    // At 48 kHz, the converter holds the very end of this 150 ms utterance
    // until drain. Only a voiced, gracefully stopped utterance qualifies.
    private static func qwenResampledStop() async throws {
        for (frames, amplitude, graceful, expected) in [
            (7200, Float(0.2), true, 1), (7197, 0.2, true, 0),
            (7200, 0, true, 0), (7200, 0.2, false, 0)
        ] {
            var lengths: [AVAudioFramePosition] = []
            var finals: [String] = []
            let recognition = LiveCaptureRecognition(
                config: .init(meetingID: "fixture", sources: [.system]), speech: .localQwen(), lease: nil, makeSocket: nil,
                transcribeQwen: { request in
                    lengths.append(try AVAudioFile(forReading: request.audioURL).length)
                    return "末句测试"
                },
                onEvent: { _, _, _, _, _, _ in },
                onChange: { change, _ in if change.type == "transcript.final" { finals.append(change.text) } }
            )
            recognition.beginStandaloneQwen()
            recognition.receive(makeSineBuffer(amplitude: amplitude, sampleRate: 48_000, frames: frames), voiced: false)
            await recognition.finish(graceful: graceful, deadline: ContinuousClock.now.advanced(by: .seconds(2)))
            precondition(lengths == (expected == 1 ? [2_400] : []), "Unexpected resampled tail at \(frames): \(lengths)")
            precondition(finals == (expected == 1 ? ["末句测试"] : []))
        }
    }

    static func main() async throws {
        // 1. AdaptiveSpeechVAD rejects low ambient hum and detects speech-band signal.
        let vad = AdaptiveSpeechVAD(source: .microphone)
        let quiet = makeSineBuffer(amplitude: 0.002, frequency: 60)
        for _ in 0..<8 {
            let res = vad.process(quiet)
            assert(!res.isSpeech, "Expected quiet 60Hz hum not to trigger speech")
        }
        let speech = makeSineBuffer(amplitude: 0.08, frequency: 900)
        let active = vad.process(speech)
        assert(active.isSpeech, "Expected 900Hz speech-band signal to trigger VAD")

        // 2. EchoBleedTracker suppresses speaker-bleed on mic while preserving double-talk.
        let tracker = EchoBleedTracker()
        let baseNs: UInt64 = 1_000_000_000
        tracker.recordSystemPlayback(rms: 0.25, timestampNs: baseNs)
        let bleedBuffer = makeSineBuffer(amplitude: 0.04, frequency: 900)
        let bleedEval = vad.process(bleedBuffer)
        let suppressed = tracker.filterMicrophoneForASR(
            bleedBuffer, micRMS: bleedEval.rms, noiseFloor: bleedEval.noiseFloor,
            vadSpeech: bleedEval.isSpeech, timestampNs: baseNs + 40_000_000
        )
        assert(suppressed.suppressed && !suppressed.voiced, "Expected echo bleed to be suppressed")

        let doubleTalk = makeSineBuffer(amplitude: 0.22, frequency: 900)
        let dtEval = vad.process(doubleTalk)
        let passed = tracker.filterMicrophoneForASR(
            doubleTalk, micRMS: dtEval.rms, noiseFloor: dtEval.noiseFloor,
            vadSpeech: dtEval.isSpeech, timestampNs: baseNs + 40_000_000
        )
        assert(!passed.suppressed && passed.voiced, "Expected near-end double-talk to pass through")

        // 3. DashScopeRecognition propagates vocabulary_id into run-task parameters.
        let json = """
        {"provider":"dashscope","endpoint":"wss://dashscope.aliyuncs.com/api-ws/v1/inference","model":"fun-asr-realtime","api_key":"k","fallback_to_apple":true,"revision":1,"vocabulary_id":"vocab-custom-123"}
        """.data(using: .utf8)!
        let config = try JSONDecoder().decode(SpeechSessionConfig.self, from: json)
        assert(config.vocabularyID == "vocab-custom-123")
        let socket = VocabCheckingSocket()
        let recog = try DashScopeRecognition(config: config, lease: SpeechLease(seconds: 10), makeSocket: { _ in socket })
        recog.start(until: ContinuousClock().now.advanced(by: .seconds(5)))
        await socket.waitForRunTask()
        assert((socket.lastRunTaskParameters?["vocabulary_id"] as? String) == "vocab-custom-123", "Expected vocabulary_id in run-task parameters")
        recog.cancel()

        try await qwenResampledStop()
        try await qwenStopReceipt(delayed: false)
        try await qwenStopReceipt(delayed: true)

        // 4. Stale superseded interims (endMS <= confirmedThroughMS) must not fabricate a stop-tail gap,
        //    while genuine unfinalized tail interims (endMS > confirmedThroughMS or early non-empty draft) must.
        let staleInterims: [String: TranscriptChange] = [
            "seg-early-1": TranscriptChange(type: "transcript.interim", segmentID: "seg-early-1", revision: 1, supersedesRevision: nil, text: "旧草稿一", startMS: 120_000, endMS: 120_500),
            "seg-early-2": TranscriptChange(type: "transcript.interim", segmentID: "seg-early-2", revision: 1, supersedesRevision: nil, text: "旧草稿二", startMS: 240_000, endMS: 240_600),
        ]
        precondition(!LiveCaptureRecognition.hasUnconfirmedOpenTail(staleInterims, confirmedThroughMS: 300_000),
                     "Stale interims before confirmedThroughMS must not trigger speech_finalization_incomplete")
        precondition(!LiveCaptureRecognition.hasUnconfirmedOpenTail([:], confirmedThroughMS: 0),
                     "Empty open interims must not trigger gap")
        let activeTail: [String: TranscriptChange] = [
            "seg-early": TranscriptChange(type: "transcript.interim", segmentID: "seg-early", revision: 1, supersedesRevision: nil, text: "旧草稿", startMS: 120_000, endMS: 120_500),
            "seg-tail": TranscriptChange(type: "transcript.interim", segmentID: "seg-tail", revision: 1, supersedesRevision: nil, text: "末尾未定稿", startMS: 300_200, endMS: 302_000),
        ]
        precondition(LiveCaptureRecognition.hasUnconfirmedOpenTail(activeTail, confirmedThroughMS: 300_000),
                     "Unconfirmed tail after confirmedThroughMS must still report speech_finalization_incomplete")
        let zeroEpochDraft: [String: TranscriptChange] = [
            "seg-zero": TranscriptChange(type: "transcript.interim", segmentID: "seg-zero", revision: 1, supersedesRevision: nil, text: "刚开口", startMS: 0, endMS: 0),
        ]
        precondition(LiveCaptureRecognition.hasUnconfirmedOpenTail(zeroEpochDraft, confirmedThroughMS: 0),
                     "Non-empty interim before any confirmed transcript must still report gap")

        print("Qwen stop passed: timely tail retained, unanswered local tail marked once and late result ignored.")
        print("RealtimeASREnhancementSmoke passed: VAD, echo-bleed suppression, double-talk preservation, DashScope vocabulary_id, and stop-tail open-interim check verified.")
    }
}
