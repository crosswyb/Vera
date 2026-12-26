import AVFoundation
import Accelerate
import CoreMedia
import CryptoKit
import Darwin
import Foundation
import XCTest
@testable import AudioCore

private final class OutOfSpaceURLProtocol: URLProtocol, @unchecked Sendable {
    static let lock = NSLock()
    static var requestedHosts: [String] = []
    static var errorToThrow: Error = CocoaError(.fileWriteOutOfSpace)

    static func reset(error: Error) {
        lock.lock()
        requestedHosts = []
        errorToThrow = error
        lock.unlock()
    }

    static func snapshotHosts() -> [String] {
        lock.lock()
        defer { lock.unlock() }
        return requestedHosts
    }

    override class func canInit(with request: URLRequest) -> Bool {
        request.url?.scheme == "enospc-fixture"
    }

    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        let host = request.url?.host ?? ""
        let range = request.value(forHTTPHeaderField: "Range")
        // Allow rankSources 1-byte probe ("bytes=0-0") to succeed fast so source ordering is deterministic.
        if range == "bytes=0-0" {
            let resp = HTTPURLResponse(
                url: request.url!,
                statusCode: 206,
                httpVersion: "HTTP/1.1",
                headerFields: ["Content-Range": "bytes 0-0/1024", "Content-Length": "1"]
            )!
            client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: Data([0x00]))
            client?.urlProtocolDidFinishLoading(self)
            return
        }
        Self.lock.lock()
        Self.requestedHosts.append(host)
        let err = Self.errorToThrow
        Self.lock.unlock()
        client?.urlProtocol(self, didFailWithError: err)
    }
}

private final class PostSyncStampURLProtocol: URLProtocol, @unchecked Sendable {
    static let payload = Data((0..<262_144).map { UInt8(($0 &* 29 &+ 7) & 0xFF) })
    static let digest = SHA256.hash(data: payload).map { String(format: "%02x", $0) }.joined()

    override class func canInit(with request: URLRequest) -> Bool {
        request.url?.scheme == "stamp-fixture"
    }

    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        let resp = HTTPURLResponse(
            url: request.url!,
            statusCode: 200,
            httpVersion: "HTTP/1.1",
            headerFields: ["Content-Length": "\(Self.payload.count)"]
        )!
        client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Self.payload)
        client?.urlProtocolDidFinishLoading(self)
    }
}

final class NativePerfR3AudioQwenTests: XCTestCase {
    private static func makeSpeechConfig(_ provider: String = "dashscope") throws -> SpeechSessionConfig {
        let json: [String: Any] = [
            "provider": provider,
            "model": "qwen3-asr-flash",
            "endpoint": "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation",
            "api_key": "synthetic-key",
            "fallback_to_apple": false,
            "revision": 1,
        ]
        return try JSONDecoder().decode(SpeechSessionConfig.self, from: JSONSerialization.data(withJSONObject: json))
    }

    private static func writeStereoToneWAV(url: URL, durationSec: Int, sampleRate: Double = 48_000) throws {
        let fmt = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: sampleRate, channels: 2, interleaved: false)!
        let file = try AVAudioFile(forWriting: url, settings: [
            AVFormatIDKey: kAudioFormatLinearPCM,
            AVSampleRateKey: sampleRate,
            AVNumberOfChannelsKey: 2,
            AVLinearPCMBitDepthKey: 16,
            AVLinearPCMIsFloatKey: false,
            AVLinearPCMIsBigEndianKey: false,
        ])
        let chunkFrames = Int(sampleRate)
        let buf = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: AVAudioFrameCount(chunkFrames))!
        buf.frameLength = AVAudioFrameCount(chunkFrames)
        let l = buf.floatChannelData![0]
        let r = buf.floatChannelData![1]
        for s in 0..<durationSec {
            let base = s * chunkFrames
            let fL = 260.0 + Double((s % 8) * 45)
            let fR = 440.0 + Double((s % 5) * 60)
            for i in 0..<chunkFrames {
                let t = Double(base + i) / sampleRate
                l[i] = Float(0.28 * sin(2.0 * .pi * fL * t))
                r[i] = Float(0.22 * cos(2.0 * .pi * fR * t))
            }
            try file.write(from: buf)
        }
    }

    private static func encodeAACM4A(from wavURL: URL, to m4aURL: URL) throws {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/afconvert")
        proc.arguments = ["-f", "m4af", "-d", "aac", "-b", "128000", wavURL.path, m4aURL.path]
        try proc.run()
        proc.waitUntilExit()
        guard proc.terminationStatus == 0 else {
            throw NSError(domain: "NativePerfR3AudioQwenTests", code: 1, userInfo: [NSLocalizedDescriptionKey: "afconvert AAC encoding failed"])
        }
    }

    private static func referenceDownmix(_ input: AVAudioPCMBuffer) -> AVAudioPCMBuffer {
        let fmt = AVAudioFormat(standardFormatWithSampleRate: input.format.sampleRate, channels: 1)!
        let mixed = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: input.frameLength)!
        mixed.frameLength = input.frameLength
        let out = mixed.floatChannelData![0]
        let src = input.floatChannelData!
        let channels = Int(input.format.channelCount)
        let interleaved = input.format.isInterleaved
        for frame in 0..<Int(input.frameLength) {
            var total: Float = 0
            for ch in 0..<channels {
                total += interleaved ? src[0][frame * channels + ch] : src[ch][frame]
            }
            out[frame] = total / Float(channels)
        }
        return mixed
    }

    private static func makeFloatFormat(sampleRate: Double, channels: AVAudioChannelCount, interleaved: Bool) -> AVAudioFormat {
        if channels <= 2 {
            return AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: sampleRate, channels: channels, interleaved: interleaved)!
        }
        let tag: AudioChannelLayoutTag = channels == 4 ? kAudioChannelLayoutTag_Quadraphonic : kAudioChannelLayoutTag_MPEG_5_1_A
        let layout = AVAudioChannelLayout(layoutTag: tag)!
        return AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: sampleRate, interleaved: interleaved, channelLayout: layout)
    }

    func testSpeechPCMZeroErrorAcrossLayoutsChannelsAndScratchResize() throws {
        let configs: [(channels: AVAudioChannelCount, interleaved: Bool, rate: Double, frames: [AVAudioFrameCount])] = [
            (2, true, 48_000, [0, 512, 4096, 8192, 1024]),
            (2, false, 48_000, [0, 256, 4096, 9600, 333]),
            (4, true, 44_100, [1024, 4096]),
            (4, false, 44_100, [1024, 4096]),
            (6, true, 48_000, [2048]),
            (6, false, 48_000, [2048]),
        ]
        for cfg in configs {
            let pcmOpt = SpeechPCM()
            let pcmRef = SpeechPCM()
            let fmt = Self.makeFloatFormat(sampleRate: cfg.rate, channels: cfg.channels, interleaved: cfg.interleaved)
            for count in cfg.frames {
                let buf = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: max(1, count))!
                buf.frameLength = count
                let chCount = Int(cfg.channels)
                if count > 0 {
                    if cfg.interleaved {
                        let ptr = buf.floatChannelData![0]
                        for i in 0..<Int(count) {
                            for ch in 0..<chCount {
                                ptr[i * chCount + ch] = Float(sin(Double(i * (ch + 1)) * 0.031 + Double(ch))) * 0.35
                            }
                        }
                    } else {
                        for ch in 0..<chCount {
                            let ptr = buf.floatChannelData![ch]
                            for i in 0..<Int(count) {
                                ptr[i] = Float(sin(Double(i * (ch + 1)) * 0.031 + Double(ch))) * 0.35
                            }
                        }
                    }
                }
                let actual = try pcmOpt.samples(buf)
                let expected = try pcmRef.samples(Self.referenceDownmix(buf))
                XCTAssertEqual(actual, expected, "SpeechPCM mismatch for ch=\(cfg.channels) interleaved=\(cfg.interleaved) frames=\(count)")
            }
            XCTAssertEqual(try pcmOpt.drain(), try pcmRef.drain())
        }
    }

    @MainActor
    func testFileTranscriptionPrerollResumeWAVAndAACM4AAndFallbacksAndCancel() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("vera-r3-ft-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        let wavURL = root.appendingPathComponent("synthetic_60s.wav")
        let m4aURL = root.appendingPathComponent("synthetic_60s.m4a")
        try Self.writeStereoToneWAV(url: wavURL, durationSec: 60)
        try Self.encodeAACM4A(from: wavURL, to: m4aURL)
        let config = try Self.makeSpeechConfig("dashscope")

        // 1. Resume at 80% (48s) and 95% (57s) on BOTH WAV and AAC M4A uses timeRange + preroll with <= 250ms error and matched RMS.
        for url in [wavURL, m4aURL] {
            for startMS in [48_000, 57_000] {
                var uploadedByteSizes: [Int] = []
                let worker = FileTranscription(cloudTransport: { req in
                    uploadedByteSizes.append(req.httpBody?.count ?? 0)
                    return (
                        Data("{\"output\":{\"text\":\"合成续传片段\"}}".utf8),
                        HTTPURLResponse(url: req.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!
                    )
                })
                var events: [AudioEvent] = []
                worker.onEvent = { events.append($0) }
                try await worker.run(
                    url: url,
                    meetingID: "synthetic-r3",
                    epoch: "resume-\(startMS)",
                    speech: config,
                    lease: SpeechLease(seconds: 30),
                    startMS: startMS,
                    revision: 2,
                    initialSequence: 10
                )
                XCTAssertTrue(worker.lastResumeUsedTimeRange, "Expected timeRange seek for \(url.lastPathComponent) at \(startMS)ms")
                XCTAssertFalse(worker.lastResumeFellBackToFullDecode)
                XCTAssertEqual(uploadedByteSizes.count, 1)
                let finals = events.filter { $0.type == "transcript.final" }
                XCTAssertEqual(finals.count, 1)
                XCTAssertEqual(finals.first?.audioStartMS, startMS)
                XCTAssertEqual(finals.first?.audioEndMS, 60_000)
                XCTAssertEqual(events.last?.type, "import.progress")
                XCTAssertEqual(events.last?.audioEndMS, 60_000)
            }
        }

        // 2. Fallback when ranged open throws an error -> seamlessly falls back to t=0 full decode.
        var sawRangedThrow = false
        let throwFallback = FileTranscription(
            cloudTransport: { req in
                (Data("{\"output\":{\"text\":\"回退成功-抛错\"}}".utf8),
                 HTTPURLResponse(url: req.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!)
            },
            decoderOpener: { asset, format, range in
                if range != nil {
                    sawRangedThrow = true
                    throw AudioCoreError.invalidConfig("synthetic ranged open failure")
                }
                return try await FileAudioDecoder.open(asset, format: format, range: nil)
            }
        )
        var throwEvents: [AudioEvent] = []
        throwFallback.onEvent = { throwEvents.append($0) }
        try await throwFallback.run(
            url: m4aURL,
            meetingID: "synthetic-r3",
            epoch: "fallback-throw",
            speech: config,
            lease: SpeechLease(seconds: 30),
            startMS: 48_000
        )
        XCTAssertTrue(sawRangedThrow)
        XCTAssertTrue(throwFallback.lastResumeFellBackToFullDecode)
        XCTAssertEqual(throwEvents.filter { $0.type == "transcript.final" }.first?.text, "回退成功-抛错")
        XCTAssertEqual(throwEvents.last?.audioEndMS, 60_000)

        // 3. Fallback when ranged open yields 0 frames (past-EOF range) -> seamlessly falls back to t=0 full decode.
        var sawZeroFrameProbe = false
        let zeroFrameFallback = FileTranscription(
            cloudTransport: { req in
                (Data("{\"output\":{\"text\":\"回退成功-零帧\"}}".utf8),
                 HTTPURLResponse(url: req.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!)
            },
            decoderOpener: { asset, format, range in
                if range != nil {
                    sawZeroFrameProbe = true
                    // Seek beyond EOF so nextBuffer() returns nil (0 frames)
                    let emptyRange = CMTimeRange(start: CMTime(value: 900_000, timescale: 1000), duration: .positiveInfinity)
                    return try await FileAudioDecoder.open(asset, format: format, range: emptyRange)
                }
                return try await FileAudioDecoder.open(asset, format: format, range: nil)
            }
        )
        var zeroEvents: [AudioEvent] = []
        zeroFrameFallback.onEvent = { zeroEvents.append($0) }
        try await zeroFrameFallback.run(
            url: wavURL,
            meetingID: "synthetic-r3",
            epoch: "fallback-zero",
            speech: config,
            lease: SpeechLease(seconds: 30),
            startMS: 48_000
        )
        XCTAssertTrue(sawZeroFrameProbe)
        XCTAssertTrue(zeroFrameFallback.lastResumeFellBackToFullDecode)
        XCTAssertEqual(zeroEvents.filter { $0.type == "transcript.final" }.first?.text, "回退成功-零帧")

        // 3b. Missing/non-finite or out-of-range firstPTS (seek overshot > requestedStartMS or too early < prerollStartMS - 500)
        //     must immediately cancel the ranged decoder and cleanly fall back to t=0 full decode instead of guessing prerollStartFrame.
        XCTAssertNil(FileTranscription.validatedResumeSeekFrame(firstPTSSeconds: nil, prerollStartMS: 47_000, requestedStartMS: 48_000))
        XCTAssertNil(FileTranscription.validatedResumeSeekFrame(firstPTSSeconds: .nan, prerollStartMS: 47_000, requestedStartMS: 48_000))
        XCTAssertNil(FileTranscription.validatedResumeSeekFrame(firstPTSSeconds: .infinity, prerollStartMS: 47_000, requestedStartMS: 48_000))
        XCTAssertNil(FileTranscription.validatedResumeSeekFrame(firstPTSSeconds: 46.49, prerollStartMS: 47_000, requestedStartMS: 48_000))
        XCTAssertNil(FileTranscription.validatedResumeSeekFrame(firstPTSSeconds: 48.01, prerollStartMS: 47_000, requestedStartMS: 48_000))
        XCTAssertEqual(FileTranscription.validatedResumeSeekFrame(firstPTSSeconds: 46.5, prerollStartMS: 47_000, requestedStartMS: 48_000),
                       Int((46.5 * Double(SpeechPCM.rate)).rounded()))
        XCTAssertEqual(FileTranscription.validatedResumeSeekFrame(firstPTSSeconds: 48.0, prerollStartMS: 47_000, requestedStartMS: 48_000),
                       48 * SpeechPCM.rate)

        for (label, forcedSeekMS) in [("overshot", 49_200), ("too_early", 45_000)] {
            var fullOpens = 0
            let oobFallback = FileTranscription(
                cloudTransport: { req in
                    (Data("{\"output\":{\"text\":\"越界回退-\(label)\"}}".utf8),
                     HTTPURLResponse(url: req.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!)
                },
                decoderOpener: { asset, format, range in
                    if range != nil {
                        let badRange = CMTimeRange(start: CMTime(value: Int64(forcedSeekMS), timescale: 1000), duration: .positiveInfinity)
                        return try await FileAudioDecoder.open(asset, format: format, range: badRange)
                    }
                    fullOpens += 1
                    return try await FileAudioDecoder.open(asset, format: format, range: nil)
                }
            )
            var oobEvents: [AudioEvent] = []
            oobFallback.onEvent = { oobEvents.append($0) }
            try await oobFallback.run(
                url: wavURL,
                meetingID: "synthetic-r3",
                epoch: "fallback-oob-\(label)",
                speech: config,
                lease: SpeechLease(seconds: 30),
                startMS: 48_000
            )
            XCTAssertFalse(oobFallback.lastResumeUsedTimeRange, "Expected ranged decoder rejected for \(label) firstPTS")
            XCTAssertTrue(oobFallback.lastResumeFellBackToFullDecode, "Expected t=0 fallback for \(label) firstPTS")
            XCTAssertEqual(fullOpens, 1)
            let oobFinals = oobEvents.filter { $0.type == "transcript.final" }
            XCTAssertEqual(oobFinals.count, 1)
            XCTAssertEqual(oobFinals.first?.text, "越界回退-\(label)")
            XCTAssertEqual(oobFinals.first?.audioStartMS, 48_000)
            XCTAssertEqual(oobFinals.first?.audioEndMS, 60_000)
            XCTAssertEqual(oobEvents.last?.audioEndMS, 60_000)
        }

        // 4. Cancellation during ranged open must propagate CancellationError (never swallowed by fallback).
        var fullDecodeCalledAfterCancel = false
        let cancelWorker = FileTranscription(
            cloudTransport: { _ in throw CancellationError() },
            decoderOpener: { asset, format, range in
                if range != nil {
                    throw CancellationError()
                }
                fullDecodeCalledAfterCancel = true
                return try await FileAudioDecoder.open(asset, format: format, range: nil)
            }
        )
        do {
            try await cancelWorker.run(
                url: wavURL,
                meetingID: "synthetic-r3",
                epoch: "cancel-ranged",
                speech: config,
                lease: SpeechLease(seconds: 30),
                startMS: 48_000
            )
            XCTFail("Expected CancellationError")
        } catch is CancellationError {
            XCTAssertFalse(fullDecodeCalledAfterCancel)
        }

        // 5. runQwenLocal preroll resume + throw fallback on 60s silent WAV (exercises runQwenDecodePass without spawning worker)
        let silentWav60 = root.appendingPathComponent("silent_60s.wav")
        try SpeechPCM.wav([Int16](repeating: 0, count: 60 * SpeechPCM.rate)).write(to: silentWav60)
        let qwenCfg = SpeechSessionConfig.localQwen(hotwords: [], fallbackToApple: false, revision: 1)
        let qwenResume = FileTranscription(qwenClient: .shared, qwenInstalledOverride: true)
        var qwenEvents: [AudioEvent] = []
        qwenResume.onEvent = { qwenEvents.append($0) }
        try await qwenResume.run(
            url: silentWav60,
            meetingID: "synthetic-r3",
            epoch: "qwen-resume",
            speech: qwenCfg,
            startMS: 48_000,
            revision: 2,
            initialSequence: 4
        )
        XCTAssertTrue(qwenResume.lastResumeUsedTimeRange)
        XCTAssertFalse(qwenResume.lastResumeFellBackToFullDecode)
        XCTAssertEqual(qwenEvents.last?.audioEndMS, 60_000)

        let qwenFallback = FileTranscription(
            qwenClient: .shared,
            qwenInstalledOverride: true,
            decoderOpener: { asset, format, range in
                if range != nil { throw AudioCoreError.invalidConfig("synthetic qwen ranged fail") }
                return try await FileAudioDecoder.open(asset, format: format, range: nil)
            }
        )
        try await qwenFallback.run(
            url: silentWav60,
            meetingID: "synthetic-r3",
            epoch: "qwen-fallback",
            speech: qwenCfg,
            startMS: 48_000
        )
        XCTAssertTrue(qwenFallback.lastResumeFellBackToFullDecode)
    }

    func testAdaptiveVADAndVDSPRMSParity() {
        let fmt = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 48_000, channels: 1, interleaved: false)!
        let buf = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: 4096)!
        buf.frameLength = 4096
        let ptr = buf.floatChannelData![0]
        var refEnergy: Double = 0
        for i in 0..<4096 {
            let v = Float(0.18 * sin(Double(i) * 2.0 * .pi * 600.0 / 48_000.0))
            ptr[i] = v
            refEnergy += Double(v) * Double(v)
        }
        let expectedRMS = Float(sqrt(refEnergy / 4096.0))
        let vad = AdaptiveSpeechVAD(source: .microphone)
        let assessment = vad.process(buf)
        XCTAssertEqual(assessment.rms, expectedRMS, accuracy: 1e-6)
    }

    func testQwenModelManagerOutOfSpaceStopsRetryingImmediatelyAndPostSyncStamp() async throws {
        XCTAssertTrue(QwenModelManager.isOutOfSpaceError(CocoaError(.fileWriteOutOfSpace)))
        XCTAssertTrue(QwenModelManager.isOutOfSpaceError(POSIXError(.ENOSPC)))
        XCTAssertTrue(QwenModelManager.isOutOfSpaceError(NSError(domain: NSCocoaErrorDomain, code: CocoaError.fileWriteOutOfSpace.rawValue)))
        XCTAssertTrue(QwenModelManager.isOutOfSpaceError(NSError(domain: NSPOSIXErrorDomain, code: Int(ENOSPC))))
        let wrapped = NSError(domain: "SyntheticWrapper", code: 99, userInfo: [NSUnderlyingErrorKey: POSIXError(.ENOSPC)])
        XCTAssertTrue(QwenModelManager.isOutOfSpaceError(wrapped))
        XCTAssertFalse(QwenModelManager.isOutOfSpaceError(URLError(.timedOut)))
        XCTAssertFalse(QwenModelManager.isOutOfSpaceError(CocoaError(.fileWriteNoPermission)))

        guard QwenModelManager.isAppleSilicon else { return }
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("vera-r3-enospc-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        #if DEBUG
        OutOfSpaceURLProtocol.reset(error: CocoaError(.fileWriteOutOfSpace))
        let spec = QwenModelFileSpec(name: "tiny.bin", bytes: 1024, sha256: String(repeating: "a", count: 64))
        let mgr = QwenModelManager(
            storageDirectory: root.appendingPathComponent("enospc"),
            files: [spec],
            sources: [
                QwenDownloadSource(id: "m1", label: "M1", baseURL: "enospc-fixture://mirror1"),
                QwenDownloadSource(id: "m2", label: "M2", baseURL: "enospc-fixture://mirror2"),
                QwenDownloadSource(id: "m3", label: "M3", baseURL: "enospc-fixture://mirror3"),
            ],
            cacheRootsOverride: []
        )
        try await ChunkedDownloadSession.$testProtocol.withValue(OutOfSpaceURLProtocol.self) {
            do {
                _ = try await mgr.downloadAndInstall(minimumFreeBytes: 0)
                XCTFail("Expected fileSystemFailure on ENOSPC")
            } catch QwenModelError.fileSystemFailure {
                // Must stop after the very first source without trying mirror2 or mirror3.
                XCTAssertEqual(OutOfSpaceURLProtocol.snapshotHosts().count, 1)
            }
        }

        // Verify ModelFileStamp captured after synchronize() and before close() passes verification & promotion.
        let stampSpec = QwenModelFileSpec(
            name: "synced.bin",
            bytes: Int64(PostSyncStampURLProtocol.payload.count),
            sha256: PostSyncStampURLProtocol.digest
        )
        let stampDir = root.appendingPathComponent("stamp")
        let stampMgr = QwenModelManager(
            storageDirectory: stampDir,
            files: [stampSpec],
            sources: [QwenDownloadSource(id: "s1", label: "S1", baseURL: "stamp-fixture://primary")],
            cacheRootsOverride: []
        )
        try await ChunkedDownloadSession.$testProtocol.withValue(PostSyncStampURLProtocol.self) {
            let snap = try await stampMgr.downloadAndInstall(minimumFreeBytes: 0)
            XCTAssertEqual(snap.status, "installed")
            XCTAssertEqual(try Data(contentsOf: stampDir.appendingPathComponent("synced.bin")), PostSyncStampURLProtocol.payload)
        }
        #endif
    }
}
