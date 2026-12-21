import CryptoKit
import Darwin
import Foundation
import Security

enum SpeakerVaultError: Error {
    case unavailable, unauthorized, unsafeDirectory, corrupt, conflict
}

protocol SpeakerMasterKeyProvider {
    func create(domain: UUID) throws -> SymmetricKey
    func read(domain: UUID) throws -> SymmetricKey
    func delete(domain: UUID) throws
}

/// Only used by DesktopHost. Never used by ad-hoc automated smoke tests.
struct FileKeychainSpeakerKeys: SpeakerMasterKeyProvider {
    private static let service = "com.zsjh.workbench.speaker-vault.v1"
    private func query(_ domain: UUID) -> [CFString: Any] {
        [kSecClass: kSecClassGenericPassword, kSecAttrService: Self.service,
         kSecAttrAccount: domain.uuidString, kSecAttrSynchronizable: false]
    }
    private func keychain() throws -> SecKeychain {
        var selected: SecKeychain?
        guard SecKeychainCopyDefault(&selected) == errSecSuccess, let selected else {
            throw SpeakerVaultError.unavailable
        }
        return selected
    }
    private func lookup(_ domain: UUID) throws -> [CFString: Any] {
        var q = query(domain)
        q[kSecMatchSearchList] = [try keychain()]
        q[kSecUseAuthenticationUI] = kSecUseAuthenticationUIFail
        return q
    }
    func create(domain: UUID) throws -> SymmetricKey {
        let key = SymmetricKey(size: .bits256)
        var q = query(domain)
        q[kSecUseKeychain] = try keychain()
        q[kSecValueData] = key.withUnsafeBytes { Data($0) }
        // Duplicate, locked, and denied are all failures. Never update or create
        // an alternate item as recovery, and do not share an access group.
        guard SecItemAdd(q as CFDictionary, nil) == errSecSuccess else { throw SpeakerVaultError.unavailable }
        return key
    }
    func read(domain: UUID) throws -> SymmetricKey {
        var q = try lookup(domain)
        q[kSecReturnData] = true
        q[kSecMatchLimit] = kSecMatchLimitOne
        var result: CFTypeRef?
        guard SecItemCopyMatching(q as CFDictionary, &result) == errSecSuccess,
              let data = result as? Data, data.count == 32 else { throw SpeakerVaultError.unavailable }
        return SymmetricKey(data: data)
    }
    func delete(domain: UUID) throws {
        let status = SecItemDelete(try lookup(domain) as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else { throw SpeakerVaultError.unavailable }
    }
}

// All IDs are host-provided and opaque. Neither URLs nor names can come from
// a script message. Different immutable generations have different filenames.
struct SpeakerVaultScope: Equatable {
    let project: UUID
    let owner: UUID
    let domain: UUID
}

struct SpeakerSampleVersion: Equatable {
    let scope: SpeakerVaultScope
    let profile: UUID
    let source: UUID
    // Opaque ID of the host's pinned model/encoder manifest. Incompatible
    // encoders cannot reinterpret a prior generation's sealed sample.
    let modelGeneration: UUID
    let version: UInt64
    private var stem: String { "\(profile.uuidString).\(source.uuidString).\(modelGeneration.uuidString).\(version)" }
    fileprivate var filename: String { "\(stem).vsc" }
    fileprivate var aad: Data {
        Data("vera.speaker.v1|\(scope.project)|\(scope.owner)|\(scope.domain)|\(stem)".utf8)
    }
}

enum SpeakerVaultUse { case stage, read, erase }

/// Synchronous host-owned worker, run on a dedicated serial executor. Each
/// operation checks its current manifest entry; decryption never authorizes
/// matching by itself. No names, raw PCM, decoded templates, or keys are cached.
final class SpeakerVault {
    private let scope: SpeakerVaultScope
    private let directory: Int32
    private let keys: any SpeakerMasterKeyProvider
    private let ownerSessionActive: () -> Bool
    private var invalidated = false
    private let mayUse: (SpeakerSampleVersion, SpeakerVaultUse) -> Bool
    private static let maxSample = 128 * 1024

    /// parent is a trusted, host-created, owner-only store separate from all
    /// meeting/output folders. Open/create are distinct; a missing key cannot
    /// trigger creation through a read, even for a partially provisioned vault.
    init(parent: URL, scope: SpeakerVaultScope, createNew: Bool,
         keys: any SpeakerMasterKeyProvider, ownerSessionActive: @escaping () -> Bool,
         mayUse: @escaping (SpeakerSampleVersion, SpeakerVaultUse) -> Bool) throws {
        guard ownerSessionActive() else { throw SpeakerVaultError.unauthorized }
        self.ownerSessionActive = ownerSessionActive
        self.scope = scope
        self.keys = keys
        self.mayUse = mayUse
        let flags = O_RDONLY | O_CLOEXEC | O_DIRECTORY | O_NOFOLLOW
        let parentFD = open(parent.path, flags)
        guard parentFD >= 0 else { throw SpeakerVaultError.unavailable }
        defer { close(parentFD) }
        try Self.validateDirectory(parentFD)
        let domain = [scope.owner, scope.project, scope.domain].map(\.uuidString).joined(separator: ".")
        if createNew {
            guard mkdirat(parentFD, domain, 0o700) == 0 else { throw SpeakerVaultError.conflict }
        }
        let fd = openat(parentFD, domain, flags)
        guard fd >= 0 else { throw SpeakerVaultError.unavailable }
        do {
            try Self.validateDirectory(fd)
            guard flock(fd, LOCK_EX | LOCK_NB) == 0 else { throw SpeakerVaultError.unavailable }
            if createNew {
                var location = parent.appendingPathComponent(domain, isDirectory: true)
                var values = URLResourceValues()
                values.isExcludedFromBackup = true
                try location.setResourceValues(values)
                guard try location.resourceValues(forKeys: [.isExcludedFromBackupKey]).isExcludedFromBackup == true else {
                    throw SpeakerVaultError.unsafeDirectory
                }
                _ = try keys.create(domain: scope.domain)
            } else {
                // Missing/locked and partially created domains are unusable.
                _ = try keys.read(domain: scope.domain)
                try Self.discardInterruptedWrites(fd)
            }
        } catch {
            close(fd)
            throw error
        }
        self.directory = fd
    }

    deinit { close(directory) }

    /// Called on session lock/exit/revocation. This handle cannot be re-enabled.
    /// There is no decrypted sample cache or persistent key held by the vault.
    func invalidate() { invalidated = true }

    private static func validateDirectory(_ fd: Int32) throws {
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_uid == geteuid(),
              info.st_mode & S_IFMT == S_IFDIR, info.st_mode & 0o077 == 0 else {
            throw SpeakerVaultError.unsafeDirectory
        }
    }

    /// A crash before the encrypted no-replace rename can leave only a private
    /// temporary file. Reconcile under the exclusive directory lock. Unknown
    /// entries, links and other ownership are never followed or deleted.
    private static func discardInterruptedWrites(_ directory: Int32) throws {
        let duplicate = dup(directory)
        guard duplicate >= 0 else { throw SpeakerVaultError.unavailable }
        guard let listing = fdopendir(duplicate) else {
            close(duplicate); throw SpeakerVaultError.unavailable
        }
        defer { closedir(listing) }
        while true {
            errno = 0
            guard let entry = readdir(listing) else {
                if errno != 0 { throw SpeakerVaultError.unavailable }
                break
            }
            let name = withUnsafePointer(to: &entry.pointee.d_name) { pointer in
                pointer.withMemoryRebound(to: CChar.self, capacity: Int(entry.pointee.d_namlen) + 1) {
                    String(cString: $0)
                }
            }
            guard name.hasPrefix("."), name.hasSuffix(".pending"),
                  UUID(uuidString: String(name.dropFirst().dropLast(".pending".count))) != nil else { continue }
            var item = stat()
            guard fstatat(directory, name, &item, AT_SYMLINK_NOFOLLOW) == 0,
                  item.st_mode & S_IFMT == S_IFREG, item.st_nlink == 1, item.st_uid == geteuid(),
                  unlinkat(directory, name, 0) == 0 else { throw SpeakerVaultError.unavailable }
        }
    }

    private func require(_ ref: SpeakerSampleVersion, _ use: SpeakerVaultUse) throws {
        guard !invalidated, ownerSessionActive(), ref.scope == scope, ref.version > 0, mayUse(ref, use) else {
            throw SpeakerVaultError.unauthorized
        }
    }

    /// Stage is not activation. Only a reconciled, active ledger entry can read
    /// it. An exclusive rename publishes a complete encrypted blob without replacing a file.
    func stage(_ cleartext: Data, as ref: SpeakerSampleVersion) throws {
        try require(ref, .stage)
        guard !cleartext.isEmpty, cleartext.count <= Self.maxSample else { throw SpeakerVaultError.corrupt }
        let key = try keys.read(domain: scope.domain)
        guard let bytes = try AES.GCM.seal(cleartext, using: key, authenticating: ref.aad).combined else {
            throw SpeakerVaultError.corrupt
        }
        let temp = ".\(UUID().uuidString).pending"
        let fd = openat(directory, temp, O_WRONLY | O_CLOEXEC | O_NOFOLLOW | O_CREAT | O_EXCL, 0o600)
        guard fd >= 0 else { throw SpeakerVaultError.unavailable }
        defer { close(fd); unlinkat(directory, temp, 0) }
        try bytes.withUnsafeBytes { raw in
            var offset = 0
            while offset < raw.count {
                let n = Darwin.write(fd, raw.baseAddress!.advanced(by: offset), raw.count - offset)
                if n < 0, errno == EINTR { continue }
                guard n > 0 else { throw SpeakerVaultError.unavailable }
                offset += n
            }
        }
        guard fsync(fd) == 0 else { throw SpeakerVaultError.unavailable }
        try require(ref, .stage)
        guard renameatx_np(directory, temp, directory, ref.filename, UInt32(RENAME_EXCL)) == 0 else {
            throw errno == EEXIST ? SpeakerVaultError.conflict : SpeakerVaultError.unavailable
        }
        guard fsync(directory) == 0 else {
            throw SpeakerVaultError.unavailable
        }
    }

    func read(_ ref: SpeakerSampleVersion) throws -> Data {
        try require(ref, .read)
        let key = try keys.read(domain: scope.domain)
        let fd = openat(directory, ref.filename, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        guard fd >= 0 else { throw SpeakerVaultError.unavailable }
        defer { close(fd) }
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG,
              info.st_uid == geteuid(), info.st_nlink == 1, info.st_mode & 0o077 == 0,
              info.st_size > 28, info.st_size <= Self.maxSample + 28 else { throw SpeakerVaultError.corrupt }
        let file = FileHandle(fileDescriptor: fd, closeOnDealloc: false)
        guard let blob = try file.read(upToCount: Int(info.st_size) + 1), blob.count == Int(info.st_size) else {
            throw SpeakerVaultError.corrupt
        }
        let plain = try AES.GCM.open(AES.GCM.SealedBox(combined: blob), using: key, authenticating: ref.aad)
        try require(ref, .read)
        return plain
    }

    /// Caller must first revoke ledger access. Repeated cleanup is safe and
    /// only erases the version's single regular file, never an arbitrary URL.
    func erase(_ ref: SpeakerSampleVersion) throws {
        try require(ref, .erase)
        guard !mayUse(ref, .read) && !mayUse(ref, .stage) else { throw SpeakerVaultError.unauthorized }
        var info = stat()
        if fstatat(directory, ref.filename, &info, AT_SYMLINK_NOFOLLOW) != 0 {
            if errno == ENOENT { return }
            throw SpeakerVaultError.unavailable
        }
        guard info.st_mode & S_IFMT == S_IFREG, info.st_nlink == 1, info.st_uid == geteuid(),
              unlinkat(directory, ref.filename, 0) == 0, fsync(directory) == 0 else { throw SpeakerVaultError.unavailable }
    }
}
