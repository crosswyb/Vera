import CryptoKit
import Darwin
import Foundation

public struct QwenModelFileSpec: Sendable, Codable, Equatable {
    public let name: String
    public let bytes: Int64
    public let sha256: String

    public init(name: String, bytes: Int64, sha256: String) {
        self.name = name
        self.bytes = bytes
        self.sha256 = sha256.lowercased()
    }
}

public enum QwenModelManifest {
    public static let modelID = "Qwen3-ASR-1.7B-8bit"
    public static let repoID = "mlx-community/Qwen3-ASR-1.7B-8bit"
    public static let revision = "a8379a2e2f9e313c9292cdf1af4055ab56d50d55"
    public static let totalBytes: Int64 = 2_467_856_503
    public static let minimumFreeDiskBytes: Int64 = 4_000_000_000
    public static let recommendedMemoryBytes: UInt64 = 16 * 1024 * 1024 * 1024
    public static let receiptFileName = "manifest-receipt.json"

    public static let files: [QwenModelFileSpec] = [
        QwenModelFileSpec(
            name: "chat_template.json",
            bytes: 1_161,
            sha256: "75a8cfca24f00de72d796fbfed6858fc9614ef3dabd8696684cc3bc03a9c58ff"
        ),
        QwenModelFileSpec(
            name: "config.json",
            bytes: 7_188,
            sha256: "1b76b3b6c655fc54595da025f7a96474ad9fa86363303fbdd61a7d8483ccfaf7"
        ),
        QwenModelFileSpec(
            name: "generation_config.json",
            bytes: 142,
            sha256: "1da527824d81e07118facff437e03f2e24a23311e3bdeb2368973fe77e5f275c"
        ),
        QwenModelFileSpec(
            name: "merges.txt",
            bytes: 1_671_853,
            sha256: "8831e4f1a044471340f7c0a83d7bd71306a5b867e95fd870f74d0c5308a904d5"
        ),
        QwenModelFileSpec(
            name: "model.safetensors",
            bytes: 2_463_307_541,
            sha256: "bf304b009cc7eca79283056f787b44c952d24ac22cec787b39732bba3c23c13c"
        ),
        QwenModelFileSpec(
            name: "model.safetensors.index.json",
            bytes: 78_968,
            sha256: "0a5d0ec11188602242ff81a9969883d0fdeb98cd5d85cd1413089d897c201af5"
        ),
        QwenModelFileSpec(
            name: "preprocessor_config.json",
            bytes: 330,
            sha256: "45e120a4eda2c20c5d7f2ea9354e63536bf35e27aa573fb7cdf78017b378770d"
        ),
        QwenModelFileSpec(
            name: "tokenizer_config.json",
            bytes: 12_487,
            sha256: "4942d005604266809309cabc9f4e9cb89ce855d59b14681fdc0e1cc62ea26c4c"
        ),
        QwenModelFileSpec(
            name: "vocab.json",
            bytes: 2_776_833,
            sha256: "ca10d7e9fb3ed18575dd1e277a2579c16d108e32f27439684afa0e10b1440910"
        ),
    ]
}

public struct QwenDownloadSource: Sendable, Equatable {
    public let id: String
    public let label: String
    public let baseURL: String

    public init(id: String, label: String, baseURL: String) {
        self.id = id
        self.label = label
        self.baseURL = baseURL.hasSuffix("/") ? String(baseURL.dropLast()) : baseURL
    }

    public func fileURL(for fileName: String) -> URL? {
        guard let encoded = fileName.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) else {
            return nil
        }
        return URL(string: "\(baseURL)/\(encoded)")
    }

    public static let defaultSources: [QwenDownloadSource] = [
        QwenDownloadSource(
            id: "hf_mirror",
            label: "国内加速镜像",
            baseURL: "https://hf-mirror.com/mlx-community/Qwen3-ASR-1.7B-8bit/resolve/a8379a2e2f9e313c9292cdf1af4055ab56d50d55"
        ),
        QwenDownloadSource(
            id: "modelscope",
            label: "ModelScope 镜像",
            baseURL: "https://modelscope.cn/models/mlx-community/Qwen3-ASR-1.7B-8bit/resolve/master"
        ),
        QwenDownloadSource(
            id: "huggingface",
            label: "Hugging Face 官方源",
            baseURL: "https://huggingface.co/mlx-community/Qwen3-ASR-1.7B-8bit/resolve/a8379a2e2f9e313c9292cdf1af4055ab56d50d55"
        ),
    ]
}

public enum QwenModelError: LocalizedError, Equatable, Sendable {
    case unsupportedArchitecture
    case insufficientDiskSpace(availableBytes: Int64, requiredBytes: Int64)
    case downloadInProgress
    case modelInUse
    case localCacheNotFound
    case checksumMismatch(file: String)
    case sizeMismatch(file: String, actual: Int64, expected: Int64)
    case networkFailure(detail: String)
    case fileSystemFailure(detail: String)
    case cancelled

    public var errorDescription: String? {
        switch self {
        case .unsupportedArchitecture:
            return "Qwen3-ASR 本机高精度模型仅支持 Apple Silicon (arm64) 设备。"
        case let .insufficientDiskSpace(available, required):
            let availGB = Double(available) / 1_000_000_000.0
            let reqGB = Double(required) / 1_000_000_000.0
            return String(format: "可用磁盘空间不足（当前 %.1f GB，至少需要 %.1f GB）。", availGB, reqGB)
        case .downloadInProgress:
            return "模型正在下载或校验中。"
        case .modelInUse:
            return "当前有正在运行的本机转写任务，请先停止收听或等待导入完成后再移除模型。"
        case .localCacheNotFound:
            return "未在本机缓存中找到匹配的 Qwen3-ASR-1.7B-8bit 模型文件。"
        case let .checksumMismatch(file):
            return "模型文件 \(file) 哈希校验未通过，已自动丢弃残损文件，请重试。"
        case let .sizeMismatch(file, _, _):
            return "模型文件 \(file) 大小不完整，请继续下载或重试。"
        case let .networkFailure(detail):
            return "下载模型失败：\(detail)"
        case let .fileSystemFailure(detail):
            return "写入模型目录失败：\(detail)"
        case .cancelled:
            return "已取消模型下载。"
        }
    }
}

public struct QwenModelSnapshotStatus: Sendable, Equatable {
    public let status: String // "not_installed" | "downloading" | "verifying" | "installed" | "unsupported" | "error"
    public let supportedArchitecture: Bool
    public let downloadedBytes: Int64
    public let totalBytes: Int64
    public let speedBytesPerSec: Int64
    public let activeSourceLabel: String?
    public let hasLocalCache: Bool
    public let lowMemoryWarning: Bool
    public let physicalMemoryBytes: UInt64
    public let freeDiskBytes: Int64
    public let modelDirectoryPath: String
    public let errorMessage: String?

    public init(
        status: String,
        supportedArchitecture: Bool,
        downloadedBytes: Int64,
        totalBytes: Int64,
        speedBytesPerSec: Int64 = 0,
        activeSourceLabel: String? = nil,
        hasLocalCache: Bool = false,
        lowMemoryWarning: Bool = false,
        physicalMemoryBytes: UInt64 = ProcessInfo.processInfo.physicalMemory,
        freeDiskBytes: Int64 = 0,
        modelDirectoryPath: String,
        errorMessage: String? = nil
    ) {
        self.status = status
        self.supportedArchitecture = supportedArchitecture
        self.downloadedBytes = downloadedBytes
        self.totalBytes = totalBytes
        self.speedBytesPerSec = speedBytesPerSec
        self.activeSourceLabel = activeSourceLabel
        self.hasLocalCache = hasLocalCache
        self.lowMemoryWarning = lowMemoryWarning
        self.physicalMemoryBytes = physicalMemoryBytes
        self.freeDiskBytes = freeDiskBytes
        self.modelDirectoryPath = modelDirectoryPath
        self.errorMessage = errorMessage
    }
}

private struct QwenManifestReceipt: Codable {
    let repoID: String
    let revision: String
    let totalBytes: Int64
    let verifiedAt: Double
    let files: [String: Int64]
}

public actor QwenModelManager {
    public static let shared = QwenModelManager()

    public let storageDirectory: URL
    public let files: [QwenModelFileSpec]
    public let totalBytes: Int64
    public let sources: [QwenDownloadSource]
    private let cacheRootsOverride: [URL]?

    private var activeTask: Task<Void, Error>?
    private var activeOperationID: UUID?
    private var activeTransferID: UUID?
    private var currentPhase: String? // "downloading" | "verifying"
    private var currentDownloadedBytes: Int64 = 0
    private var currentSpeedBytesPerSec: Int64 = 0
    private var currentSourceLabel: String?
    private var lastErrorMessage: String?

    public init(
        storageDirectory: URL? = nil,
        files: [QwenModelFileSpec] = QwenModelManifest.files,
        sources: [QwenDownloadSource] = QwenDownloadSource.defaultSources,
        cacheRootsOverride: [URL]? = nil
    ) {
        if let storageDirectory {
            self.storageDirectory = storageDirectory
        } else {
            self.storageDirectory = VeraWorkspaceIsolation.resolveQwenModelDirectory().url
        }
        self.files = files
        self.totalBytes = files.reduce(0) { $0 + $1.bytes }
        self.sources = sources
        self.cacheRootsOverride = cacheRootsOverride
    }

    public static var isAppleSilicon: Bool {
        #if arch(arm64)
        return true
        #else
        return false
        #endif
    }

    public nonisolated var modelDirectoryURL: URL {
        storageDirectory
    }

    public func isInstalled() -> Bool {
        guard Self.isAppleSilicon else { return false }
        return Self.verifyInstalledReceiptAndSizes(in: storageDirectory, files: files, totalBytes: totalBytes)
    }

    public func statusSnapshot() -> QwenModelSnapshotStatus {
        let supported = Self.isAppleSilicon
        let memBytes = ProcessInfo.processInfo.physicalMemory
        let lowMem = memBytes < QwenModelManifest.recommendedMemoryBytes
        let freeDisk = Self.availableDiskBytes(near: storageDirectory)

        if !supported {
            return QwenModelSnapshotStatus(
                status: "unsupported",
                supportedArchitecture: false,
                downloadedBytes: 0,
                totalBytes: totalBytes,
                hasLocalCache: false,
                lowMemoryWarning: lowMem,
                physicalMemoryBytes: memBytes,
                freeDiskBytes: freeDisk,
                modelDirectoryPath: storageDirectory.path
            )
        }

        if let phase = currentPhase {
            return QwenModelSnapshotStatus(
                status: phase,
                supportedArchitecture: true,
                downloadedBytes: currentDownloadedBytes,
                totalBytes: totalBytes,
                speedBytesPerSec: currentSpeedBytesPerSec,
                activeSourceLabel: currentSourceLabel,
                hasLocalCache: false,
                lowMemoryWarning: lowMem,
                physicalMemoryBytes: memBytes,
                freeDiskBytes: freeDisk,
                modelDirectoryPath: storageDirectory.path
            )
        }

        if Self.verifyInstalledReceiptAndSizes(in: storageDirectory, files: files, totalBytes: totalBytes) {
            return QwenModelSnapshotStatus(
                status: "installed",
                supportedArchitecture: true,
                downloadedBytes: totalBytes,
                totalBytes: totalBytes,
                hasLocalCache: false,
                lowMemoryWarning: lowMem,
                physicalMemoryBytes: memBytes,
                freeDiskBytes: freeDisk,
                modelDirectoryPath: storageDirectory.path
            )
        }

        let hasCache = detectLocalCacheSnapshot() != nil
        let partial = Self.existingDownloadedBytes(in: storageDirectory, files: files)
        return QwenModelSnapshotStatus(
            status: lastErrorMessage == nil ? "not_installed" : "error",
            supportedArchitecture: true,
            downloadedBytes: partial,
            totalBytes: totalBytes,
            hasLocalCache: hasCache,
            lowMemoryWarning: lowMem,
            physicalMemoryBytes: memBytes,
            freeDiskBytes: freeDisk,
            modelDirectoryPath: storageDirectory.path,
            errorMessage: lastErrorMessage
        )
    }

    public func detectLocalCacheSnapshot() -> URL? {
        let roots: [URL]
        if let cacheRootsOverride {
            roots = cacheRootsOverride
        } else {
            var candidates: [URL] = []
            let env = ProcessInfo.processInfo.environment
            if let hubCache = env["HUGGINGFACE_HUB_CACHE"], !hubCache.isEmpty {
                candidates.append(URL(fileURLWithPath: hubCache, isDirectory: true))
            }
            if let hfHome = env["HF_HOME"], !hfHome.isEmpty {
                candidates.append(URL(fileURLWithPath: hfHome, isDirectory: true).appendingPathComponent("hub", isDirectory: true))
            }
            let defaultHub = FileManager.default.homeDirectoryForCurrentUser
                .appendingPathComponent(".cache/huggingface/hub", isDirectory: true)
            candidates.append(defaultHub)
            roots = candidates
        }

        let fm = FileManager.default
        for hubRoot in roots {
            let snapshotsDir = hubRoot
                .appendingPathComponent("models--mlx-community--Qwen3-ASR-1.7B-8bit", isDirectory: true)
                .appendingPathComponent("snapshots", isDirectory: true)
            var candidateDirs: [URL] = [snapshotsDir.appendingPathComponent(QwenModelManifest.revision, isDirectory: true)]
            if let entries = try? fm.contentsOfDirectory(at: snapshotsDir, includingPropertiesForKeys: nil) {
                for entry in entries where entry.lastPathComponent != QwenModelManifest.revision {
                    candidateDirs.append(entry)
                }
            }
            for dir in candidateDirs {
                if Self.cacheSnapshotHasMatchingFiles(dir, hubRoot: hubRoot, files: files) {
                    return dir
                }
            }
        }
        return nil
    }

    public func cancelDownload() async {
        guard let task = activeTask else {
            activeOperationID = nil
            currentPhase = nil
            currentSpeedBytesPerSec = 0
            currentSourceLabel = nil
            return
        }
        let opID = activeOperationID
        task.cancel()
        _ = try? await task.value
        if let opID { clearActiveOperationIfMatches(opID) }
    }

    private func clearActiveOperationIfMatches(_ opID: UUID) {
        guard activeOperationID == opID else { return }
        activeOperationID = nil
        activeTask = nil
        currentPhase = nil
        currentSpeedBytesPerSec = 0
        currentSourceLabel = nil
    }

    public func importFromLocalCache(
        onProgress: (@Sendable (QwenModelSnapshotStatus) -> Void)? = nil
    ) async throws -> QwenModelSnapshotStatus {
        guard Self.isAppleSilicon else { throw QwenModelError.unsupportedArchitecture }
        guard activeTask == nil && currentPhase == nil else { throw QwenModelError.downloadInProgress }
        guard let snapshotDir = detectLocalCacheSnapshot() else { throw QwenModelError.localCacheNotFound }

        let opID = UUID()
        activeOperationID = opID
        lastErrorMessage = nil
        currentPhase = "verifying"
        currentDownloadedBytes = 0
        currentSpeedBytesPerSec = 0
        currentSourceLabel = "本机缓存"
        onProgress?(statusSnapshot())

        let task = Task { [self, storageDirectory, files, totalBytes] in
            try Self.ensurePrivateDirectory(storageDirectory)
            var completedBytes: Int64 = 0
            var verified: [(URL, ModelFileStamp)] = []
            for spec in files {
                try Task.checkCancellation()
                let baseBytes = completedBytes
                let rawSource = snapshotDir.appendingPathComponent(spec.name)
                let resolvedSource = rawSource.resolvingSymlinksInPath()
                let actualSize = Self.fileSize(at: resolvedSource) ?? -1
                guard actualSize == spec.bytes else {
                    throw QwenModelError.sizeMismatch(file: spec.name, actual: actualSize, expected: spec.bytes)
                }
                let digest = try await Self.sha256HexDetached(of: resolvedSource) { [weak self] delta in
                    Task { await self?.bumpProgress(operation: opID, completedBase: baseBytes, fileOffset: delta, speed: 0, onProgress: onProgress) }
                }
                guard digest == spec.sha256 else {
                    throw QwenModelError.checksumMismatch(file: spec.name)
                }
                try Task.checkCancellation()
                let partURL = storageDirectory.appendingPathComponent("\(spec.name).part")
                let finalURL = storageDirectory.appendingPathComponent(spec.name)
                let copy = Task.detached(priority: .utility) {
                    try Task.checkCancellation()
                    let fm = FileManager.default
                    _ = Darwin.unlink(partURL.path)
                    try fm.copyItem(at: resolvedSource, to: partURL)
                    let stamp = try ModelFileStamp(partURL)
                    let copiedDigest = try Self.sha256Hex(of: partURL, checkCancellation: true)
                    guard copiedDigest == spec.sha256 else {
                        _ = Darwin.unlink(partURL.path)
                        throw QwenModelError.checksumMismatch(file: spec.name)
                    }
                    return stamp
                }
                let stamp = try await awaitModelOperation(copy)
                verified.append((finalURL, try stamp.promote(partURL, to: finalURL)))
                completedBytes += spec.bytes
                self.updateProgress(downloaded: completedBytes, speed: 0, sourceLabel: "本机缓存", onProgress: onProgress)
            }
            try Self.writeReceipt(in: storageDirectory, files: files, totalBytes: totalBytes, verified: verified)
        }
        activeTask = task

        do {
            try await awaitModelOperation(task)
            clearActiveOperationIfMatches(opID)
            let snap = statusSnapshot()
            onProgress?(snap)
            return snap
        } catch is CancellationError {
            clearActiveOperationIfMatches(opID)
            onProgress?(statusSnapshot())
            throw QwenModelError.cancelled
        } catch {
            clearActiveOperationIfMatches(opID)
            let qerr = (error as? QwenModelError) ?? .fileSystemFailure(detail: error.localizedDescription)
            lastErrorMessage = qerr.localizedDescription
            onProgress?(statusSnapshot())
            throw qerr
        }
    }

    public func downloadAndInstall(
        minimumFreeBytes: Int64 = QwenModelManifest.minimumFreeDiskBytes,
        onProgress: (@Sendable (QwenModelSnapshotStatus) -> Void)? = nil
    ) async throws -> QwenModelSnapshotStatus {
        guard Self.isAppleSilicon else { throw QwenModelError.unsupportedArchitecture }
        guard activeTask == nil && currentPhase == nil else { throw QwenModelError.downloadInProgress }

        try Self.ensurePrivateDirectory(storageDirectory)
        let alreadyHave = Self.existingDownloadedBytes(in: storageDirectory, files: files)
        let remainingNeeded = max(0, minimumFreeBytes - alreadyHave)
        let freeDisk = Self.availableDiskBytes(near: storageDirectory)
        if freeDisk > 0 && freeDisk < remainingNeeded {
            let err = QwenModelError.insufficientDiskSpace(availableBytes: freeDisk, requiredBytes: minimumFreeBytes)
            lastErrorMessage = err.localizedDescription
            onProgress?(statusSnapshot())
            throw err
        }

        let opID = UUID()
        activeOperationID = opID
        lastErrorMessage = nil
        currentPhase = "downloading"
        currentDownloadedBytes = alreadyHave
        currentSpeedBytesPerSec = 0
        currentSourceLabel = nil
        onProgress?(statusSnapshot())

        let task = Task { [storageDirectory, files, totalBytes, sources] in
            let orderedSources = await Self.rankSources(sources, probeSpec: files.first)
            var completedBytes: Int64 = 0
            let fm = FileManager.default
            var verified: [(URL, ModelFileStamp)] = []

            for spec in files {
                try Task.checkCancellation()
                let finalURL = storageDirectory.appendingPathComponent(spec.name)
                if Self.fileSize(at: finalURL) == spec.bytes {
                    let stamp = try ModelFileStamp(finalURL)
                    let digest = try await Self.sha256HexDetached(of: finalURL)
                    if digest == spec.sha256 {
                        try stamp.check(finalURL, invalidating: storageDirectory.appendingPathComponent(QwenModelManifest.receiptFileName))
                        verified.append((finalURL, stamp))
                        completedBytes += spec.bytes
                        self.updateProgress(downloaded: completedBytes, speed: 0, sourceLabel: nil, onProgress: onProgress)
                        continue
                    } else {
                        _ = Darwin.unlink(finalURL.path)
                    }
                } else if fm.fileExists(atPath: finalURL.path) {
                    _ = Darwin.unlink(finalURL.path)
                }

                let installed = try await self.downloadSingleFile(
                    spec: spec,
                    into: storageDirectory,
                    completedBase: completedBytes,
                    sources: orderedSources,
                    onProgress: onProgress
                )
                verified.append((finalURL, installed))
                completedBytes += spec.bytes
            }

            self.setPhase("verifying", onProgress: onProgress)
            try Self.writeReceipt(in: storageDirectory, files: files, totalBytes: totalBytes, verified: verified)
        }
        activeTask = task

        do {
            try await awaitModelOperation(task)
            clearActiveOperationIfMatches(opID)
            let snap = statusSnapshot()
            onProgress?(snap)
            return snap
        } catch is CancellationError {
            clearActiveOperationIfMatches(opID)
            onProgress?(statusSnapshot())
            throw QwenModelError.cancelled
        } catch {
            clearActiveOperationIfMatches(opID)
            let qerr = (error as? QwenModelError) ?? .networkFailure(detail: error.localizedDescription)
            lastErrorMessage = qerr.localizedDescription
            onProgress?(statusSnapshot())
            throw qerr
        }
    }

    public func verifyIntegrity(deepHash: Bool = true) async throws -> Bool {
        guard Self.verifyInstalledReceiptAndSizes(in: storageDirectory, files: files, totalBytes: totalBytes) else {
            return false
        }
        guard deepHash else { return true }
        for spec in files {
            let url = storageDirectory.appendingPathComponent(spec.name)
            let digest = try await Self.sha256HexDetached(of: url)
            if digest != spec.sha256 {
                try? FileManager.default.removeItem(at: storageDirectory.appendingPathComponent(QwenModelManifest.receiptFileName))
                throw QwenModelError.checksumMismatch(file: spec.name)
            }
        }
        return true
    }

    public func removeModel() throws -> QwenModelSnapshotStatus {
        guard activeTask == nil && currentPhase == nil else {
            throw QwenModelError.downloadInProgress
        }
        var managed: Set<String> = [QwenModelManifest.receiptFileName]
        for spec in files {
            managed.insert(spec.name)
            managed.insert("\(spec.name).part")
        }
        do {
            try VeraWorkspaceIsolation.removeManagedModelArtifacts(
                in: storageDirectory,
                managedRelativePaths: managed
            )
        } catch {
            throw QwenModelError.fileSystemFailure(detail: error.localizedDescription)
        }
        lastErrorMessage = nil
        currentDownloadedBytes = 0
        currentSpeedBytesPerSec = 0
        currentSourceLabel = nil
        return statusSnapshot()
    }

    // MARK: - Internal Download & Verification Helpers

    private func setPhase(_ phase: String, onProgress: (@Sendable (QwenModelSnapshotStatus) -> Void)?) {
        currentPhase = phase
        currentSpeedBytesPerSec = 0
        onProgress?(statusSnapshot())
    }

    private func bumpProgress(
        operation: UUID,
        completedBase: Int64,
        fileOffset: Int64,
        speed: Int64,
        onProgress: (@Sendable (QwenModelSnapshotStatus) -> Void)?
    ) {
        guard activeOperationID == operation, currentPhase == "verifying" else { return }
        currentDownloadedBytes = min(totalBytes, completedBase + fileOffset)
        currentSpeedBytesPerSec = speed
        onProgress?(statusSnapshot())
    }

    private func updateProgress(
        downloaded: Int64,
        speed: Int64,
        sourceLabel: String?,
        onProgress: (@Sendable (QwenModelSnapshotStatus) -> Void)?
    ) {
        currentDownloadedBytes = min(totalBytes, downloaded)
        currentSpeedBytesPerSec = speed
        if let sourceLabel {
            currentSourceLabel = sourceLabel
        }
        onProgress?(statusSnapshot())
    }

    private func updateDownloadProgressIfActive(
        transfer: UUID,
        downloaded: Int64,
        speed: Int64,
        sourceLabel: String?,
        onProgress: (@Sendable (QwenModelSnapshotStatus) -> Void)?
    ) {
        guard currentPhase == "downloading", activeTransferID == transfer else { return }
        updateProgress(downloaded: downloaded, speed: speed, sourceLabel: sourceLabel, onProgress: onProgress)
    }

    private func downloadSingleFile(
        spec: QwenModelFileSpec,
        into directory: URL,
        completedBase: Int64,
        sources: [QwenDownloadSource],
        onProgress: (@Sendable (QwenModelSnapshotStatus) -> Void)?
    ) async throws -> ModelFileStamp {
        let partURL = directory.appendingPathComponent("\(spec.name).part")
        let finalURL = directory.appendingPathComponent(spec.name)
        var lastError: Error = QwenModelError.networkFailure(detail: "无可用下载源")

        if let existingPartSize = Self.fileSize(at: partURL), existingPartSize > spec.bytes {
            _ = Darwin.unlink(partURL.path)
        }

        if Self.fileSize(at: partURL) == spec.bytes {
            let stamp = try ModelFileStamp(partURL)
            let digest = try await Self.sha256HexDetached(of: partURL)
            if digest == spec.sha256 {
                let installed = try stamp.promote(partURL, to: finalURL)
                updateProgress(downloaded: completedBase + spec.bytes, speed: 0, sourceLabel: nil, onProgress: onProgress)
                return installed
            } else {
                _ = Darwin.unlink(partURL.path)
            }
        }

        let downloader = ChunkedDownloadSession(requestTimeout: 25, resourceTimeout: 7200)
        defer { downloader.invalidate() }

        for source in sources {
            try Task.checkCancellation()
            guard let remoteURL = source.fileURL(for: spec.name) else { continue }
            var resumeOffset = Self.fileSize(at: partURL) ?? 0
            if resumeOffset < 0 || resumeOffset > spec.bytes {
                _ = Darwin.unlink(partURL.path)
                resumeOffset = 0
            }

            var req = URLRequest(url: remoteURL)
            req.httpMethod = "GET"
            req.setValue("Vera-Desktop/1.0", forHTTPHeaderField: "User-Agent")
            req.setValue("identity", forHTTPHeaderField: "Accept-Encoding")
            if resumeOffset > 0 && resumeOffset < spec.bytes {
                req.setValue("bytes=\(resumeOffset)-", forHTTPHeaderField: "Range")
            }

            do {
                let transferID = UUID()
                activeTransferID = transferID
                defer { activeTransferID = nil }
                updateProgress(downloaded: completedBase + resumeOffset, speed: 0, sourceLabel: source.label, onProgress: onProgress)
                let sourceLabel = source.label
                let expectedBytes = spec.bytes
                let fileName = spec.name
                let result = try await downloader.download(
                    request: req,
                    to: partURL,
                    expectedBytes: expectedBytes,
                    requestedResumeOffset: resumeOffset,
                    bufferSize: 262_144,
                    progressIntervalSeconds: 0.18,
                    synchronizeOnComplete: true,
                    validateResponse: { http, requestedOffset in
                        let appending: Bool
                        let effectiveOffset: Int64
                        if requestedOffset > 0 && http.statusCode == 206 {
                            guard ChunkedDownloadSession.matchesResume(http, offset: requestedOffset, total: expectedBytes) else {
                                return .reject(QwenModelError.networkFailure(detail: "\(sourceLabel) 断点起始位置不匹配"))
                            }
                            appending = true
                            effectiveOffset = requestedOffset
                        } else if http.statusCode == 200 {
                            appending = false
                            effectiveOffset = 0
                        } else if http.statusCode == 416 {
                            _ = Darwin.unlink(partURL.path)
                            return .reject(QwenModelError.networkFailure(detail: "\(sourceLabel) 断点范围失效，正在重试"))
                        } else {
                            return .reject(QwenModelError.networkFailure(detail: "\(sourceLabel) 返回 HTTP \(http.statusCode)"))
                        }

                        if let remoteTotal = Self.parseExpectedTotalBytes(statusCode: http.statusCode, headers: http.allHeaderFields),
                           remoteTotal != expectedBytes {
                            return .reject(QwenModelError.sizeMismatch(file: fileName, actual: remoteTotal, expected: expectedBytes))
                        }
                        return .accept(appending: appending, effectiveResumeOffset: effectiveOffset)
                    },
                    onProgress: { [weak self] writtenInFile, speed in
                        Task {
                            await self?.updateDownloadProgressIfActive(
                                transfer: transferID,
                                downloaded: completedBase + writtenInFile,
                                speed: speed,
                                sourceLabel: sourceLabel,
                                onProgress: onProgress
                            )
                        }
                    }
                )

                try Task.checkCancellation()
                guard result.bytesWritten == spec.bytes else {
                    if !result.appending || result.bytesWritten > spec.bytes {
                        _ = Darwin.unlink(partURL.path)
                    }
                    lastError = QwenModelError.sizeMismatch(file: spec.name, actual: result.bytesWritten, expected: spec.bytes)
                    continue
                }

                setPhase("verifying", onProgress: onProgress)
                let matches = try await result.matchesDigest(spec.sha256, at: partURL)
                currentPhase = "downloading"
                guard matches else {
                    _ = Darwin.unlink(partURL.path)
                    lastError = QwenModelError.checksumMismatch(file: spec.name)
                    continue
                }

                let installed = try result.fileStamp.promote(partURL, to: finalURL)
                updateProgress(downloaded: completedBase + spec.bytes, speed: result.finalSpeedBytesPerSec, sourceLabel: source.label, onProgress: onProgress)
                return installed
            } catch is CancellationError {
                throw CancellationError()
            } catch let qerr as QwenModelError {
                lastError = qerr
            } catch let cerr as ChunkedDownloadError {
                switch cerr {
                case .invalidResponse:
                    lastError = QwenModelError.networkFailure(detail: "\(source.label) 响应无效")
                case let .sizeExceeded(actual, expected):
                    _ = Darwin.unlink(partURL.path)
                    lastError = QwenModelError.sizeMismatch(file: spec.name, actual: actual, expected: expected)
                case .resumeFileMismatch:
                    _ = Darwin.unlink(partURL.path)
                    lastError = QwenModelError.networkFailure(detail: "\(source.label) 断点文件不一致，正在重试")
                }
            } catch let error as CocoaError {
                currentPhase = "downloading"
                let fsError = QwenModelError.fileSystemFailure(detail: error.localizedDescription)
                if Self.isOutOfSpaceError(error) {
                    throw fsError
                }
                lastError = fsError
            } catch let error as POSIXError where error.code == .ENOSPC {
                currentPhase = "downloading"
                throw QwenModelError.fileSystemFailure(detail: error.localizedDescription)
            } catch {
                if Self.isOutOfSpaceError(error) {
                    currentPhase = "downloading"
                    throw QwenModelError.fileSystemFailure(detail: error.localizedDescription)
                }
                lastError = QwenModelError.networkFailure(detail: "\(source.label) 连接中断")
            }
        }

        throw (lastError as? QwenModelError) ?? .networkFailure(detail: lastError.localizedDescription)
    }

    internal static func isOutOfSpaceError(_ error: Error) -> Bool {
        if let cocoa = error as? CocoaError, cocoa.code == .fileWriteOutOfSpace {
            return true
        }
        if let posix = error as? POSIXError, posix.code == .ENOSPC {
            return true
        }
        let nsError = error as NSError
        if nsError.domain == NSCocoaErrorDomain && nsError.code == CocoaError.fileWriteOutOfSpace.rawValue {
            return true
        }
        if nsError.domain == NSPOSIXErrorDomain && nsError.code == Int(ENOSPC) {
            return true
        }
        if let underlying = nsError.userInfo[NSUnderlyingErrorKey] as? Error {
            return isOutOfSpaceError(underlying)
        }
        return false
    }

    public static func parseExpectedTotalBytes(statusCode: Int, headers: [AnyHashable: Any]) -> Int64? {
        func headerValue(_ name: String) -> String? {
            let target = name.lowercased()
            for (k, v) in headers {
                if String(describing: k).lowercased() == target {
                    return String(describing: v).trimmingCharacters(in: .whitespacesAndNewlines)
                }
            }
            return nil
        }
        if let encoding = headerValue("Content-Encoding")?.lowercased(),
           !encoding.isEmpty, encoding != "identity" {
            return nil
        }
        if statusCode == 206, let contentRange = headerValue("Content-Range") {
            if let slashIdx = contentRange.lastIndex(of: "/") {
                let totalStr = contentRange[contentRange.index(after: slashIdx)...]
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                if totalStr != "*", let total = Int64(totalStr), total >= 0 {
                    return total
                }
            }
            return nil
        }
        if statusCode == 200, let contentLength = headerValue("Content-Length"),
           let total = Int64(contentLength), total >= 0 {
            return total
        }
        return nil
    }

    private static func rankSources(_ sources: [QwenDownloadSource], probeSpec: QwenModelFileSpec?) async -> [QwenDownloadSource] {
        guard sources.count > 1 else { return sources }
        let probeFileName = probeSpec?.name ?? "config.json"
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 2.5
        config.timeoutIntervalForResource = 2.5
        let session = URLSession(configuration: config, delegate: ModelDownloadDelegate(), delegateQueue: nil)
        defer { session.finishTasksAndInvalidate() }

        return await withTaskGroup(of: (Int, Double).self) { group in
            for (idx, source) in sources.enumerated() {
                group.addTask {
                    guard let url = source.fileURL(for: probeFileName) else {
                        return (idx, Double.greatestFiniteMagnitude)
                    }
                    var req = URLRequest(url: url)
                    req.httpMethod = "GET"
                    req.setValue("bytes=0-0", forHTTPHeaderField: "Range")
                    req.setValue("identity", forHTTPHeaderField: "Accept-Encoding")
                    req.setValue("Vera-Desktop/1.0", forHTTPHeaderField: "User-Agent")
                    let t0 = ContinuousClock.now
                    do {
                        let (_, resp) = try await session.data(for: req)
                        if let http = resp as? HTTPURLResponse,
                           ModelDownloadDelegate.allowsResponse(http, requested: url),
                           (200...206).contains(http.statusCode) {
                            if let spec = probeSpec,
                               let remoteTotal = parseExpectedTotalBytes(statusCode: http.statusCode, headers: http.allHeaderFields),
                               remoteTotal != spec.bytes {
                                return (idx, Double.greatestFiniteMagnitude)
                            }
                            let d = ContinuousClock.now - t0
                            let sec = Double(d.components.seconds) + Double(d.components.attoseconds) / 1e18
                            return (idx, sec)
                        }
                    } catch {}
                    return (idx, Double.greatestFiniteMagnitude)
                }
            }
            var scores: [(Int, Double)] = []
            for await item in group {
                scores.append(item)
            }
            scores.sort { a, b in
                if a.1 == b.1 { return a.0 < b.0 }
                return a.1 < b.1
            }
            return scores.map { sources[$0.0] }
        }
    }

    private static func sha256HexDetached(of url: URL, onBytesRead: (@Sendable (Int64) -> Void)? = nil) async throws -> String {
        let reader = Task.detached(priority: .utility) {
            try Self.sha256Hex(of: url, checkCancellation: true, onBytesRead: onBytesRead)
        }
        return try await awaitModelOperation(reader)
    }

    public static func sha256Hex(of url: URL, checkCancellation: Bool = false, onBytesRead: ((Int64) -> Void)? = nil) throws -> String {
        let handle = try FileHandle(forReadingFrom: url)
        defer { try? handle.close() }
        var hasher = SHA256()
        var totalRead: Int64 = 0
        var lastCallbackBytes: Int64 = 0
        while true {
            if checkCancellation { try Task.checkCancellation() }
            let chunk = try autoreleasepool { try handle.read(upToCount: 1 << 20) ?? Data() }
            if chunk.isEmpty { break }
            hasher.update(data: chunk)
            totalRead += Int64(chunk.count)
            if let onBytesRead, totalRead - lastCallbackBytes >= (16 << 20) {
                lastCallbackBytes = totalRead
                onBytesRead(totalRead)
            }
        }
        let digest = hasher.finalize()
        return digest.map { String(format: "%02x", $0) }.joined()
    }

    private static func ensurePrivateDirectory(_ directory: URL) throws {
        do {
            try FileManager.default.createDirectory(
                at: directory,
                withIntermediateDirectories: true,
                attributes: [.posixPermissions: 0o700]
            )
            _ = Darwin.chmod(directory.path, 0o700)
        } catch {
            throw QwenModelError.fileSystemFailure(detail: error.localizedDescription)
        }
    }

    private static func chmodPrivateFile(_ url: URL) throws {
        _ = Darwin.chmod(url.path, 0o600)
    }

    private static func writeReceipt(
        in directory: URL, files: [QwenModelFileSpec], totalBytes: Int64, verified: [(URL, ModelFileStamp)]
    ) throws {
        let map = Dictionary(uniqueKeysWithValues: files.map { ($0.name, $0.bytes) })
        let receipt = QwenManifestReceipt(
            repoID: QwenModelManifest.repoID,
            revision: QwenModelManifest.revision,
            totalBytes: totalBytes,
            verifiedAt: Date().timeIntervalSince1970,
            files: map
        )
        let receiptURL = directory.appendingPathComponent(QwenModelManifest.receiptFileName)
        let data = try JSONEncoder().encode(receipt)
        try Task.checkCancellation()
        for (url, stamp) in verified { try stamp.check(url, invalidating: receiptURL) }
        try data.write(to: receiptURL, options: .atomic)
        try chmodPrivateFile(receiptURL)
    }

    private static func verifyInstalledReceiptAndSizes(in directory: URL, files: [QwenModelFileSpec], totalBytes: Int64) -> Bool {
        let receiptURL = directory.appendingPathComponent(QwenModelManifest.receiptFileName)
        guard let data = try? Data(contentsOf: receiptURL),
              let receipt = try? JSONDecoder().decode(QwenManifestReceipt.self, from: data),
              receipt.repoID == QwenModelManifest.repoID,
              receipt.revision == QwenModelManifest.revision,
              receipt.totalBytes == totalBytes else {
            return false
        }
        return directoryHasMatchingFileSizes(directory, files: files)
    }

    private static func directoryHasMatchingFileSizes(_ directory: URL, files: [QwenModelFileSpec]) -> Bool {
        let uid = geteuid()
        for spec in files {
            let fileURL = directory.appendingPathComponent(spec.name)
            var st = stat()
            guard Darwin.lstat(fileURL.path, &st) == 0,
                  (st.st_mode & S_IFMT) == S_IFREG,
                  st.st_uid == uid,
                  st.st_nlink == 1,
                  (st.st_mode & 0o022) == 0,
                  st.st_size == spec.bytes else {
                return false
            }
        }
        return true
    }

    private static func cacheSnapshotHasMatchingFiles(
        _ snapshotDir: URL,
        hubRoot: URL,
        files: [QwenModelFileSpec]
    ) -> Bool {
        let uid = geteuid()
        let canonicalHub = hubRoot.standardizedFileURL.resolvingSymlinksInPath().path
        let hubPrefix = canonicalHub.hasSuffix("/") ? canonicalHub : canonicalHub + "/"
        for spec in files {
            let resolved = snapshotDir.appendingPathComponent(spec.name).resolvingSymlinksInPath()
            let resolvedPath = resolved.standardizedFileURL.path
            guard resolvedPath.hasPrefix(hubPrefix) else {
                return false
            }
            var st = stat()
            guard Darwin.lstat(resolvedPath, &st) == 0,
                  (st.st_mode & S_IFMT) == S_IFREG,
                  st.st_uid == uid,
                  st.st_size == spec.bytes else {
                return false
            }
        }
        return true
    }

    private static func existingDownloadedBytes(in directory: URL, files: [QwenModelFileSpec]) -> Int64 {
        var sum: Int64 = 0
        for spec in files {
            let finalURL = directory.appendingPathComponent(spec.name)
            if let sz = fileSize(at: finalURL), sz == spec.bytes {
                sum += sz
                continue
            }
            let partURL = directory.appendingPathComponent("\(spec.name).part")
            if let sz = fileSize(at: partURL), sz > 0 {
                sum += min(sz, spec.bytes)
            }
        }
        return sum
    }

    private static func fileSize(at url: URL) -> Int64? {
        guard let attrs = try? FileManager.default.attributesOfItem(atPath: url.path),
              let type = attrs[.type] as? FileAttributeType,
              type == .typeRegular,
              let size = attrs[.size] as? NSNumber else {
            return nil
        }
        return size.int64Value
    }

    private static func availableDiskBytes(near directory: URL) -> Int64 {
        var candidate = directory
        let fm = FileManager.default
        while !fm.fileExists(atPath: candidate.path) {
            let parent = candidate.deletingLastPathComponent()
            if parent.path == candidate.path { break }
            candidate = parent
        }
        if let values = try? candidate.resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey]),
           let avail = values.volumeAvailableCapacityForImportantUsage, avail > 0 {
            return avail
        }
        if let attrs = try? fm.attributesOfFileSystem(forPath: candidate.path),
           let free = attrs[.systemFreeSize] as? NSNumber {
            return free.int64Value
        }
        return 0
    }
}
