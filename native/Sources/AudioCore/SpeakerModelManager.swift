import CoreML
import CryptoKit
import Darwin
import Foundation

public struct SpeakerModelFileSpec: Sendable, Codable, Equatable {
    public let localPath: String
    public let repoID: String
    public let revision: String
    public let remotePath: String
    public let bytes: Int64
    public let sha256: String

    public init(localPath: String, repoID: String, revision: String, remotePath: String, bytes: Int64, sha256: String) {
        self.localPath = localPath
        self.repoID = repoID
        self.revision = revision
        self.remotePath = remotePath
        self.bytes = bytes
        self.sha256 = sha256.lowercased()
    }
}

public enum SpeakerModelManifest {
    public static let modelID = "SpeakerModels-v1"
    public static let lseendRepoID = "FluidInference/ls-eend-coreml"
    public static let lseendRevision = "28ce1b1f8ef186729df63b3886fbaae7bc10c4a1"
    public static let community1RepoID = "FluidInference/speaker-diarization-coreml"
    public static let community1Revision = "7eab74f3463c736418d0eb10296261ae581146c9"
    public static let minimumFreeDiskBytes: Int64 = 250_000_000
    public static let receiptFileName = "manifest-receipt.json"

    // Deterministic encoder generation IDs for Community-1 WeSpeaker ResNet34.
    public static let productionEmbeddingGeneration = UUID(uuidString: "C01E0001-7EAB-44F3-B082-000000008201")!

    public static let lseendFiles: [String: (Int64, String)] = [
        "analytics/coremldata.bin": (243, "86d79d7e9f2bc30200422f9ec4e3e10d341c7cc4683a7a9a57adb1c887154326"),
        "coremldata.bin": (742, "82d59494af55a0183c02bb3e2cd6e16c43c7521a45f26cabf86ce65ef7ce7079"),
        "metadata.json": (6_509, "a937f02ffcf0b89fa5d20e209fa98906e08061846dd5419a60d215a641d054d2"),
        "model.mil": (178_782, "6c6cd3a0d920100c221284ef78244410e17a07091bc3eb7d22e1f9b2bfed24a3"),
        "weights/weight.bin": (44_395_136, "565eb30c4d7f5f9fa55451b4fe06ac1e11d64afd9331f833cb56e8cb1edd7519"),
    ]

    public static let fbankFiles: [String: (Int64, String)] = [
        "analytics/coremldata.bin": (243, "0e8bd3a8b82ac123580989f490e4d9245127c535857630b543311268accc3f0a"),
        "coremldata.bin": (853, "57ac436bb0671cbb5527a339134d695f752eb77f7a18966b93c6835335595759"),
        "metadata.json": (3_409, "2623785f5d186893b82d01e84aa33a7704ef763c3309e02055f22dc9d871ce9a"),
        "model.mil": (15_667, "27aaeb21569e81bdbe2eef87789f50a37cfea800039bd134448a9417de2f30ed"),
        "weights/weight.bin": (1_776_896, "9e83fdd3ea78064b078069e4d9141603c61c47a27fd19e7e3142ff7476f8db36"),
    ]

    public static let embeddingFiles: [String: (Int64, String)] = [
        "analytics/coremldata.bin": (243, "8d6706436639b53830b4dbe8aaf9c9a843f7f582d63e16f3cb8bb7c6ccd58682"),
        "coremldata.bin": (704, "4a705bac27d151d9642f37609296042a15602a42253039e0921dc9e75da7e004"),
        "metadata.json": (2_818, "1854371eb6b438fb8aeac96afb45c999af7902581c06afdfcd7ff3cb1ce66be5"),
        "model.mil": (78_432, "22fa958aef72a561c21f874a07cbdcd30fdf40ee961c0bc2fb67c119273b46d3"),
        "weights/weight.bin": (13_412_288, "99356b2985b8d43880a657024d941d450b38820451ccff903f76ed4e52d1868b"),
    ]

    public static let files: [SpeakerModelFileSpec] = {
        var specs: [SpeakerModelFileSpec] = []
        for (rel, meta) in lseendFiles.sorted(by: { $0.key < $1.key }) {
            specs.append(SpeakerModelFileSpec(
                localPath: "ls_eend_dih3_step.mlmodelc/\(rel)",
                repoID: lseendRepoID,
                revision: lseendRevision,
                remotePath: "DIHARD III/ls_eend_dih3_step.mlmodelc/\(rel)",
                bytes: meta.0,
                sha256: meta.1
            ))
        }
        for (rel, meta) in fbankFiles.sorted(by: { $0.key < $1.key }) {
            specs.append(SpeakerModelFileSpec(
                localPath: "FBank.mlmodelc/\(rel)",
                repoID: community1RepoID,
                revision: community1Revision,
                remotePath: "FBank.mlmodelc/\(rel)",
                bytes: meta.0,
                sha256: meta.1
            ))
        }
        for (rel, meta) in embeddingFiles.sorted(by: { $0.key < $1.key }) {
            specs.append(SpeakerModelFileSpec(
                localPath: "Embedding.mlmodelc/\(rel)",
                repoID: community1RepoID,
                revision: community1Revision,
                remotePath: "Embedding.mlmodelc/\(rel)",
                bytes: meta.0,
                sha256: meta.1
            ))
        }
        return specs
    }()

    public static let totalBytes: Int64 = files.reduce(0) { $0 + $1.bytes }
}

public struct SpeakerDownloadMirror: Sendable, Equatable {
    public let id: String
    public let label: String
    public let host: String

    public init(id: String, label: String, host: String) {
        self.id = id
        self.label = label
        self.host = host.hasSuffix("/") ? String(host.dropLast()) : host
    }

    public func url(for spec: SpeakerModelFileSpec) -> URL? {
        let components = spec.remotePath.split(separator: "/").map { part -> String in
            String(part).addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? String(part)
        }
        let encoded = components.joined(separator: "/")
        return URL(string: "\(host)/\(spec.repoID)/resolve/\(spec.revision)/\(encoded)")
    }

    public static let defaultMirrors: [SpeakerDownloadMirror] = [
        SpeakerDownloadMirror(id: "hf_mirror", label: "国内加速镜像", host: "https://hf-mirror.com"),
        SpeakerDownloadMirror(id: "huggingface", label: "Hugging Face 官方源", host: "https://huggingface.co"),
    ]
}

public enum SpeakerModelError: LocalizedError, Equatable, Sendable {
    case unsupportedArchitecture
    case insufficientDiskSpace(availableBytes: Int64, requiredBytes: Int64)
    case downloadInProgress
    case localCacheNotFound
    case checksumMismatch(file: String)
    case sizeMismatch(file: String, actual: Int64, expected: Int64)
    case networkFailure(detail: String)
    case fileSystemFailure(detail: String)
    case cancelled

    public var errorDescription: String? {
        switch self {
        case .unsupportedArchitecture:
            return "本机发言人分人与声纹模型仅支持 Apple Silicon (arm64) 设备。"
        case let .insufficientDiskSpace(available, required):
            return String(format: "可用磁盘空间不足（当前 %.0f MB，至少需要 %.0f MB）。", Double(available) / 1_000_000, Double(required) / 1_000_000)
        case .downloadInProgress:
            return "声纹与分人模型正在下载或校验中。"
        case .localCacheNotFound:
            return "未在本机缓存中找到匹配的 LS-EEND 与 Community-1 模型文件。"
        case let .checksumMismatch(file):
            return "模型文件 \(file) SHA-256 校验未通过，已自动丢弃，请重试。"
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

public struct SpeakerModelSnapshotStatus: Sendable, Equatable {
    public let status: String // "not_installed" | "downloading" | "verifying" | "installed" | "unsupported" | "error"
    public let supportedArchitecture: Bool
    public let downloadedBytes: Int64
    public let totalBytes: Int64
    public let speedBytesPerSec: Int64
    public let activeSourceLabel: String?
    public let hasLocalCache: Bool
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
        self.freeDiskBytes = freeDiskBytes
        self.modelDirectoryPath = modelDirectoryPath
        self.errorMessage = errorMessage
    }
}

/// Exact allowlist SHA-256 CoreML loader used by production SpeakerWorker.
/// Prepares a verified, deterministic 0700 runtime cache copy keyed by euid + bundle name + manifest digest
/// so CoreML E5RT compilation caches hit across launches while every load still performs a full single-pass
/// SHA-256 verification and never mutates the read-only verified model store.
public enum SpeakerPinnedCoreML {
    public enum Rejection: Error { case unavailable, unapproved }

    public static func manifestDigest(bundleName: String, files allowed: [String: (Int64, String)]) -> String {
        var hasher = SHA256()
        hasher.update(data: Data("v1\n\(bundleName)\n".utf8))
        for (rel, meta) in allowed.sorted(by: { $0.key < $1.key }) {
            hasher.update(data: Data("\(rel):\(meta.0):\(meta.1.lowercased())\n".utf8))
        }
        return hasher.finalize().prefix(8).map { String(format: "%02x", $0) }.joined()
    }

    public static func deterministicCacheRoot(
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> URL? {
        if environment["VERA_SPEAKER_EPHEMERAL_SCRATCH"] == "1" {
            return nil
        }
        let uid = geteuid()
        if let explicit = environment["VERA_SPEAKER_COREML_CACHE_DIR"]?.trimmingCharacters(in: .whitespacesAndNewlines),
           !explicit.isEmpty, explicit.hasPrefix("/"), !explicit.contains(".."), !explicit.utf8.contains(0) {
            return URL(fileURLWithPath: explicit, isDirectory: true)
        }
        if let stateDir = VeraWorkspaceIsolation.resolveExplicitDirectory(
            environment: environment,
            keys: ["VERA_WORKBENCH_STATE_DIR", "ZSJH_WORKBENCH_STATE_DIR"]
        ) {
            return stateDir.appendingPathComponent("CoreMLCache-u\(uid)", isDirectory: true)
        }
        let cachesBase = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first
            ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Caches", isDirectory: true)
        return cachesBase
            .appendingPathComponent("ZSJH", isDirectory: true)
            .appendingPathComponent("SpeakerCoreMLCache-u\(uid)", isDirectory: true)
    }

    public static func deterministicSlotDirectory(
        forBundleNamed bundleName: String,
        files allowed: [String: (Int64, String)],
        cacheRoot: URL
    ) -> URL {
        let stem = bundleName.hasSuffix(".mlmodelc") ? String(bundleName.dropLast(".mlmodelc".count)) : bundleName
        let digest = manifestDigest(bundleName: bundleName, files: allowed)
        return cacheRoot.appendingPathComponent("u\(geteuid())-\(stem)-\(digest)", isDirectory: true)
    }

    public static func verifyBundle(_ url: URL, files allowed: [String: (Int64, String)]) throws {
        try verifyBundle(url, files: allowed, strictPrivateMode: false)
    }

    public static func verifyBundle(
        _ url: URL,
        files allowed: [String: (Int64, String)],
        strictPrivateMode: Bool
    ) throws {
        let permMask: mode_t = strictPrivateMode ? 0o077 : 0o022
        var root = stat()
        guard url.pathExtension == "mlmodelc", lstat(url.path, &root) == 0,
              root.st_mode & S_IFMT == S_IFDIR, root.st_uid == geteuid(), root.st_mode & permMask == 0 else {
            throw Rejection.unavailable
        }
        let canonical = url.standardizedFileURL.resolvingSymlinksInPath()
        let basePath = canonical.path.hasSuffix("/") ? canonical.path : canonical.path + "/"
        guard let enumerator = FileManager.default.enumerator(at: canonical, includingPropertiesForKeys: nil) else {
            throw Rejection.unavailable
        }
        var seen: Set<String> = []
        for case let item as URL in enumerator {
            let itemPath = item.standardizedFileURL.path
            guard itemPath.hasPrefix(basePath) else { throw Rejection.unapproved }
            let local = String(itemPath.dropFirst(basePath.count))
            var info = stat()
            guard lstat(item.path, &info) == 0, info.st_uid == geteuid(), info.st_mode & permMask == 0 else {
                throw Rejection.unapproved
            }
            if info.st_mode & S_IFMT == S_IFDIR && ["analytics", "weights"].contains(local) { continue }
            guard info.st_mode & S_IFMT == S_IFREG, info.st_nlink == 1,
                  let (size, expected) = allowed[local], info.st_size == size else {
                throw Rejection.unapproved
            }
            let fd = open(item.path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
            guard fd >= 0 else { throw Rejection.unapproved }
            var fdInfo = stat()
            guard fstat(fd, &fdInfo) == 0,
                  fdInfo.st_dev == info.st_dev,
                  fdInfo.st_ino == info.st_ino,
                  fdInfo.st_mode & S_IFMT == S_IFREG,
                  fdInfo.st_uid == geteuid(),
                  fdInfo.st_nlink == 1,
                  fdInfo.st_size == size else {
                close(fd)
                throw Rejection.unapproved
            }
            let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
            defer { try? handle.close() }
            var digest = SHA256()
            var readBytes: Int64 = 0
            while let slice = try handle.read(upToCount: 1_048_576), !slice.isEmpty {
                readBytes += Int64(slice.count)
                guard readBytes <= size else { throw Rejection.unapproved }
                digest.update(data: slice)
            }
            guard readBytes == size,
                  digest.finalize().map({ String(format: "%02x", $0) }).joined() == expected else {
                throw Rejection.unapproved
            }
            seen.insert(local)
        }
        guard seen == Set(allowed.keys) else { throw Rejection.unapproved }
    }

    private static func verifySourceBundleMetadata(_ url: URL, files allowed: [String: (Int64, String)]) throws {
        var root = stat()
        guard url.pathExtension == "mlmodelc", lstat(url.path, &root) == 0,
              root.st_mode & S_IFMT == S_IFDIR, root.st_uid == geteuid(), root.st_mode & 0o022 == 0 else {
            throw Rejection.unavailable
        }
        let canonical = url.standardizedFileURL.resolvingSymlinksInPath()
        let basePath = canonical.path.hasSuffix("/") ? canonical.path : canonical.path + "/"
        guard let enumerator = FileManager.default.enumerator(at: canonical, includingPropertiesForKeys: nil) else {
            throw Rejection.unavailable
        }
        var seen: Set<String> = []
        for case let item as URL in enumerator {
            let itemPath = item.standardizedFileURL.path
            guard itemPath.hasPrefix(basePath) else { throw Rejection.unapproved }
            let local = String(itemPath.dropFirst(basePath.count))
            var info = stat()
            guard lstat(item.path, &info) == 0, info.st_uid == geteuid(), info.st_mode & 0o022 == 0 else {
                throw Rejection.unapproved
            }
            if info.st_mode & S_IFMT == S_IFDIR && ["analytics", "weights"].contains(local) { continue }
            guard info.st_mode & S_IFMT == S_IFREG, info.st_nlink == 1,
                  let (size, _) = allowed[local], info.st_size == size else {
                throw Rejection.unapproved
            }
            seen.insert(local)
        }
        guard seen == Set(allowed.keys) else { throw Rejection.unapproved }
    }

    private static func ensureOwnedPrivateCacheRoot(_ root: URL) throws -> URL {
        let fm = FileManager.default
        let uid = geteuid()
        let parent = root.deletingLastPathComponent()
        if !fm.fileExists(atPath: parent.path) {
            try fm.createDirectory(at: parent, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        }
        var st = stat()
        if lstat(root.path, &st) != 0 {
            guard errno == ENOENT else { throw Rejection.unavailable }
            if mkdir(root.path, 0o700) != 0 && errno != EEXIST {
                throw Rejection.unavailable
            }
            guard lstat(root.path, &st) == 0 else { throw Rejection.unavailable }
        }
        guard (st.st_mode & S_IFMT) == S_IFDIR, st.st_uid == uid else {
            throw Rejection.unapproved
        }
        // The configured directory can predate the app. Never change the
        // permissions of a user-supplied or shared directory.
        guard st.st_mode & 0o777 == 0o700 else { throw Rejection.unapproved }
        guard let cReal = Darwin.realpath(root.path, nil) else {
            throw Rejection.unavailable
        }
        defer { free(cReal) }
        return URL(fileURLWithPath: String(cString: cReal), isDirectory: true)
    }

    private static func openSlotLock(_ slot: URL) throws -> Int32 {
        let path = slot.deletingLastPathComponent().appendingPathComponent(".lock-\(slot.lastPathComponent)")
        let fd = open(path.path, O_CREAT | O_RDWR | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else {
            throw errno == ELOOP ? Rejection.unapproved : Rejection.unavailable
        }
        var st = stat()
        guard fstat(fd, &st) == 0, st.st_mode & S_IFMT == S_IFREG,
              st.st_uid == geteuid(), st.st_nlink == 1, st.st_mode & 0o077 == 0 else {
            close(fd)
            throw Rejection.unapproved
        }
        return fd
    }

    // Caller holds the slot's exclusive lock. Slots live under configurable
    // roots, so only remove manifest paths and empty directories. Keep the
    // lock inode stable for concurrent processes, including after uninstall.
    private static func clearManagedSlot(
        _ slot: URL, bundleName: String, files: [String: (Int64, String)]
    ) throws {
        var st = stat()
        guard lstat(slot.path, &st) == 0 else {
            if errno == ENOENT { return }
            throw Rejection.unavailable
        }
        if st.st_mode & S_IFMT == S_IFLNK {
            guard unlink(slot.path) == 0 else { throw Rejection.unavailable }
            return
        }
        guard st.st_mode & S_IFMT == S_IFDIR, st.st_uid == geteuid() else { throw Rejection.unapproved }
        let bundle = slot.appendingPathComponent(bundleName, isDirectory: true)
        if lstat(bundle.path, &st) == 0, st.st_mode & S_IFMT == S_IFLNK {
            guard unlink(bundle.path) == 0 else { throw Rejection.unavailable }
        } else {
            try VeraWorkspaceIsolation.removeManagedModelArtifacts(
                in: bundle, managedRelativePaths: Set(files.keys),
                removableSubdirectoriesDesc: ["analytics", "weights"]
            )
        }
        _ = Darwin.rmdir(slot.path)
    }

    static func removeRuntimeCopies(in root: URL) throws {
        var st = stat()
        guard lstat(root.path, &st) == 0 else {
            if errno == ENOENT { return }
            throw Rejection.unavailable
        }
        let cache = try ensureOwnedPrivateCacheRoot(root)
        for (name, files) in [
            ("ls_eend_dih3_step.mlmodelc", SpeakerModelManifest.lseendFiles),
            ("FBank.mlmodelc", SpeakerModelManifest.fbankFiles),
            ("Embedding.mlmodelc", SpeakerModelManifest.embeddingFiles),
        ] {
            let slot = deterministicSlotDirectory(forBundleNamed: name, files: files, cacheRoot: cache)
            let fd = try openSlotLock(slot)
            defer { close(fd) }
            try acquireFlock(fd, operation: LOCK_EX)
            try clearManagedSlot(slot, bundleName: name, files: files)
        }
    }

    private static func acquireFlock(_ fd: Int32, operation: Int32) throws {
        while flock(fd, operation) != 0 {
            if errno == EINTR { continue }
            throw Rejection.unavailable
        }
    }

    private static func copyAllowedBundleFiles(
        from sourceBundle: URL,
        to destBundle: URL,
        files allowed: [String: (Int64, String)]
    ) throws {
        let uid = geteuid()
        guard mkdir(destBundle.path, 0o700) == 0 else { throw Rejection.unavailable }
        _ = chmod(destBundle.path, 0o700)
        var createdSubdirs: Set<String> = []
        let chunkSize = 1_048_576
        var buffer = [UInt8](repeating: 0, count: chunkSize)

        for (rel, meta) in allowed.sorted(by: { $0.key < $1.key }) {
            let parts = rel.split(separator: "/").map(String.init)
            if parts.count > 1 {
                let subdir = parts.dropLast().joined(separator: "/")
                guard ["analytics", "weights"].contains(subdir) else { throw Rejection.unapproved }
                if createdSubdirs.insert(subdir).inserted {
                    let subURL = destBundle.appendingPathComponent(subdir, isDirectory: true)
                    guard mkdir(subURL.path, 0o700) == 0 else { throw Rejection.unavailable }
                    _ = chmod(subURL.path, 0o700)
                }
            }
            let srcPath = sourceBundle.appendingPathComponent(rel).path
            let srcFD = open(srcPath, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
            guard srcFD >= 0 else { throw Rejection.unapproved }
            defer { close(srcFD) }
            var srcStat = stat()
            guard fstat(srcFD, &srcStat) == 0,
                  (srcStat.st_mode & S_IFMT) == S_IFREG,
                  srcStat.st_uid == uid,
                  srcStat.st_nlink == 1,
                  srcStat.st_size == meta.0 else {
                throw Rejection.unapproved
            }

            let dstPath = destBundle.appendingPathComponent(rel).path
            let dstFD = open(dstPath, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
            guard dstFD >= 0 else { throw Rejection.unavailable }
            defer { close(dstFD) }
            _ = fchmod(dstFD, 0o600)

            var totalCopied: Int64 = 0
            while true {
                let nRead = buffer.withUnsafeMutableBytes { raw in
                    Darwin.read(srcFD, raw.baseAddress!, raw.count)
                }
                if nRead < 0 {
                    if errno == EINTR { continue }
                    throw Rejection.unavailable
                }
                if nRead == 0 { break }
                totalCopied += Int64(nRead)
                guard totalCopied <= meta.0 else { throw Rejection.unapproved }
                var written = 0
                while written < nRead {
                    let nWrite = buffer.withUnsafeBytes { raw in
                        Darwin.write(dstFD, raw.baseAddress!.advanced(by: written), nRead - written)
                    }
                    if nWrite < 0 {
                        if errno == EINTR { continue }
                        throw Rejection.unavailable
                    }
                    if nWrite == 0 { throw Rejection.unavailable }
                    written += nWrite
                }
            }
            guard totalCopied == meta.0 else { throw Rejection.unapproved }
        }
    }

    private static let scratchLock = NSLock()
    private static var activeScratchPaths: Set<String> = []

    public static func cleanupAllIsolatedScratchDirectories() {
        let paths: [String] = scratchLock.withLock {
            let current = Array(activeScratchPaths)
            activeScratchPaths.removeAll()
            return current
        }
        for path in paths {
            try? FileManager.default.removeItem(atPath: path)
        }
    }

    private static func loadEphemeralScratch(
        _ sourceBundle: URL,
        files allowed: [String: (Int64, String)],
        computeUnits: MLComputeUnits
    ) throws -> (model: MLModel, cleanup: () -> Void) {
        try verifyBundle(sourceBundle, files: allowed)
        var template = Array("/private/tmp/vera-spk-coreml-XXXXXX".utf8CString)
        guard mkdtemp(&template) != nil else { throw Rejection.unavailable }
        let scratch = URL(fileURLWithPath: String(cString: template), isDirectory: true)
        let scratchPath = scratch.path
        scratchLock.withLock { _ = activeScratchPaths.insert(scratchPath) }
        do {
            try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: scratchPath)
            let dest = scratch.appendingPathComponent(sourceBundle.lastPathComponent, isDirectory: true)
            try FileManager.default.copyItem(at: sourceBundle, to: dest)
            try verifyBundle(dest, files: allowed)
            let config = MLModelConfiguration()
            config.computeUnits = computeUnits
            let model = try MLModel(contentsOf: dest, configuration: config)
            return (model, {
                scratchLock.withLock { _ = activeScratchPaths.remove(scratchPath) }
                try? FileManager.default.removeItem(atPath: scratchPath)
            })
        } catch {
            scratchLock.withLock { _ = activeScratchPaths.remove(scratchPath) }
            try? FileManager.default.removeItem(atPath: scratchPath)
            throw error
        }
    }

    private static func isValidPrivateSlot(_ slotDir: URL, bundle destBundle: URL, files allowed: [String: (Int64, String)]) -> Bool {
        var slotSt = stat()
        guard lstat(slotDir.path, &slotSt) == 0,
              (slotSt.st_mode & S_IFMT) == S_IFDIR,
              slotSt.st_uid == geteuid(),
              (slotSt.st_mode & 0o077) == 0 else {
            return false
        }
        do {
            try verifyBundle(destBundle, files: allowed, strictPrivateMode: true)
            return true
        } catch {
            return false
        }
    }

    public static func loadIsolated(
        _ sourceBundle: URL,
        files allowed: [String: (Int64, String)],
        computeUnits: MLComputeUnits = .cpuAndNeuralEngine,
        cacheRootOverride: URL? = nil
    ) throws -> (model: MLModel, cleanup: () -> Void) {
        let resolvedCacheRoot: URL?
        if let override = cacheRootOverride {
            resolvedCacheRoot = override
        } else {
            resolvedCacheRoot = deterministicCacheRoot()
        }
        guard let cacheRoot = resolvedCacheRoot else {
            return try loadEphemeralScratch(sourceBundle, files: allowed, computeUnits: computeUnits)
        }

        // Fast lstat-only structural check on sourceBundle (missing/uninstalled/symlinked source fails immediately).
        try verifySourceBundleMetadata(sourceBundle, files: allowed)

        let canonicalRoot = try ensureOwnedPrivateCacheRoot(cacheRoot)
        let bundleName = sourceBundle.lastPathComponent
        let slotDir = deterministicSlotDirectory(forBundleNamed: bundleName, files: allowed, cacheRoot: canonicalRoot)
        let destBundle = slotDir.appendingPathComponent(bundleName, isDirectory: true)
        let lockFD = try openSlotLock(slotDir)
        defer { close(lockFD) }

        let config = MLModelConfiguration()
        config.computeUnits = computeUnits

        // Fast path under shared lock: single-pass full SHA-256 verification directly on deterministic slot ->
        // zero-copy MLModel(contentsOf:) hitting CoreML E5RT compiled cache.
        try acquireFlock(lockFD, operation: LOCK_SH)
        if isValidPrivateSlot(slotDir, bundle: destBundle, files: allowed) {
            let model = try MLModel(contentsOf: destBundle, configuration: config)
            return (model, {})
        }

        // Cache miss or integrity/permission/symlink anomaly: upgrade to exclusive lock and atomically rebuild.
        _ = flock(lockFD, LOCK_UN)
        try acquireFlock(lockFD, operation: LOCK_EX)

        // Re-check after acquiring LOCK_EX in case a sibling process just populated the slot.
        if isValidPrivateSlot(slotDir, bundle: destBundle, files: allowed) {
            try acquireFlock(lockFD, operation: LOCK_SH)
            let model = try MLModel(contentsOf: destBundle, configuration: config)
            return (model, {})
        }

        let stagingName = ".staging-\(getpid())-\(UUID().uuidString)"
        let stagingSlot = canonicalRoot.appendingPathComponent(stagingName, isDirectory: true)
        let stagingPath = stagingSlot.path
        guard mkdir(stagingPath, 0o700) == 0 else { throw Rejection.unavailable }
        _ = chmod(stagingPath, 0o700)
        scratchLock.withLock { _ = activeScratchPaths.insert(stagingPath) }
        var promoted = false
        defer {
            scratchLock.withLock { _ = activeScratchPaths.remove(stagingPath) }
            if !promoted {
                try? FileManager.default.removeItem(atPath: stagingPath)
            }
        }

        let stagedBundle = stagingSlot.appendingPathComponent(bundleName, isDirectory: true)
        try copyAllowedBundleFiles(from: sourceBundle, to: stagedBundle, files: allowed)
        // Single-pass full SHA-256 verification on staged copy before atomic publish.
        try verifyBundle(stagedBundle, files: allowed, strictPrivateMode: true)

        try clearManagedSlot(slotDir, bundleName: bundleName, files: allowed)
        var remaining = stat()
        if lstat(slotDir.path, &remaining) == 0 {
            // An unrelated file kept the directory alive. Publish only the
            // verified bundle, or use ephemeral storage if that path is taken.
            guard remaining.st_mode & S_IFMT == S_IFDIR, remaining.st_uid == geteuid(),
                  remaining.st_mode & 0o777 == 0o700,
                  lstat(destBundle.path, &remaining) != 0, errno == ENOENT else {
                return try loadEphemeralScratch(sourceBundle, files: allowed, computeUnits: computeUnits)
            }
            guard Darwin.rename(stagedBundle.path, destBundle.path) == 0 else { throw Rejection.unavailable }
        } else {
            guard errno == ENOENT, Darwin.rename(stagingPath, slotDir.path) == 0 else { throw Rejection.unavailable }
            promoted = true
        }

        // Downgrade to shared lock while CoreML opens the verified deterministic bundle.
        try acquireFlock(lockFD, operation: LOCK_SH)
        let model = try MLModel(contentsOf: destBundle, configuration: config)
        return (model, {})
    }
}

private struct SpeakerManifestReceipt: Codable {
    let modelID: String
    let lseendRevision: String
    let community1Revision: String
    let totalBytes: Int64
    let verifiedAt: Double
    let files: [String: Int64]
}

public actor SpeakerModelManager {
    public static let shared = SpeakerModelManager()

    public let storageDirectory: URL
    private let isIsolatedStorage: Bool
    public let files: [SpeakerModelFileSpec]
    public let totalBytes: Int64
    public let mirrors: [SpeakerDownloadMirror]
    private let cacheRootsOverride: [URL]?
    private let runtimeCacheRoot: URL?

    private var activeTask: Task<Void, Error>?
    private var activeOperationID: UUID?
    private var activeTransferID: UUID?
    private var currentPhase: String?
    private var currentDownloadedBytes: Int64 = 0
    private var currentSpeedBytesPerSec: Int64 = 0
    private var currentSourceLabel: String?
    private var lastErrorMessage: String?

    public init(
        storageDirectory: URL? = nil,
        files: [SpeakerModelFileSpec] = SpeakerModelManifest.files,
        mirrors: [SpeakerDownloadMirror] = SpeakerDownloadMirror.defaultMirrors,
        cacheRootsOverride: [URL]? = nil,
        runtimeCacheRoot: URL? = nil
    ) {
        if let storageDirectory {
            self.storageDirectory = storageDirectory
            self.isIsolatedStorage = true
        } else {
            let resolved = VeraWorkspaceIsolation.resolveSpeakerModelsDirectory()
            self.storageDirectory = resolved.url
            self.isIsolatedStorage = resolved.isIsolated
        }
        self.files = files
        self.totalBytes = files.reduce(0) { $0 + $1.bytes }
        self.mirrors = mirrors
        self.cacheRootsOverride = cacheRootsOverride
        // Managers created for an alternate store must not touch the default cache.
        self.runtimeCacheRoot = runtimeCacheRoot ?? (storageDirectory == nil ? SpeakerPinnedCoreML.deterministicCacheRoot() : nil)
    }

    public static var isAppleSilicon: Bool {
        #if arch(arm64)
        return true
        #else
        return false
        #endif
    }

    public nonisolated var modelDirectoryURL: URL { storageDirectory }

    public func isInstalled() -> Bool {
        guard Self.isAppleSilicon else { return false }
        let receiptURL = storageDirectory.appendingPathComponent(SpeakerModelManifest.receiptFileName)
        guard let data = try? Data(contentsOf: receiptURL),
              let receipt = try? JSONDecoder().decode(SpeakerManifestReceipt.self, from: data),
              receipt.modelID == SpeakerModelManifest.modelID,
              receipt.lseendRevision == SpeakerModelManifest.lseendRevision,
              receipt.community1Revision == SpeakerModelManifest.community1Revision,
              receipt.totalBytes == totalBytes else {
            return false
        }
        for spec in files {
            let url = storageDirectory.appendingPathComponent(spec.localPath)
            var st = stat()
            guard lstat(url.path, &st) == 0,
                  st.st_mode & S_IFMT == S_IFREG,
                  st.st_uid == geteuid(),
                  st.st_nlink == 1,
                  st.st_mode & 0o022 == 0,
                  st.st_size == spec.bytes else {
                return false
            }
        }
        return true
    }

    private static func friendlyErrorMessage(_ error: Error) -> String {
        if let modelErr = error as? SpeakerModelError, let desc = modelErr.errorDescription {
            return desc
        }
        if error is CancellationError {
            return SpeakerModelError.cancelled.errorDescription ?? "已取消模型下载。"
        }
        return "本机模型下载或校验未能完成，请检查网络连接或磁盘权限后重试。"
    }

    public func statusSnapshot() -> SpeakerModelSnapshotStatus {
        let freeDisk = availableDiskBytes()
        if !Self.isAppleSilicon {
            return SpeakerModelSnapshotStatus(
                status: "unsupported", supportedArchitecture: false,
                downloadedBytes: 0, totalBytes: totalBytes,
                freeDiskBytes: freeDisk, modelDirectoryPath: storageDirectory.path,
                errorMessage: SpeakerModelError.unsupportedArchitecture.localizedDescription
            )
        }
        if let phase = currentPhase {
            return SpeakerModelSnapshotStatus(
                status: phase, supportedArchitecture: true,
                downloadedBytes: min(currentDownloadedBytes, totalBytes), totalBytes: totalBytes,
                speedBytesPerSec: currentSpeedBytesPerSec, activeSourceLabel: currentSourceLabel,
                hasLocalCache: false, freeDiskBytes: freeDisk,
                modelDirectoryPath: storageDirectory.path, errorMessage: nil
            )
        }
        if isInstalled() {
            return SpeakerModelSnapshotStatus(
                status: "installed", supportedArchitecture: true,
                downloadedBytes: totalBytes, totalBytes: totalBytes,
                freeDiskBytes: freeDisk, modelDirectoryPath: storageDirectory.path
            )
        }
        let partial = partialBytesOnDisk()
        let hasCache = findLocalCache() != nil
        if let err = lastErrorMessage {
            return SpeakerModelSnapshotStatus(
                status: "error", supportedArchitecture: true,
                downloadedBytes: partial, totalBytes: totalBytes,
                hasLocalCache: hasCache, freeDiskBytes: freeDisk,
                modelDirectoryPath: storageDirectory.path, errorMessage: err
            )
        }
        return SpeakerModelSnapshotStatus(
            status: "not_installed", supportedArchitecture: true,
            downloadedBytes: partial, totalBytes: totalBytes,
            hasLocalCache: hasCache, freeDiskBytes: freeDisk,
            modelDirectoryPath: storageDirectory.path
        )
    }

    public func cancelDownload() async {
        guard let task = activeTask, let opID = activeOperationID else { return }
        task.cancel()
        // The delegate can still be flushing its last buffer. Don't let a new
        // operation reuse or remove the part until that handle has been closed.
        _ = try? await task.value
        guard activeOperationID == opID else { return }
        activeTask = nil
        activeOperationID = nil
        currentPhase = nil
        currentSpeedBytesPerSec = 0
        currentSourceLabel = nil
    }

    public func removeModels() throws -> SpeakerModelSnapshotStatus {
        guard activeTask == nil && currentPhase == nil else {
            throw SpeakerModelError.downloadInProgress
        }
        var managed: Set<String> = [SpeakerModelManifest.receiptFileName]
        var subdirs = Set<String>()
        for spec in files {
            managed.insert(spec.localPath)
            managed.insert("\(spec.localPath).part")
            managed.insert("\(spec.localPath).importing")
            let parts = spec.localPath.split(separator: "/").map(String.init)
            if parts.count > 1 {
                for depth in 1..<parts.count {
                    subdirs.insert(parts.prefix(depth).joined(separator: "/"))
                }
            }
        }
        let removableSubdirsDesc = subdirs.sorted { a, b in
            let da = a.split(separator: "/").count
            let db = b.split(separator: "/").count
            return da != db ? da > db : a < b
        }
        do {
            try VeraWorkspaceIsolation.removeManagedModelArtifacts(
                in: storageDirectory,
                managedRelativePaths: managed,
                removableSubdirectoriesDesc: removableSubdirsDesc
            )
            if let runtimeCacheRoot {
                try SpeakerPinnedCoreML.removeRuntimeCopies(in: runtimeCacheRoot)
            }
        } catch {
            throw SpeakerModelError.fileSystemFailure(detail: error.localizedDescription)
        }
        lastErrorMessage = nil
        currentDownloadedBytes = 0
        currentSpeedBytesPerSec = 0
        currentSourceLabel = nil
        return statusSnapshot()
    }

    public func downloadAndInstall(
        progress: (@Sendable (SpeakerModelSnapshotStatus) -> Void)? = nil
    ) async throws -> SpeakerModelSnapshotStatus {
        guard Self.isAppleSilicon else { throw SpeakerModelError.unsupportedArchitecture }
        guard activeTask == nil && currentPhase == nil else { throw SpeakerModelError.downloadInProgress }
        let freeDisk = availableDiskBytes()
        if freeDisk > 0 && freeDisk < SpeakerModelManifest.minimumFreeDiskBytes {
            let err = SpeakerModelError.insufficientDiskSpace(
                availableBytes: freeDisk, requiredBytes: SpeakerModelManifest.minimumFreeDiskBytes
            )
            lastErrorMessage = err.localizedDescription
            throw err
        }

        let opID = UUID()
        activeOperationID = opID
        lastErrorMessage = nil
        currentPhase = "downloading"
        currentDownloadedBytes = partialBytesOnDisk()
        currentSpeedBytesPerSec = 0
        progress?(statusSnapshot())

        let task = Task<Void, Error> { [self] in
            try await self.performDownload(progress: progress)
        }
        activeTask = task
        do {
            try await awaitModelOperation(task)
            if activeOperationID == opID {
                activeTask = nil
                activeOperationID = nil
                currentPhase = nil
                currentSpeedBytesPerSec = 0
                currentSourceLabel = nil
            }
            let finalSnap = statusSnapshot()
            progress?(finalSnap)
            return finalSnap
        } catch {
            if activeOperationID == opID {
                activeTask = nil
                activeOperationID = nil
                currentPhase = nil
                currentSpeedBytesPerSec = 0
                currentSourceLabel = nil
                if error is CancellationError || (error as? SpeakerModelError) == .cancelled {
                    lastErrorMessage = nil
                } else {
                    lastErrorMessage = Self.friendlyErrorMessage(error)
                }
            }
            progress?(statusSnapshot())
            if error is CancellationError { throw SpeakerModelError.cancelled }
            throw error
        }
    }

    public func importFromLocalCache(
        progress: (@Sendable (SpeakerModelSnapshotStatus) -> Void)? = nil
    ) async throws -> SpeakerModelSnapshotStatus {
        guard Self.isAppleSilicon else { throw SpeakerModelError.unsupportedArchitecture }
        guard activeTask == nil && currentPhase == nil else { throw SpeakerModelError.downloadInProgress }
        guard let cacheMap = findLocalCache() else { throw SpeakerModelError.localCacheNotFound }

        let opID = UUID()
        activeOperationID = opID
        lastErrorMessage = nil
        currentPhase = "verifying"
        currentSourceLabel = "本机缓存"
        currentDownloadedBytes = 0
        progress?(statusSnapshot())

        do {
            try ensurePrivateDirectory(storageDirectory)
            var done: Int64 = 0
            var verified: [(URL, ModelFileStamp)] = []
            for spec in files {
                try Task.checkCancellation()
                guard let src = cacheMap[spec.localPath] else { throw SpeakerModelError.localCacheNotFound }
                let dest = storageDirectory.appendingPathComponent(spec.localPath)
                try ensurePrivateDirectory(dest.deletingLastPathComponent())
                let tmp = dest.appendingPathExtension("importing")
                _ = Darwin.unlink(tmp.path)
                try FileManager.default.copyItem(at: src, to: tmp)
                let stamp = try ModelFileStamp(tmp)
                try verifyFile(tmp, expectedBytes: spec.bytes, expectedSHA256: spec.sha256, label: spec.localPath)
                verified.append((dest, try stamp.promote(tmp, to: dest)))
                done += spec.bytes
                currentDownloadedBytes = done
                progress?(statusSnapshot())
            }
            try writeReceipt(verified: verified)
            if activeOperationID == opID {
                activeOperationID = nil
                currentPhase = nil
                currentSourceLabel = nil
            }
            let snap = statusSnapshot()
            progress?(snap)
            return snap
        } catch {
            if activeOperationID == opID {
                activeOperationID = nil
                currentPhase = nil
                currentSourceLabel = nil
                lastErrorMessage = Self.friendlyErrorMessage(error)
            }
            progress?(statusSnapshot())
            throw error
        }
    }

    private func updateDownloadProgressIfActive(
        transfer: UUID,
        downloaded: Int64,
        speed: Int64,
        progress: (@Sendable (SpeakerModelSnapshotStatus) -> Void)?
    ) {
        guard currentPhase == "downloading", activeTransferID == transfer else { return }
        currentSpeedBytesPerSec = speed
        currentDownloadedBytes = min(totalBytes, downloaded)
        progress?(statusSnapshot())
    }

    private func performDownload(progress: (@Sendable (SpeakerModelSnapshotStatus) -> Void)?) async throws {
        try ensurePrivateDirectory(storageDirectory)
        let downloader = ChunkedDownloadSession(requestTimeout: 30, resourceTimeout: 600)
        defer { downloader.invalidate() }

        var completedBase: Int64 = 0
        var verified: [(URL, ModelFileStamp)] = []
        let receipt = storageDirectory.appendingPathComponent(SpeakerModelManifest.receiptFileName)
        for spec in files {
            try Task.checkCancellation()
            let finalURL = storageDirectory.appendingPathComponent(spec.localPath)
            if let stamp = try? ModelFileStamp(finalURL),
               (try? verifyFile(finalURL, expectedBytes: spec.bytes, expectedSHA256: spec.sha256, label: spec.localPath)) != nil {
                try stamp.check(finalURL, invalidating: receipt)
                verified.append((finalURL, stamp))
                completedBase += spec.bytes
                continue
            }
            _ = Darwin.unlink(receipt.path)
            try ensurePrivateDirectory(finalURL.deletingLastPathComponent())
            let partURL = finalURL.appendingPathExtension("part")
            var downloaded = false
            var lastError: Error = SpeakerModelError.networkFailure(detail: "所有镜像源均无法访问")

            for mirror in mirrors {
                try Task.checkCancellation()
                guard let url = mirror.url(for: spec) else { continue }
                currentSourceLabel = mirror.label
                do {
                    let result = try await downloadSingleFile(
                        downloader: downloader, url: url, partURL: partURL, spec: spec,
                        completedBase: completedBase, progress: progress
                    )
                    try Task.checkCancellation()
                    currentPhase = "verifying"
                    progress?(statusSnapshot())
                    guard try await result.matchesDigest(spec.sha256, at: partURL) else {
                        throw SpeakerModelError.checksumMismatch(file: spec.localPath)
                    }
                    let installed = try result.fileStamp.promote(partURL, to: finalURL)
                    verified.append((finalURL, installed))
                    completedBase += spec.bytes
                    currentDownloadedBytes = completedBase
                    currentPhase = "downloading"
                    downloaded = true
                    break
                } catch is CancellationError {
                    throw SpeakerModelError.cancelled
                } catch SpeakerModelError.networkFailure(let detail) {
                    // A rejected response never opened the existing partial file.
                    lastError = SpeakerModelError.networkFailure(detail: detail)
                } catch {
                    // A stalled connection leaves a usable prefix for the next mirror.
                    if !(error is URLError) { _ = Darwin.unlink(partURL.path) }
                    currentPhase = "downloading"
                    lastError = error
                }
            }
            if !downloaded { throw lastError }
        }
        currentPhase = "verifying"
        progress?(statusSnapshot())
        try writeReceipt(verified: verified)
    }

    private func downloadSingleFile(
        downloader: ChunkedDownloadSession, url: URL, partURL: URL, spec: SpeakerModelFileSpec,
        completedBase: Int64, progress: (@Sendable (SpeakerModelSnapshotStatus) -> Void)?
    ) async throws -> ChunkedDownloadResult {
        var existingBytes: Int64 = 0
        if let attrs = try? FileManager.default.attributesOfItem(atPath: partURL.path),
           let sz = attrs[.size] as? NSNumber, sz.int64Value > 0, sz.int64Value < spec.bytes {
            existingBytes = sz.int64Value
        } else if FileManager.default.fileExists(atPath: partURL.path) {
            _ = Darwin.unlink(partURL.path)
        }
        var request = URLRequest(url: url)
        request.setValue("identity", forHTTPHeaderField: "Accept-Encoding")
        if existingBytes > 0 {
            request.setValue("bytes=\(existingBytes)-", forHTTPHeaderField: "Range")
        }

        let transferID = UUID()
        activeTransferID = transferID
        defer { activeTransferID = nil }
        let result: ChunkedDownloadResult
        do {
            result = try await downloader.download(
                request: request,
                to: partURL,
                expectedBytes: spec.bytes,
                requestedResumeOffset: existingBytes,
                bufferSize: 131_072,
                progressIntervalSeconds: 0.25,
                synchronizeOnComplete: false,
                validateResponse: { http, requestedOffset in
                    if http.statusCode == 416 {
                        _ = Darwin.unlink(partURL.path)
                    }
                    guard http.statusCode == 200 || http.statusCode == 206 else {
                        return .reject(SpeakerModelError.networkFailure(detail: "HTTP \(http.statusCode)"))
                    }
                    let resumed = http.statusCode == 206
                    if resumed && !ChunkedDownloadSession.matchesResume(http, offset: requestedOffset, total: spec.bytes) {
                        return .reject(SpeakerModelError.networkFailure(detail: "HTTP 206 断点范围不匹配"))
                    }
                    return .accept(appending: resumed, effectiveResumeOffset: resumed ? requestedOffset : 0)
                },
                onProgress: { [weak self] written, speed in
                    Task {
                        await self?.updateDownloadProgressIfActive(
                            transfer: transferID,
                            downloaded: completedBase + written,
                            speed: speed,
                            progress: progress
                        )
                    }
                }
            )
        } catch let cerr as ChunkedDownloadError {
            switch cerr {
            case .invalidResponse:
                throw SpeakerModelError.networkFailure(detail: "HTTP 0")
            case let .sizeExceeded(actual, expected):
                throw SpeakerModelError.sizeMismatch(file: spec.localPath, actual: actual, expected: expected)
            case .resumeFileMismatch:
                throw SpeakerModelError.networkFailure(detail: "断点文件不一致")
            }
        }

        currentDownloadedBytes = completedBase + result.bytesWritten
        guard result.bytesWritten == spec.bytes else {
            throw SpeakerModelError.sizeMismatch(file: spec.localPath, actual: result.bytesWritten, expected: spec.bytes)
        }
        return result
    }

    private func verifyFile(_ url: URL, expectedBytes: Int64, expectedSHA256: String, label: String) throws {
        var st = stat()
        guard lstat(url.path, &st) == 0, st.st_mode & S_IFMT == S_IFREG else {
            throw SpeakerModelError.fileSystemFailure(detail: label)
        }
        guard st.st_size == expectedBytes else {
            throw SpeakerModelError.sizeMismatch(file: label, actual: st.st_size, expected: expectedBytes)
        }
        let handle = try FileHandle(forReadingFrom: url)
        defer { try? handle.close() }
        var hasher = SHA256()
        while let chunk = try handle.read(upToCount: 1_048_576), !chunk.isEmpty {
            hasher.update(data: chunk)
        }
        let actual = hasher.finalize().map { String(format: "%02x", $0) }.joined()
        guard actual == expectedSHA256 else {
            throw SpeakerModelError.checksumMismatch(file: label)
        }
    }

    private func writeReceipt(verified: [(URL, ModelFileStamp)]) throws {
        var fileMap: [String: Int64] = [:]
        for spec in files { fileMap[spec.localPath] = spec.bytes }
        let receipt = SpeakerManifestReceipt(
            modelID: SpeakerModelManifest.modelID,
            lseendRevision: SpeakerModelManifest.lseendRevision,
            community1Revision: SpeakerModelManifest.community1Revision,
            totalBytes: totalBytes,
            verifiedAt: Date().timeIntervalSince1970,
            files: fileMap
        )
        let data = try JSONEncoder().encode(receipt)
        let url = storageDirectory.appendingPathComponent(SpeakerModelManifest.receiptFileName)
        try Task.checkCancellation()
        for (file, stamp) in verified { try stamp.check(file, invalidating: url) }
        try data.write(to: url, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
    }

    private func ensurePrivateDirectory(_ url: URL) throws {
        let fm = FileManager.default
        if !fm.fileExists(atPath: url.path) {
            try fm.createDirectory(at: url, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        }
        try? fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: url.path)
    }

    private func partialBytesOnDisk() -> Int64 {
        let fm = FileManager.default
        var sum: Int64 = 0
        for spec in files {
            let finalURL = storageDirectory.appendingPathComponent(spec.localPath)
            let partURL = finalURL.appendingPathExtension("part")
            if let attrs = try? fm.attributesOfItem(atPath: finalURL.path), let sz = attrs[.size] as? NSNumber {
                sum += min(sz.int64Value, spec.bytes)
            } else if let attrs = try? fm.attributesOfItem(atPath: partURL.path), let sz = attrs[.size] as? NSNumber {
                sum += min(sz.int64Value, spec.bytes)
            }
        }
        return sum
    }

    private func availableDiskBytes() -> Int64 {
        let probe = storageDirectory.deletingLastPathComponent()
        if let values = try? probe.resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey]),
           let cap = values.volumeAvailableCapacityForImportantUsage {
            return cap
        }
        return 0
    }

    private func findLocalCache() -> [String: URL]? {
        var roots: [URL] = cacheRootsOverride ?? []
        if cacheRootsOverride == nil {
            if let envRoot = ProcessInfo.processInfo.environment["VERA_SPEAKER_LOCAL_CACHE"],
               !envRoot.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                roots.append(URL(fileURLWithPath: envRoot, isDirectory: true))
            }
            let home = FileManager.default.homeDirectoryForCurrentUser
            roots.append(home.appendingPathComponent(".cache/huggingface/hub", isDirectory: true))
            if !isIsolatedStorage {
                roots.append(home.appendingPathComponent("Library/Application Support/ZSJH/Models/SpeakerModels-v1", isDirectory: true))
            }
        }
        let fm = FileManager.default
        for root in roots where fm.fileExists(atPath: root.path) {
            var resolved: [String: URL] = [:]
            for spec in files {
                let candidates: [URL] = [
                    root.appendingPathComponent(spec.localPath),
                    root.appendingPathComponent(spec.repoID.components(separatedBy: "/").last ?? "").appendingPathComponent(spec.remotePath),
                    root.appendingPathComponent("models--" + spec.repoID.replacingOccurrences(of: "/", with: "--"))
                        .appendingPathComponent("snapshots").appendingPathComponent(spec.revision)
                        .appendingPathComponent(spec.remotePath),
                ]
                for cand in candidates {
                    if let attrs = try? fm.attributesOfItem(atPath: cand.path),
                       let sz = attrs[.size] as? NSNumber, sz.int64Value == spec.bytes {
                        resolved[spec.localPath] = cand
                        break
                    }
                }
            }
            if resolved.count == files.count { return resolved }
        }
        return nil
    }
}
