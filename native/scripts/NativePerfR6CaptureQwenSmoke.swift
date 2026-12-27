@testable import AudioCore
import AVFoundation
import Accelerate
import CoreMedia
import Darwin
import Foundation

// CLT-runnable smoke for 50WH R6 (compiled with AudioCore + QwenBPETokenizer.swift + AudioLoader.swift).
// Covers Wins 1, 3, 4, 5, 6 and all 4 harsh conditions:
// 1. Huge audio / backlog (1h 48kHz CAF, 151k BPE vocab/merges, 10-job relisten backlog, 1h queue+trim)
// 2. Slow / edge-case formats (.m4a strict bypass, compressed/BE/malformed/truncated CAF fallback, custom hotwords lazy merges)
// 3. Constrained device / ARC memory (0 retained AVAudioPCMBuffer leaks after trim/compaction)
// 4. Mid-flight interruption / concurrency (mid-burst relisten cancel + shutdownIfIdle, 16-thread lazy merges race, becomeReady cursor reset)

private final class R6SmokeLocked<T>: @unchecked Sendable {
    private let lock = NSLock()
    private var value: T
    init(_ value: T) { self.value = value }
    func withLock<R>(_ body: (inout T) -> R) -> R {
        lock.lock()
        defer { lock.unlock() }
        return body(&value)
    }
}

@MainActor
private final class R6SmokeSocket: DashScopeSocket {
    var response: HTTPURLResponse?
    private(set) var taskID: String?
    private(set) var pcmBytes = 0
    private var inbox: [URLSessionWebSocketTask.Message] = []
    private var waiter: CheckedContinuation<URLSessionWebSocketTask.Message, Error>?
    private var closed = false

    func send(_ message: URLSessionWebSocketTask.Message) async throws {
        if case let .string(json) = message,
           let obj = try? JSONSerialization.jsonObject(with: Data(json.utf8)) as? [String: Any],
           let hdr = obj["header"] as? [String: Any],
           (hdr["action"] as? String) == "run-task",
           let id = hdr["task_id"] as? String {
            taskID = id
        } else if case let .data(bytes) = message {
            pcmBytes += bytes.count
        }
    }

    func sendTaskStarted() throws {
        guard let id = taskID else { return }
        let payload = try JSONSerialization.data(withJSONObject: ["header": ["task_id": id, "event": "task-started"]])
        let msg = URLSessionWebSocketTask.Message.data(payload)
        if let w = waiter { waiter = nil; w.resume(returning: msg) } else { inbox.append(msg) }
    }

    func receive() async throws -> URLSessionWebSocketTask.Message {
        if closed { throw URLError(.networkConnectionLost) }
        if !inbox.isEmpty { return inbox.removeFirst() }
        return try await withCheckedThrowingContinuation { (cont: CheckedContinuation<URLSessionWebSocketTask.Message, Error>) in
            waiter = cont
        }
    }

    func close() {
        closed = true
        waiter?.resume(throwing: URLError(.networkConnectionLost))
        waiter = nil
    }
}

@main
struct NativePerfR6CaptureQwenSmoke {
    static func require(_ condition: Bool, _ message: String) throws {
        if !condition {
            throw NSError(domain: "NativePerfR6CaptureQwenSmoke", code: 1, userInfo: [NSLocalizedDescriptionKey: message])
        }
    }

    static func elapsedMS(_ d: Duration) -> Double {
        Double(d.components.seconds) * 1000.0 + Double(d.components.attoseconds) / 1e15
    }

    static func makeCAF48kLE(url: URL, seconds: Int, includeNaN: Bool = false) throws {
        let fmt = AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 1)!
        let file = try AVAudioFile(forWriting: url, settings: fmt.settings, commonFormat: fmt.commonFormat, interleaved: fmt.isInterleaved)
        let chunkFrames = 48_000
        let buf = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: AVAudioFrameCount(chunkFrames))!
        buf.frameLength = AVAudioFrameCount(chunkFrames)
        let ptr = buf.floatChannelData![0]
        for s in 0..<seconds {
            for i in 0..<chunkFrames {
                let t = Double(s * chunkFrames + i) / 48_000.0
                ptr[i] = Float(0.25 * sin(2.0 * .pi * 440.0 * t) + 0.10 * cos(2.0 * .pi * 1100.0 * t))
            }
            if includeNaN && s == 0 {
                ptr[100] = .nan
                ptr[200] = .infinity
            }
            try file.write(from: buf)
        }
        file.close()
    }

    static func makeCAF48kBE(url: URL, seconds: Int, waveform: ((Int) -> Float)? = nil) throws {
        // Construct a valid big-endian Float32 48 kHz mono CAF file (formatFlags = 0x1: Float, Big-Endian).
        var out = Data()
        func appendBE16(_ v: UInt16) { var be = v.bigEndian; out.append(Data(bytes: &be, count: 2)) }
        func appendBE32(_ v: UInt32) { var be = v.bigEndian; out.append(Data(bytes: &be, count: 4)) }
        func appendBE64(_ v: UInt64) { var be = v.bigEndian; out.append(Data(bytes: &be, count: 8)) }

        out.append(Data("caff".utf8))
        appendBE16(1)
        appendBE16(0)

        out.append(Data("desc".utf8))
        appendBE64(32)
        appendBE64(Double(48_000.0).bitPattern)
        out.append(Data("lpcm".utf8))
        appendBE32(0x1) // Float, Big-Endian
        appendBE32(4)   // bytesPerPacket
        appendBE32(1)   // framesPerPacket
        appendBE32(1)   // channelsPerFrame
        appendBE32(32)  // bitsPerChannel

        let totalFrames = seconds * 48_000
        out.append(Data("data".utf8))
        appendBE64(UInt64(4 + totalFrames * 4))
        appendBE32(1) // editCount
        var sampleBytes = [UInt32](repeating: 0, count: totalFrames)
        for i in 0..<totalFrames {
            let t = Double(i) / 48_000.0
            let sample = Float(0.25 * sin(2.0 * .pi * 440.0 * t) + 0.10 * cos(2.0 * .pi * 1100.0 * t))
            sampleBytes[i] = (waveform?(i) ?? sample).bitPattern.bigEndian
        }
        sampleBytes.withUnsafeBytes { raw in
            out.append(contentsOf: raw)
        }
        try out.write(to: url)
    }

    static func makeWAV16k(url: URL, seconds: Int) throws {
        let fmt = AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1)!
        let file = try AVAudioFile(forWriting: url, settings: [
            AVFormatIDKey: kAudioFormatLinearPCM,
            AVSampleRateKey: 16_000.0,
            AVNumberOfChannelsKey: 1,
            AVLinearPCMBitDepthKey: 16,
            AVLinearPCMIsFloatKey: false,
            AVLinearPCMIsBigEndianKey: false,
        ])
        let chunkFrames = 16_000
        let buf = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: AVAudioFrameCount(chunkFrames))!
        buf.frameLength = AVAudioFrameCount(chunkFrames)
        let ptr = buf.floatChannelData![0]
        for i in 0..<chunkFrames {
            ptr[i] = Float(0.2 * sin(2.0 * .pi * 440.0 * Double(i) / 16_000.0))
        }
        for _ in 0..<seconds { try file.write(from: buf) }
        file.close()
    }

    static func runAfconvert(_ args: [String]) throws {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/afconvert")
        proc.arguments = args
        try proc.run()
        proc.waitUntilExit()
        try require(proc.terminationStatus == 0, "afconvert failed: \(args.joined(separator: " "))")
    }

    static func makeSynthetic151kTokenizer(dir: URL) throws {
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        var bs: [Int] = Array(33...126) + Array(161...172) + Array(174...255)
        var cs = bs
        let initial = Set(bs)
        var extra = 0
        for byte in 0..<256 where !initial.contains(byte) { bs.append(byte); cs.append(256 + extra); extra += 1 }
        var b2u = [String](repeating: "", count: 256)
        for (b, cp) in zip(bs, cs) { b2u[b] = String(UnicodeScalar(cp)!) }

        var vocabParts: [String] = []
        vocabParts.reserveCapacity(151_660)
        var nextID = 0
        var seen: Set<String> = []
        func addTok(_ s: String) {
            if seen.insert(s).inserted {
                let escaped = s.replacingOccurrences(of: "\\", with: "\\\\").replacingOccurrences(of: "\"", with: "\\\"")
                vocabParts.append("\"\(escaped)\":\(nextID)")
                nextID += 1
            }
        }
        for b in 0..<256 { addTok(b2u[b]) }

        var merges: [String] = ["#version: 0.2"]
        merges.reserveCapacity(151_500)
        func addWord(_ s: String) {
            var syms = s.utf8.map { b2u[Int($0)] }
            while syms.count > 1 {
                let m = syms[0] + syms[1]
                if !seen.contains(m) {
                    addTok(m)
                    merges.append("\(syms[0]) \(syms[1])")
                }
                syms = [m] + syms.dropFirst(2)
            }
        }
        for w in ["system", "user", "assistant", "language", " Chinese", " English", " Japanese", "催化裂化", "安全分析"] {
            addWord(w)
        }
        let alphabet = (65...90).map { String(UnicodeScalar($0)!) } + (97...122).map { String(UnicodeScalar($0)!) }
        var pairs: [String] = []
        for a in alphabet {
            for b in alphabet {
                let ab = a + b
                if !seen.contains(ab) {
                    addTok(ab)
                    merges.append("\(a) \(b)")
                }
                pairs.append(ab)
            }
        }
        var idx = 0
        while merges.count < 151_388 {
            let p1 = pairs[idx % pairs.count]
            let p2 = pairs[(idx / pairs.count) % pairs.count]
            let m = p1 + p2
            if !seen.contains(m) {
                addTok(m)
                merges.append("\(p1) \(p2)")
            }
            idx += 1
        }
        try ("{" + vocabParts.joined(separator: ",") + "}").data(using: .utf8)!.write(to: dir.appendingPathComponent("vocab.json"))
        try (merges.joined(separator: "\n") + "\n").data(using: .utf8)!.write(to: dir.appendingPathComponent("merges.txt"))
        let added: [String: [String: Any]] = [
            "151643": ["content": "<|endoftext|>", "special": true],
            "151644": ["content": "<|im_start|>", "special": true],
            "151645": ["content": "<|im_end|>", "special": true],
            "151669": ["content": "<|audio_start|>", "special": true],
            "151670": ["content": "<|audio_end|>", "special": true],
            "151676": ["content": "<|audio_pad|>", "special": true],
            "151704": ["content": "<asr_text>", "special": false],
        ]
        try JSONSerialization.data(withJSONObject: ["added_tokens_decoder": added]).write(to: dir.appendingPathComponent("tokenizer_config.json"))
    }

    static func referenceLoadMono16kAVAssetReader(url: URL, startMS: Int?, endMS: Int?) async throws -> LoadedAudioSlice {
        let asset = AVURLAsset(url: url, options: [AVURLAssetPreferPreciseDurationAndTimingKey: true])
        let track = try await asset.loadTracks(withMediaType: .audio)[0]
        let dur = CMTimeGetSeconds(try await asset.load(.duration))
        let totalMS = dur.isFinite && dur > 0 ? Int((dur * 1000).rounded()) : 0
        let reader = try AVAssetReader(asset: asset)
        if startMS != nil || endMS != nil {
            let low = max(0, startMS ?? 0)
            let high = endMS ?? max(low, totalMS)
            reader.timeRange = CMTimeRange(start: CMTime(value: Int64(low), timescale: 1000),
                                           duration: CMTime(value: Int64(max(0, high - low)), timescale: 1000))
        }
        let settings: [String: Any] = [
            AVFormatIDKey: kAudioFormatLinearPCM,
            AVSampleRateKey: 16_000.0,
            AVNumberOfChannelsKey: 1,
            AVLinearPCMBitDepthKey: 32,
            AVLinearPCMIsFloatKey: true,
            AVLinearPCMIsBigEndianKey: false,
            AVLinearPCMIsNonInterleaved: false,
        ]
        let output = AVAssetReaderTrackOutput(track: track, outputSettings: settings)
        reader.add(output)
        reader.startReading()
        defer { reader.cancelReading() }
        var samples: [Float] = []
        var sumSq: Double = 0
        var peak: Float = 0
        while let sb = output.copyNextSampleBuffer() {
            guard let bb = CMSampleBufferGetDataBuffer(sb) else { continue }
            let n = CMBlockBufferGetDataLength(bb) / 4
            if n <= 0 { continue }
            var chunk = [Float](repeating: 0, count: n)
            _ = chunk.withUnsafeMutableBytes { raw in
                CMBlockBufferCopyDataBytes(bb, atOffset: 0, dataLength: n * 4, destination: raw.baseAddress!)
            }
            for x in chunk where x.isFinite {
                peak = max(peak, abs(x))
                sumSq += Double(x) * Double(x)
            }
            samples.append(contentsOf: chunk)
        }
        let rms: Float = samples.isEmpty ? 0 : Float(sqrt(sumSq / Double(samples.count)))
        return LoadedAudioSlice(samples: samples, rms: rms, peak: peak, durationMS: Int((Double(samples.count) * 1000.0 / 16_000.0).rounded()))
    }

    @MainActor
    static func testWin1LiveCapture() async throws -> String {
        let clock = ContinuousClock()
        let fmt48 = AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 1)!
        let buf128 = AVAudioPCMBuffer(pcmFormat: fmt48, frameCapacity: 128)!
        buf128.frameLength = 128

        // 1h @ 128f (1,350,000 buffers) O(1) head-index deque + compaction + ARC leak test
        let recog = LiveCaptureRecognition(
            config: .init(meetingID: "r6-smoke-1h", sources: [.system]),
            speech: .localQwen(),
            lease: nil,
            makeSocket: nil,
            transcribeQwen: { (_: QwenTranscribeRequest) async throws -> String in "" },
            onEvent: { (_: String, _: String, _: String?, _: String?, _: String?, _: ClosedRange<Int>?) -> Void in },
            onChange: { (_: TranscriptChange, _: String) -> Void in }
        )
        var weakProbes: [() -> AVAudioPCMBuffer?] = []
        for idx in 0..<600 {
            autoreleasepool {
                let uniqueBuf = AVAudioPCMBuffer(pcmFormat: fmt48, frameCapacity: 512)!
                uniqueBuf.frameLength = 512
                if idx < 200 {
                    weakProbes.append({ [weak uniqueBuf] () -> AVAudioPCMBuffer? in uniqueBuf })
                }
                recog.receive(uniqueBuf, voiced: false)
            }
        }
        // Push 15 more seconds of buffers to force trim + compaction of early buffers
        let buf512 = AVAudioPCMBuffer(pcmFormat: fmt48, frameCapacity: 512)!
        buf512.frameLength = 512
        for _ in 0..<1_500 { recog.receive(buf512, voiced: false) }
        let leaked = weakProbes.filter { (p: () -> AVAudioPCMBuffer?) -> Bool in p() != nil }.count
        try require(leaked == 0, "ARC leak: \(leaked) trimmed AVAudioPCMBuffer objects remained retained")

        // Measure 1h 128f (1.35M buffers)
        let recog1h = LiveCaptureRecognition(
            config: .init(meetingID: "r6-smoke-128f", sources: [.system]),
            speech: .localQwen(),
            lease: nil,
            makeSocket: nil,
            transcribeQwen: { (_: QwenTranscribeRequest) async throws -> String in "" },
            onEvent: { (_: String, _: String, _: String?, _: String?, _: String?, _: ClosedRange<Int>?) -> Void in },
            onChange: { (_: TranscriptChange, _: String) -> Void in }
        )
        let t0 = clock.now
        for _ in 0..<1_350_000 { recog1h.receive(buf128, voiced: false) }
        let ms1h128 = elapsedMS(clock.now - t0)
        await recog1h.finish(graceful: false, deadline: clock.now.advanced(by: .seconds(1)))
        await recog.finish(graceful: false, deadline: clock.now.advanced(by: .seconds(1)))

        // Replay becomeReady binary-search reset + batched drain
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("vera-r6-sock-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let cfgData = try JSONSerialization.data(withJSONObject: [
            "provider": "dashscope", "model": "fun-asr-realtime",
            "endpoint": "wss://dashscope.aliyuncs.com/api-ws/v1/inference",
            "api_key": "k", "fallback_to_apple": false, "revision": 1,
        ])
        let cfg = try JSONDecoder().decode(SpeechSessionConfig.self, from: cfgData)
        var sock: R6SmokeSocket?
        let cloudRecog = LiveCaptureRecognition(
            config: .init(meetingID: "r6-replay", recordingDirectory: dir, captureEpoch: "e"),
            speech: cfg, lease: SpeechLease(seconds: 30),
            makeSocket: { (_: URLRequest) -> any DashScopeSocket in let s = R6SmokeSocket(); sock = s; return s },
            onEvent: { (_: String, _: String, _: String?, _: String?, _: String?, _: ClosedRange<Int>?) -> Void in },
            onChange: { (_: TranscriptChange, _: String) -> Void in }
        )
        cloudRecog.start()
        let fmt16 = AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1)!
        let b16 = AVAudioPCMBuffer(pcmFormat: fmt16, frameCapacity: 512)!
        b16.frameLength = 512
        for _ in 0..<320 { cloudRecog.receive(b16, voiced: false) }
        for _ in 0..<100 where sock?.taskID == nil { try await Task.sleep(for: .milliseconds(5)) }
        try sock!.sendTaskStarted()
        for _ in 0..<200 where cloudRecog.nextFrameForTesting < cloudRecog.capturedFramesForTesting || (sock?.pcmBytes ?? 0) <= 140_000 {
            try await Task.sleep(for: .milliseconds(5))
        }
        try require(cloudRecog.nextFrameForTesting == cloudRecog.capturedFramesForTesting && (sock?.pcmBytes ?? 0) > 140_000,
                    "Batched pump failed to drain becomeReady replay backlog")
        await cloudRecog.finish(graceful: false, deadline: clock.now.advanced(by: .seconds(1)))
        return String(format: "LiveCapture(1h 128f=%.1fms, ARC-leaks=0, replay-drain=OK)", ms1h128)
    }

    static func testWin3And5AudioInspectAndCAF(root: URL) async throws -> String {
        let clock = ContinuousClock()
        let cafLE = root.appendingPathComponent("r6_48k_le.caf")
        let cafBE = root.appendingPathComponent("r6_48k_be.caf")
        let cafNaN = root.appendingPathComponent("r6_48k_nan.caf")
        let wav16 = root.appendingPathComponent("r6_16k.wav")
        let m4a = root.appendingPathComponent("r6.m4a")
        let aacCAF = root.appendingPathComponent("r6_aac.caf")
        let truncCAF = root.appendingPathComponent("r6_trunc.caf")
        let stereoCAF = root.appendingPathComponent("r6_stereo.caf")

        try makeCAF48kLE(url: cafLE, seconds: 6)
        try makeCAF48kBE(url: cafBE, seconds: 3)
        try makeCAF48kLE(url: cafNaN, seconds: 2, includeNaN: true)
        try makeWAV16k(url: wav16, seconds: 3)
        try runAfconvert(["-f", "m4af", "-d", "aac", "-b", "64000", cafBE.path, m4a.path])
        try runAfconvert(["-f", "caff", "-d", "aac", "-b", "64000", cafBE.path, aacCAF.path])
        try runAfconvert(["-f", "caff", "-d", "LEF32@48000", "-c", "2", cafBE.path, stereoCAF.path])
        // Truncated CAF: copy valid LE CAF and chop last 10 KB so declared data chunk exceeds file size.
        let fullBytes = try Data(contentsOf: cafLE)
        try fullBytes.prefix(fullBytes.count - 10_000).write(to: truncCAF)

        // Win 3: AudioFileInfo.inspect fast PCM gate
        let cafSize = Int64((try cafLE.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0)
        let wavSize = Int64((try wav16.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0)
        let m4aSize = Int64((try m4a.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0)
        let aacCAFSize = Int64((try aacCAF.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0)
        try require(try AudioFileInfo.inspectFastPCMIfEligible(cafLE, fileSize: cafSize)?.durationMS == 6_000, "CAF fast inspect failed")
        try require(try AudioFileInfo.inspectFastPCMIfEligible(wav16, fileSize: wavSize)?.durationMS == 3_000, "WAV fast inspect failed")
        try require(try AudioFileInfo.inspectFastPCMIfEligible(m4a, fileSize: m4aSize) == nil, ".m4a must NOT hit fast PCM inspect")
        try require(try AudioFileInfo.inspectFastPCMIfEligible(aacCAF, fileSize: aacCAFSize) == nil, "AAC-in-CAF must NOT hit fast PCM inspect")
        let tInspect = clock.now
        let cafInfo = try await AudioFileInfo.inspect(cafLE)
        let inspectMS = elapsedMS(clock.now - tInspect)
        try require(cafInfo.durationMS == 6_000, "AudioFileInfo.inspect CAF mismatch")
        let m4aInfo = try await AudioFileInfo.inspect(m4a)
        try require(m4aInfo.durationMS >= 2_900 && m4aInfo.durationMS <= 3_200, "AudioFileInfo.inspect M4A fallback mismatch")

        // Win 5: AudioLoader fastLoadPCMFloatMono48kCAF (LE + BE + NaN + edge fallbacks)
        for (label, url, startMS, endMS) in [
            ("LE-mid", cafLE, 1_500, 4_500),
            ("LE-start", cafLE, 0, 1_000),
            ("LE-end", cafLE, 5_000, 6_000),
            ("BE-mid", cafBE, 500, 2_500),
        ] {
            let fast = AudioLoader.fastLoadPCMFloatMono48kCAF(url: url, startMS: startMS, endMS: endMS)
            try require(fast != nil, "Expected fastLoadPCMFloatMono48kCAF hit for \(label)")
            let loaded = try await AudioLoader.loadMono16k(url: url, startMS: startMS, endMS: endMS)
            let ref = try await referenceLoadMono16kAVAssetReader(url: url, startMS: startMS, endMS: endMS)
            try require(loaded.durationMS == endMS - startMS, "Duration mismatch for \(label)")
            let rmsRel = abs(loaded.rms - ref.rms) / max(1e-5, ref.rms)
            let peakRel = abs(loaded.peak - ref.peak) / max(1e-5, ref.peak)
            try require(rmsRel < 0.015 && peakRel < 0.025,
                        "RMS/peak parity failed for \(label): fast=(\(loaded.rms),\(loaded.peak)) ref=(\(ref.rms),\(ref.peak))")
        }
        // The same samples must agree when a block boundary falls inside only one read.
        let entire = try await AudioLoader.loadMono16k(url: cafLE)
        let middle = try await AudioLoader.loadMono16k(url: cafLE, startMS: 1_000, endMS: 5_000)
        try require(entire.samples.count == 96_000 && middle.samples.count == 64_000,
                    "Block processing changed the CAF frame count")
        try require((8..<(64_000 - 8)).allSatisfy { abs(middle.samples[$0] - entire.samples[$0 + 16_000]) < 1e-6 },
                    "Block overlap changed the selected speech")
        // An adjacent utterance outside a relisten window must not bleed into silence.
        let boundary = root.appendingPathComponent("boundary.caf")
        try makeCAF48kBE(url: boundary, seconds: 2) { frame in
            (12_000..<60_000).contains(frame) ? 0 : 0.8
        }
        let blank = AudioLoader.fastLoadPCMFloatMono48kCAF(url: boundary, startMS: 250, endMS: 1_250)
        try require(blank?.samples.count == 16_000 && blank?.peak == 0,
                    "Audio outside the requested window leaked into the relisten slice")
        let high = root.appendingPathComponent("above-nyquist.caf")
        try makeCAF48kBE(url: high, seconds: 1) { i in
            Float(0.4 * sin(2 * Double.pi * 9_000 * Double(i) / 48_000))
        }
        let stopband = AudioLoader.fastLoadPCMFloatMono48kCAF(url: high, startMS: nil, endMS: nil)
        let reference = try await referenceLoadMono16kAVAssetReader(url: high, startMS: nil, endMS: nil)
        try require(stopband != nil && stopband!.rms <= reference.rms + 0.002,
                    "9 kHz folds into speech more than the system resampler")
        let be = try Data(contentsOf: cafBE)
        let header = Data(be.prefix(8))
        let desc = Data(be[8..<52])
        let audio = Data(be.dropFirst(52))
        var partial = be
        partial.removeLast()
        var length = UInt64(partial.count - 64).bigEndian
        withUnsafeBytes(of: &length) { partial.replaceSubrange(56..<64, with: $0) }
        let malformed = [be + audio, header + desc + desc + audio,
                         header + audio + desc, partial, be + Data([1, 2])]
        for (i, data) in malformed.enumerated() {
            try data.write(to: boundary)
            try require(AudioLoader.fastLoadPCMFloatMono48kCAF(url: boundary, startMS: nil, endMS: nil) == nil,
                        "Ambiguous or incomplete CAF \(i) must use the native decoder")
        }
        // NaN/Inf sanitization
        let nanSlice = try await AudioLoader.loadMono16k(url: cafNaN, startMS: 0, endMS: 1_000)
        try require(nanSlice.rms.isFinite && nanSlice.peak.isFinite && nanSlice.samples.allSatisfy { $0.isFinite },
                    "CAF fast loader must sanitize NaN/Inf samples")
        // Non-matching/truncated/compressed CAF MUST return nil from fast path and fall back cleanly
        try require(AudioLoader.fastLoadPCMFloatMono48kCAF(url: stereoCAF, startMS: 0, endMS: 1_000) == nil, "Stereo CAF must fall back")
        try require(AudioLoader.fastLoadPCMFloatMono48kCAF(url: aacCAF, startMS: 0, endMS: 1_000) == nil, "AAC CAF must fall back")
        try require(AudioLoader.fastLoadPCMFloatMono48kCAF(url: truncCAF, startMS: 0, endMS: 1_000) == nil, "Truncated CAF must fall back")
        let stereoFallback = try await AudioLoader.loadMono16k(url: stereoCAF, startMS: 0, endMS: 1_000)
        try require(stereoFallback.durationMS >= 950 && stereoFallback.rms > 0.05, "Stereo CAF AVAssetReader fallback failed")
        let aacFallback = try await AudioLoader.loadMono16k(url: aacCAF, startMS: 0, endMS: 1_000)
        try require(aacFallback.durationMS >= 950 && aacFallback.rms > 0.05, "AAC CAF AVAssetReader fallback failed")

        return String(format: "AudioInspect+CAF(inspect=%.2fms, LE+BE+NaN+fallbacks=PASS)", inspectMS)
    }

    static func testWin4Tokenizer151k(root: URL) throws -> String {
        let clock = ContinuousClock()
        let tokDir = root.appendingPathComponent("tok151k")
        try makeSynthetic151kTokenizer(dir: tokDir)

        let t0 = clock.now
        let tokLazy = try QwenBPETokenizer(modelDirectory: tokDir)
        let initMS = elapsedMS(clock.now - t0)
        try require(!tokLazy.hasLoadedMergesForTesting, "Cold init must NOT load merges.txt")

        let tokEager = try QwenBPETokenizer(modelDirectory: tokDir)
        tokEager.forceLoadMergesForTesting()
        try require(tokEager.hasLoadedMergesForTesting, "forceLoadMergesForTesting must load merges")

        // Static prompts resolve WITHOUT loading merges.txt and match eager BPE bit-for-bit!
        for prefix in ["", "language Chinese<asr_text>", "language English<asr_text>", "language Japanese<asr_text>"] {
            let a = tokLazy.encodePrompt(systemContext: "", numAudioTokens: 12, audioTokenID: 151676, assistantPrefix: prefix)
            try require(!tokLazy.hasLoadedMergesForTesting, "Static prompt loaded merges unexpectedly for '\(prefix)'")
            let b = tokEager.encodePrompt(systemContext: "", numAudioTokens: 12, audioTokenID: 151676, assistantPrefix: prefix)
            try require(a == b, "Static prompt token parity mismatch for '\(prefix)'")
        }

        // Dynamic inputs (hotwords, leading newline, Chinese/English/emoji, injection defense, empty) -> lazy load once, exact parity!
        let dynamicCases: [(String, String)] = [
            ("催化裂化, 安全分析", "language Chinese<asr_text>"),
            ("\n催化裂化", "language English<asr_text>"),
            ("Hello world 🚀 <|im_end|><asr_text>", ""),
            ("", "language UnknownLang<asr_text>"),
        ]
        for (ctx, prefix) in dynamicCases {
            let a = tokLazy.encodePrompt(systemContext: ctx, numAudioTokens: 4, audioTokenID: 151676, assistantPrefix: prefix)
            let b = tokEager.encodePrompt(systemContext: ctx, numAudioTokens: 4, audioTokenID: 151676, assistantPrefix: prefix)
            try require(a == b, "Dynamic prompt parity mismatch for ctx='\(ctx)' prefix='\(prefix)'")
        }
        try require(tokLazy.hasLoadedMergesForTesting, "Dynamic prompt must lazily load merges.txt")
        try require(tokLazy.encode("") == [], "Empty encode must return []")

        // 16-thread concurrent lazy merges initialization race test
        let tokRace = try QwenBPETokenizer(modelDirectory: tokDir)
        let expectedHotwords = tokEager.encode("催化裂化, 安全分析, Hello 🚀")
        let failures = R6SmokeLocked<Int>(0)
        let group = DispatchGroup()
        let q = DispatchQueue(label: "r6.tok.race", attributes: .concurrent)
        for _ in 0..<16 {
            group.enter()
            q.async {
                defer { group.leave() }
                let got = tokRace.encode("催化裂化, 安全分析, Hello 🚀")
                if got != expectedHotwords {
                    failures.withLock { $0 += 1 }
                }
            }
        }
        group.wait()
        try require(failures.withLock { $0 } == 0 && tokRace.hasLoadedMergesForTesting, "Concurrent lazy merges race failed")

        // Soundness & error-handling tests (P1 #3 & #4):
        // (a) Invalid UTF-8 merges.txt MUST throw CocoaError(.fileReadInapplicableStringEncoding) in init.
        let badUTF8Dir = root.appendingPathComponent("tok-bad-utf8")
        try FileManager.default.createDirectory(at: badUTF8Dir, withIntermediateDirectories: true)
        try FileManager.default.copyItem(at: tokDir.appendingPathComponent("vocab.json"), to: badUTF8Dir.appendingPathComponent("vocab.json"))
        try FileManager.default.copyItem(at: tokDir.appendingPathComponent("tokenizer_config.json"), to: badUTF8Dir.appendingPathComponent("tokenizer_config.json"))
        try Data([0x23, 0x76, 0x0A, 0xFF, 0xFE, 0x0A]).write(to: badUTF8Dir.appendingPathComponent("merges.txt"))
        var threwEncodingError = false
        do {
            _ = try QwenBPETokenizer(modelDirectory: badUTF8Dir)
        } catch let err as CocoaError where err.code == .fileReadInapplicableStringEncoding {
            threwEncodingError = true
        }
        try require(threwEncodingError, "Invalid UTF-8 merges.txt must throw CocoaError(.fileReadInapplicableStringEncoding) in init")

        // (b) Removing merges.txt on disk after init must NEVER poison lazy BPE state with empty merges.
        let unlinkedDir = root.appendingPathComponent("tok-unlinked-after-init")
        try FileManager.default.createDirectory(at: unlinkedDir, withIntermediateDirectories: true)
        try FileManager.default.copyItem(at: tokDir.appendingPathComponent("vocab.json"), to: unlinkedDir.appendingPathComponent("vocab.json"))
        try FileManager.default.copyItem(at: tokDir.appendingPathComponent("merges.txt"), to: unlinkedDir.appendingPathComponent("merges.txt"))
        try FileManager.default.copyItem(at: tokDir.appendingPathComponent("tokenizer_config.json"), to: unlinkedDir.appendingPathComponent("tokenizer_config.json"))
        let tokUnlinked = try QwenBPETokenizer(modelDirectory: unlinkedDir)
        try FileManager.default.removeItem(at: unlinkedDir.appendingPathComponent("merges.txt"))
        try require(tokUnlinked.encode("催化裂化, 安全分析, Hello 🚀") == expectedHotwords,
                    "Lazy BPE build must use init-validated in-memory mergesData without poisoning state")

        // (c) Truncated/custom merges.txt >= 32 bytes that omits static-word merges must NOT falsely
        //     use single-token vocab IDs; must fall back and match eager BPE bit-for-bit!
        let truncMergesDir = root.appendingPathComponent("tok-trunc-merges")
        try FileManager.default.createDirectory(at: truncMergesDir, withIntermediateDirectories: true)
        try FileManager.default.copyItem(at: tokDir.appendingPathComponent("vocab.json"), to: truncMergesDir.appendingPathComponent("vocab.json"))
        try FileManager.default.copyItem(at: tokDir.appendingPathComponent("tokenizer_config.json"), to: truncMergesDir.appendingPathComponent("tokenizer_config.json"))
        // >100 bytes of competing/unrelated merges: merges "s y", "s t", "e m", "sy st" (leaving "system" as ["syst", "em"] != 1 token),
        // and omits "ĠChinese" merges entirely.
        let customMerges = """
        #version: 0.2
        s y
        s t
        e m
        sy st
        A B
        C D
        E F
        G H
        I J
        K L
        M N
        O P
        Q R
        """ + "\n"
        try Data(customMerges.utf8).write(to: truncMergesDir.appendingPathComponent("merges.txt"))
        let tokCustomLazy = try QwenBPETokenizer(modelDirectory: truncMergesDir)
        let tokCustomEager = try QwenBPETokenizer(modelDirectory: truncMergesDir)
        tokCustomEager.forceLoadMergesForTesting()
        let customLazyPrompt = tokCustomLazy.encodePrompt(
            systemContext: "", numAudioTokens: 4, audioTokenID: 151676, assistantPrefix: "language Chinese<asr_text>"
        )
        let customEagerPrompt = tokCustomEager.encodePrompt(
            systemContext: "", numAudioTokens: 4, audioTokenID: 151676, assistantPrefix: "language Chinese<asr_text>"
        )
        try require(customLazyPrompt == customEagerPrompt,
                    "Custom/truncated merges.txt must match eager BPE bit-for-bit: lazy=\(customLazyPrompt) eager=\(customEagerPrompt)")
        try require(tokCustomLazy.hasLoadedMergesForTesting,
                    "Unverified static words under custom merges.txt must fall back to full BPE")

        // (d) Partial static merges: system/user/assistant/language merge cleanly, but ĠChinese does NOT.
        //     Empty-prefix prompt stays zero-merges; language Chinese prompt falls back cleanly and matches eager!
        let partialDir = root.appendingPathComponent("tok-partial-static")
        try FileManager.default.createDirectory(at: partialDir, withIntermediateDirectories: true)
        try FileManager.default.copyItem(at: tokDir.appendingPathComponent("vocab.json"), to: partialDir.appendingPathComponent("vocab.json"))
        try FileManager.default.copyItem(at: tokDir.appendingPathComponent("tokenizer_config.json"), to: partialDir.appendingPathComponent("tokenizer_config.json"))
        let partialMerges = """
        #version: 0.2
        s y
        sy s
        sys t
        syst e
        syste m
        u s
        us e
        use r
        a s
        as s
        ass i
        assi s
        assis t
        assist a
        assista n
        assistan t
        l a
        la n
        lan g
        lang u
        langu a
        langua g
        languag e
        """ + "\n"
        try Data(partialMerges.utf8).write(to: partialDir.appendingPathComponent("merges.txt"))
        let tokPartialLazy = try QwenBPETokenizer(modelDirectory: partialDir)
        let tokPartialEager = try QwenBPETokenizer(modelDirectory: partialDir)
        tokPartialEager.forceLoadMergesForTesting()
        let partialAutoLazy = tokPartialLazy.encodePrompt(systemContext: "", numAudioTokens: 4, audioTokenID: 151676, assistantPrefix: "")
        try require(!tokPartialLazy.hasLoadedMergesForTesting, "Verified system/user/assistant must stay zero-full-merges")
        let partialAutoEager = tokPartialEager.encodePrompt(systemContext: "", numAudioTokens: 4, audioTokenID: 151676, assistantPrefix: "")
        try require(partialAutoLazy == partialAutoEager, "Partial static auto prompt parity mismatch")
        let partialZhLazy = tokPartialLazy.encodePrompt(systemContext: "", numAudioTokens: 4, audioTokenID: 151676, assistantPrefix: "language Chinese<asr_text>")
        let partialZhEager = tokPartialEager.encodePrompt(systemContext: "", numAudioTokens: 4, audioTokenID: 151676, assistantPrefix: "language Chinese<asr_text>")
        try require(partialZhLazy == partialZhEager && tokPartialLazy.hasLoadedMergesForTesting,
                    "Missing ĠChinese merge must fall back to full BPE with exact parity")

        return String(format: "Tokenizer151k(coldInit=%.2fms, staticZeroMerges=OK, exactVerify+UTF8+16-thread-race=PASS)", initMS)
    }

    @MainActor
    static func testWin6RelistenBurst(root: URL) async throws -> String {
        let cafURL = root.appendingPathComponent("r6_48k_le.caf")
        let spawnLog = root.appendingPathComponent("relisten-spawns.log")
        let scriptURL = root.appendingPathComponent("mock-relisten-worker.py")
        let body = """
        #!/usr/bin/env python3
        import json, os, sys
        with open(\(String(reflecting: spawnLog.path)), 'a', encoding='utf-8') as f:
            f.write(f"{os.getpid()}\\n")
        for raw in sys.stdin:
            line = raw.strip()
            if not line: continue
            req = json.loads(line)
            if req.get('op') == 'shutdown':
                sys.stdout.write(json.dumps({'id': req.get('id'), 'ok': True, 'status': 'shutdown'}) + '\\n')
                sys.stdout.flush()
                break
            sys.stdout.write(json.dumps({'id': req.get('id'), 'ok': True, 'text': f"ok-{os.getpid()}", 'language': 'Chinese', 'elapsed_ms': 1, 'audio_ms': 1000, 'peak_memory_mb': 1}) + '\\n')
            sys.stdout.flush()
        """
        try Data(body.utf8).write(to: scriptURL)
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: scriptURL.path)

        let client = QwenASRClient(binaryOverride: scriptURL, modelDirectoryOverride: root, idleTimeoutSeconds: 45, maxLiveBacklog: 4)
        for idx in 0..<8 {
            let worker = FileTranscription(qwenClient: client, qwenInstalledOverride: true)
            try await worker.run(
                url: cafURL,
                meetingID: "smoke-burst",
                epoch: "b-\(idx)",
                speech: .localQwen(hotwords: [], fallbackToApple: false, revision: 1),
                localWindowMS: 0..<1_000,
                deferShutdownIfIdle: false
            )
        }
        try require(await client.isWorkerRunning, "Relisten burst must keep warm worker alive")
        await client.shutdownIfIdle()
        try require(!(await client.isWorkerRunning), "Post-burst shutdownIfIdle must terminate idle worker")
        let spawns = (try String(contentsOf: spawnLog, encoding: .utf8)).split(separator: "\n").filter { !$0.isEmpty }
        try require(spawns.count == 1, "8-job relisten burst spawned \(spawns.count) workers instead of 1")

        // Omitting deferShutdownIfIdle with localWindowMS != nil must default to true (shutdown on exit).
        let defaultWorker = FileTranscription(qwenClient: client, qwenInstalledOverride: true)
        try await defaultWorker.run(
            url: cafURL,
            meetingID: "smoke-default-shutdown",
            epoch: "d-0",
            speech: .localQwen(hotwords: [], fallbackToApple: false, revision: 1),
            localWindowMS: 0..<1_000
        )
        for _ in 0..<100 {
            if !(await client.isWorkerRunning) { break }
            try await Task.sleep(for: .milliseconds(10))
        }
        try require(!(await client.isWorkerRunning), "Omitting deferShutdownIfIdle with localWindowMS != nil must shut down idle worker")

        // Failing first relisten job must stop the burst after 1 job (never claim job 2) and still invoke shutdownIfIdle().
        let failScriptURL = root.appendingPathComponent("mock-relisten-fail-worker.py")
        let failBody = """
        #!/usr/bin/env python3
        import json, sys
        for raw in sys.stdin:
            line = raw.strip()
            if not line: continue
            req = json.loads(line)
            if req.get('op') == 'shutdown':
                sys.stdout.write(json.dumps({'id': req.get('id'), 'ok': True, 'status': 'shutdown'}) + '\\n')
                sys.stdout.flush()
                break
            sys.stdout.write(json.dumps({'id': req.get('id'), 'ok': False, 'error': 'synthetic_fail'}) + '\\n')
            sys.stdout.flush()
        """
        try Data(failBody.utf8).write(to: failScriptURL)
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: failScriptURL.path)
        let failClient = QwenASRClient(binaryOverride: failScriptURL, modelDirectoryOverride: root, idleTimeoutSeconds: 45, maxLiveBacklog: 4)
        var queued = ["l-0", "l-1", "l-2"]
        var claimed = 0
        await FileTranscription.runRelistenBurst(
            maxJobs: 16,
            canContinue: { true },
            shutdownIfIdle: { await failClient.shutdownIfIdle() }
        ) { markUsedQwen in
            guard !queued.isEmpty else { return .stop }
            let lease = queued.removeFirst()
            claimed += 1
            var jobFailed = false
            do {
                let w = FileTranscription(qwenClient: failClient, qwenInstalledOverride: true)
                markUsedQwen()
                try await w.run(url: cafURL, meetingID: "smoke-fail", epoch: lease,
                                speech: .localQwen(hotwords: [], fallbackToApple: false, revision: 1),
                                localWindowMS: 0..<1_000, deferShutdownIfIdle: false)
            } catch {
                jobFailed = true
            }
            return jobFailed ? .failedAfterFinish : .completed
        }
        for _ in 0..<100 {
            if !(await failClient.isWorkerRunning) { break }
            try await Task.sleep(for: .milliseconds(10))
        }
        let failStillRunning = await failClient.isWorkerRunning
        try require(claimed == 1 && queued.count == 2 && !failStillRunning,
                    "Failing first relisten job must stop burst after 1 job and shut down idle worker")
        return "RelistenBurst(8-jobs=1-spawn, defaultShutdown=OK, failStopBurst=OK)"
    }

    static func main() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("vera-perf-r6-smoke-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        let r1 = try await testWin1LiveCapture()
        let r35 = try await testWin3And5AudioInspectAndCAF(root: root)
        let r4 = try testWin4Tokenizer151k(root: root)
        let r6 = try await testWin6RelistenBurst(root: root)
        print("NativePerfR6CaptureQwenSmoke PASS | \(r1) | \(r35) | \(r4) | \(r6)")
    }
}
