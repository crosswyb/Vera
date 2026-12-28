import AVFoundation
import Foundation

/// A single local trial. No meeting, outbox, lease, cloud fallback or file writer.
@MainActor
public enum ReadinessProbe {
    enum Failure: Error { case deviceChanged, capture }

    struct Input {
        private(set) var samples: [Int16] = []
        private(set) var level = 0.0
        private(set) var frameCount = 0
        private var signalFrames = 0
        let keepSamples: Bool

        init(keepSamples: Bool) { self.keepSamples = keepSamples }

        var status: String {
            guard frameCount > 0 else { return "noFrames" }
            // Require at least 50 ms above the floor to exclude a single click.
            return signalFrames >= SpeechPCM.rate / 20 ? "signal" : "silent"
        }

        mutating func append(_ values: [Int16]) {
            let packet = values.prefix(5 * SpeechPCM.rate - frameCount)
            guard !packet.isEmpty else { return }
            frameCount += packet.count
            if keepSamples { samples.append(contentsOf: packet) }
            let energy = packet.reduce(0.0) { $0 + Double($1) * Double($1) }
            let rms = sqrt(energy / Double(packet.count)) / 32768
            level = min(1, rms * 8)
            if rms >= 0.003 { signalFrames += packet.count }
        }
    }

    static func capture(_ source: any CapturedAudioSource, keepSamples: Bool, duration: Duration = .seconds(5),
                        progress: (Double) -> Void) async throws -> Input {
        try Task.checkCancellation()
        let (buffers, continuation) = AsyncThrowingStream.makeStream(
            of: AVAudioPCMBuffer.self, bufferingPolicy: .bufferingOldest(64)
        )
        source.onRateChange = { continuation.finish(throwing: Failure.deviceChanged) }
        source.onFailure = { _ in continuation.finish(throwing: Failure.capture) }
        source.onAudio = { buffer in
            if case .dropped = continuation.yield(buffer) { continuation.finish(throwing: Failure.capture) }
        }
        defer { continuation.finish(); source.stop() }
        try source.start()
        let timer = Task {
            try await Task.sleep(for: duration)
            continuation.finish()
        }
        defer { timer.cancel() }
        var input = Input(keepSamples: keepSamples)
        let converter = SpeechPCM()
        var nextUpdate = ContinuousClock.now
        for try await buffer in buffers {
            try Task.checkCancellation()
            input.append(try converter.samples(buffer))
            if ContinuousClock.now >= nextUpdate {
                progress(input.level)
                nextUpdate = .now.advanced(by: .milliseconds(100))
            }
        }
        try Task.checkCancellation()
        input.append(try converter.drain())
        return input
    }

    /// Only an explicit microphone trial may open the system permission sheet.
    /// Cancel the waiter independently of the lifetime of that system sheet.
    private static func requestMicrophone() async throws -> AVAuthorizationStatus {
        let permission = AVCaptureDevice.authorizationStatus(for: .audio)
        guard permission == .notDetermined else { return permission }
        let (answers, answer) = AsyncStream.makeStream(of: Bool.self)
        AVCaptureDevice.requestAccess(for: .audio) { granted in
            answer.yield(granted)
            answer.finish()
        }
        for await granted in answers { return granted ? .authorized : .denied }
        throw CancellationError()
    }

    public static func run(source: AudioSourceKind?, provider: String?, sample: URL?,
                           progress: ([String: Any]) -> Void) async -> [String: Any] {
        await trial(source: source, provider: provider, sample: sample, progress: progress,
                    requestAccess: requestMicrophone, makeSource: { kind in
            if kind == .microphone { return MicrophoneSource() }
            return SystemAudioTap()
        }, recognize: { engine, samples, sample in
            if engine == "qwen_local" { return try await recognizeQwen(samples: samples, sample: sample) }
            return try await recognizeApple(samples: samples, sample: sample)
        })
    }

    static func trial(source: AudioSourceKind?, provider: String?, sample: URL?, duration: Duration = .seconds(5),
                      progress: ([String: Any]) -> Void, requestAccess: () async throws -> AVAuthorizationStatus,
                      makeSource: (AudioSourceKind) -> any CapturedAudioSource,
                      recognize: (String, [Int16]?, URL?) async throws -> String) async -> [String: Any] {
        guard source != .file, source != nil || (sample?.isFileURL == true && provider != nil),
              provider == nil || provider == "apple_local" || provider == "qwen_local" else {
            return ["status": "failed", "reason": "invalid"]
        }
        var recognizing = false
        do {
            try Task.checkCancellation()
            var samples: [Int16]?
            if let source {
                if source == .microphone {
                    let permission = try await requestAccess()
                    if permission == .restricted { return ["status": "restricted"] }
                    guard permission == .authorized else { return ["status": "denied"] }
                }
                try Task.checkCancellation()
                let input = try await capture(makeSource(source), keepSamples: provider != nil, duration: duration) {
                    progress(["status": "running", "level": $0])
                }
                guard input.status == "signal", provider != nil else {
                    return ["status": input.status, "level": input.level]
                }
                samples = input.samples
            }
            try Task.checkCancellation()
            guard let provider else { throw Failure.capture }
            recognizing = true
            progress(["status": "recognizing"])
            let text = try await recognize(provider, samples, sample)
            try Task.checkCancellation()
            return verdict(text: text, builtIn: source == nil)
        } catch is CancellationError {
            return ["status": "cancelled"]
        } catch AudioCoreError.systemAudioDenied {
            return ["status": "denied"]
        } catch Failure.deviceChanged {
            return ["status": "failed", "reason": "deviceChanged"]
        } catch QwenASRError.timedOut {
            return ["status": "failed", "reason": "timeout"]
        } catch {
            return ["status": "failed", "reason": recognizing ? "engine" : "capture"]
        }
    }

    static func verdict(text: String, builtIn: Bool) -> [String: Any] {
        let value = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !value.isEmpty else { return ["status": "noText"] }
        if builtIn && !value.contains("语音转写") && !value.contains("完整识别") && value.count < 6 {
            return ["status": "failed", "reason": "engine"]
        }
        return ["status": "passed", "text": String(value.prefix(512))]
    }

    private static func recognizeQwen(samples: [Int16]?, sample: URL?) async throws -> String {
        let client = QwenASRClient.shared
        do {
            let result: String
            if let samples { result = try await client.probePCM(samples) }
            else if let sample { result = try await client.probe(sampleURL: sample).text }
            else { throw Failure.capture }
            await client.shutdownIfIdle()
            return result
        } catch {
            await client.shutdownIfIdle()
            throw error
        }
    }

    private static func recognizeApple(samples: [Int16]?, sample: URL?) async throws -> String {
        guard await LocalSpeechModels.status(locale: "zh-CN") == "installed" else {
            throw AudioCoreError.modelUnavailable("zh-CN")
        }
        try Task.checkCancellation()
        let worker = try await LocalRecognition.start(locale: "zh-CN")
        do {
            return try await withTaskCancellationHandler {
                try Task.checkCancellation()
                if let samples {
                    let frames = AVAudioFrameCount(samples.count)
                    guard let buffer = AVAudioPCMBuffer(pcmFormat: SpeechPCM().format, frameCapacity: frames),
                          let data = buffer.int16ChannelData?[0] else { throw AudioCoreError.conversionFailed }
                    buffer.frameLength = frames
                    samples.withUnsafeBufferPointer { data.update(from: $0.baseAddress!, count: $0.count) }
                    let converter = PCMConverter()
                    guard let converted = converter.convert(buffer, to: worker.format) else {
                        throw AudioCoreError.conversionFailed
                    }
                    try worker.append(converted)
                    try converter.drain { try worker.append($0) }
                } else if let sample {
                    let decoder = try await FileAudioDecoder.open(AVURLAsset(url: sample), format: worker.format)
                    defer { decoder.cancel() }
                    while let buffer = try decoder.nextBuffer() { try worker.append(buffer) }
                }
                try await worker.finish()
                var text = ""
                for try await piece in worker.results where piece.isFinal { text += piece.text }
                return text
            } onCancel: {
                Task { await worker.cancel() }
            }
        } catch {
            if !Task.isCancelled { await worker.cancel() }
            throw error
        }
    }
}
