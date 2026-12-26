import CryptoKit
import Darwin
import Foundation

internal enum ChunkedDownloadResponseAction: Sendable {
    case accept(appending: Bool, effectiveResumeOffset: Int64)
    case reject(Error)
}

internal struct ChunkedDownloadResult: Sendable {
    let bytesWritten: Int64
    let sha256Hex: String
    let finalSpeedBytesPerSec: Int64
    let appending: Bool
}

internal enum ChunkedDownloadError: Error, Sendable {
    case invalidResponse
    case sizeExceeded(written: Int64, expected: Int64)
    case resumeFileMismatch(expectedOffset: Int64, actualRead: Int64)
}

/// Chunked streaming HTTP file downloader backed by `URLSessionDataDelegate`.
/// Writes incoming payload in 64 KiB - 256 KiB blocks and computes single-pass
/// `CryptoKit.SHA256` while writing, avoiding per-byte `AsyncBytes` suspension
/// overhead and redundant post-download disk reads.
internal final class ChunkedDownloadSession: NSObject, URLSessionDataDelegate, @unchecked Sendable {
    private final class ActiveTransfer: @unchecked Sendable {
        let partURL: URL
        let expectedBytes: Int64
        let requestedResumeOffset: Int64
        let bufferSize: Int
        let progressIntervalSeconds: Double
        let synchronizeOnComplete: Bool
        let validateResponse: @Sendable (HTTPURLResponse, Int64) -> ChunkedDownloadResponseAction
        let onProgress: (@Sendable (Int64, Int64) -> Void)?

        private let cancelLock = NSLock()
        private var cancelled = false
        private weak var task: URLSessionDataTask?

        private let finishLock = NSLock()
        private var continuation: CheckedContinuation<ChunkedDownloadResult, Error>?

        // Accessed exclusively on the serial delegateQueue.
        var accepted = false
        var appending = false
        var sizeOverflowed = false
        var failure: Error?
        var writeHandle: FileHandle?
        var writeBuffer: Data
        var hasher = SHA256()
        var expectedBodyBytes: Int64 = -1
        var receivedInTransfer: Int64 = 0
        var receivedInFile: Int64 = 0
        var writtenInFile: Int64 = 0
        var speedWindowStart: ContinuousClock.Instant = .now
        var speedWindowBytes: Int64 = 0
        var currentSpeed: Int64 = 0

        init(
            partURL: URL,
            expectedBytes: Int64,
            requestedResumeOffset: Int64,
            bufferSize: Int,
            progressIntervalSeconds: Double,
            synchronizeOnComplete: Bool,
            validateResponse: @escaping @Sendable (HTTPURLResponse, Int64) -> ChunkedDownloadResponseAction,
            onProgress: (@Sendable (Int64, Int64) -> Void)?
        ) {
            self.partURL = partURL
            self.expectedBytes = expectedBytes
            self.requestedResumeOffset = requestedResumeOffset
            self.bufferSize = max(16_384, bufferSize)
            self.progressIntervalSeconds = max(0.05, progressIntervalSeconds)
            self.synchronizeOnComplete = synchronizeOnComplete
            self.validateResponse = validateResponse
            self.onProgress = onProgress
            self.writeBuffer = Data()
            self.writeBuffer.reserveCapacity(self.bufferSize)
        }

        var isCancelled: Bool {
            cancelLock.lock()
            defer { cancelLock.unlock() }
            return cancelled
        }

        func setContinuation(_ continuation: CheckedContinuation<ChunkedDownloadResult, Error>) {
            finishLock.lock()
            self.continuation = continuation
            finishLock.unlock()
        }

        func attachAndCheckCancelled(task: URLSessionDataTask) -> Bool {
            cancelLock.lock()
            self.task = task
            let wasCancelled = cancelled
            cancelLock.unlock()
            return wasCancelled
        }

        func cancel() {
            cancelLock.lock()
            cancelled = true
            let currentTask = task
            cancelLock.unlock()
            currentTask?.cancel()
        }

        func finish(_ result: Result<ChunkedDownloadResult, Error>) {
            finishLock.lock()
            let cont = continuation
            continuation = nil
            finishLock.unlock()
            cont?.resume(with: result)
        }

        func writeAndHashDirect(_ data: Data) throws {
            guard !data.isEmpty, let handle = writeHandle else { return }
            try handle.write(contentsOf: data)
            hasher.update(data: data)
            writtenInFile += Int64(data.count)
        }

        func flushBuffer() throws {
            guard !writeBuffer.isEmpty, let handle = writeHandle else { return }
            try handle.write(contentsOf: writeBuffer)
            hasher.update(data: writeBuffer)
            writtenInFile += Int64(writeBuffer.count)
            writeBuffer.removeAll(keepingCapacity: true)
        }

        func closeHandleQuietly() {
            if let handle = writeHandle {
                writeHandle = nil
                try? handle.close()
            }
        }

        func syncAndCloseThrowing() throws {
            guard let handle = writeHandle else { return }
            writeHandle = nil
            do {
                if synchronizeOnComplete {
                    try handle.synchronize()
                }
                try handle.close()
            } catch {
                try? handle.close()
                throw error
            }
        }
    }

    private let delegateQueue: OperationQueue
    private var session: URLSession!
    private let stateLock = NSLock()
    private var activeByTaskID: [Int: ActiveTransfer] = [:]

    init(
        requestTimeout: TimeInterval,
        resourceTimeout: TimeInterval,
        configurationModifier: ((URLSessionConfiguration) -> Void)? = nil
    ) {
        let queue = OperationQueue()
        queue.name = "com.zsjh.audiocore.chunked-download"
        queue.maxConcurrentOperationCount = 1
        queue.qualityOfService = .utility
        self.delegateQueue = queue
        super.init()

        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = requestTimeout
        config.timeoutIntervalForResource = resourceTimeout
        configurationModifier?(config)
        self.session = URLSession(configuration: config, delegate: self, delegateQueue: queue)
    }

    func invalidate() {
        session.invalidateAndCancel()
    }

    func download(
        request: URLRequest,
        to partURL: URL,
        expectedBytes: Int64,
        requestedResumeOffset: Int64 = 0,
        bufferSize: Int = 262_144,
        progressIntervalSeconds: Double = 0.18,
        synchronizeOnComplete: Bool = true,
        validateResponse: @escaping @Sendable (HTTPURLResponse, Int64) -> ChunkedDownloadResponseAction,
        onProgress: (@Sendable (Int64, Int64) -> Void)? = nil
    ) async throws -> ChunkedDownloadResult {
        try Task.checkCancellation()

        let transfer = ActiveTransfer(
            partURL: partURL,
            expectedBytes: expectedBytes,
            requestedResumeOffset: requestedResumeOffset,
            bufferSize: bufferSize,
            progressIntervalSeconds: progressIntervalSeconds,
            synchronizeOnComplete: synchronizeOnComplete,
            validateResponse: validateResponse,
            onProgress: onProgress
        )

        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { continuation in
                transfer.setContinuation(continuation)
                let task = session.dataTask(with: request)
                let taskID = task.taskIdentifier

                stateLock.lock()
                activeByTaskID[taskID] = transfer
                stateLock.unlock()

                if transfer.attachAndCheckCancelled(task: task) {
                    stateLock.lock()
                    activeByTaskID.removeValue(forKey: taskID)
                    stateLock.unlock()
                    task.cancel()
                    transfer.finish(.failure(CancellationError()))
                    return
                }
                task.resume()
            }
        } onCancel: {
            transfer.cancel()
        }
    }

    private func activeTransfer(for taskID: Int) -> ActiveTransfer? {
        stateLock.lock()
        defer { stateLock.unlock() }
        return activeByTaskID[taskID]
    }

    private func removeActiveTransfer(for taskID: Int) -> ActiveTransfer? {
        stateLock.lock()
        defer { stateLock.unlock() }
        return activeByTaskID.removeValue(forKey: taskID)
    }

    func urlSession(
        _ session: URLSession,
        dataTask: URLSessionDataTask,
        didReceive response: URLResponse,
        completionHandler: @escaping (URLSession.ResponseDisposition) -> Void
    ) {
        guard let transfer = activeTransfer(for: dataTask.taskIdentifier) else {
            completionHandler(.cancel)
            return
        }
        guard !transfer.isCancelled else {
            completionHandler(.cancel)
            return
        }
        guard let http = response as? HTTPURLResponse else {
            transfer.failure = ChunkedDownloadError.invalidResponse
            completionHandler(.cancel)
            return
        }

        let action = transfer.validateResponse(http, transfer.requestedResumeOffset)
        switch action {
        case let .reject(error):
            transfer.failure = error
            completionHandler(.cancel)
            return
        case let .accept(appending, effectiveResumeOffset):
            do {
                let fm = FileManager.default
                if appending && effectiveResumeOffset > 0 {
                    guard fm.fileExists(atPath: transfer.partURL.path) else {
                        throw ChunkedDownloadError.resumeFileMismatch(expectedOffset: effectiveResumeOffset, actualRead: 0)
                    }
                    // Pre-hash exact existing prefix [0, effectiveResumeOffset) so final SHA-256 covers full file.
                    let readHandle = try FileHandle(forReadingFrom: transfer.partURL)
                    defer { try? readHandle.close() }
                    var remaining = effectiveResumeOffset
                    var readTotal: Int64 = 0
                    while remaining > 0 {
                        if transfer.isCancelled {
                            completionHandler(.cancel)
                            return
                        }
                        let toRead = Int(min(remaining, 1 << 20))
                        let chunk = try autoreleasepool { try readHandle.read(upToCount: toRead) ?? Data() }
                        if chunk.isEmpty { break }
                        transfer.hasher.update(data: chunk)
                        let count = Int64(chunk.count)
                        remaining -= count
                        readTotal += count
                    }
                    guard readTotal == effectiveResumeOffset else {
                        throw ChunkedDownloadError.resumeFileMismatch(
                            expectedOffset: effectiveResumeOffset,
                            actualRead: readTotal
                        )
                    }
                    let handle = try FileHandle(forWritingTo: transfer.partURL)
                    try handle.truncate(atOffset: UInt64(effectiveResumeOffset))
                    try handle.seek(toOffset: UInt64(effectiveResumeOffset))
                    transfer.writeHandle = handle
                    transfer.appending = true
                    transfer.receivedInFile = effectiveResumeOffset
                    transfer.writtenInFile = effectiveResumeOffset
                } else {
                    if !fm.fileExists(atPath: transfer.partURL.path) {
                        fm.createFile(
                            atPath: transfer.partURL.path,
                            contents: nil,
                            attributes: [.posixPermissions: 0o600]
                        )
                    }
                    let handle = try FileHandle(forWritingTo: transfer.partURL)
                    try handle.truncate(atOffset: 0)
                    try handle.seek(toOffset: 0)
                    _ = Darwin.chmod(transfer.partURL.path, 0o600)
                    transfer.writeHandle = handle
                    transfer.appending = false
                    transfer.receivedInFile = 0
                    transfer.writtenInFile = 0
                }
                transfer.expectedBodyBytes = http.expectedContentLength
                transfer.receivedInTransfer = 0
                transfer.accepted = true
                transfer.speedWindowStart = ContinuousClock.now
                transfer.speedWindowBytes = 0
                completionHandler(.allow)
            } catch {
                transfer.closeHandleQuietly()
                transfer.failure = error
                completionHandler(.cancel)
            }
        }
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        guard let transfer = activeTransfer(for: dataTask.taskIdentifier) else { return }
        guard transfer.accepted, !transfer.isCancelled, transfer.failure == nil, !data.isEmpty else { return }

        let incoming = Int64(data.count)
        if transfer.expectedBytes >= 0 && transfer.receivedInFile + incoming > transfer.expectedBytes {
            transfer.sizeOverflowed = true
            transfer.failure = ChunkedDownloadError.sizeExceeded(
                written: transfer.receivedInFile + incoming,
                expected: transfer.expectedBytes
            )
            transfer.closeHandleQuietly()
            dataTask.cancel()
            return
        }

        do {
            if transfer.writeBuffer.isEmpty && data.count >= transfer.bufferSize {
                try transfer.writeAndHashDirect(data)
            } else {
                transfer.writeBuffer.append(data)
                if transfer.writeBuffer.count >= transfer.bufferSize {
                    try transfer.flushBuffer()
                }
            }
            transfer.receivedInTransfer += incoming
            transfer.receivedInFile += incoming
            transfer.speedWindowBytes += incoming

            let now = ContinuousClock.now
            let elapsed = transfer.speedWindowStart.duration(to: now)
            let elapsedSec = Double(elapsed.components.seconds) + Double(elapsed.components.attoseconds) / 1e18
            if elapsedSec >= transfer.progressIntervalSeconds {
                transfer.currentSpeed = Int64((Double(transfer.speedWindowBytes) / max(0.05, elapsedSec)).rounded())
                transfer.speedWindowStart = now
                transfer.speedWindowBytes = 0
                transfer.onProgress?(transfer.receivedInFile, transfer.currentSpeed)
            }
        } catch {
            transfer.failure = error
            transfer.closeHandleQuietly()
            dataTask.cancel()
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        guard let transfer = removeActiveTransfer(for: task.taskIdentifier) else { return }

        if transfer.isCancelled {
            if transfer.accepted && !transfer.sizeOverflowed && transfer.failure == nil {
                try? transfer.flushBuffer()
            }
            transfer.closeHandleQuietly()
            transfer.finish(.failure(CancellationError()))
            return
        }

        if let failure = transfer.failure ?? error {
            if transfer.accepted && !transfer.sizeOverflowed && transfer.failure == nil {
                try? transfer.flushBuffer()
            }
            transfer.closeHandleQuietly()
            transfer.finish(.failure(failure))
            return
        }

        guard transfer.accepted else {
            transfer.closeHandleQuietly()
            transfer.finish(.failure(ChunkedDownloadError.invalidResponse))
            return
        }

        do {
            try transfer.flushBuffer()
            if transfer.expectedBodyBytes > 0 && transfer.receivedInTransfer < transfer.expectedBodyBytes {
                transfer.closeHandleQuietly()
                transfer.finish(.failure(URLError(.networkConnectionLost)))
                return
            }
            try transfer.syncAndCloseThrowing()
            let digest = transfer.hasher.finalize().map { String(format: "%02x", $0) }.joined()
            transfer.finish(.success(ChunkedDownloadResult(
                bytesWritten: transfer.writtenInFile,
                sha256Hex: digest,
                finalSpeedBytesPerSec: transfer.currentSpeed,
                appending: transfer.appending
            )))
        } catch {
            transfer.closeHandleQuietly()
            transfer.finish(.failure(error))
        }
    }

    /// Parses the starting byte offset from an RFC 9110 `Content-Range: bytes <start>-<end>/<total>` header.
    internal static func parseContentRangeStart(headers: [AnyHashable: Any]) -> Int64? {
        for (k, v) in headers where String(describing: k).lowercased() == "content-range" {
            let raw = String(describing: v).trimmingCharacters(in: .whitespacesAndNewlines)
            guard raw.lowercased().hasPrefix("bytes ") else { return nil }
            let rest = raw.dropFirst(6).trimmingCharacters(in: .whitespacesAndNewlines)
            guard let dash = rest.firstIndex(of: "-") else { return nil }
            return Int64(rest[..<dash])
        }
        return nil
    }
}
