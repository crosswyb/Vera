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

        print("SpeakerLocalEngineSmoke: manifest + matcher + realpath-keychain-vault checks passed")
    }
}
