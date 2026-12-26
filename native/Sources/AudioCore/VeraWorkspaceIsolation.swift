import Darwin
import Foundation
import Security

public struct VeraResolvedWorkspace: Sendable, Equatable {
    public let stateDirectory: URL
    public let stateDirectoryIsCustom: Bool
    public let outputRoot: URL
    public let outputRootIsCustom: Bool
    public let isUnsignedFallback: Bool

    public init(
        stateDirectory: URL,
        stateDirectoryIsCustom: Bool,
        outputRoot: URL,
        outputRootIsCustom: Bool,
        isUnsignedFallback: Bool
    ) {
        self.stateDirectory = stateDirectory
        self.stateDirectoryIsCustom = stateDirectoryIsCustom
        self.outputRoot = outputRoot
        self.outputRootIsCustom = outputRootIsCustom
        self.isUnsignedFallback = isUnsignedFallback
    }
}

public enum VeraManagedModelCleanupError: LocalizedError, Equatable, Sendable {
    case invalidRootDirectory(detail: String)
    case removeFailed(detail: String)

    public var errorDescription: String? {
        switch self {
        case let .invalidRootDirectory(detail):
            return detail
        case let .removeFailed(detail):
            return detail
        }
    }
}

public enum VeraWorkspaceIsolation {
    /// Returns true iff the running binary carries a non-empty Apple Developer TeamIdentifier.
    /// Ad-hoc (`codesign -s -`) and bare SwiftPM builds have no TeamIdentifier.
    public static func currentProcessHasTeamIdentifier() -> Bool {
        var selfCode: SecCode?
        guard SecCodeCopySelf(SecCSFlags(), &selfCode) == errSecSuccess, let selfCode else {
            return false
        }
        var staticCode: SecStaticCode?
        guard SecCodeCopyStaticCode(selfCode, SecCSFlags(), &staticCode) == errSecSuccess,
              let staticCode else {
            return false
        }
        var cfInfo: CFDictionary?
        guard SecCodeCopySigningInformation(
            staticCode,
            SecCSFlags(rawValue: kSecCSSigningInformation),
            &cfInfo
        ) == errSecSuccess,
              let info = cfInfo as? [String: Any],
              let teamID = info[kSecCodeInfoTeamIdentifier as String] as? String,
              !teamID.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return false
        }
        return true
    }

    public static func resolveExplicitDirectory(
        environment: [String: String],
        keys: [String]
    ) -> URL? {
        for key in keys {
            if let raw = environment[key]?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty {
                let expanded = (raw as NSString).expandingTildeInPath
                if expanded.hasPrefix("/") {
                    return URL(fileURLWithPath: expanded, isDirectory: true).standardizedFileURL
                }
            }
        }
        return nil
    }

    private static func makeExclusiveFallbackRoot(uid: uid_t) -> URL {
        var template = Array("/private/tmp/vera-unsigned-\(uid)-XXXXXX".utf8CString)
        if mkdtemp(&template) != nil {
            let path = String(cString: template)
            _ = Darwin.chmod(path, 0o700)
            return URL(fileURLWithPath: path, isDirectory: true)
        }
        return URL(fileURLWithPath: "/private/tmp/vera-unsigned-\(uid)-\(UUID().uuidString)", isDirectory: true)
    }

    private static func ensureOwnedPrivateDirectory(_ url: URL, uid: uid_t) -> Bool {
        let path = url.path
        var st = stat()
        if Darwin.lstat(path, &st) != 0 {
            if errno != ENOENT { return false }
            if Darwin.mkdir(path, 0o700) != 0 && errno != EEXIST {
                return false
            }
        }
        guard Darwin.lstat(path, &st) == 0,
              (st.st_mode & S_IFMT) == S_IFDIR,
              st.st_uid == uid else {
            return false
        }
        if (st.st_mode & 0o077) != 0 {
            guard Darwin.chmod(path, 0o700) == 0,
                  Darwin.lstat(path, &st) == 0,
                  (st.st_mode & 0o077) == 0 else {
                return false
            }
        }
        return true
    }

    public static func preparePrivateUnsignedRoot(
        uid: uid_t = geteuid(),
        createIfNeeded: Bool = false
    ) -> URL {
        // Do not call .standardizedFileURL on /private/tmp: Foundation strips /private -> /tmp (a symlink).
        let preferred = URL(fileURLWithPath: "/private/tmp/vera-unsigned-\(uid)", isDirectory: true)
        var st = stat()
        if Darwin.lstat(preferred.path, &st) == 0 {
            guard (st.st_mode & S_IFMT) == S_IFDIR, st.st_uid == uid else {
                return createIfNeeded
                    ? makeExclusiveFallbackRoot(uid: uid)
                    : URL(fileURLWithPath: "/private/tmp/vera-unsigned-\(uid)-isolated", isDirectory: true)
            }
            if createIfNeeded && !ensureOwnedPrivateDirectory(preferred, uid: uid) {
                return makeExclusiveFallbackRoot(uid: uid)
            }
            return preferred
        }
        if createIfNeeded && !ensureOwnedPrivateDirectory(preferred, uid: uid) {
            return makeExclusiveFallbackRoot(uid: uid)
        }
        return preferred
    }

    public static func resolveWorkspaceDirectories(
        environment: [String: String] = ProcessInfo.processInfo.environment,
        hasTeamID: Bool = currentProcessHasTeamIdentifier(),
        uid: uid_t = geteuid(),
        homeDirectory: URL = FileManager.default.homeDirectoryForCurrentUser,
        createUnsignedDirectories: Bool = false
    ) -> VeraResolvedWorkspace {
        let explicitState = resolveExplicitDirectory(
            environment: environment,
            keys: ["VERA_WORKBENCH_STATE_DIR", "ZSJH_WORKBENCH_STATE_DIR"]
        )
        let explicitOutput = resolveExplicitDirectory(
            environment: environment,
            keys: ["VERA_WORKBENCH_OUTPUT_ROOT", "ZSJH_WORKBENCH_OUTPUT_ROOT"]
        )

        if hasTeamID {
            let stateDir = explicitState
                ?? homeDirectory.appendingPathComponent("Library/Application Support/ZSJH/Workbench", isDirectory: true)
            let outputDir = explicitOutput
                ?? homeDirectory.appendingPathComponent("Documents/ZSJH/Meetings", isDirectory: true)
            return VeraResolvedWorkspace(
                stateDirectory: stateDir,
                stateDirectoryIsCustom: explicitState != nil,
                outputRoot: outputDir,
                outputRootIsCustom: explicitOutput != nil,
                isUnsignedFallback: false
            )
        }

        let needsFallbackRoot = (explicitState == nil || explicitOutput == nil)
        let fallbackRoot = preparePrivateUnsignedRoot(
            uid: uid,
            createIfNeeded: createUnsignedDirectories && needsFallbackRoot
        )
        let stateDir = explicitState ?? fallbackRoot.appendingPathComponent("Workbench", isDirectory: true)
        let outputDir = explicitOutput ?? fallbackRoot.appendingPathComponent("Meetings", isDirectory: true)
        if createUnsignedDirectories {
            if explicitState == nil { _ = ensureOwnedPrivateDirectory(stateDir, uid: uid) }
            if explicitOutput == nil { _ = ensureOwnedPrivateDirectory(outputDir, uid: uid) }
        }
        return VeraResolvedWorkspace(
            stateDirectory: stateDir,
            stateDirectoryIsCustom: true,
            outputRoot: outputDir,
            outputRootIsCustom: true,
            isUnsignedFallback: needsFallbackRoot
        )
    }

    public static func resolveSpeakerModelsDirectory(
        environment: [String: String] = ProcessInfo.processInfo.environment,
        hasTeamID: Bool = currentProcessHasTeamIdentifier(),
        uid: uid_t = geteuid(),
        appSupportDirectory: URL? = nil,
        homeDirectory: URL = FileManager.default.homeDirectoryForCurrentUser
    ) -> (url: URL, isIsolated: Bool) {
        if let explicit = resolveExplicitDirectory(
            environment: environment,
            keys: ["VERA_SPEAKER_MODELS_DIR"]
        ) {
            return (explicit, true)
        }
        let workspace = resolveWorkspaceDirectories(
            environment: environment,
            hasTeamID: hasTeamID,
            uid: uid,
            homeDirectory: homeDirectory,
            createUnsignedDirectories: false
        )
        if workspace.stateDirectoryIsCustom {
            let url = workspace.stateDirectory
                .appendingPathComponent("Models", isDirectory: true)
                .appendingPathComponent(SpeakerModelManifest.modelID, isDirectory: true)
            return (url, true)
        }
        let appSupport = appSupportDirectory
            ?? FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
            ?? homeDirectory.appendingPathComponent("Library/Application Support", isDirectory: true)
        let url = appSupport
            .appendingPathComponent("ZSJH/Models", isDirectory: true)
            .appendingPathComponent(SpeakerModelManifest.modelID, isDirectory: true)
        return (url, false)
    }

    public static func resolveQwenModelDirectory(
        environment: [String: String] = ProcessInfo.processInfo.environment,
        hasTeamID: Bool = currentProcessHasTeamIdentifier(),
        uid: uid_t = geteuid(),
        appSupportDirectory: URL? = nil,
        homeDirectory: URL = FileManager.default.homeDirectoryForCurrentUser
    ) -> (url: URL, isIsolated: Bool) {
        if let explicit = resolveExplicitDirectory(
            environment: environment,
            keys: ["VERA_QWEN_MODEL_DIR"]
        ) {
            return (explicit, true)
        }
        let workspace = resolveWorkspaceDirectories(
            environment: environment,
            hasTeamID: hasTeamID,
            uid: uid,
            homeDirectory: homeDirectory,
            createUnsignedDirectories: false
        )
        if workspace.stateDirectoryIsCustom {
            let url = workspace.stateDirectory
                .appendingPathComponent("Models", isDirectory: true)
                .appendingPathComponent(QwenModelManifest.modelID, isDirectory: true)
            return (url, true)
        }
        let appSupport = appSupportDirectory
            ?? FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
            ?? homeDirectory.appendingPathComponent("Library/Application Support", isDirectory: true)
        let url = appSupport
            .appendingPathComponent("ZSJH/Models", isDirectory: true)
            .appendingPathComponent(QwenModelManifest.modelID, isDirectory: true)
        return (url, false)
    }

    public static func removeManagedModelArtifacts(
        in storageDirectory: URL,
        managedRelativePaths: Set<String>,
        removableSubdirectoriesDesc: [String] = []
    ) throws {
        let rootPath = storageDirectory.path
        var dirStat = stat()
        if Darwin.lstat(rootPath, &dirStat) != 0 {
            if errno == ENOENT { return }
            throw VeraManagedModelCleanupError.removeFailed(detail: String(cString: strerror(errno)))
        }
        guard (dirStat.st_mode & S_IFMT) == S_IFDIR else {
            throw VeraManagedModelCleanupError.invalidRootDirectory(
                detail: "模型目录不能为符号链接或非目录路径。"
            )
        }

        func verifyRelativeDirectoryAncestors(_ parts: [String]) throws -> Bool {
            var ancestorPath = rootPath
            for idx in 0..<(max(0, parts.count - 1)) {
                ancestorPath = (ancestorPath as NSString).appendingPathComponent(parts[idx])
                var ancStat = stat()
                if Darwin.lstat(ancestorPath, &ancStat) != 0 {
                    if errno == ENOENT {
                        return false
                    }
                    throw VeraManagedModelCleanupError.removeFailed(detail: String(cString: strerror(errno)))
                }
                guard (ancStat.st_mode & S_IFMT) == S_IFDIR else {
                    throw VeraManagedModelCleanupError.invalidRootDirectory(
                        detail: "受管模型子目录包含非目录或符号链接节点，已中止清理。"
                    )
                }
            }
            return true
        }

        for relPath in managedRelativePaths.sorted() {
            guard !relPath.isEmpty,
                  !relPath.hasPrefix("/"),
                  !relPath.split(separator: "/").contains("..") else {
                continue
            }
            let parts = relPath.split(separator: "/").map(String.init)
            guard try verifyRelativeDirectoryAncestors(parts) else { continue }

            let targetPath = (rootPath as NSString).appendingPathComponent(relPath)
            var itemStat = stat()
            if Darwin.lstat(targetPath, &itemStat) != 0 {
                if errno == ENOENT { continue }
                throw VeraManagedModelCleanupError.removeFailed(detail: String(cString: strerror(errno)))
            }
            let kind = itemStat.st_mode & S_IFMT
            if kind == S_IFREG || kind == S_IFLNK {
                if Darwin.unlink(targetPath) != 0 && errno != ENOENT {
                    throw VeraManagedModelCleanupError.removeFailed(detail: String(cString: strerror(errno)))
                }
            }
        }

        for subRel in removableSubdirectoriesDesc {
            guard !subRel.isEmpty,
                  !subRel.hasPrefix("/"),
                  !subRel.split(separator: "/").contains("..") else {
                continue
            }
            let subParts = subRel.split(separator: "/").map(String.init)
            guard try verifyRelativeDirectoryAncestors(subParts) else { continue }
            let subPath = (rootPath as NSString).appendingPathComponent(subRel)
            var subStat = stat()
            if Darwin.lstat(subPath, &subStat) == 0 && (subStat.st_mode & S_IFMT) == S_IFDIR {
                _ = Darwin.rmdir(subPath)
            }
        }

        _ = Darwin.rmdir(rootPath)
    }
}

public enum VeraChildProcessRegistry {
    public static func directChildPIDs(
        parentPID: pid_t = getpid(),
        matchingNames names: Set<String>
    ) -> [pid_t] {
        guard !names.isEmpty else { return [] }
        var mib: [Int32] = [CTL_KERN, KERN_PROC, KERN_PROC_ALL, 0]
        var byteCount: Int = 0
        guard Darwin.sysctl(&mib, 4, nil, &byteCount, nil, 0) == 0, byteCount > 0 else {
            return []
        }
        let stride = MemoryLayout<kinfo_proc>.stride
        let capacity = (byteCount / stride) + 32
        var buffer = Array(repeating: kinfo_proc(), count: capacity)
        var actualBytes = capacity * stride
        guard Darwin.sysctl(&mib, 4, &buffer, &actualBytes, nil, 0) == 0 else {
            return []
        }
        let count = actualBytes / stride
        var matched: [pid_t] = []
        for idx in 0..<count {
            let entry = buffer[idx]
            let pid = entry.kp_proc.p_pid
            guard pid > 1,
                  entry.kp_eproc.e_ppid == parentPID,
                  entry.kp_proc.p_stat != SZOMB else {
                continue
            }
            let comm: String = withUnsafeBytes(of: entry.kp_proc.p_comm) { raw in
                let prefix = raw.prefix { $0 != 0 }
                return String(decoding: prefix, as: UTF8.self)
            }
            if names.contains(comm) {
                matched.append(pid)
            }
        }
        return matched
    }

    public static func terminateDirectManagedChildrenSynchronously(
        parentPID: pid_t = getpid(),
        names: Set<String> = ["SpeakerWorker", "ZSJHQwenASR"],
        graceMilliseconds: Int = 160
    ) {
        let initial = directChildPIDs(parentPID: parentPID, matchingNames: names)
        guard !initial.isEmpty else { return }
        for pid in initial {
            _ = Darwin.kill(pid, SIGTERM)
        }
        let stepMicros: useconds_t = 15_000
        let maxSteps = max(1, graceMilliseconds / 15)
        var remaining = initial
        for _ in 0..<maxSteps {
            for pid in remaining {
                var status: Int32 = 0
                _ = Darwin.waitpid(pid, &status, WNOHANG)
            }
            let alive = Set(directChildPIDs(parentPID: parentPID, matchingNames: names))
            remaining = remaining.filter { alive.contains($0) }
            if remaining.isEmpty { return }
            usleep(stepMicros)
        }
        for pid in remaining {
            _ = Darwin.kill(pid, SIGKILL)
            var status: Int32 = 0
            _ = Darwin.waitpid(pid, &status, WNOHANG)
        }
    }

    private static func isDeadUnixSocket(_ path: String) -> Bool {
        guard var addr = try? SpeakerLiveSocket.makeAddress(path) else { return false }
        let fd = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        defer { Darwin.close(fd) }
        _ = Darwin.fcntl(fd, F_SETFD, FD_CLOEXEC)
        let flags = Darwin.fcntl(fd, F_GETFL, 0)
        if flags >= 0 {
            _ = Darwin.fcntl(fd, F_SETFL, flags | O_NONBLOCK)
        }
        let rc = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        if rc == 0 {
            return false
        }
        return errno == ECONNREFUSED || errno == ENOENT
    }

    public static func cleanupStaleLiveSocketDirectories(
        tmpRoot: String = "/private/tmp",
        uid: uid_t = geteuid()
    ) {
        let fm = FileManager.default
        guard let entries = try? fm.contentsOfDirectory(atPath: tmpRoot) else { return }
        for name in entries where name.hasPrefix("vera-spk-live-") {
            let dirPath = (tmpRoot as NSString).appendingPathComponent(name)
            var st = stat()
            guard Darwin.lstat(dirPath, &st) == 0,
                  (st.st_mode & S_IFMT) == S_IFDIR,
                  st.st_uid == uid else {
                continue
            }
            if Darwin.rmdir(dirPath) == 0 {
                continue
            }
            guard let children = try? fm.contentsOfDirectory(atPath: dirPath) else {
                continue
            }
            var allDeadSockets = true
            var deadSocketPaths: [String] = []
            for child in children {
                let childPath = (dirPath as NSString).appendingPathComponent(child)
                var childStat = stat()
                guard Darwin.lstat(childPath, &childStat) == 0,
                      (childStat.st_mode & S_IFMT) == S_IFSOCK,
                      childStat.st_uid == uid,
                      isDeadUnixSocket(childPath) else {
                    allDeadSockets = false
                    break
                }
                deadSocketPaths.append(childPath)
            }
            if allDeadSockets {
                for sock in deadSocketPaths {
                    _ = Darwin.unlink(sock)
                }
                _ = Darwin.rmdir(dirPath)
            }
        }
    }
}
