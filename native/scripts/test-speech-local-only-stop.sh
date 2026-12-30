#!/bin/zsh
if [ -z "${ZSH_VERSION:-}" ]; then
  exec /bin/zsh "$0" "$@"
fi
set -euo pipefail

task_native_dir="${0:A:h:h}"
source "$task_native_dir/scripts/_smoke_cache.sh"

# Reuse shared smoke-cache (never rebuild AudioCore from scratch; avoid heavy MLX worker).
vera_ensure_audiocore "$task_native_dir"
vera_ensure_speaker_vault_obj "$task_native_dir"
vera_ensure_speaker_matcher_obj "$task_native_dir" ""
vera_ensure_desktop_support_objs "$task_native_dir"

dh="$task_native_dir/Sources/DesktopHost"
vera_ensure_obj "SpeakerLocalCoordinator" 1 "" \
  "$dh/SpeakerLocalCoordinator.swift" \
  "$dh/SpeakerVault.swift" \
  "$dh/SpeakerMatcher.swift"
coord_obj="$VERA_LAST_OBJ"

task_fixture_dir="$(mktemp -d "${TMPDIR:-/tmp}/vera-local-only-stop.XXXXXXXX")"
trap 'rm -rf -- "$task_fixture_dir"' EXIT

cat > "$task_fixture_dir/LocalOnlyStopSmokeBody.swift" <<'SWIFT'
private final class LocalOnlyStubAudioSource: CapturedAudioSource {
    var onAudio: ((AVAudioPCMBuffer) -> Void)?
    var onRateChange: (() -> Void)?
    var onFailure: ((String) -> Void)?
    private(set) var active = false
    func start() throws { active = true }
    func stop() { active = false }
    func push(_ buffer: AVAudioPCMBuffer) {
        if active { onAudio?(buffer) }
    }
}

private let fixtureHelperSource = LocalOnlyStubAudioSource()

@MainActor
private final class LocalOnlyFixtureSocket: DashScopeSocket {
    var response: HTTPURLResponse?
    private(set) var taskID: String?
    private(set) var sentPackets = 0
    private(set) var sentPCMBytes = 0
    private(set) var actions: [String] = []
    private(set) var closed = false
    var autoStart = true
    var blockSendContinuation: CheckedContinuation<Void, Error>?
    var pauseDataSends = false
    private var runTaskWaiter: CheckedContinuation<Void, Never>?
    private var inbox: [URLSessionWebSocketTask.Message] = []
    private var waiter: CheckedContinuation<URLSessionWebSocketTask.Message, Error>?

    func waitForRunTask() async {
        if actions.contains("run-task") { return }
        await withCheckedContinuation { runTaskWaiter = $0 }
    }

    func send(_ message: URLSessionWebSocketTask.Message) async throws {
        guard !closed else { throw URLError(.networkConnectionLost) }
        switch message {
        case .string(let json):
            let body = try JSONSerialization.jsonObject(with: Data(json.utf8)) as! [String: Any]
            let header = body["header"] as! [String: Any]
            let action = header["action"] as! String
            let tid = header["task_id"] as! String
            taskID = tid
            actions.append(action)
            if action == "run-task" {
                runTaskWaiter?.resume()
                runTaskWaiter = nil
                if autoStart {
                    try emitServer(event: "task-started")
                }
            }
        case .data(let bytes):
            if pauseDataSends {
                try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
                    blockSendContinuation = cont
                }
            }
            guard !closed else { throw URLError(.networkConnectionLost) }
            sentPackets += 1
            sentPCMBytes += bytes.count
        @unknown default:
            throw URLError(.badServerResponse)
        }
    }

    func receive() async throws -> URLSessionWebSocketTask.Message {
        guard !closed else { throw URLError(.networkConnectionLost) }
        if !inbox.isEmpty { return inbox.removeFirst() }
        return try await withCheckedThrowingContinuation { waiter = $0 }
    }

    func close() {
        closed = true
        blockSendContinuation?.resume(throwing: URLError(.cancelled))
        blockSendContinuation = nil
        waiter?.resume(throwing: URLError(.networkConnectionLost))
        waiter = nil
    }

    func emitServer(event: String, sentence: [String: Any]? = nil) throws {
        guard let tid = taskID else { return }
        var obj: [String: Any] = ["header": ["task_id": tid, "event": event]]
        if let sentence { obj["payload"] = ["output": ["sentence": sentence]] }
        let raw = try JSONSerialization.data(withJSONObject: obj)
        let msg = URLSessionWebSocketTask.Message.data(raw)
        if let waiter {
            self.waiter = nil
            waiter.resume(returning: msg)
        } else {
            inbox.append(msg)
        }
    }
}

private final class SlowBackendURLProtocol: URLProtocol, @unchecked Sendable {
    private static let lock = NSLock()
    nonisolated(unsafe) static var holdLocalOnlySwitch = false
    nonisolated(unsafe) static var holdLocalOnlyReceipt = false
    nonisolated(unsafe) static var failReceiptAck = false
    nonisolated(unsafe) private static var recordedRequests: [(path: String, speechToken: String?, body: [String: Any])] = []
    nonisolated(unsafe) private static var parkedClients: [(URLProtocol, URLProtocolClient, URLResponse, Data)] = []

    static func reset() {
        lock.lock()
        holdLocalOnlySwitch = false
        holdLocalOnlyReceipt = false
        failReceiptAck = false
        recordedRequests.removeAll()
        parkedClients.removeAll()
        lock.unlock()
    }

    static var requests: [(path: String, speechToken: String?, body: [String: Any])] {
        lock.lock()
        defer { lock.unlock() }
        return recordedRequests
    }

    static func releaseParkedResponses() {
        lock.lock()
        let items = parkedClients
        parkedClients.removeAll()
        lock.unlock()
        for (proto, client, resp, data) in items {
            client.urlProtocol(proto, didReceive: resp, cacheStoragePolicy: .notAllowed)
            client.urlProtocol(proto, didLoad: data)
            client.urlProtocolDidFinishLoading(proto)
        }
    }

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    private static func readBody(_ request: URLRequest) -> Data {
        if let d = request.httpBody { return d }
        guard let stream = request.httpBodyStream else { return Data() }
        stream.open()
        defer { stream.close() }
        var out = Data()
        var buf = [UInt8](repeating: 0, count: 4096)
        while stream.hasBytesAvailable {
            let n = stream.read(&buf, maxLength: buf.count)
            if n <= 0 { break }
            out.append(buf, count: n)
        }
        return out
    }

    override func startLoading() {
        let url = request.url!
        let path = url.path
        let rawBody = Self.readBody(request)
        let parsed = (try? JSONSerialization.jsonObject(with: rawBody) as? [String: Any]) ?? [:]
        let token = request.value(forHTTPHeaderField: "X-ZSJH-Speech-Token")

        Self.lock.lock()
        Self.recordedRequests.append((path: path, speechToken: token, body: parsed))
        let shouldHold = (Self.holdLocalOnlySwitch && path.hasSuffix("/local-only"))
            || (Self.holdLocalOnlyReceipt && path.hasSuffix("/local-only/receipt"))
        let shouldFailReceipt = Self.failReceiptAck && path.hasSuffix("/local-only/receipt")
        Self.lock.unlock()

        if shouldFailReceipt {
            let resp = HTTPURLResponse(url: url, statusCode: 500, httpVersion: "HTTP/1.1", headerFields: nil)!
            client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: Data(#"{"error":"receipt failed"}"#.utf8))
            client?.urlProtocolDidFinishLoading(self)
            return
        }

        let payload: String
        if path.hasSuffix("/local-only/receipt") {
            let ok = (parsed["cloud_stopped"] as? Bool == true) && (parsed["buffer_cleared"] as? Bool == true)
            let state = ok ? "local_only" : "pending_verification"
            payload = #"{"active":true,"state":"\#(state)","verified":\#(ok ? "true" : "false")}"#
        } else if path.hasSuffix("/local-only") {
            payload = #"{"active":true,"state":"stopping_external","verified":false}"#
        } else {
            payload = "{}"
        }
        let data = Data(payload.utf8)
        let resp = HTTPURLResponse(url: url, statusCode: 200, httpVersion: "HTTP/1.1",
                                   headerFields: ["Content-Type": "application/json"])!
        if shouldHold, let client {
            Self.lock.lock()
            Self.parkedClients.append((self, client, resp, data))
            Self.lock.unlock()
            return
        }
        client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: data)
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

private final class AtomicCounter: @unchecked Sendable {
    private let lock = NSLock()
    private var raw = 0
    func increment() { lock.withLock { raw += 1 } }
    var value: Int { lock.withLock { raw } }
}

private func makeSinePCM(amplitude: Float, frequency: Float = 850, sampleRate: Double = 16_000, frames: Int = 1600) -> AVAudioPCMBuffer {
    let format = AVAudioFormat(standardFormatWithSampleRate: sampleRate, channels: 1)!
    let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(frames))!
    buffer.frameLength = AVAudioFrameCount(frames)
    let samples = buffer.floatChannelData![0]
    for i in 0..<frames {
        samples[i] = amplitude * sinf(2 * .pi * frequency * Float(i) / Float(sampleRate))
    }
    return buffer
}

private func cloudSpeechConfig(fallbackToApple: Bool = true) throws -> SpeechSessionConfig {
    let raw: [String: Any] = [
        "provider": "dashscope",
        "endpoint": "wss://dashscope.aliyuncs.com/api-ws/v1/inference",
        "model": "fun-asr-realtime",
        "api_key": "YOUR_SYNTHETIC_API_KEY",
        "fallback_to_apple": fallbackToApple,
        "revision": 1,
    ]
    return try JSONDecoder().decode(SpeechSessionConfig.self, from: JSONSerialization.data(withJSONObject: raw))
}

@main
@MainActor
enum LocalOnlyStopSmokeMain {
    fileprivate static func check(_ condition: @autoclosure () -> Bool, _ message: String) {
        if !condition() {
            FileHandle.standardError.write(Data("FAIL: \(message)\n".utf8))
            exit(1)
        }
    }

    // 1. DashScopeRecognition.stopCloudImmediately synchronously cancels pump/reader,
    //    closes socket without sending finish-task, retracts open cloud interims, and clears pending PCM bytes.
    private static func testDashScopeImmediateStopAndBufferClear() async throws {
        let cfg = try cloudSpeechConfig()
        let socket = LocalOnlyFixtureSocket()
        let lease = SpeechLease(seconds: 25)
        let recog = try DashScopeRecognition(config: cfg, lease: lease, makeSocket: { _ in socket })
        var changes: [TranscriptChange] = []
        recog.onChange = { changes.append($0) }

        recog.start(until: ContinuousClock.now.advanced(by: .seconds(5)))
        await socket.waitForRunTask()
        try await Task.sleep(for: .milliseconds(15))

        // Send 1 full 3200B packet (100 ms) so sentMS = 100, emit an open cloud interim,
        // then pause socket sends and queue 5600B so pending buffer holds unsent PCM bytes.
        try recog.append(Data(repeating: 1, count: 3200))
        try await Task.sleep(for: .milliseconds(15))
        check(socket.sentPCMBytes == 3200, "Expected first 3200B packet sent, got \(socket.sentPCMBytes)")

        try socket.emitServer(event: "result-generated", sentence: [
            "sentence_id": 1, "begin_time": 0, "end_time": 100,
            "text": "云端未定稿片段", "sentence_end": false,
        ])
        try await Task.sleep(for: .milliseconds(15))
        check(changes.last?.type == "transcript.interim", "Expected interim before cutover")

        socket.pauseDataSends = true
        try recog.append(Data(repeating: 2, count: 5600))
        check(recog.pendingByteCountForTesting > 0, "Expected unsent PCM bytes buffered before cutover")

        // Synchronous cutover: 0 await!
        let result = recog.stopCloudImmediately()
        check(result.cloudStopped && result.bufferCleared, "stopCloudImmediately must report stopped & cleared synchronously")
        check(recog.isCloudStopped && recog.isBufferCleared, "DashScopeRecognition flags must reflect stopped & cleared")
        check(recog.pendingByteCountForTesting == 0, "Pending PCM buffer must be 0 bytes immediately")
        check(socket.closed, "WebSocket must be closed synchronously")
        check(!socket.actions.contains("finish-task"), "stopCloudImmediately must never flush or send finish-task to cloud")
        check(changes.last?.type == "transcript.retracted" && changes.last?.segmentID == "ds1",
              "Open cloud interim must be retracted immediately on cutover")

        var blockedAppend = false
        do {
            try recog.append(Data(repeating: 3, count: 3200))
        } catch CloudSpeechError.authorizationEnded {
            blockedAppend = true
        }
        check(blockedAppend && socket.sentPCMBytes == 3200, "Subsequent append must throw authorizationEnded with 0 bytes sent")
        print("PASS 1/5: DashScopeRecognition synchronous cloud stop & PCM buffer clear verified.")
    }

    // 2. LiveCaptureRecognition instant synchronous block + qwen_local same-session hot-takeover:
    //    no duplicate of confirmed speech, no drop of boundary retracted speech, continuous timestamps.
    private static func testLiveCaptureQwenHotTakeoverAndBoundaryContinuity() async throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("vera-lo-qwen-" + UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }

        let cfg = try cloudSpeechConfig(fallbackToApple: true)
        var createdSockets: [LocalOnlyFixtureSocket] = []
        var qwenCapturedFrames: [AVAudioFramePosition] = []
        var events: [(type: String, provider: String, state: String?, code: String?)] = []
        var changes: [(change: TranscriptChange, provider: String)] = []

        let recog = LiveCaptureRecognition(
            config: AudioConfig(meetingID: "mtg-hot-qwen", sources: [.system], recordingDirectory: dir, captureEpoch: "ep-hot-1"),
            speech: cfg,
            lease: SpeechLease(seconds: 25),
            makeSocket: { _ in
                let s = LocalOnlyFixtureSocket()
                createdSockets.append(s)
                return s
            },
            transcribeQwen: { req in
                let wav = try AVAudioFile(forReading: req.audioURL)
                qwenCapturedFrames.append(wav.length)
                return "本机热接管定稿"
            },
            onEvent: { type, provider, state, code, _, _ in
                events.append((type, provider, state, code))
            },
            onChange: { change, provider in
                changes.append((change, provider))
            }
        )

        recog.start()
        check(createdSockets.count == 1, "Expected 1 cloud socket on initial start")
        let socket = createdSockets[0]
        await socket.waitForRunTask()
        try await Task.sleep(for: .milliseconds(20))

        // Feed 10 chunks x 100ms = 1000ms of voiced speech to cloud.
        for _ in 0..<10 {
            recog.receive(makeSinePCM(amplitude: 0.18), voiced: true)
        }
        try await Task.sleep(for: .milliseconds(30))
        let bytesBeforeStop = socket.sentPCMBytes
        check(bytesBeforeStop >= 16_000, "Expected cloud socket to have received initial audio")

        // Cloud confirms 0..500ms, leaves 500..900ms as open interim.
        try socket.emitServer(event: "result-generated", sentence: [
            "sentence_id": 1, "begin_time": 0, "end_time": 500,
            "text": "星桥前期两台", "sentence_end": true,
        ])
        try socket.emitServer(event: "result-generated", sentence: [
            "sentence_id": 2, "begin_time": 500, "end_time": 900,
            "text": "临时草稿三台", "sentence_end": false,
        ])
        try await Task.sleep(for: .milliseconds(20))

        // Phase 1: Synchronous instant block (simulating click BEFORE HTTP round-trip).
        let syncBlock = LiveCaptureRecognition.blockCloudImmediately(meetingID: "mtg-hot-qwen", captureEpoch: "ep-hot-1")
        check(syncBlock.matchedCount == 1 && syncBlock.cloudStopped && syncBlock.bufferCleared,
              "Synchronous blockCloudImmediately failed: \(syncBlock)")
        check(socket.closed && !recog.isCloudActiveForTesting, "Cloud socket and converter must be torn down synchronously")

        // Feed 4 more chunks (1000..1400ms) BEFORE async hot-takeover finishes — 0 bytes may go to cloud!
        for _ in 0..<4 {
            recog.receive(makeSinePCM(amplitude: 0.18), voiced: true)
        }
        check(socket.sentPCMBytes == bytesBeforeStop && createdSockets.count == 1,
              "Zero new audio bytes or reconnects allowed after synchronous blockCloudImmediately")
        check(changes.contains(where: { $0.change.type == "transcript.retracted" && $0.change.segmentID.hasSuffix("-ds2") }),
              "Open cloud interim ds2 must be retracted on synchronous block")

        // Phase 2: Complete hot-takeover to ready qwen_local (standalone VAD hook without spawning MLX process).
        let leasedCounter = AtomicCounter()
        let receipt = await LiveCaptureRecognition.switchEpochToLocalOnly(
            meetingID: "mtg-hot-qwen",
            captureEpoch: "ep-hot-1",
            hooks: LocalHotTakeoverHooks(
                preferredLocalProvider: "qwen_local",
                allowAppleFallback: true,
                hotwords: ["星桥"],
                checkQwenReady: { true },
                checkAppleStatus: { _ in "downloadable" },
                warmupQwen: {},
                acquireQwenLease: {
                    leasedCounter.increment()
                    return UUID()
                },
                releaseQwenLease: { _ in }
            )
        )
        check(receipt == LocalOnlySwitchReceipt(
            meetingID: "mtg-hot-qwen",
            captureEpoch: "ep-hot-1",
            cloudStopped: true,
            bufferCleared: true,
            fallbackProvider: "qwen_local"
        ), "Unexpected Qwen hot-takeover receipt: \(receipt)")
        check(leasedCounter.value == 1 && recog.currentProviderForTesting == "qwen_local", "Qwen live lease should be acquired")

        // Graceful stop drains the boundary + post-switch utterance [500..1400ms] = 900ms = 14,400 samples at 16kHz!
        await recog.finish(graceful: true, deadline: ContinuousClock.now.advanced(by: .seconds(2)))
        check(qwenCapturedFrames.count == 1 && qwenCapturedFrames[0] == 14_400,
              "Expected Qwen hot-takeover to replay exact unconfirmed [500..1400ms] (14,400 samples, no overlap with 0..500ms, no drop), got \(qwenCapturedFrames)")
        let finals = changes.filter { $0.change.type == "transcript.final" }
        check(finals.count == 2, "Expected 1 cloud final + 1 Qwen local final, got \(finals.count)")
        check(finals[0].provider == "dashscope" && finals[0].change.startMS == 0 && finals[0].change.endMS == 500,
              "First final must remain 0..500ms cloud segment")
        check(finals[1].provider == "qwen_local" && finals[1].change.startMS == 500 && finals[1].change.endMS == 1400,
              "Second final must start seamlessly at 500ms and end at 1400ms on qwen_local, got \(finals[1])")
        check(createdSockets.count == 1, "Must never create another cloud socket")
        print("PASS 2/5: LiveCaptureRecognition synchronous block + qwen_local seamless boundary hot-takeover verified.")
    }

    // 3. Fallback when no local ASR engine is ready -> local_asr_unavailable (recording continues, cloud never reopens),
    //    plus pre-fenced epoch before recognizer startup never touches cloud.
    private static func testUnavailableLocalFallbackAndPrefencedEpoch() async throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("vera-lo-unavail-" + UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }

        let cfg = try cloudSpeechConfig(fallbackToApple: true)
        var sockets = 0
        var statusEvents: [(provider: String, state: String?, code: String?)] = []
        let recog = LiveCaptureRecognition(
            config: AudioConfig(meetingID: "mtg-no-local", sources: [.microphone], recordingDirectory: dir, captureEpoch: "ep-no-local"),
            speech: cfg,
            lease: SpeechLease(seconds: 25),
            makeSocket: { _ in sockets += 1; return LocalOnlyFixtureSocket() },
            onEvent: { type, provider, state, code, _, _ in
                if type == "asr.status" { statusEvents.append((provider, state, code)) }
            },
            onChange: { _, _ in }
        )
        recog.start()
        check(sockets == 1, "Expected initial cloud socket")
        recog.receive(makeSinePCM(amplitude: 0.15), voiced: true)

        let receipt = await LiveCaptureRecognition.switchEpochToLocalOnly(
            meetingID: "mtg-no-local",
            captureEpoch: "ep-no-local",
            hooks: LocalHotTakeoverHooks(
                checkQwenReady: { false },
                checkAppleStatus: { _ in "downloadable" }
            )
        )
        check(receipt.cloudStopped && receipt.bufferCleared && receipt.fallbackProvider == "local_asr_unavailable",
              "Expected local_asr_unavailable receipt, got \(receipt)")
        check(recog.pausedCodeForTesting == "local_asr_unavailable", "Expected pausedCode == local_asr_unavailable")
        check(statusEvents.contains(where: { $0.state == "paused" && $0.code == "local_asr_unavailable" }),
              "Expected asr.status paused local_asr_unavailable event")

        // Subsequent audio frames while recording continues must not buffer or reconnect to cloud.
        for _ in 0..<6 { recog.receive(makeSinePCM(amplitude: 0.2), voiced: true) }
        check(recog.activeTailBufferCountForTesting == 0 && sockets == 1,
              "Paused local_asr_unavailable recognizer must keep tail empty and never reopen cloud")
        await recog.finish(graceful: true, deadline: ContinuousClock.now.advanced(by: .seconds(1)))

        // Pre-fenced epoch before LiveCaptureRecognition starts:
        _ = LiveCaptureRecognition.blockCloudImmediately(meetingID: "mtg-prefenced", captureEpoch: "ep-prefenced")
        var prefencedSockets = 0
        let prefenced = LiveCaptureRecognition(
            config: AudioConfig(meetingID: "mtg-prefenced", sources: [.system], recordingDirectory: dir, captureEpoch: "ep-prefenced"),
            speech: cfg,
            lease: SpeechLease(seconds: 25),
            makeSocket: { _ in prefencedSockets += 1; return LocalOnlyFixtureSocket() },
            onEvent: { _, _, _, _, _, _ in },
            onChange: { _, _ in }
        )
        prefenced.start()
        try await Task.sleep(for: .milliseconds(25))
        check(prefencedSockets == 0, "Pre-fenced epoch must never open a cloud socket even if started with cloud config")
        await prefenced.finish(graceful: false, deadline: ContinuousClock.now.advanced(by: .milliseconds(200)))
        print("PASS 3/5: local_asr_unavailable fallback & pre-fenced epoch zero-cloud guarantee verified.")
    }

    // 4. AudioHelper Host.dispatch("switch_to_local_only") emits structured JSONL receipt.
    private static func testAudioHelperSwitchCommandReceipt() async throws {
        let outPipe = Pipe()
        let savedStdout = dup(STDOUT_FILENO)
        fflush(stdout)
        dup2(outPipe.fileHandleForWriting.fileDescriptor, STDOUT_FILENO)

        let helperHost = Host()
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("vera-helper-lo-" + UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer {
            fflush(stdout)
            dup2(savedStdout, STDOUT_FILENO)
            close(savedStdout)
            try? outPipe.fileHandleForWriting.close()
            try? FileManager.default.removeItem(at: dir)
        }

        let startCmd: [String: Any] = [
            "command": "start",
            "meeting_id": "mtg-helper-1",
            "sources": ["system"],
            "capture_epoch": "ep-helper-1",
            "recording_directory": dir.path,
        ]
        let startLine = String(data: try JSONSerialization.data(withJSONObject: startCmd), encoding: .utf8)!
        helperHost.dispatch(startLine)
        try await Task.sleep(for: .milliseconds(40))

        let switchCmd: [String: Any] = [
            "command": "switch_to_local_only",
            "meeting_id": "mtg-helper-1",
            "capture_epoch": "ep-helper-1",
            "preferred_local_provider": "none",
            "fallback_to_apple": false,
        ]
        let switchLine = String(data: try JSONSerialization.data(withJSONObject: switchCmd), encoding: .utf8)!
        helperHost.dispatch(switchLine)
        try await Task.sleep(for: .milliseconds(60))
        await helperHost.writer.flush()
        await helperHost.core.stop(graceful: false)
        await helperHost.writer.flush()

        fflush(stdout)
        dup2(savedStdout, STDOUT_FILENO)
        try? outPipe.fileHandleForWriting.close()
        let captured = outPipe.fileHandleForReading.readDataToEndOfFile()
        let lines = String(decoding: captured, as: UTF8.self).split(whereSeparator: \.isNewline)
        var matchedReceipt: [String: Any]?
        for line in lines {
            if let obj = try? JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any],
               obj["type"] as? String == "speech.local_only_receipt" {
                matchedReceipt = obj
            }
        }
        check(matchedReceipt != nil, "Expected AudioHelper stdout to contain speech.local_only_receipt")
        check(matchedReceipt?["meeting_id"] as? String == "mtg-helper-1", "Receipt meeting_id mismatch")
        check(matchedReceipt?["capture_epoch"] as? String == "ep-helper-1", "Receipt capture_epoch mismatch")
        check(matchedReceipt?["cloud_stopped"] as? Bool == true, "Receipt cloud_stopped must be true")
        check(matchedReceipt?["buffer_cleared"] as? Bool == true, "Receipt buffer_cleared must be true")
        check(matchedReceipt?["fallback_provider"] as? String == "local_asr_unavailable",
              "Expected fallback_provider == local_asr_unavailable when preferred=none")
        print("PASS 4/5: AudioHelper JSONL switch_to_local_only command & structured receipt verified.")
    }

    static func main() async throws {
        try await testDashScopeImmediateStopAndBufferClear()
        try await testLiveCaptureQwenHotTakeoverAndBoundaryContinuity()
        try await testUnavailableLocalFallbackAndPrefencedEpoch()
        try await testAudioHelperSwitchCommandReceipt()
        try await DesktopController.runLocalOnlyDesktopHostSmoke()
        print("LocalOnlyStopSmoke passed: all 5 native stop, buffer-clear, hot-takeover, and receipt-gate checks green.")
    }
}

extension DesktopController {
    // 5. DesktopController.switchToLocalOnly:
    //    - Sends switch_to_local_only to helperPipe SYNCHRONOUSLY while backend HTTP /local-only is parked!
    //    - Stays in stopping_external ("正在停止外部处理") until receipt arrives.
    //    - Incomplete receipt or watchdog timeout enters pending_verification ("停止状态待核实"), NEVER local_only.
    //    - Verified receipt enters local_only ("仅本机") and POSTs /local-only/receipt with X-ZSJH-Speech-Token.
    fileprivate static func runLocalOnlyDesktopHostSmoke() async throws {
        let check: (@autoclosure () -> Bool, String) -> Void = { cond, msg in
            LocalOnlyStopSmokeMain.check(cond(), msg)
        }
        SlowBackendURLProtocol.reset()
        SlowBackendURLProtocol.holdLocalOnlySwitch = true

        let controller = DesktopController()
        let urlCfg = URLSessionConfiguration.ephemeral
        urlCfg.protocolClasses = [SlowBackendURLProtocol.self]
        controller.session = URLSession(configuration: urlCfg)
        controller.port = 19876
        controller.ownerToken = "YOUR_OWNER_TOKEN"
        controller.agentToken = "YOUR_AGENT_TOKEN"
        controller.speechToken = "YOUR_SPEECH_TOKEN"
        controller.activeMeeting = "mtg-desktop-1"
        controller.activeEpoch = "ep-desktop-1"
        controller.activeInput = "live"

        let dummyHelper = Process()
        dummyHelper.executableURL = URL(fileURLWithPath: "/bin/sleep")
        dummyHelper.arguments = ["5"]
        try dummyHelper.run()
        controller.helper = dummyHelper

        let helperPipe = Pipe()
        controller.helperInput = helperPipe.fileHandleForWriting
        defer {
            controller.closing = true
            if dummyHelper.isRunning { dummyHelper.terminate() }
            controller.helper = nil
            try? helperPipe.fileHandleForWriting.close()
            try? helperPipe.fileHandleForReading.close()
        }

        // Trigger switchToLocalOnly while backend /local-only HTTP response is parked!
        controller.switchToLocalOnly(meetingID: "mtg-desktop-1")

        // Immediately (0 await!) check helper pipe & DesktopController state:
        try helperPipe.fileHandleForWriting.close()
        controller.helperInput = nil
        let helperBytes = helperPipe.fileHandleForReading.readDataToEndOfFile()
        let helperCmdText = String(decoding: helperBytes, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        let helperCmd = try JSONSerialization.jsonObject(with: Data(helperCmdText.utf8)) as? [String: Any]
        check(helperCmd?["command"] as? String == "switch_to_local_only"
              && helperCmd?["meeting_id"] as? String == "mtg-desktop-1"
              && helperCmd?["capture_epoch"] as? String == "ep-desktop-1",
              "DesktopHost must write switch_to_local_only to AudioHelper pipe synchronously before HTTP completes: \(helperCmdText)")

        check(controller.localOnlySwitchState?["state"] as? String == "stopping_external"
              && controller.localOnlySwitchState?["label"] as? String == "正在停止外部处理",
              "State before receipt must remain stopping_external, got \(String(describing: controller.localOnlySwitchState))")

        // Even after yielding while backend HTTP is still parked and no receipt has arrived, state stays stopping_external:
        try await Task.sleep(for: .milliseconds(25))
        check(controller.localOnlySwitchState?["state"] as? String == "stopping_external",
              "State must stay stopping_external while awaiting native receipt")

        // Release parked backend /local-only response; still no native receipt -> still stopping_external!
        SlowBackendURLProtocol.holdLocalOnlySwitch = false
        SlowBackendURLProtocol.releaseParkedResponses()
        try await Task.sleep(for: .milliseconds(25))
        check(controller.localOnlySwitchState?["state"] as? String == "stopping_external",
              "Backend HTTP /local-only alone must NEVER mark local_only before native receipt arrives")

        // Unverified native receipt (buffer_cleared == false) -> must enter pending_verification ("停止状态待核实"):
        let unverifiedLine = try JSONSerialization.data(withJSONObject: [
            "type": "speech.local_only_receipt",
            "meeting_id": "mtg-desktop-1",
            "capture_epoch": "ep-desktop-1",
            "cloud_stopped": true,
            "buffer_cleared": false,
            "fallback_provider": "qwen_local",
        ])
        controller.audioLine(unverifiedLine)
        check(controller.localOnlySwitchState?["state"] as? String == "pending_verification"
              && controller.localOnlySwitchState?["label"] as? String == "停止状态待核实",
              "Unverified receipt must mark pending_verification, got \(String(describing: controller.localOnlySwitchState))")

        // Verified native receipt arrives while backend /local-only/receipt is held:
        // MUST stay stopping_external (zero premature local_only flash!) until backend confirms 200!
        SlowBackendURLProtocol.holdLocalOnlyReceipt = true
        let verifiedLine = try JSONSerialization.data(withJSONObject: [
            "type": "speech.local_only_receipt",
            "meeting_id": "mtg-desktop-1",
            "capture_epoch": "ep-desktop-1",
            "cloud_stopped": true,
            "buffer_cleared": true,
            "fallback_provider": "qwen_local",
        ])
        controller.audioLine(verifiedLine)
        check(controller.localOnlySwitchState?["state"] as? String == "stopping_external"
              && controller.localOnlySwitchState?["cloud_stopped"] as? Bool == true
              && controller.localOnlySwitchState?["buffer_cleared"] as? Bool == true,
              "Must remain stopping_external while awaiting backend receipt ACK, got \(String(describing: controller.localOnlySwitchState))")
        try await Task.sleep(for: .milliseconds(25))
        check(controller.localOnlySwitchState?["state"] as? String == "stopping_external",
              "Must STILL remain stopping_external before backend receipt HTTP returns")

        SlowBackendURLProtocol.holdLocalOnlyReceipt = false
        SlowBackendURLProtocol.releaseParkedResponses()
        try await Task.sleep(for: .milliseconds(30))
        check(controller.localOnlySwitchState?["state"] as? String == "local_only"
              && controller.localOnlySwitchState?["label"] as? String == "仅本机"
              && controller.localOnlySwitchState?["fallback_provider"] as? String == "qwen_local",
              "After backend receipt 200 ACK, state must transition to local_only, got \(String(describing: controller.localOnlySwitchState))")

        let recorded = SlowBackendURLProtocol.requests
        check(recorded.contains(where: { $0.path == "/live/v2/meetings/mtg-desktop-1/local-only" }),
              "Expected POST /live/v2/meetings/mtg-desktop-1/local-only")
        check(recorded.contains(where: {
            $0.path == "/live/v2/meetings/mtg-desktop-1/local-only/receipt"
                && $0.speechToken == "YOUR_SPEECH_TOKEN"
                && ($0.body["cloud_stopped"] as? Bool == true)
        }), "Expected authenticated POST /local-only/receipt with X-ZSJH-Speech-Token")

        // Backend /local-only/receipt HTTP 500 failure test (failReceiptAck = true):
        // MUST transition directly stopping_external -> pending_verification (receipt_ack_failed) with ZERO local_only flash!
        SlowBackendURLProtocol.failReceiptAck = true
        controller.activeEpoch = "ep-fail-ack"
        let pipeFail = Pipe()
        controller.helperInput = pipeFail.fileHandleForWriting
        defer {
            try? pipeFail.fileHandleForWriting.close()
            try? pipeFail.fileHandleForReading.close()
        }
        controller.switchToLocalOnly(meetingID: "mtg-desktop-1")
        check(controller.localOnlySwitchState?["state"] as? String == "stopping_external",
              "Expected stopping_external on ep-fail-ack")
        let failAckReceipt = try JSONSerialization.data(withJSONObject: [
            "type": "speech.local_only_receipt",
            "meeting_id": "mtg-desktop-1",
            "capture_epoch": "ep-fail-ack",
            "cloud_stopped": true,
            "buffer_cleared": true,
            "fallback_provider": "qwen_local",
        ])
        controller.audioLine(failAckReceipt)
        check(controller.localOnlySwitchState?["state"] as? String == "stopping_external",
              "Must not flash local_only synchronously before HTTP 500 response")
        try await Task.sleep(for: .milliseconds(35))
        check(controller.localOnlySwitchState?["state"] as? String == "pending_verification"
              && controller.localOnlySwitchState?["reason"] as? String == "receipt_ack_failed",
              "HTTP 500 on /local-only/receipt must transition directly to pending_verification (receipt_ack_failed), got \(String(describing: controller.localOnlySwitchState))")
        SlowBackendURLProtocol.failReceiptAck = false

        // Watchdog timeout test when AudioHelper hangs and never returns a receipt:
        controller.localOnlyWatchdogTimeout = .milliseconds(50)
        controller.activeEpoch = "ep-desktop-timeout"
        let pipe2 = Pipe()
        controller.helperInput = pipe2.fileHandleForWriting
        defer {
            try? pipe2.fileHandleForWriting.close()
            try? pipe2.fileHandleForReading.close()
        }
        controller.switchToLocalOnly(meetingID: "mtg-desktop-1")
        check(controller.localOnlySwitchState?["state"] as? String == "stopping_external", "Expected stopping_external on new epoch")
        try await Task.sleep(for: .milliseconds(90))
        check(controller.localOnlySwitchState?["state"] as? String == "pending_verification"
              && controller.localOnlySwitchState?["label"] as? String == "停止状态待核实",
              "Watchdog timeout without native receipt must degrade to pending_verification, never local_only")

        // Dead helper test with notifyBackend=true: fails closed immediately locally AND syncs verify-timeout to backend!
        SlowBackendURLProtocol.reset()
        if dummyHelper.isRunning { dummyHelper.terminate(); dummyHelper.waitUntilExit() }
        controller.helper = nil
        controller.activeEpoch = "ep-dead-helper"
        controller.switchToLocalOnly(meetingID: "mtg-desktop-1", notifyBackend: true)
        check(controller.localOnlySwitchState?["state"] as? String == "pending_verification"
              && controller.localOnlySwitchState?["reason"] as? String == "helper_unavailable",
              "Dead AudioHelper must immediately enter pending_verification (helper_unavailable)")
        try await Task.sleep(for: .milliseconds(35))
        let deadReqs = SlowBackendURLProtocol.requests
        check(deadReqs.count == 2
              && deadReqs[0].path == "/live/v2/meetings/mtg-desktop-1/local-only"
              && deadReqs[1].path == "/live/v2/meetings/mtg-desktop-1/local-only/verify-timeout"
              && deadReqs[1].body["reason"] as? String == "helper_unavailable"
              && deadReqs[1].body["capture_epoch"] as? String == "ep-dead-helper",
              "Dead AudioHelper must synchronize /local-only then /local-only/verify-timeout (helper_unavailable) to backend, got \(deadReqs)")
        print("PASS 5/5: DesktopHost synchronous pipe cutover, zero-flash backend ACK gate, failReceiptAck, watchdog timeout, and dead-helper backend sync verified.")
    }
}
SWIFT

"${ZSJH_PYTHON:-python3}" - "$task_native_dir" "$task_fixture_dir" <<'PY'
from pathlib import Path
import sys

native, fixture = map(Path, sys.argv[1:])
source = (native / 'Sources/DesktopHost/DesktopHost.swift').read_text()
marker = '\n@main\nstruct DesktopHostMain {'
assert source.count(marker) == 1, 'Cannot isolate DesktopHost entry point'
source = source.split(marker)[0].replace('import AudioCore\n', '')

helper = (native / 'Sources/AudioHelper/AudioHelper.swift').read_text()
assert helper.count('struct AudioHelperMain {') == 1, 'Cannot isolate AudioHelper entry point'
helper = helper.split('@main')[0].replace('import AudioCore', '')
assert helper.count('let core = AudioCore()') == 1 and helper.count('includedProcessID: command.processID,') == 1
helper = helper.replace('let core = AudioCore()', 'let core = AudioCore(makeSource: { _, _ in fixtureHelperSource })')
helper = helper.replace('includedProcessID: command.processID,', 'transcribe: false, includedProcessID: command.processID,')

smoke_body = (fixture / 'LocalOnlyStopSmokeBody.swift').read_text()
(fixture / 'LocalOnlyStopFixture.swift').write_text(
    '@testable import AudioCore\n' + source + '\n' + helper + '\n' + smoke_body
)
PY

vera_build_cached_bin "LocalOnlyStopSmoke" 1 "" "" \
  --objs "$VERA_RELEASE_OBJ" "$VERA_UPDATE_PKG_OBJ" "$VERA_UPDATE_INST_OBJ" \
         "$VERA_ORIG_STAGE_OBJ" "$VERA_SPEAKER_VAULT_OBJ" "$VERA_SPEAKER_MATCHER_OBJ" "$coord_obj" \
  --compile "$task_fixture_dir/LocalOnlyStopFixture.swift" \
  --peers "$dh/VeraRelease.swift" "$dh/VeraUpdatePackage.swift" "$dh/VeraUpdateInstaller.swift" \
          "$dh/OriginalSaveStaging.swift" "$dh/SpeakerVault.swift" "$dh/SpeakerMatcher.swift" \
          "$dh/SpeakerLocalCoordinator.swift"

chmod +x "$task_native_dir/scripts/test-speech-local-only-stop.sh" 2>/dev/null || true

VERA_WORKBENCH_STATE_DIR="$task_fixture_dir/state" \
VERA_WORKBENCH_OUTPUT_ROOT="$task_fixture_dir/output" \
  "$VERA_CACHED_BIN" "$@"
