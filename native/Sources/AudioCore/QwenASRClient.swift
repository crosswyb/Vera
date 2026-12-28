import Darwin
import Foundation

public enum QwenTaskPriority: Int, Comparable, Sendable {
    case fileChunk = 0
    case relisten = 1
    case liveRefinement = 2

    public static func < (lhs: QwenTaskPriority, rhs: QwenTaskPriority) -> Bool {
        lhs.rawValue < rhs.rawValue
    }
}

public enum QwenASRError: LocalizedError, Equatable, Sendable {
    case binaryNotFound
    case modelNotInstalled
    case skippedBackpressure
    case cancelled
    case timedOut
    case memoryPressureDegraded
    case processExited(status: Int32)
    case workerError(code: String, message: String)
    case invalidProtocolResponse

    var permitsSingleFallback: Bool {
        switch self {
        case .timedOut, .processExited, .workerError, .invalidProtocolResponse:
            return true
        case .binaryNotFound, .modelNotInstalled, .skippedBackpressure, .cancelled, .memoryPressureDegraded:
            return false
        }
    }

    public var errorDescription: String? {
        switch self {
        case .binaryNotFound:
            return "未找到 Qwen3-ASR 本机推理组件，请检查应用安装包。"
        case .modelNotInstalled:
            return "尚未安装 Qwen3-ASR 本机高精度模型，请先在语音设置中下载或导入模型。"
        case .skippedBackpressure:
            return "实时精修队列繁忙，已保留首轮快速识别结果。"
        case .cancelled:
            return "已取消本机高精度转写。"
        case .timedOut:
            return "本机高精度转写响应超时。"
        case .memoryPressureDegraded:
            return "系统可用内存紧张，已自动切回轻量识别以保护录音稳定。"
        case let .processExited(status):
            return "本机推理子进程异常退出（代码 \(status)）。"
        case let .workerError(_, message):
            return "本机高精度转写失败：\(message)"
        case .invalidProtocolResponse:
            return "本机推理子进程返回了无效响应。"
        }
    }
}

public struct QwenTranscribeRequest: Sendable {
    public let audioURL: URL
    public let startMS: Int?
    public let endMS: Int?
    public let hotwords: [String]
    public let referenceText: String?
    public let language: String?
    public let chunkDuration: Float
    public let maxTokens: Int
    public let priority: QwenTaskPriority
    public let timeoutSeconds: Double

    public init(
        audioURL: URL,
        startMS: Int? = nil,
        endMS: Int? = nil,
        hotwords: [String] = [],
        referenceText: String? = nil,
        language: String? = nil,
        chunkDuration: Float = 33.0,
        maxTokens: Int = 1024,
        priority: QwenTaskPriority = .fileChunk,
        timeoutSeconds: Double = 45.0
    ) {
        self.audioURL = audioURL
        self.startMS = startMS
        self.endMS = endMS
        self.hotwords = hotwords
        self.referenceText = referenceText
        self.language = language
        self.chunkDuration = chunkDuration
        self.maxTokens = maxTokens
        self.priority = priority
        self.timeoutSeconds = timeoutSeconds
    }

    private var batchLanguage: String? {
        language?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    }

    /// Inference options must agree. Each row keeps its original language
    /// spelling for silence, and reference text is applied locally.
    fileprivate func canShareBatch(with other: Self) -> Bool {
        priority != .liveRefinement && priority == other.priority &&
            batchLanguage == other.batchLanguage && hotwords.prefix(40) == other.hotwords.prefix(40) &&
            chunkDuration == other.chunkDuration && maxTokens == other.maxTokens &&
            timeoutSeconds == other.timeoutSeconds
    }
}

public struct QwenTranscribeResponse: Sendable, Equatable {
    public let text: String
    public let language: String?
    public let elapsedMS: Int
    public let audioMS: Int
    public let peakMemoryMB: Int

    public init(text: String, language: String?, elapsedMS: Int, audioMS: Int, peakMemoryMB: Int) {
        self.text = text
        self.language = language
        self.elapsedMS = elapsedMS
        self.audioMS = audioMS
        self.peakMemoryMB = peakMemoryMB
    }
}

private struct QwenIPCBatchItem: Encodable {
    let audio_path: String
    let start_ms: Int?
    let end_ms: Int?
    let language: String?
}

private struct QwenIPCRequest: Encodable {
    let id: String
    let op: String
    var model_dir: String?
    var audio_path: String?
    var pcm16le_mono_16k: Data?
    var start_ms: Int?
    var end_ms: Int?
    var items: [QwenIPCBatchItem]?
    var batch_size: Int?
    var hotwords: [String]?
    var language: String?
    var chunk_duration: Float?
    var max_tokens: Int?
}

private struct QwenIPCBatchItemResponse: Decodable, Sendable {
    let text: String
    let language: String?
    let audio_ms: Int?
}

private struct QwenIPCResponse: Decodable, Sendable {
    let id: String?
    let ok: Bool
    let text: String?
    let language: String?
    let results: [QwenIPCBatchItemResponse]?
    let status: String?
    let loaded: Bool?
    let elapsed_ms: Int?
    let audio_ms: Int?
    let peak_memory_mb: Int?
    let error_code: String?
    let error: String?
}

public actor QwenASRClient {
    public static let shared = QwenASRClient()
    public static let defaultOfflineBatchSize = 4
    public static let maxOfflineBatchSize = 4

    public nonisolated static func resolvedOfflineBatchSize(
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> Int {
        guard let raw = environment["VERA_QWEN_BATCH_SIZE"]?.trimmingCharacters(in: .whitespacesAndNewlines),
              !raw.isEmpty,
              let parsed = Int(raw) else {
            return defaultOfflineBatchSize
        }
        return max(1, min(parsed, maxOfflineBatchSize))
    }

    private enum QueuedPayload {
        case readiness(Data, CheckedContinuation<String, Error>)
        case single(
            request: QwenTranscribeRequest,
            continuation: CheckedContinuation<QwenTranscribeResponse, Error>
        )
        case batch(
            requests: [QwenTranscribeRequest],
            batchSize: Int,
            continuation: CheckedContinuation<[QwenTranscribeResponse], Error>
        )
    }

    private struct QueuedJob {
        let id: UUID
        let sequence: UInt64
        let priority: QwenTaskPriority
        let modelDirectory: URL?
        let payload: QueuedPayload

        func fail(with error: Error) {
            switch payload {
            case let .readiness(_, continuation):
                continuation.resume(throwing: error)
            case let .single(_, continuation):
                continuation.resume(throwing: error)
            case let .batch(_, _, continuation):
                continuation.resume(throwing: error)
            }
        }
    }

    private final class ActiveProcess: @unchecked Sendable {
        let process: Process
        let stdinHandle: FileHandle
        let stdoutHandle: FileHandle
        var warmedModelPath: String?
        var supportsBatch = true
        var readCarryover = Data()

        init(process: Process, stdinHandle: FileHandle, stdoutHandle: FileHandle) {
            self.process = process
            self.stdinHandle = stdinHandle
            self.stdoutHandle = stdoutHandle
        }
    }

    private final class SyncProcessBox: @unchecked Sendable {
        private let lock = NSLock()
        private var current: ActiveProcess?

        func store(_ active: ActiveProcess) {
            lock.withLock { current = active }
        }

        func clear(matching process: Process? = nil) -> ActiveProcess? {
            lock.withLock {
                guard let existing = current else { return nil }
                if let process, existing.process !== process { return nil }
                current = nil
                return existing
            }
        }
    }

    private let binaryOverride: URL?
    private let modelDirectoryOverride: URL?
    private let idleTimeoutSeconds: Double
    private let maxLiveBacklog: Int
    private nonisolated let syncProcessBox = SyncProcessBox()

    private var queue: [QueuedJob] = []
    private var nextSequence: UInt64 = 0
    private var isProcessing = false
    private var activeJobID: UUID?
    private var activeJobFailure: QwenASRError?
    private var activeProcess: ActiveProcess?
    private var idleTimerTask: Task<Void, Never>?
    private var keepAliveLeases: Set<UUID> = []

    public init(
        binaryOverride: URL? = nil,
        modelDirectoryOverride: URL? = nil,
        idleTimeoutSeconds: Double = 45.0,
        maxLiveBacklog: Int = 6
    ) {
        self.binaryOverride = binaryOverride
        self.modelDirectoryOverride = modelDirectoryOverride
        self.idleTimeoutSeconds = idleTimeoutSeconds
        self.maxLiveBacklog = max(1, maxLiveBacklog)
    }

    public var pendingLiveCount: Int {
        queue.filter { $0.priority == .liveRefinement }.count
    }

    public var queuedJobCount: Int {
        queue.count
    }

    public var isWorkerRunning: Bool {
        activeProcess?.process.isRunning == true
    }

    public func acquireLiveSessionLease() -> UUID {
        let id = UUID()
        keepAliveLeases.insert(id)
        idleTimerTask?.cancel()
        idleTimerTask = nil
        return id
    }

    public func releaseLiveSessionLease(_ id: UUID) async {
        keepAliveLeases.remove(id)
        if keepAliveLeases.isEmpty && queue.isEmpty && !isProcessing {
            await shutdown()
        } else {
            scheduleIdleTimerIfNeeded()
        }
    }

    public func warmup(modelDirectory: URL? = nil, timeoutSeconds: Double = 30.0) async throws {
        let modelDir = try await resolveVerifiedModelDirectory(explicit: modelDirectory)
        idleTimerTask?.cancel()
        idleTimerTask = nil
        while isProcessing {
            try await Task.sleep(for: .milliseconds(20))
        }
        if let active = activeProcess, active.process.isRunning, active.warmedModelPath == modelDir.path {
            scheduleIdleTimerIfNeeded()
            return
        }
        isProcessing = true
        defer {
            isProcessing = false
            if queue.isEmpty {
                scheduleIdleTimerIfNeeded()
            } else {
                Task { await self.processNextIfNeeded() }
            }
        }
        let req = QwenIPCRequest(id: "warmup-\(UUID().uuidString)", op: "warmup", model_dir: modelDir.path)
        let resp = try await sendIPCRequest(req, timeoutSeconds: timeoutSeconds)
        guard resp.ok else {
            throw QwenASRError.workerError(code: resp.error_code ?? "warmup_failed", message: resp.error ?? "模型预热失败")
        }
        activeProcess?.warmedModelPath = modelDir.path
    }

    public func probe(sampleURL: URL, modelDirectory: URL? = nil) async throws -> QwenTranscribeResponse {
        let req = QwenTranscribeRequest(
            audioURL: sampleURL,
            hotwords: [],
            language: nil,
            chunkDuration: 30.0,
            maxTokens: 256,
            priority: .relisten,
            timeoutSeconds: 35.0
        )
        let resp = try await transcribe(req, modelDirectory: modelDirectory)
        return resp
    }

    /// No file fallback. Only bounded, mono, little-endian 16 kHz input crosses the private pipe.
    func probePCM(_ samples: [Int16]) async throws -> String {
        guard !samples.isEmpty, samples.count <= SpeechPCM.rate * 5 else {
            throw AudioCoreError.invalidConfig("Invalid probe length.")
        }
        return try await enqueueSingle(priority: .relisten, modelDirectory: nil) {
            .readiness(SpeechPCM.bytes(samples), $0)
        }
    }

    public func transcribe(_ request: QwenTranscribeRequest, modelDirectory: URL? = nil) async throws -> QwenTranscribeResponse {
        try await enqueueSingle(priority: request.priority, modelDirectory: modelDirectory) {
            .single(request: request, continuation: $0)
        }
    }

    private func enqueueSingle<Value: Sendable>(
        priority: QwenTaskPriority, modelDirectory: URL?,
        payload: (CheckedContinuation<Value, Error>) -> QueuedPayload
    ) async throws -> Value {
        idleTimerTask?.cancel()
        idleTimerTask = nil

        let jobID = UUID()

        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Value, Error>) in
                if Task.isCancelled {
                    continuation.resume(throwing: QwenASRError.cancelled)
                    return
                }
                if priority == .liveRefinement {
                    let liveQueued = queue.enumerated().filter { $0.element.priority == .liveRefinement }
                    if liveQueued.count >= maxLiveBacklog, let oldest = liveQueued.first {
                        let evicted = queue.remove(at: oldest.offset)
                        evicted.fail(with: QwenASRError.skippedBackpressure)
                    }
                }
                nextSequence &+= 1
                let seq = nextSequence
                let job = QueuedJob(
                    id: jobID,
                    sequence: seq,
                    priority: priority,
                    modelDirectory: modelDirectory,
                    payload: payload(continuation)
                )
                queue.append(job)
                queue.sort { a, b in
                    if a.priority != b.priority {
                        return a.priority > b.priority
                    }
                    return a.sequence < b.sequence
                }
                Task { await self.processNextIfNeeded() }
            }
        } onCancel: {
            Task { await self.cancelQueuedJob(id: jobID) }
        }
    }

    /// Submit bounded runs of compatible offline requests in order. Only the failed
    /// group is retried as singles when a worker cannot handle a batch.
    public func transcribeBatch(
        _ requests: [QwenTranscribeRequest],
        modelDirectory: URL? = nil,
        batchSize: Int? = nil
    ) async throws -> [QwenTranscribeResponse] {
        guard !requests.isEmpty else { return [] }
        let effectiveBatchSize = max(
            1,
            min(batchSize ?? Self.resolvedOfflineBatchSize(), Self.maxOfflineBatchSize)
        )
        var results: [QwenTranscribeResponse] = []
        results.reserveCapacity(requests.count)
        while results.count < requests.count {
            try Task.checkCancellation()
            let start = results.count
            var end = start + 1
            while end < requests.count, end - start < effectiveBatchSize,
                  requests[start].canShareBatch(with: requests[end]) {
                end += 1
            }
            if end - start > 1 && activeProcess?.supportsBatch != false {
                do {
                    let group = try await transcribeBatchOnce(
                        Array(requests[start..<end]), batchSize: effectiveBatchSize, modelDirectory: modelDirectory
                    )
                    results.append(contentsOf: group)
                    continue
                } catch is CancellationError {
                    throw QwenASRError.cancelled
                } catch let error as QwenASRError where !error.permitsSingleFallback {
                    throw error
                } catch {
                    try Task.checkCancellation()
                }
            }
            for request in requests[start..<end] {
                try Task.checkCancellation()
                results.append(try await transcribe(request, modelDirectory: modelDirectory))
            }
        }
        return results
    }

    /// A single IPC attempt. Parity checks must never silently switch to singles.
    func transcribeBatchOnce(
        _ requests: [QwenTranscribeRequest],
        batchSize: Int,
        modelDirectory: URL? = nil
    ) async throws -> [QwenTranscribeResponse] {
        guard let first = requests.first, requests.count >= 2,
              requests.count <= batchSize, batchSize <= Self.maxOfflineBatchSize,
              requests.dropFirst().allSatisfy({ first.canShareBatch(with: $0) }) else {
            throw QwenASRError.invalidProtocolResponse
        }
        idleTimerTask?.cancel()
        idleTimerTask = nil

        let jobID = UUID()

        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<[QwenTranscribeResponse], Error>) in
                if Task.isCancelled {
                    continuation.resume(throwing: QwenASRError.cancelled)
                    return
                }
                nextSequence &+= 1
                let seq = nextSequence
                let job = QueuedJob(
                    id: jobID,
                    sequence: seq,
                    priority: first.priority,
                    modelDirectory: modelDirectory,
                    payload: .batch(requests: requests, batchSize: batchSize, continuation: continuation)
                )
                queue.append(job)
                queue.sort { a, b in
                    if a.priority != b.priority {
                        return a.priority > b.priority
                    }
                    return a.sequence < b.sequence
                }
                Task { await self.processNextIfNeeded() }
            }
        } onCancel: {
            Task { await self.cancelQueuedJob(id: jobID) }
        }
    }

    /// Keep at most `maxTailItems` newest live refinement items so stopping a meeting finishes promptly.
    func trimLiveRefinements(maxTailItems: Int, before deadline: ContinuousClock.Instant? = nil) {
        guard !Task.isCancelled, deadline.map({ ContinuousClock.now < $0 }) ?? true else { return }
        let liveItems = queue.filter { $0.priority == .liveRefinement }.sorted { $0.sequence < $1.sequence }
        if liveItems.count > maxTailItems {
            let dropCount = liveItems.count - maxTailItems
            let dropIDs = Set(liveItems.prefix(dropCount).map(\.id))
            var remaining: [QueuedJob] = []
            for job in queue {
                if dropIDs.contains(job.id) {
                    job.fail(with: QwenASRError.skippedBackpressure)
                } else {
                    remaining.append(job)
                }
            }
            queue = remaining
        }
    }

    public func drainLiveRefinements(maxTailItems: Int = 2, timeoutSeconds: Double = 6.0) async {
        trimLiveRefinements(maxTailItems: maxTailItems)
        let deadline = ContinuousClock.now.advanced(by: .milliseconds(Int(max(0.2, timeoutSeconds) * 1000)))
        while !Task.isCancelled, ContinuousClock.now < deadline {
            let hasLivePending = queue.contains { $0.priority == .liveRefinement }
            if !hasLivePending && !isProcessing {
                return
            }
            try? await Task.sleep(for: .milliseconds(35))
        }
    }

    public func shutdownIfIdle() async {
        if keepAliveLeases.isEmpty && queue.isEmpty && !isProcessing {
            await shutdown()
        }
    }

    public func terminateImmediatelyForMemoryPressure() {
        idleTimerTask?.cancel()
        idleTimerTask = nil
        if activeJobID != nil {
            activeJobFailure = .memoryPressureDegraded
        }
        let pending = queue
        queue.removeAll()
        for job in pending {
            job.fail(with: QwenASRError.memoryPressureDegraded)
        }
        forceKillProcess()
    }

    /// Non-isolated synchronous teardown hook safe to call from `applicationWillTerminate` or `SIGTERM` handlers.
    public nonisolated func terminateProcessSynchronously() {
        guard let active = syncProcessBox.clear() else { return }
        try? active.stdinHandle.close()
        let proc = active.process
        let pid = proc.processIdentifier
        if proc.isRunning {
            proc.terminate()
            for _ in 0..<8 {
                if !proc.isRunning { break }
                usleep(15_000)
            }
            if proc.isRunning && pid > 0 {
                _ = Darwin.kill(pid, SIGKILL)
            }
            proc.waitUntilExit()
        }
        try? active.stdoutHandle.close()
    }

    public func shutdown() async {
        idleTimerTask?.cancel()
        idleTimerTask = nil
        let pending = queue
        queue.removeAll()
        for job in pending {
            job.fail(with: QwenASRError.cancelled)
        }
        if activeJobID != nil, activeJobFailure == nil {
            activeJobFailure = .cancelled
        }
        guard let active = activeProcess else { return }
        activeProcess = nil
        _ = syncProcessBox.clear(matching: active.process)
        let readerInFlight = isProcessing
        if active.process.isRunning {
            if !readerInFlight {
                let payload = (try? JSONEncoder().encode(QwenIPCRequest(id: "shutdown", op: "shutdown"))) ?? Data()
                var line = payload
                line.append(0x0A)
                try? active.stdinHandle.write(contentsOf: line)
            }
            try? active.stdinHandle.close()

            let pid = active.process.processIdentifier
            let exitedGracefully = await Task.detached { () -> Bool in
                if !readerInFlight {
                    for _ in 0..<25 {
                        if !active.process.isRunning { return true }
                        try? await Task.sleep(for: .milliseconds(20))
                    }
                }
                if active.process.isRunning {
                    active.process.terminate()
                    for _ in 0..<15 {
                        if !active.process.isRunning { return true }
                        try? await Task.sleep(for: .milliseconds(20))
                    }
                }
                if active.process.isRunning && pid > 0 {
                    _ = Darwin.kill(pid, SIGKILL)
                }
                active.process.waitUntilExit()
                return true
            }.value
            _ = exitedGracefully
        } else {
            try? active.stdinHandle.close()
        }
        if !readerInFlight {
            try? active.stdoutHandle.close()
        }
    }

    // MARK: - Private Queue & Subprocess Execution

    private func cancelQueuedJob(id: UUID) {
        if let idx = queue.firstIndex(where: { $0.id == id }) {
            let job = queue.remove(at: idx)
            job.fail(with: QwenASRError.cancelled)
            return
        }
        if activeJobID == id, activeJobFailure == nil {
            activeJobFailure = .cancelled
            if keepAliveLeases.isEmpty && queue.isEmpty {
                forceKillProcess()
            }
        }
    }

    private func processNextIfNeeded() async {
        guard !isProcessing else { return }
        guard !queue.isEmpty else {
            scheduleIdleTimerIfNeeded()
            return
        }
        isProcessing = true
        let job = queue.removeFirst()
        activeJobID = job.id
        activeJobFailure = nil
        defer {
            activeJobID = nil
            activeJobFailure = nil
            isProcessing = false
            if queue.isEmpty {
                scheduleIdleTimerIfNeeded()
            } else {
                Task { await self.processNextIfNeeded() }
            }
        }

        do {
            let modelDir = try await resolveVerifiedModelDirectory(explicit: job.modelDirectory)
            if let activeJobFailure { throw activeJobFailure }
            switch job.payload {
            case let .readiness(pcm, continuation):
                let request = QwenIPCRequest(id: job.id.uuidString, op: "probe_pcm",
                                             model_dir: modelDir.path, pcm16le_mono_16k: pcm, max_tokens: 256)
                let response = try await sendIPCRequest(request, timeoutSeconds: 35)
                if let activeJobFailure { throw activeJobFailure }
                guard response.ok, let text = response.text else { throw QwenASRError.invalidProtocolResponse }
                continuation.resume(returning: Self.normalizeTranscript(text, hotwords: [], referenceText: nil))

            case let .single(request, continuation):
                let ipcReq = QwenIPCRequest(
                    id: job.id.uuidString,
                    op: "transcribe",
                    model_dir: modelDir.path,
                    audio_path: request.audioURL.path,
                    start_ms: request.startMS,
                    end_ms: request.endMS,
                    hotwords: request.hotwords.isEmpty ? nil : Array(request.hotwords.prefix(40)),
                    language: request.language,
                    chunk_duration: request.chunkDuration,
                    max_tokens: request.maxTokens
                )
                let resp = try await sendIPCRequest(ipcReq, timeoutSeconds: request.timeoutSeconds)
                if let activeJobFailure { throw activeJobFailure }
                guard resp.ok else {
                    throw QwenASRError.workerError(
                        code: resp.error_code ?? "transcribe_failed",
                        message: resp.error ?? "转写子进程返回错误"
                    )
                }
                guard let text = resp.text else { throw QwenASRError.invalidProtocolResponse }
                activeProcess?.warmedModelPath = modelDir.path
                let normalizedText = Self.normalizeTranscript(
                    text,
                    hotwords: request.hotwords,
                    referenceText: request.referenceText
                )
                continuation.resume(returning: QwenTranscribeResponse(
                    text: normalizedText,
                    language: resp.language,
                    elapsedMS: resp.elapsed_ms ?? 0,
                    audioMS: resp.audio_ms ?? 0,
                    peakMemoryMB: resp.peak_memory_mb ?? 0
                ))

            case let .batch(requests, batchSize, continuation):
                guard let first = requests.first else {
                    continuation.resume(returning: [])
                    return
                }
                let batchItems = requests.map {
                    QwenIPCBatchItem(
                        audio_path: $0.audioURL.path,
                        start_ms: $0.startMS,
                        end_ms: $0.endMS,
                        language: $0.language == first.language ? nil : $0.language
                    )
                }
                let batchTimeout = max(
                    first.timeoutSeconds,
                    requests.reduce(0.0) { max($0, $1.timeoutSeconds) } * Double(requests.count)
                )
                let ipcReq = QwenIPCRequest(
                    id: job.id.uuidString,
                    op: "transcribe_batch",
                    model_dir: modelDir.path,
                    items: batchItems,
                    batch_size: batchSize,
                    hotwords: first.hotwords.isEmpty ? nil : Array(first.hotwords.prefix(40)),
                    language: first.language,
                    chunk_duration: first.chunkDuration,
                    max_tokens: first.maxTokens
                )
                let resp = try await sendIPCRequest(ipcReq, timeoutSeconds: batchTimeout)
                if let activeJobFailure { throw activeJobFailure }
                if !resp.ok && resp.error_code == "unknown_op" {
                    // Cache the legacy worker's limitation only for this process.
                    activeProcess?.supportsBatch = false
                }
                guard resp.ok, let rawResults = resp.results, rawResults.count == requests.count else {
                    throw QwenASRError.workerError(
                        code: resp.error_code ?? "transcribe_batch_failed",
                        message: resp.error ?? "批量转写子进程返回错误"
                    )
                }
                activeProcess?.warmedModelPath = modelDir.path
                let elapsedMS = resp.elapsed_ms ?? 0
                let peakMB = resp.peak_memory_mb ?? 0
                let normalizedResponses = zip(requests, rawResults).map { req, item in
                    QwenTranscribeResponse(
                        text: Self.normalizeTranscript(
                            item.text,
                            hotwords: req.hotwords,
                            referenceText: req.referenceText
                        ),
                        language: item.language,
                        elapsedMS: elapsedMS,
                        audioMS: item.audio_ms ?? 0,
                        peakMemoryMB: peakMB
                    )
                }
                continuation.resume(returning: normalizedResponses)
            }
        } catch {
            if let activeJobFailure {
                job.fail(with: activeJobFailure)
            } else {
                job.fail(with: error)
            }
        }
    }

    private func scheduleIdleTimerIfNeeded() {
        idleTimerTask?.cancel()
        guard activeProcess != nil, keepAliveLeases.isEmpty, queue.isEmpty, !isProcessing else {
            idleTimerTask = nil
            return
        }
        let delayMS = Int(max(0.25, idleTimeoutSeconds) * 1000)
        idleTimerTask = Task {
            do {
                try await Task.sleep(for: .milliseconds(delayMS))
            } catch {
                return
            }
            if self.keepAliveLeases.isEmpty && self.queue.isEmpty && !self.isProcessing {
                await self.shutdown()
            }
        }
    }

    private func resolveVerifiedModelDirectory(explicit: URL?) async throws -> URL {
        if let explicit {
            return explicit
        }
        if let modelDirectoryOverride {
            return modelDirectoryOverride
        }
        let installed = await QwenModelManager.shared.isInstalled()
        guard installed else {
            throw QwenASRError.modelNotInstalled
        }
        return QwenModelManager.shared.modelDirectoryURL
    }

    public static func locateWorkerBinary(override: URL? = nil) -> URL? {
        let fm = FileManager.default
        if let override, fm.isExecutableFile(atPath: override.path) {
            return override
        }
        if let envPath = ProcessInfo.processInfo.environment["ZSJH_QWEN_ASR_BIN"],
           !envPath.isEmpty,
           fm.isExecutableFile(atPath: envPath) {
            return URL(fileURLWithPath: envPath)
        }

        // Walk current executable / bundle ancestors so both DesktopHost and nested ZSJHAudioHelper.app find Contents/Helpers/ZSJHQwenASR.
        var seeds: [URL] = [Bundle.main.bundleURL]
        if let execURL = Bundle.main.executableURL {
            seeds.append(execURL.deletingLastPathComponent())
        }
        for seed in seeds {
            var cursor = seed.standardizedFileURL
            for _ in 0..<8 {
                let helperCandidate = cursor.appendingPathComponent("Contents/Helpers/ZSJHQwenASR")
                if fm.isExecutableFile(atPath: helperCandidate.path) {
                    return helperCandidate
                }
                let directCandidate = cursor.appendingPathComponent("ZSJHQwenASR")
                if fm.isExecutableFile(atPath: directCandidate.path) {
                    return directCandidate
                }
                let buildCandidate = cursor.appendingPathComponent("native/build/ZSJHQwenASR")
                if fm.isExecutableFile(atPath: buildCandidate.path) {
                    return buildCandidate
                }
                let parent = cursor.deletingLastPathComponent()
                if parent.path == cursor.path { break }
                cursor = parent
            }
        }
        return nil
    }

    public nonisolated static func makeSanitizedWorkerEnvironment(
        hostEnvironment: [String: String] = ProcessInfo.processInfo.environment
    ) -> [String: String] {
        let allowedKeys: Set<String> = [
            "HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE",
            "__CF_USER_TEXT_ENCODING", "ZSJH_MLX_SHADERS_JSON", "VERA_QWEN_BATCH_SIZE",
        ]
        var values = hostEnvironment.filter { allowedKeys.contains($0.key) }
        values["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
        return values
    }

    private func ensureWorkerProcess() throws -> ActiveProcess {
        if let active = activeProcess, active.process.isRunning {
            return active
        }
        if let stale = activeProcess {
            _ = syncProcessBox.clear(matching: stale.process)
        }
        activeProcess = nil
        guard let binaryURL = Self.locateWorkerBinary(override: binaryOverride) else {
            throw QwenASRError.binaryNotFound
        }

        let proc = Process()
        let stdinPipe = Pipe()
        let stdoutPipe = Pipe()
        proc.executableURL = binaryURL
        proc.environment = Self.makeSanitizedWorkerEnvironment()
        proc.standardInput = stdinPipe
        proc.standardOutput = stdoutPipe
        proc.standardError = FileHandle.nullDevice
        try proc.run()

        let active = ActiveProcess(
            process: proc,
            stdinHandle: stdinPipe.fileHandleForWriting,
            stdoutHandle: stdoutPipe.fileHandleForReading
        )
        activeProcess = active
        syncProcessBox.store(active)
        return active
    }

    private func forceKillProcess() {
        guard let active = activeProcess else { return }
        activeProcess = nil
        _ = syncProcessBox.clear(matching: active.process)
        try? active.stdinHandle.close()
        if !isProcessing {
            try? active.stdoutHandle.close()
        }
        if active.process.isRunning {
            let pid = active.process.processIdentifier
            active.process.terminate()
            if pid > 0 {
                _ = Darwin.kill(pid, SIGKILL)
            }
        }
    }

    private struct ReadLinePayload: Sendable {
        let line: Data
        let carryover: Data
    }

    /// The base64 envelope can exceed a pipe buffer. Keep the actor available
    /// for cancellation even if the worker never starts reading its stdin.
    private func writeProbe(_ payload: Data, to active: ActiveProcess) async throws {
        let fd = active.stdinHandle.fileDescriptor
        let flags = fcntl(fd, F_GETFL)
        guard flags >= 0, fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0 else {
            throw QwenASRError.invalidProtocolResponse
        }
        defer {
            if activeProcess === active { _ = fcntl(fd, F_SETFL, flags) }
        }
        var sent = 0
        let deadline = ContinuousClock.now.advanced(by: .seconds(8))
        while sent < payload.count {
            guard activeProcess === active else { throw QwenASRError.cancelled }
            guard ContinuousClock.now < deadline else { throw QwenASRError.timedOut }
            let count = payload.withUnsafeBytes {
                Darwin.write(fd, $0.baseAddress!.advanced(by: sent), $0.count - sent)
            }
            if count > 0 {
                sent += count
            } else if errno == EAGAIN || errno == EINTR {
                try await Task.sleep(for: .milliseconds(5))
            } else {
                throw QwenASRError.invalidProtocolResponse
            }
        }
    }

    private func sendIPCRequest(_ request: QwenIPCRequest, timeoutSeconds: Double) async throws -> QwenIPCResponse {
        let active = try ensureWorkerProcess()
        defer {
            if activeProcess?.process !== active.process {
                try? active.stdoutHandle.close()
            }
        }
        var payload = try JSONEncoder().encode(request)
        payload.append(0x0A)

        do {
            if request.pcm16le_mono_16k != nil {
                try await writeProbe(payload, to: active)
            } else {
                try active.stdinHandle.write(contentsOf: payload)
            }
        } catch {
            forceKillProcess()
            if let failure = error as? QwenASRError { throw failure }
            throw QwenASRError.processExited(status: active.process.isRunning ? -1 : active.process.terminationStatus)
        }

        let stdoutFD = active.stdoutHandle.fileDescriptor
        let proc = active.process
        let initialCarryover = active.readCarryover
        active.readCarryover = Data()
        // Batch budgets can exceed poll's Int32 milliseconds even for finite inputs.
        let timeoutMS = timeoutSeconds.isFinite
            ? Int(min(Double(Int32.max), max(250, timeoutSeconds * 1000)))
            : 250

        let lineResult: Result<ReadLinePayload, QwenASRError> = await Task.detached {
            var buffer = initialCarryover
            if let nl = buffer.firstIndex(of: 0x0A) {
                let line = buffer.subdata(in: 0..<nl)
                let rest = (nl + 1 < buffer.count) ? buffer.subdata(in: (nl + 1)..<buffer.count) : Data()
                return .success(ReadLinePayload(line: line, carryover: rest))
            }
            var chunk = [UInt8](repeating: 0, count: 4096)
            let deadline = ContinuousClock.now.advanced(by: .milliseconds(timeoutMS))

            while ContinuousClock.now < deadline {
                let remaining = deadline - ContinuousClock.now
                let remMS = max(1, Int32(remaining.components.seconds * 1000 + remaining.components.attoseconds / 1_000_000_000_000_000))
                var pfd = pollfd(fd: stdoutFD, events: Int16(POLLIN), revents: 0)
                let ready = Darwin.poll(&pfd, 1, min(remMS, 100))
                if ready > 0 {
                    if (pfd.revents & Int16(POLLIN)) != 0 {
                        let n = chunk.withUnsafeMutableBytes { rawBuf -> Int in
                            guard let base = rawBuf.baseAddress else { return -1 }
                            return Darwin.read(stdoutFD, base, 4096)
                        }
                        if n > 0 {
                            let searchStart = buffer.count
                            buffer.append(contentsOf: chunk[0..<n])
                            if buffer.count > 2_000_000 {
                                return .failure(.invalidProtocolResponse)
                            }
                            if let nl = buffer[searchStart..<buffer.count].firstIndex(of: 0x0A) {
                                let line = buffer.subdata(in: 0..<nl)
                                let rest = (nl + 1 < buffer.count) ? buffer.subdata(in: (nl + 1)..<buffer.count) : Data()
                                return .success(ReadLinePayload(line: line, carryover: rest))
                            }
                            continue
                        } else if n == 0 {
                            proc.waitUntilExit()
                            return .failure(.processExited(status: proc.terminationStatus))
                        } else if errno == EINTR {
                            continue
                        } else {
                            return .failure(.processExited(status: proc.isRunning ? -1 : proc.terminationStatus))
                        }
                    }
                    if (pfd.revents & Int16(POLLHUP | POLLERR | POLLNVAL)) != 0 {
                        proc.waitUntilExit()
                        return .failure(.processExited(status: proc.terminationStatus))
                    }
                } else if ready == 0 {
                    if !proc.isRunning {
                        return .failure(.processExited(status: proc.terminationStatus))
                    }
                } else if errno != EINTR {
                    return .failure(.processExited(status: proc.isRunning ? -1 : proc.terminationStatus))
                }
            }
            return .failure(.timedOut)
        }.value

        switch lineResult {
        case let .success(payloadOut):
            active.readCarryover = payloadOut.carryover
            guard let decoded = try? JSONDecoder().decode(QwenIPCResponse.self, from: payloadOut.line),
                  decoded.id == nil || decoded.id == request.id else {
                forceKillProcess()
                throw QwenASRError.invalidProtocolResponse
            }
            return decoded
        case let .failure(err):
            forceKillProcess()
            throw err
        }
    }

    private static let trailingWrapCharacters = CharacterSet(charactersIn: " \t\r\n\"'”’）)】》]")
    private static let dynamicTokenRegex = try! NSRegularExpression(pattern: #"[A-Za-z][A-Za-z0-9._-]{1,15}"#)
    private static let allowedModelTokenRegex = try! NSRegularExpression(
        pattern: #"(?<![A-Za-z0-9])([A-Za-z]{1,4}(?:-[A-Za-z])?\d{1,4})(?![A-Za-z0-9])"#
    )
    private static let spacedAcronymRegex = try! NSRegularExpression(
        pattern: #"(?<![A-Za-z0-9])([A-Z](?:[ \t]+[A-Z])+)(?![A-Za-z0-9])"#
    )
    private static let modelCnDigitsRegex = try! NSRegularExpression(
        pattern: #"(?<![A-Za-z0-9])([A-Z]{1,3}(?:-[A-Z])?)[ \t]*([零〇一二三四五六七八九]{2,4})(?![零〇一二三四五六七八九十百千万亿个条点月年天次项页章位名种家倍成层步轮代版级类号季线节人多台张块颗路套批])"#
    )
    private static let modelCnCardinalRegex = try! NSRegularExpression(
        pattern: #"(?<![A-Za-z0-9])([A-Z]{1,2})[ \t]*(二十|三十|四十|八十|九十|一百|二百|两百|八百)(?![零〇一二三四五六七八九十百千万亿个条点月年天次项页章位名种家倍成层步轮代版级类号季线节人多台张块颗路套批])"#
    )
    private static let cnDigitMap: [Character: Character] = [
        "零": "0", "〇": "0", "一": "1", "二": "2", "三": "3",
        "四": "4", "五": "5", "六": "6", "七": "7", "八": "8", "九": "9",
    ]
    private static let cnCardinalMap: [String: String] = [
        "二十": "20", "三十": "30", "四十": "40", "八十": "80", "九十": "90",
        "一百": "100", "二百": "200", "两百": "200", "八百": "800",
    ]

    nonisolated public static func shouldFinalizeDualPassUtterance(
        latestText: String,
        elapsed: Double,
        silenceSeconds: Double
    ) -> Bool {
        let trimmed = latestText.trimmingCharacters(in: trailingWrapCharacters)
        let lastChar = trimmed.last
        let hasSentencePunct = lastChar.map { "。！？；.!?;".contains($0) } ?? false
        let hasClauseComma = lastChar.map { "，、,".contains($0) } ?? false
        let pauseThreshold = hasSentencePunct ? 0.38 : 0.85
        let minElapsed = hasSentencePunct ? 1.05 : 1.15
        let reachedPause = silenceSeconds >= pauseThreshold && elapsed >= minElapsed
        let reachedBreathSplit = elapsed >= 7.0
            && (silenceSeconds >= 0.32 || (hasClauseComma && silenceSeconds >= 0.18))
        let reachedLimit = elapsed >= 11.0
        return reachedPause || reachedBreathSplit || reachedLimit
    }

    nonisolated public static func mergedSegmentHotwords(
        base: [String],
        applePass1Text: String,
        limit: Int = 40,
        maxUTF8Bytes: Int = 400
    ) -> [String] {
        let cap = max(1, limit)
        let byteCap = max(0, maxUTF8Bytes)
        var out: [String] = []
        out.reserveCapacity(min(cap, base.count + 8))
        var seen = Set<String>()
        var usedBytes = 0

        func appendTerm(_ raw: String) {
            guard out.count < cap else { return }
            let cleaned = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            guard (2...32).contains(cleaned.count) else { return }
            let key = cleaned.lowercased()
            guard !seen.contains(key) else { return }
            let sepBytes = out.isEmpty ? 0 : 3 // "、".utf8.count == 3
            let termBytes = cleaned.utf8.count
            guard usedBytes + sepBytes + termBytes <= byteCap else { return }
            seen.insert(key)
            usedBytes += sepBytes + termBytes
            out.append(cleaned)
        }

        if !applePass1Text.isEmpty {
            let ns = applePass1Text as NSString
            let matches = dynamicTokenRegex.matches(in: applePass1Text, range: NSRange(location: 0, length: ns.length))
            for m in matches {
                let raw = ns.substring(with: m.range).trimmingCharacters(in: CharacterSet(charactersIn: "._-"))
                guard (2...16).contains(raw.count) else { continue }
                let asciiLetters = raw.unicodeScalars.filter { ("a"..."z").contains($0) || ("A"..."Z").contains($0) }
                guard !asciiLetters.isEmpty else { continue }
                let allUpper = asciiLetters.allSatisfy { ("A"..."Z").contains($0) }
                let hasDigit = raw.unicodeScalars.contains { ("0"..."9").contains($0) }
                if allUpper || hasDigit {
                    appendTerm(raw)
                }
            }
        }

        for term in base {
            appendTerm(term)
        }
        return out
    }

    nonisolated private static func extractAllowedModelTokens(
        hotwords: [String],
        referenceText: String?
    ) -> Set<String> {
        var allowed = Set<String>()
        for item in hotwords {
            let cleaned = item.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !cleaned.isEmpty else { continue }
            allowed.insert(cleaned.lowercased())
            let ns = cleaned as NSString
            let matches = allowedModelTokenRegex.matches(in: cleaned, range: NSRange(location: 0, length: ns.length))
            for m in matches {
                allowed.insert(ns.substring(with: m.range(at: 1)).lowercased())
            }
        }
        if let referenceText, !referenceText.isEmpty {
            let ns = referenceText as NSString
            let matches = allowedModelTokenRegex.matches(in: referenceText, range: NSRange(location: 0, length: ns.length))
            for m in matches {
                allowed.insert(ns.substring(with: m.range(at: 1)).lowercased())
            }
        }
        return allowed
    }

    private static let optionPairSet: Set<String> = ["AB", "BC", "CD", "AC", "AD", "BD"]

    nonisolated public static func normalizeTranscript(
        _ text: String,
        hotwords: [String] = [],
        referenceText: String? = nil
    ) -> String {
        guard !text.isEmpty else { return text }
        let mutable = NSMutableString(string: text)

        let acronymMatches = spacedAcronymRegex.matches(
            in: mutable as String,
            range: NSRange(location: 0, length: mutable.length)
        )
        for m in acronymMatches.reversed() {
            let group = mutable.substring(with: m.range(at: 1))
            let collapsed = group
                .replacingOccurrences(of: " ", with: "")
                .replacingOccurrences(of: "\t", with: "")
            if optionPairSet.contains(collapsed) {
                let tailStart = m.range.location + m.range.length
                let tail = tailStart < mutable.length
                    ? mutable.substring(from: tailStart).trimmingCharacters(in: CharacterSet(charactersIn: " \t"))
                    : ""
                if !tail.hasPrefix("测试") {
                    continue
                }
            }
            mutable.replaceCharacters(in: m.range(at: 1), with: collapsed)
        }

        let fullRange = NSRange(location: 0, length: mutable.length)
        let digitMatches = modelCnDigitsRegex.matches(in: mutable as String, range: fullRange)
        let cardinalMatches = modelCnCardinalRegex.matches(in: mutable as String, range: fullRange)
        guard !digitMatches.isEmpty || !cardinalMatches.isEmpty else {
            return mutable as String
        }

        let allowed = extractAllowedModelTokens(hotwords: hotwords, referenceText: referenceText)
        guard !allowed.isEmpty else {
            return mutable as String
        }

        for m in digitMatches.reversed() {
            let prefix = mutable.substring(with: m.range(at: 1))
            let cnDigits = mutable.substring(with: m.range(at: 2))
            let converted = String(cnDigits.map { cnDigitMap[$0] ?? $0 })
            let candidate = prefix + converted
            if allowed.contains(candidate.lowercased()) {
                mutable.replaceCharacters(in: m.range, with: candidate)
            }
        }

        let refreshedRange = NSRange(location: 0, length: mutable.length)
        let refreshedCardinals = modelCnCardinalRegex.matches(in: mutable as String, range: refreshedRange)
        for m in refreshedCardinals.reversed() {
            let prefix = mutable.substring(with: m.range(at: 1))
            let cnWord = mutable.substring(with: m.range(at: 2))
            if let mapped = cnCardinalMap[cnWord] {
                let candidate = prefix + mapped
                if allowed.contains(candidate.lowercased()) {
                    mutable.replaceCharacters(in: m.range, with: candidate)
                }
            }
        }

        return mutable as String
    }
}
