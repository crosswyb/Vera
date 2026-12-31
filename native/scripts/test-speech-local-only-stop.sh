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
private final class LocalOnlyStubAudioSource: TimestampedAudioSource {
    var onAudio: ((AVAudioPCMBuffer) -> Void)?
    var onTimedAudio: ((AVAudioPCMBuffer, AudioCaptureTiming) -> Void)?
    var onRateChange: (() -> Void)?
    var onFailure: ((String) -> Void)?
    private(set) var active = false
    func start() throws { active = true }
    func stop() { active = false }
    func push(_ buffer: AVAudioPCMBuffer) {
        guard active else { return }
        if let onTimedAudio {
            onTimedAudio(buffer, .init(firstSampleHostTime: nil))
        } else {
            onAudio?(buffer)
        }
    }
    func pushTimed(_ buffer: AVAudioPCMBuffer, hostTime: UInt64 = mach_absolute_time()) {
        guard active else { return }
        deliver(buffer, hostTime: hostTime)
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
    var failFirstSend = false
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
        if failFirstSend {
            failFirstSend = false
            throw URLError(.networkConnectionLost)
        }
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

private final class SlowBackendURLProtocol: URLProtocol {
    private static let lock = NSLock()
    nonisolated(unsafe) static var holdLocalOnlySwitch = false
    nonisolated(unsafe) static var holdLocalOnlyReceipt = false
    nonisolated(unsafe) static var holdLocalOnlyStatusGet = false
    nonisolated(unsafe) static var failReceiptAck = false
    nonisolated(unsafe) static var failSpeechSession = false
    nonisolated(unsafe) static var failLocalOnlyStatusGet = false
    nonisolated(unsafe) static var mockBackendLocalOnlyActive = true
    nonisolated(unsafe) static var mockBackendCloudAudioResumed = false
    nonisolated(unsafe) static var mockBackendCloudAudioResumeGen = 0
    nonisolated(unsafe) private static var recordedRequests: [(method: String, path: String, speechToken: String?, body: [String: Any])] = []
    nonisolated(unsafe) private static var parkedClients: [(URLProtocol, URLProtocolClient, URLResponse, Data)] = []

    static func reset() {
        lock.lock()
        holdLocalOnlySwitch = false
        holdLocalOnlyReceipt = false
        holdLocalOnlyStatusGet = false
        failReceiptAck = false
        failSpeechSession = false
        failLocalOnlyStatusGet = false
        mockBackendLocalOnlyActive = true
        mockBackendCloudAudioResumed = false
        mockBackendCloudAudioResumeGen = 0
        recordedRequests.removeAll()
        parkedClients.removeAll()
        lock.unlock()
    }

    static var requests: [(method: String, path: String, speechToken: String?, body: [String: Any])] {
        lock.lock()
        defer { lock.unlock() }
        return recordedRequests
    }

    static var parkedCount: Int {
        lock.lock()
        defer { lock.unlock() }
        return parkedClients.count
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
        let method = request.httpMethod ?? "GET"
        let rawBody = Self.readBody(request)
        let parsed = (try? JSONSerialization.jsonObject(with: rawBody) as? [String: Any]) ?? [:]
        let token = request.value(forHTTPHeaderField: "X-ZSJH-Speech-Token")

        Self.lock.lock()
        Self.recordedRequests.append((method: method, path: path, speechToken: token, body: parsed))
        let shouldHoldLocalOnlyGet = Self.holdLocalOnlyStatusGet && method == "GET" && path.hasSuffix("/local-only")
        let shouldHold = (Self.holdLocalOnlySwitch && method == "POST" && path.hasSuffix("/local-only"))
            || (Self.holdLocalOnlyReceipt && path.hasSuffix("/local-only/receipt"))
            || shouldHoldLocalOnlyGet
        let shouldFailReceipt = Self.failReceiptAck && path.hasSuffix("/local-only/receipt")
        let shouldFailSpeechSession = Self.failSpeechSession && path.hasSuffix("/speech-session")
        let shouldFailLocalOnlyGet = Self.failLocalOnlyStatusGet && method == "GET" && path.hasSuffix("/local-only")
        let backendActive = Self.mockBackendLocalOnlyActive
        let backendCloudResumed = Self.mockBackendCloudAudioResumed
        let backendCloudGen = Self.mockBackendCloudAudioResumeGen
        if method == "POST" && path.hasSuffix("/local-only") {
            Self.mockBackendLocalOnlyActive = true
        }
        Self.lock.unlock()

        if shouldFailLocalOnlyGet {
            let resp = HTTPURLResponse(url: url, statusCode: 500, httpVersion: "HTTP/1.1", headerFields: ["Content-Type": "application/json"])!
            let errData = Data(#"{"error":"local-only status check failed"}"#.utf8)
            if shouldHoldLocalOnlyGet, let client {
                Self.lock.lock()
                Self.parkedClients.append((self, client, resp, errData))
                Self.lock.unlock()
                return
            }
            client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: errData)
            client?.urlProtocolDidFinishLoading(self)
            return
        }
        if shouldFailReceipt {
            let resp = HTTPURLResponse(url: url, statusCode: 500, httpVersion: "HTTP/1.1", headerFields: nil)!
            client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: Data(#"{"error":"receipt failed"}"#.utf8))
            client?.urlProtocolDidFinishLoading(self)
            return
        }

        if shouldFailSpeechSession {
            let resp = HTTPURLResponse(url: url, statusCode: 409, httpVersion: "HTTP/1.1",
                                       headerFields: ["Content-Type": "application/json"])!
            client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: Data(#"{"error":"speech session rejected"}"#.utf8))
            client?.urlProtocolDidFinishLoading(self)
            return
        }

        let payload: String
        if path.hasSuffix("/local-only/receipt") {
            let ok = (parsed["cloud_stopped"] as? Bool == true) && (parsed["buffer_cleared"] as? Bool == true)
            let state = ok ? "local_only" : "pending_verification"
            payload = #"{"active":true,"state":"\#(state)","verified":\#(ok ? "true" : "false")}"#
        } else if path.hasSuffix("/speech-session") {
            payload = #"{"provider":"dashscope","endpoint":"wss://dashscope.aliyuncs.com/api-ws/v1/inference","model":"fun-asr-realtime","api_key":"YOUR_SYNTHETIC_API_KEY","revision":1,"fallback_to_apple":true,"lease_seconds":30.0}"#
        } else if path.hasSuffix("/speech-session/lease") {
            payload = #"{"lease_seconds":30.0}"#
        } else if path.hasSuffix("/speech-authorization") {
            payload = #"{"state":"revoked","version":2}"#
        } else if method == "GET" && path.hasSuffix("/local-only") {
            let st = backendActive ? "local_only" : "restored_external"
            payload = #"{"active":\#(backendActive ? "true" : "false"),"state":"\#(st)","verified":true,"cloud_audio_resumed":\#(backendCloudResumed ? "true" : "false"),"cloud_audio_resume_gen":\#(backendCloudGen)}"#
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

private final class LockedDataBuffer: @unchecked Sendable {
    private let lock = NSLock()
    private var raw = Data()
    func append(_ chunk: Data) { lock.withLock { raw.append(chunk) } }
    func snapshot() -> Data { lock.withLock { raw } }
    func utf8String() -> String { lock.withLock { String(decoding: raw, as: UTF8.self) } }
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

@MainActor
@discardableResult
private func waitUntil(
    timeout: Duration = .seconds(2),
    poll: Duration = .milliseconds(10),
    _ condition: () -> Bool
) async throws -> Bool {
    if condition() { return true }
    let deadline = ContinuousClock.now.advanced(by: timeout)
    while ContinuousClock.now < deadline {
        try await Task.sleep(for: poll)
        if condition() { return true }
    }
    return condition()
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

        // Send 1 full 3200B packet (100 ms) so sentMS = 100, emit an open cloud interim,
        // then pause socket sends and queue 5600B so pending buffer holds unsent PCM bytes.
        try recog.append(Data(repeating: 1, count: 3200))
        try await waitUntil { socket.sentPCMBytes == 3200 }
        check(socket.sentPCMBytes == 3200, "Expected first 3200B packet sent, got \(socket.sentPCMBytes)")

        try socket.emitServer(event: "result-generated", sentence: [
            "sentence_id": 1, "begin_time": 0, "end_time": 100,
            "text": "云端未定稿片段", "sentence_end": false,
        ])
        try await waitUntil { changes.last?.type == "transcript.interim" }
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
        print("PASS 1/9: DashScopeRecognition synchronous cloud stop & PCM buffer clear verified.")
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
        try await waitUntil { recog.isCloudTaskStartedForTesting }

        // Feed 10 chunks x 100ms = 1000ms of voiced speech to cloud.
        for _ in 0..<10 {
            recog.receive(makeSinePCM(amplitude: 0.18), voiced: true)
        }
        try await waitUntil { socket.sentPCMBytes >= 16_000 }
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
        try await waitUntil {
            changes.contains(where: { $0.change.type == "transcript.final" })
                && changes.contains(where: { $0.change.type == "transcript.interim" && $0.change.segmentID.hasSuffix("-ds2") })
        }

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
        print("PASS 2/9: LiveCaptureRecognition synchronous block + qwen_local seamless boundary hot-takeover verified.")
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
        print("PASS 3/9: local_asr_unavailable fallback & pre-fenced epoch zero-cloud guarantee verified.")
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

        let outBox = LockedDataBuffer()
        outPipe.fileHandleForReading.readabilityHandler = { handle in
            let chunk = handle.availableData
            guard !chunk.isEmpty else { return }
            outBox.append(chunk)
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
        await helperHost.startTask?.value
        try await waitUntil { helperHost.core.state == "running" }

        let switchCmd: [String: Any] = [
            "command": "switch_to_local_only",
            "meeting_id": "mtg-helper-1",
            "capture_epoch": "ep-helper-1",
            "preferred_local_provider": "none",
            "fallback_to_apple": false,
        ]
        let switchLine = String(data: try JSONSerialization.data(withJSONObject: switchCmd), encoding: .utf8)!
        helperHost.dispatch(switchLine)
        try await waitUntil {
            outBox.utf8String().contains("speech.local_only_receipt")
        }
        await helperHost.writer.flush()
        await helperHost.core.stop(graceful: false)
        await helperHost.writer.flush()

        fflush(stdout)
        dup2(savedStdout, STDOUT_FILENO)
        outPipe.fileHandleForReading.readabilityHandler = nil
        try? outPipe.fileHandleForWriting.close()
        outBox.append(outPipe.fileHandleForReading.readDataToEndOfFile())
        let captured = outBox.snapshot()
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
        print("PASS 4/9: AudioHelper JSONL switch_to_local_only command & structured receipt verified.")
    }

    // 6. Dual-track (system + microphone) simultaneous cloud DashScope -> switchEpochToLocalOnly qwen_local hot-takeover:
    //    - Instant synchronous socket close on BOTH tracks (0 await), retracting open cloud interims on both tracks.
    //    - Independent per-track confirmedThroughMS / replayFloor boundaries (500ms on system vs 800ms on microphone)
    //      replayed seamlessly with zero duplicate and zero dropped speech.
    //    - Deduplicated single Qwen warmup & zero Qwen lease leak on finish.
    //    - Fail-closed multi-track receipt aggregation: if any track fails cloudStopped or bufferCleared, epoch receipt is unverified.
    private static func testDualTrackSimultaneousQwenHotTakeoverAndReceiptAggregation() async throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("vera-lo-dual-" + UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }

        let cfg = try cloudSpeechConfig(fallbackToApple: true)
        var sysSockets: [LocalOnlyFixtureSocket] = []
        var micSockets: [LocalOnlyFixtureSocket] = []
        var sysQwenFrames: [AVAudioFramePosition] = []
        var micQwenFrames: [AVAudioFramePosition] = []
        var sysChanges: [(change: TranscriptChange, provider: String)] = []
        var micChanges: [(change: TranscriptChange, provider: String)] = []

        let sysRecog = LiveCaptureRecognition(
            config: AudioConfig(meetingID: "mtg-dual-hot", sources: [.system], recordingDirectory: dir, captureEpoch: "ep-dual-1"),
            speech: cfg,
            lease: SpeechLease(seconds: 25),
            makeSocket: { _ in let s = LocalOnlyFixtureSocket(); sysSockets.append(s); return s },
            transcribeQwen: { req in
                let wav = try AVAudioFile(forReading: req.audioURL)
                sysQwenFrames.append(wav.length)
                return "系统轨本机热接管定稿"
            },
            onEvent: { _, _, _, _, _, _ in },
            onChange: { change, provider in sysChanges.append((change, provider)) }
        )
        let micRecog = LiveCaptureRecognition(
            config: AudioConfig(meetingID: "mtg-dual-hot", sources: [.microphone], recordingDirectory: dir, captureEpoch: "ep-dual-1"),
            speech: cfg,
            lease: SpeechLease(seconds: 25),
            makeSocket: { _ in let s = LocalOnlyFixtureSocket(); micSockets.append(s); return s },
            transcribeQwen: { req in
                let wav = try AVAudioFile(forReading: req.audioURL)
                micQwenFrames.append(wav.length)
                return "麦克风本机热接管定稿"
            },
            onEvent: { _, _, _, _, _, _ in },
            onChange: { change, provider in micChanges.append((change, provider)) }
        )

        sysRecog.start()
        micRecog.start()
        check(sysSockets.count == 1 && micSockets.count == 1, "Expected 1 cloud socket per track")
        let sysSocket = sysSockets[0]
        let micSocket = micSockets[0]
        await sysSocket.waitForRunTask()
        await micSocket.waitForRunTask()
        try await waitUntil { sysRecog.isCloudTaskStartedForTesting && micRecog.isCloudTaskStartedForTesting }

        // Feed 14 chunks x 100ms = 1400ms to both tracks simultaneously.
        for _ in 0..<14 {
            sysRecog.receive(makeSinePCM(amplitude: 0.19), voiced: true)
            micRecog.receive(makeSinePCM(amplitude: 0.21), voiced: true)
        }
        try await waitUntil { sysSocket.sentPCMBytes >= 16_000 && micSocket.sentPCMBytes >= 16_000 }
        let sysBytesBefore = sysSocket.sentPCMBytes
        let micBytesBefore = micSocket.sentPCMBytes
        check(sysBytesBefore >= 16_000 && micBytesBefore >= 16_000, "Both tracks must stream initial PCM to cloud")

        // Asymmetric confirmed boundaries + open cloud interims on BOTH tracks:
        // System: confirmed [0..500ms], open interim [500..900ms].
        try sysSocket.emitServer(event: "result-generated", sentence: [
            "sentence_id": 1, "begin_time": 0, "end_time": 500,
            "text": "系统已确认五百毫秒", "sentence_end": true,
        ])
        try sysSocket.emitServer(event: "result-generated", sentence: [
            "sentence_id": 2, "begin_time": 500, "end_time": 900,
            "text": "系统未定稿草稿", "sentence_end": false,
        ])
        // Microphone: confirmed [0..800ms], open interim [800..1150ms].
        try micSocket.emitServer(event: "result-generated", sentence: [
            "sentence_id": 1, "begin_time": 0, "end_time": 800,
            "text": "麦克风已确认八百毫秒", "sentence_end": true,
        ])
        try micSocket.emitServer(event: "result-generated", sentence: [
            "sentence_id": 2, "begin_time": 800, "end_time": 1150,
            "text": "麦克风未定稿草稿", "sentence_end": false,
        ])
        try await waitUntil {
            sysChanges.contains(where: { $0.change.type == "transcript.final" })
                && sysChanges.contains(where: { $0.change.type == "transcript.interim" && $0.change.segmentID.hasSuffix("-ds2") })
                && micChanges.contains(where: { $0.change.type == "transcript.final" })
                && micChanges.contains(where: { $0.change.type == "transcript.interim" && $0.change.segmentID.hasSuffix("-ds2") })
        }

        // Phase 1: Synchronous dual-track instant cutover (0 await).
        let syncDual = LiveCaptureRecognition.blockCloudImmediately(meetingID: "mtg-dual-hot", captureEpoch: "ep-dual-1")
        check(syncDual.matchedCount == 2 && syncDual.cloudStopped && syncDual.bufferCleared,
              "Expected synchronous dual-track blockCloudImmediately to stop & clear 2 tracks: \(syncDual)")
        check(sysSocket.closed && micSocket.closed && !sysRecog.isCloudActiveForTesting && !micRecog.isCloudActiveForTesting,
              "Both cloud sockets must close synchronously")
        check(!sysSocket.actions.contains("finish-task") && !micSocket.actions.contains("finish-task"),
              "Neither track may send finish-task to cloud on cutover")
        check(sysChanges.contains(where: { $0.change.type == "transcript.retracted" && $0.change.segmentID.hasSuffix("-ds2") }),
              "System open cloud interim must be retracted immediately")
        check(micChanges.contains(where: { $0.change.type == "transcript.retracted" && $0.change.segmentID.hasSuffix("-ds2") }),
              "Microphone open cloud interim must be retracted immediately")

        // Feed 2 more chunks (1400..1600ms) on both tracks before async takeover completes -> 0 bytes to cloud!
        for _ in 0..<2 {
            sysRecog.receive(makeSinePCM(amplitude: 0.19), voiced: true)
            micRecog.receive(makeSinePCM(amplitude: 0.21), voiced: true)
        }
        check(sysSocket.sentPCMBytes == sysBytesBefore && micSocket.sentPCMBytes == micBytesBefore,
              "Zero bytes allowed to cloud on either track after synchronous cutover")

        // Phase 2: Concurrent dual-track hot-takeover to qwen_local.
        let acquiredLeases = AtomicCounter()
        let releasedLeases = AtomicCounter()
        let warmupCalls = AtomicCounter()
        let dualReceipt = await LiveCaptureRecognition.switchEpochToLocalOnly(
            meetingID: "mtg-dual-hot",
            captureEpoch: "ep-dual-1",
            hooks: LocalHotTakeoverHooks(
                preferredLocalProvider: "qwen_local",
                allowAppleFallback: true,
                hotwords: ["星桥"],
                checkQwenReady: { true },
                checkAppleStatus: { _ in "downloadable" },
                warmupQwen: { warmupCalls.increment() },
                acquireQwenLease: { acquiredLeases.increment(); return UUID() },
                releaseQwenLease: { _ in releasedLeases.increment() }
            )
        )
        try await waitUntil { acquiredLeases.value == 2 && warmupCalls.value == 1 }
        check(dualReceipt == LocalOnlySwitchReceipt(
            meetingID: "mtg-dual-hot",
            captureEpoch: "ep-dual-1",
            cloudStopped: true,
            bufferCleared: true,
            fallbackProvider: "qwen_local"
        ), "Unexpected dual-track receipt: \(dualReceipt)")
        check(acquiredLeases.value == 2 && warmupCalls.value == 1,
              "Expected 2 track leases and 1 deduplicated warmup, got leases=\(acquiredLeases.value) warmups=\(warmupCalls.value)")

        // Graceful stop drains independent per-track replay boundaries:
        // System: [500..1600ms] = 1100ms = 17,600 samples at 16 kHz.
        // Microphone: [800..1600ms] = 800ms = 12,800 samples at 16 kHz.
        await sysRecog.finish(graceful: true, deadline: ContinuousClock.now.advanced(by: .seconds(2)))
        await micRecog.finish(graceful: true, deadline: ContinuousClock.now.advanced(by: .seconds(2)))
        try await waitUntil { sysQwenFrames == [17_600] && micQwenFrames == [12_800] && releasedLeases.value == 2 }

        check(sysQwenFrames == [17_600], "System track must replay exact [500..1600ms] (17,600 samples), got \(sysQwenFrames)")
        check(micQwenFrames == [12_800], "Microphone track must replay exact [800..1600ms] (12,800 samples), got \(micQwenFrames)")
        let sysFinals = sysChanges.filter { $0.change.type == "transcript.final" }
        let micFinals = micChanges.filter { $0.change.type == "transcript.final" }
        check(sysFinals.count == 2 && sysFinals[0].change.endMS == 500 && sysFinals[1].change.startMS == 500 && sysFinals[1].change.endMS == 1600,
              "System track finals must stitch seamlessly at 500ms..1600ms, got \(sysFinals)")
        check(micFinals.count == 2 && micFinals[0].change.endMS == 800 && micFinals[1].change.startMS == 800 && micFinals[1].change.endMS == 1600,
              "Microphone track finals must stitch seamlessly at 800ms..1600ms, got \(micFinals)")
        check(releasedLeases.value == 2 && !sysRecog.hasActiveQwenLeaseForTesting && !micRecog.hasActiveQwenLeaseForTesting,
              "All Qwen live leases must be released with 0 leak, released=\(releasedLeases.value)")

        // Subtest 6b: Fail-closed multi-track receipt aggregation if 1 of 2 tracks fails bufferCleared.
        let partSys = LiveCaptureRecognition(
            config: AudioConfig(meetingID: "mtg-dual-partial", sources: [.system], recordingDirectory: dir, captureEpoch: "ep-dual-partial"),
            speech: cfg, lease: SpeechLease(seconds: 25),
            makeSocket: { _ in LocalOnlyFixtureSocket() },
            onEvent: { _, _, _, _, _, _ in }, onChange: { _, _ in }
        )
        let partMic = LiveCaptureRecognition(
            config: AudioConfig(meetingID: "mtg-dual-partial", sources: [.microphone], recordingDirectory: dir, captureEpoch: "ep-dual-partial"),
            speech: cfg, lease: SpeechLease(seconds: 25),
            makeSocket: { _ in LocalOnlyFixtureSocket() },
            onEvent: { _, _, _, _, _, _ in }, onChange: { _, _ in }
        )
        partSys.start()
        partMic.start()
        var partialHooks = LocalHotTakeoverHooks(
            checkQwenReady: { false },
            checkAppleStatus: { _ in "downloadable" }
        )
        partialHooks.simulatedTrackStopOverrideForTesting = { src in
            src == .microphone ? (cloudStopped: true, bufferCleared: false) : nil
        }
        let partialReceipt = await LiveCaptureRecognition.switchEpochToLocalOnly(
            meetingID: "mtg-dual-partial",
            captureEpoch: "ep-dual-partial",
            hooks: partialHooks
        )
        check(partialReceipt.cloudStopped == true && partialReceipt.bufferCleared == false && !partialReceipt.isVerified,
              "Multi-track receipt must fail closed if any single track fails bufferCleared, got \(partialReceipt)")
        await partSys.finish(graceful: false, deadline: ContinuousClock.now.advanced(by: .milliseconds(200)))
        await partMic.finish(graceful: false, deadline: ContinuousClock.now.advanced(by: .milliseconds(200)))
        print("PASS 6/9: Dual-track (system + microphone) simultaneous qwen_local hot-takeover, asymmetric replay continuity, zero lease leak, and fail-closed receipt aggregation verified.")
    }

    static func main() async throws {
        try await testDashScopeImmediateStopAndBufferClear()
        try await testLiveCaptureQwenHotTakeoverAndBoundaryContinuity()
        try await testUnavailableLocalFallbackAndPrefencedEpoch()
        try await testAudioHelperSwitchCommandReceipt()
        try await DesktopController.runLocalOnlyDesktopHostSmoke()
        try await testDualTrackSimultaneousQwenHotTakeoverAndReceiptAggregation()
        try await DesktopController.runReverifyLocalOnlyRecoverySmoke()
        try await DesktopController.runResumeFromLocalOnlyZeroReplaySmoke()
        try await DesktopController.runLateStaleReceiptIsolationSmoke()
        print("LocalOnlyStopSmoke passed: all 9 native stop, dual-track hot-takeover, reverify, zero-replay resume, stale-receipt isolation, and receipt-gate checks green.")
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

        let expectedKeys: Set<String> = [
            "meetingId", "captureEpoch", "state", "label",
            "cloudStopped", "bufferCleared", "fallbackProvider", "reason",
        ]
        check(Set((controller.localOnlySwitchState ?? [:]).keys) == expectedKeys,
              "localOnlySwitch must publish exact camelCase schema keys, got \(String(describing: controller.localOnlySwitchState?.keys))")
        check(controller.localOnlySwitchState?["meetingId"] as? String == "mtg-desktop-1"
              && controller.localOnlySwitchState?["captureEpoch"] as? String == "ep-desktop-1"
              && controller.localOnlySwitchState?["state"] as? String == "stopping_external"
              && controller.localOnlySwitchState?["label"] as? String == "正在停止外部处理",
              "State before receipt must remain stopping_external, got \(String(describing: controller.localOnlySwitchState))")

        // Even after backend HTTP /local-only arrives and parks while no receipt has arrived, state stays stopping_external:
        try await waitUntil { SlowBackendURLProtocol.parkedCount == 1 }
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
              && controller.localOnlySwitchState?["label"] as? String == "停止状态待核实"
              && controller.localOnlySwitchState?["reason"] as? String == "buffer_not_cleared",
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
              && controller.localOnlySwitchState?["cloudStopped"] as? Bool == true
              && controller.localOnlySwitchState?["bufferCleared"] as? Bool == true,
              "Must remain stopping_external while awaiting backend receipt ACK, got \(String(describing: controller.localOnlySwitchState))")
        try await waitUntil { SlowBackendURLProtocol.parkedCount == 1 }
        try await Task.sleep(for: .milliseconds(25))
        check(controller.localOnlySwitchState?["state"] as? String == "stopping_external",
              "Must STILL remain stopping_external before backend receipt HTTP returns")

        SlowBackendURLProtocol.holdLocalOnlyReceipt = false
        SlowBackendURLProtocol.releaseParkedResponses()
        try await waitUntil { controller.localOnlySwitchState?["state"] as? String == "local_only" }
        check(Set((controller.localOnlySwitchState ?? [:]).keys) == expectedKeys
              && controller.localOnlySwitchState?["state"] as? String == "local_only"
              && controller.localOnlySwitchState?["label"] as? String == "仅本机"
              && controller.localOnlySwitchState?["fallbackProvider"] as? String == "qwen_local"
              && controller.localOnlySwitchState?["reason"] is NSNull,
              "After backend receipt 200 ACK, state must transition to local_only, got \(String(describing: controller.localOnlySwitchState))")

        let recorded = SlowBackendURLProtocol.requests
        check(recorded.contains(where: { $0.method == "POST" && $0.path == "/live/v2/meetings/mtg-desktop-1/local-only" }),
              "Expected POST /live/v2/meetings/mtg-desktop-1/local-only")
        check(recorded.contains(where: {
            $0.path == "/live/v2/meetings/mtg-desktop-1/local-only/receipt"
                && $0.speechToken == "YOUR_SPEECH_TOKEN"
                && ($0.body["cloud_stopped"] as? Bool == true)
        }), "Expected authenticated POST /local-only/receipt with X-ZSJH-Speech-Token")

        // Backend /local-only/receipt HTTP 500 failure test (failReceiptAck = true):
        // MUST transition directly stopping_external -> pending_verification (receipt_ack_failed) with ZERO local_only flash!
        SlowBackendURLProtocol.reset()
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
        try await waitUntil {
            controller.localOnlySwitchState?["state"] as? String == "pending_verification"
                && controller.localOnlySwitchState?["reason"] as? String == "receipt_ack_failed"
                && SlowBackendURLProtocol.requests.contains(where: {
                    $0.method == "POST"
                        && $0.path == "/live/v2/meetings/mtg-desktop-1/local-only"
                        && ($0.body["capture_epoch"] as? String == "ep-fail-ack")
                })
                && SlowBackendURLProtocol.requests.contains(where: {
                    $0.method == "POST"
                        && $0.path == "/live/v2/meetings/mtg-desktop-1/local-only/receipt"
                        && ($0.body["capture_epoch"] as? String == "ep-fail-ack")
                })
        }
        check(controller.localOnlySwitchState?["state"] as? String == "pending_verification"
              && controller.localOnlySwitchState?["reason"] as? String == "receipt_ack_failed",
              "HTTP 500 on /local-only/receipt must transition directly to pending_verification (receipt_ack_failed), got \(String(describing: controller.localOnlySwitchState))")
        SlowBackendURLProtocol.failReceiptAck = false

        // Watchdog timeout test when AudioHelper hangs and never returns a receipt:
        // Drain BOTH POST /local-only AND POST /local-only/verify-timeout (native_receipt_timeout) BEFORE resetting URLProtocol!
        SlowBackendURLProtocol.reset()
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
        try await waitUntil {
            controller.localOnlySwitchState?["state"] as? String == "pending_verification"
                && SlowBackendURLProtocol.requests.contains(where: {
                    $0.method == "POST"
                        && $0.path == "/live/v2/meetings/mtg-desktop-1/local-only"
                        && ($0.body["capture_epoch"] as? String == "ep-desktop-timeout")
                })
                && SlowBackendURLProtocol.requests.contains(where: {
                    $0.method == "POST"
                        && $0.path == "/live/v2/meetings/mtg-desktop-1/local-only/verify-timeout"
                        && ($0.body["reason"] as? String == "native_receipt_timeout")
                        && ($0.body["capture_epoch"] as? String == "ep-desktop-timeout")
                })
        }
        check(controller.localOnlySwitchState?["state"] as? String == "pending_verification"
              && controller.localOnlySwitchState?["label"] as? String == "停止状态待核实",
              "Watchdog timeout without native receipt must degrade to pending_verification, never local_only")
        check(SlowBackendURLProtocol.requests.contains(where: {
            $0.method == "POST"
                && $0.path == "/live/v2/meetings/mtg-desktop-1/local-only/verify-timeout"
                && ($0.body["reason"] as? String == "native_receipt_timeout")
                && ($0.body["capture_epoch"] as? String == "ep-desktop-timeout")
        }), "Watchdog timeout must deliver POST /local-only/verify-timeout (native_receipt_timeout) for ep-desktop-timeout")

        // Dead helper test with notifyBackend=true: fails closed immediately locally AND syncs verify-timeout to backend!
        SlowBackendURLProtocol.reset()
        if dummyHelper.isRunning { dummyHelper.terminate(); dummyHelper.waitUntilExit() }
        controller.helper = nil
        controller.activeEpoch = "ep-dead-helper"
        controller.switchToLocalOnly(meetingID: "mtg-desktop-1", notifyBackend: true)
        check(controller.localOnlySwitchState?["state"] as? String == "pending_verification"
              && controller.localOnlySwitchState?["reason"] as? String == "helper_unavailable",
              "Dead AudioHelper must immediately enter pending_verification (helper_unavailable)")
        try await waitUntil { SlowBackendURLProtocol.requests.count >= 2 }
        let deadReqs = SlowBackendURLProtocol.requests
        check(deadReqs.count == 2
              && deadReqs[0].path == "/live/v2/meetings/mtg-desktop-1/local-only"
              && deadReqs[1].path == "/live/v2/meetings/mtg-desktop-1/local-only/verify-timeout"
              && deadReqs[1].body["reason"] as? String == "helper_unavailable"
              && deadReqs[1].body["capture_epoch"] as? String == "ep-dead-helper",
              "Dead AudioHelper must synchronize /local-only then /local-only/verify-timeout (helper_unavailable) to backend, got \(deadReqs)")
        print("PASS 5/9: DesktopHost synchronous pipe cutover, camelCase schema, zero-flash backend ACK gate, failReceiptAck, watchdog timeout, and dead-helper backend sync verified.")
    }

    // 7. DesktopController.reverifyLocalOnly ("重新核实"):
    //    - Re-queries AudioHelper with reverify_local_only when in pending_verification.
    //    - Remains stopping_external while awaiting receipt + backend 200 ACK, degrading back to pending_verification on HTTP failure,
    //      and transitioning to local_only ONLY after verified native receipt + backend 200 ACK.
    fileprivate static func runReverifyLocalOnlyRecoverySmoke() async throws {
        let check: (@autoclosure () -> Bool, String) -> Void = { cond, msg in
            LocalOnlyStopSmokeMain.check(cond(), msg)
        }
        SlowBackendURLProtocol.reset()

        let controller = DesktopController()
        let urlCfg = URLSessionConfiguration.ephemeral
        urlCfg.protocolClasses = [SlowBackendURLProtocol.self]
        controller.session = URLSession(configuration: urlCfg)
        controller.port = 19877
        controller.ownerToken = "YOUR_OWNER_TOKEN"
        controller.agentToken = "YOUR_AGENT_TOKEN"
        controller.speechToken = "YOUR_SPEECH_TOKEN"
        controller.activeMeeting = "mtg-reverify-1"
        controller.activeEpoch = "ep-reverify-1"
        controller.activeInput = "live"

        let dummyHelper = Process()
        dummyHelper.executableURL = URL(fileURLWithPath: "/bin/sleep")
        dummyHelper.arguments = ["5"]
        try dummyHelper.run()
        controller.helper = dummyHelper
        defer {
            controller.revokeSpeech()
            controller.closing = true
            if dummyHelper.isRunning { dummyHelper.terminate() }
            controller.helper = nil
        }

        // Seed initial pending_verification state (e.g. previous native_receipt_timeout).
        controller.markLocalOnlyPendingVerification(
            meetingID: "mtg-reverify-1",
            captureEpoch: "ep-reverify-1",
            reason: "native_receipt_timeout",
            notifyBackend: false
        )
        check(controller.localOnlySwitchState?["state"] as? String == "pending_verification",
              "Expected initial pending_verification state")

        // 7a: Reverify when backend /local-only/receipt fails with 500 -> must stay out of local_only!
        SlowBackendURLProtocol.failReceiptAck = true
        let pipe1 = Pipe()
        controller.helperInput = pipe1.fileHandleForWriting
        controller.reverifyLocalOnly(meetingID: "mtg-reverify-1")
        try pipe1.fileHandleForWriting.close()
        controller.helperInput = nil
        let cmd1Raw = String(decoding: pipe1.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let cmd1 = try JSONSerialization.jsonObject(with: Data(cmd1Raw.utf8)) as? [String: Any]
        check(cmd1?["command"] as? String == "reverify_local_only"
              && cmd1?["meeting_id"] as? String == "mtg-reverify-1"
              && cmd1?["capture_epoch"] as? String == "ep-reverify-1"
              && cmd1?["preferred_local_provider"] as? String == "qwen_local",
              "reverifyLocalOnly must send reverify_local_only with preferred_local_provider=qwen_local: \(cmd1Raw)")
        check(controller.localOnlySwitchState?["state"] as? String == "stopping_external",
              "reverifyLocalOnly must enter stopping_external while re-checking")

        let receiptData = try JSONSerialization.data(withJSONObject: [
            "type": "speech.local_only_receipt",
            "meeting_id": "mtg-reverify-1",
            "capture_epoch": "ep-reverify-1",
            "cloud_stopped": true,
            "buffer_cleared": true,
            "fallback_provider": "qwen_local",
        ])
        controller.audioLine(receiptData)
        try await waitUntil {
            controller.localOnlySwitchState?["state"] as? String == "pending_verification"
                && controller.localOnlySwitchState?["reason"] as? String == "receipt_ack_failed"
        }
        check(controller.localOnlySwitchState?["state"] as? String == "pending_verification"
              && controller.localOnlySwitchState?["reason"] as? String == "receipt_ack_failed",
              "Failed backend ACK during reverify must fall back to pending_verification, got \(String(describing: controller.localOnlySwitchState))")

        // 7b: Reverify succeeds only after verified receipt + backend 200 ACK.
        SlowBackendURLProtocol.failReceiptAck = false
        SlowBackendURLProtocol.holdLocalOnlyReceipt = true
        let pipe2 = Pipe()
        controller.helperInput = pipe2.fileHandleForWriting
        defer {
            try? pipe2.fileHandleForWriting.close()
            try? pipe2.fileHandleForReading.close()
        }
        controller.reverifyLocalOnly(meetingID: "mtg-reverify-1")
        controller.audioLine(receiptData)
        try await waitUntil { SlowBackendURLProtocol.parkedCount == 1 }
        check(controller.localOnlySwitchState?["state"] as? String == "stopping_external",
              "Must hold stopping_external before backend 200 ACK on reverify")
        SlowBackendURLProtocol.holdLocalOnlyReceipt = false
        SlowBackendURLProtocol.releaseParkedResponses()
        try await waitUntil { controller.localOnlySwitchState?["state"] as? String == "local_only" }
        check(controller.localOnlySwitchState?["state"] as? String == "local_only"
              && controller.localOnlySwitchState?["label"] as? String == "仅本机"
              && controller.localOnlySwitchState?["fallbackProvider"] as? String == "qwen_local"
              && controller.localOnlySwitchState?["reason"] is NSNull,
              "After verified receipt + backend 200 ACK, reverifyLocalOnly must settle to local_only: \(String(describing: controller.localOnlySwitchState))")
        print("PASS 7/9: DesktopHost reverifyLocalOnly recovery & backend 200 ACK gate verified.")
    }

    // 8. DesktopController.resumeFromLocalOnly & M33 zero-replay native buffer purge:
    //    - Refuses to lift localOnlyMeetings if backend still reports active=true.
    //    - Keeps localOnlyMeetings cloud-audio fence locked on text-only resume (resumeCloudAudio=false or unapproved cloud audio).
    //    - Lifts localOnlyMeetings ONLY when backend approves cloud_audio_resumed=true AND purges all pre-resume audio tail buffers.
    fileprivate static func runResumeFromLocalOnlyZeroReplaySmoke() async throws {
        let check: (@autoclosure () -> Bool, String) -> Void = { cond, msg in
            LocalOnlyStopSmokeMain.check(cond(), msg)
        }
        SlowBackendURLProtocol.reset()

        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("vera-lo-resume-" + UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }

        let controller = DesktopController()
        let urlCfg = URLSessionConfiguration.ephemeral
        urlCfg.protocolClasses = [SlowBackendURLProtocol.self]
        controller.session = URLSession(configuration: urlCfg)
        controller.port = 19878
        controller.ownerToken = "YOUR_OWNER_TOKEN"
        controller.agentToken = "YOUR_AGENT_TOKEN"
        controller.speechToken = "YOUR_SPEECH_TOKEN"
        controller.activeMeeting = "mtg-resume-1"
        controller.activeEpoch = "ep-resume-1"
        controller.activeInput = "live"

        let dummyHelper = Process()
        dummyHelper.executableURL = URL(fileURLWithPath: "/bin/sleep")
        dummyHelper.arguments = ["5"]
        try dummyHelper.run()
        controller.helper = dummyHelper
        defer {
            controller.revokeSpeech()
            controller.closing = true
            if dummyHelper.isRunning { dummyHelper.terminate() }
            controller.helper = nil
        }

        // Enter local_only first.
        controller.localOnlyMeetings.insert("mtg-resume-1")
        controller.localOnlySwitchState = DesktopController.makeLocalOnlySwitchState(
            meetingID: "mtg-resume-1",
            captureEpoch: "ep-resume-1",
            state: "local_only",
            label: "仅本机",
            cloudStopped: true,
            bufferCleared: true,
            fallbackProvider: "qwen_local",
            reason: nil
        )

        // 8a: Backend still has local_only active=true -> resumeFromLocalOnly MUST refuse to lift fence!
        SlowBackendURLProtocol.mockBackendLocalOnlyActive = true
        controller.resumeFromLocalOnly(meetingID: "mtg-resume-1", resumeCloudAudio: true)
        try await waitUntil {
            SlowBackendURLProtocol.requests.contains(where: {
                $0.method == "GET" && $0.path == "/live/v2/meetings/mtg-resume-1/local-only"
            })
        }
        try await Task.sleep(for: .milliseconds(20))
        check(controller.localOnlyMeetings.contains("mtg-resume-1")
              && controller.localOnlySwitchState?["state"] as? String == "local_only",
              "Unapproved resumeFromLocalOnly must keep localOnlyMeetings fenced and state == local_only")

        // 8b: Backend approves text-only resume (active=false, cloud_audio_resumed=false):
        // Even if caller passes resumeCloudAudio=false (or true!), cloud-audio fence MUST stay locked!
        SlowBackendURLProtocol.reset()
        SlowBackendURLProtocol.mockBackendLocalOnlyActive = false
        SlowBackendURLProtocol.mockBackendCloudAudioResumed = false
        SlowBackendURLProtocol.mockBackendCloudAudioResumeGen = 0
        let pipeTextOnly = Pipe()
        controller.helperInput = pipeTextOnly.fileHandleForWriting
        controller.resumeFromLocalOnly(meetingID: "mtg-resume-1", resumeCloudAudio: true)
        try await waitUntil { controller.localOnlySwitchState?["state"] as? String == "normal" }
        try pipeTextOnly.fileHandleForWriting.close()
        controller.helperInput = nil
        let textOnlyCmdRaw = String(decoding: pipeTextOnly.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let textOnlyCmd = try JSONSerialization.jsonObject(with: Data(textOnlyCmdRaw.utf8)) as? [String: Any]
        check(controller.localOnlyMeetings.contains("mtg-resume-1"),
              "Text-only backend resume must keep localOnlyMeetings cloud-audio fence locked")
        check(controller.localOnlySwitchState?["state"] as? String == "normal"
              && controller.localOnlySwitchState?["label"] as? String == "常规模式"
              && controller.localOnlySwitchState?["cloudStopped"] as? Bool == true,
              "Text-only resume should update state to normal while cloudStopped stays true: \(String(describing: controller.localOnlySwitchState))")
        check(textOnlyCmd?["command"] as? String == "resume_from_local_only"
              && textOnlyCmd?["resume_cloud_audio"] as? Bool == false,
              "Helper must receive resume_cloud_audio=false when backend did not approve cloud audio: \(textOnlyCmdRaw)")

        // 8c: Fail-closed anti-false-positive checks FIRST:
        //     (i) LiveCaptureRecognition.resumeEpochFromLocalOnly without valid cloudConfig/lease returns cloudAudioResumed=false;
        //     (ii) DesktopController.resumeFromLocalOnly when /speech-session rejects with 409 keeps localOnlyMeetings fenced,
        //          reports cloudStopped=true + reason="cloud_speech_session_failed", and revokes backend /speech-authorization!
        var resumedSockets: [LocalOnlyFixtureSocket] = []
        let recog = LiveCaptureRecognition(
            config: AudioConfig(meetingID: "mtg-resume-1", sources: [.system], recordingDirectory: dir, captureEpoch: "ep-resume-1"),
            speech: try cloudSpeechConfig(fallbackToApple: false),
            lease: SpeechLease(seconds: 25),
            makeSocket: { _ in
                let s = LocalOnlyFixtureSocket()
                resumedSockets.append(s)
                return s
            },
            transcribeQwen: { _ in "仅本机受限语音" },
            onEvent: { _, _, _, _, _, _ in },
            onChange: { _, _ in }
        )
        recog.start()
        check(resumedSockets.count == 1, "Expected initial cloud socket before switchToLocalOnly")
        // Switch into `local_asr_unavailable` paused state (no Qwen, no Apple)!
        let unavailReceipt = await LiveCaptureRecognition.switchEpochToLocalOnly(
            meetingID: "mtg-resume-1",
            captureEpoch: "ep-resume-1",
            hooks: LocalHotTakeoverHooks(
                preferredLocalProvider: "none",
                allowAppleFallback: false,
                checkQwenReady: { false },
                checkAppleStatus: { _ in "downloadable" }
            )
        )
        check(unavailReceipt.fallbackProvider == "local_asr_unavailable"
              && recog.pausedCodeForTesting == "local_asr_unavailable"
              && !recog.isCloudActiveForTesting,
              "Expected local_asr_unavailable paused state after switchToLocalOnly")

        // Record 1000ms (16,000 frames) of restricted audio during local_only!
        for _ in 0..<10 {
            recog.receive(makeSinePCM(amplitude: 0.2), voiced: true)
        }
        check(recog.capturedFramesForTesting == 16_000 && recog.localOnlyEnforced,
              "Expected 16,000 restricted frames captured during local_only")

        // Missing cloudConfig/lease MUST fail closed (cloudAudioResumed == false, localOnlyEnforced stays true)!
        let missingCfgRes = await LiveCaptureRecognition.resumeEpochFromLocalOnly(
            meetingID: "mtg-resume-1",
            captureEpoch: "ep-resume-1",
            resumeCloudAudio: true,
            cloudConfig: nil,
            lease: nil
        )
        check(missingCfgRes.cloudAudioResumed == false && recog.localOnlyEnforced && !recog.isCloudActiveForTesting && resumedSockets.count == 1,
              "Missing cloudConfig/lease must fail closed without starting DashScopeRecognition")

        // Backend /speech-session HTTP 409 failure -> DesktopController MUST fail closed (no false positive)!
        SlowBackendURLProtocol.reset()
        SlowBackendURLProtocol.mockBackendLocalOnlyActive = false
        SlowBackendURLProtocol.mockBackendCloudAudioResumed = true
        SlowBackendURLProtocol.mockBackendCloudAudioResumeGen = 2
        SlowBackendURLProtocol.failSpeechSession = true
        let pipeFailedSession = Pipe()
        controller.helperInput = pipeFailedSession.fileHandleForWriting
        controller.resumeFromLocalOnly(meetingID: "mtg-resume-1", resumeCloudAudio: true)
        try await waitUntil {
            controller.localOnlySwitchState?["reason"] as? String == "cloud_speech_session_failed"
                && SlowBackendURLProtocol.requests.contains(where: {
                    $0.method == "PUT"
                        && $0.path == "/live/v2/meetings/mtg-resume-1/speech-authorization"
                        && ($0.body["revoke"] as? Bool == true)
                })
        }
        try pipeFailedSession.fileHandleForWriting.close()
        controller.helperInput = nil
        _ = pipeFailedSession.fileHandleForReading.readDataToEndOfFile()
        check(controller.localOnlyMeetings.contains("mtg-resume-1")
              && controller.localOnlySwitchState?["cloudStopped"] as? Bool == true
              && controller.localOnlySwitchState?["reason"] as? String == "cloud_speech_session_failed",
              "Failed /speech-session must fail closed with cloudStopped=true & localOnlyMeetings fenced: \(String(describing: controller.localOnlySwitchState))")
        check(SlowBackendURLProtocol.requests.contains(where: {
            $0.method == "PUT" && $0.path == "/live/v2/meetings/mtg-resume-1/speech-authorization"
                && ($0.body["revoke"] as? Bool == true)
        }), "Failed /speech-session must revoke backend speech-authorization to prevent false positive")

        // 8d: Full end-to-end cloud audio resume:
        //     DesktopController acquires fresh /speech-session -> updates activeLiveProvider -> sends speech + lease_expires_uptime to AudioHelper ->
        //     AudioHelper Host.dispatch purges pre-resume buffers (0 historical frames leaked!), updates AudioCore grant, AND restarts DashScopeRecognition
        //     even from `local_asr_unavailable` paused state -> new post-resume frames stream to the new cloud WebSocket!
        SlowBackendURLProtocol.reset()
        SlowBackendURLProtocol.mockBackendLocalOnlyActive = false
        SlowBackendURLProtocol.mockBackendCloudAudioResumed = true
        SlowBackendURLProtocol.mockBackendCloudAudioResumeGen = 2
        controller.activeLiveProvider = "qwen_local"
        let helperHost = Host()
        let startHelperLine = String(data: try JSONSerialization.data(withJSONObject: [
            "command": "start",
            "meeting_id": "mtg-resume-1",
            "sources": ["system"],
            "capture_epoch": "ep-resume-1",
            "recording_directory": dir.path,
        ]), encoding: .utf8)!
        helperHost.dispatch(startHelperLine)
        await helperHost.startTask?.value
        try await waitUntil { helperHost.core.state == "running" }
        check(helperHost.currentLeaseForTesting == nil,
              "Expected nil initial helper lease when starting capture without cloud speech")

        let pipeCloudResume = Pipe()
        controller.helperInput = pipeCloudResume.fileHandleForWriting
        controller.resumeFromLocalOnly(meetingID: "mtg-resume-1", resumeCloudAudio: true)
        try await waitUntil { controller.pendingCloudResumeContext != nil }
        try pipeCloudResume.fileHandleForWriting.close()
        controller.helperInput = nil
        let cloudPipeRaw = String(decoding: pipeCloudResume.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
        let cloudCmdLines = cloudPipeRaw
            .split(whereSeparator: \.isNewline)
            .map { String($0).trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        check(!cloudCmdLines.isEmpty, "Expected resume_from_local_only JSONL command on helper pipe")
        let parsedCloudObjs: [(raw: String, json: [String: Any])] = cloudCmdLines.compactMap { rawLine in
            guard let d = rawLine.data(using: .utf8),
                  let obj = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else { return nil }
            return (rawLine, obj)
        }
        let matchedResumeCmd = parsedCloudObjs.first(where: { $0.json["command"] as? String == "resume_from_local_only" })
        let cloudCmdLine = matchedResumeCmd?.raw ?? ""
        let parsedCloudCmd = matchedResumeCmd?.json
        let issuedResumeReqID = parsedCloudCmd?["resume_request_id"] as? String ?? ""
        check(parsedCloudCmd?["command"] as? String == "resume_from_local_only"
              && !issuedResumeReqID.isEmpty
              && parsedCloudCmd?["resume_cloud_audio"] as? Bool == true
              && (parsedCloudCmd?["speech"] as? [String: Any])?["provider"] as? String == "dashscope"
              && (parsedCloudCmd?["lease_expires_uptime"] as? Double ?? 0) > 0,
              "DesktopHost must pass resume_request_id, fresh cloud speech config & lease_expires_uptime to AudioHelper: \(cloudCmdLine)")
        // B4 CRITICAL INVARIANT: Before AudioHelper emits `speech.local_only_resumed` (`cloud_audio_resumed: true`)
        // with matching `resume_request_id`, DesktopController MUST remain in `resuming_cloud` (`cloudStopped == true`),
        // keep `localOnlyMeetings` fenced, and keep `activeLiveProvider` local ("qwen_local")!
        check(controller.localOnlyMeetings.contains("mtg-resume-1")
              && controller.activeLiveProvider == "qwen_local"
              && controller.localOnlySwitchState?["state"] as? String == "resuming_cloud"
              && controller.localOnlySwitchState?["cloudStopped"] as? Bool == true,
              "Before Helper confirmation, DesktopHost must stay resuming_cloud with cloudStopped=true & localOnlyMeetings fenced: \(String(describing: controller.localOnlySwitchState)), provider=\(String(describing: controller.activeLiveProvider))")

        // B4 Replay Probe: Replaying a same-epoch `speech.local_only_resumed` (`cloud_audio_resumed: true`)
        // WITHOUT `resume_request_id` OR with an older `resume_request_id` MUST be strictly ignored!
        let missingReqIDReplay = try JSONSerialization.data(withJSONObject: [
            "type": "speech.local_only_resumed",
            "meeting_id": "mtg-resume-1",
            "capture_epoch": "ep-resume-1",
            "cloud_audio_resumed": true,
            "buffer_cleared": true,
        ])
        controller.audioLine(missingReqIDReplay)
        let staleReqIDReplay = try JSONSerialization.data(withJSONObject: [
            "type": "speech.local_only_resumed",
            "resume_request_id": "stale-previous-request-id",
            "meeting_id": "mtg-resume-1",
            "capture_epoch": "ep-resume-1",
            "cloud_audio_resumed": true,
            "buffer_cleared": true,
        ])
        controller.audioLine(staleReqIDReplay)
        try await Task.sleep(for: .milliseconds(20))
        check(controller.localOnlyMeetings.contains("mtg-resume-1")
              && controller.activeLiveProvider == "qwen_local"
              && controller.localOnlySwitchState?["state"] as? String == "resuming_cloud"
              && controller.localOnlySwitchState?["cloudStopped"] as? Bool == true,
              "B4: Replayed same-epoch speech.local_only_resumed with missing/stale resume_request_id must NEVER lift protection!")

        // Feed the exact helper JSONL commands into AudioHelper Host.dispatch:
        // Verify pre-resume frames [0..16,000] are 100% purged (0 bytes sent to new cloud socket!) AND DashScopeRecognition waits for task-started!
        for line in cloudCmdLines {
            helperHost.dispatch(line)
        }
        try await waitUntil { helperHost.currentLeaseForTesting?.isValid == true && resumedSockets.count == 2 }
        let resumedHelperLease = helperHost.currentLeaseForTesting
        check(resumedHelperLease != nil && resumedHelperLease?.isValid == true,
              "AudioHelper must install active freshLease upon task-started cloud resume")
        check(resumedSockets.count == 2, "Expected new DashScopeRecognition WebSocket opened on cloud resume, got \(resumedSockets.count)")
        let newCloudSocket = resumedSockets[1]
        await newCloudSocket.waitForRunTask()
        try await waitUntil { recog.isCloudActiveForTesting && recog.isCloudTaskStartedForTesting }
        check(!recog.localOnlyEnforced
              && recog.pausedCodeForTesting == nil
              && recog.currentProviderForTesting == "dashscope"
              && recog.isCloudActiveForTesting
              && recog.isCloudTaskStartedForTesting
              && recog.minimumReplayFrameFloorForTesting == 16_000
              && newCloudSocket.sentPCMBytes == 0,
              "New DashScopeRecognition must have task-started with 0 pre-resume bytes replayed (sent=\(newCloudSocket.sentPCMBytes))")

        // Deliver AudioHelper's confirmed `speech.local_only_resumed` carrying exact `issuedResumeReqID` to DesktopController:
        // NOW (and only now) DesktopController lifts `localOnlyMeetings`, updates `activeLiveProvider = "dashscope"`, and publishes `cloudStopped = false`!
        let helperConfirmEvent = try JSONSerialization.data(withJSONObject: [
            "type": "speech.local_only_resumed",
            "resume_request_id": issuedResumeReqID,
            "meeting_id": "mtg-resume-1",
            "capture_epoch": "ep-resume-1",
            "cloud_audio_resumed": true,
            "buffer_cleared": true,
        ])
        controller.audioLine(helperConfirmEvent)
        try await waitUntil {
            !controller.localOnlyMeetings.contains("mtg-resume-1")
                && controller.activeLiveProvider == "dashscope"
                && SlowBackendURLProtocol.requests.contains(where: {
                    $0.path == "/live/v2/meetings/mtg-resume-1/speech-session/lease"
                })
        }
        check(!controller.localOnlyMeetings.contains("mtg-resume-1")
              && controller.activeLiveProvider == "dashscope"
              && controller.localOnlySwitchState?["state"] as? String == "normal"
              && controller.localOnlySwitchState?["cloudStopped"] as? Bool == false
              && controller.localOnlySwitchState?["reason"] is NSNull,
              "After Helper task-started confirmation, DesktopHost must lift fence, update activeLiveProvider=dashscope, and mark cloudStopped=false: \(String(describing: controller.localOnlySwitchState))")

        // Feed 4 new post-resume chunks (1000..1400ms, frames 16,000..22,400) -> MUST stream to newCloudSocket!
        for _ in 0..<4 {
            recog.receive(makeSinePCM(amplitude: 0.22), voiced: true)
        }
        try await waitUntil { newCloudSocket.sentPCMBytes >= 6400 }
        check(newCloudSocket.sentPCMBytes >= 6400,
              "Post-resume frames must stream to newly resumed DashScopeRecognition socket, got \(newCloudSocket.sentPCMBytes) bytes")

        // 8f: Audio route change AFTER resuming cloud from a local-started epoch:
        //     AudioCore.captureLease & activeSpeechProvider were updated via updateCloudResumeGrant, so route change
        //     MUST synchronously revoke `resumedHelperLease` AND report `cloud == true` (enforcing route re-consent)!
        var observedRouteChanges: [(source: AudioSourceKind, status: String, cloud: Bool)] = []
        let prevOnRoute = helperHost.core.onRouteState
        helperHost.core.onRouteState = { src, st, isCloud in
            observedRouteChanges.append((src, st, isCloud))
            prevOnRoute?(src, st, isCloud)
        }
        fixtureHelperSource.onRateChange?()
        try await waitUntil {
            resumedHelperLease?.isValid == false
                && observedRouteChanges.contains(where: { $0.source == .system && $0.status == "reconnecting" && $0.cloud == true })
        }
        check(resumedHelperLease?.isValid == false,
              "Route change after cloud resume must synchronously revoke freshLease on AudioCore")
        check(observedRouteChanges.contains(where: { $0.source == .system && $0.status == "reconnecting" && $0.cloud == true }),
              "Route change after cloud resume from local-started epoch must emit cloud=true for re-consent, got \(observedRouteChanges)")

        await helperHost.core.stop(graceful: false)
        await recog.finish(graceful: false, deadline: ContinuousClock.now.advanced(by: .milliseconds(200)))

        // 8e: Adversarial fail-closed guards (matches.isEmpty, single-track startCloud failure, multi-track partial failure, & helper rejection/timeout rollback):
        // (i) matches.isEmpty MUST return cloudAudioResumed=false and revoke candidate lease (never vacuously true!):
        let emptyLease = SpeechLease(seconds: 25)
        let emptyRes = await LiveCaptureRecognition.resumeEpochFromLocalOnly(
            meetingID: "mtg-empty-ghost",
            captureEpoch: "ep-empty-ghost",
            resumeCloudAudio: true,
            cloudConfig: try cloudSpeechConfig(fallbackToApple: false),
            lease: emptyLease
        )
        check(emptyRes.matchedCount == 0 && emptyRes.cloudAudioResumed == false && !emptyLease.isValid,
              "matches.isEmpty must fail closed with cloudAudioResumed=false and revoke lease, got \(emptyRes)")

        let ghostHost = Host()
        let startGhostLine = String(data: try JSONSerialization.data(withJSONObject: [
            "command": "start",
            "meeting_id": "mtg-empty-host",
            "sources": ["system"],
            "capture_epoch": "ep-empty-host",
            "recording_directory": dir.path,
        ]), encoding: .utf8)!
        ghostHost.dispatch(startGhostLine)
        await ghostHost.startTask?.value
        try await waitUntil { ghostHost.core.state == "running" }
        // Note: smoke fixture replaces transcribe with `transcribe: false` on Host.core, so 0 LiveCaptureRecognition exist for ep-empty-host!
        let ghostResumeLine = String(data: try JSONSerialization.data(withJSONObject: [
            "command": "resume_from_local_only",
            "meeting_id": "mtg-empty-host",
            "capture_epoch": "ep-empty-host",
            "resume_cloud_audio": true,
            "lease_expires_uptime": ProcessInfo.processInfo.systemUptime + 25.0,
            "speech": [
                "provider": "dashscope",
                "api_key": "YOUR_SYNTHETIC_API_KEY",
                "endpoint": "wss://dashscope.aliyuncs.com/api-ws/v1/inference",
                "workspace": "",
                "model": "paraformer-realtime-v2",
                "fallback_to_apple": false,
                "revision": 1,
                "hotwords": [],
            ] as [String: Any],
        ]), encoding: .utf8)!
        ghostHost.dispatch(ghostResumeLine)
        try await Task.sleep(for: .milliseconds(25))
        check(ghostHost.currentLeaseForTesting == nil,
              "AudioHelper with 0 matching recognizers must revoke freshLease and keep currentLease == nil")
        await ghostHost.core.stop(graceful: false)

        // (ii) Single-track `startCloud` synchronous/retryable failure (`recordingDirectory: nil` throws invalidConfiguration -> openNetwork):
        //      Must NOT leave background `connecting` retry task alive, must revoke lease, and must keep `localOnlyEnforced == true`!
        var singleFailSockets = 0
        let singleFailRec = LiveCaptureRecognition(
            config: AudioConfig(meetingID: "mtg-single-fail", sources: [.system], recordingDirectory: nil, captureEpoch: "ep-single-fail"),
            speech: SpeechSessionConfig.localQwen(hotwords: [], fallbackToApple: false, revision: 1),
            lease: nil,
            makeSocket: { _ in
                singleFailSockets += 1
                return LocalOnlyFixtureSocket()
            },
            retryDelay: { _ in .milliseconds(15) },
            onEvent: { _, _, _, _, _, _ in },
            onChange: { _, _ in }
        )
        _ = await LiveCaptureRecognition.switchEpochToLocalOnly(
            meetingID: "mtg-single-fail",
            captureEpoch: "ep-single-fail",
            hooks: LocalHotTakeoverHooks(preferredLocalProvider: "none", allowAppleFallback: false, checkQwenReady: { false }, checkAppleStatus: { _ in "downloadable" })
        )
        let singleFailLease = SpeechLease(seconds: 25)
        let singleFailRes = await LiveCaptureRecognition.resumeEpochFromLocalOnly(
            meetingID: "mtg-single-fail",
            captureEpoch: "ep-single-fail",
            resumeCloudAudio: true,
            cloudConfig: try cloudSpeechConfig(fallbackToApple: true),
            lease: singleFailLease
        )
        let singleFenceProbe = LiveCaptureRecognition(
            config: AudioConfig(meetingID: "mtg-single-fail", sources: [.microphone], recordingDirectory: dir, captureEpoch: "ep-single-fail"),
            speech: try cloudSpeechConfig(fallbackToApple: false),
            lease: nil,
            makeSocket: { _ in LocalOnlyFixtureSocket() },
            onEvent: { _, _, _, _, _, _ in },
            onChange: { _, _ in }
        )
        check(!singleFailRes.cloudAudioResumed
              && !singleFailLease.isValid
              && singleFailRec.localOnlyEnforced
              && !singleFailRec.isCloudActiveForTesting
              && !singleFailRec.hasPendingConnectForTesting
              && !singleFailRec.hasActiveLeaseForTesting
              && singleFenceProbe.localOnlyEnforced,
              "Single-track startCloud failure must fail closed, revoke lease, cancel retry task, and keep epoch localOnlyEnforced")
        await singleFenceProbe.finish(graceful: false, deadline: ContinuousClock.now.advanced(by: .milliseconds(50)))
        try await Task.sleep(for: .milliseconds(45))
        check(singleFailSockets == 0 && !singleFailRec.isCloudActiveForTesting && !singleFailRec.hasPendingConnectForTesting,
              "No background cloud retry may fire after failed resume, sockets=\(singleFailSockets)")
        await singleFailRec.finish(graceful: false, deadline: ContinuousClock.now.advanced(by: .milliseconds(100)))

        // (iii) Multi-track partial failure: Track 1 (system, valid recordingDirectory) opens cloud socket,
        //       Track 2 (microphone, nil recordingDirectory) fails startCloud -> MUST roll back Track 1 immediately!
        var partialSockets: [LocalOnlyFixtureSocket] = []
        let partialSys = LiveCaptureRecognition(
            config: AudioConfig(meetingID: "mtg-partial-resume", sources: [.system], recordingDirectory: dir, captureEpoch: "ep-partial-resume"),
            speech: SpeechSessionConfig.localQwen(hotwords: [], fallbackToApple: false, revision: 1),
            lease: nil,
            makeSocket: { _ in
                let s = LocalOnlyFixtureSocket()
                partialSockets.append(s)
                return s
            },
            retryDelay: { _ in .milliseconds(15) },
            onEvent: { _, _, _, _, _, _ in },
            onChange: { _, _ in }
        )
        let partialMic = LiveCaptureRecognition(
            config: AudioConfig(meetingID: "mtg-partial-resume", sources: [.microphone], recordingDirectory: nil, captureEpoch: "ep-partial-resume"),
            speech: SpeechSessionConfig.localQwen(hotwords: [], fallbackToApple: false, revision: 1),
            lease: nil,
            makeSocket: { _ in
                let s = LocalOnlyFixtureSocket()
                partialSockets.append(s)
                return s
            },
            retryDelay: { _ in .milliseconds(15) },
            onEvent: { _, _, _, _, _, _ in },
            onChange: { _, _ in }
        )
        _ = await LiveCaptureRecognition.switchEpochToLocalOnly(
            meetingID: "mtg-partial-resume",
            captureEpoch: "ep-partial-resume",
            hooks: LocalHotTakeoverHooks(preferredLocalProvider: "none", allowAppleFallback: false, checkQwenReady: { false }, checkAppleStatus: { _ in "downloadable" })
        )
        let partialLease = SpeechLease(seconds: 25)
        let partialRes = await LiveCaptureRecognition.resumeEpochFromLocalOnly(
            meetingID: "mtg-partial-resume",
            captureEpoch: "ep-partial-resume",
            resumeCloudAudio: true,
            cloudConfig: try cloudSpeechConfig(fallbackToApple: false),
            lease: partialLease
        )
        let partialFenceProbe = LiveCaptureRecognition(
            config: AudioConfig(meetingID: "mtg-partial-resume", sources: [.system], recordingDirectory: dir, captureEpoch: "ep-partial-resume"),
            speech: try cloudSpeechConfig(fallbackToApple: false),
            lease: nil,
            makeSocket: { _ in LocalOnlyFixtureSocket() },
            onEvent: { _, _, _, _, _, _ in },
            onChange: { _, _ in }
        )
        check(!partialRes.cloudAudioResumed
              && !partialLease.isValid
              && partialSockets.count == 1
              && partialSockets[0].closed
              && partialSys.localOnlyEnforced
              && partialMic.localOnlyEnforced
              && !partialSys.isCloudActiveForTesting
              && !partialMic.isCloudActiveForTesting
              && !partialSys.hasPendingConnectForTesting
              && !partialMic.hasPendingConnectForTesting
              && !partialSys.hasActiveLeaseForTesting
              && !partialMic.hasActiveLeaseForTesting
              && partialFenceProbe.localOnlyEnforced,
              "Partial multi-track resume failure must close Track 1 socket, revoke lease, cancel retries, and re-lock epoch localOnlyEnforced")
        await partialFenceProbe.finish(graceful: false, deadline: ContinuousClock.now.advanced(by: .milliseconds(50)))
        partialSys.receive(makeSinePCM(amplitude: 0.25), voiced: true)
        try await Task.sleep(for: .milliseconds(45))
        check(partialSockets.count == 1 && partialSockets[0].sentPCMBytes == 0,
              "Rolled-back Track 1 must stream 0 PCM bytes after partial failure, sent=\(partialSockets[0].sentPCMBytes)")
        await partialSys.finish(graceful: false, deadline: ContinuousClock.now.advanced(by: .milliseconds(100)))
        await partialMic.finish(graceful: false, deadline: ContinuousClock.now.advanced(by: .milliseconds(100)))

        // (iv) M-R1 Codex Round-3 probe + DesktopController rollback on active-request helper `speech.local_only_resumed` (`cloud_audio_resumed: false`) AND watchdog timeout:
        // M-R1: Right after valid `issuedResumeReqID` succeeded above (`pendingCloudResumeContext == nil`,
        //       `!localOnlyMeetings.contains("mtg-resume-1")`, `activeLiveProvider == "dashscope"`),
        //       injecting a late/replayed same-epoch `cloud_audio_resumed: false` with an old OR missing `resume_request_id`
        //       MUST be completely ignored (zero re-fence, zero PUT /speech-authorization, activeLiveProvider stays dashscope)!
        SlowBackendURLProtocol.reset()
        let staleOldIdFailureReceipt = try JSONSerialization.data(withJSONObject: [
            "type": "speech.local_only_resumed",
            "resume_request_id": "stale-old-resume-req-id-000",
            "meeting_id": "mtg-resume-1",
            "capture_epoch": "ep-resume-1",
            "cloud_audio_resumed": false,
            "buffer_cleared": true,
        ])
        controller.audioLine(staleOldIdFailureReceipt)
        let missingIdFailureReceipt = try JSONSerialization.data(withJSONObject: [
            "type": "speech.local_only_resumed",
            "meeting_id": "mtg-resume-1",
            "capture_epoch": "ep-resume-1",
            "cloud_audio_resumed": false,
            "buffer_cleared": true,
        ])
        controller.audioLine(missingIdFailureReceipt)
        try await Task.sleep(for: .milliseconds(35))
        check(!controller.localOnlyMeetings.contains("mtg-resume-1")
              && controller.activeLiveProvider == "dashscope"
              && controller.localOnlySwitchState?["cloudStopped"] as? Bool == false
              && !SlowBackendURLProtocol.requests.contains(where: { $0.path.contains("/speech-authorization") }),
              "M-R1: Late/replayed same-epoch cloud_audio_resumed=false with old/missing resume_request_id after valid resume must be completely ignored! state=\(String(describing: controller.localOnlySwitchState)), provider=\(String(describing: controller.activeLiveProvider)), reqs=\(SlowBackendURLProtocol.requests)")

        // Now stop 8d's background lease loop, re-enter local_only, start a fresh in-flight cloud resume (`resuming_cloud`),
        // and deliver a matching-`resume_request_id` `cloud_audio_resumed: false` -> MUST cleanly roll back!
        controller.revokeSpeech()
        SlowBackendURLProtocol.reset()
        SlowBackendURLProtocol.mockBackendLocalOnlyActive = false
        SlowBackendURLProtocol.mockBackendCloudAudioResumed = true
        SlowBackendURLProtocol.mockBackendCloudAudioResumeGen = 2
        controller.localOnlyMeetings.insert("mtg-resume-1")
        controller.activeLiveProvider = "qwen_local"
        let pipeRejectCmd = Pipe()
        controller.helperInput = pipeRejectCmd.fileHandleForWriting
        controller.resumeFromLocalOnly(meetingID: "mtg-resume-1", resumeCloudAudio: true)
        try await waitUntil { controller.pendingCloudResumeContext != nil }
        try? pipeRejectCmd.fileHandleForWriting.close()
        controller.helperInput = nil
        let rejectPipeRaw = String(decoding: pipeRejectCmd.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
        try? pipeRejectCmd.fileHandleForReading.close()
        let parsedRejectObjs: [(raw: String, json: [String: Any])] = rejectPipeRaw
            .split(whereSeparator: \.isNewline)
            .compactMap { line in
                let trimmed = String(line).trimmingCharacters(in: .whitespacesAndNewlines)
                guard !trimmed.isEmpty,
                      let d = trimmed.data(using: .utf8),
                      let obj = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else { return nil }
                return (trimmed, obj)
            }
        let matchedRejectCmd = parsedRejectObjs.first(where: { $0.json["command"] as? String == "resume_from_local_only" })
        let parsedRejectCmd = matchedRejectCmd?.json ?? [:]
        let activeRejectReqID = parsedRejectCmd["resume_request_id"] as? String ?? ""
        check(!activeRejectReqID.isEmpty, "Expected fresh resume_request_id for active rejection test, got \(rejectPipeRaw)")

        SlowBackendURLProtocol.reset()
        let helperRejectEvent = try JSONSerialization.data(withJSONObject: [
            "type": "speech.local_only_resumed",
            "resume_request_id": activeRejectReqID,
            "meeting_id": "mtg-resume-1",
            "capture_epoch": "ep-resume-1",
            "cloud_audio_resumed": false,
            "buffer_cleared": true,
        ])
        controller.audioLine(helperRejectEvent)
        try await waitUntil {
            controller.localOnlySwitchState?["reason"] as? String == "helper_cloud_resume_rejected"
                && SlowBackendURLProtocol.requests.contains(where: {
                    $0.method == "PUT"
                        && $0.path == "/live/v2/meetings/mtg-resume-1/speech-authorization"
                        && ($0.body["revoke"] as? Bool == true)
                })
        }
        check(controller.localOnlyMeetings.contains("mtg-resume-1")
              && controller.localOnlySwitchState?["cloudStopped"] as? Bool == true
              && controller.localOnlySwitchState?["reason"] as? String == "helper_cloud_resume_rejected"
              && controller.activeLiveProvider != "dashscope",
              "Helper cloud_audio_resumed=false with matching resume_request_id must roll back DesktopController fence, cloudStopped, and activeLiveProvider: \(String(describing: controller.localOnlySwitchState)), provider=\(String(describing: controller.activeLiveProvider))")
        check(SlowBackendURLProtocol.requests.contains(where: {
            $0.method == "PUT" && $0.path == "/live/v2/meetings/mtg-resume-1/speech-authorization"
                && ($0.body["revoke"] as? Bool == true)
        }), "Helper cloud_audio_resumed=false must revoke backend /speech-authorization")

        // Watchdog timeout if AudioHelper never replies with `speech.local_only_resumed`:
        SlowBackendURLProtocol.reset()
        SlowBackendURLProtocol.mockBackendLocalOnlyActive = false
        SlowBackendURLProtocol.mockBackendCloudAudioResumed = true
        SlowBackendURLProtocol.mockBackendCloudAudioResumeGen = 3
        controller.cloudResumeWatchdogTimeout = .milliseconds(50)
        let pipeWatchdog = Pipe()
        controller.helperInput = pipeWatchdog.fileHandleForWriting
        defer {
            try? pipeWatchdog.fileHandleForWriting.close()
            try? pipeWatchdog.fileHandleForReading.close()
        }
        controller.resumeFromLocalOnly(meetingID: "mtg-resume-1", resumeCloudAudio: true)
        try await waitUntil {
            controller.localOnlySwitchState?["reason"] as? String == "cloud_resume_timeout"
                && SlowBackendURLProtocol.requests.contains(where: {
                    $0.method == "PUT"
                        && $0.path == "/live/v2/meetings/mtg-resume-1/speech-authorization"
                        && ($0.body["revoke"] as? Bool == true)
                })
        }
        check(controller.localOnlyMeetings.contains("mtg-resume-1")
              && controller.localOnlySwitchState?["cloudStopped"] as? Bool == true
              && controller.localOnlySwitchState?["reason"] as? String == "cloud_resume_timeout"
              && controller.activeLiveProvider != "dashscope",
              "Cloud resume watchdog timeout must fail closed, keep localOnlyMeetings fenced, and report cloud_resume_timeout: \(String(describing: controller.localOnlySwitchState))")
        check(SlowBackendURLProtocol.requests.contains(where: {
            $0.method == "PUT" && $0.path == "/live/v2/meetings/mtg-resume-1/speech-authorization"
                && ($0.body["revoke"] as? Bool == true)
        }), "Cloud resume watchdog timeout must revoke backend /speech-authorization")

        // M3: Initial `GET /local-only` failure during `resumeFromLocalOnly(..., resumeCloudAudio: true)`
        //     MUST keep `localOnlyMeetings` fenced, publish `reason == "local_only_status_check_failed"` with `cloudStopped == true`,
        //     and actively revoke backend `PUT /speech-authorization` (`{"revoke": true}`)!
        SlowBackendURLProtocol.reset()
        SlowBackendURLProtocol.failLocalOnlyStatusGet = true
        controller.resumeFromLocalOnly(meetingID: "mtg-resume-1", resumeCloudAudio: true)
        try await waitUntil {
            controller.localOnlySwitchState?["reason"] as? String == "local_only_status_check_failed"
                && SlowBackendURLProtocol.requests.contains(where: {
                    $0.method == "PUT"
                        && $0.path == "/live/v2/meetings/mtg-resume-1/speech-authorization"
                        && ($0.body["revoke"] as? Bool == true)
                })
        }
        check(controller.localOnlyMeetings.contains("mtg-resume-1")
              && controller.localOnlySwitchState?["cloudStopped"] as? Bool == true
              && controller.localOnlySwitchState?["reason"] as? String == "local_only_status_check_failed"
              && controller.activeLiveProvider != "dashscope",
              "M3: GET /local-only failure must keep localOnlyMeetings fenced and publish local_only_status_check_failed: \(String(describing: controller.localOnlySwitchState))")
        check(SlowBackendURLProtocol.requests.contains(where: {
            $0.method == "PUT" && $0.path == "/live/v2/meetings/mtg-resume-1/speech-authorization"
                && ($0.body["revoke"] as? Bool == true)
        }), "M3: GET /local-only failure on resumeCloudAudio=true must revoke backend /speech-authorization")

        // M-R2 (Codex Round-3 probe): Park `mtg-old`'s `GET /local-only`, switch DesktopController to `mtg-new` / `new-epoch`
        //      (`activeLiveProvider = "dashscope"`), then release HTTP 500 for `mtg-old` ->
        //      Helper pipe MUST receive 0 `speech_revoke` commands for `new-epoch`, `mtg-new` state MUST stay 100% untouched,
        //      and `mtg-old` MUST still receive backend `PUT /live/v2/meetings/mtg-old/speech-authorization` (`{"revoke": true}`)!
        SlowBackendURLProtocol.reset()
        SlowBackendURLProtocol.holdLocalOnlyStatusGet = true
        SlowBackendURLProtocol.failLocalOnlyStatusGet = true
        controller.activeMeeting = "mtg-old"
        controller.activeEpoch = "ep-old"
        controller.activeInput = "live"
        controller.activeLiveProvider = "qwen_local"
        controller.localOnlyMeetings.insert("mtg-old")
        controller.resumeFromLocalOnly(meetingID: "mtg-old", resumeCloudAudio: true)
        try await waitUntil {
            SlowBackendURLProtocol.parkedCount == 1
                && SlowBackendURLProtocol.requests.contains(where: {
                    $0.method == "GET" && $0.path == "/live/v2/meetings/mtg-old/local-only"
                })
        }
        check(SlowBackendURLProtocol.requests.contains(where: {
            $0.method == "GET" && $0.path == "/live/v2/meetings/mtg-old/local-only"
        }), "M-R2: Expected mtg-old GET /local-only to be parked in SlowBackendURLProtocol")

        // Switch controller to new active meeting `mtg-new` / `new-epoch` running cloud `dashscope`!
        let pipeCrossMeeting = Pipe()
        controller.helperInput = pipeCrossMeeting.fileHandleForWriting
        controller.localOnlyMeetings.remove("mtg-new")
        controller.activeMeeting = "mtg-new"
        controller.activeEpoch = "new-epoch"
        controller.activeInput = "live"
        controller.activeLiveProvider = "dashscope"

        // Release parked HTTP 500 for `mtg-old`'s `GET /local-only` and wait until mtg-old's backend revoke PUT finishes!
        SlowBackendURLProtocol.releaseParkedResponses()
        try await waitUntil {
            SlowBackendURLProtocol.requests.contains(where: {
                $0.method == "PUT"
                    && $0.path == "/live/v2/meetings/mtg-old/speech-authorization"
                    && ($0.body["revoke"] as? Bool == true)
            })
        }
        try await Task.sleep(for: .milliseconds(25))
        try? pipeCrossMeeting.fileHandleForWriting.close()
        controller.helperInput = nil
        let crossPipeRaw = String(decoding: pipeCrossMeeting.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
        try? pipeCrossMeeting.fileHandleForReading.close()
        let crossPipeCmds: [[String: Any]] = crossPipeRaw
            .split(whereSeparator: \.isNewline)
            .compactMap { line in
                let trimmed = String(line).trimmingCharacters(in: .whitespacesAndNewlines)
                guard !trimmed.isEmpty, let d = trimmed.data(using: .utf8) else { return nil }
                return try? JSONSerialization.jsonObject(with: d) as? [String: Any]
            }
        let newEpochRevokes = crossPipeCmds.filter {
            ($0["command"] as? String == "speech_revoke") && ($0["capture_epoch"] as? String == "new-epoch")
        }
        check(newEpochRevokes.isEmpty && crossPipeCmds.isEmpty,
              "M-R2: Delayed mtg-old GET /local-only 500 must emit 0 speech_revoke commands for new-epoch, got \(crossPipeRaw)")
        check(controller.activeMeeting == "mtg-new"
              && controller.activeEpoch == "new-epoch"
              && controller.activeLiveProvider == "dashscope"
              && controller.localOnlySwitchState == nil
              && !controller.localOnlyMeetings.contains("mtg-new")
              && controller.localOnlyMeetings.contains("mtg-old"),
              "M-R2: Delayed mtg-old GET /local-only 500 must leave mtg-new completely untouched while keeping mtg-old fenced: state=\(String(describing: controller.localOnlySwitchState)), provider=\(String(describing: controller.activeLiveProvider))")
        check(SlowBackendURLProtocol.requests.contains(where: {
            $0.method == "PUT" && $0.path == "/live/v2/meetings/mtg-old/speech-authorization"
                && ($0.body["revoke"] as? Bool == true)
        }) && !SlowBackendURLProtocol.requests.contains(where: {
            $0.path.contains("/mtg-new/")
        }), "M-R2: Delayed mtg-old GET /local-only 500 must revoke mtg-old backend /speech-authorization without touching mtg-new: \(SlowBackendURLProtocol.requests)")

        // 8g: Blocker B1 exact Codex reproducer — 1,600 frames queued inside CaptureStream AsyncStream during local_only,
        //     immediate cloud resume with 0 new input after resume -> mock cloud WebSocket MUST receive 0 PCM bytes!
        let b1Source = LocalOnlyStubAudioSource()
        var b1Sockets: [LocalOnlyFixtureSocket] = []
        var b1Events: [AudioEvent] = []
        let b1Core = AudioCore(
            makeSource: { _, _ in b1Source },
            makeSocket: { _ in
                let s = LocalOnlyFixtureSocket()
                b1Sockets.append(s)
                return s
            }
        )
        b1Core.onEvent = { b1Events.append($0) }
        try await b1Core.start(
            AudioConfig(
                meetingID: "mtg-b1-queue",
                sources: [.system],
                recordingDirectory: dir,
                captureEpoch: "ep-b1-queue",
                authorizationGeneration: 1
            ),
            speech: SpeechSessionConfig.localQwen(hotwords: [], fallbackToApple: false, revision: 1),
            lease: nil
        )
        _ = await LiveCaptureRecognition.switchEpochToLocalOnly(
            meetingID: "mtg-b1-queue",
            captureEpoch: "ep-b1-queue",
            hooks: LocalHotTakeoverHooks(preferredLocalProvider: "none", allowAppleFallback: false, checkQwenReady: { false }, checkAppleStatus: { _ in "downloadable" })
        )
        // Synchronously enqueue 1,600 frames (3,200 bytes @ 16kHz Int16) into CaptureStream queue BEFORE inputTask yields,
        // then immediately fence & resume cloud with 0 new post-resume input!
        b1Source.pushTimed(makeSinePCM(amplitude: 0.25), hostTime: mach_absolute_time())
        let b1FenceNs = DispatchTime.now().uptimeNanoseconds + 1_000
        b1Core.fencePreResumeCaptureQueue(epoch: "ep-b1-queue", notBefore: b1FenceNs)
        let b1Lease = SpeechLease(seconds: 25)
        let b1RestoredWall = Date().timeIntervalSince1970
        let b1Res = await LiveCaptureRecognition.resumeEpochFromLocalOnly(
            meetingID: "mtg-b1-queue",
            captureEpoch: "ep-b1-queue",
            resumeCloudAudio: true,
            cloudConfig: try cloudSpeechConfig(fallbackToApple: false),
            lease: b1Lease,
            authorizationGeneration: 3,
            restoredAt: b1RestoredWall
        )
        _ = b1Core.updateCloudResumeGrant(epoch: "ep-b1-queue", lease: b1Lease, provider: "dashscope", notBefore: b1FenceNs)
        check(b1Res.bufferCleared && b1Res.cloudAudioResumed && b1Sockets.count == 1,
              "Expected B1 cloud resume task-started confirmation, got \(b1Res), sockets=\(b1Sockets.count)")
        // Allow CaptureStream.inputTask to completely drain the queued 1,600 pre-resume frames (0 new inputs pushed!).
        try await Task.sleep(for: .milliseconds(80))
        check(b1Sockets[0].sentPCMBytes == 0,
              "B1: Pre-resume PCM queued in CaptureStream must NEVER be sent to cloud (expected 0 bytes, got \(b1Sockets[0].sentPCMBytes))")

        // Push post-resume hardware-timestamped frames (strictly after `b1FenceNs`) -> MUST stream to cloud AND emit B2 provenance!
        try await Task.sleep(for: .milliseconds(5))
        b1Source.pushTimed(makeSinePCM(amplitude: 0.22), hostTime: mach_absolute_time())
        b1Source.pushTimed(makeSinePCM(amplitude: 0.22), hostTime: mach_absolute_time())
        try await waitUntil { b1Sockets[0].sentPCMBytes >= 3200 }
        check(b1Sockets[0].sentPCMBytes >= 3200,
              "Post-resume timestamped audio must stream to cloud WebSocket, got \(b1Sockets[0].sentPCMBytes) bytes")
        try b1Sockets[0].emitServer(
            event: "result-generated",
            sentence: ["sentence_id": 1, "begin_time": 0, "end_time": 180, "text": "恢复后新语句", "sentence_end": true]
        )
        try await waitUntil { b1Events.contains(where: { $0.type == "transcript.final" }) }
        let postB2Transcript = b1Events.last(where: { $0.type == "transcript.final" })
        check(postB2Transcript?.authorizationGeneration == 3
              && (postB2Transcript?.captureStartedAt ?? 0) >= b1RestoredWall
              && (postB2Transcript?.captureEndedAt ?? 0) >= (postB2Transcript?.captureStartedAt ?? 1),
              "B2: Native transcript AudioEvent must carry resumed authorizationGeneration=3 & captureStartedAt >= restoredAt: \(String(describing: postB2Transcript))")
        await b1Core.stop(graceful: false)

        // 8h: Blocker B4 exact Codex reproducers —
        //     (i) WebSocket first `send("run-task")` async failure -> cloudAudioResumed=false, freshLease revoked, 0 retry sockets after 850ms!
        //     (ii) `awaitingDevice == true` -> cloudAudioResumed=false, freshLease revoked, 0 sockets!
        var b4AsyncSockets: [LocalOnlyFixtureSocket] = []
        let b4AsyncRec = LiveCaptureRecognition(
            config: AudioConfig(meetingID: "mtg-b4-async-fail", sources: [.system], recordingDirectory: dir, captureEpoch: "ep-b4-async-fail"),
            speech: SpeechSessionConfig.localQwen(hotwords: [], fallbackToApple: false, revision: 1),
            lease: nil,
            makeSocket: { _ in
                let s = LocalOnlyFixtureSocket()
                s.failFirstSend = true
                b4AsyncSockets.append(s)
                return s
            },
            retryDelay: { _ in .milliseconds(120) },
            onEvent: { _, _, _, _, _, _ in },
            onChange: { _, _ in }
        )
        _ = await LiveCaptureRecognition.switchEpochToLocalOnly(
            meetingID: "mtg-b4-async-fail",
            captureEpoch: "ep-b4-async-fail",
            hooks: LocalHotTakeoverHooks(preferredLocalProvider: "none", allowAppleFallback: false, checkQwenReady: { false }, checkAppleStatus: { _ in "downloadable" })
        )
        let b4AsyncLease = SpeechLease(seconds: 25)
        let b4AsyncRes = await LiveCaptureRecognition.resumeEpochFromLocalOnly(
            meetingID: "mtg-b4-async-fail",
            captureEpoch: "ep-b4-async-fail",
            resumeCloudAudio: true,
            cloudConfig: try cloudSpeechConfig(fallbackToApple: false),
            lease: b4AsyncLease
        )
        check(!b4AsyncRes.cloudAudioResumed
              && !b4AsyncLease.isValid
              && b4AsyncSockets.count == 1
              && b4AsyncRec.localOnlyEnforced
              && !b4AsyncRec.isCloudActiveForTesting
              && !b4AsyncRec.hasPendingConnectForTesting
              && !b4AsyncRec.hasActiveLeaseForTesting,
              "B4: First WebSocket send failure must immediately return cloudAudioResumed=false & revoke lease, res=\(b4AsyncRes)")
        // Wait 860ms (> Codex 850ms probe window) and verify ZERO background retry sockets were created!
        try await Task.sleep(for: .milliseconds(860))
        check(b4AsyncSockets.count == 1
              && !b4AsyncLease.isValid
              && b4AsyncRec.localOnlyEnforced
              && !b4AsyncRec.isCloudActiveForTesting
              && !b4AsyncRec.hasPendingConnectForTesting,
              "B4: After 860ms zero background retry sockets may be opened (expected 1 total attempt, got \(b4AsyncSockets.count))")
        await b4AsyncRec.finish(graceful: false, deadline: ContinuousClock.now.advanced(by: .milliseconds(100)))

        var b4AwaitSockets = 0
        let b4AwaitRec = LiveCaptureRecognition(
            config: AudioConfig(meetingID: "mtg-b4-await-dev", sources: [.system], recordingDirectory: dir, captureEpoch: "ep-b4-await-dev"),
            speech: SpeechSessionConfig.localQwen(hotwords: [], fallbackToApple: false, revision: 1),
            lease: nil,
            makeSocket: { _ in
                b4AwaitSockets += 1
                return LocalOnlyFixtureSocket()
            },
            onEvent: { _, _, _, _, _, _ in },
            onChange: { _, _ in }
        )
        b4AwaitRec.interruptForDeviceChange()
        check(b4AwaitRec.isAwaitingDeviceForTesting, "Expected awaitingDevice == true after interruptForDeviceChange")
        let b4AwaitLease = SpeechLease(seconds: 25)
        let b4AwaitRes = await LiveCaptureRecognition.resumeEpochFromLocalOnly(
            meetingID: "mtg-b4-await-dev",
            captureEpoch: "ep-b4-await-dev",
            resumeCloudAudio: true,
            cloudConfig: try cloudSpeechConfig(fallbackToApple: false),
            lease: b4AwaitLease
        )
        check(!b4AwaitRes.cloudAudioResumed
              && !b4AwaitLease.isValid
              && b4AwaitSockets == 0
              && b4AwaitRec.localOnlyEnforced,
              "B4: awaitingDevice must never count as cloudAudioResumed=true, got \(b4AwaitRes)")
        await b4AwaitRec.finish(graceful: false, deadline: ContinuousClock.now.advanced(by: .milliseconds(100)))

        // 8i: Codex Round-2 B2 probe — Text-only resume (`resumeCloudAudio: false`) while 16,000 pre-resume frames
        //     are queued in CaptureStream AsyncStream + 0 new post-resume input -> MUST NOT generate any post-resume
        //     new-generation `transcript.final`!
        let b2TextSource = LocalOnlyStubAudioSource()
        var b2TextEvents: [AudioEvent] = []
        let b2TextCore = AudioCore(makeSource: { _, _ in b2TextSource })
        b2TextCore.onEvent = { b2TextEvents.append($0) }
        try await b2TextCore.start(
            AudioConfig(
                meetingID: "mtg-b2-textonly",
                sources: [.system],
                recordingDirectory: dir,
                captureEpoch: "ep-b2-textonly",
                authorizationGeneration: 1
            ),
            speech: SpeechSessionConfig.localQwen(hotwords: [], fallbackToApple: false, revision: 1),
            lease: nil
        )
        _ = await LiveCaptureRecognition.switchEpochToLocalOnly(
            meetingID: "mtg-b2-textonly",
            captureEpoch: "ep-b2-textonly",
            hooks: LocalHotTakeoverHooks(
                preferredLocalProvider: "qwen_local",
                allowAppleFallback: false,
                checkQwenReady: { true },
                checkAppleStatus: { _ in "downloadable" },
                warmupQwen: {},
                acquireQwenLease: { UUID() },
                releaseQwenLease: { _ in }
            )
        )
        // Enqueue 16,000 frames (10 x 1,600 voiced + 7 x 1,600 silence that would otherwise trigger standalone VAD!)
        // synchronously BEFORE `inputTask` yields, then immediately fence & execute text-only resume (`resumeCloudAudio: false`)!
        let preResumeHostTime = mach_absolute_time()
        for _ in 0..<10 {
            b2TextSource.pushTimed(makeSinePCM(amplitude: 0.25), hostTime: preResumeHostTime)
        }
        for _ in 0..<7 {
            b2TextSource.pushTimed(makeSinePCM(amplitude: 0.0), hostTime: preResumeHostTime)
        }
        let b2TextFenceNs = DispatchTime.now().uptimeNanoseconds + 1_000
        b2TextCore.fencePreResumeCaptureQueue(epoch: "ep-b2-textonly", notBefore: b2TextFenceNs)
        let b2TextRestoredWall = Date().timeIntervalSince1970
        let b2TextRes = await LiveCaptureRecognition.resumeEpochFromLocalOnly(
            meetingID: "mtg-b2-textonly",
            captureEpoch: "ep-b2-textonly",
            resumeCloudAudio: false,
            authorizationGeneration: 5,
            restoredAt: b2TextRestoredWall
        )
        check(!b2TextRes.cloudAudioResumed && b2TextRes.matchedCount == 1,
              "Expected text-only resume on mtg-b2-textonly, got \(b2TextRes)")
        // Drain CaptureStream queue with 0 new post-resume input!
        try await Task.sleep(for: .milliseconds(90))
        let postB2TextFinals = b2TextEvents.filter {
            $0.type == "transcript.final" && ($0.authorizationGeneration ?? 0) >= 5
        }
        check(postB2TextFinals.isEmpty,
              "B2: Text-only resume with 16,000 queued pre-resume frames and 0 new input must produce 0 gen>=5 finals, got \(postB2TextFinals)")
        await b2TextCore.stop(graceful: false)

        // 8j: Codex Round-2 B4 probe — Dual-track unified upload gate (`holdAudioUpload`):
        //     Fast `system` track receives `task-started` immediately while slow `microphone` track times out at 350ms,
        //     with 16,000 bytes of live audio arriving on fast track during the 350ms handshake wait ->
        //     Fast track cloud WebSocket MUST receive STRICTLY 0 PCM bytes, `cloudAudioResumed == false`, and lease revoked!
        let dualFastSocket = LocalOnlyFixtureSocket()
        dualFastSocket.autoStart = true
        let dualSlowSocket = LocalOnlyFixtureSocket()
        dualSlowSocket.autoStart = false // Never emits task-started -> times out at 350ms!

        let dualFastSys = LiveCaptureRecognition(
            config: AudioConfig(meetingID: "mtg-b4-dual-gate", sources: [.system], recordingDirectory: dir, captureEpoch: "ep-b4-dual-gate"),
            speech: SpeechSessionConfig.localQwen(hotwords: [], fallbackToApple: false, revision: 1),
            lease: nil,
            makeSocket: { _ in dualFastSocket },
            onEvent: { _, _, _, _, _, _ in },
            onChange: { _, _ in }
        )
        let dualSlowMic = LiveCaptureRecognition(
            config: AudioConfig(meetingID: "mtg-b4-dual-gate", sources: [.microphone], recordingDirectory: dir, captureEpoch: "ep-b4-dual-gate"),
            speech: SpeechSessionConfig.localQwen(hotwords: [], fallbackToApple: false, revision: 1),
            lease: nil,
            makeSocket: { _ in dualSlowSocket },
            onEvent: { _, _, _, _, _, _ in },
            onChange: { _, _ in }
        )
        _ = await LiveCaptureRecognition.switchEpochToLocalOnly(
            meetingID: "mtg-b4-dual-gate",
            captureEpoch: "ep-b4-dual-gate",
            hooks: LocalHotTakeoverHooks(preferredLocalProvider: "none", allowAppleFallback: false, checkQwenReady: { false }, checkAppleStatus: { _ in "downloadable" })
        )
        let dualGateLease = SpeechLease(seconds: 25)
        let dualCfg = try cloudSpeechConfig(fallbackToApple: false)
        let dualResumeTask = Task { @MainActor in
            await LiveCaptureRecognition.resumeEpochFromLocalOnly(
                meetingID: "mtg-b4-dual-gate",
                captureEpoch: "ep-b4-dual-gate",
                resumeCloudAudio: true,
                cloudConfig: dualCfg,
                lease: dualGateLease,
                handshakeTimeout: .milliseconds(350)
            )
        }
        // Wait until fast track sends `run-task` and processes `task-started`, while slow track is still waiting!
        await dualFastSocket.waitForRunTask()
        try await waitUntil { dualFastSys.isCloudTaskStartedForTesting }
        // Feed 5 chunks (8,000 samples = 16,000 bytes PCM!) into fast track while slow track is mid-handshake!
        for _ in 0..<5 {
            dualFastSys.receive(makeSinePCM(amplitude: 0.3), voiced: true)
        }
        let dualGateRes = await dualResumeTask.value
        check(!dualGateRes.cloudAudioResumed
              && !dualGateLease.isValid
              && dualFastSocket.sentPCMBytes == 0
              && dualSlowSocket.sentPCMBytes == 0
              && dualFastSocket.closed
              && dualSlowSocket.closed
              && dualFastSys.localOnlyEnforced
              && dualSlowMic.localOnlyEnforced
              && !dualFastSys.isCloudActiveForTesting
              && !dualSlowMic.isCloudActiveForTesting,
              "B4: Dual-track handshake where slow track times out at 350ms must leak 0 PCM bytes on fast track (sent=\(dualFastSocket.sentPCMBytes)), res=\(dualGateRes)")
        await dualFastSys.finish(graceful: false, deadline: ContinuousClock.now.advanced(by: .milliseconds(100)))
        await dualSlowMic.finish(graceful: false, deadline: ContinuousClock.now.advanced(by: .milliseconds(100)))
        print("PASS 8/9: DesktopHost + AudioHelper + LiveCaptureRecognition B1/B2 queue fences, B4 dual-track 0-byte upload hold & resume_request_id correlation, and M3 status-check rollback verified.")
    }

    // 9. M4: Late / stale AudioHelper receipts from an older meeting or expired capture epoch
    //    must NEVER overwrite the current meeting's topbar `localOnlySwitchState` or trigger backend `/receipt` calls.
    fileprivate static func runLateStaleReceiptIsolationSmoke() async throws {
        let check: (@autoclosure () -> Bool, String) -> Void = { cond, msg in
            LocalOnlyStopSmokeMain.check(cond(), msg)
        }
        SlowBackendURLProtocol.reset()

        let controller = DesktopController()
        let urlCfg = URLSessionConfiguration.ephemeral
        urlCfg.protocolClasses = [SlowBackendURLProtocol.self]
        controller.session = URLSession(configuration: urlCfg)
        controller.port = 19879
        controller.ownerToken = "YOUR_OWNER_TOKEN"
        controller.agentToken = "YOUR_AGENT_TOKEN"
        controller.speechToken = "YOUR_SPEECH_TOKEN"
        controller.activeMeeting = "mtg-old"
        controller.activeEpoch = "ep-old"
        controller.activeInput = "live"

        let dummyHelper = Process()
        dummyHelper.executableURL = URL(fileURLWithPath: "/bin/sleep")
        dummyHelper.arguments = ["5"]
        try dummyHelper.run()
        controller.helper = dummyHelper
        let pipe = Pipe()
        controller.helperInput = pipe.fileHandleForWriting
        defer {
            controller.closing = true
            if dummyHelper.isRunning { dummyHelper.terminate() }
            controller.helper = nil
            try? pipe.fileHandleForWriting.close()
            try? pipe.fileHandleForReading.close()
        }

        // Start switchToLocalOnly on mtg-old, then immediately switch activeMeeting to mtg-new BEFORE mtg-old receipt arrives!
        controller.switchToLocalOnly(meetingID: "mtg-old", notifyBackend: false)
        check(controller.localOnlySwitchState?["meetingId"] as? String == "mtg-old",
              "Expected initial localOnlySwitchState for mtg-old")

        // 9a: Switching activeMeeting to mtg-new clears stale mtg-old banner while preserving mtg-old fence;
        //     a delayed pipe receipt from mtg-old must NOT resurrect mtg-old in localOnlySwitchState!
        controller.activeMeeting = "mtg-new"
        controller.activeEpoch = "ep-new"
        check(controller.localOnlySwitchState == nil && controller.localOnlyMeetings.contains("mtg-old"),
              "Switching activeMeeting to mtg-new must clear mtg-old UI banner while preserving mtg-old fence")

        let staleOldMeetingVerified = try JSONSerialization.data(withJSONObject: [
            "type": "speech.local_only_receipt",
            "meeting_id": "mtg-old",
            "capture_epoch": "ep-old",
            "cloud_stopped": true,
            "buffer_cleared": true,
            "fallback_provider": "qwen_local",
        ])
        controller.audioLine(staleOldMeetingVerified)
        try await Task.sleep(for: .milliseconds(25))
        check(controller.localOnlySwitchState == nil,
              "Delayed mtg-old receipt must not populate localOnlySwitchState while mtg-new is active, got \(String(describing: controller.localOnlySwitchState))")
        check(SlowBackendURLProtocol.requests.isEmpty,
              "Delayed mtg-old receipt must not fire backend HTTP requests")

        // 9b: mtg-new enters its own switchToLocalOnly (ep-new, stopping_external);
        //     neither a late unverified mtg-old receipt NOR a stale prior-epoch (ep-stale) receipt for mtg-new
        //     may corrupt mtg-new's stopping_external state!
        controller.switchToLocalOnly(meetingID: "mtg-new", notifyBackend: false)
        check(controller.localOnlySwitchState?["meetingId"] as? String == "mtg-new"
              && controller.localOnlySwitchState?["captureEpoch"] as? String == "ep-new"
              && controller.localOnlySwitchState?["state"] as? String == "stopping_external",
              "Expected mtg-new ep-new in stopping_external")

        let staleOldMeetingUnverified = try JSONSerialization.data(withJSONObject: [
            "type": "speech.local_only_receipt",
            "meeting_id": "mtg-old",
            "capture_epoch": "ep-old",
            "cloud_stopped": false,
            "buffer_cleared": false,
            "fallback_provider": "local_asr_unavailable",
        ])
        controller.audioLine(staleOldMeetingUnverified)

        let staleEpochSameMeeting = try JSONSerialization.data(withJSONObject: [
            "type": "speech.local_only_receipt",
            "meeting_id": "mtg-new",
            "capture_epoch": "ep-stale-0",
            "cloud_stopped": true,
            "buffer_cleared": false,
            "fallback_provider": "apple_local",
        ])
        controller.audioLine(staleEpochSameMeeting)
        try await Task.sleep(for: .milliseconds(25))
        check(controller.localOnlySwitchState?["meetingId"] as? String == "mtg-new"
              && controller.localOnlySwitchState?["captureEpoch"] as? String == "ep-new"
              && controller.localOnlySwitchState?["state"] as? String == "stopping_external",
              "Stale old-meeting and old-epoch receipts must not corrupt mtg-new ep-new state: \(String(describing: controller.localOnlySwitchState))")

        // Real current-epoch receipt for (mtg-new, ep-new) waits for backend 200 ACK, then settles cleanly to local_only!
        let validNewReceipt = try JSONSerialization.data(withJSONObject: [
            "type": "speech.local_only_receipt",
            "meeting_id": "mtg-new",
            "capture_epoch": "ep-new",
            "cloud_stopped": true,
            "buffer_cleared": true,
            "fallback_provider": "qwen_local",
        ])
        controller.audioLine(validNewReceipt)
        check(controller.localOnlySwitchState?["state"] as? String == "stopping_external",
              "Must stay stopping_external before backend receipt 200 ACK")
        try await waitUntil {
            controller.localOnlySwitchState?["meetingId"] as? String == "mtg-new"
                && controller.localOnlySwitchState?["captureEpoch"] as? String == "ep-new"
                && controller.localOnlySwitchState?["state"] as? String == "local_only"
        }
        check(controller.localOnlySwitchState?["meetingId"] as? String == "mtg-new"
              && controller.localOnlySwitchState?["captureEpoch"] as? String == "ep-new"
              && controller.localOnlySwitchState?["state"] as? String == "local_only",
              "Current (mtg-new, ep-new) receipt must settle cleanly to local_only, got \(String(describing: controller.localOnlySwitchState))")
        let m4Reqs = SlowBackendURLProtocol.requests
        check(m4Reqs.allSatisfy({ $0.path.contains("/mtg-new/") }),
              "Only mtg-new may hit backend receipt endpoint, never stale mtg-old: \(m4Reqs)")
        print("PASS 9/9: M4 stale old-meeting & expired-epoch receipt isolation verified.")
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
