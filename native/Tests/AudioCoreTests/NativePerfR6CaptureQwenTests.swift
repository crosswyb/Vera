import AVFoundation
import CoreMedia
import Darwin
import Foundation
import os
import XCTest
@testable import AudioCore

@MainActor
private final class R6StubDashScopeSocket: DashScopeSocket {
    var response: HTTPURLResponse?
    private(set) var taskID: String?
    private(set) var pcmBytesReceived = 0
    private(set) var binaryMessagesReceived = 0
    private var inbox: [URLSessionWebSocketTask.Message] = []
    private var waiter: CheckedContinuation<URLSessionWebSocketTask.Message, Error>?
    private var closed = false

    func send(_ message: URLSessionWebSocketTask.Message) async throws {
        switch message {
        case .string(let json):
            if let data = json.data(using: .utf8),
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let header = obj["header"] as? [String: Any],
               (header["action"] as? String) == "run-task",
               let id = header["task_id"] as? String {
                taskID = id
            }
        case .data(let bytes):
            pcmBytesReceived += bytes.count
            binaryMessagesReceived += 1
        @unknown default:
            break
        }
    }

    func deliverTaskStarted() throws {
        guard let id = taskID else { return }
        let payload = try JSONSerialization.data(withJSONObject: [
            "header": ["task_id": id, "event": "task-started"],
        ])
        let msg = URLSessionWebSocketTask.Message.data(payload)
        if let activeWaiter = waiter {
            waiter = nil
            activeWaiter.resume(returning: msg)
        } else {
            inbox.append(msg)
        }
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

final class NativePerfR6CaptureQwenTests: XCTestCase {
    private static func makePCMBuffer(sampleRate: Double = 48_000, frames: Int = 512, amplitude: Float = 0.05) -> AVAudioPCMBuffer {
        let format = AVAudioFormat(standardFormatWithSampleRate: sampleRate, channels: 1)!
        let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(frames))!
        buffer.frameLength = AVAudioFrameCount(frames)
        if let ch = buffer.floatChannelData {
            for i in 0..<frames {
                ch[0][i] = amplitude * sinf(Float(i) * 0.05)
            }
        }
        return buffer
    }

    private static func writePCMCAF(url: URL, sampleRate: Double = 48_000, durationSeconds: Int) throws {
        let format = AVAudioFormat(standardFormatWithSampleRate: sampleRate, channels: 1)!
        let file = try AVAudioFile(
            forWriting: url,
            settings: format.settings,
            commonFormat: format.commonFormat,
            interleaved: format.isInterleaved
        )
        let chunkFrames = Int(sampleRate)
        let buf = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(chunkFrames))!
        buf.frameLength = AVAudioFrameCount(chunkFrames)
        let ptr = buf.floatChannelData![0]
        for i in 0..<chunkFrames {
            ptr[i] = Float(0.25 * sin(2.0 * .pi * 440.0 * Double(i) / sampleRate))
        }
        for _ in 0..<durationSeconds {
            try file.write(from: buf)
        }
        file.close()
    }

    private static func writePCM16WAV(url: URL, sampleRate: Double = 16_000, durationSeconds: Int) throws {
        let format = AVAudioFormat(standardFormatWithSampleRate: sampleRate, channels: 1)!
        let file = try AVAudioFile(forWriting: url, settings: [
            AVFormatIDKey: kAudioFormatLinearPCM,
            AVSampleRateKey: sampleRate,
            AVNumberOfChannelsKey: 1,
            AVLinearPCMBitDepthKey: 16,
            AVLinearPCMIsFloatKey: false,
            AVLinearPCMIsBigEndianKey: false,
        ])
        let chunkFrames = Int(sampleRate)
        let buf = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(chunkFrames))!
        buf.frameLength = AVAudioFrameCount(chunkFrames)
        let ptr = buf.floatChannelData![0]
        for i in 0..<chunkFrames {
            ptr[i] = Float(0.2 * sin(2.0 * .pi * 440.0 * Double(i) / sampleRate))
        }
        for _ in 0..<durationSeconds {
            try file.write(from: buf)
        }
        file.close()
    }

    private static func runAfconvert(arguments: [String]) throws {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/afconvert")
        proc.arguments = arguments
        try proc.run()
        proc.waitUntilExit()
        guard proc.terminationStatus == 0 else {
            throw NSError(domain: "NativePerfR6CaptureQwenTests", code: 1, userInfo: [NSLocalizedDescriptionKey: "afconvert failed"])
        }
    }

    private static func writeMockRelistenWorker(
        to scriptURL: URL,
        spawnLogURL: URL,
        delayMilliseconds: Int = 0,
        startedMarkerURL: URL? = nil,
        failOnCallIndices: Set<Int> = []
    ) throws {
        let markerBlock: String
        if let marker = startedMarkerURL {
            markerBlock = "        open(\(String(reflecting: marker.path)), 'w').write(str(os.getpid()))\n"
        } else {
            markerBlock = ""
        }
        let failList = failOnCallIndices.sorted().map(String.init).joined(separator: ", ")
        let body = """
        #!/usr/bin/env python3
        import json, os, sys, time
        with open(\(String(reflecting: spawnLogURL.path)), 'a', encoding='utf-8') as f:
            f.write(f"{os.getpid()}\\n")
        fail_indices = {\(failList)}
        call_index = 0
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            req = json.loads(line)
            op = req.get('op')
            req_id = req.get('id')
            if op == 'shutdown':
                sys.stdout.write(json.dumps({'id': req_id, 'ok': True, 'status': 'shutdown'}) + '\\n')
                sys.stdout.flush()
                break
            if op == 'transcribe':
        \(markerBlock)        if \(delayMilliseconds) > 0:
                    time.sleep(\(delayMilliseconds) / 1000.0)
                idx = call_index
                call_index += 1
                if idx in fail_indices:
                    sys.stdout.write(json.dumps({'id': req_id, 'ok': False, 'error': f'synthetic_relisten_failure_{idx}'}) + '\\n')
                    sys.stdout.flush()
                    continue
                start_ms = req.get('start_ms') or 0
                end_ms = req.get('end_ms') or 1000
                text = f"relisten-pid-{os.getpid()}-{start_ms}-{end_ms}"
                sys.stdout.write(json.dumps({'id': req_id, 'ok': True, 'text': text, 'language': 'Chinese', 'elapsed_ms': 1, 'audio_ms': end_ms - start_ms, 'peak_memory_mb': 1}) + '\\n')
                sys.stdout.flush()
            else:
                sys.stdout.write(json.dumps({'id': req_id, 'ok': True, 'status': 'ready'}) + '\\n')
                sys.stdout.flush()
        """
        try Data(body.utf8).write(to: scriptURL)
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: scriptURL.path)
    }

    private static func makeDashScopeConfig() throws -> SpeechSessionConfig {
        let json: [String: Any] = [
            "provider": "dashscope",
            "model": "fun-asr-realtime",
            "endpoint": "wss://dashscope.aliyuncs.com/api-ws/v1/inference",
            "api_key": "synthetic-r6-key",
            "fallback_to_apple": false,
            "revision": 1,
        ]
        return try JSONDecoder().decode(SpeechSessionConfig.self, from: JSONSerialization.data(withJSONObject: json))
    }

    @MainActor
    func testLiveCaptureRecognitionDequeCompactionARCReleaseAndBecomeReadyCursorReset() async throws {
        // 1. Constrained device / ARC memory: verify trimmed AVAudioPCMBuffer references drop immediately to nil
        //    and periodic compaction keeps backing array bounded (head >= 256 && head * 2 >= tail.count).
        let recog = LiveCaptureRecognition(
            config: .init(meetingID: "r6-arc", sources: [.system]),
            speech: .localQwen(),
            lease: nil,
            makeSocket: nil,
            transcribeQwen: { (_: QwenTranscribeRequest) async throws -> String in "" },
            onEvent: { (_: String, _: String, _: String?, _: String?, _: String?, _: ClosedRange<Int>?) -> Void in },
            onChange: { (_: TranscriptChange, _: String) -> Void in }
        )

        var earlyWeakRefs: [() -> AVAudioPCMBuffer?] = []
        // Push 16 seconds of 48 kHz / 512f buffers (1,500 buffers; 10s rolling window holds ~938 buffers).
        for idx in 0..<1_500 {
            autoreleasepool {
                let buf = Self.makePCMBuffer(sampleRate: 48_000, frames: 512, amplitude: 0.01)
                if idx < 400 {
                    earlyWeakRefs.append({ [weak buf] () -> AVAudioPCMBuffer? in buf })
                }
                recog.receive(buf, voiced: false)
            }
        }
        let leakedCount = earlyWeakRefs.filter { (probe: () -> AVAudioPCMBuffer?) -> Bool in probe() != nil }.count
        XCTAssertEqual(leakedCount, 0, "Trimmed AVAudioPCMBuffer slots must release ARC references immediately")
        XCTAssertLessThanOrEqual(recog.activeTailBufferCountForTesting, 950)
        XCTAssertLessThanOrEqual(recog.tailBackingCountForTesting, recog.activeTailBufferCountForTesting * 2 + 256)

        // 2. becomeReady cursor reset via binary search + batched pump drains all replay buffers cleanly.
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("vera-r6-live-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }

        var capturedSocket: R6StubDashScopeSocket?
        let lease = SpeechLease(seconds: 30)
        let cloudRecog = LiveCaptureRecognition(
            config: .init(meetingID: "r6-replay", recordingDirectory: dir, captureEpoch: "r6"),
            speech: try Self.makeDashScopeConfig(),
            lease: lease,
            makeSocket: { (_: URLRequest) -> any DashScopeSocket in
                let s = R6StubDashScopeSocket()
                capturedSocket = s
                return s
            },
            retryDelay: { (_: Int) -> Duration in .milliseconds(10) },
            onEvent: { (_: String, _: String, _: String?, _: String?, _: String?, _: ClosedRange<Int>?) -> Void in },
            onChange: { (_: TranscriptChange, _: String) -> Void in }
        )
        cloudRecog.start()

        // Buffer 12 seconds of 16 kHz / 512f audio before task-started triggers becomeReady(replaySeconds: 4.8).
        for _ in 0..<375 {
            cloudRecog.receive(Self.makePCMBuffer(sampleRate: 16_000, frames: 512, amplitude: 0.02), voiced: false)
        }
        for _ in 0..<100 where capturedSocket?.taskID == nil {
            try await Task.sleep(for: .milliseconds(5))
        }
        let socket = try XCTUnwrap(capturedSocket)
        try socket.deliverTaskStarted()

        // Wait for batched pump + DashScopeRecognition.sendPending() to drain the 4.8s replay backlog (~150 buffers).
        for _ in 0..<200 where cloudRecog.nextFrameForTesting < cloudRecog.capturedFramesForTesting || socket.pcmBytesReceived <= 140_000 {
            try await Task.sleep(for: .milliseconds(5))
        }
        XCTAssertEqual(cloudRecog.nextFrameForTesting, cloudRecog.capturedFramesForTesting)
        XCTAssertGreaterThan(socket.pcmBytesReceived, 140_000)

        // Steady-state receive after ready drains inline in O(1) without spawning a Task per buffer.
        let beforeBytes = socket.pcmBytesReceived
        for _ in 0..<40 {
            cloudRecog.receive(Self.makePCMBuffer(sampleRate: 16_000, frames: 512, amplitude: 0.02), voiced: false)
        }
        XCTAssertEqual(cloudRecog.nextFrameForTesting, cloudRecog.capturedFramesForTesting)
        for _ in 0..<100 where socket.pcmBytesReceived <= beforeBytes {
            try await Task.sleep(for: .milliseconds(5))
        }
        XCTAssertGreaterThan(socket.pcmBytesReceived, beforeBytes)

        // Zero-length buffer and advanceTimelineWithoutSending keep cursor consistent.
        let zeroBuf = Self.makePCMBuffer(sampleRate: 16_000, frames: 1, amplitude: 0)
        zeroBuf.frameLength = 0
        cloudRecog.receive(zeroBuf, voiced: false)
        cloudRecog.advanceTimelineWithoutSending(frames: 1600)
        cloudRecog.receive(Self.makePCMBuffer(sampleRate: 16_000, frames: 512, amplitude: 0.02), voiced: false)
        XCTAssertEqual(cloudRecog.nextFrameForTesting, cloudRecog.capturedFramesForTesting)

        await cloudRecog.finish(graceful: false, deadline: ContinuousClock().now.advanced(by: .seconds(1)))
        await recog.finish(graceful: false, deadline: ContinuousClock().now.advanced(by: .seconds(1)))
        XCTAssertEqual(cloudRecog.activeTailBufferCountForTesting, 0)
        XCTAssertEqual(recog.activeTailBufferCountForTesting, 0)
    }

    func testAudioFileInfoInspectFastPCMGateAndCompressedFallbacks() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("vera-r6-inspect-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        let cafURL = root.appendingPathComponent("native_48k.caf")
        let wavURL = root.appendingPathComponent("pcm_16k.wav")
        let aiffURL = root.appendingPathComponent("pcm_16k.aiff")
        let m4aURL = root.appendingPathComponent("compressed.m4a")
        let aacCAFURL = root.appendingPathComponent("aac_in_caf.caf")
        let corruptCAFURL = root.appendingPathComponent("corrupt.caf")
        let corruptWAVURL = root.appendingPathComponent("corrupt.wav")

        try Self.writePCMCAF(url: cafURL, sampleRate: 48_000, durationSeconds: 3)
        try Self.writePCM16WAV(url: wavURL, sampleRate: 16_000, durationSeconds: 2)
        try Self.runAfconvert(arguments: ["-f", "AIFF", "-d", "BEI16", wavURL.path, aiffURL.path])
        try Self.runAfconvert(arguments: ["-f", "m4af", "-d", "aac", "-b", "64000", cafURL.path, m4aURL.path])
        try Self.runAfconvert(arguments: ["-f", "caff", "-d", "aac", "-b", "64000", cafURL.path, aacCAFURL.path])
        try Data("caff-corrupted-not-audio-payload".utf8).write(to: corruptCAFURL)
        try Data("RIFF-corrupted-not-audio-payload".utf8).write(to: corruptWAVURL)

        // 1. Uncompressed PCM .caf, .wav, .aiff take the fast path and match AVURLAsset durationMS identically.
        for url in [cafURL, wavURL, aiffURL] {
            let size = Int64((try url.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0)
            let fast = try AudioFileInfo.inspectFastPCMIfEligible(url, fileSize: size)
            XCTAssertNotNil(fast, "Expected fast PCM path for \(url.lastPathComponent)")
            let full = try await AudioFileInfo.inspect(url)
            let assetDurationMS = Int((CMTimeGetSeconds(try await AVURLAsset(url: url, options: [AVURLAssetPreferPreciseDurationAndTimingKey: true]).load(.duration)) * 1000).rounded())
            XCTAssertEqual(full.durationMS, assetDurationMS, "Duration mismatch on \(url.lastPathComponent)")
            XCTAssertEqual(fast?.durationMS, full.durationMS)
        }

        // 2. .m4a MUST bypass AVAudioFile fast path strictly and still succeed via AVURLAsset.
        let m4aSize = Int64((try m4aURL.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0)
        XCTAssertNil(try AudioFileInfo.inspectFastPCMIfEligible(m4aURL, fileSize: m4aSize), ".m4a must never use AVAudioFile fast path")
        let m4aInfo = try await AudioFileInfo.inspect(m4aURL)
        XCTAssertGreaterThanOrEqual(m4aInfo.durationMS, 2900)
        XCTAssertLessThanOrEqual(m4aInfo.durationMS, 3200)

        // 3. Compressed AAC-in-CAF MUST return nil from fast path (mFormatID != lpcm) and fall back cleanly to AVURLAsset.
        let aacCAFSize = Int64((try aacCAFURL.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0)
        XCTAssertNil(try AudioFileInfo.inspectFastPCMIfEligible(aacCAFURL, fileSize: aacCAFSize), "Compressed CAF must bypass LPCM fast path")
        let aacCAFInfo = try await AudioFileInfo.inspect(aacCAFURL)
        XCTAssertGreaterThanOrEqual(aacCAFInfo.durationMS, 2900)

        // 4. Corrupt .caf and .wav return nil from fast path and reject cleanly via fallback.
        for badURL in [corruptCAFURL, corruptWAVURL] {
            let badSize = Int64((try badURL.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0)
            XCTAssertNil(try AudioFileInfo.inspectFastPCMIfEligible(badURL, fileSize: badSize))
            do {
                _ = try await AudioFileInfo.inspect(badURL)
                XCTFail("Expected AudioCoreError.invalidConfig for \(badURL.lastPathComponent)")
            } catch AudioCoreError.invalidConfig {
                // expected
            }
        }
    }

    @MainActor
    func testRelistenBurstWarmWorkerReusePostBurstShutdownAndMidBurstCancel() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("vera-r6-relisten-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        let cafURL = root.appendingPathComponent("meeting_30s.caf")
        try Self.writePCMCAF(url: cafURL, sampleRate: 48_000, durationSeconds: 30)

        let workerScript = root.appendingPathComponent("mock-qwen-relisten.py")
        let spawnLog = root.appendingPathComponent("spawns.log")
        try Self.writeMockRelistenWorker(to: workerScript, spawnLogURL: spawnLog, delayMilliseconds: 0)

        // 1. Bounded 10-job relisten burst with deferShutdownIfIdle=false reuses 1 single warm worker process!
        let client = QwenASRClient(
            binaryOverride: workerScript,
            modelDirectoryOverride: root,
            idleTimeoutSeconds: 45,
            maxLiveBacklog: 4
        )
        var transcripts: [String] = []
        for idx in 0..<10 {
            let worker = FileTranscription(qwenClient: client, qwenInstalledOverride: true)
            worker.onEvent = { (event: AudioEvent) async throws -> Void in
                if event.type == "transcript.final", let text = event.text {
                    transcripts.append(text)
                }
            }
            let low = idx * 2_000
            let high = low + 1_500
            try await worker.run(
                url: cafURL,
                meetingID: "m-burst",
                epoch: "lease-\(idx)",
                speech: .localQwen(hotwords: [], fallbackToApple: false, revision: 1),
                localWindowMS: low..<high,
                deferShutdownIfIdle: false
            )
            let running = await client.isWorkerRunning
            XCTAssertTrue(running, "Warm worker must remain alive across consecutive relisten burst jobs")
        }
        XCTAssertEqual(transcripts.count, 10)
        // Post-burst shutdownIfIdle() cleans up worker immediately.
        await client.shutdownIfIdle()
        let runningAfterBurst = await client.isWorkerRunning
        XCTAssertFalse(runningAfterBurst, "Post-burst shutdownIfIdle() must stop the idle worker")

        let burstSpawns = (try String(contentsOf: spawnLog, encoding: .utf8))
            .split(separator: "\n")
            .filter { (s: Substring) -> Bool in !s.isEmpty }
        XCTAssertEqual(burstSpawns.count, 1, "10-job relisten burst must spawn only 1 warm worker, got \(burstSpawns.count)")

        // 2. Standalone caller with localWindowMS != nil omitting deferShutdownIfIdle (default=true)
        //    AND explicit deferShutdownIfIdle=true BOTH shut down the idle worker after each call.
        let standaloneLog = root.appendingPathComponent("spawns-standalone.log")
        let standaloneScript = root.appendingPathComponent("mock-qwen-standalone.py")
        try Self.writeMockRelistenWorker(to: standaloneScript, spawnLogURL: standaloneLog, delayMilliseconds: 0)
        let standaloneClient = QwenASRClient(
            binaryOverride: standaloneScript,
            modelDirectoryOverride: root,
            idleTimeoutSeconds: 45,
            maxLiveBacklog: 4
        )
        for idx in 0..<3 {
            let worker = FileTranscription(qwenClient: standaloneClient, qwenInstalledOverride: true)
            if idx < 2 {
                // Omit deferShutdownIfIdle with localWindowMS != nil: default must be true (shutdown on exit).
                try await worker.run(
                    url: cafURL,
                    meetingID: "m-standalone",
                    epoch: "s-\(idx)",
                    speech: .localQwen(hotwords: [], fallbackToApple: false, revision: 1),
                    localWindowMS: 0..<1_000
                )
            } else {
                try await worker.run(
                    url: cafURL,
                    meetingID: "m-standalone",
                    epoch: "s-\(idx)",
                    speech: .localQwen(hotwords: [], fallbackToApple: false, revision: 1),
                    localWindowMS: 0..<1_000,
                    deferShutdownIfIdle: true
                )
            }
            for _ in 0..<100 {
                if !(await standaloneClient.isWorkerRunning) { break }
                try await Task.sleep(for: .milliseconds(10))
            }
            let stillRunning = await standaloneClient.isWorkerRunning
            XCTAssertFalse(stillRunning, "Omitting deferShutdownIfIdle (default=true) with localWindowMS != nil must shut down idle worker after standalone call")
        }
        let standaloneSpawns = (try String(contentsOf: standaloneLog, encoding: .utf8))
            .split(separator: "\n")
            .filter { (s: Substring) -> Bool in !s.isEmpty }
        XCTAssertEqual(standaloneSpawns.count, 3)

        // 3. Mid-flight interruption (cancel mid-burst + shutdownIfIdle) terminates cleanly with zero hung workers.
        let cancelLog = root.appendingPathComponent("spawns-cancel.log")
        let cancelMarker = root.appendingPathComponent("cancel-started.marker")
        let slowScript = root.appendingPathComponent("mock-qwen-slow.py")
        try Self.writeMockRelistenWorker(to: slowScript, spawnLogURL: cancelLog, delayMilliseconds: 3_000, startedMarkerURL: cancelMarker)
        let cancelClient = QwenASRClient(
            binaryOverride: slowScript,
            modelDirectoryOverride: root,
            idleTimeoutSeconds: 45,
            maxLiveBacklog: 4
        )
        let activeWorker = FileTranscription(qwenClient: cancelClient, qwenInstalledOverride: true)
        let burstTask = Task<Void, Error> { @MainActor () async throws -> Void in
            defer {
                Task { () async -> Void in await cancelClient.shutdownIfIdle() }
            }
            try await activeWorker.run(
                url: cafURL,
                meetingID: "m-cancel-burst",
                epoch: "c-0",
                speech: .localQwen(hotwords: [], fallbackToApple: false, revision: 1),
                localWindowMS: 0..<1_000,
                deferShutdownIfIdle: false
            )
        }
        for _ in 0..<200 where !FileManager.default.fileExists(atPath: cancelMarker.path) {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertTrue(FileManager.default.fileExists(atPath: cancelMarker.path))
        burstTask.cancel()
        await activeWorker.cancel()
        do {
            try await burstTask.value
            XCTFail("Expected CancellationError or QwenASRError.cancelled on mid-burst interrupt")
        } catch is CancellationError {
            // expected
        } catch QwenASRError.cancelled {
            // expected
        }
        for _ in 0..<150 {
            if !(await cancelClient.isWorkerRunning) { break }
            try await Task.sleep(for: .milliseconds(10))
        }
        let runningAfterCancel = await cancelClient.isWorkerRunning
        XCTAssertFalse(runningAfterCancel, "Worker must shut down cleanly after mid-burst interruption")
    }

    @MainActor
    func testRelistenBurstStopsAfterFailingJobAndShutsDownIdleWorker() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("vera-r6-relisten-fail-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        let cafURL = root.appendingPathComponent("meeting_10s.caf")
        try Self.writePCMCAF(url: cafURL, sampleRate: 48_000, durationSeconds: 10)

        // 1. Failing first relisten job reports its empty finish, stops the burst after 1 job
        //    (does NOT claim job 2), and still invokes shutdownIfIdle() to terminate the warm worker.
        let failFirstLog = root.appendingPathComponent("spawns-fail-first.log")
        let failFirstScript = root.appendingPathComponent("mock-qwen-fail-first.py")
        try Self.writeMockRelistenWorker(to: failFirstScript, spawnLogURL: failFirstLog, failOnCallIndices: [0])
        let failFirstClient = QwenASRClient(
            binaryOverride: failFirstScript,
            modelDirectoryOverride: root,
            idleTimeoutSeconds: 45,
            maxLiveBacklog: 4
        )
        var pendingQueue = ["lease-0", "lease-1", "lease-2"]
        var claimedLeases: [String] = []
        var finishedJobs: [(lease: String, text: String)] = []
        let shutdownCounter = OSAllocatedUnfairLock(initialState: 0)

        await FileTranscription.runRelistenBurst(
            maxJobs: 16,
            canContinue: { true },
            shutdownIfIdle: {
                shutdownCounter.withLock { $0 += 1 }
                await failFirstClient.shutdownIfIdle()
            }
        ) { markUsedQwen in
            guard !pendingQueue.isEmpty else { return .stop }
            let lease = pendingQueue.removeFirst()
            claimedLeases.append(lease)
            var text = ""
            var jobFailed = false
            do {
                let worker = FileTranscription(qwenClient: failFirstClient, qwenInstalledOverride: true)
                worker.onEvent = { (event: AudioEvent) async throws -> Void in
                    if event.type == "transcript.final", let words = event.text {
                        text.append(words)
                    }
                }
                markUsedQwen()
                try await worker.run(
                    url: cafURL,
                    meetingID: "m-fail-first",
                    epoch: lease,
                    speech: .localQwen(hotwords: [], fallbackToApple: false, revision: 1),
                    localWindowMS: 0..<1_000,
                    deferShutdownIfIdle: false
                )
            } catch {
                text = ""
                jobFailed = true
            }
            finishedJobs.append((lease: lease, text: text))
            return jobFailed ? .failedAfterFinish : .completed
        }

        XCTAssertEqual(claimedLeases, ["lease-0"], "Failing first job must stop burst immediately without claiming job 2")
        XCTAssertEqual(pendingQueue, ["lease-1", "lease-2"], "Remaining jobs must stay unclaimed in backend queue")
        XCTAssertEqual(finishedJobs.count, 1)
        XCTAssertEqual(finishedJobs.first?.lease, "lease-0")
        XCTAssertEqual(finishedJobs.first?.text, "")

        for _ in 0..<150 {
            let running = await failFirstClient.isWorkerRunning
            if shutdownCounter.withLock({ $0 }) > 0 && !running { break }
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertEqual(shutdownCounter.withLock { $0 }, 1, "shutdownIfIdle() must be invoked once after failing first job")
        let runningAfterFailFirst = await failFirstClient.isWorkerRunning
        XCTAssertFalse(runningAfterFailFirst, "Idle worker must be shut down after failing first relisten job")

        // 2. Job 1 succeeds and Job 2 fails: burst stops after Job 2 (never claims Job 3) and shuts down warm worker.
        let failSecondLog = root.appendingPathComponent("spawns-fail-second.log")
        let failSecondScript = root.appendingPathComponent("mock-qwen-fail-second.py")
        try Self.writeMockRelistenWorker(to: failSecondScript, spawnLogURL: failSecondLog, failOnCallIndices: [1])
        let failSecondClient = QwenASRClient(
            binaryOverride: failSecondScript,
            modelDirectoryOverride: root,
            idleTimeoutSeconds: 45,
            maxLiveBacklog: 4
        )
        var queue2 = ["job-0", "job-1", "job-2", "job-3"]
        var claimed2: [String] = []
        var finished2: [(lease: String, text: String)] = []
        let shutdownCounter2 = OSAllocatedUnfairLock(initialState: 0)

        await FileTranscription.runRelistenBurst(
            maxJobs: 16,
            canContinue: { true },
            shutdownIfIdle: {
                shutdownCounter2.withLock { $0 += 1 }
                await failSecondClient.shutdownIfIdle()
            }
        ) { markUsedQwen in
            guard !queue2.isEmpty else { return .stop }
            let lease = queue2.removeFirst()
            claimed2.append(lease)
            var text = ""
            var jobFailed = false
            do {
                let worker = FileTranscription(qwenClient: failSecondClient, qwenInstalledOverride: true)
                worker.onEvent = { (event: AudioEvent) async throws -> Void in
                    if event.type == "transcript.final", let words = event.text {
                        text.append(words)
                    }
                }
                markUsedQwen()
                try await worker.run(
                    url: cafURL,
                    meetingID: "m-fail-second",
                    epoch: lease,
                    speech: .localQwen(hotwords: [], fallbackToApple: false, revision: 1),
                    localWindowMS: 0..<1_000,
                    deferShutdownIfIdle: false
                )
            } catch {
                text = ""
                jobFailed = true
            }
            finished2.append((lease: lease, text: text))
            return jobFailed ? .failedAfterFinish : .completed
        }

        XCTAssertEqual(claimed2, ["job-0", "job-1"], "Burst must stop after job 2 fails without claiming job 3")
        XCTAssertEqual(queue2, ["job-2", "job-3"])
        XCTAssertEqual(finished2.count, 2)
        XCTAssertFalse(finished2[0].text.isEmpty)
        XCTAssertEqual(finished2[1].text, "")
        for _ in 0..<150 {
            let running = await failSecondClient.isWorkerRunning
            if shutdownCounter2.withLock({ $0 }) > 0 && !running { break }
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertEqual(shutdownCounter2.withLock { $0 }, 1)
        let runningAfterFailSecond = await failSecondClient.isWorkerRunning
        XCTAssertFalse(runningAfterFailSecond)
    }
}
