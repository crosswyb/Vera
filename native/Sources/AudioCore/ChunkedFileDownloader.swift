import CryptoKit
import Darwin
import Foundation

/// A manager keeps an explicit task so the UI can cancel it. Forward cancellation
/// of the initiating caller as well, and always join the task before returning.
internal func awaitModelOperation<T: Sendable>(_ task: Task<T, Error>) async throws -> T {
    try await withTaskCancellationHandler {
        try await task.value
    } onCancel: { task.cancel() }
}

internal enum ChunkedDownloadResponseAction: Sendable {
    case accept(appending: Bool, effectiveResumeOffset: Int64)
    case reject(Error)
}

internal struct ChunkedDownloadResult: Sendable {
    let bytesWritten: Int64
    let fileStamp: ModelFileStamp
    let finalSpeedBytesPerSec: Int64
    let appending: Bool

    /// Hash the completed file once, including any resumed prefix. A digest of
    /// the network stream cannot detect changes made to earlier chunks on disk.
    func matchesDigest(_ expected: String, at part: URL) async throws -> Bool {
        let reader = Task.detached(priority: .utility) {
            let fd = Darwin.open(part.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
            guard fd >= 0 else { throw CocoaError(.fileReadUnknown) }
            let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
            defer { try? handle.close() }
            guard try ModelFileStamp(handle) == fileStamp else { return false }
            var hash = SHA256()
            var count: Int64 = 0
            while count < bytesWritten {
                try Task.checkCancellation()
                let chunk = try autoreleasepool { try handle.read(upToCount: 1 << 20) ?? Data() }
                guard !chunk.isEmpty else { return false }
                count += Int64(chunk.count)
                hash.update(data: chunk)
            }
            guard count == bytesWritten, try ModelFileStamp(handle) == fileStamp else { return false }
            return hash.finalize().map { String(format: "%02x", $0) }.joined() == expected
        }
        return try await awaitModelOperation(reader)
    }
}

/// The digest belongs to a specific file revision, not to any same-sized
/// file later found at the staging path.
internal struct ModelFileStamp: Sendable, Equatable {
    private let device: dev_t
    private let inode: ino_t
    let size: Int64
    private let modifiedSeconds: Int
    private let modifiedNanos: Int
    private let changedSeconds: Int
    private let changedNanos: Int

    private init(_ info: stat) throws {
        guard info.st_mode & S_IFMT == S_IFREG, info.st_uid == geteuid(), info.st_nlink == 1 else {
            throw CocoaError(.fileReadCorruptFile)
        }
        device = info.st_dev
        inode = info.st_ino
        size = info.st_size
        modifiedSeconds = info.st_mtimespec.tv_sec
        modifiedNanos = info.st_mtimespec.tv_nsec
        changedSeconds = info.st_ctimespec.tv_sec
        changedNanos = info.st_ctimespec.tv_nsec
    }

    init(_ url: URL) throws {
        var info = stat()
        guard lstat(url.path, &info) == 0 else { throw CocoaError(.fileReadNoSuchFile) }
        try self.init(info)
    }

    init(_ handle: FileHandle) throws {
        var info = stat()
        guard fstat(handle.fileDescriptor, &info) == 0 else { throw CocoaError(.fileReadUnknown) }
        try self.init(info)
    }

    func check(_ url: URL, invalidating receipt: URL? = nil) throws {
        guard (try? Self(url)) == self else {
            // A previous receipt can still match the size of modified weights.
            if let receipt { _ = Darwin.unlink(receipt.path) }
            throw CocoaError(.fileReadCorruptFile)
        }
    }

    func promote(_ part: URL, to destination: URL) throws -> Self {
        try Task.checkCancellation()
        let fd = Darwin.open(part.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { throw CocoaError(.fileReadUnknown) }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close() }
        guard try Self(handle) == self else { throw CocoaError(.fileReadCorruptFile) }
        guard fchmod(fd, 0o600) == 0 else { throw CocoaError(.fileWriteNoPermission) }
        try Self(handle).check(part)
        guard Darwin.rename(part.path, destination.path) == 0 else { throw CocoaError(.fileWriteUnknown) }
        // rename can advance ctime. Pin the new timestamp before writing the receipt.
        let installed = try Self(destination)
        guard installed.device == device, installed.inode == inode, installed.size == size,
              installed.modifiedSeconds == modifiedSeconds, installed.modifiedNanos == modifiedNanos else {
            throw CocoaError(.fileReadCorruptFile)
        }
        return installed
    }
}

internal enum ChunkedDownloadError: Error, Sendable {
    case invalidResponse
    case sizeExceeded(written: Int64, expected: Int64)
    case resumeFileMismatch(expectedOffset: Int64, actualRead: Int64)
}

/// Probes and transfers must authorize each hop before URLSession sends it.
/// Keep the CDN list explicit (see https://huggingface.co/.well-known/meta.json).
internal class ModelDownloadDelegate: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    private static let redirectHosts: Set<String> = [
        "hf-mirror.com", "cdn-lfs.hf-mirror.com",
        "modelscope.cn", "www.modelscope.cn", "cdn-lfs-cn-1.modelscope.cn",
        "huggingface.co", "hf.co", "cdn-lfs.huggingface.co",
        "cdn-lfs.hf.co", "cdn-lfs-us-1.hf.co", "cdn-lfs-eu-1.hf.co",
        "cas-bridge.xethub.hf.co", "cas-bridge.xethub-eu.hf.co",
        "transfer.xethub.hf.co", "transfer.xethub-eu.hf.co",
        "aws.cdn.hf.co", "us.aws.cdn.hf.co", "us-east-1.aws.cdn.hf.co",
        "us-west-2.aws.cdn.hf.co", "eu-west-3.aws.cdn.hf.co", "ap-southeast-1.aws.cdn.hf.co",
        "us.gcp.cdn.hf.co", "us-east1.us.gcp.cdn.hf.co", "us-central1.us.gcp.cdn.hf.co",
        "us-west4.us.gcp.cdn.hf.co", "europe-west4.us.gcp.cdn.hf.co", "asia-southeast1.us.gcp.cdn.hf.co",
    ]

    static func allowsRedirect(to url: URL?) -> Bool {
        guard let url, url.scheme?.lowercased() == "https",
              url.user == nil, url.password == nil, url.port == nil || url.port == 443,
              let host = url.host(percentEncoded: true)?.lowercased() else { return false }
        return redirectHosts.contains(host)
    }

    static func allowsResponse(_ response: HTTPURLResponse, requested: URL?) -> Bool {
        guard let url = response.url else { return false }
        return url == requested || allowsRedirect(to: url)
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(Self.allowsRedirect(to: request.url) ? request : nil)
    }
}

/// Chunked streaming HTTP file downloader backed by `URLSessionDataDelegate`.
/// Writes incoming payload in blocks, avoiding per-byte suspension. The manager
/// checks the completed staging file before publishing the installation.
internal final class ChunkedDownloadSession: ModelDownloadDelegate, URLSessionDataDelegate, @unchecked Sendable {
    #if DEBUG
    @TaskLocal static var testProtocol: URLProtocol.Type?
    #endif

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

        func writeDirect(_ data: Data) throws {
            guard let handle = writeHandle else { throw CocoaError(.fileWriteUnknown) }
            try handle.write(contentsOf: data)
            writtenInFile += Int64(data.count)
        }

        func flushBuffer() throws {
            guard !writeBuffer.isEmpty else { return }
            try writeDirect(writeBuffer)
            writeBuffer.removeAll(keepingCapacity: true)
        }

        func closeHandleQuietly() {
            if let handle = writeHandle {
                writeHandle = nil
                try? handle.close()
            }
        }

        func syncStampAndCloseThrowing(expectedBytes: Int64) throws -> ModelFileStamp {
            guard let handle = writeHandle else { throw CocoaError(.fileWriteUnknown) }
            writeHandle = nil
            do {
                if synchronizeOnComplete {
                    try handle.synchronize()
                }
                let stamp = try ModelFileStamp(handle)
                guard stamp.size == expectedBytes else { throw CocoaError(.fileReadCorruptFile) }
                try handle.close()
                return stamp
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
        #if DEBUG
        if let testProtocol = Self.testProtocol { config.protocolClasses = [testProtocol] }
        #endif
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
        guard let http = response as? HTTPURLResponse,
              Self.allowsResponse(http, requested: dataTask.originalRequest?.url) else {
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
                // O_NOFOLLOW and the single-link check precede any truncate or chmod.
                // Resume only from an existing file whose length still matches the request.
                let flags = O_RDWR | O_NOFOLLOW | O_NONBLOCK | (appending ? 0 : O_CREAT)
                let fd = Darwin.open(transfer.partURL.path, flags, mode_t(0o600))
                guard fd >= 0 else { throw CocoaError(.fileWriteUnknown) }
                let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
                transfer.writeHandle = handle
                let opened = try ModelFileStamp(handle)
                try opened.check(transfer.partURL)
                if appending && opened.size != effectiveResumeOffset {
                    throw ChunkedDownloadError.resumeFileMismatch(
                        expectedOffset: effectiveResumeOffset, actualRead: opened.size
                    )
                }
                guard fchmod(fd, 0o600) == 0 else { throw CocoaError(.fileWriteNoPermission) }
                if !appending { try handle.truncate(atOffset: 0) }
                try handle.seek(toOffset: UInt64(effectiveResumeOffset))
                transfer.appending = appending
                transfer.receivedInFile = effectiveResumeOffset
                transfer.writtenInFile = effectiveResumeOffset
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
                try transfer.writeDirect(data)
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
            let stamp = try transfer.syncStampAndCloseThrowing(expectedBytes: transfer.writtenInFile)
            try stamp.check(transfer.partURL)
            guard !transfer.isCancelled else { throw CancellationError() }
            transfer.finish(.success(ChunkedDownloadResult(
                bytesWritten: transfer.writtenInFile,
                fileStamp: stamp,
                finalSpeedBytesPerSec: transfer.currentSpeed,
                appending: transfer.appending
            )))
        } catch {
            transfer.closeHandleQuietly()
            transfer.finish(.failure(error))
        }
    }

    /// Both model managers request the complete tail of a known-size manifest file.
    static func matchesResume(_ response: HTTPURLResponse, offset: Int64, total: Int64) -> Bool {
        guard offset > 0, offset < total,
              let raw = response.value(forHTTPHeaderField: "Content-Range") else { return false }
        let range = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let prefix = "bytes \(offset)-\(total - 1)/"
        guard range == prefix + String(total) || range == prefix + "*" else { return false }
        return response.expectedContentLength < 0 || response.expectedContentLength == total - offset
    }
}
