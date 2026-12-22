#if canImport(AudioCore)
import AudioCore
#endif
import CryptoKit
import Darwin
import Foundation
import LocalAuthentication
import Security

/// Production on-device Speaker Vault + Diarization/Voiceprint Coordinator.
/// - Owns encrypted 256-dim voiceprint templates via SpeakerVault (AES-GCM + dedicated file Keychain).
/// - In standard user workspaces, the dedicated file keychain's unlock secret is stored in macOS
///   login.keychain-db (non-synchronizable, interactionNotAllowed) so no plaintext secret sits on disk.
/// - In isolated custom state directories (VERA_WORKBENCH_STATE_DIR), uses an isolated workspace secret
///   so QA/test runs never touch the user's real macOS login keychain.
/// - Runs SpeakerWorker subprocesses for live diarization, offline track analysis, and enrollment cuts.
/// - Never transmits raw PCM or template vectors over HTTP to Python or WebKit.
actor SpeakerLocalCoordinator {
    private static let vaultKeychainService = "com.zsjh.workbench.speaker-vault.v1"
    private static let unlockKeychainService = "com.zsjh.workbench.speaker-vault-unlock.v1"
    private static let vaultKeychainFile = "vera-speaker-vault.keychain-db"
    private static let isolatedUnlockFile = ".isolated-vault-pass"

    private let vaultRoot: URL
    private let outputRoot: URL
    private let port: Int
    private let agentToken: String
    private let localSpeakerToken: String
    private let useLoginKeychainUnlock: Bool
    private let onMeetingUpdated: @Sendable (String) -> Void
    private let session: URLSession

    private var rootIdentity: SpeakerFileIdentity?
    private var boundScope: SpeakerVaultScope?
    private var wakeContinuation: CheckedContinuation<Void, Never>?
    private var wakePending = false
    private var sampleAttempts: [String: Int] = [:]
    private var removalAttempts: [String: Int] = [:]

    private enum CoordinatorHTTPFailure: Error {
        case conflictOrNotFound
        case unavailable
    }

    private final class LiveTrackWorker {
        let source: AudioSourceKind
        let process: Process
        let stdinHandle: FileHandle
        let socketDir: URL
        let socketPath: String
        var embeddingsByGroup: [String: [[Float]]] = [:]

        init(source: AudioSourceKind, process: Process, stdinHandle: FileHandle, socketDir: URL, socketPath: String) {
            self.source = source
            self.process = process
            self.stdinHandle = stdinHandle
            self.socketDir = socketDir
            self.socketPath = socketPath
        }
    }

    private var liveMeetingID: String?
    private var liveEpoch: String?
    private var liveWorkers: [AudioSourceKind: LiveTrackWorker] = [:]
    private var liveTemplatesCache: [String: [[Float]]] = [:]
    private var liveSuggestionsAllowed = false

    private static func canonicalRealPath(_ url: URL) -> URL {
        if let resolved = Darwin.realpath(url.path, nil) {
            defer { free(resolved) }
            return URL(fileURLWithPath: String(cString: resolved), isDirectory: url.hasDirectoryPath)
        }
        let parent = url.deletingLastPathComponent()
        if parent.path != url.path {
            let canonicalParent = canonicalRealPath(parent)
            return canonicalParent.appendingPathComponent(url.lastPathComponent, isDirectory: url.hasDirectoryPath)
        }
        return url
    }

    init(
        vaultRoot: URL,
        outputRoot: URL,
        port: Int,
        agentToken: String,
        localSpeakerToken: String,
        useLoginKeychainUnlock: Bool,
        onMeetingUpdated: @escaping @Sendable (String) -> Void
    ) {
        self.vaultRoot = Self.canonicalRealPath(vaultRoot)
        self.outputRoot = outputRoot
        self.port = port
        self.agentToken = agentToken
        self.localSpeakerToken = localSpeakerToken
        self.useLoginKeychainUnlock = useLoginKeychainUnlock
        self.onMeetingUpdated = onMeetingUpdated
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 15
        cfg.timeoutIntervalForResource = 30
        cfg.httpShouldSetCookies = false
        self.session = URLSession(configuration: cfg)
    }

    // MARK: - Keychain & Vault Scope

    private static func deterministicUUID(_ parts: [String]) -> UUID {
        let input = parts.map { "\($0.utf8.count):\($0)" }.joined()
        let bytes = Array(SHA256.hash(data: Data(input.utf8)).prefix(16))
        return UUID(uuid: (
            bytes[0], bytes[1], bytes[2], bytes[3], bytes[4], bytes[5], bytes[6], bytes[7],
            bytes[8], bytes[9], bytes[10], bytes[11], bytes[12], bytes[13], bytes[14], bytes[15]
        ))
    }

    private static func opaqueUUID(_ hex32: String) throws -> UUID {
        guard hex32.count == 32 else { throw SpeakerVaultError.corrupt }
        let chars = Array(hex32)
        let formatted = "\(String(chars[0..<8]))-\(String(chars[8..<12]))-\(String(chars[12..<16]))-\(String(chars[16..<20]))-\(String(chars[20..<32]))"
        guard let uuid = UUID(uuidString: formatted) else { throw SpeakerVaultError.corrupt }
        return uuid
    }

    private func vaultScope(project: String, owner: String) throws -> SpeakerVaultScope {
        let result = SpeakerVaultScope(
            project: Self.deterministicUUID(["vera-local-project", project]),
            owner: Self.deterministicUUID(["vera-local-owner", owner]),
            domain: Self.deterministicUUID(["vera-local-vault-v1", vaultRoot.path, project, owner])
        )
        if let boundScope, boundScope != result { throw SpeakerVaultError.unauthorized }
        boundScope = result
        return result
    }

    private func validateRoot(create: Bool) throws {
        if create, mkdir(vaultRoot.path, 0o700) != 0, errno != EEXIST {
            throw SpeakerVaultError.unavailable
        }
        let fd = open(vaultRoot.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else { throw SpeakerVaultError.unavailable }
        defer { close(fd) }
        var st = stat()
        guard fstat(fd, &st) == 0, st.st_uid == geteuid(),
              st.st_mode & S_IFMT == S_IFDIR, st.st_mode & 0o077 == 0 else {
            throw SpeakerVaultError.unsafeDirectory
        }
        let actual = SpeakerFileIdentity(st)
        if let rootIdentity, rootIdentity != actual { throw SpeakerVaultError.unsafeDirectory }
        rootIdentity = actual
    }

    private func excludeFromBackup(_ url: URL) throws {
        var mutable = url
        var vals = URLResourceValues()
        vals.isExcludedFromBackup = true
        try mutable.setResourceValues(vals)
    }

    private func loginKeychainUnlockSecret(account: String, create: Bool) throws -> [UInt8] {
        let ctx = LAContext()
        ctx.interactionNotAllowed = true
        if create {
            let randomHex = SymmetricKey(size: .bits256).withUnsafeBytes {
                $0.map { String(format: "%02x", $0) }.joined()
            }
            let raw = Data(randomHex.utf8)
            var query: [CFString: Any] = [
                kSecClass: kSecClassGenericPassword,
                kSecAttrService: Self.unlockKeychainService,
                kSecAttrAccount: account,
                kSecAttrSynchronizable: false,
                kSecUseAuthenticationContext: ctx,
                kSecValueData: raw,
            ]
            // Explicitly target the user's login keychain without modifying default search order.
            var defaultKC: SecKeychain?
            if SecKeychainCopyDefault(&defaultKC) == errSecSuccess, let defaultKC {
                query[kSecUseKeychain] = defaultKC
            }
            var status = SecItemAdd(query as CFDictionary, nil)
            if status == errSecDuplicateItem {
                // Safe self-heal: caller verified neither .domain nor vera-speaker-vault.keychain-db exists on disk.
                var delQuery: [CFString: Any] = [
                    kSecClass: kSecClassGenericPassword,
                    kSecAttrService: Self.unlockKeychainService,
                    kSecAttrAccount: account,
                    kSecAttrSynchronizable: false,
                    kSecUseAuthenticationContext: ctx,
                ]
                if let defaultKC {
                    delQuery[kSecMatchSearchList] = [defaultKC]
                }
                SecItemDelete(delQuery as CFDictionary)
                status = SecItemAdd(query as CFDictionary, nil)
            }
            guard status == errSecSuccess else { throw SpeakerVaultError.unavailable }
            return Array(raw)
        } else {
            var query: [CFString: Any] = [
                kSecClass: kSecClassGenericPassword,
                kSecAttrService: Self.unlockKeychainService,
                kSecAttrAccount: account,
                kSecAttrSynchronizable: false,
                kSecUseAuthenticationContext: ctx,
                kSecReturnData: true,
                kSecMatchLimit: kSecMatchLimitOne,
            ]
            var defaultKC: SecKeychain?
            if SecKeychainCopyDefault(&defaultKC) == errSecSuccess, let defaultKC {
                query[kSecMatchSearchList] = [defaultKC]
            }
            var result: CFTypeRef?
            guard SecItemCopyMatching(query as CFDictionary, &result) == errSecSuccess,
                  let data = result as? Data, data.count == 64 else {
                throw SpeakerVaultError.unavailable
            }
            return Array(data)
        }
    }

    private func isolatedUnlockSecret(create: Bool) throws -> [UInt8] {
        let passURL = vaultRoot.appendingPathComponent(Self.isolatedUnlockFile)
        if create {
            var existing = stat()
            guard lstat(passURL.path, &existing) != 0, errno == ENOENT else {
                throw SpeakerVaultError.conflict
            }
            let randomHex = SymmetricKey(size: .bits256).withUnsafeBytes {
                $0.map { String(format: "%02x", $0) }.joined()
            }
            let raw = Data(randomHex.utf8)
            let fd = open(passURL.path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
            guard fd >= 0 else { throw SpeakerVaultError.conflict }
            defer { close(fd) }
            try FileHandle(fileDescriptor: fd, closeOnDealloc: false).write(contentsOf: raw)
            guard fsync(fd) == 0 else { throw SpeakerVaultError.unavailable }
            try excludeFromBackup(passURL)
            return Array(raw)
        }
        let fd = open(passURL.path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        guard fd >= 0 else { throw SpeakerVaultError.unavailable }
        defer { close(fd) }
        var st = stat()
        guard fstat(fd, &st) == 0, st.st_uid == geteuid(), st.st_mode & S_IFMT == S_IFREG,
              st.st_nlink == 1, st.st_mode & 0o777 == 0o600, st.st_size == 64,
              let data = try FileHandle(fileDescriptor: fd, closeOnDealloc: false).read(upToCount: 65),
              data.count == 64 else {
            throw SpeakerVaultError.unavailable
        }
        return Array(data)
    }

    private func vaultKeys(scope: SpeakerVaultScope, create: Bool) throws -> FileKeychainSpeakerKeys {
        try validateRoot(create: create)
        let kcURL = Self.canonicalRealPath(vaultRoot.appendingPathComponent(Self.vaultKeychainFile))
        let account = scope.domain.uuidString
        let passBytes: [UInt8]
        if create {
            var existing = stat()
            guard lstat(kcURL.path, &existing) != 0, errno == ENOENT else {
                throw SpeakerVaultError.conflict
            }
            if useLoginKeychainUnlock {
                passBytes = try loginKeychainUnlockSecret(account: account, create: true)
            } else {
                passBytes = try isolatedUnlockSecret(create: true)
            }
            var created: SecKeychain?
            let status = SecKeychainCreate(kcURL.path, UInt32(passBytes.count), passBytes, false, nil, &created)
            guard status == errSecSuccess, created != nil else { throw SpeakerVaultError.unavailable }
            guard chmod(kcURL.path, 0o600) == 0 else { throw SpeakerVaultError.unsafeDirectory }
            try excludeFromBackup(kcURL)
        } else {
            if useLoginKeychainUnlock {
                passBytes = try loginKeychainUnlockSecret(account: account, create: false)
            } else {
                passBytes = try isolatedUnlockSecret(create: false)
            }
            var info = stat()
            guard lstat(kcURL.path, &info) == 0, info.st_uid == geteuid(),
                  info.st_mode & S_IFMT == S_IFREG, info.st_nlink == 1,
                  info.st_mode & 0o077 == 0 else {
                throw SpeakerVaultError.unavailable
            }
        }
        let target = try SpeakerKeychainTarget(path: kcURL.path)
        return FileKeychainSpeakerKeys(target: target, service: Self.vaultKeychainService) { keychain in
            let unlockStatus = SecKeychainUnlock(keychain, UInt32(passBytes.count), passBytes, true)
            guard unlockStatus == errSecSuccess else { throw SpeakerVaultError.unavailable }
        }
    }

    private func prepareVaultScope(_ scope: SpeakerVaultScope) throws -> FileKeychainSpeakerKeys {
        try validateRoot(create: true)
        let leaf = [scope.owner, scope.project, scope.domain].map(\.uuidString).joined(separator: ".")
        let leafURL = vaultRoot.appendingPathComponent(leaf, isDirectory: true)
        let domainReceiptURL = leafURL.appendingPathComponent(".domain")
        var info = stat()
        let noDomain = lstat(domainReceiptURL.path, &info) != 0 && errno == ENOENT
        if noDomain {
            // Roll back any empty half-created directory left behind by a prior aborted initialization.
            var leafStat = stat()
            if lstat(leafURL.path, &leafStat) == 0,
               let contents = try? FileManager.default.contentsOfDirectory(atPath: leafURL.path),
               contents.isEmpty {
                try? FileManager.default.removeItem(at: leafURL)
            }
            let kcURL = Self.canonicalRealPath(vaultRoot.appendingPathComponent(Self.vaultKeychainFile))
            let kcExistedBefore = lstat(kcURL.path, &leafStat) == 0
            do {
                let createdKeys = try vaultKeys(scope: scope, create: !kcExistedBefore)
                _ = try SpeakerVault(parent: vaultRoot, scope: scope, mode: .create, keys: createdKeys,
                                     ownerSessionActive: { !Task.isCancelled }) { _, _ in false }
                guard chmod(kcURL.path, 0o600) == 0 else { throw SpeakerVaultError.unsafeDirectory }
                try excludeFromBackup(kcURL)
                return try vaultKeys(scope: scope, create: false)
            } catch {
                // Clean up half-created empty domain directory so retries never wedge on mode: .use.
                if lstat(domainReceiptURL.path, &info) != 0 {
                    if let contents = try? FileManager.default.contentsOfDirectory(atPath: leafURL.path), contents.isEmpty {
                        try? FileManager.default.removeItem(at: leafURL)
                    }
                    if !kcExistedBefore {
                        try? FileManager.default.removeItem(at: kcURL)
                        if !useLoginKeychainUnlock {
                            try? FileManager.default.removeItem(at: vaultRoot.appendingPathComponent(Self.isolatedUnlockFile))
                        }
                    }
                }
                throw error
            }
        }
        let keys = try vaultKeys(scope: scope, create: false)
        _ = try SpeakerVault(parent: vaultRoot, scope: scope, mode: .use, keys: keys,
                             ownerSessionActive: { !Task.isCancelled }) { _, _ in false }
        return keys
    }

    // MARK: - Helper Binary & Safe Path Resolution

    private func resolveSpeakerWorkerURL() -> URL? {
        let fm = FileManager.default
        if let bundle = Bundle.main.bundleURL as URL? {
            let helper = bundle.appendingPathComponent("Contents/Helpers/SpeakerWorker")
            if fm.isExecutableFile(atPath: helper.path) { return helper }
        }
        if let exec = Bundle.main.executableURL {
            let sibling = exec.deletingLastPathComponent().appendingPathComponent("SpeakerWorker")
            if fm.isExecutableFile(atPath: sibling.path) { return sibling }
        }
        return nil
    }

    private func safeMeetingAudioURL(outputRootPath: String? = nil, relativePath: String) throws -> URL {
        guard !relativePath.isEmpty, !relativePath.hasPrefix("/"),
              !relativePath.contains(".."), !relativePath.utf8.contains(0) else {
            throw SpeakerVaultError.unsafeDirectory
        }
        let baseRoot: URL
        if let customPath = outputRootPath?.trimmingCharacters(in: .whitespacesAndNewlines), !customPath.isEmpty {
            guard customPath.hasPrefix("/"), !customPath.contains(".."), !customPath.utf8.contains(0) else {
                throw SpeakerVaultError.unsafeDirectory
            }
            let rawRoot = URL(fileURLWithPath: customPath, isDirectory: true).resolvingSymlinksInPath().standardizedFileURL
            var rootStat = stat()
            guard lstat(rawRoot.path, &rootStat) == 0,
                  rootStat.st_mode & S_IFMT == S_IFDIR,
                  rootStat.st_uid == geteuid() else {
                throw SpeakerVaultError.unsafeDirectory
            }
            baseRoot = rawRoot
        } else {
            baseRoot = outputRoot.resolvingSymlinksInPath().standardizedFileURL
        }
        let candidate = baseRoot.appendingPathComponent(relativePath).standardizedFileURL
        let resolved = candidate.resolvingSymlinksInPath().standardizedFileURL
        guard resolved.path.hasPrefix(baseRoot.path + "/") else {
            throw SpeakerVaultError.unsafeDirectory
        }
        var st = stat()
        guard lstat(resolved.path, &st) == 0, st.st_mode & S_IFMT == S_IFREG, st.st_uid == geteuid() else {
            throw SpeakerVaultError.unavailable
        }
        return resolved
    }

    // MARK: - Internal HTTP Client

    private func apiJSON(_ path: String, method: String = "GET", body: [String: Any]? = nil) async throws -> [String: Any] {
        guard let url = URL(string: "http://127.0.0.1:\(port)\(path)") else {
            throw CoordinatorHTTPFailure.unavailable
        }
        var req = URLRequest(url: url)
        req.httpMethod = method
        req.setValue("Bearer " + agentToken, forHTTPHeaderField: "Authorization")
        req.setValue(localSpeakerToken, forHTTPHeaderField: "X-Vera-Speaker-Local-Token")
        if let body {
            req.httpMethod = method == "GET" ? "POST" : method
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.httpBody = try JSONSerialization.data(withJSONObject: body)
        }
        let (data, resp) = try await session.data(for: req)
        guard let http = resp as? HTTPURLResponse else {
            throw CoordinatorHTTPFailure.unavailable
        }
        if http.statusCode == 404 || http.statusCode == 409 {
            throw CoordinatorHTTPFailure.conflictOrNotFound
        }
        guard (200...299).contains(http.statusCode),
              let json = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw CoordinatorHTTPFailure.unavailable
        }
        return json
    }

    // MARK: - Vault Template Read/Write/Erase

    private func storeEmbedding(_ vector: [Float], projectID: String, ownerID: String, profileID: String, sampleID: String, version: UInt64, modelGeneration: UUID) throws {
        let scope = try vaultScope(project: projectID, owner: ownerID)
        let keys = try prepareVaultScope(scope)
        let ref = SpeakerSampleVersion(
            scope: scope,
            profile: try Self.opaqueUUID(profileID),
            source: try Self.opaqueUUID(sampleID),
            modelGeneration: modelGeneration,
            version: version
        )
        let vault = try SpeakerVault(parent: vaultRoot, scope: scope, mode: .use, keys: keys,
                                     ownerSessionActive: { !Task.isCancelled }) { candidate, op in
            candidate == ref && op == .stage
        }
        try vault.recordClaimIntent(ref)
        if try !vault.hasPublishedStage(ref) {
            let bytes = vector.withUnsafeBytes { Data($0) }
            try vault.stage(bytes, as: ref)
        }
        try vault.verifyPublishedStage(ref)
    }

    private func eraseEmbedding(projectID: String, ownerID: String, profileID: String, sampleID: String, version: UInt64, modelGeneration: UUID) throws -> String {
        let scope = try vaultScope(project: projectID, owner: ownerID)
        let leaf = [scope.owner, scope.project, scope.domain].map(\.uuidString).joined(separator: ".")
        var st = stat()
        if lstat(vaultRoot.appendingPathComponent(leaf).path, &st) != 0 && errno == ENOENT {
            return "unallocated"
        }
        try validateRoot(create: false)
        let ref = SpeakerSampleVersion(
            scope: scope,
            profile: try Self.opaqueUUID(profileID),
            source: try Self.opaqueUUID(sampleID),
            modelGeneration: modelGeneration,
            version: version
        )
        let vault = try SpeakerVault(parent: vaultRoot, scope: scope, mode: .cleanup,
                                     ownerSessionActive: { !Task.isCancelled }) { candidate, op in
            candidate == ref && op == .erase
        }
        let erasure = try vault.erase(ref, attestUnallocated: true)
        return erasure == .removed ? "removed" : "unallocated"
    }

    private func loadActiveTemplates(projectID: String, ownerID: String, activeSamples: [[String: Any]]) -> [String: [[Float]]] {
        guard !activeSamples.isEmpty else { return [:] }
        guard let scope = try? vaultScope(project: projectID, owner: ownerID),
              let keys = try? vaultKeys(scope: scope, create: false) else { return [:] }
        var refs: [(profileID: String, ref: SpeakerSampleVersion)] = []
        for row in activeSamples {
            guard let pid = row["profile_id"] as? String,
                  let sid = row["sample_id"] as? String,
                  let ver = (row["physical_version"] as? NSNumber)?.uint64Value, ver > 0,
                  let genStr = row["model_generation"] as? String,
                  let gen = UUID(uuidString: genStr),
                  let pUUID = try? Self.opaqueUUID(pid),
                  let sUUID = try? Self.opaqueUUID(sid) else { continue }
            refs.append((pid, SpeakerSampleVersion(scope: scope, profile: pUUID, source: sUUID, modelGeneration: gen, version: ver)))
        }
        let allowedRefs = refs.map(\.ref)
        guard !allowedRefs.isEmpty,
              let vault = try? SpeakerVault(parent: vaultRoot, scope: scope, mode: .use, keys: keys,
                                            ownerSessionActive: { !Task.isCancelled },
                                            mayUse: { ref, op in op == .read && allowedRefs.contains(ref) }) else {
            return [:]
        }
        var result: [String: [[Float]]] = [:]
        for entry in refs {
            guard let data = try? vault.read(entry.ref),
                  data.count == 256 * MemoryLayout<Float>.size else { continue }
            let vec = data.withUnsafeBytes { raw in
                (0..<256).map { raw.loadUnaligned(fromByteOffset: $0 * MemoryLayout<Float>.size, as: Float.self) }
            }
            if vec.allSatisfy({ $0.isFinite }) {
                result[entry.profileID, default: []].append(vec)
            }
        }
        return result
    }

    // MARK: - Subprocess Invocation (Offline Embed & Analyze)

    private func runWorkerSync(payload: [String: Any], timeoutSeconds: Double = 300) async throws -> [String: Any] {
        guard let workerURL = resolveSpeakerWorkerURL() else {
            throw SpeakerVaultError.unavailable
        }
        let inputBytes = try JSONSerialization.data(withJSONObject: payload)
        return try await withCheckedThrowingContinuation { continuation in
            DispatchQueue.global(qos: .utility).async {
                let proc = Process()
                let stdinPipe = Pipe()
                let stdoutPipe = Pipe()
                proc.executableURL = workerURL
                proc.arguments = ["--production-mode"]
                proc.standardInput = stdinPipe
                proc.standardOutput = stdoutPipe
                proc.standardError = FileHandle.nullDevice
                let timer = DispatchSource.makeTimerSource(queue: .global(qos: .utility))
                timer.schedule(deadline: .now() + timeoutSeconds)
                timer.setEventHandler {
                    if proc.isRunning { proc.terminate() }
                }
                timer.resume()
                defer { timer.cancel() }
                do {
                    try proc.run()
                    try stdinPipe.fileHandleForWriting.write(contentsOf: inputBytes)
                    try stdinPipe.fileHandleForWriting.close()
                    let outData = stdoutPipe.fileHandleForReading.readDataToEndOfFile()
                    proc.waitUntilExit()
                    guard proc.terminationStatus == 0,
                          let obj = try JSONSerialization.jsonObject(with: outData) as? [String: Any],
                          obj["ok"] as? Bool == true else {
                        continuation.resume(throwing: SpeakerVaultError.unavailable)
                        return
                    }
                    continuation.resume(returning: obj)
                } catch {
                    if proc.isRunning { proc.terminate() }
                    continuation.resume(throwing: error)
                }
            }
        }
    }

    // MARK: - Background Queue Loop

    func wake() {
        if let cont = wakeContinuation {
            wakeContinuation = nil
            wakePending = false
            cont.resume()
        } else {
            wakePending = true
        }
    }

    private func waitOrSleep() async {
        if wakePending {
            wakePending = false
            return
        }
        await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
            if wakePending {
                wakePending = false
                cont.resume()
                return
            }
            wakeContinuation = cont
            Task { [weak self] in
                try? await Task.sleep(for: .seconds(1.5))
                await self?.wake()
            }
        }
    }

    func serve() async {
        while !Task.isCancelled {
            do {
                try await tick()
            } catch {
                if Task.isCancelled { return }
            }
            await waitOrSleep()
        }
    }

    private func tick() async throws {
        let queue = try await apiJSON("/internal/live/v2/speaker-local/pending")
        guard let projectID = queue["project_id"] as? String,
              let ownerID = queue["owner_id"] as? String else { return }

        // 1. Always process vault removals first (no model or key required).
        if let removals = queue["removals"] as? [[String: Any]] {
            for item in removals {
                guard let sid = item["sample_id"] as? String,
                      let pid = item["profile_id"] as? String,
                      let ver = (item["sample_version"] as? NSNumber)?.uint64Value,
                      let phys = (item["physical_version"] as? NSNumber)?.uint64Value else { continue }
                let remKey = "\(sid):\(ver)"
                if removalAttempts[remKey, default: 0] >= 5 { continue }
                removalAttempts[remKey, default: 0] += 1
                let genStr = item["model_generation"] as? String ?? SpeakerModelManifest.productionEmbeddingGeneration.uuidString
                let gen = UUID(uuidString: genStr) ?? SpeakerModelManifest.productionEmbeddingGeneration
                do {
                    let outcome = try eraseEmbedding(projectID: projectID, ownerID: ownerID, profileID: pid, sampleID: sid, version: phys, modelGeneration: gen)
                    _ = try await apiJSON("/internal/live/v2/speaker-local/samples/\(sid)/receipt", method: "POST", body: [
                        "sample_version": ver,
                        "outcome": outcome,
                    ])
                    removalAttempts.removeValue(forKey: remKey)
                } catch {
                    if Task.isCancelled { return }
                }
            }
        }

        // Remaining tasks require installed verified models.
        guard await SpeakerModelManager.shared.isInstalled() else { return }
        let modelDir = SpeakerModelManager.shared.modelDirectoryURL.path

        // 2. Process enrollments (embed clean audio cut -> AES-GCM seal in SpeakerVault).
        if let enrollments = queue["enrollments"] as? [[String: Any]] {
            for item in enrollments {
                guard let sid = item["sample_id"] as? String,
                      let pid = item["profile_id"] as? String,
                      let ver = (item["sample_version"] as? NSNumber)?.uint64Value,
                      let relPath = item["audio_path"] as? String,
                      let startMS = item["start_ms"] as? Int,
                      let endMS = item["end_ms"] as? Int else { continue }
                let attemptKey = "\(sid):\(ver)"
                if sampleAttempts[attemptKey, default: 0] >= 3 { continue }
                sampleAttempts[attemptKey, default: 0] += 1
                let sampleOutputRoot = item["output_root"] as? String
                do {
                    let audioURL = try safeMeetingAudioURL(outputRootPath: sampleOutputRoot, relativePath: relPath)
                    let workerOut = try await runWorkerSync(payload: [
                        "mode": "embed_cut",
                        "model_dir": modelDir,
                        "audio_path": audioURL.path,
                        "start_ms": startMS,
                        "end_ms": endMS,
                    ], timeoutSeconds: 60)
                    guard let rawNums = workerOut["embedding"] as? [NSNumber], rawNums.count == 256,
                          let genStr = workerOut["model_generation"] as? String,
                          let gen = UUID(uuidString: genStr) else {
                        throw SpeakerVaultError.corrupt
                    }
                    let vector = rawNums.map(\.floatValue)
                    let voicedMS = workerOut["voiced_ms"] as? Int ?? 0
                    do {
                        try storeEmbedding(vector, projectID: projectID, ownerID: ownerID, profileID: pid, sampleID: sid, version: ver, modelGeneration: gen)
                    } catch {
                        if sampleAttempts[attemptKey, default: 0] >= 3 {
                            _ = try? await apiJSON("/internal/live/v2/speaker-local/samples/\(sid)/receipt", method: "POST", body: [
                                "sample_version": ver,
                                "outcome": "failed",
                                "error": "本机加密声纹库写入未完成，请重试或检查本机钥匙串与目录权限。",
                            ])
                        }
                        continue
                    }
                    do {
                        _ = try await apiJSON("/internal/live/v2/speaker-local/samples/\(sid)/receipt", method: "POST", body: [
                            "sample_version": ver,
                            "outcome": "active",
                            "model_generation": gen.uuidString,
                            "voiced_ms": voicedMS,
                        ])
                        sampleAttempts.removeValue(forKey: attemptKey)
                    } catch CoordinatorHTTPFailure.conflictOrNotFound {
                        // Sample was concurrently deleted/forgotten/revoked while extracting; erase local ciphertext immediately.
                        _ = try? eraseEmbedding(projectID: projectID, ownerID: ownerID, profileID: pid, sampleID: sid, version: ver, modelGeneration: gen)
                        sampleAttempts.removeValue(forKey: attemptKey)
                    }
                } catch {
                    if sampleAttempts[attemptKey, default: 0] >= 3 {
                        _ = try? await apiJSON("/internal/live/v2/speaker-local/samples/\(sid)/receipt", method: "POST", body: [
                            "sample_version": ver,
                            "outcome": "failed",
                            "error": "本机声纹提取未通过，请确认所选片段清晰且包含足够语音（≥2秒）后重试。",
                        ])
                    }
                }
            }
        }

        // 3. Process offline meeting analysis jobs (ended meetings & imported audio files).
        if let analyses = queue["analyses"] as? [[String: Any]], let first = analyses.first,
           let jobID = first["job_id"] as? String, let meetingID = first["meeting_id"] as? String {
            try await runOfflineAnalysis(jobID: jobID, meetingID: meetingID, projectID: projectID, ownerID: ownerID, modelDir: modelDir)
        }
    }

    private func runOfflineAnalysis(jobID: String, meetingID: String, projectID: String, ownerID: String, modelDir: String) async throws {
        let claim = try await apiJSON("/internal/live/v2/speaker-local/analyze/\(jobID)/claim", method: "POST", body: [:])
        guard let tracks = claim["tracks"] as? [[String: Any]] else {
            _ = try? await apiJSON("/internal/live/v2/speaker-local/analyze/\(jobID)/complete", method: "POST", body: [
                "ok": false, "error": "本场没有可供本机分析的已保存音频轨。",
            ])
            return
        }
        let activeSamples = claim["active_samples"] as? [[String: Any]] ?? []
        let matchEnabled = claim["match_enabled"] as? Bool ?? true
        let rejectedByGroup = claim["rejected_by_group"] as? [String: [String]] ?? [:]
        let templates = matchEnabled ? loadActiveTemplates(projectID: projectID, ownerID: ownerID, activeSamples: activeSamples) : [:]

        var allSegmentResults: [[String: Any]] = []
        var embeddingsByGroup: [String: [[Float]]] = [:]
        var nextGroupOffset = 0

        do {
            for track in tracks {
                guard let relPath = track["audio_path"] as? String,
                      let source = track["source"] as? String,
                      let segs = track["segments"] as? [[String: Any]], !segs.isEmpty else { continue }
                let trackRoot = track["output_root"] as? String
                let audioURL = try safeMeetingAudioURL(outputRootPath: trackRoot, relativePath: relPath)
                let workerOut = try await runWorkerSync(payload: [
                    "mode": "analyze_file",
                    "model_dir": modelDir,
                    "audio_path": audioURL.path,
                    "segments": segs,
                    "cluster_threshold": 0.68,
                ], timeoutSeconds: 300)
                guard let outSegs = workerOut["segments"] as? [[String: Any]] else { continue }
                var localGroupMap: [String: String] = [:]
                for row in outSegs {
                    guard let segID = row["segment_id"] as? String,
                          let quality = row["quality"] as? String else { continue }
                    let voicedMS = row["voiced_ms"] as? Int ?? 0
                    var globalGroup: String? = nil
                    if let rawGroup = row["group"] as? String, !rawGroup.isEmpty {
                        if let mapped = localGroupMap[rawGroup] {
                            globalGroup = mapped
                        } else {
                            nextGroupOffset += 1
                            let assigned = "g\(nextGroupOffset)"
                            localGroupMap[rawGroup] = assigned
                            globalGroup = assigned
                        }
                    }
                    if let gid = globalGroup, let nums = row["embedding"] as? [NSNumber], nums.count == 256 {
                        embeddingsByGroup[gid, default: []].append(nums.map(\.floatValue))
                    }
                    var item: [String: Any] = [
                        "segment_id": segID,
                        "source": source,
                        "quality": quality,
                        "voiced_ms": voicedMS,
                    ]
                    if let gid = globalGroup { item["group"] = gid }
                    allSegmentResults.append(item)
                }
            }

            // Score each speaker group locally against enrolled encrypted SpeakerVault templates.
            var groupSuggestions: [String: [String: Any]] = [:]
            if !templates.isEmpty {
                for (gid, vecs) in embeddingsByGroup {
                    let rejected = Set(rejectedByGroup[gid] ?? [])
                    if let match = SpeakerMatcher.matchLocalEmbedding(queries: vecs, templatesByProfile: templates, rejectedProfileIDs: rejected) {
                        groupSuggestions[gid] = [
                            "profile_id": match.profileID,
                            "confidence_band": match.confidenceBand,
                        ]
                    }
                }
            }

            _ = try await apiJSON("/internal/live/v2/speaker-local/analyze/\(jobID)/complete", method: "POST", body: [
                "ok": true,
                "segments": allSegmentResults,
                "group_suggestions": groupSuggestions,
            ])
            onMeetingUpdated(meetingID)
        } catch {
            _ = try? await apiJSON("/internal/live/v2/speaker-local/analyze/\(jobID)/complete", method: "POST", body: [
                "ok": false,
                "error": "本机发言人分析未能完成，请检查模型文件与录音完整性后重试。",
            ])
            onMeetingUpdated(meetingID)
        }
    }

    // MARK: - Live Meeting Diarization & Suggestions

    func startLiveSession(meetingID: String, epoch: String, sources: [AudioSourceKind], helperPID: Int32) async -> [SpeakerLiveTrackTarget] {
        stopLiveSession()
        guard await SpeakerModelManager.shared.isInstalled(),
              let workerURL = resolveSpeakerWorkerURL() else { return [] }
        // Query backend whether this meeting has local speaker processing enabled.
        guard let config = try? await apiJSON("/internal/live/v2/meetings/\(meetingID)/speaker-local/live-config"),
              config["enabled"] as? Bool == true else { return [] }

        let projectID = config["project_id"] as? String ?? ""
        let ownerID = config["owner_id"] as? String ?? ""
        let matchEnabled = config["match_enabled"] as? Bool ?? true
        let activeSamples = config["active_samples"] as? [[String: Any]] ?? []
        liveSuggestionsAllowed = matchEnabled
        liveTemplatesCache = matchEnabled ? loadActiveTemplates(projectID: projectID, ownerID: ownerID, activeSamples: activeSamples) : [:]
        liveMeetingID = meetingID
        liveEpoch = epoch

        let modelDir = SpeakerModelManager.shared.modelDirectoryURL.path
        var targets: [SpeakerLiveTrackTarget] = []

        for source in sources where source == .microphone || source == .system {
            var tmpl = Array("/private/tmp/vera-spk-live-XXXXXX".utf8CString)
            guard mkdtemp(&tmpl) != nil else { continue }
            let sockDir = URL(fileURLWithPath: String(cString: tmpl), isDirectory: true)
            try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: sockDir.path)
            let sockPath = sockDir.appendingPathComponent("capture.sock").path

            let proc = Process()
            let stdinPipe = Pipe()
            let stdoutPipe = Pipe()
            proc.executableURL = workerURL
            proc.arguments = ["--production-mode", "--live-session"]
            proc.standardInput = stdinPipe
            proc.standardOutput = stdoutPipe
            proc.standardError = FileHandle.nullDevice

            do {
                try proc.run()
                let initObj: [String: Any] = [
                    "mode": "live_session",
                    "model_dir": modelDir,
                    "capture_socket": sockPath,
                    "host_pid": Int32(getpid()),
                    "source_pid": helperPID,
                    "cluster_threshold": 0.68,
                ]
                let initLine = try JSONSerialization.data(withJSONObject: initObj) + Data([10])
                try stdinPipe.fileHandleForWriting.write(contentsOf: initLine)

                // Wait up to 6s for SpeakerWorker ready line off the actor.
                let readyOK: Bool = await withCheckedContinuation { cont in
                    DispatchQueue.global(qos: .utility).async {
                        let fh = stdoutPipe.fileHandleForReading
                        var buf = Data()
                        let deadline = Date().addingTimeInterval(6.0)
                        while Date() < deadline {
                            var pfd = pollfd(fd: fh.fileDescriptor, events: Int16(POLLIN), revents: 0)
                            if poll(&pfd, 1, 100) > 0 {
                                let chunk = fh.availableData
                                if chunk.isEmpty { break }
                                buf.append(chunk)
                                if let nl = buf.firstIndex(of: 10) {
                                    let line = buf.prefix(upTo: nl)
                                    if let obj = try? JSONSerialization.jsonObject(with: line) as? [String: Any],
                                       obj["type"] as? String == "ready" {
                                        cont.resume(returning: true)
                                        return
                                    }
                                    break
                                }
                            }
                        }
                        cont.resume(returning: false)
                    }
                }
                guard readyOK, proc.isRunning else {
                    if proc.isRunning { proc.terminate() }
                    try? FileManager.default.removeItem(at: sockDir)
                    continue
                }

                let worker = LiveTrackWorker(source: source, process: proc, stdinHandle: stdinPipe.fileHandleForWriting, socketDir: sockDir, socketPath: sockPath)
                liveWorkers[source] = worker
                targets.append(SpeakerLiveTrackTarget(source: source, socketPath: sockPath, workerPID: proc.processIdentifier))

                // Spawn reader for live segment results
                let capturedMeeting = meetingID
                let capturedEpoch = epoch
                let capturedSource = source
                DispatchQueue.global(qos: .utility).async { [weak self] in
                    let fh = stdoutPipe.fileHandleForReading
                    var acc = Data()
                    while true {
                        let chunk = fh.availableData
                        if chunk.isEmpty { break }
                        acc.append(chunk)
                        while let nl = acc.firstIndex(of: 10) {
                            let line = Data(acc.prefix(upTo: nl))
                            acc.removeSubrange(...nl)
                            if let obj = try? JSONSerialization.jsonObject(with: line) as? [String: Any],
                               obj["type"] as? String == "segment_result",
                               let res = obj["result"] as? [String: Any] {
                                Task {
                                    await self?.handleLiveSegmentResult(
                                        meetingID: capturedMeeting, epoch: capturedEpoch,
                                        source: capturedSource, result: res
                                    )
                                }
                            }
                        }
                    }
                }
            } catch {
                if proc.isRunning { proc.terminate() }
                try? FileManager.default.removeItem(at: sockDir)
            }
        }
        return targets
    }

    func classifyLiveSegment(meetingID: String, epoch: String, source: AudioSourceKind, segmentID: String, startMS: Int, endMS: Int) {
        guard liveMeetingID == meetingID, liveEpoch == epoch,
              let worker = liveWorkers[source], worker.process.isRunning else { return }
        let cmd: [String: Any] = [
            "cmd": "classify_segment",
            "segment_id": segmentID,
            "start_ms": startMS,
            "end_ms": endMS,
        ]
        if let bytes = try? JSONSerialization.data(withJSONObject: cmd) {
            try? worker.stdinHandle.write(contentsOf: bytes + Data([10]))
        }
    }

    private func handleLiveSegmentResult(meetingID: String, epoch: String, source: AudioSourceKind, result: [String: Any]) async {
        guard liveMeetingID == meetingID, liveEpoch == epoch,
              let segID = result["segment_id"] as? String,
              let quality = result["quality"] as? String else { return }
        let voicedMS = result["voiced_ms"] as? Int ?? 0
        let rawGroup = result["group"] as? String
        // Prefix track when both tracks exist so microphone g1 & system g1 never collide.
        let groupID = rawGroup.map { source == .microphone ? "m_\($0)" : "s_\($0)" }
        var body: [String: Any] = [
            "capture_epoch": epoch,
            "source": source.rawValue,
            "segment_id": segID,
            "quality": quality,
            "voiced_ms": voicedMS,
        ]
        if let groupID {
            body["group"] = groupID
            if let nums = result["embedding"] as? [NSNumber], nums.count == 256,
               let worker = liveWorkers[source] {
                let vec = nums.map(\.floatValue)
                worker.embeddingsByGroup[groupID, default: []].append(vec)
                if worker.embeddingsByGroup[groupID]!.count > 12 {
                    worker.embeddingsByGroup[groupID]!.removeFirst()
                }
                if liveSuggestionsAllowed, !liveTemplatesCache.isEmpty,
                   let match = SpeakerMatcher.matchLocalEmbedding(
                    queries: worker.embeddingsByGroup[groupID]!,
                    templatesByProfile: liveTemplatesCache
                   ) {
                    body["suggested_profile_id"] = match.profileID
                    body["confidence_band"] = match.confidenceBand
                }
            }
        }
        _ = try? await apiJSON("/internal/live/v2/meetings/\(meetingID)/speaker-local/live-segment", method: "POST", body: body)
        onMeetingUpdated(meetingID)
    }

    func stopLiveSession() {
        liveMeetingID = nil
        liveEpoch = nil
        liveTemplatesCache = [:]
        liveSuggestionsAllowed = false
        for (_, worker) in liveWorkers {
            try? worker.stdinHandle.write(contentsOf: Data("{\"cmd\":\"stop\"}\n".utf8))
            try? worker.stdinHandle.close()
            if worker.process.isRunning { worker.process.terminate() }
            try? FileManager.default.removeItem(at: worker.socketDir)
        }
        liveWorkers.removeAll()
    }
}
