import CryptoKit
import Darwin
import Foundation
import LocalAuthentication
import Security

enum SpeakerVaultError: Error {
    case unavailable, unauthorized, unsafeDirectory, corrupt, conflict
}

protocol SpeakerMasterKeyProvider {
    func create(domain: UUID) throws -> SymmetricKey
    func read(domain: UUID) throws -> SymmetricKey
    func delete(domain: UUID) throws
}

struct SpeakerFileIdentity: Codable, Equatable {
    let device: Int32
    let inode: UInt64

    init(device: Int32, inode: UInt64) {
        self.device = device
        self.inode = inode
    }

    init(_ info: stat) {
        device = info.st_dev
        inode = info.st_ino
    }
}

/// Persist the chosen file and its identity in the trusted host manifest.
/// Changing the system default cannot redirect a bound item's repair or erase.
struct SpeakerKeychainTarget: Codable, Equatable {
    let path: String
    let identity: SpeakerFileIdentity

    init(path: String) throws {
        var info = stat()
        guard path.hasPrefix("/"), !path.utf8.contains(0),
              lstat(path, &info) == 0, info.st_mode & S_IFMT == S_IFREG,
              info.st_uid == geteuid(), info.st_nlink == 1 else { throw SpeakerVaultError.unavailable }
        self.path = path
        self.identity = SpeakerFileIdentity(info)
    }

    func verify() throws {
        guard try Self(path:path) == self else { throw SpeakerVaultError.unavailable }
    }
}

/// Only DesktopHost can bind the explicitly selected file-Keychain target.
/// There is no production-created instance until signed upgrade tests pass.
struct FileKeychainSpeakerKeys: SpeakerMasterKeyProvider {
    let target: SpeakerKeychainTarget
    let service: String
    let unlock: ((SecKeychain) throws -> Void)?

    init(target: SpeakerKeychainTarget,
         service: String = "com.zsjh.workbench.speaker-vault.v1",
         unlock: ((SecKeychain) throws -> Void)? = nil) {
        self.target = target
        self.service = service
        self.unlock = unlock
    }

    private func query(_ domain: UUID) -> [CFString: Any] {
        let context = LAContext()
        context.interactionNotAllowed = true
        return [kSecClass: kSecClassGenericPassword, kSecAttrService: service,
                kSecAttrAccount: domain.uuidString, kSecAttrSynchronizable: false,
                kSecUseAuthenticationContext: context]
    }
    private func keychain() throws -> SecKeychain {
        try target.verify()
        var selected: SecKeychain?
        guard SecKeychainOpen(target.path, &selected) == errSecSuccess, let selected else {
            throw SpeakerVaultError.unavailable
        }
        var length = UInt32(PATH_MAX)
        var bytes = [CChar](repeating: 0, count: Int(length))
        guard SecKeychainGetPath(selected, &length, &bytes) == errSecSuccess,
              String(cString:bytes) == target.path else { throw SpeakerVaultError.unavailable }
        if let unlock { try unlock(selected) }
        try target.verify()
        return selected
    }
    private func lookup(_ domain: UUID) throws -> [CFString: Any] {
        var q = query(domain)
        q[kSecMatchSearchList] = [try keychain()]
        return q
    }
    func create(domain: UUID) throws -> SymmetricKey {
        let key = SymmetricKey(size: .bits256)
        var q = query(domain)
        q[kSecUseKeychain] = try keychain()
        q[kSecValueData] = key.withUnsafeBytes { Data($0) }
        guard SecItemAdd(q as CFDictionary, nil) == errSecSuccess else { throw SpeakerVaultError.unavailable }
        // macOS securityd atomically rewrites the file-keychain inode on write;
        // verify the path still resolves to a regular, single-link, uid-owned file on the same device.
        let rewritten = try SpeakerKeychainTarget(path: target.path)
        guard rewritten.identity.device == target.identity.device else { throw SpeakerVaultError.unavailable }
        return key
    }
    func read(domain: UUID) throws -> SymmetricKey {
        var q = try lookup(domain)
        q[kSecReturnData] = true
        q[kSecMatchLimit] = kSecMatchLimitOne
        var result: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &result) == errSecSuccess,
              let data = result as? Data, data.count == 32 else { throw SpeakerVaultError.unavailable }
        try target.verify()
        return SymmetricKey(data: data)
    }
    func delete(domain: UUID) throws {
        let status = SecItemDelete(try lookup(domain) as CFDictionary)
        let rewritten = try SpeakerKeychainTarget(path: target.path)
        guard rewritten.identity.device == target.identity.device else { throw SpeakerVaultError.unavailable }
        // Only an explicit success proves a file-Keychain item was erased.
        // Missing in this target is not evidence of another target's deletion.
        guard status == errSecSuccess else { throw SpeakerVaultError.unavailable }
    }
}

// All IDs are host-provided and opaque. Neither URLs nor names can come from
// a script message. Different immutable generations have different filenames.
struct SpeakerVaultScope: Codable, Equatable {
    let project: UUID
    let owner: UUID
    let domain: UUID
}

struct SpeakerSampleVersion: Codable, Equatable {
    let scope: SpeakerVaultScope
    let profile: UUID
    let source: UUID
    // Opaque ID of the host's pinned model/encoder manifest. Incompatible
    // encoders cannot reinterpret a prior generation's sealed sample.
    let modelGeneration: UUID
    let version: UInt64
    private var stem: String { "\(profile.uuidString).\(source.uuidString).\(modelGeneration.uuidString).\(version)" }
    fileprivate var filename: String { "\(stem).vsc" }
    fileprivate var marker: String { "\(stem).receipt" }
    fileprivate var temporary: String { "\(stem).pending" }
    fileprivate var intent: String { "\(stem).intent" }
    fileprivate var aad: Data {
        Data("vera.speaker.v1|\(scope.project)|\(scope.owner)|\(scope.domain)|\(stem)".utf8)
    }
}

enum SpeakerVaultUse { case stage, read, erase }

/// Run on the host's dedicated serial executor. The durable app ledger owns
/// authorization and activation; these receipts pin which local files it may
/// use. Neither receipt nor ciphertext can restore revoked ledger authority.
final class SpeakerVault {
    enum OpenMode { case create, use, cleanup }
    enum Erasure { case removed, unallocated }
    private struct DirectoryReceipt: Codable, Equatable {
        let scope: SpeakerVaultScope
        let identity: SpeakerFileIdentity
        let keychain: SpeakerKeychainTarget?
    }
    private struct WriteReceipt: Codable, Equatable {
        let ref: SpeakerSampleVersion
        let file: SpeakerFileIdentity
    }
    private struct IntentReceipt: Codable, Equatable {
        let ref: SpeakerSampleVersion
        let directory: SpeakerFileIdentity
    }
    private let scope: SpeakerVaultScope
    private let directory: Int32
    private let parent: Int32
    private let domain: String
    private let identity: SpeakerFileIdentity
    private let mode: OpenMode
    private let synchronizeDirectory: (Int32) -> Int32
    // Cleanup may not read, create or otherwise probe a key (even when injected).
    private let keys: (any SpeakerMasterKeyProvider)?
    private let ownerSessionActive: () -> Bool
    private var invalidated = false
    private let mayUse: (SpeakerSampleVersion, SpeakerVaultUse) -> Bool
    private static let maxSample = 128 * 1024

    init(parent: URL, scope: SpeakerVaultScope, mode: OpenMode,
         keys: (any SpeakerMasterKeyProvider)? = nil, ownerSessionActive: @escaping () -> Bool,
         synchronizeDirectory: @escaping (Int32) -> Int32 = Darwin.fsync,
         mayUse: @escaping (SpeakerSampleVersion, SpeakerVaultUse) -> Bool) throws {
        guard ownerSessionActive() else { throw SpeakerVaultError.unauthorized }
        self.ownerSessionActive = ownerSessionActive
        self.scope = scope
        self.mode = mode
        self.synchronizeDirectory = synchronizeDirectory
        self.keys = mode == .cleanup ? nil : keys
        self.mayUse = mayUse
        let flags = O_RDONLY | O_CLOEXEC | O_DIRECTORY | O_NOFOLLOW
        let parentFD = open(parent.path, flags)
        guard parentFD >= 0 else { throw SpeakerVaultError.unavailable }
        var fd: Int32 = -1
        let domain = [scope.owner, scope.project, scope.domain].map(\.uuidString).joined(separator: ".")
        let location = parent.appendingPathComponent(domain, isDirectory: true)
        do {
            _ = try Self.directoryIdentity(parentFD)
            if mode == .create {
                guard keys != nil else { throw SpeakerVaultError.unavailable }
                guard mkdirat(parentFD, domain, 0o700) == 0 else { throw SpeakerVaultError.conflict }
            }
            fd = openat(parentFD, domain, flags)
            guard fd >= 0, flock(fd, LOCK_EX | LOCK_NB) == 0 else { throw SpeakerVaultError.unavailable }
            let identity = try Self.directoryIdentity(fd)
            let target = (keys as? FileKeychainSpeakerKeys)?.target
            if mode == .create {
                var mutableLocation = location
                var values = URLResourceValues()
                values.isExcludedFromBackup = true
                try mutableLocation.setResourceValues(values)
                try Self.assertExcludedFromBackup(location)
                _ = try keys?.create(domain: scope.domain)
                // Pin the post-SecItemAdd committed file-keychain inode so
                // read-only reopens detect any external replacement of the file.
                let pinnedTarget: SpeakerKeychainTarget?
                if let target {
                    let postWrite = try SpeakerKeychainTarget(path: target.path)
                    guard postWrite.identity.device == target.identity.device else {
                        throw SpeakerVaultError.unavailable
                    }
                    pinnedTarget = postWrite
                } else {
                    pinnedTarget = nil
                }
                try Self.putReceipt(DirectoryReceipt(scope:scope, identity:identity, keychain:pinnedTarget), ".domain", fd)
                guard fsync(parentFD) == 0 else { throw SpeakerVaultError.unavailable }
            } else {
                let receipt: DirectoryReceipt = try Self.getReceipt(".domain", fd)
                guard receipt.scope == scope, receipt.identity == identity else { throw SpeakerVaultError.unsafeDirectory }
                if mode == .use {
                    try Self.assertExcludedFromBackup(location)
                    guard let keys, receipt.keychain == target else { throw SpeakerVaultError.unavailable }
                    _ = try keys.read(domain: scope.domain)
                }
            }
            self.identity = identity
        } catch {
            if fd >= 0 { close(fd) }
            close(parentFD)
            throw error
        }
        self.directory = fd
        self.parent = parentFD
        self.domain = domain
    }

    deinit { close(directory); close(parent) }
    func invalidate() { invalidated = true }

    private static func assertExcludedFromBackup(_ url: URL) throws {
        guard try url.resourceValues(forKeys: [.isExcludedFromBackupKey]).isExcludedFromBackup == true else {
            throw SpeakerVaultError.unsafeDirectory
        }
    }

    private static func directoryIdentity(_ fd: Int32) throws -> SpeakerFileIdentity {
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_uid == geteuid(),
              info.st_mode & S_IFMT == S_IFDIR, info.st_mode & 0o077 == 0 else {
            throw SpeakerVaultError.unsafeDirectory
        }
        return SpeakerFileIdentity(info)
    }

    private static func regularInfo(_ info: stat) -> Bool {
        info.st_mode & S_IFMT == S_IFREG && info.st_uid == geteuid()
            && info.st_nlink == 1 && info.st_mode & 0o077 == 0
    }

    private static func getReceipt<T: Decodable>(_ name: String, _ dir: Int32) throws -> T {
        let fd = openat(dir, name, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        guard fd >= 0 else { throw SpeakerVaultError.unavailable }
        defer { close(fd) }
        var info = stat()
        guard fstat(fd, &info) == 0, regularInfo(info), info.st_size > 0, info.st_size <= 4096 else {
            throw SpeakerVaultError.corrupt
        }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: false)
        guard let data = try handle.read(upToCount: Int(info.st_size) + 1), data.count == Int(info.st_size) else {
            throw SpeakerVaultError.corrupt
        }
        return try JSONDecoder().decode(T.self, from:data)
    }

    private static func putReceipt<T: Encodable>(_ receipt: T, _ name: String, _ dir: Int32) throws {
        let fd = openat(dir, name, O_WRONLY | O_CLOEXEC | O_NOFOLLOW | O_CREAT | O_EXCL, 0o600)
        guard fd >= 0 else { throw SpeakerVaultError.conflict }
        defer { close(fd) }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: false)
        try handle.write(contentsOf: JSONEncoder().encode(receipt))
        guard fsync(fd) == 0, fsync(dir) == 0 else { throw SpeakerVaultError.unavailable }
    }

    private func require(_ ref: SpeakerSampleVersion, _ use: SpeakerVaultUse) throws {
        guard !invalidated, ownerSessionActive(), ref.scope == scope, ref.version > 0,
              (mode == .cleanup ? use == .erase : use != .erase), mayUse(ref, use) else {
            throw SpeakerVaultError.unauthorized
        }
        var info = stat()
        guard fstatat(parent, domain, &info, AT_SYMLINK_NOFOLLOW) == 0,
              info.st_mode & S_IFMT == S_IFDIR, SpeakerFileIdentity(info) == identity,
              try Self.directoryIdentity(directory) == identity else {
            throw SpeakerVaultError.unsafeDirectory
        }
    }

    /// Reserve both durable ledger authorization and an inode receipt before
    /// writing. Retry never overwrites. If interrupted before the inode receipt
    /// is durable, only an empty, unregistered placeholder can remain; it is
    /// quarantined, not deleted based solely on a name.
    func stage(_ cleartext: Data, as ref: SpeakerSampleVersion) throws {
        try require(ref, .stage)
        guard !cleartext.isEmpty, cleartext.count <= Self.maxSample, let keys else {
            throw SpeakerVaultError.corrupt
        }
        let key = try keys.read(domain: scope.domain)
        guard let bytes = try AES.GCM.seal(cleartext, using:key, authenticating:ref.aad).combined else {
            throw SpeakerVaultError.corrupt
        }
        var existing = stat()
        guard fstatat(directory, ref.marker, &existing, AT_SYMLINK_NOFOLLOW) != 0, errno == ENOENT else {
            throw SpeakerVaultError.conflict
        }
        let fd = openat(directory, ref.temporary, O_WRONLY | O_CLOEXEC | O_NOFOLLOW | O_CREAT | O_EXCL, 0o600)
        guard fd >= 0 else { throw SpeakerVaultError.conflict }
        defer { close(fd) }
        var info = stat()
        guard fstat(fd, &info) == 0, Self.regularInfo(info) else { throw SpeakerVaultError.corrupt }
        try Self.putReceipt(WriteReceipt(ref:ref, file:SpeakerFileIdentity(info)), ref.marker, directory)
        try FileHandle(fileDescriptor:fd, closeOnDealloc:false).write(contentsOf:bytes)
        guard fsync(fd) == 0 else { throw SpeakerVaultError.unavailable }
        try require(ref, .stage)
        var current = stat()
        guard fstatat(directory, ref.temporary, &current, AT_SYMLINK_NOFOLLOW) == 0,
              Self.regularInfo(current), SpeakerFileIdentity(current) == SpeakerFileIdentity(info),
              renameatx_np(directory, ref.temporary, directory, ref.filename, UInt32(RENAME_EXCL)) == 0,
              fsync(directory) == 0 else { throw SpeakerVaultError.unavailable }
    }

    private func receipt(_ ref: SpeakerSampleVersion) throws -> WriteReceipt {
        let receipt: WriteReceipt = try Self.getReceipt(ref.marker, directory)
        guard receipt.ref == ref else { throw SpeakerVaultError.corrupt }
        return receipt
    }

    /// Ledger calls this before asking the backend to authorize a write. On
    /// restart it proves the host had a scoped directory before the claim,
    /// not that an untrusted path should be erased.
    func recordClaimIntent(_ ref: SpeakerSampleVersion) throws {
        try require(ref, .stage)
        let intent = IntentReceipt(ref:ref,directory:identity)
        var info = stat()
        if fstatat(directory, ref.intent, &info, AT_SYMLINK_NOFOLLOW) != 0 {
            guard errno == ENOENT else { throw SpeakerVaultError.unavailable }
            try Self.putReceipt(intent,ref.intent,directory)
        } else {
            let previous: IntentReceipt = try Self.getReceipt(ref.intent,directory)
            guard previous == intent, synchronizeDirectory(directory) == 0 else { throw SpeakerVaultError.corrupt }
        }
    }

    func hasClaimIntent(_ ref: SpeakerSampleVersion) throws -> Bool {
        try require(ref, .erase)
        var info = stat()
        if fstatat(directory, ref.intent, &info, AT_SYMLINK_NOFOLLOW) != 0 {
            guard errno == ENOENT else { throw SpeakerVaultError.unavailable }
            return false
        }
        let intent: IntentReceipt = try Self.getReceipt(ref.intent,directory)
        guard intent == IntentReceipt(ref:ref,directory:identity) else { throw SpeakerVaultError.corrupt }
        return true
    }

    /// On uncertain acknowledgement, the app ledger must still reserve the
    /// exact version. A complete final blob can be reconciled, but this method
    /// never promotes an interrupted tmp or authorizes a read by itself.
    func verifyPublishedStage(_ ref: SpeakerSampleVersion) throws {
        try require(ref, .stage)
        _ = try decrypt(ref)
        try require(ref, .stage)
        guard fsync(directory) == 0 else { throw SpeakerVaultError.unavailable }
    }

    func hasPublishedStage(_ ref: SpeakerSampleVersion) throws -> Bool {
        try require(ref, .stage)
        var info = stat()
        if fstatat(directory, ref.filename, &info, AT_SYMLINK_NOFOLLOW) != 0 {
            guard errno == ENOENT else { throw SpeakerVaultError.unavailable }
            return false
        }
        try verifyPublishedStage(ref)
        return true
    }

    func read(_ ref: SpeakerSampleVersion) throws -> Data {
        try require(ref, .read)
        let plaintext = try decrypt(ref)
        try require(ref, .read)
        return plaintext
    }

    private func decrypt(_ ref: SpeakerSampleVersion) throws -> Data {
        let receipt = try receipt(ref)
        guard let keys else { throw SpeakerVaultError.unavailable }
        let key = try keys.read(domain: scope.domain)
        let fd = openat(directory, ref.filename, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        guard fd >= 0 else { throw SpeakerVaultError.unavailable }
        defer { close(fd) }
        var info = stat()
        guard fstat(fd, &info) == 0, Self.regularInfo(info), SpeakerFileIdentity(info) == receipt.file,
              info.st_size > 28, info.st_size <= Self.maxSample + 28 else { throw SpeakerVaultError.corrupt }
        let file = FileHandle(fileDescriptor:fd, closeOnDealloc:false)
        guard let blob = try file.read(upToCount:Int(info.st_size) + 1), blob.count == Int(info.st_size) else {
            throw SpeakerVaultError.corrupt
        }
        return try AES.GCM.open(AES.GCM.SealedBox(combined:blob), using:key, authenticating:ref.aad)
    }

    /// Host ledger first denies read/stage and permits this exact cleanup.
    /// Open with .cleanup even when the key is missing or the keychain locked.
    /// The local receipt is retained as a tombstone so retries may verify the
    /// same operation. No glob, link traversal, arbitrary filename, or decrypt.
    func erase(_ ref: SpeakerSampleVersion) throws {
        _ = try erase(ref, attestUnallocated: false)
    }

    /// Only an authenticated, quiesced owner executor may request the no-write
    /// attestation. Missing scope/unsafe names or a damaged receipt are not proof.
    func erase(_ ref: SpeakerSampleVersion, attestUnallocated: Bool) throws -> Erasure {
        try require(ref, .erase)
        guard !mayUse(ref, .read) && !mayUse(ref, .stage) else { throw SpeakerVaultError.unauthorized }
        var marker = stat()
        if fstatat(directory, ref.marker, &marker, AT_SYMLINK_NOFOLLOW) != 0 {
            guard errno == ENOENT, attestUnallocated else { throw SpeakerVaultError.unavailable }
            for name in [ref.filename, ref.temporary] {
                var entry = stat()
                guard fstatat(directory, name, &entry, AT_SYMLINK_NOFOLLOW) != 0, errno == ENOENT else {
                    throw SpeakerVaultError.conflict
                }
            }
            try require(ref, .erase)
            guard synchronizeDirectory(directory) == 0 else { throw SpeakerVaultError.unavailable }
            return .unallocated
        }
        let receipt = try receipt(ref)
        for name in [ref.filename, ref.temporary] {
            var info = stat()
            if fstatat(directory, name, &info, AT_SYMLINK_NOFOLLOW) != 0 {
                if errno == ENOENT { continue }
                throw SpeakerVaultError.unavailable
            }
            guard Self.regularInfo(info), SpeakerFileIdentity(info) == receipt.file,
                  unlinkat(directory, name, 0) == 0 else { throw SpeakerVaultError.unavailable }
        }
        // Even if unlink succeeded on an earlier attempt and synchronization
        // failed, absence alone does not acknowledge a durable cleanup.
        guard synchronizeDirectory(directory) == 0 else { throw SpeakerVaultError.unavailable }
        return .removed
    }
}
