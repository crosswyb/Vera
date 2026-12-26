import AudioCore
import CryptoKit
import Darwin
import Foundation
import Security

@main
struct SpeakerLocalEngineSmoke {
    static func main() throws {
        // 1. Verify pinned CoreML manifest integrity (exact byte counts & sha256 hex length)
        precondition(SpeakerModelManifest.files.count == 15, "manifest must pin all 15 CoreML files")
        precondition(SpeakerModelManifest.totalBytes == 59_872_965, "pinned total bytes mismatch: \(SpeakerModelManifest.totalBytes)")
        for file in SpeakerModelManifest.files {
            precondition(file.sha256.count == 64, "invalid sha256 length for \(file.localPath)")
            precondition(file.bytes > 0, "invalid byte count for \(file.localPath)")
            precondition(!file.localPath.contains(".."), "path traversal in manifest")
        }

        // 2. Verify production local suggestion matcher (default SpeakerMatcher() stays fail-closed,
        // verified by test-speaker-matcher.sh; here verify local suggestion thresholds & rules)
        precondition(SpeakerMatcher.localSuggestionFloor == 0.62, "unexpected localSuggestionFloor")
        precondition(SpeakerMatcher.localSuggestionMargin == 0.08, "unexpected localSuggestionMargin")

        func vec256(_ c0: Float, _ c1: Float, _ c2: Float = 0) -> [Float] {
            var v = [Float](repeating: 0, count: 256)
            v[0] = c0
            v[1] = c1
            v[2] = c2
            return v
        }

        let unitA = vec256(1, 0)
        let unitB = vec256(0, 1)
        let nearA = vec256(0.92, 0.39) // cosine with unitA = 0.92 >= 0.62, margin vs B = 0.53 >= 0.08
        let ambiguousAB = vec256(0.71, 0.70) // margin = 0.01 < 0.08 -> must stay nil!
        let weakA = vec256(0.55, 0.0, 0.835) // cosine = 0.55 < 0.62 -> must stay nil!

        let templates: [String: [[Float]]] = [
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": [unitA],
            "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb": [unitB],
        ]

        // Wrong-dimension query must fail closed
        precondition(SpeakerMatcher.matchLocalEmbedding(queries: [[1, 0, 0, 0]], templatesByProfile: templates) == nil, "wrong dim must be nil")

        guard let strong = SpeakerMatcher.matchLocalEmbedding(queries: [nearA], templatesByProfile: templates) else {
            fatalError("Expected strong local suggestion for nearA")
        }
        precondition(strong.profileID == "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "wrong profile matched")
        precondition(strong.confidenceBand == "high", "expected high confidence band for 0.92")

        let rejected = SpeakerMatcher.matchLocalEmbedding(
            queries: [nearA],
            templatesByProfile: templates,
            rejectedProfileIDs: ["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]
        )
        precondition(rejected == nil, "rejected profile must not be suggested again")

        let amb = SpeakerMatcher.matchLocalEmbedding(queries: [ambiguousAB], templatesByProfile: templates)
        precondition(amb == nil, "ambiguous margin must stay anonymous")

        let weak = SpeakerMatcher.matchLocalEmbedding(queries: [weakA], templatesByProfile: templates)
        precondition(weak == nil, "below-floor similarity must stay anonymous")

        // Multi-channel profile (e.g. one low-similarity cross-channel template + one matching same-channel
        // template) must match via its best template rather than diluting below the 0.62 floor via median/mean.
        let sameChannelA = vec256(0.78, 0.0, 0.62578)   // cos(unitA) = 0.78
        let crossChannelA = vec256(0.44, 0.0, 0.897998) // cos(unitA) = 0.44 (old median = 0.61 < 0.62)
        let otherB = vec256(0.40, 0.916515, 0.0)        // cos(unitA) = 0.40
        let closeB = vec256(0.72, 0.693974, 0.0)        // cos(unitA) = 0.72
        let multiChannelTemplates: [String: [[Float]]] = [
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": [crossChannelA, sameChannelA],
            "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb": [otherB],
        ]
        guard let crossChannelHit = SpeakerMatcher.matchLocalEmbedding(queries: [unitA], templatesByProfile: multiChannelTemplates) else {
            fatalError("Expected multi-channel profile to match via best enrolled template")
        }
        precondition(crossChannelHit.profileID == "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "wrong profile matched in multi-channel case")
        precondition(crossChannelHit.confidenceBand == "high", "expected high band for 0.78 best-template match with 0.38 margin")

        // Runner-up margin guardrail must also score runner-up by its best template (0.78 - 0.72 = 0.06 < 0.08 -> nil).
        let tightRunnerUpTemplates: [String: [[Float]]] = [
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": [crossChannelA, sameChannelA],
            "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb": [otherB, closeB],
        ]
        precondition(
            SpeakerMatcher.matchLocalEmbedding(queries: [unitA], templatesByProfile: tightRunnerUpTemplates) == nil,
            "best-template runner-up within margin must stay anonymous"
        )

        // >= 4 query outlier trimming (1-of-5 outlier trimmed -> matches A; 2-of-4 bimodal < 75% inliers -> nil).
        let trimmedHit = SpeakerMatcher.matchLocalEmbedding(
            queries: [unitA, unitA, unitA, unitA, vec256(-1, 0)],
            templatesByProfile: templates
        )
        precondition(trimmedHit?.profileID == "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "1-of-5 outlier turn must be trimmed cleanly")
        let bimodalVeto = SpeakerMatcher.matchLocalEmbedding(
            queries: [unitA, unitA, unitB, unitB],
            templatesByProfile: ["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": [unitA]]
        )
        precondition(bimodalVeto == nil, "2-of-4 bimodal group queries (<75% inliers) must abstain")

        // Enrollment collision & existing template collision detection (>= 0.60, lexicographical tie-break).
        let collidingGallery: [String: [[Float]]] = [
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": [unitA],
            "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb": [vec256(0.65, 0.759934)],
            "cccccccccccccccccccccccccccccccc": [vec256(0.65, -0.759934)],
        ]
        let conflictHit = SpeakerMatcher.findConflictingProfile(
            candidate: unitA,
            targetProfileID: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            templatesByProfile: collidingGallery
        )
        precondition(conflictHit == "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "expected lexicographical tie-break to b..b, got \(String(describing: conflictHit))")
        let detectedPairs = SpeakerMatcher.detectTemplateCollisions(templatesByProfile: collidingGallery)
        precondition(
            detectedPairs == [
                ["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"],
                ["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "cccccccccccccccccccccccccccccccc"],
            ],
            "unexpected collision pairs: \(detectedPairs)"
        )

        // Verify scratch cleanup entrypoint links cleanly and is a safe no-op when empty.
        SpeakerPinnedCoreML.cleanupAllIsolatedScratchDirectories()

        // 3. Verify POSIX realpath canonicalization allows FileKeychainSpeakerKeys + SpeakerVault
        // to create, stage, and re-read AES-GCM templates even under macOS /tmp -> /private/tmp symlink paths.
        var tmpl = Array("/tmp/vera-vault-smoke-XXXXXX".utf8CString)
        precondition(mkdtemp(&tmpl) != nil, "mkdtemp failed")
        let symlinkParent = URL(fileURLWithPath: String(cString: tmpl), isDirectory: true)
        defer { try? FileManager.default.removeItem(at: symlinkParent) }
        guard let cReal = Darwin.realpath(symlinkParent.path, nil) else {
            fatalError("realpath failed")
        }
        let realParent = URL(fileURLWithPath: String(cString: cReal), isDirectory: true)
        free(cReal)
        let vaultDir = realParent.appendingPathComponent("SpeakerVault", isDirectory: true)
        try FileManager.default.createDirectory(at: vaultDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        let kcPath = vaultDir.appendingPathComponent("smoke.keychain-db").path
        let pass = Array("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef".utf8)
        var createdKC: SecKeychain?
        precondition(SecKeychainCreate(kcPath, UInt32(pass.count), pass, false, nil, &createdKC) == errSecSuccess, "SecKeychainCreate failed")
        precondition(chmod(kcPath, 0o600) == 0, "chmod failed")
        let target = try SpeakerKeychainTarget(path: kcPath)
        let keys = FileKeychainSpeakerKeys(target: target, service: "com.zsjh.workbench.smoke") { kc in
            guard SecKeychainUnlock(kc, UInt32(pass.count), pass, true) == errSecSuccess else {
                throw SpeakerVaultError.unavailable
            }
        }
        let scope = SpeakerVaultScope(project: UUID(), owner: UUID(), domain: UUID())
        do {
            let created = try SpeakerVault(parent: vaultDir, scope: scope, mode: .create, keys: keys, ownerSessionActive: { true }) { _, _ in false }
            _ = created
        }
        precondition(chmod(kcPath, 0o600) == 0, "post-create chmod failed")
        var mutableKC = URL(fileURLWithPath: kcPath)
        var kcVals = URLResourceValues()
        kcVals.isExcludedFromBackup = true
        try mutableKC.setResourceValues(kcVals)
        let settledTarget = try SpeakerKeychainTarget(path: kcPath)
        let settledKeys = FileKeychainSpeakerKeys(target: settledTarget, service: "com.zsjh.workbench.smoke") { kc in
            guard SecKeychainUnlock(kc, UInt32(pass.count), pass, true) == errSecSuccess else {
                throw SpeakerVaultError.unavailable
            }
        }
        let ref = SpeakerSampleVersion(scope: scope, profile: UUID(), source: UUID(), modelGeneration: SpeakerModelManifest.productionEmbeddingGeneration, version: 1)
        let payload = nearA.withUnsafeBytes { Data($0) }
        do {
            let writer = try SpeakerVault(parent: vaultDir, scope: scope, mode: .use, keys: settledKeys, ownerSessionActive: { true }) { r, op in r == ref && op == .stage }
            try writer.recordClaimIntent(ref)
            try writer.stage(payload, as: ref)
            try writer.verifyPublishedStage(ref)
        }
        do {
            let reader = try SpeakerVault(parent: vaultDir, scope: scope, mode: .use, keys: settledKeys, ownerSessionActive: { true }) { r, op in r == ref && op == .read }
            let readBack = try reader.read(ref)
            precondition(readBack == payload, "AES-GCM roundtrip mismatch")
        }
        do {
            let cleaner = try SpeakerVault(parent: vaultDir, scope: scope, mode: .cleanup, ownerSessionActive: { true }) { r, op in r == ref && op == .erase }
            let erasure = try cleaner.erase(ref, attestUnallocated: true)
            precondition(erasure == .removed, "expected .removed on erase")
        }

        // 4. Verify lossless V1 -> V2 migration even after securityd atomically rewrites the legacy
        // file keychain to a new inode (e.g. after clicking "Always Allow"), plus isolated->login
        // promotion and fail-closed behavior when the login keychain is locked.
        let v1Dir = realParent.appendingPathComponent("SpeakerVaultV1Migration", isDirectory: true)
        try FileManager.default.createDirectory(at: v1Dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        let v1KCPath = v1Dir.appendingPathComponent("vera-speaker-vault.keychain-db").path
        var v1KC: SecKeychain?
        precondition(SecKeychainCreate(v1KCPath, UInt32(pass.count), pass, false, nil, &v1KC) == errSecSuccess, "v1 SecKeychainCreate failed")
        precondition(chmod(v1KCPath, 0o600) == 0, "v1 chmod failed")
        let v1InitTarget = try SpeakerKeychainTarget(path: v1KCPath)
        let v1InitKeys = FileKeychainSpeakerKeys(target: v1InitTarget, service: "com.zsjh.workbench.speaker-vault.v1") { kc in
            guard SecKeychainUnlock(kc, UInt32(pass.count), pass, true) == errSecSuccess else {
                throw SpeakerVaultError.unavailable
            }
        }
        let v1Scope = SpeakerVaultScope(project: UUID(), owner: UUID(), domain: UUID())
        do {
            _ = try SpeakerVault(parent: v1Dir, scope: v1Scope, mode: .create, keys: v1InitKeys, ownerSessionActive: { true }) { _, _ in false }
        }
        precondition(chmod(v1KCPath, 0o600) == 0, "v1 post-create chmod failed")
        var v1KCMutable = URL(fileURLWithPath: v1KCPath)
        try v1KCMutable.setResourceValues(kcVals)
        let v1SettledTarget = try SpeakerKeychainTarget(path: v1KCPath)
        let v1SettledKeys = FileKeychainSpeakerKeys(target: v1SettledTarget, service: "com.zsjh.workbench.speaker-vault.v1") { kc in
            guard SecKeychainUnlock(kc, UInt32(pass.count), pass, true) == errSecSuccess else {
                throw SpeakerVaultError.unavailable
            }
        }
        let v1Ref = SpeakerSampleVersion(scope: v1Scope, profile: UUID(), source: UUID(), modelGeneration: SpeakerModelManifest.productionEmbeddingGeneration, version: 1)
        do {
            let writer = try SpeakerVault(parent: v1Dir, scope: v1Scope, mode: .use, keys: v1SettledKeys, ownerSessionActive: { true }) { r, op in r == v1Ref && op == .stage }
            try writer.recordClaimIntent(v1Ref)
            try writer.stage(payload, as: v1Ref)
            try writer.verifyPublishedStage(v1Ref)
        }
        precondition(SpeakerVault.hasAnyLegacyKeychainReference(parent: v1Dir), "V1 receipt must report legacy reference")

        // Simulate macOS securityd atomic rewrite changing vera-speaker-vault.keychain-db inode.
        var oldSt = stat()
        precondition(lstat(v1KCPath, &oldSt) == 0, "lstat old v1 kc failed")
        let rewrittenPath = v1KCPath + ".rewritten"
        let kcBytes = try Data(contentsOf: URL(fileURLWithPath: v1KCPath))
        try kcBytes.write(to: URL(fileURLWithPath: rewrittenPath))
        precondition(chmod(rewrittenPath, 0o600) == 0, "rewritten chmod failed")
        precondition(rename(rewrittenPath, v1KCPath) == 0, "atomic rename over v1 kc failed")
        var newSt = stat()
        precondition(lstat(v1KCPath, &newSt) == 0 && newSt.st_ino != oldSt.st_ino, "expected mutated inode after atomic rewrite")

        // Confirm legacy mode: .use fails with mutated inode (reproducing build 85 lockout).
        let mutatedTarget = try SpeakerKeychainTarget(path: v1KCPath)
        let mutatedOldKeys = FileKeychainSpeakerKeys(target: mutatedTarget, service: "com.zsjh.workbench.speaker-vault.v1") { kc in
            guard SecKeychainUnlock(kc, UInt32(pass.count), pass, true) == errSecSuccess else {
                throw SpeakerVaultError.unavailable
            }
        }
        var oldUseFailed = false
        do {
            _ = try SpeakerVault(parent: v1Dir, scope: v1Scope, mode: .use, keys: mutatedOldKeys, ownerSessionActive: { true }) { _, _ in false }
        } catch SpeakerVaultError.unavailable {
            oldUseFailed = true
        }
        precondition(oldUseFailed, "legacy V1 reopen must reject mutated inode before migration")

        // Create an isolated simulated login keychain so CI never touches the host login.keychain-db.
        let simLoginPath = realParent.appendingPathComponent("sim-login.keychain-db").path
        var simLoginKC: SecKeychain?
        let simCreateStatus = SecKeychainCreate(simLoginPath, UInt32(pass.count), pass, false, nil, &simLoginKC)
        precondition(simCreateStatus == errSecSuccess && simLoginKC != nil, "sim-login SecKeychainCreate failed: \(simCreateStatus)")
        precondition(chmod(simLoginPath, 0o600) == 0, "sim-login chmod failed")
        var simStatus: SecKeychainStatus = 0
        precondition(SecKeychainGetStatus(simLoginKC!, &simStatus) == errSecSuccess
                     && (simStatus & SecKeychainStatus(kSecUnlockStateStatus)) != 0,
                     "sim-login must start unlocked")
        let loginKeys = LoginKeychainSpeakerKeys(service: "com.zsjh.workbench.smoke.master.v2") {
            var kc: SecKeychain?
            guard SecKeychainOpen(simLoginPath, &kc) == errSecSuccess, let kc else {
                throw SpeakerVaultError.unavailable
            }
            var status: SecKeychainStatus = 0
            guard SecKeychainGetStatus(kc, &status) == errSecSuccess,
                  (status & SecKeychainStatus(kSecUnlockStateStatus)) != 0 else {
                throw SpeakerVaultError.unavailable
            }
            return kc
        }

        // Run V1 -> V2 migration despite mutated inode.
        let migrationOutcome = try SpeakerVault.migrateLegacyKeychainIfNeeded(
            parent: v1Dir,
            scope: v1Scope,
            expectedLegacyKeychainPath: v1KCPath,
            legacyService: "com.zsjh.workbench.speaker-vault.v1",
            unlockLegacyKeychain: { kc in
                guard SecKeychainUnlock(kc, UInt32(pass.count), pass, true) == errSecSuccess else {
                    throw SpeakerVaultError.unavailable
                }
            },
            importKey: { key in
                try loginKeys.importKey(key, domain: v1Scope.domain)
            },
            destinationKeys: loginKeys,
            ownerSessionActive: { true }
        )
        precondition(migrationOutcome == .migrated, "expected .migrated outcome")
        precondition(!SpeakerVault.hasAnyLegacyKeychainReference(parent: v1Dir), "legacy reference must be cleared after migration")

        // Idempotent second call returns .notNeeded even after deleting the old keychain file.
        try FileManager.default.removeItem(atPath: v1KCPath)
        let secondOutcome = try SpeakerVault.migrateLegacyKeychainIfNeeded(
            parent: v1Dir,
            scope: v1Scope,
            expectedLegacyKeychainPath: v1KCPath,
            unlockLegacyKeychain: { _ in fatalError("must not unlock after V2 migration") },
            importKey: { _ in fatalError("must not re-import after V2 migration") },
            destinationKeys: loginKeys,
            ownerSessionActive: { true }
        )
        precondition(secondOutcome == .notNeeded, "second migration check must be .notNeeded")

        // Verify original V1 .vsc template decrypts cleanly AND a new enrollment writes cleanly.
        do {
            let reader = try SpeakerVault(parent: v1Dir, scope: v1Scope, mode: .use, keys: loginKeys, ownerSessionActive: { true }) { r, op in r == v1Ref && op == .read }
            let decrypted = try reader.read(v1Ref)
            precondition(decrypted == payload, "migrated V1 sample decryption mismatch")
        }
        let v2Ref = SpeakerSampleVersion(scope: v1Scope, profile: UUID(), source: UUID(), modelGeneration: SpeakerModelManifest.productionEmbeddingGeneration, version: 1)
        let payload2 = unitB.withUnsafeBytes { Data($0) }
        do {
            let writer = try SpeakerVault(parent: v1Dir, scope: v1Scope, mode: .use, keys: loginKeys, ownerSessionActive: { true }) { r, op in r == v2Ref && op == .stage }
            try writer.recordClaimIntent(v2Ref)
            try writer.stage(payload2, as: v2Ref)
            try writer.verifyPublishedStage(v2Ref)
        }
        do {
            let reader = try SpeakerVault(parent: v1Dir, scope: v1Scope, mode: .use, keys: loginKeys, ownerSessionActive: { true }) { r, op in r == v2Ref && op == .read }
            let decrypted2 = try reader.read(v2Ref)
            precondition(decrypted2 == payload2, "post-migration new sample decryption mismatch")
        }

        // 5. Verify IsolatedFileSpeakerKeys round-trip, promotion into LoginKeychainSpeakerKeys,
        // and fail-closed behavior when the login keychain is locked.
        let isoDir = realParent.appendingPathComponent("SpeakerVaultIsolated", isDirectory: true)
        try FileManager.default.createDirectory(at: isoDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        let isoKeys = IsolatedFileSpeakerKeys(root: isoDir)
        let isoScope = SpeakerVaultScope(project: UUID(), owner: UUID(), domain: UUID())
        let isoRef = SpeakerSampleVersion(scope: isoScope, profile: UUID(), source: UUID(), modelGeneration: SpeakerModelManifest.productionEmbeddingGeneration, version: 1)
        do {
            _ = try SpeakerVault(parent: isoDir, scope: isoScope, mode: .create, keys: isoKeys, ownerSessionActive: { true }) { _, _ in false }
            let writer = try SpeakerVault(parent: isoDir, scope: isoScope, mode: .use, keys: isoKeys, ownerSessionActive: { true }) { r, op in r == isoRef && op == .stage }
            try writer.recordClaimIntent(isoRef)
            try writer.stage(payload, as: isoRef)
            try writer.verifyPublishedStage(isoRef)
        }
        precondition(isoKeys.hasKey(domain: isoScope.domain), "isolated key file must exist")
        let promotedKey = try isoKeys.read(domain: isoScope.domain)
        try loginKeys.importKey(promotedKey, domain: isoScope.domain)
        // Re-importing the exact same 32-byte key must be idempotent.
        try loginKeys.importKey(promotedKey, domain: isoScope.domain)
        // Importing a different 32-byte key for an existing domain must NEVER call SecItemDelete
        // to overwrite the login keychain master key; it must fail closed with .conflict.
        var loginOverwriteRejected = false
        do {
            try loginKeys.importKey(SymmetricKey(size: .bits256), domain: isoScope.domain)
        } catch SpeakerVaultError.conflict {
            loginOverwriteRejected = true
        }
        precondition(loginOverwriteRejected, "LoginKeychainSpeakerKeys.importKey must reject differing key with .conflict")
        let preservedLoginKey = try loginKeys.read(domain: isoScope.domain)
        precondition(preservedLoginKey.withUnsafeBytes({ Data($0) }) == promotedKey.withUnsafeBytes({ Data($0) }),
                     "LoginKeychainSpeakerKeys.importKey must preserve original key bytes on conflict")

        // Verify IsolatedFileSpeakerKeys.importKey also enforces idempotent same-key / .conflict on differing key.
        do {
            let isoConflictDomain = UUID()
            let initialConflictIsoKey = try isoKeys.create(domain: isoConflictDomain)
            try isoKeys.importKey(initialConflictIsoKey, domain: isoConflictDomain)
            var isoOverwriteRejected = false
            do {
                try isoKeys.importKey(SymmetricKey(size: .bits256), domain: isoConflictDomain)
            } catch SpeakerVaultError.conflict {
                isoOverwriteRejected = true
            }
            precondition(isoOverwriteRejected, "IsolatedFileSpeakerKeys.importKey must reject differing key with .conflict")
            let preservedIsoKey = try isoKeys.read(domain: isoConflictDomain)
            precondition(preservedIsoKey.withUnsafeBytes({ Data($0) }) == initialConflictIsoKey.withUnsafeBytes({ Data($0) }),
                         "IsolatedFileSpeakerKeys.importKey must preserve original key bytes on conflict")
            try isoKeys.delete(domain: isoConflictDomain)
        }

        try isoKeys.delete(domain: isoScope.domain)
        precondition(!isoKeys.hasKey(domain: isoScope.domain), "isolated key file must be removed after promotion")
        do {
            let reader = try SpeakerVault(parent: isoDir, scope: isoScope, mode: .use, keys: loginKeys, ownerSessionActive: { true }) { r, op in r == isoRef && op == .read }
            let promotedRead = try reader.read(isoRef)
            precondition(promotedRead == payload, "promoted isolated sample decryption mismatch")
        }

        // 6. Verify APFS reboot st_dev shift resilience on persisted .domain and .receipt files
        // while keeping live same-mount checks and inode tamper detection strict.
        let rebootDomainName = [isoScope.owner, isoScope.project, isoScope.domain].map(\.uuidString).joined(separator: ".")
        let rebootDomainURL = isoDir.appendingPathComponent(rebootDomainName, isDirectory: true)
        let dotDomainURL = rebootDomainURL.appendingPathComponent(".domain")
        let receiptName = [isoRef.profile.uuidString, isoRef.source.uuidString, isoRef.modelGeneration.uuidString, String(isoRef.version)].joined(separator: ".") + ".receipt"
        let receiptURL = rebootDomainURL.appendingPathComponent(receiptName)
        func rewriteJSONDeviceField(at url: URL, keyPath: [String], xorMask: Int64) throws {
            var obj = try JSONSerialization.jsonObject(with: Data(contentsOf: url)) as! [String: Any]
            func mutate(_ dict: [String: Any], keys: ArraySlice<String>) -> [String: Any] {
                var out = dict
                guard let head = keys.first else { return out }
                if keys.count == 1 {
                    let prev = (out[head] as! NSNumber).int64Value
                    out[head] = prev ^ xorMask
                } else {
                    out[head] = mutate(out[head] as! [String: Any], keys: keys.dropFirst())
                }
                return out
            }
            obj = mutate(obj, keys: keyPath[...])
            let encoded = try JSONSerialization.data(withJSONObject: obj)
            try encoded.write(to: url)
            precondition(chmod(url.path, 0o600) == 0, "chmod rewritten receipt failed")
        }
        try rewriteJSONDeviceField(at: dotDomainURL, keyPath: ["identity", "device"], xorMask: 1)
        try rewriteJSONDeviceField(at: receiptURL, keyPath: ["file", "device"], xorMask: 1)
        do {
            let reader = try SpeakerVault(parent: isoDir, scope: isoScope, mode: .use, keys: loginKeys, ownerSessionActive: { true }) { r, op in r == isoRef && op == .read }
            let decrypted = try reader.read(isoRef)
            precondition(decrypted == payload, "reboot st_dev shift must still decrypt existing .vsc")
        }
        let isoRef2 = SpeakerSampleVersion(scope: isoScope, profile: UUID(), source: UUID(), modelGeneration: SpeakerModelManifest.productionEmbeddingGeneration, version: 1)
        do {
            let writer = try SpeakerVault(parent: isoDir, scope: isoScope, mode: .use, keys: loginKeys, ownerSessionActive: { true }) { r, op in r == isoRef2 && op == .stage }
            try writer.recordClaimIntent(isoRef2)
            try writer.stage(payload2, as: isoRef2)
            try writer.verifyPublishedStage(isoRef2)
        }
        do {
            let cleaner = try SpeakerVault(parent: isoDir, scope: isoScope, mode: .cleanup, ownerSessionActive: { true }) { r, op in r == isoRef2 && op == .erase }
            let erased = try cleaner.erase(isoRef2, attestUnallocated: true)
            precondition(erased == .removed, "erase after reboot st_dev shift must succeed")
        }
        // Mutating inode in .receipt MUST still fail closed with .corrupt.
        try rewriteJSONDeviceField(at: receiptURL, keyPath: ["file", "inode"], xorMask: 1)
        var tamperedInodeRejected = false
        do {
            let reader = try SpeakerVault(parent: isoDir, scope: isoScope, mode: .use, keys: loginKeys, ownerSessionActive: { true }) { r, op in r == isoRef && op == .read }
            _ = try reader.read(isoRef)
        } catch SpeakerVaultError.corrupt {
            tamperedInodeRejected = true
        }
        precondition(tamperedInodeRejected, "mutated inode in .receipt must fail closed with .corrupt")

        // Verify LoginKeychainSpeakerKeys.create and IsolatedFileSpeakerKeys.create NEVER overwrite existing keys.
        var dupLoginBlocked = false
        do {
            _ = try loginKeys.create(domain: v1Scope.domain)
        } catch SpeakerVaultError.conflict {
            dupLoginBlocked = true
        }
        precondition(dupLoginBlocked, "LoginKeychainSpeakerKeys.create must throw .conflict on existing domain key")

        let noOverwriteDir = realParent.appendingPathComponent("SpeakerVaultNoOverwrite", isDirectory: true)
        try FileManager.default.createDirectory(at: noOverwriteDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        let noOverwriteKeys = IsolatedFileSpeakerKeys(root: noOverwriteDir)
        let dupDomain = UUID()
        let firstIsoKey = try noOverwriteKeys.create(domain: dupDomain)
        var dupIsoBlocked = false
        do {
            _ = try noOverwriteKeys.create(domain: dupDomain)
        } catch SpeakerVaultError.conflict {
            dupIsoBlocked = true
        }
        precondition(dupIsoBlocked, "IsolatedFileSpeakerKeys.create must throw .conflict on existing domain key")
        let stillFirstIsoKey = try noOverwriteKeys.read(domain: dupDomain)
        precondition(
            stillFirstIsoKey.withUnsafeBytes({ Data($0) }) == firstIsoKey.withUnsafeBytes({ Data($0) }),
            "existing isolated key bytes must remain unchanged after duplicate create"
        )

        // 6b. Verify V1 empty-domain .rekeying crash-recovery, locked destination keychain preservation,
        // and pre-existing unknown foreign key .conflict rejection (CB-3).
        let rekeyVaultDir = realParent.appendingPathComponent("SpeakerVaultEmptyRekey", isDirectory: true)
        try FileManager.default.createDirectory(at: rekeyVaultDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        let rekeyLegacyKCPath = rekeyVaultDir.appendingPathComponent("legacy-empty.keychain-db").path
        var rekeyLegacyKC: SecKeychain?
        precondition(SecKeychainCreate(rekeyLegacyKCPath, UInt32(pass.count), pass, false, nil, &rekeyLegacyKC) == errSecSuccess,
                     "rekeyLegacyKC create failed")
        precondition(chmod(rekeyLegacyKCPath, 0o600) == 0, "rekeyLegacyKC chmod failed")
        let rekeyLegacyTarget = try SpeakerKeychainTarget(path: rekeyLegacyKCPath)
        let rekeyLegacyKeys = FileKeychainSpeakerKeys(target: rekeyLegacyTarget, service: "com.zsjh.workbench.speaker-vault.v1") { kc in
            guard SecKeychainUnlock(kc, UInt32(pass.count), pass, true) == errSecSuccess else {
                throw SpeakerVaultError.unavailable
            }
        }
        let rekeyScope = SpeakerVaultScope(project: UUID(), owner: UUID(), domain: UUID())
        let foreignScope = SpeakerVaultScope(project: UUID(), owner: UUID(), domain: UUID())
        do {
            _ = try SpeakerVault(parent: rekeyVaultDir, scope: rekeyScope, mode: .create, keys: rekeyLegacyKeys, ownerSessionActive: { true }) { _, _ in false }
        }
        precondition(chmod(rekeyLegacyKCPath, 0o600) == 0, "rekeyLegacyKC post-first-create chmod failed")
        let rekeyLegacyTarget2 = try SpeakerKeychainTarget(path: rekeyLegacyKCPath)
        let rekeyLegacyKeys2 = FileKeychainSpeakerKeys(target: rekeyLegacyTarget2, service: "com.zsjh.workbench.speaker-vault.v1") { kc in
            guard SecKeychainUnlock(kc, UInt32(pass.count), pass, true) == errSecSuccess else {
                throw SpeakerVaultError.unavailable
            }
        }
        do {
            _ = try SpeakerVault(parent: rekeyVaultDir, scope: foreignScope, mode: .create, keys: rekeyLegacyKeys2, ownerSessionActive: { true }) { _, _ in false }
        }
        // Remove orphaned legacy file keychain so empty-domain rekey path triggers (0 .vsc / .pending blobs).
        try FileManager.default.removeItem(atPath: rekeyLegacyKCPath)

        let simRekeyDestPath = realParent.appendingPathComponent("sim-rekey-dest.keychain-db").path
        var simRekeyDestKC: SecKeychain?
        precondition(SecKeychainCreate(simRekeyDestPath, UInt32(pass.count), pass, false, nil, &simRekeyDestKC) == errSecSuccess
                     && simRekeyDestKC != nil,
                     "simRekeyDestKC create failed")
        precondition(chmod(simRekeyDestPath, 0o600) == 0, "simRekeyDestKC chmod failed")
        let rekeyDestKeys = LoginKeychainSpeakerKeys(service: "com.zsjh.workbench.smoke.rekey.v2") {
            var kc: SecKeychain?
            guard SecKeychainOpen(simRekeyDestPath, &kc) == errSecSuccess, let kc else {
                throw SpeakerVaultError.unavailable
            }
            var status: SecKeychainStatus = 0
            guard SecKeychainGetStatus(kc, &status) == errSecSuccess,
                  (status & SecKeychainStatus(kSecUnlockStateStatus)) != 0 else {
                throw SpeakerVaultError.unavailable
            }
            return kc
        }

        struct SimulatedPostImportCrash: Error {}
        let rekeyDomainDir = rekeyVaultDir.appendingPathComponent(
            [rekeyScope.owner, rekeyScope.project, rekeyScope.domain].map(\.uuidString).joined(separator: "."),
            isDirectory: true
        )
        let dotRekeyingURL = rekeyDomainDir.appendingPathComponent(".rekeying")

        // Step 1: Crash immediately after .rekeying write + importKey (before .domain upgrades to V2).
        var crashedAfterImport = false
        do {
            _ = try SpeakerVault.migrateLegacyKeychainIfNeeded(
                parent: rekeyVaultDir,
                scope: rekeyScope,
                expectedLegacyKeychainPath: rekeyLegacyKCPath,
                allowEmptyDomainRekey: true,
                unlockLegacyKeychain: { _ in throw SpeakerVaultError.unavailable },
                importKey: { key in
                    try rekeyDestKeys.importKey(key, domain: rekeyScope.domain)
                    throw SimulatedPostImportCrash()
                },
                destinationKeys: rekeyDestKeys,
                ownerSessionActive: { true }
            )
        } catch is SimulatedPostImportCrash {
            crashedAfterImport = true
        }
        precondition(crashedAfterImport && FileManager.default.fileExists(atPath: dotRekeyingURL.path),
                     "Expected .rekeying receipt on disk after interrupted post-import rekey")
        let importedKeySnapshot = try rekeyDestKeys.read(domain: rekeyScope.domain).withUnsafeBytes { Data($0) }

        // Step 2: Lock destination keychain during retry -> must fail closed with .unavailable and preserve .rekeying!
        var curRekeyKC: SecKeychain?
        precondition(SecKeychainOpen(simRekeyDestPath, &curRekeyKC) == errSecSuccess && curRekeyKC != nil,
                     "SecKeychainOpen simRekeyDestPath for lock failed")
        precondition(SecKeychainLock(curRekeyKC!) == errSecSuccess, "SecKeychainLock curRekeyKC failed")
        var lockedRekeyUnavailable = false
        do {
            _ = try SpeakerVault.migrateLegacyKeychainIfNeeded(
                parent: rekeyVaultDir,
                scope: rekeyScope,
                expectedLegacyKeychainPath: rekeyLegacyKCPath,
                allowEmptyDomainRekey: true,
                unlockLegacyKeychain: { _ in throw SpeakerVaultError.unavailable },
                importKey: { key in try rekeyDestKeys.importKey(key, domain: rekeyScope.domain) },
                destinationKeys: rekeyDestKeys,
                ownerSessionActive: { true }
            )
        } catch SpeakerVaultError.unavailable {
            lockedRekeyUnavailable = true
        }
        precondition(lockedRekeyUnavailable && FileManager.default.fileExists(atPath: dotRekeyingURL.path),
                     "Locked destination keychain during empty-domain rekey must throw .unavailable and preserve .rekeying")

        // Step 3: Unlock destination keychain and retry -> must match .rekeying SHA-256, finish V2 upgrade, and remove .rekeying!
        var unlockRekeyKC: SecKeychain?
        precondition(SecKeychainOpen(simRekeyDestPath, &unlockRekeyKC) == errSecSuccess && unlockRekeyKC != nil,
                     "SecKeychainOpen simRekeyDestPath for unlock failed")
        precondition(SecKeychainUnlock(unlockRekeyKC!, UInt32(pass.count), pass, true) == errSecSuccess,
                     "SecKeychainUnlock unlockRekeyKC failed")
        let recoveredOutcome = try SpeakerVault.migrateLegacyKeychainIfNeeded(
            parent: rekeyVaultDir,
            scope: rekeyScope,
            expectedLegacyKeychainPath: rekeyLegacyKCPath,
            allowEmptyDomainRekey: true,
            unlockLegacyKeychain: { _ in throw SpeakerVaultError.unavailable },
            importKey: { key in try rekeyDestKeys.importKey(key, domain: rekeyScope.domain) },
            destinationKeys: rekeyDestKeys,
            ownerSessionActive: { true }
        )
        precondition(recoveredOutcome == .migrated && !FileManager.default.fileExists(atPath: dotRekeyingURL.path),
                     "Unlocked retry must recover via .rekeying digest, upgrade to V2, and clean up .rekeying")
        let recoveredKeyBytes = try rekeyDestKeys.read(domain: rekeyScope.domain).withUnsafeBytes { Data($0) }
        precondition(recoveredKeyBytes == importedKeySnapshot, "Recovered V2 key must match original imported key")
        let rekeyRef = SpeakerSampleVersion(scope: rekeyScope, profile: UUID(), source: UUID(), modelGeneration: SpeakerModelManifest.productionEmbeddingGeneration, version: 1)
        do {
            let writer = try SpeakerVault(parent: rekeyVaultDir, scope: rekeyScope, mode: .use, keys: rekeyDestKeys, ownerSessionActive: { true }) { r, op in r == rekeyRef && op == .stage }
            try writer.recordClaimIntent(rekeyRef)
            try writer.stage(payload, as: rekeyRef)
            try writer.verifyPublishedStage(rekeyRef)
        }
        do {
            let reader = try SpeakerVault(parent: rekeyVaultDir, scope: rekeyScope, mode: .use, keys: rekeyDestKeys, ownerSessionActive: { true }) { r, op in r == rekeyRef && op == .read }
            let rekeyDecrypted = try reader.read(rekeyRef)
            precondition(rekeyDecrypted == payload, "Post-rekey sample roundtrip mismatch")
        }

        // Step 4: Pre-existing unknown foreign key in destination keystore WITHOUT .rekeying must fail closed with .conflict!
        let foreignKey = SymmetricKey(size: .bits256)
        try rekeyDestKeys.importKey(foreignKey, domain: foreignScope.domain)
        var foreignKeyRejected = false
        do {
            _ = try SpeakerVault.migrateLegacyKeychainIfNeeded(
                parent: rekeyVaultDir,
                scope: foreignScope,
                expectedLegacyKeychainPath: rekeyLegacyKCPath,
                allowEmptyDomainRekey: true,
                unlockLegacyKeychain: { _ in throw SpeakerVaultError.unavailable },
                importKey: { key in try rekeyDestKeys.importKey(key, domain: foreignScope.domain) },
                destinationKeys: rekeyDestKeys,
                ownerSessionActive: { true }
            )
        } catch SpeakerVaultError.conflict {
            foreignKeyRejected = true
        }
        precondition(foreignKeyRejected && SpeakerVault.hasAnyLegacyKeychainReference(parent: rekeyVaultDir),
                     "Unknown pre-existing destination key without .rekeying must fail closed with .conflict")
        let preservedForeign = try rekeyDestKeys.read(domain: foreignScope.domain).withUnsafeBytes { Data($0) }
        precondition(preservedForeign == foreignKey.withUnsafeBytes { Data($0) },
                     "Foreign destination key bytes must remain untouched on .conflict")

        // Step 5: Crash AFTER .rekeying atomic write but BEFORE importKey (existingDest == nil) -> retry unlinks stale
        // .rekeying, generates fresh key, upgrades to V2; and digest mismatch between .rekeying and existingDest throws .conflict!
        let preImportVaultDir = realParent.appendingPathComponent("SpeakerVaultPreImportRekey", isDirectory: true)
        try FileManager.default.createDirectory(at: preImportVaultDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        let preImportKCPath = preImportVaultDir.appendingPathComponent("legacy-preimport.keychain-db").path
        var preImportKC: SecKeychain?
        precondition(SecKeychainCreate(preImportKCPath, UInt32(pass.count), pass, false, nil, &preImportKC) == errSecSuccess)
        precondition(chmod(preImportKCPath, 0o600) == 0)
        let preImportKeys1 = FileKeychainSpeakerKeys(target: try SpeakerKeychainTarget(path: preImportKCPath),
                                                     service: "com.zsjh.workbench.speaker-vault.v1") { kc in
            guard SecKeychainUnlock(kc, UInt32(pass.count), pass, true) == errSecSuccess else { throw SpeakerVaultError.unavailable }
        }
        let preImportScope = SpeakerVaultScope(project: UUID(), owner: UUID(), domain: UUID())
        _ = try SpeakerVault(parent: preImportVaultDir, scope: preImportScope, mode: .create, keys: preImportKeys1, ownerSessionActive: { true }) { _, _ in false }
        precondition(chmod(preImportKCPath, 0o600) == 0)
        let preImportKeys2 = FileKeychainSpeakerKeys(target: try SpeakerKeychainTarget(path: preImportKCPath),
                                                     service: "com.zsjh.workbench.speaker-vault.v1") { kc in
            guard SecKeychainUnlock(kc, UInt32(pass.count), pass, true) == errSecSuccess else { throw SpeakerVaultError.unavailable }
        }
        let mismatchScope = SpeakerVaultScope(project: UUID(), owner: UUID(), domain: UUID())
        _ = try SpeakerVault(parent: preImportVaultDir, scope: mismatchScope, mode: .create, keys: preImportKeys2, ownerSessionActive: { true }) { _, _ in false }
        try FileManager.default.removeItem(atPath: preImportKCPath)

        struct SimulatedPreImportCrash: Error {}
        let preImportDomainDir = preImportVaultDir.appendingPathComponent(
            [preImportScope.owner, preImportScope.project, preImportScope.domain].map(\.uuidString).joined(separator: "."),
            isDirectory: true
        )
        let preImportRekeyURL = preImportDomainDir.appendingPathComponent(".rekeying")
        var crashedBeforeImport = false
        do {
            _ = try SpeakerVault.migrateLegacyKeychainIfNeeded(
                parent: preImportVaultDir,
                scope: preImportScope,
                expectedLegacyKeychainPath: preImportKCPath,
                allowEmptyDomainRekey: true,
                unlockLegacyKeychain: { _ in throw SpeakerVaultError.unavailable },
                importKey: { _ in throw SimulatedPreImportCrash() },
                destinationKeys: rekeyDestKeys,
                ownerSessionActive: { true }
            )
        } catch is SimulatedPreImportCrash {
            crashedBeforeImport = true
        }
        let preImportPresentBefore = try rekeyDestKeys.readIfPresent(domain: preImportScope.domain)
        precondition(crashedBeforeImport
                     && FileManager.default.fileExists(atPath: preImportRekeyURL.path)
                     && preImportPresentBefore == nil,
                     "Pre-import crash must leave atomic .rekeying with nil destination key")
        let preImportRecovered = try SpeakerVault.migrateLegacyKeychainIfNeeded(
            parent: preImportVaultDir,
            scope: preImportScope,
            expectedLegacyKeychainPath: preImportKCPath,
            allowEmptyDomainRekey: true,
            unlockLegacyKeychain: { _ in throw SpeakerVaultError.unavailable },
            importKey: { key in try rekeyDestKeys.importKey(key, domain: preImportScope.domain) },
            destinationKeys: rekeyDestKeys,
            ownerSessionActive: { true }
        )
        let preImportPresentAfter = try rekeyDestKeys.readIfPresent(domain: preImportScope.domain)
        precondition(preImportRecovered == .migrated
                     && !FileManager.default.fileExists(atPath: preImportRekeyURL.path)
                     && preImportPresentAfter != nil,
                     "Pre-import crash retry must unlink stale .rekeying, import fresh key, and upgrade to V2")

        // Digest mismatch: .rekeying recorded for key A while destination holds key B -> must throw .conflict!
        do {
            _ = try SpeakerVault.migrateLegacyKeychainIfNeeded(
                parent: preImportVaultDir,
                scope: mismatchScope,
                expectedLegacyKeychainPath: preImportKCPath,
                allowEmptyDomainRekey: true,
                unlockLegacyKeychain: { _ in throw SpeakerVaultError.unavailable },
                importKey: { _ in throw SimulatedPreImportCrash() },
                destinationKeys: rekeyDestKeys,
                ownerSessionActive: { true }
            )
        } catch is SimulatedPreImportCrash {}
        try rekeyDestKeys.importKey(SymmetricKey(size: .bits256), domain: mismatchScope.domain)
        var digestMismatchRejected = false
        do {
            _ = try SpeakerVault.migrateLegacyKeychainIfNeeded(
                parent: preImportVaultDir,
                scope: mismatchScope,
                expectedLegacyKeychainPath: preImportKCPath,
                allowEmptyDomainRekey: true,
                unlockLegacyKeychain: { _ in throw SpeakerVaultError.unavailable },
                importKey: { key in try rekeyDestKeys.importKey(key, domain: mismatchScope.domain) },
                destinationKeys: rekeyDestKeys,
                ownerSessionActive: { true }
            )
        } catch SpeakerVaultError.conflict {
            digestMismatchRejected = true
        }
        precondition(digestMismatchRejected, "Mismatched .rekeying digest vs destination key must fail closed with .conflict")

        // Verify default protocol extension on SpeakerMasterKeyProvider fails closed with .unavailable.
        struct MinimalStubKeyProvider: SpeakerMasterKeyProvider {
            func create(domain: UUID) throws -> SymmetricKey { throw SpeakerVaultError.unavailable }
            func read(domain: UUID) throws -> SymmetricKey { SymmetricKey(size: .bits256) }
            func delete(domain: UUID) throws {}
        }
        var defaultExtFailedClosed = false
        do {
            _ = try MinimalStubKeyProvider().readIfPresent(domain: UUID())
        } catch SpeakerVaultError.unavailable {
            defaultExtFailedClosed = true
        }
        precondition(defaultExtFailedClosed, "Default SpeakerMasterKeyProvider.readIfPresent must fail closed with .unavailable")

        // Lock simulated login keychain and confirm fail-closed without prompting UI.
        precondition(SecKeychainLock(simLoginKC!) == errSecSuccess, "SecKeychainLock failed")
        var lockedFailed = false
        do {
            _ = try loginKeys.read(domain: v1Scope.domain)
        } catch SpeakerVaultError.unavailable {
            lockedFailed = true
        }
        precondition(lockedFailed, "locked login keychain must fail closed with .unavailable")

        // Verify SpeakerGroupMedoid (SpeakerWorker group_queries path) matches SpeakerMatcher.matchLocalEmbedding
        // 100% identically across 1..3 vecs, outlier trimming, bimodal abstention, rejections, and 6,000-seg scale.
        func checkWorkerQuery(_ vectors: [[Float]], template: [Float], label: String) throws {
            let gallery = ["fixture": [template]]
            let legacy = SpeakerMatcher.matchLocalEmbedding(queries: vectors, templatesByProfile: gallery)
            let groups = SpeakerGroupMedoid.computeGroupQueries(embeddingsByGroup: ["g1": vectors])
            let data = try JSONEncoder().encode(["group_queries": groups])
            let wire = try JSONSerialization.jsonObject(with: data) as! [String: [String: [NSNumber]]]
            let compact = wire["group_queries"]?["g1"].flatMap { values in
                SpeakerMatcher.matchLocalEmbedding(normalizedQuery: values.map(\.floatValue), templatesByProfile: gallery)
            }
            precondition(legacy == compact, "Worker and legacy suggestion differ at \(label)")
        }

        // The first two vectors have nearly equal support, but switching
        // medoid changes the inlier count from three to two (75% gate).
        let tiedRows: [[Float]] = [
            [1, 0, 0, 0], [0.8, 0.6, 0, 0],
            [0.452, 0.12733333, 0.8828829, 0],
            [0.423, 0.16433333, 0.25810772, 0.85290444],
        ]
        for copies in [38, 54, 64] {
            let vectors = tiedRows.map { row in
                (0..<256).map { i in i < 4 * copies ? row[i % 4] / sqrt(Float(copies)) : 0 }
            }
            try checkWorkerQuery(vectors, template: vectors[0], label: "medoid tie \(copies)")
        }
        // Re-normalizing the reduced vector can round the cosine up past 0.62.
        let zeroTail = [Float](repeating: 0, count: 252)
        try checkWorkerQuery(
            [[-0.73329866, -0.43206584, 0.48265675, -0.2064818] + zeroTail],
            template: [-0.1156455, -0.8432282, 0.46125317, 0.25067464] + zeroTail,
            label: "suggestion floor"
        )

        for invalid in [[Float](), [1], vec256(0, 0), vec256(2, 0), vec256(.infinity, 0), vec256(.nan, 0)] {
            precondition(SpeakerMatcher.matchLocalEmbedding(normalizedQuery: invalid, templatesByProfile: templates) == nil)
        }
        let medoidCases: [(String, [[Float]], Set<String>)] = [
            ("single", [nearA], []),
            ("triple", [unitA, nearA, vec256(0.95, 0.31)], []),
            ("outlier_1_of_5", [unitA, unitA, unitA, unitA, vec256(-1, 0)], []),
            ("bimodal_2_of_4", [unitA, unitA, unitB, unitB], []),
            ("rejected_winner", [unitA, nearA, unitA, unitA], ["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]),
            ("ambiguous_margin", [ambiguousAB, ambiguousAB, ambiguousAB, ambiguousAB], []),
        ]
        for (label, vecs, rejectedSet) in medoidCases {
            let legacyMatch = SpeakerMatcher.matchLocalEmbedding(
                queries: vecs,
                templatesByProfile: templates,
                rejectedProfileIDs: rejectedSet
            )
            let medoidMatch: SpeakerMatcher.LocalSuggestionMatch?
            if let q = SpeakerGroupMedoid.computeNormalizedQuery(from: vecs) {
                medoidMatch = SpeakerMatcher.matchLocalEmbedding(
                    normalizedQuery: q,
                    templatesByProfile: templates,
                    rejectedProfileIDs: rejectedSet
                )
            } else {
                medoidMatch = nil
            }
            precondition(legacyMatch?.profileID == medoidMatch?.profileID
                         && legacyMatch?.confidenceBand == medoidMatch?.confidenceBand,
                         "SpeakerGroupMedoid parity mismatch on \(label): legacy=\(String(describing: legacyMatch)) vs medoid=\(String(describing: medoidMatch))")
            if let l = legacyMatch, let m = medoidMatch {
                precondition(abs(l.score - m.score) < 1e-6 && abs(l.margin - m.margin) < 1e-6,
                             "SpeakerGroupMedoid score drift on \(label): legacy=\(l) vs medoid=\(m)")
            }
        }

        // 6,000-segment 5-speaker IPC parity + encode/decode benchmark (legacy per-segment embeddings vs group_queries)
        var largeGallery: [String: [[Float]]] = [:]
        var largeByGroup: [String: [[Float]]] = [:]
        for spk in 0..<5 {
            var baseVec = [Float](repeating: 0, count: 256)
            baseVec[spk * 16] = 1.0
            largeGallery["p\(spk)"] = [baseVec]
            var segVecs: [[Float]] = []
            segVecs.reserveCapacity(1_200)
            for i in 0..<1_200 {
                var v = [Float](repeating: 0, count: 256)
                if i % 20 == 19 {
                    v[200 + (i % 40)] = 1.0 // 5% outlier
                } else {
                    v[spk * 16] = 1.0
                    v[spk * 16 + 1] = Float((i % 7) - 3) * 0.05
                }
                segVecs.append(v)
            }
            largeByGroup["g\(spk + 1)"] = segVecs
        }
        let largeGroupQueries = SpeakerGroupMedoid.computeGroupQueries(embeddingsByGroup: largeByGroup)
        precondition(largeGroupQueries.count == 5, "Expected 5 medoid queries for 6,000-seg meeting")
        for (gid, vecs) in largeByGroup {
            let legacy = SpeakerMatcher.matchLocalEmbedding(queries: vecs, templatesByProfile: largeGallery)
            let fast = SpeakerMatcher.matchLocalEmbedding(normalizedQuery: largeGroupQueries[gid]!, templatesByProfile: largeGallery)
            precondition(legacy?.profileID == fast?.profileID && legacy?.confidenceBand == fast?.confidenceBand
                         && abs((legacy?.score ?? 0) - (fast?.score ?? 0)) < 1e-6,
                         "6,000-seg SpeakerGroupMedoid mismatch on \(gid)")
        }
        print("SpeakerLocalEngineSmoke: manifest + matcher + group_queries medoid parity + realpath-keychain-vault + V1->V2 migration + reboot st_dev checks passed")
    }
}
