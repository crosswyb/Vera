#if canImport(AudioCore)
import AudioCore
#endif
import AVFoundation
import CryptoKit
import Darwin
import Foundation
import LocalAuthentication
import Security

enum VaultLoadStatus: String, Sendable {
    case ready = "ready"
    case vaultMissing = "vault_missing"
    case keyUnavailable = "key_unavailable"
    case sampleUnreadable = "sample_unreadable"
}

struct VaultTemplateInspection: Sendable {
    let templates: [String: [[Float]]]
    let complete: Bool
    let status: VaultLoadStatus
}

/// Serializes file and keychain operations without blocking consent checks or lease renewals.
actor SpeakerTemplateStore {
    private static let legacyVaultKeychainService = "com.zsjh.workbench.speaker-vault.v1"
    private static let legacyUnlockKeychainService = "com.zsjh.workbench.speaker-vault-unlock.v1"
    private static let masterKeychainService = "com.zsjh.workbench.speaker-vault-master.v2"
    private static let legacyVaultKeychainFile = "vera-speaker-vault.keychain-db"
    private static let legacyIsolatedUnlockFile = ".isolated-vault-pass"

    // macOS can update directory xattrs during a read, changing only ctime.
    // Compare the directory identity, access mode and contents separately
    // from the required backup marker. Keep ctime for all regular files.
    private struct DirectoryStatStamp: Equatable {
        let identity: SpeakerFileIdentity
        let owner: uid_t
        let group: gid_t
        let mode: mode_t
        let flags: UInt32
        let links: nlink_t
        let size: off_t
        let mtimeSec: Int
        let mtimeNsec: Int

        init(_ st: stat) {
            identity = SpeakerFileIdentity(st)
            owner = st.st_uid
            group = st.st_gid
            mode = st.st_mode
            flags = st.st_flags
            links = st.st_nlink
            size = st.st_size
            mtimeSec = st.st_mtimespec.tv_sec
            mtimeNsec = st.st_mtimespec.tv_nsec
        }
    }

    private struct FileStatStamp: Equatable {
        let dev: Int32
        let ino: UInt64
        let size: Int64
        let mtimeSec: Int
        let mtimeNsec: Int
        let ctimeSec: Int
        let ctimeNsec: Int

        init(_ st: stat) {
            self.dev = st.st_dev
            self.ino = st.st_ino
            self.size = Int64(st.st_size)
            self.mtimeSec = st.st_mtimespec.tv_sec
            self.mtimeNsec = st.st_mtimespec.tv_nsec
            self.ctimeSec = st.st_ctimespec.tv_sec
            self.ctimeNsec = st.st_ctimespec.tv_nsec
        }
    }

    private struct SampleFileStamp: Equatable {
        let vscName: String
        let vscStamp: FileStatStamp
        let receiptName: String
        let receiptStamp: FileStatStamp
    }

    private struct TemplateCacheSnapshot: Equatable {
        let rootStamp: DirectoryStatStamp
        let leafStamp: DirectoryStatStamp
        let domainReceiptStamp: FileStatStamp
        let isolatedKeyName: String?
        let isolatedKeyStamp: FileStatStamp?
        let sampleStamps: [SampleFileStamp]
    }

    private struct CachedTemplateInspection {
        let projectID: String
        let ownerID: String
        let signature: String
        let leafName: String
        let expiresAt: ContinuousClock.Instant
        let snapshot: TemplateCacheSnapshot
        let inspection: VaultTemplateInspection
    }

    private let vaultRoot: URL
    private let useLoginKeychainUnlock: Bool
    private let templateCacheTTL: Duration
    private let keyProviderOverride: (any SpeakerMasterKeyProvider)?
    private let keychainUnlockCheck: (@Sendable () -> Bool)?
    private var rootIdentity: SpeakerFileIdentity?
    private var boundScope: SpeakerVaultScope?
    private var readBackoffUntil: ContinuousClock.Instant?
    private var lastFailureStatus: VaultLoadStatus?
    private var backoffSamplesSignature: String?
    private var cachedTemplateInspection: CachedTemplateInspection?
    private var templateExpiryTask: Task<Void, Never>?
    private(set) var templateCacheHits: Int = 0
    private(set) var templateCacheMisses: Int = 0

    init(
        root: URL,
        useLoginKeychainUnlock: Bool,
        templateCacheTTL: Duration = .seconds(12),
        keyProviderOverride: (any SpeakerMasterKeyProvider)? = nil,
        keychainUnlockCheck: (@Sendable () -> Bool)? = nil
    ) {
        self.vaultRoot = Self.canonicalRealPath(root)
        self.useLoginKeychainUnlock = useLoginKeychainUnlock
        self.templateCacheTTL = templateCacheTTL
        self.keyProviderOverride = keyProviderOverride
        self.keychainUnlockCheck = keychainUnlockCheck
    }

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

    private static func legacyLoginKeychainUnlockSecret(account: String) throws -> [UInt8] {
        try SpeakerKeychainInteractionGuard.withoutUI {
            var defaultKC: SecKeychain?
            guard SecKeychainCopyDefault(&defaultKC) == errSecSuccess, let defaultKC else {
                throw SpeakerVaultError.unavailable
            }
            var status: SecKeychainStatus = 0
            guard SecKeychainGetStatus(defaultKC, &status) == errSecSuccess,
                  (status & SecKeychainStatus(kSecUnlockStateStatus)) != 0 else {
                throw SpeakerVaultError.unavailable
            }
            let ctx = LAContext()
            ctx.interactionNotAllowed = true
            let query: [CFString: Any] = [
                kSecClass: kSecClassGenericPassword,
                kSecAttrService: Self.legacyUnlockKeychainService,
                kSecAttrAccount: account,
                kSecAttrSynchronizable: false,
                kSecUseAuthenticationContext: ctx,
                kSecMatchSearchList: [defaultKC],
                kSecReturnData: true,
                kSecMatchLimit: kSecMatchLimitOne,
            ]
            var result: CFTypeRef?
            guard SecItemCopyMatching(query as CFDictionary, &result) == errSecSuccess,
                  let data = result as? Data, data.count == 64 else {
                throw SpeakerVaultError.unavailable
            }
            return Array(data)
        }
    }

    private static func deleteLegacyLoginKeychainUnlockSecret(account: String) {
        SpeakerKeychainInteractionGuard.withoutUI {
            var defaultKC: SecKeychain?
            guard SecKeychainCopyDefault(&defaultKC) == errSecSuccess, let defaultKC else { return }
            var status: SecKeychainStatus = 0
            guard SecKeychainGetStatus(defaultKC, &status) == errSecSuccess,
                  (status & SecKeychainStatus(kSecUnlockStateStatus)) != 0 else {
                return
            }
            let ctx = LAContext()
            ctx.interactionNotAllowed = true
            let query: [CFString: Any] = [
                kSecClass: kSecClassGenericPassword,
                kSecAttrService: Self.legacyUnlockKeychainService,
                kSecAttrAccount: account,
                kSecAttrSynchronizable: false,
                kSecUseAuthenticationContext: ctx,
                kSecMatchSearchList: [defaultKC],
            ]
            SecItemDelete(query as CFDictionary)
        }
    }

    private static func legacyIsolatedUnlockSecret(vaultRoot: URL) throws -> [UInt8] {
        let passURL = vaultRoot.appendingPathComponent(Self.legacyIsolatedUnlockFile)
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

    private enum LeafDirectoryState {
        case missing
        case emptyDir
        case interruptedCreate
        case nonEmptyDir
        case invalid
    }

    private static func inspectLeafDirectory(_ url: URL) -> LeafDirectoryState {
        let fd = open(url.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        if fd < 0 {
            return errno == ENOENT ? .missing : .invalid
        }
        var st = stat()
        guard fstat(fd, &st) == 0,
              st.st_uid == geteuid(),
              (st.st_mode & S_IFMT) == S_IFDIR else {
            close(fd)
            return .invalid
        }
        guard let dir = fdopendir(fd) else {
            close(fd)
            return .invalid
        }
        defer { closedir(dir) }
        var sawCreating = false
        while let entry = readdir(dir) {
            let name = withUnsafePointer(to: entry.pointee.d_name) { ptr in
                ptr.withMemoryRebound(to: CChar.self, capacity: Int(MAXNAMLEN) + 1) {
                    String(cString: $0)
                }
            }
            if name == "." || name == ".." { continue }
            if name == ".creating" {
                sawCreating = true
            } else {
                return .nonEmptyDir
            }
        }
        return sawCreating ? .interruptedCreate : .emptyDir
    }

    private final class CreatedKeyFlag: @unchecked Sendable {
        var didCreateNewKey = false
    }

    private struct TrackingSpeakerKeys: SpeakerMasterKeyProvider {
        let base: any SpeakerMasterKeyProvider
        let flag: CreatedKeyFlag

        func create(domain: UUID) throws -> SymmetricKey {
            let key = try base.create(domain: domain)
            flag.didCreateNewKey = true
            return key
        }

        func read(domain: UUID) throws -> SymmetricKey {
            try base.read(domain: domain)
        }

        func readIfPresent(domain: UUID) throws -> SymmetricKey? {
            try base.readIfPresent(domain: domain)
        }

        func delete(domain: UUID) throws {
            try base.delete(domain: domain)
        }
    }

    private func openVault(
        scope: SpeakerVaultScope,
        createIfMissing: Bool,
        mayUse: @escaping (SpeakerSampleVersion, SpeakerVaultUse) -> Bool
    ) throws -> SpeakerVault {
        try validateRoot(create: createIfMissing)
        let leaf = [scope.owner, scope.project, scope.domain].map(\.uuidString).joined(separator: ".")
        let leafURL = vaultRoot.appendingPathComponent(leaf, isDirectory: true)
        let domainReceiptURL = leafURL.appendingPathComponent(".domain")
        var info = stat()
        let receiptStat = lstat(domainReceiptURL.path, &info)
        if receiptStat != 0 && errno != ENOENT {
            throw SpeakerVaultError.unavailable
        }
        let noDomain = receiptStat != 0

        let loginKeys = (keyProviderOverride == nil && useLoginKeychainUnlock)
            ? LoginKeychainSpeakerKeys(service: Self.masterKeychainService)
            : nil
        let isolatedKeys = IsolatedFileSpeakerKeys(root: vaultRoot)
        let destinationKeys: any SpeakerMasterKeyProvider = keyProviderOverride ?? loginKeys ?? isolatedKeys

        if noDomain {
            let createMode: SpeakerVault.OpenMode
            switch Self.inspectLeafDirectory(leafURL) {
            case .nonEmptyDir:
                // Existing domain directory has files (e.g. .vsc ciphertexts) but is missing .domain.
                // Stop immediately without touching the directory or pre-existing master key.
                throw SpeakerVaultError.conflict
            case .invalid:
                throw SpeakerVaultError.unsafeDirectory
            case .interruptedCreate:
                guard createIfMissing else { throw SpeakerVaultError.unavailable }
                createMode = .resumeCreate
            case .emptyDir:
                guard createIfMissing else { throw SpeakerVaultError.unavailable }
                _ = Darwin.rmdir(leafURL.path)
                createMode = .create
            case .missing:
                guard createIfMissing else { throw SpeakerVaultError.unavailable }
                createMode = .create
            }
            let keyFlag = CreatedKeyFlag()
            let trackedKeys = TrackingSpeakerKeys(base: destinationKeys, flag: keyFlag)
            do {
                _ = try SpeakerVault(parent: vaultRoot, scope: scope, mode: createMode, keys: trackedKeys,
                                     ownerSessionActive: { !Task.isCancelled }) { _, _ in false }
                return try SpeakerVault(parent: vaultRoot, scope: scope, mode: .use, keys: destinationKeys,
                                        ownerSessionActive: { !Task.isCancelled }, mayUse: mayUse)
            } catch {
                // Roll back only an empty half-created directory and a key proven to be newly created
                // during this initialization attempt. Never delete a pre-existing domain master key.
                if createMode == .create, lstat(domainReceiptURL.path, &info) != 0 {
                    _ = Darwin.unlink(leafURL.appendingPathComponent(".creating").path)
                    _ = Darwin.rmdir(leafURL.path)
                    if keyFlag.didCreateNewKey {
                        try? destinationKeys.delete(domain: scope.domain)
                    }
                }
                throw error
            }
        }

        // Existing domain directory: transparently migrate legacy V1 file-keychain receipts (including
        // vaults whose `.keychain-db` inode changed after macOS securityd ACL updates) to V2.
        // Already-migrated V2 domains hit SpeakerVault's inode-keyed V2 stamp in O(1) without flock/decode.
        let legacyKCURL = Self.canonicalRealPath(vaultRoot.appendingPathComponent(Self.legacyVaultKeychainFile))
        let account = scope.domain.uuidString
        let rootForLegacy = vaultRoot
        let useLoginForLegacy = useLoginKeychainUnlock
        let migrated = try SpeakerVault.migrateLegacyKeychainIfNeeded(
            parent: vaultRoot,
            scope: scope,
            expectedLegacyKeychainPath: legacyKCURL.path,
            legacyService: Self.legacyVaultKeychainService,
            allowEmptyDomainRekey: createIfMissing,
            unlockLegacyKeychain: { keychain in
                let passBytes: [UInt8]
                if useLoginForLegacy {
                    if let loginPass = try? Self.legacyLoginKeychainUnlockSecret(account: account) {
                        passBytes = loginPass
                    } else {
                        passBytes = try Self.legacyIsolatedUnlockSecret(vaultRoot: rootForLegacy)
                    }
                } else {
                    passBytes = try Self.legacyIsolatedUnlockSecret(vaultRoot: rootForLegacy)
                }
                let unlockStatus = SecKeychainUnlock(keychain, UInt32(passBytes.count), passBytes, true)
                guard unlockStatus == errSecSuccess else { throw SpeakerVaultError.unavailable }
            },
            importKey: { masterKey in
                if let loginKeys {
                    try loginKeys.importKey(masterKey, domain: scope.domain)
                } else {
                    try isolatedKeys.importKey(masterKey, domain: scope.domain)
                }
            },
            destinationKeys: destinationKeys,
            ownerSessionActive: { !Task.isCancelled }
        )
        if migrated == .migrated {
            if useLoginKeychainUnlock {
                Self.deleteLegacyLoginKeychainUnlockSecret(account: account)
            }
            if !SpeakerVault.hasAnyLegacyKeychainReference(parent: vaultRoot) {
                try? FileManager.default.removeItem(at: legacyKCURL)
                try? FileManager.default.removeItem(at: vaultRoot.appendingPathComponent(Self.legacyIsolatedUnlockFile))
            }
        }

        // Seamless promotion: check the ~1us isolated key file existence FIRST before issuing a
        // login-keychain IPC read so steady-state signed workspaces perform zero extra Keychain IPCs.
        if let loginKeys, isolatedKeys.hasKey(domain: scope.domain),
           (try? loginKeys.read(domain: scope.domain)) == nil {
            let isoKey = try isolatedKeys.read(domain: scope.domain)
            try loginKeys.importKey(isoKey, domain: scope.domain)
            let promoted = try SpeakerVault(parent: vaultRoot, scope: scope, mode: .use, keys: loginKeys,
                                            ownerSessionActive: { !Task.isCancelled }, mayUse: mayUse)
            try? isolatedKeys.delete(domain: scope.domain)
            return promoted
        }

        // Single-open reuse: return the live SpeakerVault directly to the caller (3 -> 1 Keychain IPC).
        return try SpeakerVault(parent: vaultRoot, scope: scope, mode: .use, keys: destinationKeys,
                                ownerSessionActive: { !Task.isCancelled }, mayUse: mayUse)
    }

    // MARK: - Vault Template Read/Write/Erase

    func invalidateTemplateCache() {
        templateExpiryTask?.cancel()
        templateExpiryTask = nil
        cachedTemplateInspection = nil
    }

    func clearTemplateSession() {
        invalidateTemplateCache()
        clearReadBackoff()
    }

    private func expireTemplates(at deadline: ContinuousClock.Instant) {
        guard cachedTemplateInspection?.expiresAt == deadline else { return }
        invalidateTemplateCache()
    }

    private func isKeychainUnlockedForCache() -> Bool {
        if let checker = keychainUnlockCheck {
            return checker()
        }
        if useLoginKeychainUnlock && keyProviderOverride == nil {
            return LoginKeychainSpeakerKeys.isDefaultKeychainUnlocked()
        }
        return true
    }

    private func captureCacheSnapshot(
        scope: SpeakerVaultScope,
        leafName: String,
        refs: [(profileID: String, ref: SpeakerSampleVersion)]
    ) -> TemplateCacheSnapshot? {
        var rootSt = stat()
        guard lstat(vaultRoot.path, &rootSt) == 0,
              rootSt.st_uid == geteuid(),
              (rootSt.st_mode & S_IFMT) == S_IFDIR,
              (rootSt.st_mode & 0o077) == 0 else { return nil }

        let leafURL = vaultRoot.appendingPathComponent(leafName, isDirectory: true)
        let leafFD = open(leafURL.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard leafFD >= 0 else { return nil }
        defer { close(leafFD) }

        var leafSt = stat()
        guard fstat(leafFD, &leafSt) == 0,
              leafSt.st_uid == geteuid(),
              (leafSt.st_mode & S_IFMT) == S_IFDIR,
              (leafSt.st_mode & 0o077) == 0 else { return nil }

        var domSt = stat()
        guard fstatat(leafFD, ".domain", &domSt, AT_SYMLINK_NOFOLLOW) == 0,
              (domSt.st_mode & S_IFMT) == S_IFREG else { return nil }

        let isoName: String?
        let isoStamp: FileStatStamp?
        if !useLoginKeychainUnlock && keyProviderOverride == nil {
            let keyName = ".isolated-vault-key.\(scope.domain.uuidString)"
            var keySt = stat()
            guard lstat(vaultRoot.appendingPathComponent(keyName).path, &keySt) == 0,
                  (keySt.st_mode & S_IFMT) == S_IFREG,
                  keySt.st_uid == geteuid(),
                  keySt.st_nlink == 1,
                  (keySt.st_mode & 0o777) == 0o600,
                  keySt.st_size == 32 else { return nil }
            isoName = keyName
            isoStamp = FileStatStamp(keySt)
        } else {
            isoName = nil
            isoStamp = nil
        }

        var sampleStamps: [SampleFileStamp] = []
        sampleStamps.reserveCapacity(refs.count)
        for entry in refs {
            let r = entry.ref
            let stem = "\(r.profile.uuidString).\(r.source.uuidString).\(r.modelGeneration.uuidString).\(r.version)"
            let vscName = "\(stem).vsc"
            let receiptName = "\(stem).receipt"
            var vscSt = stat()
            var recSt = stat()
            guard fstatat(leafFD, vscName, &vscSt, AT_SYMLINK_NOFOLLOW) == 0,
                  (vscSt.st_mode & S_IFMT) == S_IFREG,
                  fstatat(leafFD, receiptName, &recSt, AT_SYMLINK_NOFOLLOW) == 0,
                  (recSt.st_mode & S_IFMT) == S_IFREG else {
                return nil
            }
            sampleStamps.append(SampleFileStamp(
                vscName: vscName,
                vscStamp: FileStatStamp(vscSt),
                receiptName: receiptName,
                receiptStamp: FileStatStamp(recSt)
            ))
        }
        return TemplateCacheSnapshot(
            rootStamp: DirectoryStatStamp(rootSt),
            leafStamp: DirectoryStatStamp(leafSt),
            domainReceiptStamp: FileStatStamp(domSt),
            isolatedKeyName: isoName,
            isolatedKeyStamp: isoStamp,
            sampleStamps: sampleStamps
        )
    }

    private func validateCacheSnapshot(_ cached: CachedTemplateInspection, vaultAlreadyLocked: Bool = false) -> Bool {
        var rootSt = stat()
        guard lstat(vaultRoot.path, &rootSt) == 0,
              rootSt.st_uid == geteuid(),
              (rootSt.st_mode & S_IFMT) == S_IFDIR,
              (rootSt.st_mode & 0o077) == 0,
              DirectoryStatStamp(rootSt) == cached.snapshot.rootStamp else {
            return false
        }
        let leafURL = vaultRoot.appendingPathComponent(cached.leafName, isDirectory: true)
        let leafFD = open(leafURL.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard leafFD >= 0 else { return false }
        defer { close(leafFD) }
        guard vaultAlreadyLocked || flock(leafFD, LOCK_SH | LOCK_NB) == 0 else { return false }

        var leafSt = stat()
        guard fstat(leafFD, &leafSt) == 0,
              DirectoryStatStamp(leafSt) == cached.snapshot.leafStamp,
              (try? SpeakerVault.assertExcludedFromBackup(leafFD)) != nil else {
            return false
        }
        var domSt = stat()
        guard fstatat(leafFD, ".domain", &domSt, AT_SYMLINK_NOFOLLOW) == 0,
              FileStatStamp(domSt) == cached.snapshot.domainReceiptStamp else {
            return false
        }
        if let isoName = cached.snapshot.isolatedKeyName, let expectedIso = cached.snapshot.isolatedKeyStamp {
            var keySt = stat()
            guard lstat(vaultRoot.appendingPathComponent(isoName).path, &keySt) == 0,
                  (keySt.st_mode & S_IFMT) == S_IFREG,
                  keySt.st_uid == geteuid(),
                  keySt.st_nlink == 1,
                  (keySt.st_mode & 0o777) == 0o600,
                  keySt.st_size == 32,
                  FileStatStamp(keySt) == expectedIso else {
                return false
            }
        }
        for sample in cached.snapshot.sampleStamps {
            var vscSt = stat()
            var recSt = stat()
            guard fstatat(leafFD, sample.vscName, &vscSt, AT_SYMLINK_NOFOLLOW) == 0,
                  FileStatStamp(vscSt) == sample.vscStamp,
                  fstatat(leafFD, sample.receiptName, &recSt, AT_SYMLINK_NOFOLLOW) == 0,
                  FileStatStamp(recSt) == sample.receiptStamp else {
                return false
            }
        }
        return true
    }

    private func clearReadBackoff() {
        readBackoffUntil = nil
        lastFailureStatus = nil
        backoffSamplesSignature = nil
    }

    private func recordReadFailure(_ status: VaultLoadStatus, signature: String) -> VaultTemplateInspection {
        invalidateTemplateCache()
        readBackoffUntil = ContinuousClock.now.advanced(by: .seconds(15))
        lastFailureStatus = status
        backoffSamplesSignature = signature
        return VaultTemplateInspection(templates: [:], complete: false, status: status)
    }

    private static func samplesCohortSignature(_ activeSamples: [[String: Any]]) -> String? {
        var parts: [String] = []
        for row in activeSamples {
            guard let pid = row["profile_id"] as? String,
                  let sid = row["sample_id"] as? String,
                  let rawVersion = row["physical_version"] as? NSNumber,
                  CFGetTypeID(rawVersion) != CFBooleanGetTypeID(),
                  let ver = UInt64(rawVersion.stringValue), ver > 0,
                  let gen = row["model_generation"] as? String else { return nil }
            parts.append([pid, sid, String(ver), gen].map { "\($0.utf8.count):\($0)" }.joined())
        }
        return parts.sorted().joined()
    }

    func storeEmbedding(_ vector: [Float], projectID: String, ownerID: String, profileID: String, sampleID: String, version: UInt64, modelGeneration: UUID) throws {
        invalidateTemplateCache()
        clearReadBackoff()
        let scope = try vaultScope(project: projectID, owner: ownerID)
        let ref = SpeakerSampleVersion(
            scope: scope,
            profile: try Self.opaqueUUID(profileID),
            source: try Self.opaqueUUID(sampleID),
            modelGeneration: modelGeneration,
            version: version
        )
        let vault = try openVault(scope: scope, createIfMissing: true) { candidate, op in
            candidate == ref && op == .stage
        }
        try vault.recordClaimIntent(ref)
        if try !vault.hasPublishedStage(ref) {
            let bytes = vector.withUnsafeBytes { Data($0) }
            try vault.stage(bytes, as: ref)
        }
        try vault.verifyPublishedStage(ref)
    }

    func eraseEmbedding(projectID: String, ownerID: String, profileID: String, sampleID: String, version: UInt64, modelGeneration: UUID) throws -> String {
        invalidateTemplateCache()
        clearReadBackoff()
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

    /// Full-vault integrity inspector (G4): classifies vault directory, Keychain/master-key, and .vsc sample
    /// readability in deterministic filesystem-first order, scoping 15-second read backoff to the active cohort.
    /// Uses a safe short-TTL cache validated by `fstatat` + Keychain unlock state, always bypassed & invalidated
    /// on `bypassBackoff == true` or any vault mutation.
    func inspectActiveTemplates(
        projectID: String,
        ownerID: String,
        activeSamples: [[String: Any]],
        bypassBackoff: Bool = false
    ) -> VaultTemplateInspection {
        guard !activeSamples.isEmpty else {
            clearTemplateSession()
            return VaultTemplateInspection(templates: [:], complete: true, status: .ready)
        }
        guard !Task.isCancelled,
              let scope = try? vaultScope(project: projectID, owner: ownerID),
              let signature = Self.samplesCohortSignature(activeSamples) else {
            // A rejected caller or malformed cohort must not back off the bound owner.
            invalidateTemplateCache()
            return VaultTemplateInspection(templates: [:], complete: false, status: .sampleUnreadable)
        }
        if bypassBackoff {
            invalidateTemplateCache()
        }
        if !bypassBackoff,
           signature == backoffSamplesSignature,
           let until = readBackoffUntil,
           ContinuousClock.now < until,
           let cached = lastFailureStatus {
            return VaultTemplateInspection(templates: [:], complete: false, status: cached)
        }

        if !bypassBackoff,
           !Task.isCancelled,
           let cached = cachedTemplateInspection,
           cached.projectID == projectID,
           cached.ownerID == ownerID,
           cached.signature == signature,
           ContinuousClock.now < cached.expiresAt {
            if validateCacheSnapshot(cached), isKeychainUnlockedForCache(), !Task.isCancelled {
                templateCacheHits += 1
                return cached.inspection
            }
        }

        invalidateTemplateCache()
        templateCacheMisses += 1

        var rootStat = stat()
        if lstat(vaultRoot.path, &rootStat) != 0 {
            return recordReadFailure(errno == ENOENT ? .vaultMissing : .sampleUnreadable, signature: signature)
        }
        let leaf = [scope.owner, scope.project, scope.domain].map(\.uuidString).joined(separator: ".")
        let leafURL = vaultRoot.appendingPathComponent(leaf, isDirectory: true)
        switch Self.inspectLeafDirectory(leafURL) {
        case .missing, .emptyDir, .interruptedCreate:
            return recordReadFailure(.vaultMissing, signature: signature)
        case .invalid:
            return recordReadFailure(.sampleUnreadable, signature: signature)
        case .nonEmptyDir:
            break
        }
        var domStat = stat()
        if lstat(leafURL.appendingPathComponent(".domain").path, &domStat) != 0 {
            return recordReadFailure(errno == ENOENT ? .sampleUnreadable : .keyUnavailable, signature: signature)
        }

        var refs: [(profileID: String, ref: SpeakerSampleVersion)] = []
        refs.reserveCapacity(activeSamples.count)
        for row in activeSamples {
            guard let pid = row["profile_id"] as? String,
                  let sid = row["sample_id"] as? String,
                  let ver = (row["physical_version"] as? NSNumber)?.uint64Value, ver > 0,
                  let genStr = row["model_generation"] as? String,
                  let gen = UUID(uuidString: genStr),
                  let pUUID = try? Self.opaqueUUID(pid),
                  let sUUID = try? Self.opaqueUUID(sid) else {
                return recordReadFailure(.sampleUnreadable, signature: signature)
            }
            refs.append((pid, SpeakerSampleVersion(scope: scope, profile: pUUID, source: sUUID, modelGeneration: gen, version: ver)))
        }
        guard refs.count == activeSamples.count else {
            return recordReadFailure(.sampleUnreadable, signature: signature)
        }
        let allowedRefs = Set(refs.map(\.ref))

        guard isKeychainUnlockedForCache() else {
            return recordReadFailure(.keyUnavailable, signature: signature)
        }
        let vault: SpeakerVault
        do {
            vault = try openVault(scope: scope, createIfMissing: false) { ref, op in
                op == .read && allowedRefs.contains(ref)
            }
        } catch SpeakerVaultError.corrupt, SpeakerVaultError.conflict, SpeakerVaultError.unsafeDirectory, SpeakerVaultError.unauthorized {
            return recordReadFailure(.sampleUnreadable, signature: signature)
        } catch {
            return recordReadFailure(.keyUnavailable, signature: signature)
        }

        let snapshot = templateCacheTTL > .zero ? captureCacheSnapshot(scope: scope, leafName: leaf, refs: refs) : nil
        var result: [String: [[Float]]] = [:]
        var loadedCount = 0
        for entry in refs {
            guard let data = try? vault.read(entry.ref),
                  data.count == 256 * MemoryLayout<Float>.size else {
                return recordReadFailure(.sampleUnreadable, signature: signature)
            }
            let vec = data.withUnsafeBytes { raw in
                (0..<256).map { raw.loadUnaligned(fromByteOffset: $0 * MemoryLayout<Float>.size, as: Float.self) }
            }
            guard vec.allSatisfy({ $0.isFinite }) else {
                return recordReadFailure(.sampleUnreadable, signature: signature)
            }
            let norm = sqrt(vec.reduce(0.0) { $0 + Double($1) * Double($1) })
            guard norm.isFinite && norm > 1e-6 else {
                return recordReadFailure(.sampleUnreadable, signature: signature)
            }
            result[entry.profileID, default: []].append(vec)
            loadedCount += 1
        }
        guard loadedCount == activeSamples.count else {
            return recordReadFailure(.sampleUnreadable, signature: signature)
        }
        guard !Task.isCancelled, isKeychainUnlockedForCache() else {
            return VaultTemplateInspection(templates: [:], complete: false, status: .keyUnavailable)
        }
        clearReadBackoff()
        let inspection = VaultTemplateInspection(templates: result, complete: true, status: .ready)
        if let snapshot {
            let deadline = ContinuousClock.now.advanced(by: templateCacheTTL)
            let cached = CachedTemplateInspection(
                projectID: projectID,
                ownerID: ownerID,
                signature: signature,
                leafName: leaf,
                expiresAt: deadline,
                snapshot: snapshot,
                inspection: inspection
            )
            guard withExtendedLifetime(vault, { validateCacheSnapshot(cached, vaultAlreadyLocked: true) }) else {
                return recordReadFailure(.sampleUnreadable, signature: signature)
            }
            cachedTemplateInspection = cached
            // Drop the decrypted templates at the deadline even if nobody reads again.
            templateExpiryTask = Task { [weak self] in
                do { try await Task.sleep(until: deadline, clock: .continuous) }
                catch { return }
                await self?.expireTemplates(at: deadline)
            }
        }
        return inspection
    }

    func loadActiveTemplates(projectID: String, ownerID: String, activeSamples: [[String: Any]]) -> (templates: [String: [[Float]]], complete: Bool) {
        let inspection = inspectActiveTemplates(projectID: projectID, ownerID: ownerID, activeSamples: activeSamples)
        return (inspection.templates, inspection.complete)
    }
}

/// Production on-device Speaker Vault + Diarization/Voiceprint Coordinator.
/// - Owns encrypted 256-dim voiceprint templates via SpeakerVault (AES-GCM).
/// - In signed standard workspaces, stores the 32-byte AES-256 domain master key directly in macOS
///   login.keychain-db (non-synchronizable, partition-ID aware across Developer ID upgrades).
/// - In isolated custom state directories (VERA_WORKBENCH_STATE_DIR) or unsigned local ad-hoc builds,
///   uses an isolated workspace key file (0600, no-backup) so QA/dev runs never pollute or prompt
///   the user's real macOS login keychain.
/// - Runs SpeakerWorker subprocesses for live diarization, offline track analysis, and enrollment cuts.
/// - Never transmits raw PCM or template vectors over HTTP to Python or WebKit.
actor SpeakerLocalCoordinator {
    private let store: SpeakerTemplateStore
    private let outputRoot: URL
    private let port: Int
    private let agentToken: String
    private let localSpeakerToken: String
    private let useLoginKeychainUnlock: Bool
    private let isUnsignedStandardWorkspace: Bool
    private let extraWorkerEnvironmentKeys: Set<String>
    private let onMeetingUpdated: @Sendable (String) -> Void
    private let onLiveSessionRevoked: (@Sendable (String, String, String?, Bool) -> Void)?
    private let session: URLSession

    private var wakeContinuation: CheckedContinuation<Void, Never>?
    private var wakePending = false
    private var wakeTimer: Task<Void, Never>?
    private var stopped = false
    static let activePollIntervalMS = 800
    static let maxEnabledIdlePollIntervalMS = 10_000
    static let maxDisabledIdlePollIntervalMS = 60_000
    static let maxIdlePollIntervalMS = maxDisabledIdlePollIntervalMS
    private let idlePollLimitMS: Int
    private var pollIntervalMS = 800

    static func nextIdlePollIntervalMS(currentMS: Int, featureEnabled: Bool) -> Int {
        let cap = featureEnabled ? maxEnabledIdlePollIntervalMS : maxDisabledIdlePollIntervalMS
        return min(max(activePollIntervalMS, currentMS) * 2, cap)
    }
    private var consecutivePendingFailures = 0
    private var lastReportedVaultHealthKey: String?
    private var lastVaultHealthStatus: VaultLoadStatus = .ready
    private var removalTask: Task<Void, Never>?
    private var enrollmentTask: Task<Void, Never>?
    private var enrollmentKey: String?
    private var enrollmentWorker: ActiveWorkerBox?
    private var utilityWorker: UtilityWorkerSession?
    private var utilityIdleTask: Task<Void, Never>?
    private var utilitySessionSupported: Bool? = nil
    private var utilityRequestInFlight = false
    private var modelRemovalGeneration: UInt64 = 0
    private static let defaultUtilityIdleTimeoutSeconds: Double = 60.0
    private var templateTask: Task<Void, Never>?
    private var templateGeneration: UInt64 = 0
    private var sampleAttempts: [String: Int] = [:]
    private var sampleNextRetryAt: [String: ContinuousClock.Instant] = [:]
    private var removalAttempts: [String: Int] = [:]
    private var removalNextRetryAt: [String: ContinuousClock.Instant] = [:]

    private enum CoordinatorHTTPFailure: Error {
        case conflictOrNotFound(Int)
        case httpStatus(Int)
        case unavailable
    }

    private enum WorkerInvocationError: Error {
        case workerFailed(exitCode: Int32, errorCode: String?)
        case timeout
        case cancelled
        case unavailable
    }

    private final class UtilityWorkerSession: @unchecked Sendable {
        let process: Process
        let stdinHandle: FileHandle
        let stdoutHandle: FileHandle
        // Once published, all requests and both handle closes run on this queue.
        // Killing the process is independent so a blocked read can still be interrupted.
        let io = DispatchQueue(label: "vera.speaker.utility", qos: .utility)
        private var pendingStdout = Data()

        init(process: Process, stdinHandle: FileHandle, stdoutHandle: FileHandle) {
            self.process = process
            self.stdinHandle = stdinHandle
            self.stdoutHandle = stdoutHandle
        }

        func readLine(timeoutSeconds: Double, isCancelled: @escaping () -> Bool) -> (line: Data?, timedOut: Bool, eof: Bool) {
            let deadline = Date().addingTimeInterval(timeoutSeconds)
            let fd = stdoutHandle.fileDescriptor
            var readBuf = [UInt8](repeating: 0, count: 16_384)
            while true {
                if let nl = pendingStdout.firstIndex(of: 10) {
                    let line = Data(pendingStdout[pendingStdout.startIndex..<nl])
                    pendingStdout.removeSubrange(pendingStdout.startIndex...nl)
                    return (line, false, false)
                }

                if isCancelled() {
                    return (nil, false, false)
                }
                let remaining = deadline.timeIntervalSinceNow
                if remaining <= 0 {
                    return (nil, true, false)
                }
                let waitMS = Int32(max(1, min(50, Int((remaining * 1000.0).rounded(.up)))))
                var pfd = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
                let rc = Darwin.poll(&pfd, 1, waitMS)
                if rc < 0 {
                    if errno == EINTR { continue }
                    return (nil, false, true)
                }
                if rc == 0 {
                    if !process.isRunning {
                        // Drain any last buffered bytes only if immediately readable before declaring EOF.
                        var checkPFD = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
                        if Darwin.poll(&checkPFD, 1, 0) > 0 {
                            let n = readBuf.withUnsafeMutableBytes { Darwin.read(fd, $0.baseAddress!, $0.count) }
                            if n > 0 {
                                pendingStdout.append(contentsOf: readBuf[0..<n])
                                continue
                            }
                        }
                        return (nil, false, true)
                    }
                    continue
                }
                let n = readBuf.withUnsafeMutableBytes { Darwin.read(fd, $0.baseAddress!, $0.count) }
                if n < 0 {
                    if errno == EINTR { continue }
                    return (nil, false, true)
                }
                if n == 0 {
                    return (nil, false, true)
                }
                pendingStdout.append(contentsOf: readBuf[0..<n])
            }
        }
    }

    private final class ActiveWorkerBox: @unchecked Sendable {
        private let lock = NSLock()
        private var procs: [ObjectIdentifier: Process] = [:]
        private var terminatedByCancel = false

        // A stalled cleanup handler must not block the other tracks while
        // they wait for EOF. Escalate only for this invocation's child.
        static func stop(_ process: Process) {
            guard process.isRunning else { return }
            let pid = process.processIdentifier
            process.terminate()
            DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + .milliseconds(600)) {
                guard pid > 1, process.isRunning, process.processIdentifier == pid else { return }
                _ = Darwin.kill(pid, SIGKILL)
            }
        }

        func set(_ process: Process) {
            lock.lock()
            let cancelled = terminatedByCancel
            if !cancelled {
                procs[ObjectIdentifier(process)] = process
            }
            lock.unlock()
            if cancelled { Self.stop(process) }
        }

        func clear(_ process: Process) {
            lock.lock()
            procs.removeValue(forKey: ObjectIdentifier(process))
            lock.unlock()
        }

        func terminateIfRunning() {
            lock.lock()
            terminatedByCancel = true
            let running = Array(procs.values)
            procs.removeAll()
            lock.unlock()
            for process in running { Self.stop(process) }
        }

        var wasCancelled: Bool {
            lock.lock()
            defer { lock.unlock() }
            return terminatedByCancel
        }
    }

    private enum LiveSessionState: String {
        case inactive
        case starting
        case running
        case degraded
    }

    private static let maxLiveRetries = 3
    private static let liveRetryDelaysMS = [600, 1200, 2400]

    private struct PendingLiveSegment {
        let meetingID: String
        let epoch: String
        let sessionID: String
        let source: AudioSourceKind
        let segmentID: String
        let startMS: Int
        let endMS: Int
        let revision: Int
        let acousticRevision: Int
        let retryCount: Int
        var postFlushAttempt: Bool
        let requestID = UUID().uuidString

        init(meetingID: String, epoch: String, sessionID: String, source: AudioSourceKind,
             segmentID: String, startMS: Int, endMS: Int, revision: Int, acousticRevision: Int,
             retryCount: Int = 0, postFlushAttempt: Bool = false) {
            self.meetingID = meetingID
            self.epoch = epoch
            self.sessionID = sessionID
            self.source = source
            self.segmentID = segmentID
            self.startMS = startMS
            self.endMS = endMS
            self.revision = revision
            self.acousticRevision = acousticRevision
            self.retryCount = retryCount
            self.postFlushAttempt = postFlushAttempt
        }
    }

    private struct LiveEvidence {
        let segmentID: String
        let vector: [Float]
    }

    private final class LiveTrackWorker {
        let source: AudioSourceKind
        let process: Process
        let stdinHandle: FileHandle
        let socketDir: URL
        let socketPath: String
        var embeddingsByGroup: [String: [LiveEvidence]] = [:]
        var pendingMergedGroups: [String: Set<String>] = [:]
        var lastSentAnchors: Set<String> = []
        var needsRescoreGroups: Set<String> = []
        var deliveryTail: Task<Void, Never>? = nil
        let writes = DispatchQueue(label: "vera.speaker.classify", qos: .utility)

        init(source: AudioSourceKind, process: Process, stdinHandle: FileHandle, socketDir: URL, socketPath: String) {
            self.source = source
            self.process = process
            self.stdinHandle = stdinHandle
            self.socketDir = socketDir
            self.socketPath = socketPath
        }
    }

    private var activeAnalysisTask: Task<Void, Never>?
    private var activeAnalysisJobID: String?
    private var activeAnalysisClaimToken: String?
    private var activeAnalysisMeetingID: String?
    private var activeAnalysisCancelled = false
    private var activeWorkerBox: ActiveWorkerBox?

    private var liveMeetingID: String?
    private var liveEpoch: String?
    private var liveSessionID: String?
    private var allocationGeneration: UInt64 = 0
    private var liveSessionState: LiveSessionState = .inactive
    private var liveWorkers: [AudioSourceKind: LiveTrackWorker] = [:]
    private var liveAnchoredGroupsBySource: [AudioSourceKind: [String]] = [:]
    private var liveTemplatesCache: [String: [[Float]]] = [:]
    private var liveTemplatesComplete = false
    private var liveMatchSnapshotDigest: String?
    private var liveMatchEnabled = false
    private var liveSuggestionsAllowed = false
    private var liveTemplateFailedDigest: String?
    private var liveTemplateRetryAfter: ContinuousClock.Instant?
    private var pendingLiveSegments: [PendingLiveSegment] = []
    private var expectedSources: Set<AudioSourceKind> = []
    private var startingWorkers: [AudioSourceKind: Process] = [:]
    private var liveAttachmentID: UUID?
    private struct AcceptedLiveSegmentMeta {
        let source: AudioSourceKind
        let startMS: Int
        let endMS: Int
        let revision: Int
        let acousticRevision: Int
    }
    private static let maxRecentAcceptedSegments = 256
    private var latestRequests: [String: PendingLiveSegment] = [:]
    private var recentAcceptedSegments: [String: AcceptedLiveSegmentMeta] = [:]
    private var recentAcceptedOrder: [String] = []
    private var recentAcceptedHead = 0
    private var inFlightLiveMeta: [String: PendingLiveSegment] = [:]
    private var liveDeliveries: [String: Task<Void, Never>] = [:]
    private var liveRetryTasks: [String: Task<Void, Never>] = [:]
    private var liveSessionFlushed: Bool = false
    private var maskDeferredSegments: [PendingLiveSegment] = []
    private var maxObservedLiveEndMSBySource: [AudioSourceKind: Int] = [:]

    nonisolated static func currentProcessHasTeamIdentifier() -> Bool {
        var code: SecCode?
        guard SecCodeCopySelf([], &code) == errSecSuccess, let code else { return false }
        var staticCode: SecStaticCode?
        guard SecCodeCopyStaticCode(code, [], &staticCode) == errSecSuccess, let staticCode else { return false }
        var infoCF: CFDictionary?
        guard SecCodeCopySigningInformation(staticCode, SecCSFlags(rawValue: kSecCSSigningInformation), &infoCF) == errSecSuccess,
              let info = infoCF as? [String: Any],
              let team = info[kSecCodeInfoTeamIdentifier as String] as? String,
              !team.isEmpty else {
            return false
        }
        return true
    }

    init(
        vaultRoot: URL,
        outputRoot: URL,
        port: Int,
        agentToken: String,
        localSpeakerToken: String,
        useLoginKeychainUnlock: Bool,
        supportsBackendWake: Bool = false,
        isUnsignedStandardWorkspace: Bool = false,
        extraWorkerEnvironmentKeys: Set<String> = [],
        onMeetingUpdated: @escaping @Sendable (String) -> Void,
        onLiveSessionRevoked: (@Sendable (String, String, String?, Bool) -> Void)? = nil
    ) {
        self.store = SpeakerTemplateStore(root: vaultRoot, useLoginKeychainUnlock: useLoginKeychainUnlock)
        self.outputRoot = outputRoot
        self.port = port
        self.agentToken = agentToken
        self.localSpeakerToken = localSpeakerToken
        self.useLoginKeychainUnlock = useLoginKeychainUnlock
        // Older backends rely on the optional UI wake. Leave claim time before the 60 s queue TTL.
        self.idlePollLimitMS = supportsBackendWake ? Self.maxIdlePollIntervalMS : 30_000
        self.isUnsignedStandardWorkspace = isUnsignedStandardWorkspace
        self.extraWorkerEnvironmentKeys = extraWorkerEnvironmentKeys
        self.onMeetingUpdated = onMeetingUpdated
        self.onLiveSessionRevoked = onLiveSessionRevoked
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 15
        cfg.timeoutIntervalForResource = 30
        cfg.httpShouldSetCookies = false
        cfg.connectionProxyDictionary = [:]
        self.session = URLSession(configuration: cfg)
    }

    // MARK: - Helper Binary & Safe Path Resolution

    nonisolated func workerAvailable() -> Bool { resolveSpeakerWorkerURL() != nil }

    nonisolated private func resolveSpeakerWorkerURL() -> URL? {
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

    private func safeMeetingAudioURL(outputRootPath: String? = nil, relativePath: String, identity: Any?) throws -> URL {
        guard !relativePath.isEmpty, !relativePath.hasPrefix("/"),
              !relativePath.contains(".."), !relativePath.utf8.contains(0) else {
            throw SpeakerVaultError.unsafeDirectory
        }
        let baseRoot: URL
        if let customPath = outputRootPath?.trimmingCharacters(in: .whitespacesAndNewlines), !customPath.isEmpty {
            guard customPath.hasPrefix("/"), !customPath.contains(".."), !customPath.utf8.contains(0) else {
                throw SpeakerVaultError.unsafeDirectory
            }
            baseRoot = URL(fileURLWithPath: customPath, isDirectory: true).resolvingSymlinksInPath().standardizedFileURL
        } else {
            baseRoot = outputRoot.resolvingSymlinksInPath().standardizedFileURL
        }
        var rootStat = stat()
        guard lstat(baseRoot.path, &rootStat) == 0,
              rootStat.st_mode & S_IFMT == S_IFDIR,
              rootStat.st_uid == geteuid() else {
            throw SpeakerVaultError.unsafeDirectory
        }
        let candidate = baseRoot.appendingPathComponent(relativePath).standardizedFileURL
        let resolved = candidate.resolvingSymlinksInPath().standardizedFileURL
        guard resolved.path == candidate.path, resolved.path.hasPrefix(baseRoot.path + "/") else {
            throw SpeakerVaultError.unsafeDirectory
        }
        var st = stat()
        guard lstat(resolved.path, &st) == 0, st.st_mode & S_IFMT == S_IFREG, st.st_uid == geteuid(),
              st.st_dev == rootStat.st_dev,
              let expected = identity as? [NSNumber], expected.count == 4,
              expected[1].uint64Value == st.st_ino,
              expected[2].int64Value == st.st_size, st.st_size > 0,
              expected[3].int64Value == Int64(st.st_mtimespec.tv_sec) * 1_000_000_000 + Int64(st.st_mtimespec.tv_nsec) else {
            throw SpeakerVaultError.unavailable
        }
        return resolved
    }

    // MARK: - Internal HTTP Client & Sanitized Subprocess Environment

    private static let baseWorkerEnvironmentKeys: Set<String> = [
        "HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "__CF_USER_TEXT_ENCODING",
        "VERA_WORKBENCH_STATE_DIR", "ZSJH_WORKBENCH_STATE_DIR",
        "VERA_WORKBENCH_OUTPUT_ROOT", "ZSJH_WORKBENCH_OUTPUT_ROOT",
        "VERA_SPEAKER_MODELS_DIR", "VERA_SPEAKER_COREML_CACHE_DIR", "VERA_SPEAKER_EPHEMERAL_SCRATCH",
    ]

    static let maxOfflineTrackConcurrency = 4

    nonisolated private static func makeWorkerEnvironment(
        extraKeys: Set<String>,
        hostEnvironment: [String: String] = ProcessInfo.processInfo.environment
    ) -> [String: String] {
        let allowed = baseWorkerEnvironmentKeys.union(extraKeys)
        var values = hostEnvironment.filter { allowed.contains($0.key) }
        values["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
        // Cap Accelerate/BNNS & OpenMP to 1 thread per SpeakerWorker subprocess:
        // eliminates P-core threadpool contention across parallel workers AND reduces
        // single-track small-matrix wakeup overhead.
        if values["VECLIB_MAXIMUM_THREADS"] == nil {
            values["VECLIB_MAXIMUM_THREADS"] = "1"
        }
        if values["OMP_NUM_THREADS"] == nil {
            values["OMP_NUM_THREADS"] = "1"
        }
        return values
    }

    private static let pathSegmentAllowed: CharacterSet = {
        var set = CharacterSet.urlPathAllowed
        set.remove(charactersIn: "/?;")
        return set
    }()

    private static func encodePathSegment(_ raw: String) throws -> String {
        guard !raw.isEmpty, raw != ".", raw != "..",
              let encoded = raw.addingPercentEncoding(withAllowedCharacters: pathSegmentAllowed) else {
            throw CoordinatorHTTPFailure.unavailable
        }
        return encoded
    }

    private func makeInternalURL(path: String, queryItems: [URLQueryItem] = []) throws -> URL {
        guard path.hasPrefix("/") else { throw CoordinatorHTTPFailure.unavailable }
        var components = URLComponents()
        components.scheme = "http"
        components.host = "127.0.0.1"
        components.port = port
        components.percentEncodedPath = path
        if !queryItems.isEmpty {
            components.queryItems = queryItems
        }
        guard let url = components.url else {
            throw CoordinatorHTTPFailure.unavailable
        }
        return url
    }

    private func apiJSON(_ path: String, queryItems: [URLQueryItem] = [], method: String = "GET",
                         body: [String: Any]? = nil, timeout: TimeInterval = 15) async throws -> [String: Any] {
        let url = try makeInternalURL(path: path, queryItems: queryItems)
        var req = URLRequest(url: url, timeoutInterval: timeout)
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
        if [401, 403, 404, 409].contains(http.statusCode) {
            throw CoordinatorHTTPFailure.conflictOrNotFound(http.statusCode)
        }
        guard (200...299).contains(http.statusCode) else {
            throw CoordinatorHTTPFailure.httpStatus(http.statusCode)
        }
        guard let json = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw CoordinatorHTTPFailure.unavailable
        }
        return json
    }

    private static func resolvedUtilityIdleTimeoutSeconds() -> Double {
        if let raw = ProcessInfo.processInfo.environment["VERA_SPEAKER_UTILITY_IDLE_SECONDS"],
           let val = Double(raw), val.isFinite {
            return max(0.5, min(600.0, val))
        }
        return defaultUtilityIdleTimeoutSeconds
    }

    private func stopUtilityWorker() {
        utilityIdleTask?.cancel()
        utilityIdleTask = nil
        guard let worker = utilityWorker else { return }
        utilityWorker = nil
        let proc = worker.process
        let stdinHandle = worker.stdinHandle
        let stdoutHandle = worker.stdoutHandle
        if utilityRequestInFlight && proc.isRunning { proc.terminate() }
        worker.io.async {
            if proc.isRunning {
                try? stdinHandle.write(contentsOf: Data("{\"cmd\":\"shutdown\"}\n".utf8))
            }
            try? stdinHandle.close()
            if proc.isRunning { proc.terminate() }
            try? stdoutHandle.close()
        }
    }

    private func scheduleUtilityIdleReap() {
        utilityIdleTask?.cancel()
        let timeout = Self.resolvedUtilityIdleTimeoutSeconds()
        utilityIdleTask = Task { [weak self] in
            do {
                try await Task.sleep(for: .seconds(timeout))
                await self?.reapUtilityWorkerIfIdle()
            } catch {}
        }
    }

    private func reapUtilityWorkerIfIdle() {
        // The timer can be cancelled after sleep completes but before this actor resumes.
        guard !Task.isCancelled, !utilityRequestInFlight else { return }
        stopUtilityWorker()
    }

    private func startUtilityWorkerIfNeeded(trackBox: ActiveWorkerBox) async -> UtilityWorkerSession? {
        guard !stopped, !Task.isCancelled, !trackBox.wasCancelled else { return nil }
        if let existing = utilityWorker, existing.process.isRunning {
            return existing
        }
        stopUtilityWorker()
        if utilitySessionSupported == false {
            return nil
        }
        guard let workerURL = resolveSpeakerWorkerURL() else {
            return nil
        }
        let idleMS = Int((Self.resolvedUtilityIdleTimeoutSeconds() * 1000.0).rounded())
        let workerEnv = Self.makeWorkerEnvironment(extraKeys: extraWorkerEnvironmentKeys)
        let hostPID = getpid()

        let started: (session: UtilityWorkerSession?, unsupported: Bool) = await withCheckedContinuation { continuation in
            DispatchQueue.global(qos: .utility).async {
                let proc = Process()
                let stdinPipe = Pipe()
                let stdoutPipe = Pipe()
                proc.executableURL = workerURL
                proc.arguments = [
                    "--production-mode",
                    "--utility-session",
                    "--host-pid", "\(hostPID)",
                    "--idle-timeout-ms", "\(idleMS)",
                ]
                proc.environment = workerEnv
                proc.standardInput = stdinPipe
                proc.standardOutput = stdoutPipe
                proc.standardError = FileHandle.nullDevice
                do {
                    guard !trackBox.wasCancelled else {
                        continuation.resume(returning: (nil, false))
                        return
                    }
                    try proc.run()
                    trackBox.set(proc)
                    let candidate = UtilityWorkerSession(
                        process: proc,
                        stdinHandle: stdinPipe.fileHandleForWriting,
                        stdoutHandle: stdoutPipe.fileHandleForReading
                    )
                    // Real SpeakerWorker emits {"type":"ready","protocol":1} immediately before loading CoreML (~15ms).
                    // Legacy or fixture workers waiting on stdin EOF time out quickly and fall back cleanly.
                    let ready = candidate.readLine(timeoutSeconds: 0.6, isCancelled: { trackBox.wasCancelled })
                    // A resumed continuation may start request I/O on the same process immediately.
                    trackBox.clear(proc)
                    if let line = ready.line,
                       let obj = try? JSONSerialization.jsonObject(with: line) as? [String: Any],
                       obj["type"] as? String == "ready", obj["protocol"] as? Int == 1,
                       proc.isRunning, !trackBox.wasCancelled {
                        continuation.resume(returning: (candidate, false))
                        return
                    }
                    if proc.isRunning { proc.terminate() }
                    try? stdinPipe.fileHandleForWriting.close()
                    try? stdoutPipe.fileHandleForReading.close()
                    continuation.resume(returning: (nil, !trackBox.wasCancelled))
                } catch {
                    if proc.isRunning { proc.terminate() }
                    continuation.resume(returning: (nil, false))
                }
            }
        }

        if let session = started.session {
            guard !stopped, !Task.isCancelled, !trackBox.wasCancelled, session.process.isRunning else {
                if session.process.isRunning { session.process.terminate() }
                try? session.stdinHandle.close()
                try? session.stdoutHandle.close()
                return nil
            }
            utilitySessionSupported = true
            utilityWorker = session
            return session
        }
        if started.unsupported {
            utilitySessionSupported = false
        }
        return nil
    }

    private func runEmbedCut(payload: [String: Any], timeoutSeconds: Double, trackBox: ActiveWorkerBox) async throws -> [String: Any] {
        guard !Task.isCancelled, !trackBox.wasCancelled else { throw WorkerInvocationError.cancelled }
        if utilitySessionSupported == false || utilityRequestInFlight {
            return try await runWorkerSync(payload: payload, timeoutSeconds: timeoutSeconds, trackBox: trackBox)
        }
        utilityIdleTask?.cancel()
        utilityIdleTask = nil
        utilityRequestInFlight = true
        defer {
            utilityRequestInFlight = false
            if utilityWorker != nil && !stopped {
                scheduleUtilityIdleReap()
            }
        }

        for attempt in 0..<2 {
            let wasWarm = (utilityWorker?.process.isRunning == true)
            guard let session = await startUtilityWorkerIfNeeded(trackBox: trackBox) else {
                if Task.isCancelled || trackBox.wasCancelled {
                    throw WorkerInvocationError.cancelled
                }
                return try await runWorkerSync(payload: payload, timeoutSeconds: timeoutSeconds, trackBox: trackBox)
            }

            let requestID = UUID().uuidString
            var reqPayload = payload
            reqPayload["request_id"] = requestID
            let lineBytes = try JSONSerialization.data(withJSONObject: reqPayload) + Data([10])

            enum UtilityOutcome {
                case success([String: Any])
                case workerError(String?)
                case timeout
                case cancelled
                case brokenPipe
            }

            let outcome: UtilityOutcome = await withCheckedContinuation { continuation in
                session.io.async {
                    trackBox.set(session.process)
                    defer { trackBox.clear(session.process) }
                    if trackBox.wasCancelled {
                        continuation.resume(returning: .cancelled)
                        return
                    }
                    do {
                        try session.stdinHandle.write(contentsOf: lineBytes)
                    } catch {
                        continuation.resume(returning: trackBox.wasCancelled ? .cancelled : .brokenPipe)
                        return
                    }
                    let reply = session.readLine(timeoutSeconds: timeoutSeconds, isCancelled: { trackBox.wasCancelled })
                    if trackBox.wasCancelled {
                        continuation.resume(returning: .cancelled)
                        return
                    }
                    if reply.timedOut {
                        continuation.resume(returning: .timeout)
                        return
                    }
                    guard !reply.eof, let line = reply.line,
                          let obj = try? JSONSerialization.jsonObject(with: line) as? [String: Any],
                          obj["request_id"] as? String == requestID else {
                        continuation.resume(returning: .brokenPipe)
                        return
                    }
                    if obj["ok"] as? Bool == true {
                        continuation.resume(returning: .success(obj))
                    } else {
                        continuation.resume(returning: .workerError(obj["error"] as? String))
                    }
                }
            }

            switch outcome {
            case .success(let obj):
                return obj
            case .workerError(let errCode):
                throw WorkerInvocationError.workerFailed(exitCode: 69, errorCode: errCode)
            case .timeout:
                stopUtilityWorker()
                throw WorkerInvocationError.timeout
            case .cancelled:
                stopUtilityWorker()
                throw WorkerInvocationError.cancelled
            case .brokenPipe:
                stopUtilityWorker()
                if attempt == 0 && wasWarm && !Task.isCancelled && !trackBox.wasCancelled && !stopped {
                    continue
                }
                if Task.isCancelled || trackBox.wasCancelled {
                    throw WorkerInvocationError.cancelled
                }
                return try await runWorkerSync(payload: payload, timeoutSeconds: timeoutSeconds, trackBox: trackBox)
            }
        }
        return try await runWorkerSync(payload: payload, timeoutSeconds: timeoutSeconds, trackBox: trackBox)
    }

    // MARK: - Subprocess Invocation (Offline Embed & Analyze)

    // Only the packaged synthetic phrase is used. Render two different pitches
    // locally and discard the worker response, including all group embeddings.
    func checkSyntheticVoices(sample: URL) async throws -> Bool {
        guard await SpeakerModelManager.shared.isInstalled(), !Task.isCancelled, !stopped,
              liveSessionID == nil, activeAnalysisTask == nil, enrollmentTask == nil, !testingVoices else { return false }
        testingVoices = true
        defer { testingVoices = false }
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false,
                                                attributes: [.posixPermissions: 0o700])
        defer { try? FileManager.default.removeItem(at: directory) }
        let output = directory.appendingPathComponent("sample.wav")
        let segments = try Self.renderSyntheticVoices(sample, to: output)
        let response = try await runWorkerSync(payload: [
            "mode": "analyze_file", "audio_path": output.path, "segments": segments,
            "model_dir": SpeakerModelManager.shared.modelDirectoryURL.path, "omit_segment_embeddings": true,
        ], timeoutSeconds: 45, trackBox: ActiveWorkerBox())
        try Task.checkCancellation()
        return !stopped && Self.distinctSyntheticVoices(response)
    }

    private var testingVoices = false

    nonisolated static func distinctSyntheticVoices(_ response: [String: Any]) -> Bool {
        guard response["ok"] as? Bool == true, let rows = response["segments"] as? [[String: Any]],
              rows.count == 2, Set(rows.compactMap { $0["segment_id"] as? String }) == ["low", "high"],
              rows.allSatisfy({ $0["quality"] as? String == "speech" }) else { return false }
        let groups = rows.compactMap { $0["group"] as? String }.filter { !$0.isEmpty }
        return Set(groups).count == 2
    }

    nonisolated static func renderSyntheticVoices(_ sample: URL, to output: URL) throws -> [[String: Any]] {
        let source = try AVAudioFile(forReading: sample)
        let format = source.processingFormat
        guard format.sampleRate == 16000, format.channelCount == 1, (1...160000).contains(source.length),
              let input = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(source.length)),
              let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: input.frameCapacity * 3 + 16000)
        else { throw WorkerInvocationError.unavailable }
        try source.read(into: input)
        guard let pcm = input.floatChannelData?[0], let out = buffer.floatChannelData?[0],
              input.frameLength == input.frameCapacity else { throw WorkerInvocationError.unavailable }
        var offset = 0
        var segments: [[String: Any]] = []
        for (id, speed) in [("low", 0.8), ("high", 1.25)] {
            if offset > 0 {
                for _ in 0..<16000 { out[offset] = 0; offset += 1 }
            }
            let start = offset
            for i in 0..<Int(Double(input.frameLength) / speed) {
                out[offset] = pcm[Int(Double(i) * speed)]
                offset += 1
            }
            segments.append(["segment_id": id, "start_ms": start / 16, "end_ms": offset / 16])
        }
        buffer.frameLength = AVAudioFrameCount(offset)
        let file = try AVAudioFile(forWriting: output, settings: source.fileFormat.settings)
        try file.write(from: buffer)
        file.close()
        return segments
    }

    private func runWorkerSync(payload: [String: Any], timeoutSeconds: Double, trackBox: ActiveWorkerBox) async throws -> [String: Any] {
        guard !Task.isCancelled, !trackBox.wasCancelled else { throw WorkerInvocationError.cancelled }
        guard let workerURL = resolveSpeakerWorkerURL() else {
            throw WorkerInvocationError.unavailable
        }
        let inputBytes = try JSONSerialization.data(withJSONObject: payload)
        let workerEnv = Self.makeWorkerEnvironment(extraKeys: extraWorkerEnvironmentKeys)
        return try await Self.runWorkerProcess(
            workerURL: workerURL,
            workerEnv: workerEnv,
            inputBytes: inputBytes,
            timeoutSeconds: timeoutSeconds,
            trackBox: trackBox
        )
    }

    nonisolated private static func runWorkerProcess(
        workerURL: URL,
        workerEnv: [String: String],
        inputBytes: Data,
        timeoutSeconds: Double,
        trackBox: ActiveWorkerBox
    ) async throws -> [String: Any] {
        guard !Task.isCancelled, !trackBox.wasCancelled else { throw WorkerInvocationError.cancelled }
        let localBox = ActiveWorkerBox()
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { continuation in
                DispatchQueue.global(qos: .utility).async {
                    let proc = Process()
                    let stdinPipe = Pipe()
                    let stdoutPipe = Pipe()
                    proc.executableURL = workerURL
                    proc.arguments = ["--production-mode"]
                    proc.environment = workerEnv
                    proc.standardInput = stdinPipe
                    proc.standardOutput = stdoutPipe
                    proc.standardError = FileHandle.nullDevice
                    let timedOutLock = NSLock()
                    var didTimeout = false
                    var didStart = false
                    let timer = DispatchSource.makeTimerSource(queue: .global(qos: .utility))
                    timer.setEventHandler {
                        timedOutLock.lock()
                        didTimeout = true
                        timedOutLock.unlock()
                        ActiveWorkerBox.stop(proc)
                    }
                    timer.resume()
                    defer {
                        timer.cancel()
                        localBox.clear(proc)
                        trackBox.clear(proc)
                    }
                    do {
                        guard !trackBox.wasCancelled, !localBox.wasCancelled else {
                            continuation.resume(throwing: WorkerInvocationError.cancelled)
                            return
                        }
                        try proc.run()
                        didStart = true
                        timer.schedule(deadline: .now() + timeoutSeconds)
                        trackBox.set(proc)
                        localBox.set(proc)
                        if trackBox.wasCancelled || localBox.wasCancelled {
                            // set() and cancellation share a lock and arrange termination.
                            try? stdinPipe.fileHandleForWriting.close()
                            proc.waitUntilExit()
                            continuation.resume(throwing: WorkerInvocationError.cancelled)
                            return
                        }
                        try stdinPipe.fileHandleForWriting.write(contentsOf: inputBytes)
                        try stdinPipe.fileHandleForWriting.close()
                        let outData = stdoutPipe.fileHandleForReading.readDataToEndOfFile()
                        proc.waitUntilExit()
                        timedOutLock.lock()
                        let timedOut = didTimeout
                        timedOutLock.unlock()
                        if trackBox.wasCancelled || localBox.wasCancelled {
                            continuation.resume(throwing: WorkerInvocationError.cancelled)
                            return
                        }
                        if timedOut {
                            continuation.resume(throwing: WorkerInvocationError.timeout)
                            return
                        }
                        let obj = (try? JSONSerialization.jsonObject(with: outData)) as? [String: Any]
                        guard proc.terminationStatus == 0, let obj, obj["ok"] as? Bool == true else {
                            let errCode = obj?["error"] as? String
                            continuation.resume(throwing: WorkerInvocationError.workerFailed(exitCode: proc.terminationStatus, errorCode: errCode))
                            return
                        }
                        continuation.resume(returning: obj)
                    } catch {
                        try? stdinPipe.fileHandleForWriting.close()
                        if didStart {
                            ActiveWorkerBox.stop(proc)
                            proc.waitUntilExit()
                        }
                        if trackBox.wasCancelled || localBox.wasCancelled {
                            continuation.resume(throwing: WorkerInvocationError.cancelled)
                        } else {
                            continuation.resume(throwing: WorkerInvocationError.unavailable)
                        }
                    }
                }
            }
        } onCancel: {
            localBox.terminateIfRunning()
        }
    }

    // MARK: - Background Queue Loop

    func wake() {
        pollIntervalMS = Self.activePollIntervalMS
        wakeTimer?.cancel()
        resumePoll()
    }

    private func onPollTimerElapsed() {
        // An explicit wake can cancel this timer after sleep returns but
        // before the actor is available. Do not resume a newer waiter.
        guard !Task.isCancelled else { return }
        resumePoll()
    }

    private func resumePoll() {
        wakeTimer = nil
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
        let delayMS = pollIntervalMS
        await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
            if wakePending {
                wakePending = false
                cont.resume()
                return
            }
            wakeContinuation = cont
            wakeTimer = Task { [weak self] in
                do {
                    try await Task.sleep(for: .milliseconds(delayMS))
                    await self?.onPollTimerElapsed()
                } catch {}
            }
        }
    }

    func serve() async {
        while !Task.isCancelled && !stopped {
            await tick()
            if Task.isCancelled || stopped { break }
            await waitOrSleep()
        }
    }

    private func cancelActiveAnalysis() {
        activeAnalysisCancelled = true
        activeWorkerBox?.terminateIfRunning()
        activeAnalysisTask?.cancel()
    }

    private func cancelEnrollment() {
        enrollmentWorker?.terminateIfRunning()
        enrollmentTask?.cancel()
        stopUtilityWorker()
    }

    private func revokeLocalSession(_ sessionID: String?, unexpected: Bool = false) {
        guard let sessionID, sessionID == liveSessionID,
              let mid = liveMeetingID, let ep = liveEpoch else { return }
        stopLiveSession()
        onLiveSessionRevoked?(mid, ep, sessionID, unexpected)
    }

    private func pushAnchoredGroupsIfNeeded(worker: LiveTrackWorker, rawAnchors: [String]) {
        let cleaned = Array(Set(rawAnchors.filter { !$0.isEmpty })).sorted()
        let nextSet = Set(cleaned)
        guard nextSet != worker.lastSentAnchors, worker.process.isRunning else { return }
        let command: [String: Any] = [
            "cmd": "update_anchored_groups",
            "groups": cleaned,
        ]
        guard let bytes = try? JSONSerialization.data(withJSONObject: command) else { return }
        worker.lastSentAnchors = nextSet
        let handle = worker.stdinHandle
        worker.writes.async {
            try? handle.write(contentsOf: bytes + Data([10]))
        }
    }

    private func syncAnchoredGroupsBySource(_ rawDict: Any?) {
        guard let dict = rawDict as? [String: Any] else { return }
        for source in [AudioSourceKind.microphone, AudioSourceKind.system] {
            guard let list = dict[source.rawValue] as? [String] else { continue }
            liveAnchoredGroupsBySource[source] = list
            if let worker = liveWorkers[source] {
                pushAnchoredGroupsIfNeeded(worker: worker, rawAnchors: list)
            }
        }
    }

    @discardableResult
    private func reportVaultHealthIfNeeded(
        vaultCohortDigest: String,
        inspection: VaultTemplateInspection,
        forcePost: Bool = false
    ) async -> Bool {
        let collisions: [[String]] = inspection.complete
            ? SpeakerMatcher.detectTemplateCollisions(templatesByProfile: inspection.templates)
            : []
        let collisionsSig = collisions.map { $0.joined(separator: ":") }.joined(separator: ",")
        let healthKey = "\(vaultCohortDigest)|\(inspection.status.rawValue)|\(isUnsignedStandardWorkspace)|\(collisionsSig)"
        if inspection.status != .ready {
            lastVaultHealthStatus = inspection.status
        }
        guard forcePost || lastReportedVaultHealthKey != healthKey else { return false }
        let body: [String: Any] = [
            "vault_cohort_digest": vaultCohortDigest,
            "status": inspection.status.rawValue,
            "unsigned_standard_workspace": isUnsignedStandardWorkspace,
            "colliding_profiles": collisions,
        ]
        do {
            _ = try await apiJSON("/internal/live/v2/speaker-local/vault-health", method: "POST", body: body)
            lastReportedVaultHealthKey = healthKey
            lastVaultHealthStatus = inspection.status
            onMeetingUpdated("")
            return false
        } catch CoordinatorHTTPFailure.conflictOrNotFound(_) {
            lastReportedVaultHealthKey = healthKey
            lastVaultHealthStatus = inspection.status
            return false
        } catch CoordinatorHTTPFailure.httpStatus(let code) where (400..<500).contains(code) {
            lastReportedVaultHealthKey = healthKey
            lastVaultHealthStatus = inspection.status
            return false
        } catch {
            // Transient timeout/5xx: keep lastVaultHealthStatus as-is so next tick retries automatically.
            return true
        }
    }

    private func updatePollInterval(hasActiveWork: Bool, featureEnabled: Bool) {
        // Older backends cannot wake the coordinator after a queue commit.
        // Respect both their polling bound and the shorter enabled-idle cap.
        pollIntervalMS = hasActiveWork ? Self.activePollIntervalMS : min(
            Self.nextIdlePollIntervalMS(currentMS: pollIntervalMS, featureEnabled: featureEnabled),
            idlePollLimitMS
        )
    }

    private func tick() async {
        let polledModelGeneration = modelRemovalGeneration
        let polledSession = liveSessionID
        let polledAnalysis = activeWorkerBox
        let polledClaim = activeAnalysisClaimToken
        let polledEnrollment = enrollmentWorker
        var pendingQuery: [URLQueryItem] = []
        if let job = activeAnalysisJobID, let token = polledClaim, !activeAnalysisCancelled {
            pendingQuery = [
                URLQueryItem(name: "heartbeat_job_id", value: job),
                URLQueryItem(name: "claim_token", value: token),
            ]
        }
        pendingQuery.append(URLQueryItem(name: "bounded_voice", value: "1"))
        // A delayed poll may describe an older recording or claim. Never revoke
        // a task launched after that request left the coordinator.
        let queue: [String: Any]
        do {
            queue = try await apiJSON("/internal/live/v2/speaker-local/pending", queryItems: pendingQuery, timeout: 2.5)
        } catch {
            guard !stopped, !Task.isCancelled else { return }
            let hardRejected: Bool
            if case CoordinatorHTTPFailure.conflictOrNotFound = error {
                hardRejected = true
            } else {
                hardRejected = false
            }
            pollIntervalMS = Self.activePollIntervalMS
            consecutivePendingFailures += 1
            if hardRejected || consecutivePendingFailures >= 3 {
                if let polledAnalysis, polledAnalysis === activeWorkerBox { cancelActiveAnalysis() }
                if let polledEnrollment, polledEnrollment === enrollmentWorker { cancelEnrollment() }
                stopUtilityWorker()
                revokeLocalSession(polledSession, unexpected: !hardRejected)
            }
            return
        }
        guard !stopped, !Task.isCancelled else { return }
        guard let projectID = queue["project_id"] as? String, let ownerID = queue["owner_id"] as? String else {
            pollIntervalMS = Self.activePollIntervalMS
            consecutivePendingFailures += 1
            if consecutivePendingFailures >= 3 {
                if let polledAnalysis, polledAnalysis === activeWorkerBox { cancelActiveAnalysis() }
                if let polledEnrollment, polledEnrollment === enrollmentWorker { cancelEnrollment() }
                stopUtilityWorker()
                revokeLocalSession(polledSession, unexpected: true)
            }
            return
        }
        consecutivePendingFailures = 0
        let enabled = queue["feature_enabled"] as? Bool == true
        // Revocation must take effect before awaiting the unrelated vault inspector/health POST.
        let enrollments = queue["enrollments"] as? [[String: Any]] ?? []
        if let polledEnrollment, polledEnrollment === enrollmentWorker, let key = enrollmentKey,
           !enabled || !enrollments.contains(where: { Self.sampleKey($0) == key }) {
            cancelEnrollment()
        } else if !enabled {
            stopUtilityWorker()
        }
        if let polledAnalysis, polledAnalysis === activeWorkerBox {
            let staleClaim = polledClaim != nil && polledClaim == activeAnalysisClaimToken &&
                (queue["active_analysis_job_id"] as? String != activeAnalysisJobID ||
                 queue["active_claim_token"] as? String != polledClaim)
            if !enabled || staleClaim { cancelActiveAnalysis() }
        }
        if let polledSession, polledSession == liveSessionID, let mid = liveMeetingID, let ep = liveEpoch {
            let sessions = queue["active_live_sessions"] as? [String: [String: Any]]
            if enabled, let remote = sessions?[mid], remote["session_id"] as? String == polledSession {
                syncAnchoredGroupsBySource(remote["anchored_groups"])
                let digest = remote["match_snapshot_digest"] as? String
                let match = remote["match_enabled"] as? Bool == true && digest != nil
                let backedOff = match && !liveSuggestionsAllowed && liveTemplateFailedDigest == digest
                    && (liveTemplateRetryAfter.map { ContinuousClock.now < $0 } ?? false)
                let needsReload = (!match && liveMatchEnabled)
                    || (match && (!liveMatchEnabled || !liveSuggestionsAllowed))
                    || (match && digest != liveMatchSnapshotDigest)
                if !backedOff && needsReload {
                    scheduleTemplates(meetingID: mid, epoch: ep, sessionID: polledSession,
                                      expectedDigest: match ? digest : nil, enabled: match)
                }
            } else {
                revokeLocalSession(polledSession)
            }
        }

        // A wake during /pending supersedes the returned queue. waitOrSleep consumes
        // that wake immediately, so fetch fresh work before granting any new inference.
        guard !wakePending else { return }
        // Sync global SpeakerVault health and template collision status BEFORE checking SpeakerModelManager.isInstalled()
        // so Settings -> Speaker Recognition surfaces broken/colliding vaults even before starting a meeting.
        let globalActiveSamples = queue["active_samples"] as? [[String: Any]] ?? []
        var vaultHealthRetryNeeded = false
        if enabled, let vDigest = queue["vault_cohort_digest"] as? String {
            let serverSyncNeeded = (queue["reported_vault_cohort_digest"] as? String != vDigest)
            if (serverSyncNeeded || lastVaultHealthStatus != .ready), !globalActiveSamples.isEmpty {
                let inspection = await store.inspectActiveTemplates(
                    projectID: projectID,
                    ownerID: ownerID,
                    activeSamples: globalActiveSamples
                )
                if !stopped && !Task.isCancelled {
                    vaultHealthRetryNeeded = await reportVaultHealthIfNeeded(
                        vaultCohortDigest: vDigest,
                        inspection: inspection,
                        forcePost: serverSyncNeeded
                    )
                }
            }
        } else {
            lastReportedVaultHealthKey = nil
            lastVaultHealthStatus = .ready
        }

        guard !stopped, !Task.isCancelled else { return }
        let removals = queue["removals"] as? [[String: Any]] ?? []
        if removalTask == nil, !removals.isEmpty {
            removalTask = Task {
                await processRemovals(removals, projectID: projectID, ownerID: ownerID)
                removalTask = nil
            }
        }
        let analyses = queue["analyses"] as? [[String: Any]] ?? []
        let hasActiveWork = liveSessionID != nil
            || activeAnalysisTask != nil
            || enrollmentTask != nil
            || removalTask != nil
            || templateTask != nil
            || (enabled && (!enrollments.isEmpty || !analyses.isEmpty))
            || !removals.isEmpty
            || wakePending
            || lastVaultHealthStatus != .ready
            || vaultHealthRetryNeeded
        updatePollInterval(hasActiveWork: hasActiveWork, featureEnabled: enabled)
        guard enabled, !wakePending, polledModelGeneration == modelRemovalGeneration,
              await SpeakerModelManager.shared.isInstalled(), !testingVoices, !stopped, !Task.isCancelled,
              !wakePending, polledModelGeneration == modelRemovalGeneration else { return }
        let modelDir = SpeakerModelManager.shared.modelDirectoryURL.path
        if enrollmentTask == nil, polledEnrollment == nil {
            for item in enrollments {
                guard let key = Self.sampleKey(item) else { continue }
                if let next = sampleNextRetryAt[key], ContinuousClock.now < next { continue }
                let worker = ActiveWorkerBox()
                enrollmentWorker = worker
                enrollmentKey = key
                enrollmentTask = Task {
                    await enroll(item, key: key, worker: worker, projectID: projectID, ownerID: ownerID,
                                 modelDir: modelDir, activeSamples: globalActiveSamples)
                    if worker === enrollmentWorker {
                        enrollmentWorker = nil
                        enrollmentTask = nil
                        enrollmentKey = nil
                        wake()
                    }
                }
                break
            }
        }
        if activeAnalysisTask == nil, polledAnalysis == nil,
           let first = analyses.first,
           let jobID = first["job_id"] as? String, let meetingID = first["meeting_id"] as? String {
            let worker = ActiveWorkerBox()
            activeWorkerBox = worker
            activeAnalysisCancelled = false
            activeAnalysisTask = Task {
                await runOfflineAnalysis(jobID: jobID, meetingID: meetingID, projectID: projectID,
                                         ownerID: ownerID, modelDir: modelDir, worker: worker)
            }
        }
    }

    private static func sampleKey(_ item: [String: Any]) -> String? {
        guard let id = item["sample_id"] as? String,
              let version = (item["sample_version"] as? NSNumber)?.uint64Value else { return nil }
        return "\(id):\(version)"
    }

    private func processRemovals(_ removals: [[String: Any]], projectID: String, ownerID: String) async {
        for item in removals {
            guard !stopped, !Task.isCancelled else { return }
            guard let sid = item["sample_id"] as? String, let pid = item["profile_id"] as? String,
                  let ver = (item["sample_version"] as? NSNumber)?.uint64Value,
                  let phys = (item["physical_version"] as? NSNumber)?.uint64Value,
                  let key = Self.sampleKey(item) else { continue }
            if let retry = removalNextRetryAt[key], ContinuousClock.now < retry { continue }
            let gen = (item["model_generation"] as? String).flatMap(UUID.init(uuidString:))
                ?? SpeakerModelManifest.productionEmbeddingGeneration
            do {
                let outcome = try await store.eraseEmbedding(projectID: projectID, ownerID: ownerID,
                    profileID: pid, sampleID: sid, version: phys, modelGeneration: gen)
                let encSID = try Self.encodePathSegment(sid)
                _ = try await apiJSON("/internal/live/v2/speaker-local/samples/\(encSID)/receipt",
                                      method: "POST", body: ["sample_version": ver, "outcome": outcome])
                removalAttempts[key] = nil
                removalNextRetryAt[key] = nil
                liveTemplateFailedDigest = nil
                liveTemplateRetryAfter = nil
            } catch {
                removalAttempts[key, default: 0] += 1
                let backoff = min(60, 5 * removalAttempts[key, default: 1])
                removalNextRetryAt[key] = ContinuousClock.now.advanced(by: .seconds(backoff))
            }
        }
    }

    private func sendEnrollmentFailureReceipt(
        base: String,
        key: String,
        version: UInt64,
        message: String,
        conflictProfileID: String? = nil
    ) async {
        var body: [String: Any] = [
            "sample_version": version,
            "outcome": "failed",
            "error": message,
        ]
        if let conflictProfileID {
            body["conflict_profile_id"] = conflictProfileID
        }
        if (try? await apiJSON(base + "/receipt", method: "POST", body: body)) != nil {
            sampleAttempts[key] = nil
            sampleNextRetryAt[key] = nil
            onMeetingUpdated("")
        } else {
            sampleNextRetryAt[key] = ContinuousClock.now.advanced(by: .seconds(4))
        }
    }

    private var liveCuts: [String: CheckedContinuation<Data, Error>] = [:]

    private func finishCut(_ id: String, data: Data?) {
        guard let continuation = liveCuts.removeValue(forKey: id) else { return }
        if let data { continuation.resume(returning: data) }
        else { continuation.resume(throwing: WorkerInvocationError.unavailable) }
    }

    private func liveCut(_ capture: [String: Any], start: Int, end: Int) async throws -> [String: Any] {
        guard let mid = capture["meeting_id"] as? String, mid == liveMeetingID,
              let epoch = capture["epoch"] as? String, epoch == liveEpoch,
              let session = capture["session_id"] as? String, session == liveSessionID,
              let raw = capture["source"] as? String, let source = AudioSourceKind(rawValue: raw),
              let track = liveWorkers[source], track.process.isRunning else { throw WorkerInvocationError.unavailable }
        let id = UUID().uuidString
        let bytes = try JSONSerialization.data(withJSONObject: [
            "cmd": "enroll_window", "request_id": id, "start_ms": start, "end_ms": end,
        ]) + Data([10])
        let handle = track.stdinHandle
        let data: Data = try await withCheckedThrowingContinuation { continuation in
            liveCuts[id] = continuation
            track.writes.async { [weak self] in
                do { try handle.write(contentsOf: bytes) }
                catch { Task { await self?.finishCut(id, data: nil) } }
            }
            Task { [weak self] in
                try? await Task.sleep(for: .seconds(12))
                await self?.finishCut(id, data: nil)
            }
        }
        guard session == liveSessionID, epoch == liveEpoch, mid == liveMeetingID,
              liveWorkers[source] === track,
              let result = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw WorkerInvocationError.unavailable
        }
        if let code = result["error"] as? String {
            throw WorkerInvocationError.workerFailed(exitCode: 69, errorCode: code)
        }
        return result
    }

    private func enroll(_ item: [String: Any], key: String, worker: ActiveWorkerBox,
                        projectID: String, ownerID: String, modelDir: String,
                        activeSamples: [[String: Any]]) async {
        guard let sid = item["sample_id"] as? String, let pid = item["profile_id"] as? String,
              let ver = (item["sample_version"] as? NSNumber)?.uint64Value,
              let startMS = item["start_ms"] as? Int,
              let endMS = item["end_ms"] as? Int, !worker.wasCancelled,
              let encSID = try? Self.encodePathSegment(sid) else { return }
        let root = item["output_root"] as? String
        let base = "/internal/live/v2/speaker-local/samples/\(encSID)"

        // Pre-worker fast-fail: never run CoreML inference when unsigned Standard Workspace or broken Vault blocks write/cohort check!
        if isUnsignedStandardWorkspace {
            await sendEnrollmentFailureReceipt(
                base: base,
                key: key,
                version: ver,
                message: "当前为未签名的本地开发测试包，无法写入正式版钥匙串声纹库；请使用正式签名版本或独立测试状态目录。"
            )
            return
        }
        var preloadedTemplates: [String: [[Float]]] = [:]
        if !activeSamples.isEmpty {
            let check = await store.inspectActiveTemplates(
                projectID: projectID,
                ownerID: ownerID,
                activeSamples: activeSamples,
                bypassBackoff: true
            )
            if !check.complete {
                if check.status == .keyUnavailable && useLoginKeychainUnlock {
                    sampleAttempts[key, default: 0] += 1
                    sampleNextRetryAt[key] = ContinuousClock.now.advanced(by: .seconds(4))
                    if sampleAttempts[key, default: 0] >= 3 {
                        await sendEnrollmentFailureReceipt(
                            base: base,
                            key: key,
                            version: ver,
                            message: "本机钥匙串声纹密钥暂不可读（可能处于锁定或未授权状态），请解锁钥匙串后重试。"
                        )
                    }
                } else {
                    await sendEnrollmentFailureReceipt(
                        base: base,
                        key: key,
                        version: ver,
                        message: "本机加密声纹库缺失或部分已存样本不可读，请先在「设置 → 发言人识别」移除异常样本后重试。"
                    )
                }
                return
            }
            preloadedTemplates = check.templates
        }

        var stagedGeneration: UUID?
        var activating = false
        do {
            let output: [String: Any]
            if let capture = item["live_capture"] as? [String: Any] {
                output = try await liveCut(capture, start: startMS, end: endMS)
            } else {
                guard let relPath = item["audio_path"] as? String else { return }
                let audioURL = try safeMeetingAudioURL(outputRootPath: root, relativePath: relPath,
                                                       identity: item["audio_identity"])
                output = try await runEmbedCut(payload: [
                    "mode": "embed_cut", "model_dir": modelDir, "audio_path": audioURL.path,
                    "start_ms": startMS, "end_ms": endMS, "bounded": item["bounded"] as? Bool ?? false,
                ], timeoutSeconds: 60, trackBox: worker)
                _ = try safeMeetingAudioURL(outputRootPath: root, relativePath: relPath, identity: item["audio_identity"])
            }
            guard !Task.isCancelled, !worker.wasCancelled else { return }
            guard let raw = output["embedding"] as? [NSNumber], raw.count == 256,
                  let genStr = output["model_generation"] as? String, let gen = UUID(uuidString: genStr),
                  gen == SpeakerModelManifest.productionEmbeddingGeneration else { throw SpeakerVaultError.corrupt }
            let vector = raw.map(\.floatValue)
            guard vector.allSatisfy(\.isFinite), vector.contains(where: { $0 != 0 }) else {
                throw SpeakerVaultError.corrupt
            }

            // Pre-stage cross-profile acoustic collision block (>= 0.60 cosine against another active profile).
            if !preloadedTemplates.isEmpty,
               let conflictPID = SpeakerMatcher.findConflictingProfile(
                   candidate: vector,
                   targetProfileID: pid,
                   templatesByProfile: preloadedTemplates
               ) {
                await sendEnrollmentFailureReceipt(
                    base: base,
                    key: key,
                    version: ver,
                    message: "该片段声纹与另一已存声纹档案高度重合，请核对档案列表后重试。",
                    conflictProfileID: conflictPID
                )
                return
            }

            stagedGeneration = gen
            try await store.storeEmbedding(vector, projectID: projectID, ownerID: ownerID, profileID: pid,
                                           sampleID: sid, version: ver, modelGeneration: gen)
            try Task.checkCancellation()
            guard !worker.wasCancelled else { throw WorkerInvocationError.cancelled }
            activating = true
            let receipt = try await apiJSON(base + "/receipt", method: "POST", body: [
                "sample_version": ver, "outcome": "active", "model_generation": gen.uuidString,
                "voiced_ms": output["voiced_ms"] as? Int ?? 0,
            ])
            guard receipt["state"] as? String == "active" else { throw CoordinatorHTTPFailure.unavailable }
            sampleAttempts[key] = nil
            sampleNextRetryAt[key] = nil
            liveTemplateFailedDigest = nil
            liveTemplateRetryAfter = nil
        } catch {
            if let gen = stagedGeneration {
                // A cancelled URLSession can hide an already committed activation. Resolve
                // in a fresh task so cancellation cannot suppress verification or erasure.
                let status = await Task {
                    let response = try? await apiJSON(
                        base + "/status",
                        queryItems: [URLQueryItem(name: "sample_version", value: String(ver))],
                        timeout: 2
                    )
                    let state = response?["state"] as? String
                    if state == "inactive" || (state == "pending" && !activating) {
                        _ = try? await store.eraseEmbedding(projectID: projectID, ownerID: ownerID,
                            profileID: pid, sampleID: sid, version: ver, modelGeneration: gen)
                    }
                    return state
                }.value
                if status == "active" || status == "inactive" {
                    sampleAttempts[key] = nil
                    sampleNextRetryAt[key] = nil
                    return
                }
                // A pending or unreachable activation can be retried idempotently
                // against this same physical version. Never erase an ambiguous commit.
                if activating || status == nil {
                    sampleNextRetryAt[key] = ContinuousClock.now.advanced(by: .seconds(4))
                    return
                }
            }
            guard !worker.wasCancelled, !Task.isCancelled else { return }

            if item["bounded"] as? Bool == true, stagedGeneration == nil {
                let outcome: String?
                if case WorkerInvocationError.workerFailed(_, let code) = error,
                   code == "multi_speaker_segment" || code == "insufficient_speech" {
                    outcome = "unsuitable"
                } else {
                    outcome = item["live_capture"] == nil ? nil : "await_file"
                }
                if let outcome {
                    do {
                        _ = try await apiJSON(base + "/receipt", method: "POST", body: [
                            "sample_version": ver, "outcome": outcome,
                        ])
                    } catch {
                        sampleNextRetryAt[key] = ContinuousClock.now.advanced(by: .seconds(4))
                    }
                    return
                }
            }
            // Single-attempt fast-fail for deterministic acoustic purity rejections from SpeakerWorker.
            if case WorkerInvocationError.workerFailed(_, let errCode) = error {
                if errCode == "multi_speaker_segment" {
                    await sendEnrollmentFailureReceipt(
                        base: base,
                        key: key,
                        version: ver,
                        message: "所选片段包含多人交替或同时发言，请选择单人连续清晰发言后重试。"
                    )
                    return
                }
                if errCode == "insufficient_speech" {
                    await sendEnrollmentFailureReceipt(
                        base: base,
                        key: key,
                        version: ver,
                        message: "所选片段有效单人语音不足 2 秒，请选择更长且清晰的发言后重试。"
                    )
                    return
                }
            }

            sampleAttempts[key, default: 0] += 1
            sampleNextRetryAt[key] = ContinuousClock.now.advanced(by: .seconds(4))
            if sampleAttempts[key, default: 0] >= 3 {
                let message: String
                if stagedGeneration != nil {
                    if isUnsignedStandardWorkspace {
                        message = "当前为未签名的本地开发测试包，无法写入正式版钥匙串声纹库；请使用正式签名版本或独立测试状态目录。"
                    } else if useLoginKeychainUnlock, (error as? SpeakerVaultError) == .unavailable {
                        message = "本机钥匙串声纹密钥暂不可读（可能处于锁定或未授权状态），请解锁钥匙串后重试。"
                    } else {
                        message = "本机加密声纹库写入未完成，请检查钥匙串与目录权限后重试。"
                    }
                } else {
                    message = "本机声纹提取未通过，请确认所选片段清晰且包含至少 2 秒语音后重试。"
                }
                await sendEnrollmentFailureReceipt(base: base, key: key, version: ver, message: message)
            }
        }
    }

    private func localizedAnalysisError(_ error: Error) -> (message: String, exitCode: Int?, httpStatus: Int?) {
        switch error {
        case WorkerInvocationError.timeout:
            return ("本机发言人分析超时，请稍后重试或检查本机资源占用。", nil, nil)
        case WorkerInvocationError.workerFailed(let code, let errCode):
            if errCode == "model_unavailable" || errCode == "model_unapproved" {
                return ("本机发言人模型未就绪或校验未通过，请在「设置 → 发言人识别」检查或重新安装。", Int(code), nil)
            }
            if errCode == "audio_load_failed" {
                return ("本场录音文件无法读取或已损坏，请确认录音完整后重试。", Int(code), nil)
            }
            return ("本机发言人引擎异常退出（代码 \(code)），请检查模型与录音后重试。", Int(code), nil)
        case CoordinatorHTTPFailure.httpStatus(let status):
            if status == 413 {
                return ("本场发言人分析结果超出接口传输上限，请减少分段后重试。", nil, status)
            }
            return ("本机服务提交分析结果失败（HTTP \(status)），请重试。", nil, status)
        case CoordinatorHTTPFailure.conflictOrNotFound(let status):
            return ("分析任务状态已变化（HTTP \(status)），已保留原有分人状态。", nil, status)
        case SpeakerVaultError.unavailable, SpeakerVaultError.unsafeDirectory:
            return ("本场录音路径不可读或权限异常，请检查录音文件后重试。", nil, nil)
        default:
            return ("本机发言人分析未能完成，请检查模型文件与录音完整性后重试。", nil, nil)
        }
    }

    private func runOfflineAnalysis(jobID: String, meetingID: String, projectID: String, ownerID: String,
                                    modelDir: String, worker: ActiveWorkerBox) async {
        defer {
            activeAnalysisJobID = nil
            activeAnalysisClaimToken = nil
            activeAnalysisMeetingID = nil
            activeAnalysisCancelled = false
            activeAnalysisTask = nil
            activeWorkerBox = nil
        }

        var claimToken: String? = nil
        var stage = "claim"
        let startedAt = DispatchTime.now().uptimeNanoseconds
        guard let encJobID = try? Self.encodePathSegment(jobID) else { return }
        let analyzeBase = "/internal/live/v2/speaker-local/analyze/\(encJobID)"

        do {
            let claim = try await apiJSON(analyzeBase + "/claim", method: "POST", body: [:])
            guard let tok = claim["claim_token"] as? String, !tok.isEmpty,
                  let tracks = claim["tracks"] as? [[String: Any]], !tracks.isEmpty else {
                var failBody: [String: Any] = [
                    "ok": false,
                    "error": "本场没有可供本机分析的已保存音频轨。",
                    "diagnostics": ["stage": "claim"],
                ]
                if let tok = claim["claim_token"] as? String { failBody["claim_token"] = tok }
                _ = try? await apiJSON(analyzeBase + "/complete", method: "POST", body: failBody)
                onMeetingUpdated(meetingID)
                return
            }
            claimToken = tok
            activeAnalysisJobID = jobID
            activeAnalysisClaimToken = tok
            activeAnalysisMeetingID = meetingID
            guard !worker.wasCancelled, !Task.isCancelled else { return }

            let activeSamples = claim["active_samples"] as? [[String: Any]] ?? []
            let matchEnabled = claim["match_enabled"] as? Bool ?? true
            let matchDigest = claim["match_snapshot_digest"] as? String
            let rejectedBySegment = claim["rejected_by_segment"] as? [String: [String]] ?? [:]
            let rawTimeout = Double(claim["timeout_seconds"] as? Int ?? 300)
            let timeoutSeconds = max(300.0, min(1800.0, rawTimeout))

            let templateInspection = matchEnabled
                ? await store.inspectActiveTemplates(projectID: projectID, ownerID: ownerID, activeSamples: activeSamples)
                : VaultTemplateInspection(templates: [:], complete: true, status: .ready)
            if matchEnabled, !activeSamples.isEmpty, let vDigest = claim["vault_cohort_digest"] as? String {
                await reportVaultHealthIfNeeded(vaultCohortDigest: vDigest, inspection: templateInspection)
            }
            let templates = templateInspection.templates
            let templatesComplete = templateInspection.complete

            var allSegmentResults: [[String: Any]] = []
            var embeddingsByGroup: [String: [[Float]]] = [:]
            var normalizedQueries: [String: [Float]] = [:]
            var segmentIDsByGroup: [String: [String]] = [:]
            var nextGroupOffset = 0

            stage = "worker"
            struct PreparedOfflineTrack {
                let index: Int
                let relPath: String
                let trackRoot: String?
                let audioIdentity: Any?
                let source: String
                let trackEpoch: String
                let segmentsCount: Int
                let inputBytes: Data
            }
            struct IndexedTrackWorkerOutput: @unchecked Sendable {
                let index: Int
                let output: [String: Any]
            }

            var preparedTracks: [PreparedOfflineTrack] = []
            preparedTracks.reserveCapacity(tracks.count)
            for (idx, track) in tracks.enumerated() {
                if activeAnalysisCancelled || Task.isCancelled {
                    throw WorkerInvocationError.cancelled
                }
                guard let relPath = track["audio_path"] as? String,
                      let source = track["source"] as? String,
                      let trackEpoch = track["epoch"] as? String,
                      let segs = track["segments"] as? [[String: Any]], !segs.isEmpty else {
                    throw SpeakerVaultError.unavailable
                }
                let trackRoot = track["output_root"] as? String
                let audioIdentity = track["audio_identity"]
                let audioURL = try safeMeetingAudioURL(outputRootPath: trackRoot, relativePath: relPath,
                                                       identity: audioIdentity)
                let inputBytes = try JSONSerialization.data(withJSONObject: [
                    "mode": "analyze_file",
                    "model_dir": modelDir,
                    "audio_path": audioURL.path,
                    "segments": segs,
                    "omit_segment_embeddings": true,
                ] as [String: Any])
                preparedTracks.append(PreparedOfflineTrack(
                    index: idx,
                    relPath: relPath,
                    trackRoot: trackRoot,
                    audioIdentity: audioIdentity,
                    source: source,
                    trackEpoch: trackEpoch,
                    segmentsCount: segs.count,
                    inputBytes: inputBytes
                ))
            }

            guard let workerURL = resolveSpeakerWorkerURL() else {
                throw WorkerInvocationError.unavailable
            }
            let workerEnv = Self.makeWorkerEnvironment(extraKeys: extraWorkerEnvironmentKeys)
            let maxConcurrency = min(preparedTracks.count, Self.maxOfflineTrackConcurrency)
            let launchPayloads: [(index: Int, inputBytes: Data)] = preparedTracks.map { ($0.index, $0.inputBytes) }

            let outputsByTrackIndex: [[String: Any]?] = try await withThrowingTaskGroup(
                of: IndexedTrackWorkerOutput.self,
                returning: [[String: Any]?].self
            ) { group in
                var results = [[String: Any]?](repeating: nil, count: launchPayloads.count)
                var nextLaunch = 0
                for _ in 0..<maxConcurrency {
                    let item = launchPayloads[nextLaunch]
                    nextLaunch += 1
                    group.addTask {
                        let out = try await Self.runWorkerProcess(
                            workerURL: workerURL,
                            workerEnv: workerEnv,
                            inputBytes: item.inputBytes,
                            timeoutSeconds: timeoutSeconds,
                            trackBox: worker
                        )
                        return IndexedTrackWorkerOutput(index: item.index, output: out)
                    }
                }
                while let completed = try await group.next() {
                    results[completed.index] = completed.output
                    if nextLaunch < launchPayloads.count {
                        let item = launchPayloads[nextLaunch]
                        nextLaunch += 1
                        group.addTask {
                            let out = try await Self.runWorkerProcess(
                                workerURL: workerURL,
                                workerEnv: workerEnv,
                                inputBytes: item.inputBytes,
                                timeoutSeconds: timeoutSeconds,
                                trackBox: worker
                            )
                            return IndexedTrackWorkerOutput(index: item.index, output: out)
                        }
                    }
                }
                return results
            }

            guard !worker.wasCancelled, !Task.isCancelled, !activeAnalysisCancelled else { return }

            // Fold per-track results in strict original `tracks` index order so group IDs (`g1`, `g2`, ...),
            // segment ordering, and normalizedQueries remain 100% byte-for-byte identical to serial execution.
            for prepared in preparedTracks {
                _ = try safeMeetingAudioURL(outputRootPath: prepared.trackRoot, relativePath: prepared.relPath,
                                            identity: prepared.audioIdentity)
                guard let workerOut = outputsByTrackIndex[prepared.index],
                      let outSegs = workerOut["segments"] as? [[String: Any]],
                      outSegs.count == prepared.segmentsCount else {
                    throw WorkerInvocationError.workerFailed(exitCode: 0, errorCode: "incomplete_output")
                }
                let workerGroupQueries = workerOut["group_queries"] as? [String: [NSNumber]]
                var localGroupMap: [String: String] = [:]
                for row in outSegs {
                    guard let segID = row["segment_id"] as? String,
                          let quality = row["quality"] as? String else {
                        throw WorkerInvocationError.workerFailed(exitCode: 0, errorCode: "malformed_segment")
                    }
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
                    if let gid = globalGroup {
                        segmentIDsByGroup[gid, default: []].append(segID)
                        if workerGroupQueries == nil,
                           let nums = row["embedding"] as? [NSNumber], nums.count == 256 {
                            embeddingsByGroup[gid, default: []].append(nums.map(\.floatValue))
                        }
                    }
                    var item: [String: Any] = [
                        "segment_id": segID,
                        "epoch": prepared.trackEpoch,
                        "source": prepared.source,
                        "quality": quality,
                        "voiced_ms": voicedMS,
                    ]
                    if let gid = globalGroup { item["group"] = gid }
                    if let elig = row["enroll_eligible"] as? Bool { item["enroll_eligible"] = elig }
                    allSegmentResults.append(item)
                }
                if let workerGroupQueries {
                    for (rawGroup, globalGroup) in localGroupMap {
                        if let nums = workerGroupQueries[rawGroup], nums.count == 256 {
                            normalizedQueries[globalGroup] = nums.map(\.floatValue)
                        }
                    }
                }
            }

            if activeAnalysisCancelled || Task.isCancelled {
                return
            }

            // Score each speaker group locally ONLY if full vault decrypted cleanly (G4), respecting span-inherited rejections (G5).
            stage = "match"
            var groupSuggestions: [String: [String: Any]] = [:]
            if matchEnabled && templatesComplete && !templates.isEmpty {
                for (gid, segmentIDs) in segmentIDsByGroup {
                    var rejected = Set<String>()
                    for sid in segmentIDs {
                        if let pids = rejectedBySegment[sid] {
                            rejected.formUnion(pids)
                        }
                    }
                    let match: SpeakerMatcher.LocalSuggestionMatch?
                    if let query = normalizedQueries[gid] {
                        match = SpeakerMatcher.matchLocalEmbedding(
                            normalizedQuery: query, templatesByProfile: templates, rejectedProfileIDs: rejected
                        )
                    } else if let vecs = embeddingsByGroup[gid] {
                        // Older workers return one raw embedding per eligible segment.
                        match = SpeakerMatcher.matchLocalEmbedding(
                            queries: vecs, templatesByProfile: templates, rejectedProfileIDs: rejected
                        )
                    } else {
                        continue
                    }
                    if let match {
                        groupSuggestions[gid] = [
                            "profile_id": match.profileID,
                            "confidence_band": match.confidenceBand,
                        ]
                    }
                }
            }

            stage = "complete"
            let engineMS = Int((DispatchTime.now().uptimeNanoseconds - startedAt) / 1_000_000)
            var completeBody: [String: Any] = [
                "ok": true,
                "claim_token": tok,
                "segments": allSegmentResults,
                "group_suggestions": groupSuggestions,
                "diagnostics": [
                    "engine_ms": engineMS,
                    "exit_code": 0,
                    "stage": "complete",
                ] as [String: Any],
            ]
            if matchEnabled && templatesComplete, let matchDigest {
                completeBody["used_match_snapshot_digest"] = matchDigest
            }
            if let encoded = try? JSONSerialization.data(withJSONObject: completeBody) {
                var diag = completeBody["diagnostics"] as? [String: Any] ?? [:]
                diag["payload_bytes"] = encoded.count
                completeBody["diagnostics"] = diag
            }

            guard !worker.wasCancelled, !Task.isCancelled else { return }
            // Post completion with 1 idempotent retry on transient transport error (same claim_token).
            do {
                _ = try await apiJSON(analyzeBase + "/complete", method: "POST", body: completeBody)
            } catch CoordinatorHTTPFailure.conflictOrNotFound(_) {
                // Job cancelled/expired/reclaimed concurrently.
            } catch {
                if !activeAnalysisCancelled && !Task.isCancelled {
                    try await Task.sleep(for: .milliseconds(400))
                    guard !worker.wasCancelled else { return }
                    _ = try await apiJSON(analyzeBase + "/complete", method: "POST", body: completeBody)
                }
            }
            onMeetingUpdated(meetingID)
        } catch WorkerInvocationError.cancelled {
            // Fast-lane revocation/disable already reset backend job state; exit quietly without overwriting idle -> failed.
            return
        } catch {
            if activeAnalysisCancelled || Task.isCancelled { return }
            let engineMS = Int((DispatchTime.now().uptimeNanoseconds - startedAt) / 1_000_000)
            let (msg, exitCode, httpStatus) = localizedAnalysisError(error)
            var diag: [String: Any] = [
                "engine_ms": engineMS,
                "stage": stage,
            ]
            if let exitCode { diag["exit_code"] = exitCode }
            if let httpStatus { diag["http_status"] = httpStatus }
            var failBody: [String: Any] = [
                "ok": false,
                "error": msg,
                "diagnostics": diag,
            ]
            if let claimToken { failBody["claim_token"] = claimToken }
            _ = try? await apiJSON(analyzeBase + "/complete", method: "POST", body: failBody)
            onMeetingUpdated(meetingID)
        }
    }

    // MARK: - Live Meeting Diarization & Suggestions

    private func scheduleTemplates(meetingID: String, epoch: String, sessionID: String,
                                   expectedDigest: String?, enabled: Bool) {
        templateTask?.cancel()
        templateTask = nil
        templateGeneration &+= 1
        let generation = templateGeneration
        liveTemplatesCache = [:]
        liveTemplatesComplete = false
        liveMatchSnapshotDigest = expectedDigest
        liveMatchEnabled = enabled
        liveSuggestionsAllowed = enabled
        if !enabled {
            Task { await store.clearTemplateSession() }
            for worker in liveWorkers.values {
                worker.embeddingsByGroup.removeAll()
                worker.needsRescoreGroups.removeAll()
            }
            return
        }
        templateTask = Task {
            defer {
                if generation == templateGeneration {
                    templateTask = nil
                }
            }
            let resolvedConfig: [String: Any]?
            if let encMid = try? Self.encodePathSegment(meetingID) {
                resolvedConfig = try? await apiJSON(
                    "/internal/live/v2/meetings/\(encMid)/speaker-local/live-config",
                    queryItems: [URLQueryItem(name: "capture_epoch", value: epoch)]
                )
            } else {
                resolvedConfig = nil
            }
            guard generation == templateGeneration, sessionID == liveSessionID, !Task.isCancelled else { return }
            if let resolvedConfig {
                syncAnchoredGroupsBySource(resolvedConfig["anchored_groups"])
            }
            guard let config = resolvedConfig, config["enabled"] as? Bool == true, config["live_session_id"] as? String == sessionID,
                  config["match_enabled"] as? Bool == true, let digest = config["match_snapshot_digest"] as? String,
                  expectedDigest == nil || expectedDigest == digest,
                  let projectID = config["project_id"] as? String, let ownerID = config["owner_id"] as? String,
                  let samples = config["active_samples"] as? [[String: Any]] else {
                liveMatchEnabled = false
                liveSuggestionsAllowed = false
                liveMatchSnapshotDigest = nil
                for worker in liveWorkers.values {
                    worker.embeddingsByGroup.removeAll()
                    worker.needsRescoreGroups.removeAll()
                }
                return
            }
            liveMatchEnabled = true
            liveMatchSnapshotDigest = digest
            let inspection = await store.inspectActiveTemplates(projectID: projectID, ownerID: ownerID, activeSamples: samples)
            guard generation == templateGeneration, liveSessionID == sessionID, !Task.isCancelled else { return }
            if !samples.isEmpty, let vDigest = config["vault_cohort_digest"] as? String {
                await reportVaultHealthIfNeeded(vaultCohortDigest: vDigest, inspection: inspection)
                guard generation == templateGeneration, liveSessionID == sessionID, !Task.isCancelled else { return }
            }
            liveSuggestionsAllowed = inspection.complete
            liveTemplatesCache = inspection.templates
            liveTemplatesComplete = inspection.complete
            liveMatchSnapshotDigest = inspection.complete ? digest : nil
            if inspection.complete {
                liveTemplateFailedDigest = nil
                liveTemplateRetryAfter = nil
            } else {
                liveTemplateFailedDigest = digest
                liveTemplateRetryAfter = ContinuousClock.now.advanced(by: .seconds(15))
            }
        }
    }

    /// Registration already authorized this ID. This operation performs no HTTP or keychain I/O.
    func adoptLiveSession(meetingID: String, epoch: String, sessionID: String) {
        guard !stopped, !Task.isCancelled, AudioCore.isValidSpeakerSessionID(sessionID),
              sessionID != liveSessionID else { return }
        stopLiveSession()
        consecutivePendingFailures = 0
        liveMeetingID = meetingID
        liveEpoch = epoch
        liveSessionID = sessionID
        liveSessionState = .starting
        if pollIntervalMS > Self.activePollIntervalMS { wake() }
        scheduleTemplates(meetingID: meetingID, epoch: epoch, sessionID: sessionID,
                          expectedDigest: nil, enabled: true)
    }

    /// Only a mid-recording opt-in needs a new grant. The helper must then attest its actual frame floors.
    func enableDuringCapture(meetingID: String, epoch: String) async -> String? {
        guard !stopped, !Task.isCancelled, workerAvailable() else { return nil }
        allocationGeneration &+= 1
        let generation = allocationGeneration
        guard await SpeakerModelManager.shared.isInstalled(), !Task.isCancelled,
              !stopped, generation == allocationGeneration else {
            return nil
        }
        guard let encMid = try? Self.encodePathSegment(meetingID),
              let config = try? await apiJSON(
                  "/internal/live/v2/meetings/\(encMid)/speaker-local/live-config",
                  queryItems: [
                      URLQueryItem(name: "allocate_session", value: "1"),
                      URLQueryItem(name: "capture_epoch", value: epoch),
                  ]
              ),
              config["enabled"] as? Bool == true,
              let sid = config["live_session_id"] as? String, AudioCore.isValidSpeakerSessionID(sid) else { return nil }
        guard !Task.isCancelled, !stopped, generation == allocationGeneration else {
            if sid != liveSessionID {
                Task { await closeGrant(meetingID: meetingID, epoch: epoch, sessionID: sid) }
            }
            return nil
        }
        adoptLiveSession(meetingID: meetingID, epoch: epoch, sessionID: sid)
        return sid
    }

    func recordBoundary(meetingID: String, epoch: String, sessionID: String, frames: [String: UInt64]) async -> Bool {
        guard liveMeetingID == meetingID, liveEpoch == epoch, liveSessionID == sessionID, !frames.isEmpty,
              let encMid = try? Self.encodePathSegment(meetingID) else { return false }
        let path = "/internal/live/v2/meetings/\(encMid)/speaker-local/live-boundary"
        let response = try? await apiJSON(path, method: "POST", body: [
            "capture_epoch": epoch, "live_session_id": sessionID, "authorized_start_frames": frames,
        ])
        return !Task.isCancelled && sessionID == liveSessionID && response?["accepted"] as? Bool == true
    }

    private func closeGrant(meetingID: String, epoch: String, sessionID: String) async {
        guard let encMid = try? Self.encodePathSegment(meetingID) else { return }
        let path = "/internal/live/v2/meetings/\(encMid)/speaker-local/live-boundary"
        _ = try? await apiJSON(path, method: "POST",
                               body: ["capture_epoch": epoch, "live_session_id": sessionID], timeout: 2)
    }

    private struct StartedLiveTrack: @unchecked Sendable {
        let source: AudioSourceKind
        let process: Process
        let stdinHandle: FileHandle
        let stdoutHandle: FileHandle
        let socketDir: URL
        let socketPath: String
    }

    private func registerStartingLiveWorker(
        _ proc: Process,
        for source: AudioSourceKind,
        attachmentID: UUID,
        meetingID: String,
        epoch: String,
        sessionID: String
    ) -> Bool {
        guard !stopped, !Task.isCancelled, liveAttachmentID == attachmentID,
              liveMeetingID == meetingID, liveEpoch == epoch,
              liveSessionID == sessionID, liveSessionState == .starting else {
            if proc.isRunning { proc.terminate() }
            return false
        }
        startingWorkers[source] = proc
        return true
    }

    private func unregisterStartingLiveWorker(_ proc: Process, for source: AudioSourceKind) {
        if startingWorkers[source] === proc {
            startingWorkers[source] = nil
        }
    }

    /// Spawns SpeakerWorker(s) concurrently off the audio capture critical path and drains any segments queued while starting.
    func attachLiveSession(
        meetingID: String,
        epoch: String,
        sessionID: String,
        sources: [AudioSourceKind],
        helperPID: Int32,
        authorizedStartFrames: [String: UInt64] = [:]
    ) async -> [SpeakerLiveTrackTarget] {
        // The session remains .starting until helper acknowledgement. Reserve this
        // attachment before the first suspension, including the check for installed models.
        guard !stopped, !Task.isCancelled, liveAttachmentID == nil, liveWorkers.isEmpty,
              liveMeetingID == meetingID, liveEpoch == epoch, liveSessionID == sessionID,
              liveSessionState == .starting else { return [] }
        let attachmentID = UUID()
        liveAttachmentID = attachmentID
        defer {
            if liveAttachmentID == attachmentID { liveAttachmentID = nil }
        }
        guard await SpeakerModelManager.shared.isInstalled(), liveAttachmentID == attachmentID,
              !Task.isCancelled, liveSessionState == .starting,
              let workerURL = resolveSpeakerWorkerURL() else { return [] }
        expectedSources = Set(sources)
        let modelDir = SpeakerModelManager.shared.modelDirectoryURL.path
        let workerEnv = Self.makeWorkerEnvironment(extraKeys: extraWorkerEnvironmentKeys)
        let hostPID = Int32(getpid())

        var validSources: [AudioSourceKind] = []
        var seenSources: Set<AudioSourceKind> = []
        for source in sources where (source == .microphone || source == .system) && seenSources.insert(source).inserted {
            validSources.append(source)
        }

        let startedByOrder: [(Int, StartedLiveTrack)] = await withTaskGroup(
            of: (Int, StartedLiveTrack?).self,
            returning: [(Int, StartedLiveTrack)].self
        ) { group in
            for (orderIdx, source) in validSources.enumerated() {
                let authFrame = authorizedStartFrames[source.rawValue] ?? 0
                group.addTask {
                    guard !Task.isCancelled else { return (orderIdx, nil) }
                    var tmpl = Array("/private/tmp/vera-spk-live-XXXXXX".utf8CString)
                    guard mkdtemp(&tmpl) != nil else { return (orderIdx, nil) }
                    let sockDir = URL(fileURLWithPath: String(cString: tmpl), isDirectory: true)
                    try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: sockDir.path)
                    let sockPath = sockDir.appendingPathComponent("capture.sock").path

                    let proc = Process()
                    let stdinPipe = Pipe()
                    let stdoutPipe = Pipe()
                    proc.executableURL = workerURL
                    proc.arguments = ["--production-mode", "--live-session"]
                    proc.environment = workerEnv
                    proc.standardInput = stdinPipe
                    proc.standardOutput = stdoutPipe
                    proc.standardError = FileHandle.nullDevice

                    do {
                        try proc.run()
                        let registered = await self.registerStartingLiveWorker(
                            proc, for: source, attachmentID: attachmentID,
                            meetingID: meetingID, epoch: epoch, sessionID: sessionID
                        )
                        guard registered else {
                            if proc.isRunning { proc.terminate() }
                            try? FileManager.default.removeItem(at: sockDir)
                            return (orderIdx, nil)
                        }

                        let initObj: [String: Any] = [
                            "mode": "live_session",
                            "model_dir": modelDir,
                            "capture_socket": sockPath,
                            "host_pid": hostPID,
                            "source_pid": helperPID,
                            "authorized_start_frame": NSNumber(value: authFrame),
                        ]
                        let initLine = try JSONSerialization.data(withJSONObject: initObj) + Data([10])
                        try stdinPipe.fileHandleForWriting.write(contentsOf: initLine)

                        // Wait up to 10s for SpeakerWorker CoreML cold-start ready line off the actor.
                        let readyOK: Bool = await withTaskCancellationHandler {
                            await withCheckedContinuation { cont in
                                DispatchQueue.global(qos: .utility).async {
                                    let fh = stdoutPipe.fileHandleForReading
                                    var buf = Data()
                                    let deadline = Date().addingTimeInterval(10.0)
                                    while Date() < deadline {
                                        var pfd = pollfd(fd: fh.fileDescriptor, events: Int16(POLLIN), revents: 0)
                                        if poll(&pfd, 1, 50) > 0 {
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
                                        } else if !proc.isRunning {
                                            break
                                        }
                                    }
                                    cont.resume(returning: false)
                                }
                            }
                        } onCancel: {
                            if proc.isRunning { proc.terminate() }
                        }

                        guard readyOK, proc.isRunning, !Task.isCancelled else {
                            if proc.isRunning { proc.terminate() }
                            await self.unregisterStartingLiveWorker(proc, for: source)
                            try? FileManager.default.removeItem(at: sockDir)
                            return (orderIdx, nil)
                        }

                        let track = StartedLiveTrack(
                            source: source,
                            process: proc,
                            stdinHandle: stdinPipe.fileHandleForWriting,
                            stdoutHandle: stdoutPipe.fileHandleForReading,
                            socketDir: sockDir,
                            socketPath: sockPath
                        )
                        return (orderIdx, track)
                    } catch {
                        if proc.isRunning { proc.terminate() }
                        await self.unregisterStartingLiveWorker(proc, for: source)
                        try? FileManager.default.removeItem(at: sockDir)
                        return (orderIdx, nil)
                    }
                }
            }

            var collected: [(Int, StartedLiveTrack)] = []
            for await (orderIdx, maybeTrack) in group {
                if let track = maybeTrack {
                    collected.append((orderIdx, track))
                }
            }
            return collected.sorted { $0.0 < $1.0 }
        }

        // Re-verify session wasn't stopped, switched, or cancelled while CoreML initialized in parallel!
        guard !stopped, !Task.isCancelled, liveAttachmentID == attachmentID,
              liveMeetingID == meetingID, liveEpoch == epoch,
              liveSessionID == sessionID, liveSessionState == .starting else {
            for (_, item) in startedByOrder {
                unregisterStartingLiveWorker(item.process, for: item.source)
                if item.process.isRunning { item.process.terminate() }
                try? item.stdinHandle.close()
                try? item.stdoutHandle.close()
                try? FileManager.default.removeItem(at: item.socketDir)
            }
            return []
        }

        var targets: [SpeakerLiveTrackTarget] = []
        for (_, item) in startedByOrder {
            unregisterStartingLiveWorker(item.process, for: item.source)
            guard item.process.isRunning else {
                try? FileManager.default.removeItem(at: item.socketDir)
                continue
            }
            let source = item.source
            let proc = item.process
            let stdoutHandle = item.stdoutHandle
            let worker = LiveTrackWorker(
                source: source,
                process: proc,
                stdinHandle: item.stdinHandle,
                socketDir: item.socketDir,
                socketPath: item.socketPath
            )
            liveWorkers[source] = worker
            if let initialAnchors = liveAnchoredGroupsBySource[source], !initialAnchors.isEmpty {
                pushAnchoredGroupsIfNeeded(worker: worker, rawAnchors: initialAnchors)
            }
            targets.append(SpeakerLiveTrackTarget(source: source, socketPath: item.socketPath, workerPID: proc.processIdentifier))

            let capturedMeeting = meetingID
            let capturedEpoch = epoch
            let capturedSession = sessionID
            let capturedSource = source
            DispatchQueue.global(qos: .utility).async { [weak self] in
                var splitter = ByteLineSplitter(maxLineBytes: nil, initialCapacity: 8_192)
                while true {
                    let chunk = stdoutHandle.availableData
                    if chunk.isEmpty { break }
                    splitter.append(chunk) { line in
                        if let obj = try? JSONSerialization.jsonObject(with: line) as? [String: Any],
                           let id = obj["request_id"] as? String {
                            let data = Data(line)
                            Task { await self?.finishCut(id, data: data) }
                        } else if let obj = try? JSONSerialization.jsonObject(with: line) as? [String: Any],
                           obj["type"] as? String == "segment_result",
                           let res = obj["result"] as? [String: Any] {
                            Task {
                                await self?.handleLiveSegmentResult(
                                    meetingID: capturedMeeting, epoch: capturedEpoch,
                                    sessionID: capturedSession, source: capturedSource, result: res
                                )
                            }
                        }
                    }
                }
            }
        }

        if targets.isEmpty { liveSessionState = .degraded }
        return targets
    }

    func acknowledgeLiveTracks(sessionID: String, sources: Set<AudioSourceKind>) {
        guard liveSessionID == sessionID, liveSessionState == .starting,
              !expectedSources.isEmpty, expectedSources == sources,
              sources.allSatisfy({ liveWorkers[$0]?.process.isRunning == true }) else { return }
        liveSessionState = .running
        let queued = pendingLiveSegments
        pendingLiveSegments = []
        for item in queued where latestRequests[item.segmentID]?.requestID == item.requestID {
            dispatchClassifyToWorker(item)
        }
    }

    private func rememberAcceptedSegment(_ item: PendingLiveSegment) {
        let meta = AcceptedLiveSegmentMeta(
            source: item.source,
            startMS: item.startMS,
            endMS: item.endMS,
            revision: item.revision,
            acousticRevision: item.acousticRevision
        )
        let isNew = recentAcceptedSegments[item.segmentID] == nil
        recentAcceptedSegments[item.segmentID] = meta
        if isNew {
            recentAcceptedOrder.append(item.segmentID)
            while recentAcceptedSegments.count > Self.maxRecentAcceptedSegments,
                  recentAcceptedHead < recentAcceptedOrder.count {
                let evicted = recentAcceptedOrder[recentAcceptedHead]
                recentAcceptedHead += 1
                recentAcceptedSegments.removeValue(forKey: evicted)
            }
            if recentAcceptedHead >= 128 {
                recentAcceptedOrder.removeFirst(recentAcceptedHead)
                recentAcceptedHead = 0
            }
        }
    }

    func classifyLiveSegment(meetingID: String, epoch: String, sessionID: String, source: AudioSourceKind,
                             segmentID: String, startMS: Int, endMS: Int, revision: Int, acousticRevision: Int) {
        guard liveMeetingID == meetingID, liveEpoch == epoch, liveSessionID == sessionID,
              liveSessionState == .running || liveSessionState == .starting,
              revision > 0, acousticRevision >= 0, acousticRevision <= revision, startMS >= 0, endMS > startMS else { return }
        maxObservedLiveEndMSBySource[source] = max(maxObservedLiveEndMSBySource[source] ?? 0, endMS)
        if let last = latestRequests[segmentID] {
            guard revision >= last.revision else { return }
            if last.source == source, last.startMS == startMS, last.endMS == endMS,
               last.acousticRevision == acousticRevision { return }
            inFlightLiveMeta[last.requestID] = nil
            liveRetryTasks.removeValue(forKey: last.requestID)?.cancel()
            pendingLiveSegments.removeAll { $0.requestID == last.requestID }
            maskDeferredSegments.removeAll { $0.segmentID == segmentID }
            if let worker = liveWorkers[last.source] {
                for group in worker.embeddingsByGroup.keys {
                    worker.embeddingsByGroup[group]?.removeAll { $0.segmentID == segmentID }
                }
            }
        } else if let prev = recentAcceptedSegments[segmentID] {
            guard revision >= prev.revision else { return }
            if prev.source == source, prev.startMS == startMS, prev.endMS == endMS,
               prev.acousticRevision == acousticRevision { return }
            recentAcceptedSegments.removeValue(forKey: segmentID)
            if let worker = liveWorkers[prev.source] {
                for group in worker.embeddingsByGroup.keys {
                    worker.embeddingsByGroup[group]?.removeAll { $0.segmentID == segmentID }
                }
            }
        }
        let item = PendingLiveSegment(meetingID: meetingID, epoch: epoch, sessionID: sessionID, source: source,
                                      segmentID: segmentID, startMS: startMS, endMS: endMS, revision: revision,
                                      acousticRevision: acousticRevision)
        latestRequests[segmentID] = item
        if liveSessionState == .starting {
            if pendingLiveSegments.count >= 64 {
                latestRequests.removeValue(forKey: pendingLiveSegments.removeFirst().segmentID)
            }
            pendingLiveSegments.append(item)
        } else {
            dispatchClassifyToWorker(item)
        }
    }

    private func dispatchClassifyToWorker(_ item: PendingLiveSegment) {
        guard let worker = liveWorkers[item.source], worker.process.isRunning,
              inFlightLiveMeta.count < 256 else {
            latestRequests[item.segmentID] = nil
            return
        }
        let command: [String: Any] = [
            "cmd": "classify_segment", "request_id": item.requestID, "segment_id": item.segmentID,
            "start_ms": item.startMS, "end_ms": item.endMS, "revision": item.revision,
        ]
        guard let bytes = try? JSONSerialization.data(withJSONObject: command) else { return }
        inFlightLiveMeta[item.requestID] = item
        let handle = worker.stdinHandle
        worker.writes.async { [weak self] in
            do {
                try handle.write(contentsOf: bytes + Data([10]))
            } catch {
                Task { await self?.writeFailed(item) }
            }
        }
    }

    private func writeFailed(_ item: PendingLiveSegment) {
        inFlightLiveMeta[item.requestID] = nil
        if latestRequests[item.segmentID]?.requestID == item.requestID {
            latestRequests[item.segmentID] = nil
        }
    }

    private static func combineGroupEvidence(
        target: [LiveEvidence],
        absorbed: [LiveEvidence],
        current: LiveEvidence?
    ) -> [LiveEvidence] {
        var combined: [LiveEvidence] = []
        var seen = Set<String>()
        func appendUnique(_ list: ArraySlice<LiveEvidence>) {
            for ev in list where seen.insert(ev.segmentID).inserted {
                combined.append(ev)
            }
        }
        if absorbed.isEmpty {
            appendUnique(target.suffix(current == nil ? 12 : 11))
        } else {
            appendUnique(target.suffix(current == nil ? 8 : 7))
            appendUnique(absorbed.suffix(4))
        }
        if let current {
            combined.removeAll { $0.segmentID == current.segmentID }
            combined.append(current)
        }
        if combined.count > 12 {
            combined.removeFirst(combined.count - 12)
        }
        return combined
    }

    private func handleLiveSegmentResult(meetingID: String, epoch: String, sessionID: String,
                                         source: AudioSourceKind, result: [String: Any]) {
        guard liveMeetingID == meetingID, liveEpoch == epoch, liveSessionID == sessionID,
              let worker = liveWorkers[source] else { return }

        // Capture one-shot subcluster merge events BEFORE inFlightLiveMeta lookup so mid-flight
        // acoustic-revision supersession in classifyLiveSegment never loses a worker merge!
        let trackPrefix = (source == .microphone ? "m" : "s")
        if let rawGroup = result["group"] as? String, !rawGroup.isEmpty,
           let mergedRaw = result["merged_from"] as? [String], !mergedRaw.isEmpty {
            let group = "\(trackPrefix)_\(rawGroup)"
            var bucket = worker.pendingMergedGroups[group] ?? []
            for rawOld in mergedRaw where !rawOld.isEmpty {
                let old = "\(trackPrefix)_\(rawOld)"
                guard old != group else { continue }
                bucket.insert(old)
                if let inherited = worker.pendingMergedGroups.removeValue(forKey: old) {
                    bucket.formUnion(inherited.subtracting([group]))
                }
            }
            if !bucket.isEmpty {
                worker.pendingMergedGroups[group] = bucket
            }
        }

        guard let id = result["request_id"] as? String, let item = inFlightLiveMeta[id],
              item.sessionID == sessionID, item.meetingID == meetingID, item.epoch == epoch, item.source == source,
              result["segment_id"] as? String == item.segmentID, result["start_ms"] as? Int == item.startMS,
              result["end_ms"] as? Int == item.endMS, result["revision"] as? Int == item.revision,
              latestRequests[item.segmentID]?.requestID == id,
              let quality = result["quality"] as? String, ["speech", "overlap", "unresolved"].contains(quality) else { return }
        inFlightLiveMeta[id] = nil
        maxObservedLiveEndMSBySource[source] = max(maxObservedLiveEndMSBySource[source] ?? 0, item.endMS)
        if quality != "unresolved" {
            maskDeferredSegments.removeAll { $0.segmentID == item.segmentID }
        } else if result["retryable"] as? Bool == true, !item.postFlushAttempt {
            if liveSessionFlushed {
                maskDeferredSegments.removeAll { $0.segmentID == item.segmentID }
                let postFlushItem = PendingLiveSegment(
                    meetingID: item.meetingID, epoch: item.epoch, sessionID: item.sessionID,
                    source: item.source, segmentID: item.segmentID, startMS: item.startMS,
                    endMS: item.endMS, revision: item.revision, acousticRevision: item.acousticRevision,
                    retryCount: Self.maxLiveRetries, postFlushAttempt: true
                )
                latestRequests[postFlushItem.segmentID] = postFlushItem
                dispatchClassifyToWorker(postFlushItem)
                return
            }
            if item.retryCount < Self.maxLiveRetries, liveSessionState == .running {
                let delayIdx = min(max(0, item.retryCount), Self.liveRetryDelaysMS.count - 1)
                let delayMS = Self.liveRetryDelaysMS[delayIdx]
                let nextItem = PendingLiveSegment(
                    meetingID: item.meetingID, epoch: item.epoch, sessionID: item.sessionID,
                    source: item.source, segmentID: item.segmentID, startMS: item.startMS,
                    endMS: item.endMS, revision: item.revision, acousticRevision: item.acousticRevision,
                    retryCount: item.retryCount + 1, postFlushAttempt: false
                )
                latestRequests[item.segmentID] = nextItem
                liveRetryTasks[nextItem.requestID] = Task {
                    defer { liveRetryTasks[nextItem.requestID] = nil }
                    try? await Task.sleep(for: .milliseconds(delayMS))
                    guard !Task.isCancelled, liveSessionID == nextItem.sessionID,
                          !liveSessionFlushed, liveSessionState == .running,
                          latestRequests[nextItem.segmentID]?.requestID == nextItem.requestID else { return }
                    dispatchClassifyToWorker(nextItem)
                }
                return
            }
            if result["retry_reason"] as? String == "masks_incomplete" {
                let watermarkMS = maxObservedLiveEndMSBySource[source] ?? item.endMS
                maskDeferredSegments.removeAll { existing in
                    let existingWatermarkMS = maxObservedLiveEndMSBySource[existing.source] ?? existing.endMS
                    return existing.segmentID == item.segmentID || (existingWatermarkMS - existing.endMS) > 40_000
                }
                if (watermarkMS - item.endMS) <= 40_000 {
                    maskDeferredSegments.append(item)
                    if maskDeferredSegments.count > 16 {
                        maskDeferredSegments.removeFirst(maskDeferredSegments.count - 16)
                    }
                }
            }
        }
        let priorTail = worker.deliveryTail
        let task = Task {
            _ = await priorTail?.value
            defer { liveDeliveries[id] = nil }
            await deliverLiveResult(item, quality: quality, result: result)
        }
        worker.deliveryTail = task
        liveDeliveries[id] = task
    }

    private func deliverLiveResult(_ item: PendingLiveSegment, quality: String, result: [String: Any]) async {
        guard !Task.isCancelled, liveSessionID == item.sessionID,
              latestRequests[item.segmentID]?.requestID == item.requestID, let worker = liveWorkers[item.source] else { return }
        var body: [String: Any] = [
            "capture_epoch": item.epoch, "live_session_id": item.sessionID,
            "source": item.source.rawValue, "segment_id": item.segmentID,
            "quality": quality, "voiced_ms": result["voiced_ms"] as? Int ?? 0,
            "revision": item.revision, "audio_start_ms": item.startMS, "audio_end_ms": item.endMS,
        ]
        if let elig = result["enroll_eligible"] as? Bool {
            body["enroll_eligible"] = elig
        }
        let templateVersion = templateGeneration
        var evidence: (group: String, sample: LiveEvidence)?
        var sentGroup: String?
        var pendingOld: [String] = []
        var didEvaluateCurrentTemplates = false

        if quality == "speech", let raw = result["group"] as? String, !raw.isEmpty {
            let group = (item.source == .microphone ? "m_" : "s_") + raw
            sentGroup = group
            body["group"] = group
            pendingOld = Array((worker.pendingMergedGroups[group] ?? []).subtracting([group])).sorted()
            if !pendingOld.isEmpty {
                body["merged_groups"] = pendingOld
            }

            var currentSample: LiveEvidence?
            if liveMatchEnabled, let nums = result["embedding"] as? [NSNumber], nums.count == 256 {
                let vector = nums.map(\.floatValue)
                guard vector.allSatisfy(\.isFinite) else { return }
                let ev = LiveEvidence(segmentID: item.segmentID, vector: vector)
                currentSample = ev
                evidence = (group, ev)
            }

            if liveMatchEnabled && (!liveTemplatesComplete || templateTask != nil) && !pendingOld.isEmpty {
                worker.needsRescoreGroups.insert(group)
            }

            if liveMatchEnabled, liveSuggestionsAllowed, liveTemplatesComplete, !liveTemplatesCache.isEmpty,
               let digest = liveMatchSnapshotDigest {
                let targetEv = worker.embeddingsByGroup[group] ?? []
                let absorbedEv = pendingOld.flatMap { worker.embeddingsByGroup[$0] ?? [] }
                let previewQueries = Self.combineGroupEvidence(
                    target: targetEv,
                    absorbed: absorbedEv,
                    current: currentSample
                ).map(\.vector)

                if currentSample != nil || ((!pendingOld.isEmpty || worker.needsRescoreGroups.contains(group)) && !previewQueries.isEmpty) {
                    didEvaluateCurrentTemplates = true
                    if let match = SpeakerMatcher.matchLocalEmbedding(queries: previewQueries,
                                                                      templatesByProfile: liveTemplatesCache) {
                        body["suggested_profile_id"] = match.profileID
                        body["confidence_band"] = match.confidenceBand
                        body["used_match_snapshot_digest"] = digest
                    } else {
                        body["clear_group_suggestion"] = true
                        body["used_match_snapshot_digest"] = digest
                    }
                }
            }
        }
        guard let encMid = try? Self.encodePathSegment(item.meetingID) else { return }
        let path = "/internal/live/v2/meetings/\(encMid)/speaker-local/live-segment"
        let response = try? await apiJSON(path, method: "POST", body: body)
        guard !Task.isCancelled, liveSessionID == item.sessionID else { return }
        guard response?["accepted"] as? Bool == true else {
            if latestRequests[item.segmentID]?.requestID == item.requestID {
                latestRequests[item.segmentID] = nil
            }
            return
        }
        let latestMatch = (latestRequests[item.segmentID]?.requestID == item.requestID)
        if let group = sentGroup {
            if !pendingOld.isEmpty {
                worker.pendingMergedGroups[group]?.subtract(pendingOld)
                if worker.pendingMergedGroups[group]?.isEmpty == true {
                    worker.pendingMergedGroups.removeValue(forKey: group)
                }
            }
            if didEvaluateCurrentTemplates && templateGeneration == templateVersion {
                worker.needsRescoreGroups.remove(group)
            }
            if liveMatchEnabled {
                let appliedOld = (response?["applied_merged_groups"] as? [String]) ?? []
                var absorbedEv: [LiveEvidence] = []
                for old in appliedOld where old != group {
                    if let removed = worker.embeddingsByGroup.removeValue(forKey: old) {
                        absorbedEv.append(contentsOf: removed)
                    }
                }
                let newSample = latestMatch ? evidence?.sample : nil
                if !absorbedEv.isEmpty || newSample != nil {
                    let curTarget = worker.embeddingsByGroup[group] ?? []
                    worker.embeddingsByGroup[group] = Self.combineGroupEvidence(
                        target: curTarget,
                        absorbed: absorbedEv,
                        current: newSample
                    )
                }
            }
        }
        // Evict terminally accepted segments from `latestRequests` so long meetings never leak 8,000+ entries,
        // while keeping `maskDeferredSegments` entries intact for post-flush recovery in `finishLiveSession`.
        if latestMatch && !maskDeferredSegments.contains(where: { $0.requestID == item.requestID }) {
            latestRequests.removeValue(forKey: item.segmentID)
            rememberAcceptedSegment(item)
        }
        if let rawAnchors = response?["anchored_groups"] as? [String] {
            liveAnchoredGroupsBySource[item.source] = rawAnchors
            pushAnchoredGroupsIfNeeded(worker: worker, rawAnchors: rawAnchors)
        }
        onMeetingUpdated(item.meetingID)
    }

    /// Called after capture/finish. Main recording completion never waits on this task.
    func finishLiveSession(sessionID: String) async {
        guard liveSessionID == sessionID, let mid = liveMeetingID, let epoch = liveEpoch else { return }
        // Flush LS-EEND right-context tails on normal stop only (never on consent revocation).
        for worker in liveWorkers.values where worker.process.isRunning {
            let handle = worker.stdinHandle
            worker.writes.async {
                try? handle.write(contentsOf: Data("{\"cmd\":\"flush\"}\n".utf8))
            }
        }
        liveSessionFlushed = true

        let sleepingItems = latestRequests.values.filter { liveRetryTasks[$0.requestID] != nil }
        var bySegment: [String: PendingLiveSegment] = [:]
        for candidate in maskDeferredSegments + sleepingItems {
            guard let current = latestRequests[candidate.segmentID],
                  current.sessionID == sessionID,
                  current.acousticRevision == candidate.acousticRevision,
                  current.revision == candidate.revision else {
                continue
            }
            let watermarkMS = maxObservedLiveEndMSBySource[current.source] ?? current.endMS
            guard (watermarkMS - current.endMS) <= 42_000 else { continue }
            bySegment[current.segmentID] = current
        }
        for task in liveRetryTasks.values { task.cancel() }
        liveRetryTasks.removeAll()
        maskDeferredSegments.removeAll()

        let orderedPostFlush = bySegment.values.sorted { a, b in
            if a.startMS != b.startMS { return a.startMS < b.startMS }
            return a.segmentID < b.segmentID
        }
        for candidate in orderedPostFlush {
            let postFlushItem = PendingLiveSegment(
                meetingID: candidate.meetingID,
                epoch: candidate.epoch,
                sessionID: candidate.sessionID,
                source: candidate.source,
                segmentID: candidate.segmentID,
                startMS: candidate.startMS,
                endMS: candidate.endMS,
                revision: candidate.revision,
                acousticRevision: candidate.acousticRevision,
                retryCount: Self.maxLiveRetries,
                postFlushAttempt: true
            )
            latestRequests[postFlushItem.segmentID] = postFlushItem
            dispatchClassifyToWorker(postFlushItem)
        }

        let deadline = ContinuousClock.now.advanced(by: .milliseconds(2450))
        while liveSessionID == sessionID, !Task.isCancelled, ContinuousClock.now < deadline,
              !pendingLiveSegments.isEmpty || !inFlightLiveMeta.isEmpty || !liveDeliveries.isEmpty || !liveRetryTasks.isEmpty {
            try? await Task.sleep(for: .milliseconds(20))
        }
        guard liveSessionID == sessionID else { return }
        clearLiveSession()
        Task { await closeGrant(meetingID: mid, epoch: epoch, sessionID: sessionID) }
    }

    func stopLiveSession(sessionID: String) {
        guard sessionID == liveSessionID else { return }
        stopLiveSession()
    }

    private func stopLiveSession() {
        if let mid = liveMeetingID, let ep = liveEpoch, let sid = liveSessionID {
            Task { await closeGrant(meetingID: mid, epoch: ep, sessionID: sid) }
        }
        clearLiveSession()
    }

    private func clearLiveSession() {
        for id in Array(liveCuts.keys) { finishCut(id, data: nil) }
        allocationGeneration &+= 1
        templateTask?.cancel()
        templateTask = nil
        Task { await store.clearTemplateSession() }
        templateGeneration &+= 1
        liveMeetingID = nil
        liveEpoch = nil
        liveSessionID = nil
        liveAttachmentID = nil
        liveSessionState = .inactive
        liveTemplatesCache = [:]
        liveTemplatesComplete = false
        liveMatchSnapshotDigest = nil
        liveMatchEnabled = false
        liveSuggestionsAllowed = false
        liveTemplateFailedDigest = nil
        liveTemplateRetryAfter = nil
        liveAnchoredGroupsBySource = [:]
        pendingLiveSegments = []
        latestRequests = [:]
        recentAcceptedSegments = [:]
        recentAcceptedOrder = []
        recentAcceptedHead = 0
        inFlightLiveMeta = [:]
        expectedSources = []
        liveSessionFlushed = false
        maskDeferredSegments = []
        maxObservedLiveEndMSBySource = [:]
        for task in liveDeliveries.values { task.cancel() }
        liveDeliveries.removeAll()
        for task in liveRetryTasks.values { task.cancel() }
        liveRetryTasks.removeAll()
        for process in startingWorkers.values where process.isRunning { process.terminate() }
        startingWorkers.removeAll()
        for worker in liveWorkers.values {
            worker.deliveryTail?.cancel()
            worker.deliveryTail = nil
            let handle = worker.stdinHandle
            worker.writes.async {
                try? handle.write(contentsOf: Data("{\"cmd\":\"stop\"}\n".utf8))
                try? handle.close()
            }
            if worker.process.isRunning { worker.process.terminate() }
            try? FileManager.default.removeItem(at: worker.socketDir)
        }
        liveWorkers.removeAll()
    }

    func stopForModelRemoval() {
        modelRemovalGeneration &+= 1
        stopLiveSession()
        cancelActiveAnalysis()
        cancelEnrollment()
    }

    func shutdown() {
        stopped = true
        lastReportedVaultHealthKey = nil
        lastVaultHealthStatus = .ready
        wake()
        stopLiveSession()
        cancelActiveAnalysis()
        cancelEnrollment()
        removalTask?.cancel()
    }
}
