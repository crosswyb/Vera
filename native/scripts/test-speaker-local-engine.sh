#!/bin/zsh
set -euo pipefail

# Production local speaker engine verification:
# 1. Manifest + local suggestion matcher unit smoke (always runs, zero model download)
# 2. Optional real CoreML end-to-end diarization + enrollment + cross-codec check when a local
#    verified model cache directory is passed as $1 (e.g. contains ls-eend-coreml & speaker-diarization-coreml).

root="${0:A:h:h}"
source "$root/scripts/_smoke_cache.sh"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-local-engine.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT

# 1. Swift manifest + matcher smoke via SwiftPM release/debug build artifacts
if [[ "${VERA_SKIP_SWIFTPM_BUILD:-0}" != 1 || ! -x "$root/.build/debug/SpeakerWorker" ]]; then
  swift build --package-path "$root" --product SpeakerWorker >/dev/null
fi
VERA_SKIP_SWIFTPM_BUILD=1

# Reuse shared AudioCore dylib + SpeakerVault/SpeakerMatcher objects from smoke-cache
vera_ensure_audiocore "$root"
vera_ensure_speaker_vault_obj "$root"
vera_ensure_speaker_matcher_obj "$root" ""

vera_build_cached_bin "SpeakerLocalEngineSmoke" 1 "" "" \
  --objs "$VERA_SPEAKER_VAULT_OBJ" "$VERA_SPEAKER_MATCHER_OBJ" \
  --compile "$root/scripts/SpeakerLocalEngineSmoke.swift" \
  --peers "$root/Sources/DesktopHost/SpeakerVault.swift" "$root/Sources/DesktopHost/SpeakerMatcher.swift"
"$VERA_CACHED_BIN"

# 1b. Two-binary cross-signature non-interactive ACL check:
# Prove an untrusted foreign V1 file keychain fails closed immediately (<3s, zero SecurityAgent hang)
# while .vsc exists, and self-heals to V2 once all .vsc blobs are erased via key-free cleanup.
mkdir -p "$tmp/untrusted-v1"
chmod 0700 "$tmp/untrusted-v1"
cat > "$tmp/ForeignWriter.swift" <<'EOF'
import CryptoKit
import Darwin
import Foundation
import Security

@main
struct ForeignWriter {
    static func main() throws {
        let dirPath = CommandLine.arguments[1]
        let realC = Darwin.realpath(dirPath, nil)!
        let dir = URL(fileURLWithPath: String(cString: realC), isDirectory: true)
        free(realC)
        let pass = Array("abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789".utf8)
        let kcPath = dir.appendingPathComponent("vera-speaker-vault.keychain-db").path
        var kc: SecKeychain?
        precondition(SecKeychainCreate(kcPath, UInt32(pass.count), pass, false, nil, &kc) == errSecSuccess)
        precondition(chmod(kcPath, 0o600) == 0)
        var kcURL = URL(fileURLWithPath: kcPath)
        var vals = URLResourceValues()
        vals.isExcludedFromBackup = true
        try kcURL.setResourceValues(vals)
        let scope = SpeakerVaultScope(project: UUID(), owner: UUID(), domain: UUID())
        let initKeys = FileKeychainSpeakerKeys(target: try SpeakerKeychainTarget(path: kcPath),
                                               service: "com.zsjh.workbench.speaker-vault.v1") { k in
            guard SecKeychainUnlock(k, UInt32(pass.count), pass, true) == errSecSuccess else {
                throw SpeakerVaultError.unavailable
            }
        }
        _ = try SpeakerVault(parent: dir, scope: scope, mode: .create, keys: initKeys, ownerSessionActive: { true }) { _, _ in false }
        precondition(chmod(kcPath, 0o600) == 0)
        try kcURL.setResourceValues(vals)
        let settledKeys = FileKeychainSpeakerKeys(target: try SpeakerKeychainTarget(path: kcPath),
                                                  service: "com.zsjh.workbench.speaker-vault.v1") { k in
            guard SecKeychainUnlock(k, UInt32(pass.count), pass, true) == errSecSuccess else {
                throw SpeakerVaultError.unavailable
            }
        }
        let ref = SpeakerSampleVersion(scope: scope, profile: UUID(), source: UUID(),
                                       modelGeneration: UUID(), version: 1)
        let writer = try SpeakerVault(parent: dir, scope: scope, mode: .use, keys: settledKeys,
                                      ownerSessionActive: { true }) { r, op in r == ref && op == .stage }
        try writer.recordClaimIntent(ref)
        try writer.stage(Data(repeating: 0x33, count: 1024), as: ref)
        try writer.verifyPublishedStage(ref)
        let meta: [String: String] = [
            "project": scope.project.uuidString,
            "owner": scope.owner.uuidString,
            "domain": scope.domain.uuidString,
            "profile": ref.profile.uuidString,
            "source": ref.source.uuidString,
            "gen": ref.modelGeneration.uuidString,
        ]
        try JSONSerialization.data(withJSONObject: meta).write(to: dir.appendingPathComponent("meta.json"))
    }
}
EOF
cat > "$tmp/ForeignMigrator.swift" <<'EOF'
import CryptoKit
import Darwin
import Foundation
import Security

@main
struct ForeignMigrator {
    static func main() throws {
        let dirPath = CommandLine.arguments[1]
        let realC = Darwin.realpath(dirPath, nil)!
        let dir = URL(fileURLWithPath: String(cString: realC), isDirectory: true)
        free(realC)
        let meta = try JSONSerialization.jsonObject(with: Data(contentsOf: dir.appendingPathComponent("meta.json"))) as! [String: String]
        let scope = SpeakerVaultScope(
            project: UUID(uuidString: meta["project"]!)!,
            owner: UUID(uuidString: meta["owner"]!)!,
            domain: UUID(uuidString: meta["domain"]!)!
        )
        let ref = SpeakerSampleVersion(
            scope: scope,
            profile: UUID(uuidString: meta["profile"]!)!,
            source: UUID(uuidString: meta["source"]!)!,
            modelGeneration: UUID(uuidString: meta["gen"]!)!,
            version: 1
        )
        let pass = Array("abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789".utf8)
        let kcPath = dir.appendingPathComponent("vera-speaker-vault.keychain-db").path
        let isoKeys = IsolatedFileSpeakerKeys(root: dir)

        let t0 = ContinuousClock.now
        var failedClosed = false
        do {
            _ = try SpeakerVault.migrateLegacyKeychainIfNeeded(
                parent: dir, scope: scope, expectedLegacyKeychainPath: kcPath,
                legacyService: "com.zsjh.workbench.speaker-vault.v1",
                allowEmptyDomainRekey: false,
                unlockLegacyKeychain: { k in
                    guard SecKeychainUnlock(k, UInt32(pass.count), pass, true) == errSecSuccess else {
                        throw SpeakerVaultError.unavailable
                    }
                },
                importKey: { try isoKeys.importKey($0, domain: scope.domain) },
                destinationKeys: isoKeys, ownerSessionActive: { true }
            )
        } catch SpeakerVaultError.unavailable {
            failedClosed = true
        }
        let elapsed = t0.duration(to: .now)
        precondition(failedClosed && elapsed < .seconds(3), "untrusted V1 must fail closed fast without SecurityAgent: \(elapsed)")

        // With existing .vsc still on disk, allowEmptyDomainRekey=true must STILL refuse re-keying!
        var refusedNonEmptyRekey = false
        do {
            _ = try SpeakerVault.migrateLegacyKeychainIfNeeded(
                parent: dir, scope: scope, expectedLegacyKeychainPath: kcPath,
                legacyService: "com.zsjh.workbench.speaker-vault.v1",
                allowEmptyDomainRekey: true,
                unlockLegacyKeychain: { k in
                    guard SecKeychainUnlock(k, UInt32(pass.count), pass, true) == errSecSuccess else {
                        throw SpeakerVaultError.unavailable
                    }
                },
                importKey: { try isoKeys.importKey($0, domain: scope.domain) },
                destinationKeys: isoKeys, ownerSessionActive: { true }
            )
        } catch SpeakerVaultError.unavailable {
            refusedNonEmptyRekey = true
        }
        precondition(refusedNonEmptyRekey, "must never re-key while .vsc ciphertext exists")

        // After key-free cleanup removes the only .vsc blob, allowEmptyDomainRekey=true self-heals to V2.
        do {
            let cleaner = try SpeakerVault(parent: dir, scope: scope, mode: .cleanup,
                                           ownerSessionActive: { true }) { r, op in r == ref && op == .erase }
            let erased = try cleaner.erase(ref, attestUnallocated: true)
            precondition(erased == .removed)
        }
        let healed = try SpeakerVault.migrateLegacyKeychainIfNeeded(
            parent: dir, scope: scope, expectedLegacyKeychainPath: kcPath,
            legacyService: "com.zsjh.workbench.speaker-vault.v1",
            allowEmptyDomainRekey: true,
            unlockLegacyKeychain: { k in
                guard SecKeychainUnlock(k, UInt32(pass.count), pass, true) == errSecSuccess else {
                    throw SpeakerVaultError.unavailable
                }
            },
            importKey: { try isoKeys.importKey($0, domain: scope.domain) },
            destinationKeys: isoKeys, ownerSessionActive: { true }
        )
        precondition(healed == .migrated && !SpeakerVault.hasAnyLegacyKeychainReference(parent: dir), "empty domain must self-heal to V2")
        let ref2 = SpeakerSampleVersion(scope: scope, profile: UUID(), source: UUID(), modelGeneration: ref.modelGeneration, version: 1)
        let payload2 = Data(repeating: 0x77, count: 1024)
        do {
            let writer2 = try SpeakerVault(parent: dir, scope: scope, mode: .use, keys: isoKeys,
                                           ownerSessionActive: { true }) { r, op in r == ref2 && op == .stage }
            try writer2.recordClaimIntent(ref2)
            try writer2.stage(payload2, as: ref2)
            try writer2.verifyPublishedStage(ref2)
        }
        do {
            let reader2 = try SpeakerVault(parent: dir, scope: scope, mode: .use, keys: isoKeys,
                                           ownerSessionActive: { true }) { r, op in r == ref2 && op == .read }
            let read2 = try reader2.read(ref2)
            precondition(read2 == payload2, "re-keyed empty domain V2 round-trip mismatch")
        }
        print("Two-binary non-interactive ACL fail-closed + empty-domain V2 self-heal OK (\(elapsed))")
    }
}
EOF
vera_build_cached_bin "ForeignWriter" 0 "" "com.zsjh.smoke.foreignwriter" \
  --objs "$VERA_SPEAKER_VAULT_OBJ" \
  --compile "$tmp/ForeignWriter.swift" \
  --peers "$root/Sources/DesktopHost/SpeakerVault.swift"
foreign_writer_bin="$VERA_CACHED_BIN"

vera_build_cached_bin "ForeignMigrator" 0 "" "com.zsjh.smoke.migrator" \
  --objs "$VERA_SPEAKER_VAULT_OBJ" \
  --compile "$tmp/ForeignMigrator.swift" \
  --peers "$root/Sources/DesktopHost/SpeakerVault.swift"
foreign_migrator_bin="$VERA_CACHED_BIN"

"$foreign_writer_bin" "$tmp/untrusted-v1"
"$foreign_migrator_bin" "$tmp/untrusted-v1"

# 1c. SpeakerTemplateStore missing-.domain rollback & key-preservation probe (real production coordinator)
cat "$root/Sources/DesktopHost/SpeakerLocalCoordinator.swift" > "$tmp/TemplateStoreProbe.swift"
cat >> "$tmp/TemplateStoreProbe.swift" <<'EOF'
import Synchronization

@main
struct TemplateStoreRollbackProbe {
    static func main() async throws {
        let dirPath = CommandLine.arguments[1]
        let realC = Darwin.realpath(dirPath, nil)!
        let baseDir = URL(fileURLWithPath: String(cString: realC), isDirectory: true)
        free(realC)

        let vaultRoot = baseDir.appendingPathComponent("vault", isDirectory: true)
        let store = SpeakerTemplateStore(root: vaultRoot, useLoginKeychainUnlock: false)
        let proj = "proj-synthetic-01"
        let owner = "owner-synthetic-01"
        let prof = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        let sample = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        let gen = SpeakerModelManifest.productionEmbeddingGeneration
        var vec = [Float](repeating: 0, count: 256)
        for i in 0..<256 { vec[i] = Float((i % 13) + 1) / 13.0 }

        // 1. Normal fresh creation + write + decrypt roundtrip
        try await store.storeEmbedding(vec, projectID: proj, ownerID: owner, profileID: prof, sampleID: sample, version: 1, modelGeneration: gen)
        let initialLoaded = await store.loadActiveTemplates(
            projectID: proj, ownerID: owner,
            activeSamples: [["profile_id": prof, "sample_id": sample, "physical_version": 1, "model_generation": gen.uuidString]]
        )
        precondition(initialLoaded.complete && initialLoaded.templates[prof]?.count == 1 && initialLoaded.templates[prof]?[0] == vec, "initial roundtrip failed")

        // Locate the leaf directory, .domain receipt, and isolated key file
        let entries = try FileManager.default.contentsOfDirectory(atPath: vaultRoot.path)
        let keyFilesBefore = entries.filter { $0.hasPrefix(".isolated-vault-key.") }
        precondition(keyFilesBefore.count == 1, "expected 1 isolated key file, got \(keyFilesBefore)")
        let keyURL = vaultRoot.appendingPathComponent(keyFilesBefore[0])
        let keyBytesBefore = try Data(contentsOf: keyURL)
        let domainDirs = entries.filter { !$0.hasPrefix(".") }
        precondition(domainDirs.count == 1, "expected 1 domain dir, got \(domainDirs)")
        let leafURL = vaultRoot.appendingPathComponent(domainDirs[0], isDirectory: true)
        let receiptURL = leafURL.appendingPathComponent(".domain")
        let backupReceiptURL = baseDir.appendingPathComponent("saved.domain")

        // 2. Remove .domain from non-empty domain, attempt version-2 enrollment -> MUST fail without deleting key!
        try FileManager.default.moveItem(at: receiptURL, to: backupReceiptURL)
        var failedOnMissingReceipt = false
        do {
            try await store.storeEmbedding(vec, projectID: proj, ownerID: owner, profileID: prof, sampleID: sample, version: 2, modelGeneration: gen)
        } catch SpeakerVaultError.conflict {
            failedOnMissingReceipt = true
        }
        precondition(failedOnMissingReceipt, "missing .domain on non-empty domain must fail with .conflict")
        precondition(FileManager.default.fileExists(atPath: keyURL.path), "existing master key MUST NOT be deleted on failed enroll")
        let keyBytesAfter = try Data(contentsOf: keyURL)
        precondition(keyBytesAfter == keyBytesBefore, "existing master key bytes MUST stay unchanged")

        // 3. Restore .domain -> original v1 ciphertext MUST decrypt identically!
        try FileManager.default.moveItem(at: backupReceiptURL, to: receiptURL)
        let restoredStore = SpeakerTemplateStore(root: vaultRoot, useLoginKeychainUnlock: false)
        let restoredLoaded = await restoredStore.loadActiveTemplates(
            projectID: proj, ownerID: owner,
            activeSamples: [["profile_id": prof, "sample_id": sample, "physical_version": 1, "model_generation": gen.uuidString]]
        )
        precondition(restoredLoaded.complete && restoredLoaded.templates[prof]?.count == 1 && restoredLoaded.templates[prof]?[0] == vec, "original sample must decrypt after restoring .domain")

        // 4. Empty half-created directory left behind by an aborted init still recovers cleanly for a brand-new project
        let freshProj = "proj-synthetic-02"
        let emptyRoot = baseDir.appendingPathComponent("vault-empty-retry", isDirectory: true)
        try FileManager.default.createDirectory(at: emptyRoot, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        let emptyStore = SpeakerTemplateStore(root: emptyRoot, useLoginKeychainUnlock: false)
        try await emptyStore.storeEmbedding(vec, projectID: freshProj, ownerID: owner, profileID: prof, sampleID: sample, version: 1, modelGeneration: gen)
        let loaded2 = await emptyStore.loadActiveTemplates(
            projectID: freshProj, ownerID: owner,
            activeSamples: [["profile_id": prof, "sample_id": sample, "physical_version": 1, "model_generation": gen.uuidString]]
        )
        precondition(loaded2.complete && loaded2.templates[prof]?.count == 1 && loaded2.templates[prof]?[0] == vec, "fresh vault create failed")

        // 5. Interrupted first-time creation (.creating + key already written, .domain missing) resumes cleanly without deleting key!
        let interruptRoot = baseDir.appendingPathComponent("vault-interrupted-create", isDirectory: true)
        try FileManager.default.createDirectory(at: interruptRoot, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        let intProj = "proj-synthetic-03"
        let intStore = SpeakerTemplateStore(root: interruptRoot, useLoginKeychainUnlock: false)
        try await intStore.storeEmbedding(vec, projectID: intProj, ownerID: owner, profileID: prof, sampleID: sample, version: 1, modelGeneration: gen)
        let intEntries = try FileManager.default.contentsOfDirectory(atPath: interruptRoot.path)
        let intLeafName = intEntries.first(where: { !$0.hasPrefix(".") })!
        let intLeafURL = interruptRoot.appendingPathComponent(intLeafName, isDirectory: true)
        let intKeyName = intEntries.first(where: { $0.hasPrefix(".isolated-vault-key.") })!
        let intKeyBytes = try Data(contentsOf: interruptRoot.appendingPathComponent(intKeyName))
        // Simulate interruption right after .creating + keys.create, before .domain and before any .vsc files:
        for item in try FileManager.default.contentsOfDirectory(atPath: intLeafURL.path) {
            try FileManager.default.removeItem(at: intLeafURL.appendingPathComponent(item))
        }
        var leafStat = stat()
        precondition(stat(intLeafURL.path, &leafStat) == 0)
        let parts = intLeafName.split(separator: ".").map(String.init)
        let intentPayload: [String: Any] = [
            "version": 1,
            "scope": ["project": parts[1], "owner": parts[0], "domain": parts[2]],
            "inode": NSNumber(value: UInt64(leafStat.st_ino)),
        ]
        let intentData = try JSONSerialization.data(withJSONObject: intentPayload)
        let creatingURL = intLeafURL.appendingPathComponent(".creating")
        try intentData.write(to: creatingURL)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: creatingURL.path)
        for ver in UInt64(1)...UInt64(3) {
            let retryStore = SpeakerTemplateStore(root: interruptRoot, useLoginKeychainUnlock: false)
            try await retryStore.storeEmbedding(vec, projectID: intProj, ownerID: owner, profileID: prof, sampleID: sample, version: ver, modelGeneration: gen)
        }
        let intKeyAfter = try Data(contentsOf: interruptRoot.appendingPathComponent(intKeyName))
        precondition(intKeyAfter == intKeyBytes, "resumed init must reuse existing master key")
        precondition(!FileManager.default.fileExists(atPath: creatingURL.path), ".creating must be unlinked once .domain is committed")
        precondition(FileManager.default.fileExists(atPath: intLeafURL.appendingPathComponent(".domain").path), ".domain must be committed")

        // 6. Verify inspectActiveTemplates status classification & cohort-signature backoff invalidation!
        let missingRoot = baseDir.appendingPathComponent("vault-nonexistent", isDirectory: true)
        let missingStore = SpeakerTemplateStore(root: missingRoot, useLoginKeychainUnlock: false)
        let sampleA: [String: Any] = ["profile_id": prof, "sample_id": sample, "physical_version": 1, "model_generation": gen.uuidString]
        let sampleB: [String: Any] = ["profile_id": prof, "sample_id": "cccccccccccccccccccccccccccccccc", "physical_version": 1, "model_generation": gen.uuidString]
        let missingRes = await missingStore.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: [sampleA])
        precondition(!missingRes.complete && missingRes.status == .vaultMissing, "expected .vaultMissing, got \(missingRes.status)")

        // Same-instance cohort-signature backoff invalidation: [sampleA, sampleB] fails with .sampleUnreadable (sampleB missing),
        // then dropping sampleB -> [sampleA] MUST immediately succeed (.ready) without waiting 15 seconds!
        let cohortStore = SpeakerTemplateStore(root: vaultRoot, useLoginKeychainUnlock: false)
        let brokenCohort = await cohortStore.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: [sampleA, sampleB])
        precondition(!brokenCohort.complete && brokenCohort.status == .sampleUnreadable, "missing .vsc must report .sampleUnreadable, got \(brokenCohort.status)")
        let healedCohort = await cohortStore.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: [sampleA])
        precondition(healedCohort.complete && healedCohort.status == .ready && healedCohort.templates[prof]?.count == 1,
                     "removing broken sample from cohort must bypass 15s backoff immediately!")

        // Missing .domain on non-empty domain must also classify as .sampleUnreadable (not .vaultMissing).
        try FileManager.default.moveItem(at: receiptURL, to: backupReceiptURL)
        let noDomainStore = SpeakerTemplateStore(root: vaultRoot, useLoginKeychainUnlock: false)
        let noDomRes = await noDomainStore.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: [sampleA])
        precondition(!noDomRes.complete && noDomRes.status == .sampleUnreadable, "missing .domain on non-empty dir must classify as .sampleUnreadable, got \(noDomRes.status)")
        try FileManager.default.moveItem(at: backupReceiptURL, to: receiptURL)
        // Default background poll hits 15s backoff cache, while active enrollment (bypassBackoff: true) re-checks live and heals backoff!
        let stillBackedOff = await noDomainStore.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: [sampleA])
        precondition(!stillBackedOff.complete && stillBackedOff.status == .sampleUnreadable, "default poll must honor 15s backoff cache")
        let bypassedHeal = await noDomainStore.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: [sampleA], bypassBackoff: true)
        precondition(bypassedHeal.complete && bypassedHeal.status == .ready && bypassedHeal.templates[prof]?.count == 1,
                     "bypassBackoff:true must re-verify live state immediately and clear backoff!")

        // Reproduce an OS metadata refresh between decryption and the final
        // snapshot check. The second unlock check runs inside that window.
        let checks = Mutex(0)
        let refreshStore = SpeakerTemplateStore(root: vaultRoot, useLoginKeychainUnlock: false, keychainUnlockCheck: {
            let check = checks.withLock { count in
                count += 1
                return count
            }
            if check == 2 {
                var before = stat(), after = stat()
                var byte: UInt8 = 1
                precondition(lstat(leafURL.path, &before) == 0)
                precondition(setxattr(leafURL.path, "com.vera.fixture.refresh", &byte, 1, 0, XATTR_NOFOLLOW) == 0)
                precondition(lstat(leafURL.path, &after) == 0)
                precondition(SpeakerFileIdentity(before) == SpeakerFileIdentity(after) && before.st_size == after.st_size)
                precondition(before.st_mtimespec.tv_sec == after.st_mtimespec.tv_sec &&
                             before.st_mtimespec.tv_nsec == after.st_mtimespec.tv_nsec)
                precondition(before.st_ctimespec.tv_sec != after.st_ctimespec.tv_sec ||
                             before.st_ctimespec.tv_nsec != after.st_ctimespec.tv_nsec)
            }
            return true
        })
        func inspect(_ bypass: Bool = false) async -> VaultTemplateInspection {
            await refreshStore.inspectActiveTemplates(projectID: proj, ownerID: owner,
                                                      activeSamples: [sampleA], bypassBackoff: bypass)
        }
        let refreshed = await inspect()
        precondition(checks.withLock { $0 } == 2 && refreshed.complete && refreshed.templates[prof] == [vec],
                     "directory metadata refresh must not reject a valid decrypted template")
        let warm = await inspect()
        let hits = await refreshStore.templateCacheHits
        precondition(warm.complete && hits == 1, "valid templates must still use the TTL cache")

        // Neither directory permissions nor the backup exclusion may be
        // inferred from a prior successful read, even inside the cache TTL.
        precondition(chmod(leafURL.path, 0o701) == 0)
        let unsafe = await inspect()
        precondition(!unsafe.complete && unsafe.templates.isEmpty)
        precondition(chmod(leafURL.path, 0o700) == 0)
        let safe = await inspect(true)
        precondition(safe.complete && safe.templates[prof] == [vec])
        let marker = "com.apple.metadata:com_apple_backup_excludeItem"
        precondition(removexattr(leafURL.path, marker, XATTR_NOFOLLOW) == 0)
        let unprotected = await inspect()
        precondition(!unprotected.complete && unprotected.templates.isEmpty)
        let exclusion = try PropertyListSerialization.data(fromPropertyList: "com.apple.backupd", format: .binary, options: 0)
        let restored = exclusion.withUnsafeBytes { setxattr(leafURL.path, marker, $0.baseAddress, $0.count, 0, XATTR_NOFOLLOW) }
        precondition(restored == 0)
        let protected = await inspect(true)
        precondition(protected.complete && protected.templates[prof] == [vec])

        // An identical copy under the original name has the wrong inode.
        let files = try FileManager.default.contentsOfDirectory(at: leafURL, includingPropertiesForKeys: nil)
        let ciphertext = files.first { $0.pathExtension == "vsc" }!
        let original = baseDir.appendingPathComponent("original.vsc")
        try FileManager.default.moveItem(at: ciphertext, to: original)
        try FileManager.default.copyItem(at: original, to: ciphertext)
        let replaced = await inspect()
        precondition(!replaced.complete && replaced.templates.isEmpty)
        try FileManager.default.removeItem(at: ciphertext)
        try FileManager.default.moveItem(at: original, to: ciphertext)
        let recovered = await inspect(true)
        precondition(recovered.complete && recovered.templates[prof] == [vec])

        // In-place corruption with the original length and mtime still
        // invalidates a hot entry via the regular file's change timestamp.
        var before = stat(), after = stat()
        precondition(lstat(ciphertext.path, &before) == 0)
        let bytes = try Data(contentsOf: ciphertext)
        var damaged = bytes
        damaged[0] ^= 1
        try damaged.write(to: ciphertext)
        let times = [before.st_atimespec, before.st_mtimespec]
        precondition(utimensat(AT_FDCWD, ciphertext.path, times, AT_SYMLINK_NOFOLLOW) == 0)
        precondition(lstat(ciphertext.path, &after) == 0)
        precondition(SpeakerFileIdentity(before) == SpeakerFileIdentity(after) && before.st_size == after.st_size &&
                     before.st_mtimespec.tv_sec == after.st_mtimespec.tv_sec &&
                     before.st_mtimespec.tv_nsec == after.st_mtimespec.tv_nsec)
        let corrupt = await inspect()
        precondition(!corrupt.complete && corrupt.templates.isEmpty)
        try bytes.write(to: ciphertext)
        let repaired = await inspect(true)
        precondition(repaired.complete && repaired.templates[prof] == [vec])

        let erased = try await refreshStore.eraseEmbedding(projectID: proj, ownerID: owner, profileID: prof,
                                                           sampleID: sample, version: 1, modelGeneration: gen)
        let revoked = await inspect()
        precondition(erased == "removed" && !revoked.complete && revoked.templates.isEmpty)
        var newVector = [Float](repeating: 0, count: 256)
        newVector[0] = 1
        try await refreshStore.storeEmbedding(newVector, projectID: proj, ownerID: owner, profileID: prof,
                                              sampleID: sample, version: 2, modelGeneration: gen)
        var replacement = sampleA
        replacement["physical_version"] = 2
        let next = await refreshStore.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: [replacement])
        precondition(next.complete && next.templates[prof] == [newVector])
        precondition(SpeakerMatcher.matchLocalEmbedding(queries: [newVector], templatesByProfile: next.templates)?.profileID == prof)
        precondition(SpeakerMatcher.matchLocalEmbedding(queries: [vec], templatesByProfile: next.templates) == nil)
        print("Template metadata refresh, permissions, backup marker, replacement, revocation and re-enrollment PASS")
        print("TemplateStoreRollbackProbe: missing-.domain key preservation + restore decryption + interrupted-create resume + cohort backoff & bypassBackoff heal PASS")
    }
}
EOF
mkdir -p "$tmp/rollback-probe"
chmod 0700 "$tmp/rollback-probe"
vera_build_cached_bin "TemplateStoreProbe" 1 "" "" \
  --objs "$VERA_SPEAKER_VAULT_OBJ" "$VERA_SPEAKER_MATCHER_OBJ" \
  --compile "$tmp/TemplateStoreProbe.swift" \
  --peers "$root/Sources/DesktopHost/SpeakerVault.swift" "$root/Sources/DesktopHost/SpeakerMatcher.swift"
"$VERA_CACHED_BIN" "$tmp/rollback-probe"

# 1d. Model-free online clusterer, single-cluster guard, 64-slot compaction, & seam-taper unit smoke
cat "$root/Sources/SpeakerWorker/ProductionEngine.swift" "$root/scripts/SpeakerWindowSmoke.swift" > "$tmp/WindowSmokeUnit.swift"
vera_build_cached_bin "WindowSmokeUnit" 1 "" "" \
  --compile "$tmp/WindowSmokeUnit.swift"
"$VERA_CACHED_BIN"

model_cache="${1:-}"
require_models="${2:-}"
if [[ -z "$model_cache" ]]; then
  if [[ "$require_models" == "--require-models" ]]; then
    echo "FAIL: --require-models specified but no local CoreML model cache provided" >&2
    exit 1
  fi
  echo "test-speaker-local-engine: unit smoke passed (pass local CoreML cache dir as \$1 to run real inference test)"
  exit 0
fi

# 2. Build an isolated verified model directory matching SpeakerModelManager's layout
models_dir="$tmp/models"
mkdir -p "$models_dir/ls_eend_dih3_step.mlmodelc" "$models_dir/FBank.mlmodelc" "$models_dir/Embedding.mlmodelc"
if [[ -d "$model_cache/ls_eend_dih3_step.mlmodelc" ]]; then
  cp -R "$model_cache/ls_eend_dih3_step.mlmodelc/." "$models_dir/ls_eend_dih3_step.mlmodelc/"
  cp -R "$model_cache/FBank.mlmodelc/." "$models_dir/FBank.mlmodelc/"
  cp -R "$model_cache/Embedding.mlmodelc/." "$models_dir/Embedding.mlmodelc/"
elif [[ -d "$model_cache/ls-eend-coreml/DIHARD III/ls_eend_dih3_step.mlmodelc" ]]; then
  cp -R "$model_cache/ls-eend-coreml/DIHARD III/ls_eend_dih3_step.mlmodelc/." "$models_dir/ls_eend_dih3_step.mlmodelc/"
  cp -R "$model_cache/speaker-diarization-coreml/FBank.mlmodelc/." "$models_dir/FBank.mlmodelc/"
  cp -R "$model_cache/speaker-diarization-coreml/Embedding.mlmodelc/." "$models_dir/Embedding.mlmodelc/"
else
  echo "FAIL: cannot find compiled CoreML bundles under $model_cache" >&2
  exit 1
fi
chmod -R go-w "$models_dir"

# Use the production ring and deterministic masks so overlap cannot mask a gap.
cat "$root/Sources/SpeakerWorker/ProductionEngine.swift" "$root/scripts/SpeakerWindowSmoke.swift" > "$tmp/WindowSmoke.swift"
vera_build_cached_bin "WindowSmokeUnit" 1 "" "" \
  --compile "$tmp/WindowSmoke.swift"
"$VERA_CACHED_BIN" "$models_dir"

# 3. Synthesize 2-speaker Chinese PCM WAV + AAC M4A clips using macOS `say` (zero real user audio)
say -v "Tingting (中文（中国大陆）)" "今天我们重点复盘一下第一季度的核心交付进度和风险清单，请各位先看大盘数据。" -o "$tmp/s1a.aiff"
say -v "Eddy (中文（中国大陆）)" "收到，我这边补充一下客户端性能压测结果，目前内存占用和延迟都控制在目标阈值以内。" -o "$tmp/s2a.aiff"
say -v "Tingting (中文（中国大陆）)" "好的，那下周三之前我们再对一遍上线检查项，确保所有回滚预案都经过实战验证。" -o "$tmp/s1b.aiff"

afconvert -f WAVE -d LEI16@16000 -c 1 "$tmp/s1a.aiff" "$tmp/s1a.wav"
afconvert -f WAVE -d LEI16@16000 -c 1 "$tmp/s2a.aiff" "$tmp/s2a.wav"
afconvert -f WAVE -d LEI16@16000 -c 1 "$tmp/s1b.aiff" "$tmp/s1b.wav"
afconvert -f m4af -d aac@44100 "$tmp/s1a.wav" "$tmp/s1a.m4a"

python3 - "$tmp" <<'PY'
import json, math, os, subprocess, sys, wave

tmp = sys.argv[1]
clips = ["s1a.wav", "s2a.wav", "s1b.wav"]
frames = []
segs = []
cursor_ms = 500
silence_500 = b"\x00\x00" * 8000
frames.append(silence_500)
for idx, name in enumerate(clips, 1):
    with wave.open(os.path.join(tmp, name), "rb") as wf:
        data = wf.readframes(wf.getnframes())
        dur_ms = int(round(wf.getnframes() * 1000.0 / wf.getframerate()))
    segs.append({
        "segment_id": f"seg-{idx}",
        "start_ms": cursor_ms,
        "end_ms": cursor_ms + dur_ms,
    })
    frames.append(data)
    frames.append(silence_500)
    cursor_ms += dur_ms + 500

meeting_wav = os.path.join(tmp, "meeting.wav")
with wave.open(meeting_wav, "wb") as out:
    out.setnchannels(1)
    out.setsampwidth(2)
    out.setframerate(16000)
    out.writeframes(b"".join(frames))

with open(os.path.join(tmp, "analyze_req.json"), "w") as f:
    json.dump({
        "mode": "analyze_file",
        "model_dir": os.path.join(tmp, "models"),
        "audio_path": meeting_wav,
        "segments": segs,
    }, f)

with open(os.path.join(tmp, "embed_aac_req.json"), "w") as f:
    json.dump({
        "mode": "embed_cut",
        "model_dir": os.path.join(tmp, "models"),
        "audio_path": os.path.join(tmp, "s1a.m4a"),
        "bounded": True,
        "start_ms": 101,
        "end_ms": 4609,
    }, f)
PY

worker="$root/.build/debug/SpeakerWorker"
analyze_out="$("$worker" --production-mode < "$tmp/analyze_req.json")"
embed_out="$("$worker" --production-mode < "$tmp/embed_aac_req.json")"

python3 - "$analyze_out" "$embed_out" <<'PY'
import json, math, sys

analyze = json.loads(sys.argv[1])
embed = json.loads(sys.argv[2])
assert analyze.get("ok") is True, f"analyze_file failed: {analyze}"
assert embed.get("ok") is True, f"embed_cut failed: {embed}"

by_id = {s["segment_id"]: s for s in analyze["segments"]}
assert by_id["seg-1"]["quality"] == "speech", by_id["seg-1"]
assert by_id["seg-2"]["quality"] == "speech", by_id["seg-2"]
assert by_id["seg-3"]["quality"] == "speech", by_id["seg-3"]
assert by_id["seg-1"]["group"] == by_id["seg-3"]["group"], f"Same speaker split! {by_id}"
assert by_id["seg-1"]["group"] != by_id["seg-2"]["group"], f"Different speakers collapsed! {by_id}"

g_s1 = by_id["seg-1"]["group"]
g_s2 = by_id["seg-2"]["group"]
e_s1 = by_id["seg-1"]["embedding"]
e_s2 = by_id["seg-2"]["embedding"]
e_aac = embed["embedding"]
assert len(e_s1) == 256 and len(e_aac) == 256, (len(e_s1), len(e_aac))

def cos(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    return dot / (na * nb)

same_cos = cos(e_s1, e_aac)
diff_cos = cos(e_s2, e_aac)
print(f"Real CoreML E2E OK: seg-1={g_s1}, seg-2={g_s2}, seg-3={by_id['seg-3']['group']}, cos(same PCM-AAC)={same_cos:.4f}, cos(diff)={diff_cos:.4f}")
assert same_cos >= 0.70, f"Cross-codec same-speaker cosine too low: {same_cos}"
assert diff_cos < 0.50, f"Different-speaker cosine too high: {diff_cos}"
PY

# 3B. Verify far-field (-46 dBFS / ~0.005 RMS) tight-VAD speech recovers embedding (cos >= 0.70 vs -20 dBFS AAC),
# stationary 0.002 RMS noise stays unresolved (voiced_ms == 0), and 2-speaker embed_cut rejects as multi_speaker_segment.
python3 - "$tmp" "$worker" "$embed_out" <<'PY'
import json, math, os, random, struct, subprocess, sys, wave

tmp, worker = sys.argv[1], sys.argv[2]
e_aac = json.loads(sys.argv[3])["embedding"]

def cos(a, b):
    dot = sum(x * y for x, y in zip(a, b))
    return dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(x * x for x in b)))

with wave.open(os.path.join(tmp, "s1a.wav"), "rb") as wf:
    raw = wf.readframes(wf.getnframes())
floats = [x / 32768.0 for x in struct.unpack(f"<{len(raw)//2}h", raw)]
orig_rms = math.sqrt(sum(x * x for x in floats) / len(floats))
scale = 0.005 / max(orig_rms, 1e-6)  # ~ -46 dBFS far-field speech

rng = random.Random(20261225)
# Build WAV: 1.5s quiet room floor (0.0005 RMS) -> tight-VAD far-field s1a -> 1.0s quiet -> 3.0s stationary 0.002 RMS noise
lead_quiet = [rng.gauss(0.0, 0.0005) for _ in range(24_000)]
far_s1 = [max(-0.99, min(0.99, x * scale + rng.gauss(0.0, 0.0003))) for x in floats]
mid_quiet = [rng.gauss(0.0, 0.0005) for _ in range(16_000)]
stat_noise = [max(-0.99, min(0.99, rng.gauss(0.0, 0.002))) for _ in range(48_000)]

full_far = lead_quiet + far_s1 + mid_quiet + stat_noise
far_wav = os.path.join(tmp, "far_and_noise.wav")
with wave.open(far_wav, "wb") as out:
    out.setnchannels(1)
    out.setsampwidth(2)
    out.setframerate(16000)
    out.writeframes(struct.pack(f"<{len(full_far)}h", *(int(round(x * 32767.0)) for x in full_far)))

far_start_ms = 1500
far_end_ms = 1500 + len(far_s1) * 1000 // 16000
noise_start_ms = far_end_ms + 1000
noise_end_ms = noise_start_ms + 3000

req = json.dumps({
    "mode": "analyze_file",
    "model_dir": os.path.join(tmp, "models"),
    "audio_path": far_wav,
    "segments": [
        {"segment_id": "far-speech", "start_ms": far_start_ms, "end_ms": far_end_ms},
        {"segment_id": "stat-noise", "start_ms": noise_start_ms, "end_ms": noise_end_ms},
    ],
}).encode()
res = json.loads(subprocess.run([worker, "--production-mode"], input=req, capture_output=True, check=True).stdout.decode())
by_id = {s["segment_id"]: s for s in res["segments"]}
assert by_id["far-speech"]["quality"] == "speech" and by_id["far-speech"]["voiced_ms"] >= 1500, by_id["far-speech"]
far_cos = cos(by_id["far-speech"]["embedding"], e_aac)
assert far_cos >= 0.70, f"Far-field -46 dBFS speech cosine vs AAC template too low: {far_cos}"
assert by_id["stat-noise"]["quality"] == "unresolved" and by_id["stat-noise"]["voiced_ms"] == 0, by_id["stat-noise"]

# Verify 2-speaker mixed window in meeting.wav fails embed_cut with multi_speaker_segment (exit 69).
analyze_req = json.load(open(os.path.join(tmp, "analyze_req.json")))
# Re-analyzing a legacy row spanning A-B-A must not give the entire text to A.
mixed_row = {"segment_id": "legacy-turns", "start_ms": analyze_req["segments"][0]["start_ms"],
             "end_ms": analyze_req["segments"][-1]["end_ms"]}
mixed_req = dict(analyze_req, segments=[mixed_row], omit_segment_embeddings=True)
mixed_run = subprocess.run([worker, "--production-mode"], input=json.dumps(mixed_req).encode(),
                           capture_output=True, check=True)
mixed_result, = json.loads(mixed_run.stdout)["segments"]
assert mixed_result["quality"] == "unresolved" and not mixed_result.get("group")
assert mixed_result["enroll_eligible"] is False and not mixed_result.get("embedding")
print("Real CoreML mixed A-B-A transcript: no automatic group or enrollment PASS")

# Reusing one slot across a long pause is only a reason to compare voices.
# Two different utterances from the same voice must still be attributable.
def read_pcm(name):
    with wave.open(os.path.join(tmp, name), "rb") as source:
        return source.readframes(source.getnframes())

for tail, same in [("s1b.wav", True), ("s2a.wav", False)]:
    pcm = read_pcm("s1a.wav") + bytes(38_400) + read_pcm(tail)
    path = os.path.join(tmp, "continued-" + tail)
    with wave.open(path, "wb") as dest:
        dest.setparams((1, 2, 16_000, 0, "NONE", "NONE"))
        dest.writeframes(pcm)
    row = {"segment_id": "continued", "start_ms": 0, "end_ms": len(pcm) // 32}
    req = dict(mixed_req, audio_path=path, segments=[row])
    proc = subprocess.run([worker, "--production-mode"], input=json.dumps(req).encode(),
                          capture_output=True, check=True)
    result, = json.loads(proc.stdout)["segments"]
    assert bool(result.get("group")) == same and result["enroll_eligible"] == same
    assert not result.get("embedding")
    cut = dict(mode="embed_cut", model_dir=req["model_dir"], audio_path=path,
               start_ms=0, end_ms=row["end_ms"])
    direct = subprocess.run([worker, "--production-mode"], input=json.dumps(cut).encode(), capture_output=True)
    response = json.loads(direct.stdout)
    if same:
        assert direct.returncode == 0 and response["ok"]
    else:
        assert direct.returncode == 69 and response.get("error") == "multi_speaker_segment"
print("Real CoreML same and different voices across a 1.2s pause PASS")

s1_seg, s2_seg = analyze_req["segments"][0], analyze_req["segments"][1]
mix_start = (s1_seg["start_ms"] + s1_seg["end_ms"]) // 2
mix_end = (s2_seg["start_ms"] + s2_seg["end_ms"]) // 2
mix_req = json.dumps({
    "mode": "embed_cut",
    "model_dir": os.path.join(tmp, "models"),
    "audio_path": os.path.join(tmp, "meeting.wav"),
    "start_ms": mix_start,
    "end_ms": mix_end,
}).encode()
mix_proc = subprocess.run([worker, "--production-mode"], input=mix_req, capture_output=True, check=False)
mix_out = json.loads(mix_proc.stdout.decode())
assert mix_proc.returncode == 69 and mix_out.get("ok") is False and mix_out.get("error") == "multi_speaker_segment", (mix_proc.returncode, mix_out)
print(f"Real CoreML Far-Field & Purity Gate OK: far_voiced={by_id['far-speech']['voiced_ms']}ms, cos(-46dBFS vs AAC)={far_cos:.4f}, stationary_noise=0ms, 2-speaker embed_cut rejected={mix_out['error']}")
PY

# 4. Live-session E2E: socket reconnect from same source_pid, large non-blocking prebuffer burst
# (decoupled from LS-EEND), speech classification, deterministic 0700 verified CoreML cache reuse,
# and SIGTERM CoreML scratch cleanup (both deterministic cache and VERA_SPEAKER_EPHEMERAL_SCRATCH=1).
python3 - "$worker" "$tmp/models" "$tmp/s1a.wav" "$tmp/coreml-cache" <<'PY'
import array, errno, glob, json, os, socket, stat, struct, subprocess, sys, time, wave

worker, models_dir, wav_path, cache_dir = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
sock_path = f"/tmp/vera-live-e2e-{os.getpid()}.sock"
if os.path.exists(sock_path):
    os.unlink(sock_path)

with wave.open(wav_path, "rb") as wf:
    assert wf.getframerate() == 16000 and wf.getnchannels() == 1 and wf.getsampwidth() == 2
    raw = wf.readframes(wf.getnframes())
pcm = array.array("h")
pcm.frombytes(raw)
samples = [max(-1.0, min(1.0, s / 32768.0)) for s in pcm]
# Ensure at least 2.5s (40,000 samples = 160 KB float32) for burst & voiced_ms checks.
if len(samples) < 40_000:
    samples.extend([0.0] * (40_000 - len(samples)))
samples = samples[:48_000]
dur_ms = int(len(samples) * 1000 // 16000)

before_dirs = set(glob.glob("/private/tmp/vera-spk-coreml-*"))
det_env = dict(os.environ, VERA_SPEAKER_COREML_CACHE_DIR=cache_dir)
det_env.pop("VERA_SPEAKER_EPHEMERAL_SCRATCH", None)
proc = subprocess.Popen(
    [worker, "--production-mode", "--live-session"],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
    env=det_env,
)
try:
    init_cfg = {
        "mode": "live_session",
        "model_dir": models_dir,
        "capture_socket": sock_path,
        "host_pid": os.getpid(),
        "source_pid": os.getpid(),
        "authorized_start_frame": 0,
    }
    proc.stdin.write(json.dumps(init_cfg) + "\n")
    proc.stdin.flush()
    ready_line = proc.stdout.readline()
    assert ready_line, f"SpeakerWorker exited early: {proc.stderr.read()}"
    ready = json.loads(ready_line)
    assert ready.get("type") == "ready", f"Expected ready event, got: {ready}"

    # Verify deterministic 0700 CoreML verified cache slots exist and no staging/ephemeral dirs leak.
    assert os.path.isdir(cache_dir), f"Expected deterministic cache dir: {cache_dir}"
    assert (stat.S_IMODE(os.lstat(cache_dir).st_mode) & 0o077) == 0, "Cache root must be 0700"
    slot_dirs = [d for d in os.listdir(cache_dir) if d.startswith(f"u{os.geteuid()}-")]
    # Analytical FBank and native LS-EEND do not open FBank.mlmodelc / ls_eend_dih3_step.mlmodelc
    # via CoreML unless explicitly forced. Check exact bundle names, not merely a slot count.
    expected = {"Embedding.mlmodelc"}
    if det_env.get("VERA_SPEAKER_COREML_FBANK") == "1":
        expected.add("FBank.mlmodelc")
    backend = det_env.get("VERA_LSEEND_BACKEND", "").strip().lower()
    if backend == "coreml" or (backend not in {"auto", "accelerate", "metal", "metal_fp16"}
                               and det_env.get("VERA_LSEEND_COMPUTE_UNITS") == "ane"):
        expected.add("ls_eend_dih3_step.mlmodelc")
    observed = set()
    for sd in slot_dirs:
        path = os.path.join(cache_dir, sd)
        mode = os.lstat(path).st_mode
        assert stat.S_ISDIR(mode) and stat.S_IMODE(mode) == 0o700, f"Slot {sd} must be 0700"
        entries = os.listdir(path)
        assert len(entries) == 1 and entries[0] in expected, (sd, entries)
        assert stat.S_ISDIR(os.lstat(os.path.join(path, entries[0])).st_mode)
        observed.add(entries[0])
    assert observed == expected and len(slot_dirs) == len(expected), (observed, expected, slot_dirs)

    def encode_packet(start_frame, chunk):
        header = struct.pack("<IQI", 0x5653504B, start_frame, len(chunk))
        return header + struct.pack(f"<{len(chunk)}f", *chunk)

    # Attempt 1: send partial packet and disconnect immediately (simulating aborted initial handshake).
    c1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c1.connect(sock_path)
    c1.sendall(encode_packet(0, samples[:2000]))
    c1.close()
    time.sleep(0.05)

    # Attempt 2: reconnect from the same source_pid and blast >=160 KB non-blocking in 200-sample frames.
    c2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c2.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 262_144)
    c2.connect(sock_path)
    c2.setblocking(False)
    eagain_retries = 0
    step = 200
    for offset in range(0, len(samples), step):
        pkt = encode_packet(offset, samples[offset:offset + step])
        sent = 0
        while sent < len(pkt):
            try:
                n = c2.send(pkt[sent:])
                assert n > 0
                sent += n
            except BlockingIOError:
                eagain_retries += 1
                assert eagain_retries <= 25, f"Too many EAGAIN stalls during burst: {eagain_retries}"
                time.sleep(0.002)

    cmd = {
        "cmd": "classify_segment",
        "request_id": "req-live-e2e-1",
        "revision": 1,
        "segment_id": "live-seg-1",
        "start_ms": 0,
        "end_ms": dur_ms,
    }
    proc.stdin.write(json.dumps(cmd) + "\n")
    proc.stdin.flush()
    res_line = proc.stdout.readline()
    assert res_line, f"Missing segment_result from live worker: {proc.stderr.read()}"
    res = json.loads(res_line)
    assert res.get("type") == "segment_result", res
    payload = res["result"]
    assert payload["quality"] == "speech", payload
    assert payload["voiced_ms"] >= 1500, payload
    assert len(payload["embedding"]) == 256, len(payload["embedding"])
    # Exercise a separate enrollment inference before capture stops. An
    # unavailable tail must never pass as a complete bounded window.
    for end, expected in [(dur_ms + 100, False), (dur_ms, True)]:
        proc.stdin.write(json.dumps(dict(cmd, cmd="enroll_window", end_ms=end)) + "\n")
        proc.stdin.flush()
        cut = json.loads(proc.stdout.readline())
        assert cut["request_id"] == cmd["request_id"] and cut["ok"] == expected, cut.get("error")
        if expected:
            assert len(cut["embedding"]) == 256 and cut["voiced_ms"] >= 2000
        else:
            assert cut["error"] == "window_missing"
    c2.close()

    # Terminate via SIGTERM (same path as coordinator teardown) and assert zero leaked scratch/staging dirs.
    proc.terminate()
    rc = proc.wait(timeout=5)
    assert rc == 0, f"Expected clean SIGTERM exit 0, got {rc}"
    leaked_dirs = set(glob.glob("/private/tmp/vera-spk-coreml-*")) - before_dirs
    assert not leaked_dirs, f"Leaked CoreML scratch directories after SIGTERM: {leaked_dirs}"
    leaked_staging = [d for d in os.listdir(cache_dir) if d.startswith(".staging-")]
    assert not leaked_staging, f"Leaked CoreML staging directories after SIGTERM: {leaked_staging}"
    assert not os.path.exists(sock_path), f"Live capture socket leaked after SIGTERM: {sock_path}"

    # Verify VERA_SPEAKER_EPHEMERAL_SCRATCH=1 legacy ephemeral scratch contract + SIGTERM cleanup.
    eph_sock = f"/tmp/vera-live-eph-{os.getpid()}.sock"
    if os.path.exists(eph_sock):
        os.unlink(eph_sock)
    eph_env = dict(os.environ, VERA_SPEAKER_EPHEMERAL_SCRATCH="1")
    eph_proc = subprocess.Popen(
        [worker, "--production-mode", "--live-session"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=eph_env,
    )
    try:
        eph_cfg = dict(init_cfg, capture_socket=eph_sock)
        eph_proc.stdin.write(json.dumps(eph_cfg) + "\n")
        eph_proc.stdin.flush()
        eph_ready = json.loads(eph_proc.stdout.readline())
        assert eph_ready.get("type") == "ready", eph_ready
        during_dirs = set(glob.glob("/private/tmp/vera-spk-coreml-*")) - before_dirs
        assert len(during_dirs) >= 1, "Expected ephemeral CoreML scratch dirs when VERA_SPEAKER_EPHEMERAL_SCRATCH=1"
        eph_proc.terminate()
        assert eph_proc.wait(timeout=5) == 0
        leaked_eph = set(glob.glob("/private/tmp/vera-spk-coreml-*")) - before_dirs
        assert not leaked_eph, f"Leaked ephemeral CoreML scratch directories after SIGTERM: {leaked_eph}"
        assert not os.path.exists(eph_sock), f"Ephemeral live capture socket leaked after SIGTERM: {eph_sock}"
    finally:
        if eph_proc.poll() is None:
            eph_proc.kill()
            eph_proc.wait(timeout=5)
        if os.path.exists(eph_sock):
            os.unlink(eph_sock)

    print(f"Real CoreML Live E2E OK: reconnected, burst={len(samples)} samples (eagain={eagain_retries}), voiced={payload['voiced_ms']}ms, deterministic 0700 cache ({len(slot_dirs)} slots) + ephemeral SIGTERM cleanup PASS")
finally:
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=5)
    if os.path.exists(sock_path):
        os.unlink(sock_path)
PY

# 5. R4 real-CoreML verification: embed_cut silent pre-filter, --utility-session persistent reuse & idle reap,
#    and Pass-1 sparse-track 3-minute island equivalence vs full-stream + seek-failure fallback.
python3 - "$worker" "$tmp/models" "$tmp" "$tmp/coreml-cache" <<'PY'
import json, math, os, random, struct, subprocess, sys, time, wave

worker, models_dir, tmp, cache_dir = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
env = dict(os.environ, VERA_SPEAKER_COREML_CACHE_DIR=cache_dir)
env.pop("VERA_SPEAKER_EPHEMERAL_SCRATCH", None)

# 5A. Silent embed_cut pre-filter must reject in < 250ms WITHOUT loading CoreML models.
sil_wav = os.path.join(tmp, "silent_4s.wav")
with wave.open(sil_wav, "wb") as wf:
    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(16000)
    wf.writeframes(b"\x00\x00" * (16000 * 5))
t0 = time.perf_counter()
sil_proc = subprocess.run(
    [worker, "--production-mode"],
    input=json.dumps({"mode": "embed_cut", "model_dir": models_dir, "audio_path": sil_wav, "start_ms": 0, "end_ms": 4000}).encode(),
    capture_output=True, check=False, env=env,
)
sil_ms = (time.perf_counter() - t0) * 1000.0
sil_out = json.loads(sil_proc.stdout.decode())
assert sil_proc.returncode == 69 and sil_out.get("ok") is False and sil_out.get("error") == "insufficient_speech", (sil_proc.returncode, sil_out)
assert sil_ms < 250.0, f"Silent embed_cut pre-filter too slow: {sil_ms:.1f}ms"

# 5B. --utility-session persistent reuse (2 speech cuts + 1 silent cut + 1 mixed multi_speaker_segment) + 900ms idle auto-exit.
uproc = subprocess.Popen(
    [worker, "--production-mode", "--utility-session", "--host-pid", str(os.getpid()), "--idle-timeout-ms", "900"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
)
try:
    ready = json.loads(uproc.stdout.readline())
    assert ready.get("type") == "ready", ready
    def send_util(payload):
        uproc.stdin.write(json.dumps(payload) + "\n")
        uproc.stdin.flush()
        return json.loads(uproc.stdout.readline())

    r1 = send_util({"mode": "embed_cut", "request_id": "u1", "model_dir": models_dir, "audio_path": os.path.join(tmp, "s1a.wav"), "start_ms": 0, "end_ms": 4500})
    r2 = send_util({"mode": "embed_cut", "request_id": "u2", "model_dir": models_dir, "audio_path": os.path.join(tmp, "s1a.wav"), "start_ms": 0, "end_ms": 4500})
    assert r1.get("ok") is True and r2.get("ok") is True and r1["request_id"] == "u1" and r2["request_id"] == "u2"
    dot = sum(x * y for x, y in zip(r1["embedding"], r2["embedding"]))
    assert dot >= 0.9999, f"Repeated utility embed_cut must be deterministic (LS-EEND reset), got cos={dot}"

    rsil = send_util({"mode": "embed_cut", "request_id": "u3", "model_dir": models_dir, "audio_path": sil_wav, "start_ms": 0, "end_ms": 4000})
    assert rsil.get("ok") is False and rsil.get("error") == "insufficient_speech" and rsil["request_id"] == "u3", rsil

    analyze_req = json.load(open(os.path.join(tmp, "analyze_req.json")))
    s1_seg, s2_seg = analyze_req["segments"][0], analyze_req["segments"][1]
    rmix = send_util({
        "mode": "embed_cut", "request_id": "u4", "model_dir": models_dir,
        "audio_path": os.path.join(tmp, "meeting.wav"),
        "start_ms": (s1_seg["start_ms"] + s1_seg["end_ms"]) // 2,
        "end_ms": (s2_seg["start_ms"] + s2_seg["end_ms"]) // 2,
    })
    assert rmix.get("ok") is False and rmix.get("error") == "multi_speaker_segment" and rmix["request_id"] == "u4", rmix

    # Do not send shutdown; verify idle timeout auto-reaps worker cleanly within 3s.
    rc = uproc.wait(timeout=3.5)
    assert rc == 0, f"Utility worker idle auto-exit returned {rc}"
finally:
    if uproc.poll() is None:
        uproc.kill()
        uproc.wait(timeout=5)

# 5C. Pass-1 sparse-track 3-minute M4A island equivalence vs forced full-stream + seek-failure fallback.
with wave.open(os.path.join(tmp, "s1a.wav"), "rb") as wf:
    s1_raw = wf.readframes(wf.getnframes())
with wave.open(os.path.join(tmp, "s2a.wav"), "rb") as wf:
    s2_raw = wf.readframes(wf.getnframes())
rng = random.Random(20261226)
quiet_1s = struct.pack("<16000h", *(int(max(-32767, min(32767, rng.gauss(0.0, 12.0)))) for _ in range(16000)))
sparse_wav = os.path.join(tmp, "sparse3m.wav")
sparse_m4a = os.path.join(tmp, "sparse3m.m4a")
placements = [(5, s1_raw, "sp-1"), (45, s2_raw, "sp-2"), (100, s1_raw, "sp-3"), (155, s2_raw, "sp-4")]
segs = []
cursor = 0
with wave.open(sparse_wav, "wb") as wf:
    wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(16000)
    for start_s, clip_raw, sid in placements:
        gap = start_s * 16000 - cursor
        while gap >= 16000: wf.writeframes(quiet_1s); gap -= 16000
        if gap > 0: wf.writeframes(quiet_1s[:gap * 2])
        wf.writeframes(clip_raw)
        n_clip = len(clip_raw) // 2
        segs.append({"segment_id": sid, "start_ms": start_s * 1000, "end_ms": start_s * 1000 + int(round(n_clip * 1000.0 / 16000.0))})
        cursor = start_s * 16000 + n_clip
    rem = 180 * 16000 - cursor
    while rem >= 16000: wf.writeframes(quiet_1s); rem -= 16000
    if rem > 0: wf.writeframes(quiet_1s[:rem * 2])
subprocess.run(["afconvert", "-f", "m4af", "-d", "aac@48000", "-b", "64000", sparse_wav, sparse_m4a], check=True)

req_bytes = json.dumps({"mode": "analyze_file", "model_dir": models_dir, "audio_path": sparse_m4a, "segments": segs}).encode()
island_out = json.loads(subprocess.run([worker, "--production-mode"], input=req_bytes, capture_output=True, check=True, env=env).stdout.decode())
full_out = json.loads(subprocess.run([worker, "--production-mode"], input=req_bytes, capture_output=True, check=True, env=dict(env, VERA_PASS1_FORCE_FULL_STREAM="1")).stdout.decode())
fallback_out = json.loads(subprocess.run([worker, "--production-mode"], input=req_bytes, capture_output=True, check=True, env=dict(env, VERA_PASS1_SIMULATE_SEEK_FAIL="1")).stdout.decode())

def cos(a, b):
    return sum(x * y for x, y in zip(a, b)) / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(x * x for x in b)))

for label, cand, min_cos in [("island", island_out, 0.95), ("seek_fallback", fallback_out, 0.9999)]:
    assert cand["ok"] is True and len(cand["segments"]) == 4
    gmap = {}
    assert full_out["ok"] is True and len(full_out["segments"]) == 4
    assert [r["segment_id"] for r in full_out["segments"]] == [s["segment_id"] for s in segs]
    assert len({r["group"] for r in full_out["segments"]}) == 2, "Two source speakers must remain distinct"
    for fs, cs in zip(full_out["segments"], cand["segments"]):
        assert fs["segment_id"] == cs["segment_id"], (label, fs["segment_id"], cs["segment_id"])
        assert fs["quality"] == cs["quality"] == "speech", (label, fs, cs)
        assert isinstance(fs["enroll_eligible"], bool) and fs["enroll_eligible"] is cs["enroll_eligible"], (label, fs["segment_id"], "enroll_eligible")
        gmap.setdefault(fs["group"], cs["group"])
        assert gmap[fs["group"]] == cs["group"], (label, gmap, fs, cs)
        c = cos(fs["embedding"], cs["embedding"])
        assert c >= min_cos, (label, fs["segment_id"], c)
    assert len(gmap) == len(set(gmap.values())), (label, "merged different speakers", gmap)
assert cos(island_out["segments"][1]["embedding"], island_out["segments"][3]["embedding"]) >= 0.98, "Repeated speaker across sparse M4A islands must stay self-consistent"
assert island_out["pass1_ms"] < full_out["pass1_ms"], f"Expected island Pass-1 ({island_out['pass1_ms']}ms) < full ({full_out['pass1_ms']}ms)"
print(f"Real CoreML R4 Gates OK: silent_prefilter={sil_ms:.1f}ms, utility_session_reuse+purity+idle_reap PASS, sparse3m_m4a_pass1 island={island_out['pass1_ms']}ms vs full={full_out['pass1_ms']}ms (fallback parity PASS)")
PY
