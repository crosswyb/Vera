#!/bin/zsh
set -euo pipefail

# Production local speaker engine verification:
# 1. Manifest + local suggestion matcher unit smoke (always runs, zero model download)
# 2. Optional real CoreML end-to-end diarization + enrollment + cross-codec check when a local
#    verified model cache directory is passed as $1 (e.g. contains ls-eend-coreml & speaker-diarization-coreml).

root="${0:A:h:h}"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/vera-speaker-local-engine.XXXXXXXX")"
trap 'rm -rf -- "$tmp"' EXIT

# 1. Swift manifest + matcher smoke via SwiftPM release/debug build artifacts
swift build --package-path "$root" --product SpeakerWorker >/dev/null

# Compile AudioCore module + SpeakerMatcher + Smoke directly to verify clean linkage without lab flags
audio_sources=("$root"/Sources/AudioCore/*.swift)
swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 \
  -emit-module -emit-library -module-name AudioCore \
  -o "$tmp/libAudioCore.dylib" \
  -emit-module-path "$tmp/AudioCore.swiftmodule" \
  "${audio_sources[@]}"

swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 \
  -I "$tmp" -L "$tmp" -lAudioCore -Xlinker -rpath -Xlinker "$tmp" \
  "$root/Sources/DesktopHost/SpeakerVault.swift" \
  "$root/Sources/DesktopHost/SpeakerMatcher.swift" \
  "$root/scripts/SpeakerLocalEngineSmoke.swift" \
  -o "$tmp/engine-smoke"
"$tmp/engine-smoke"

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
swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 \
  "$root/Sources/DesktopHost/SpeakerVault.swift" "$tmp/ForeignWriter.swift" -o "$tmp/foreign-writer"
swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 \
  "$root/Sources/DesktopHost/SpeakerVault.swift" "$tmp/ForeignMigrator.swift" -o "$tmp/foreign-migrator"
codesign --force --sign - --identifier com.zsjh.smoke.foreignwriter "$tmp/foreign-writer" >/dev/null 2>&1
codesign --force --sign - --identifier com.zsjh.smoke.migrator "$tmp/foreign-migrator" >/dev/null 2>&1
"$tmp/foreign-writer" "$tmp/untrusted-v1"
"$tmp/foreign-migrator" "$tmp/untrusted-v1"

# 1c. SpeakerTemplateStore missing-.domain rollback & key-preservation probe (real production coordinator)
cat "$root/Sources/DesktopHost/SpeakerLocalCoordinator.swift" > "$tmp/TemplateStoreProbe.swift"
cat >> "$tmp/TemplateStoreProbe.swift" <<'EOF'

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

        print("TemplateStoreRollbackProbe: missing-.domain key preservation + restore decryption + fresh create PASS")
    }
}
EOF
mkdir -p "$tmp/rollback-probe"
chmod 0700 "$tmp/rollback-probe"
swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 \
  -I "$tmp" -L "$tmp" -lAudioCore -Xlinker -rpath -Xlinker "$tmp" \
  "$root/Sources/DesktopHost/SpeakerVault.swift" \
  "$root/Sources/DesktopHost/SpeakerMatcher.swift" \
  "$tmp/TemplateStoreProbe.swift" \
  -o "$tmp/template-store-probe"
"$tmp/template-store-probe" "$tmp/rollback-probe"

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
swiftc -parse-as-library -swift-version 5 -target arm64-apple-macos26.0 \
  -I "$tmp" -L "$tmp" -lAudioCore -Xlinker -rpath -Xlinker "$tmp" \
  "$tmp/WindowSmoke.swift" -o "$tmp/window-smoke"
"$tmp/window-smoke" "$models_dir"

# 3. Synthesize 2-speaker Chinese PCM WAV + AAC M4A clips using macOS `say` (zero real user audio)
say -v "Tingting (中文（中国大陆）)" "今天我们重点复盘一下第一季度的核心交付进度和风险清单，请各位先看大盘数据。" -o "$tmp/s1a.aiff"
say -v "Eddy (中文（中国大陆）)" "收到，我这边补充一下客户端性能压测结果，目前内存占用和延迟都控制在目标阈值以内。" -o "$tmp/s2a.aiff"
say -v "Tingting (中文（中国大陆）)" "好的，那下周三之前我们再对一遍上线检查项，确保所有回滚预案都经过实战验证。" -o "$tmp/s1b.aiff"

afconvert -f WAVE -d LEI16@16000 -c 1 "$tmp/s1a.aiff" "$tmp/s1a.wav"
afconvert -f WAVE -d LEI16@16000 -c 1 "$tmp/s2a.aiff" "$tmp/s2a.wav"
afconvert -f WAVE -d LEI16@16000 -c 1 "$tmp/s1b.aiff" "$tmp/s1b.wav"
afconvert -f m4af -d aac "$tmp/s1a.wav" "$tmp/s1a.m4a"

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
        "start_ms": 0,
        "end_ms": 4500,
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
