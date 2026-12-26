import CryptoKit
import Darwin
import Foundation
import LocalAuthentication
import Security

enum SpeakerVaultError: Error {
    case unavailable, unauthorized, unsafeDirectory, corrupt, conflict
}

/// Zero-ObjC POSIX `pread`/`write` helpers for SpeakerVault receipts, keys, and ciphertexts.
private enum SpeakerVaultPOSIXIO {
    static func readExact(
        fd: Int32,
        expectedSize: Int,
        ioError: SpeakerVaultError = .corrupt,
        sizeError: SpeakerVaultError = .corrupt
    ) throws -> Data {
        guard expectedSize >= 0 else { throw sizeError }
        var data = Data(count: expectedSize)
        if expectedSize > 0 {
            try data.withUnsafeMutableBytes { raw in
                guard let base = raw.baseAddress else { throw sizeError }
                var offset = 0
                while offset < expectedSize {
                    let n = Darwin.pread(fd, base.advanced(by: offset), expectedSize - offset, off_t(offset))
                    if n < 0 {
                        if errno == EINTR { continue }
                        throw ioError
                    }
                    if n == 0 {
                        throw sizeError
                    }
                    offset += n
                }
            }
        }
        var extra: UInt8 = 0
        while true {
            let probe = Darwin.pread(fd, &extra, 1, off_t(expectedSize))
            if probe < 0 {
                if errno == EINTR { continue }
                throw ioError
            }
            guard probe == 0 else { throw sizeError }
            break
        }
        return data
    }

    static func writeAll(fd: Int32, data: Data) throws {
        guard !data.isEmpty else { return }
        try data.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { return }
            var offset = 0
            while offset < raw.count {
                let n = Darwin.write(fd, base.advanced(by: offset), raw.count - offset)
                if n < 0 {
                    if errno == EINTR { continue }
                    throw SpeakerVaultError.unavailable
                }
                guard n > 0 else { throw SpeakerVaultError.unavailable }
                offset += n
            }
        }
    }
}

protocol SpeakerMasterKeyProvider {
    func create(domain: UUID) throws -> SymmetricKey
    func read(domain: UUID) throws -> SymmetricKey
    func readIfPresent(domain: UUID) throws -> SymmetricKey?
    func delete(domain: UUID) throws
}

extension SpeakerMasterKeyProvider {
    func readIfPresent(domain: UUID) throws -> SymmetricKey? {
        throw SpeakerVaultError.unavailable
    }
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

/// Suppresses legacy CSSM `SecurityAgent` UI prompts during file-keychain operations so an
/// untrusted ACL or locked keychain fails closed immediately instead of hanging background work.
enum SpeakerKeychainInteractionGuard {
    private static let lock = NSRecursiveLock()
    private static var depth = 0
    private static var savedPrevious: Bool?

    static func withoutUI<T>(_ body: () throws -> T) rethrows -> T {
        lock.lock()
        if depth == 0 {
            var previous: DarwinBoolean = false
            if SecKeychainGetUserInteractionAllowed(&previous) == errSecSuccess {
                savedPrevious = previous.boolValue
            } else {
                savedPrevious = nil
            }
            _ = SecKeychainSetUserInteractionAllowed(false)
        }
        depth += 1
        defer {
            depth -= 1
            if depth == 0 {
                if let restore = savedPrevious, restore {
                    _ = SecKeychainSetUserInteractionAllowed(true)
                }
                savedPrevious = nil
            }
            lock.unlock()
        }
        return try body()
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
        try SpeakerKeychainInteractionGuard.withoutUI {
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
    }
    func read(domain: UUID) throws -> SymmetricKey {
        try SpeakerKeychainInteractionGuard.withoutUI {
            var q = try lookup(domain)
            q[kSecReturnData] = true
            q[kSecMatchLimit] = kSecMatchLimitOne
            var result: CFTypeRef?
            guard SecItemCopyMatching(q as CFDictionary, &result) == errSecSuccess,
                  let data = result as? Data, data.count == 32 else { throw SpeakerVaultError.unavailable }
            try target.verify()
            return SymmetricKey(data: data)
        }
    }
    func readIfPresent(domain: UUID) throws -> SymmetricKey? {
        try SpeakerKeychainInteractionGuard.withoutUI {
            let kc = try keychain()
            var kcStatus: SecKeychainStatus = 0
            guard SecKeychainGetStatus(kc, &kcStatus) == errSecSuccess,
                  (kcStatus & SecKeychainStatus(kSecUnlockStateStatus)) != 0 else {
                throw SpeakerVaultError.unavailable
            }
            var q = query(domain)
            q[kSecMatchSearchList] = [kc]
            q[kSecReturnData] = true
            q[kSecMatchLimit] = kSecMatchLimitOne
            var result: CFTypeRef?
            let status = SecItemCopyMatching(q as CFDictionary, &result)
            if status == errSecItemNotFound {
                try target.verify()
                return nil
            }
            if status == errSecInteractionNotAllowed || status == errSecAuthFailed {
                throw SpeakerVaultError.conflict
            }
            guard status == errSecSuccess else {
                throw SpeakerVaultError.unavailable
            }
            guard let data = result as? Data, data.count == 32 else {
                throw SpeakerVaultError.conflict
            }
            try target.verify()
            return SymmetricKey(data: data)
        }
    }
    func delete(domain: UUID) throws {
        try SpeakerKeychainInteractionGuard.withoutUI {
            let status = SecItemDelete(try lookup(domain) as CFDictionary)
            let rewritten = try SpeakerKeychainTarget(path: target.path)
            guard rewritten.identity.device == target.identity.device else { throw SpeakerVaultError.unavailable }
            // Only an explicit success proves a file-Keychain item was erased.
            // Missing in this target is not evidence of another target's deletion.
            guard status == errSecSuccess else { throw SpeakerVaultError.unavailable }
        }
    }
}

/// Stores the 32-byte AES-256 domain master key directly in the user's macOS login keychain
/// (version 512, partition-ID aware across same-Team Developer ID upgrades) instead of nesting
/// a deprecated file-based SecKeychain inside the vault directory.
struct LoginKeychainSpeakerKeys: SpeakerMasterKeyProvider {
    let service: String
    let resolveKeychain: @Sendable () throws -> SecKeychain

    init(service: String = "com.zsjh.workbench.speaker-vault-master.v2",
         resolveKeychain: (@Sendable () throws -> SecKeychain)? = nil) {
        self.service = service
        if let resolveKeychain {
            self.resolveKeychain = resolveKeychain
        } else {
            self.resolveKeychain = {
                var defaultKC: SecKeychain?
                guard SecKeychainCopyDefault(&defaultKC) == errSecSuccess, let defaultKC else {
                    throw SpeakerVaultError.unavailable
                }
                var status: SecKeychainStatus = 0
                guard SecKeychainGetStatus(defaultKC, &status) == errSecSuccess,
                      (status & SecKeychainStatus(kSecUnlockStateStatus)) != 0 else {
                    throw SpeakerVaultError.unavailable
                }
                return defaultKC
            }
        }
    }

    static func isDefaultKeychainUnlocked() -> Bool {
        SpeakerKeychainInteractionGuard.withoutUI {
            var defaultKC: SecKeychain?
            guard SecKeychainCopyDefault(&defaultKC) == errSecSuccess, let defaultKC else {
                return false
            }
            var status: SecKeychainStatus = 0
            guard SecKeychainGetStatus(defaultKC, &status) == errSecSuccess else {
                return false
            }
            return (status & SecKeychainStatus(kSecUnlockStateStatus)) != 0
        }
    }

    private func baseQuery(_ domain: UUID) -> [CFString: Any] {
        let context = LAContext()
        context.interactionNotAllowed = true
        return [
            kSecClass: kSecClassGenericPassword,
            kSecAttrService: service,
            kSecAttrAccount: domain.uuidString,
            kSecAttrSynchronizable: false,
            kSecUseAuthenticationContext: context,
        ]
    }

    func create(domain: UUID) throws -> SymmetricKey {
        try SpeakerKeychainInteractionGuard.withoutUI {
            let key = SymmetricKey(size: .bits256)
            let raw = key.withUnsafeBytes { Data($0) }
            let kc = try resolveKeychain()
            var addQuery = baseQuery(domain)
            addQuery[kSecUseKeychain] = kc
            addQuery[kSecValueData] = raw
            let status = SecItemAdd(addQuery as CFDictionary, nil)
            if status == errSecDuplicateItem {
                throw SpeakerVaultError.conflict
            }
            guard status == errSecSuccess else { throw SpeakerVaultError.unavailable }
            let verified = try read(domain: domain)
            guard verified.withUnsafeBytes({ Data($0) }) == raw else {
                throw SpeakerVaultError.unavailable
            }
            return key
        }
    }

    func importKey(_ key: SymmetricKey, domain: UUID) throws {
        try SpeakerKeychainInteractionGuard.withoutUI {
            let raw = key.withUnsafeBytes { Data($0) }
            guard raw.count == 32 else { throw SpeakerVaultError.corrupt }
            if let existing = try? read(domain: domain),
               existing.withUnsafeBytes({ Data($0) }) == raw {
                return
            }
            let kc = try resolveKeychain()
            var addQuery = baseQuery(domain)
            addQuery[kSecUseKeychain] = kc
            addQuery[kSecValueData] = raw
            let status = SecItemAdd(addQuery as CFDictionary, nil)
            if status == errSecDuplicateItem {
                if let existing = try? read(domain: domain),
                   existing.withUnsafeBytes({ Data($0) }) == raw {
                    return
                }
                throw SpeakerVaultError.conflict
            }
            guard status == errSecSuccess else { throw SpeakerVaultError.unavailable }
            let verified = try read(domain: domain)
            guard verified.withUnsafeBytes({ Data($0) }) == raw else {
                throw SpeakerVaultError.unavailable
            }
        }
    }

    func read(domain: UUID) throws -> SymmetricKey {
        try SpeakerKeychainInteractionGuard.withoutUI {
            let kc = try resolveKeychain()
            var query = baseQuery(domain)
            query[kSecMatchSearchList] = [kc]
            query[kSecReturnData] = true
            query[kSecMatchLimit] = kSecMatchLimitOne
            var result: CFTypeRef?
            guard SecItemCopyMatching(query as CFDictionary, &result) == errSecSuccess,
                  let data = result as? Data, data.count == 32 else {
                throw SpeakerVaultError.unavailable
            }
            return SymmetricKey(data: data)
        }
    }

    func readIfPresent(domain: UUID) throws -> SymmetricKey? {
        try SpeakerKeychainInteractionGuard.withoutUI {
            let kc = try resolveKeychain()
            var query = baseQuery(domain)
            query[kSecMatchSearchList] = [kc]
            query[kSecReturnData] = true
            query[kSecMatchLimit] = kSecMatchLimitOne
            var result: CFTypeRef?
            let status = SecItemCopyMatching(query as CFDictionary, &result)
            if status == errSecItemNotFound {
                return nil
            }
            if status == errSecInteractionNotAllowed || status == errSecAuthFailed {
                throw SpeakerVaultError.conflict
            }
            guard status == errSecSuccess else {
                throw SpeakerVaultError.unavailable
            }
            guard let data = result as? Data, data.count == 32 else {
                throw SpeakerVaultError.conflict
            }
            return SymmetricKey(data: data)
        }
    }

    func delete(domain: UUID) throws {
        try SpeakerKeychainInteractionGuard.withoutUI {
            let kc = try resolveKeychain()
            var query = baseQuery(domain)
            query[kSecMatchSearchList] = [kc]
            guard SecItemDelete(query as CFDictionary) == errSecSuccess else {
                throw SpeakerVaultError.unavailable
            }
        }
    }
}

/// Workspace-scoped 32-byte key file (0600, no-backup) used by isolated custom state
/// directories and unsigned local ad-hoc builds so they never pollute or prompt login.keychain-db.
struct IsolatedFileSpeakerKeys: SpeakerMasterKeyProvider {
    let root: URL

    init(root: URL) {
        self.root = root
    }

    private func keyFileName(domain: UUID) -> String {
        ".isolated-vault-key.\(domain.uuidString)"
    }

    private func keyURL(domain: UUID) -> URL {
        root.appendingPathComponent(keyFileName(domain: domain))
    }

    func hasKey(domain: UUID) -> Bool {
        var st = stat()
        return lstat(keyURL(domain: domain).path, &st) == 0
            && (st.st_mode & S_IFMT) == S_IFREG
            && st.st_uid == geteuid()
            && st.st_nlink == 1
            && (st.st_mode & 0o077) == 0
            && st.st_size == 32
    }

    func create(domain: UUID) throws -> SymmetricKey {
        let key = SymmetricKey(size: .bits256)
        let raw = key.withUnsafeBytes { Data($0) }
        guard raw.count == 32 else { throw SpeakerVaultError.corrupt }
        let dirFD = open(root.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard dirFD >= 0 else { throw SpeakerVaultError.unavailable }
        defer { close(dirFD) }
        var dirStat = stat()
        guard fstat(dirFD, &dirStat) == 0, dirStat.st_uid == geteuid(),
              (dirStat.st_mode & S_IFMT) == S_IFDIR, (dirStat.st_mode & 0o077) == 0 else {
            throw SpeakerVaultError.unsafeDirectory
        }
        let finalName = keyFileName(domain: domain)
        var existing = stat()
        if fstatat(dirFD, finalName, &existing, AT_SYMLINK_NOFOLLOW) == 0 {
            throw SpeakerVaultError.conflict
        }
        let tmpName = "\(finalName).create.\(UUID().uuidString).tmp"
        let fd = openat(dirFD, tmpName, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else { throw SpeakerVaultError.unavailable }
        var tmpLinked = true
        defer {
            if tmpLinked { _ = unlinkat(dirFD, tmpName, 0) }
        }
        do {
            try SpeakerVaultPOSIXIO.writeAll(fd: fd, data: raw)
            guard fsync(fd) == 0 else { throw SpeakerVaultError.unavailable }
        } catch {
            close(fd)
            throw error
        }
        close(fd)
        var tmpURL = root.appendingPathComponent(tmpName)
        var vals = URLResourceValues()
        vals.isExcludedFromBackup = true
        try tmpURL.setResourceValues(vals)
        tmpURL.removeAllCachedResourceValues()
        if linkat(dirFD, tmpName, dirFD, finalName, 0) != 0 {
            throw errno == EEXIST ? SpeakerVaultError.conflict : SpeakerVaultError.unavailable
        }
        _ = unlinkat(dirFD, tmpName, 0)
        tmpLinked = false
        guard fsync(dirFD) == 0 else { throw SpeakerVaultError.unavailable }
        let verified = try read(domain: domain)
        guard verified.withUnsafeBytes({ Data($0) }) == raw else {
            throw SpeakerVaultError.unavailable
        }
        return key
    }

    func importKey(_ key: SymmetricKey, domain: UUID) throws {
        let raw = key.withUnsafeBytes { Data($0) }
        guard raw.count == 32 else { throw SpeakerVaultError.corrupt }
        if let existing = try? read(domain: domain),
           existing.withUnsafeBytes({ Data($0) }) == raw {
            return
        }
        let dirFD = open(root.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard dirFD >= 0 else { throw SpeakerVaultError.unavailable }
        defer { close(dirFD) }
        var dirStat = stat()
        guard fstat(dirFD, &dirStat) == 0, dirStat.st_uid == geteuid(),
              (dirStat.st_mode & S_IFMT) == S_IFDIR, (dirStat.st_mode & 0o077) == 0 else {
            throw SpeakerVaultError.unsafeDirectory
        }
        let finalName = keyFileName(domain: domain)
        var existingStat = stat()
        if fstatat(dirFD, finalName, &existingStat, AT_SYMLINK_NOFOLLOW) == 0 {
            throw SpeakerVaultError.conflict
        }
        let tmpName = "\(finalName).import.\(UUID().uuidString).tmp"
        let fd = openat(dirFD, tmpName, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else { throw SpeakerVaultError.unavailable }
        var tmpLinked = true
        defer {
            if tmpLinked { _ = unlinkat(dirFD, tmpName, 0) }
        }
        do {
            try SpeakerVaultPOSIXIO.writeAll(fd: fd, data: raw)
            guard fsync(fd) == 0 else { throw SpeakerVaultError.unavailable }
        } catch {
            close(fd)
            throw error
        }
        close(fd)
        var tmpURL = root.appendingPathComponent(tmpName)
        var vals = URLResourceValues()
        vals.isExcludedFromBackup = true
        try tmpURL.setResourceValues(vals)
        tmpURL.removeAllCachedResourceValues()
        if linkat(dirFD, tmpName, dirFD, finalName, 0) != 0 {
            throw errno == EEXIST ? SpeakerVaultError.conflict : SpeakerVaultError.unavailable
        }
        _ = unlinkat(dirFD, tmpName, 0)
        tmpLinked = false
        guard fsync(dirFD) == 0 else {
            throw SpeakerVaultError.unavailable
        }
        let verified = try read(domain: domain)
        guard verified.withUnsafeBytes({ Data($0) }) == raw else {
            throw SpeakerVaultError.unavailable
        }
    }

    func read(domain: UUID) throws -> SymmetricKey {
        let fd = open(keyURL(domain: domain).path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        guard fd >= 0 else { throw SpeakerVaultError.unavailable }
        defer { close(fd) }
        var st = stat()
        guard fstat(fd, &st) == 0, st.st_uid == geteuid(),
              (st.st_mode & S_IFMT) == S_IFREG, st.st_nlink == 1,
              (st.st_mode & 0o777) == 0o600, st.st_size == 32 else {
            throw SpeakerVaultError.unavailable
        }
        let data = try SpeakerVaultPOSIXIO.readExact(fd: fd, expectedSize: 32, ioError: .unavailable, sizeError: .unavailable)
        return SymmetricKey(data: data)
    }

    func readIfPresent(domain: UUID) throws -> SymmetricKey? {
        let dirFD = open(root.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        if dirFD < 0 {
            if errno == ENOENT { return nil }
            throw SpeakerVaultError.unavailable
        }
        defer { close(dirFD) }
        var dirStat = stat()
        guard fstat(dirFD, &dirStat) == 0, dirStat.st_uid == geteuid(),
              (dirStat.st_mode & S_IFMT) == S_IFDIR, (dirStat.st_mode & 0o077) == 0 else {
            throw SpeakerVaultError.unsafeDirectory
        }
        let name = keyFileName(domain: domain)
        var entryStat = stat()
        if fstatat(dirFD, name, &entryStat, AT_SYMLINK_NOFOLLOW) != 0 {
            if errno == ENOENT { return nil }
            throw SpeakerVaultError.unavailable
        }
        guard (entryStat.st_mode & S_IFMT) == S_IFREG,
              entryStat.st_uid == geteuid(),
              entryStat.st_nlink == 1,
              (entryStat.st_mode & 0o777) == 0o600,
              entryStat.st_size == 32 else {
            throw SpeakerVaultError.conflict
        }
        let fd = openat(dirFD, name, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        if fd < 0 {
            if errno == ENOENT { return nil }
            if errno == ELOOP { throw SpeakerVaultError.conflict }
            throw SpeakerVaultError.unavailable
        }
        defer { close(fd) }
        var st = stat()
        guard fstat(fd, &st) == 0,
              (st.st_mode & S_IFMT) == S_IFREG,
              st.st_uid == geteuid(),
              st.st_nlink == 1,
              (st.st_mode & 0o777) == 0o600,
              st.st_size == 32 else {
            throw SpeakerVaultError.conflict
        }
        let data = try SpeakerVaultPOSIXIO.readExact(fd: fd, expectedSize: 32, ioError: .unavailable, sizeError: .conflict)
        return SymmetricKey(data: data)
    }

    func delete(domain: UUID) throws {
        let path = keyURL(domain: domain).path
        var st = stat()
        guard lstat(path, &st) == 0, st.st_uid == geteuid(),
              (st.st_mode & S_IFMT) == S_IFREG, st.st_nlink == 1,
              (st.st_mode & 0o077) == 0, unlink(path) == 0 else {
            throw SpeakerVaultError.unavailable
        }
    }
}

// All IDs are host-provided and opaque. Neither URLs nor names can come from
// a script message. Different immutable generations have different filenames.
struct SpeakerVaultScope: Codable, Equatable, Hashable {
    let project: UUID
    let owner: UUID
    let domain: UUID
}

struct SpeakerSampleVersion: Codable, Equatable, Hashable {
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
    enum OpenMode { case create, resumeCreate, use, cleanup }
    enum Erasure { case removed, unallocated }
    enum LegacyMigrationOutcome { case notNeeded, migrated }
    private struct DirectoryReceipt: Codable, Equatable {
        let scope: SpeakerVaultScope
        let identity: SpeakerFileIdentity
        let keychain: SpeakerKeychainTarget?
    }
    private struct CreationIntentReceipt: Codable, Equatable {
        let version: Int
        let scope: SpeakerVaultScope
        let inode: UInt64
        let keychainPath: String?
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
    private var cachedDomainKey: SymmetricKey?
    private let receiptDecoder = JSONDecoder()
    private let receiptEncoder = JSONEncoder()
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
            let parentIdentity = try Self.directoryIdentity(parentFD)
            if mode == .create {
                guard keys != nil else { throw SpeakerVaultError.unavailable }
                guard mkdirat(parentFD, domain, 0o700) == 0 else { throw SpeakerVaultError.conflict }
            } else if mode == .resumeCreate {
                guard keys != nil else { throw SpeakerVaultError.unavailable }
            }
            fd = openat(parentFD, domain, flags)
            guard fd >= 0, flock(fd, LOCK_EX | LOCK_NB) == 0 else { throw SpeakerVaultError.unavailable }
            let identity = try Self.directoryIdentity(fd)
            guard identity.device == parentIdentity.device else { throw SpeakerVaultError.unsafeDirectory }
            let target = (keys as? FileKeychainSpeakerKeys)?.target
            if mode == .create || mode == .resumeCreate {
                var mutableLocation = location
                var values = URLResourceValues()
                values.isExcludedFromBackup = true
                try mutableLocation.setResourceValues(values)
                mutableLocation.removeAllCachedResourceValues()
                try Self.assertExcludedFromBackup(fd)
                if mode == .create {
                    let intent = CreationIntentReceipt(version: 1, scope: scope, inode: identity.inode, keychainPath: target?.path)
                    try Self.putReceipt(intent, ".creating", fd, encoder: receiptEncoder)
                    guard synchronizeDirectory(fd) == 0, fsync(parentFD) == 0 else { throw SpeakerVaultError.unavailable }
                    self.cachedDomainKey = try keys?.create(domain: scope.domain)
                } else {
                    guard Self.containsOnlyCreationIntent(fd) else { throw SpeakerVaultError.conflict }
                    let intent: CreationIntentReceipt = try Self.getReceipt(".creating", fd, decoder: receiptDecoder)
                    guard intent.version == 1, intent.scope == scope, intent.inode == identity.inode,
                          intent.keychainPath == target?.path else {
                        throw SpeakerVaultError.conflict
                    }
                    if let existingKey = try? keys?.read(domain: scope.domain) {
                        self.cachedDomainKey = existingKey
                    } else {
                        self.cachedDomainKey = try keys?.create(domain: scope.domain)
                    }
                }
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
                try Self.putReceipt(DirectoryReceipt(scope:scope, identity:identity, keychain:pinnedTarget), ".domain", fd, encoder: receiptEncoder)
                _ = unlinkat(fd, ".creating", 0)
                guard synchronizeDirectory(fd) == 0, fsync(parentFD) == 0 else { throw SpeakerVaultError.unavailable }
            } else {
                let receipt: DirectoryReceipt = try Self.getReceipt(".domain", fd, decoder: receiptDecoder)
                guard receipt.scope == scope, receipt.identity.inode == identity.inode else { throw SpeakerVaultError.unsafeDirectory }
                if mode == .use {
                    try Self.assertExcludedFromBackup(fd)
                    let keychainMatches: Bool
                    switch (receipt.keychain, target) {
                    case (nil, nil):
                        keychainMatches = true
                    case let (rk?, tk?):
                        keychainMatches = rk.path == tk.path
                            && rk.identity.inode == tk.identity.inode
                            && tk.identity.device == parentIdentity.device
                    default:
                        keychainMatches = false
                    }
                    guard let keys, keychainMatches else { throw SpeakerVaultError.unavailable }
                    self.cachedDomainKey = try keys.read(domain: scope.domain)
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

    deinit { cachedDomainKey = nil; close(directory); close(parent) }
    func invalidate() { invalidated = true; cachedDomainKey = nil }

    private func domainMasterKey() throws -> SymmetricKey {
        guard !invalidated, let keys else { throw SpeakerVaultError.unavailable }
        if let fileKeys = keys as? FileKeychainSpeakerKeys {
            // Preserve live inode-replacement detection (~1 us lstat) while avoiding N+1 securityd IPC calls.
            do {
                try fileKeys.target.verify()
            } catch {
                cachedDomainKey = nil
                throw error
            }
        }
        if let cached = cachedDomainKey {
            return cached
        }
        let loaded = try keys.read(domain: scope.domain)
        cachedDomainKey = loaded
        return loaded
    }

    private static func containsOnlyCreationIntent(_ dirFD: Int32) -> Bool {
        let dupFD = dup(dirFD)
        guard dupFD >= 0 else { return false }
        guard let dir = fdopendir(dupFD) else {
            close(dupFD)
            return false
        }
        defer { closedir(dir) }
        var sawIntent = false
        while let entry = readdir(dir) {
            let name = withUnsafePointer(to: entry.pointee.d_name) { ptr in
                ptr.withMemoryRebound(to: CChar.self, capacity: Int(MAXNAMLEN) + 1) {
                    String(cString: $0)
                }
            }
            if name == "." || name == ".." { continue }
            if name == ".creating" {
                sawIntent = true
            } else {
                return false
            }
        }
        return sawIntent
    }

    private static let backupExcludeXattr = "com.apple.metadata:com_apple_backup_excludeItem"

    private static func assertExcludedFromBackup(_ directory: Int32) throws {
        // Validate the Time Machine marker on the locked inode. A cached URL
        // property, inherited exclusion or unrelated plist must not grant access.
        let value: Any? = withUnsafeTemporaryAllocation(of: UInt8.self, capacity: 256) { stackBuf -> Any? in
            let size = fgetxattr(directory, Self.backupExcludeXattr, stackBuf.baseAddress, stackBuf.count, 0, 0)
            if size > 0 && size <= stackBuf.count {
                let slice = Data(bytesNoCopy: stackBuf.baseAddress!, count: size, deallocator: .none)
                return try? PropertyListSerialization.propertyList(from: slice, format: nil)
            }
            guard size < 0 && errno == ERANGE else { return nil }
            var heapBuf = Data(count: 4096)
            let heapSize = heapBuf.withUnsafeMutableBytes { raw in
                fgetxattr(directory, Self.backupExcludeXattr, raw.baseAddress, raw.count, 0, 0)
            }
            guard heapSize > 0, heapSize <= heapBuf.count else { return nil }
            return try? PropertyListSerialization.propertyList(from: heapBuf.prefix(heapSize), format: nil)
        }
        guard (value as? String) == "com.apple.backupd" else {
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

    private static func getReceipt<T: Decodable>(_ name: String, _ dir: Int32, decoder: JSONDecoder = JSONDecoder()) throws -> T {
        let fd = openat(dir, name, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        guard fd >= 0 else { throw SpeakerVaultError.unavailable }
        defer { close(fd) }
        var info = stat()
        guard fstat(fd, &info) == 0, regularInfo(info), info.st_size > 0, info.st_size <= 4096 else {
            throw SpeakerVaultError.corrupt
        }
        let data = try SpeakerVaultPOSIXIO.readExact(fd: fd, expectedSize: Int(info.st_size), ioError: .corrupt, sizeError: .corrupt)
        return try decoder.decode(T.self, from: data)
    }

    private static func putReceipt<T: Encodable>(_ receipt: T, _ name: String, _ dir: Int32, encoder: JSONEncoder = JSONEncoder()) throws {
        let fd = openat(dir, name, O_WRONLY | O_CLOEXEC | O_NOFOLLOW | O_CREAT | O_EXCL, 0o600)
        guard fd >= 0 else { throw SpeakerVaultError.conflict }
        defer { close(fd) }
        try SpeakerVaultPOSIXIO.writeAll(fd: fd, data: try encoder.encode(receipt))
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
        guard !cleartext.isEmpty, cleartext.count <= Self.maxSample, keys != nil else {
            throw SpeakerVaultError.corrupt
        }
        let key = try domainMasterKey()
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
        try Self.putReceipt(WriteReceipt(ref:ref, file:SpeakerFileIdentity(info)), ref.marker, directory, encoder: receiptEncoder)
        try SpeakerVaultPOSIXIO.writeAll(fd: fd, data: bytes)
        guard fsync(fd) == 0 else { throw SpeakerVaultError.unavailable }
        try require(ref, .stage)
        var current = stat()
        guard fstatat(directory, ref.temporary, &current, AT_SYMLINK_NOFOLLOW) == 0,
              Self.regularInfo(current), SpeakerFileIdentity(current) == SpeakerFileIdentity(info),
              renameatx_np(directory, ref.temporary, directory, ref.filename, UInt32(RENAME_EXCL)) == 0,
              fsync(directory) == 0 else { throw SpeakerVaultError.unavailable }
    }

    private func receipt(_ ref: SpeakerSampleVersion) throws -> WriteReceipt {
        let receipt: WriteReceipt = try Self.getReceipt(ref.marker, directory, decoder: receiptDecoder)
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
            try Self.putReceipt(intent, ref.intent, directory, encoder: receiptEncoder)
        } else {
            let previous: IntentReceipt = try Self.getReceipt(ref.intent, directory, decoder: receiptDecoder)
            guard previous.ref == ref, previous.directory.inode == identity.inode, synchronizeDirectory(directory) == 0 else { throw SpeakerVaultError.corrupt }
        }
    }

    func hasClaimIntent(_ ref: SpeakerSampleVersion) throws -> Bool {
        try require(ref, .erase)
        var info = stat()
        if fstatat(directory, ref.intent, &info, AT_SYMLINK_NOFOLLOW) != 0 {
            guard errno == ENOENT else { throw SpeakerVaultError.unavailable }
            return false
        }
        let intent: IntentReceipt = try Self.getReceipt(ref.intent, directory, decoder: receiptDecoder)
        guard intent.ref == ref, intent.directory.inode == identity.inode else { throw SpeakerVaultError.corrupt }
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
        let key = try domainMasterKey()
        let fd = openat(directory, ref.filename, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        guard fd >= 0 else { throw SpeakerVaultError.unavailable }
        defer { close(fd) }
        var info = stat()
        guard fstat(fd, &info) == 0, Self.regularInfo(info),
              info.st_dev == identity.device, info.st_ino == receipt.file.inode,
              info.st_size > 28, info.st_size <= Self.maxSample + 28 else { throw SpeakerVaultError.corrupt }
        let blob = try SpeakerVaultPOSIXIO.readExact(fd: fd, expectedSize: Int(info.st_size), ioError: .corrupt, sizeError: .corrupt)
        do {
            return try AES.GCM.open(AES.GCM.SealedBox(combined:blob), using:key, authenticating:ref.aad)
        } catch {
            cachedDomainKey = nil
            throw error
        }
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
            guard Self.regularInfo(info),
                  info.st_dev == identity.device, info.st_ino == receipt.file.inode,
                  unlinkat(directory, name, 0) == 0 else { throw SpeakerVaultError.unavailable }
        }
        // Even if unlink succeeded on an earlier attempt and synchronization
        // failed, absence alone does not acknowledge a durable cleanup.
        guard synchronizeDirectory(directory) == 0 else { throw SpeakerVaultError.unavailable }
        return .removed
    }

    private struct EmptyRekeyIntentReceipt: Codable, Equatable {
        let version: Int
        let scope: SpeakerVaultScope
        let inode: UInt64
        let legacyKeychainPath: String
        let keyDigestSHA256: String
    }

    private static func writeReceiptAtomically<T: Encodable>(
        _ receipt: T,
        name: String,
        tmpName: String,
        dirFD: Int32
    ) throws {
        var stale = stat()
        if fstatat(dirFD, tmpName, &stale, AT_SYMLINK_NOFOLLOW) == 0 {
            guard Self.regularInfo(stale), unlinkat(dirFD, tmpName, 0) == 0 else {
                throw SpeakerVaultError.unsafeDirectory
            }
        }
        let tmpFD = openat(dirFD, tmpName, O_WRONLY | O_CLOEXEC | O_NOFOLLOW | O_CREAT | O_EXCL, 0o600)
        guard tmpFD >= 0 else { throw SpeakerVaultError.unavailable }
        do {
            let encoded = try JSONEncoder().encode(receipt)
            try SpeakerVaultPOSIXIO.writeAll(fd: tmpFD, data: encoded)
            guard fsync(tmpFD) == 0 else { throw SpeakerVaultError.unavailable }
        } catch {
            close(tmpFD)
            _ = unlinkat(dirFD, tmpName, 0)
            throw error
        }
        close(tmpFD)
        guard renameatx_np(dirFD, tmpName, dirFD, name, UInt32(RENAME_EXCL)) == 0 else {
            _ = unlinkat(dirFD, tmpName, 0)
            throw SpeakerVaultError.conflict
        }
        guard fsync(dirFD) == 0 else {
            throw SpeakerVaultError.unavailable
        }
    }

    private static func keySHA256Hex(_ key: SymmetricKey) -> String {
        key.withUnsafeBytes { raw in
            SHA256.hash(data: Data(raw)).map { String(format: "%02x", $0) }.joined()
        }
    }

    private static func domainHasNoCiphertextBlobs(dirPath: String) -> Bool {
        guard let entries = try? FileManager.default.contentsOfDirectory(atPath: dirPath) else {
            return false
        }
        return !entries.contains { $0.hasSuffix(".vsc") || $0.hasSuffix(".pending") }
    }

    private struct V2MigrationStampKey: Hashable {
        let parentDev: Int32
        let parentIno: UInt64
        let scope: SpeakerVaultScope
    }

    private struct V2MigrationStampValue: Equatable {
        let dirDev: Int32
        let dirIno: UInt64
        let dotDev: Int32
        let dotIno: UInt64
        let dotSize: Int64
        let dotMtimeSec: Int
        let dotMtimeNsec: Int
        let dotCtimeSec: Int
        let dotCtimeNsec: Int

        init(dir: SpeakerFileIdentity, dot: stat) {
            self.dirDev = dir.device
            self.dirIno = dir.inode
            self.dotDev = dot.st_dev
            self.dotIno = dot.st_ino
            self.dotSize = Int64(dot.st_size)
            self.dotMtimeSec = dot.st_mtimespec.tv_sec
            self.dotMtimeNsec = dot.st_mtimespec.tv_nsec
            self.dotCtimeSec = dot.st_ctimespec.tv_sec
            self.dotCtimeNsec = dot.st_ctimespec.tv_nsec
        }
    }

    private static let v2StampLock = NSLock()
    private static var v2MigrationStamps: [V2MigrationStampKey: V2MigrationStampValue] = [:]
    private static let maxV2MigrationStamps = 256
    private static var v2StampHitsCount: Int = 0

    static func resetV2MigrationStampCacheForTesting() {
        v2StampLock.lock()
        v2MigrationStamps.removeAll()
        v2StampHitsCount = 0
        v2StampLock.unlock()
    }

    static var v2MigrationStampHitCountForTesting: Int {
        v2StampLock.lock()
        defer { v2StampLock.unlock() }
        return v2StampHitsCount
    }

    private static func recordV2MigrationStamp(key: V2MigrationStampKey, value: V2MigrationStampValue) {
        v2StampLock.lock()
        if v2MigrationStamps.count >= maxV2MigrationStamps && v2MigrationStamps[key] == nil {
            v2MigrationStamps.removeAll(keepingCapacity: true)
        }
        v2MigrationStamps[key] = value
        v2StampLock.unlock()
    }

    /// Migrates a legacy V1 file-keychain domain receipt (`.domain` with `keychain != nil`)
    /// to a V2 receipt (`keychain == nil`) backed by `destinationKeys`, tolerating `st_ino`
    /// rotation caused by macOS `securityd` atomic rewrites of `.keychain-db` while still
    /// enforcing canonical path, same device, UID ownership, 0600 permissions, and single link.
    /// When `allowEmptyDomainRekey` is true and the legacy keychain item cannot be read (e.g.
    /// orphaned by a deleted unsigned dev build), re-keys ONLY if zero `.vsc`/`.pending`
    /// ciphertext blobs remain in the domain directory.
    static func migrateLegacyKeychainIfNeeded(
        parent: URL,
        scope: SpeakerVaultScope,
        expectedLegacyKeychainPath: String,
        legacyService: String = "com.zsjh.workbench.speaker-vault.v1",
        allowEmptyDomainRekey: Bool = false,
        unlockLegacyKeychain: @escaping (SecKeychain) throws -> Void,
        importKey: (SymmetricKey) throws -> Void,
        destinationKeys: any SpeakerMasterKeyProvider,
        ownerSessionActive: @escaping () -> Bool
    ) throws -> LegacyMigrationOutcome {
        guard ownerSessionActive() else { throw SpeakerVaultError.unauthorized }
        let domainName = [scope.owner, scope.project, scope.domain].map(\.uuidString).joined(separator: ".")
        let location = parent.appendingPathComponent(domainName, isDirectory: true)
        do {
            let flags = O_RDONLY | O_CLOEXEC | O_DIRECTORY | O_NOFOLLOW
            let parentFD = open(parent.path, flags)
            if parentFD < 0 {
                if errno == ENOENT { return .notNeeded }
                throw SpeakerVaultError.unavailable
            }
            defer { close(parentFD) }
            let parentIdentity = try Self.directoryIdentity(parentFD)
            let fd = openat(parentFD, domainName, flags)
            if fd < 0 {
                if errno == ENOENT { return .notNeeded }
                throw SpeakerVaultError.unavailable
            }
            defer { close(fd) }
            let identity = try Self.directoryIdentity(fd)
            guard identity.device == parentIdentity.device else { throw SpeakerVaultError.unsafeDirectory }
            var dotStat = stat()
            if fstatat(fd, ".domain", &dotStat, AT_SYMLINK_NOFOLLOW) != 0 {
                if errno == ENOENT { return .notNeeded }
                throw SpeakerVaultError.unavailable
            }
            let stampKey = V2MigrationStampKey(parentDev: parentIdentity.device, parentIno: parentIdentity.inode, scope: scope)
            var quickRekeyStat = stat()
            let noRekeyFile = fstatat(fd, ".rekeying", &quickRekeyStat, AT_SYMLINK_NOFOLLOW) != 0 && errno == ENOENT
            if noRekeyFile, Self.regularInfo(dotStat) {
                let candidate = V2MigrationStampValue(dir: identity, dot: dotStat)
                v2StampLock.lock()
                let hit = v2MigrationStamps[stampKey] == candidate
                if hit { v2StampHitsCount += 1 }
                v2StampLock.unlock()
                if hit {
                    return .notNeeded
                }
            }
            guard flock(fd, LOCK_EX | LOCK_NB) == 0 else { throw SpeakerVaultError.unavailable }
            if fstatat(fd, ".domain", &dotStat, AT_SYMLINK_NOFOLLOW) != 0 {
                if errno == ENOENT { return .notNeeded }
                throw SpeakerVaultError.unavailable
            }
            let receipt: DirectoryReceipt = try Self.getReceipt(".domain", fd)
            guard receipt.scope == scope, receipt.identity.inode == identity.inode else {
                throw SpeakerVaultError.unsafeDirectory
            }
            guard let legacyTarget = receipt.keychain else {
                var staleRekey = stat()
                if fstatat(fd, ".rekeying", &staleRekey, AT_SYMLINK_NOFOLLOW) == 0,
                   Self.regularInfo(staleRekey) {
                    _ = unlinkat(fd, ".rekeying", 0)
                    _ = fsync(fd)
                }
                if fstatat(fd, ".domain", &dotStat, AT_SYMLINK_NOFOLLOW) == 0, Self.regularInfo(dotStat) {
                    Self.recordV2MigrationStamp(key: stampKey, value: V2MigrationStampValue(dir: identity, dot: dotStat))
                }
                return .notNeeded
            }
            try Self.assertExcludedFromBackup(fd)
            guard legacyTarget.path == expectedLegacyKeychainPath else {
                throw SpeakerVaultError.unsafeDirectory
            }
            let migratedMasterKey: SymmetricKey
            do {
                var kcInfo = stat()
                guard lstat(expectedLegacyKeychainPath, &kcInfo) == 0,
                      Self.regularInfo(kcInfo),
                      kcInfo.st_dev == parentIdentity.device else {
                    throw SpeakerVaultError.unavailable
                }
                let currentTarget = try SpeakerKeychainTarget(path: expectedLegacyKeychainPath)
                let legacyKeys = FileKeychainSpeakerKeys(
                    target: currentTarget,
                    service: legacyService,
                    unlock: unlockLegacyKeychain
                )
                let existingMaster = try legacyKeys.read(domain: scope.domain)
                try importKey(existingMaster)
                migratedMasterKey = existingMaster
            } catch let error as SpeakerVaultError where error == .conflict {
                throw error
            } catch {
                guard allowEmptyDomainRekey, Self.domainHasNoCiphertextBlobs(dirPath: location.path) else {
                    throw error
                }
                // Check destination key store first: if login keychain is locked, readIfPresent
                // throws .unavailable immediately without touching any on-disk .rekeying receipt.
                let existingDest = try destinationKeys.readIfPresent(domain: scope.domain)
                var rekeyStat = stat()
                let hasRekeyReceipt: Bool
                if fstatat(fd, ".rekeying", &rekeyStat, AT_SYMLINK_NOFOLLOW) == 0 {
                    guard Self.regularInfo(rekeyStat) else {
                        throw SpeakerVaultError.conflict
                    }
                    hasRekeyReceipt = true
                } else if errno == ENOENT {
                    hasRekeyReceipt = false
                } else {
                    throw SpeakerVaultError.unavailable
                }

                if hasRekeyReceipt {
                    let intent: EmptyRekeyIntentReceipt
                    do {
                        intent = try Self.getReceipt(".rekeying", fd)
                    } catch {
                        throw SpeakerVaultError.conflict
                    }
                    guard intent.version == 1,
                          intent.scope == scope,
                          intent.inode == identity.inode,
                          intent.legacyKeychainPath == expectedLegacyKeychainPath,
                          intent.keyDigestSHA256.count == 64 else {
                        throw SpeakerVaultError.conflict
                    }
                    if let existingDest {
                        guard Self.keySHA256Hex(existingDest) == intent.keyDigestSHA256 else {
                            throw SpeakerVaultError.conflict
                        }
                        migratedMasterKey = existingDest
                    } else {
                        guard unlinkat(fd, ".rekeying", 0) == 0 else {
                            throw SpeakerVaultError.unavailable
                        }
                        let freshKey = SymmetricKey(size: .bits256)
                        let freshIntent = EmptyRekeyIntentReceipt(
                            version: 1,
                            scope: scope,
                            inode: identity.inode,
                            legacyKeychainPath: expectedLegacyKeychainPath,
                            keyDigestSHA256: Self.keySHA256Hex(freshKey)
                        )
                        try Self.writeReceiptAtomically(
                            freshIntent,
                            name: ".rekeying",
                            tmpName: ".rekeying.tmp",
                            dirFD: fd
                        )
                        try importKey(freshKey)
                        migratedMasterKey = freshKey
                    }
                } else {
                    if existingDest != nil {
                        throw SpeakerVaultError.conflict
                    }
                    let freshKey = SymmetricKey(size: .bits256)
                    let freshIntent = EmptyRekeyIntentReceipt(
                        version: 1,
                        scope: scope,
                        inode: identity.inode,
                        legacyKeychainPath: expectedLegacyKeychainPath,
                        keyDigestSHA256: Self.keySHA256Hex(freshKey)
                    )
                    try Self.writeReceiptAtomically(
                        freshIntent,
                        name: ".rekeying",
                        tmpName: ".rekeying.tmp",
                        dirFD: fd
                    )
                    try importKey(freshKey)
                    migratedMasterKey = freshKey
                }
            }
            let verifiedKey = try destinationKeys.read(domain: scope.domain)
            guard verifiedKey.withUnsafeBytes({ Data($0) }) == migratedMasterKey.withUnsafeBytes({ Data($0) }) else {
                throw SpeakerVaultError.unavailable
            }
            let tmpName = ".domain.migrating"
            var stale = stat()
            if fstatat(fd, tmpName, &stale, AT_SYMLINK_NOFOLLOW) == 0 {
                guard Self.regularInfo(stale), unlinkat(fd, tmpName, 0) == 0 else {
                    throw SpeakerVaultError.unsafeDirectory
                }
            }
            let tmpFD = openat(fd, tmpName, O_WRONLY | O_CLOEXEC | O_NOFOLLOW | O_CREAT | O_EXCL, 0o600)
            guard tmpFD >= 0 else { throw SpeakerVaultError.unavailable }
            do {
                let encoded = try JSONEncoder().encode(DirectoryReceipt(scope: scope, identity: identity, keychain: nil))
                try SpeakerVaultPOSIXIO.writeAll(fd: tmpFD, data: encoded)
                guard fsync(tmpFD) == 0 else { throw SpeakerVaultError.unavailable }
            } catch {
                close(tmpFD)
                _ = unlinkat(fd, tmpName, 0)
                throw error
            }
            close(tmpFD)
            guard try Self.directoryIdentity(fd) == identity,
                  renameat(fd, tmpName, fd, ".domain") == 0 else {
                _ = unlinkat(fd, tmpName, 0)
                throw SpeakerVaultError.unavailable
            }
            var completedRekey = stat()
            if fstatat(fd, ".rekeying", &completedRekey, AT_SYMLINK_NOFOLLOW) == 0 {
                _ = unlinkat(fd, ".rekeying", 0)
            }
            guard fsync(fd) == 0, fsync(parentFD) == 0 else {
                throw SpeakerVaultError.unavailable
            }
            var finalDotStat = stat()
            if fstatat(fd, ".domain", &finalDotStat, AT_SYMLINK_NOFOLLOW) == 0, Self.regularInfo(finalDotStat) {
                Self.recordV2MigrationStamp(key: stampKey, value: V2MigrationStampValue(dir: identity, dot: finalDotStat))
            }
        }
        // Lock on `fd` has been released; confirm normal V2 reopen succeeds.
        _ = try SpeakerVault(
            parent: parent,
            scope: scope,
            mode: .use,
            keys: destinationKeys,
            ownerSessionActive: ownerSessionActive
        ) { _, _ in false }
        return .migrated
    }

    /// Returns true if any domain directory under `parent` still has a `.domain` receipt
    /// referencing a legacy file keychain (or cannot be verified as V2).
    static func hasAnyLegacyKeychainReference(parent: URL) -> Bool {
        let flags = O_RDONLY | O_CLOEXEC | O_DIRECTORY | O_NOFOLLOW
        let parentFD = open(parent.path, flags)
        guard parentFD >= 0 else { return true }
        defer { close(parentFD) }
        guard let entries = try? FileManager.default.contentsOfDirectory(atPath: parent.path) else {
            return true
        }
        for name in entries {
            var st = stat()
            guard fstatat(parentFD, name, &st, AT_SYMLINK_NOFOLLOW) == 0,
                  (st.st_mode & S_IFMT) == S_IFDIR else { continue }
            let subFD = openat(parentFD, name, flags)
            guard subFD >= 0 else { return true }
            defer { close(subFD) }
            var dotStat = stat()
            if fstatat(subFD, ".domain", &dotStat, AT_SYMLINK_NOFOLLOW) != 0 {
                if errno == ENOENT { continue }
                return true
            }
            guard let receipt: DirectoryReceipt = try? Self.getReceipt(".domain", subFD) else {
                return true
            }
            if receipt.keychain != nil {
                return true
            }
        }
        return false
    }
}
