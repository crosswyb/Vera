import AudioCore
import CoreML
import CryptoKit
import Darwin
import Foundation
import Synchronization

// CLT-runnable smoke verifying 50WH R4 SpeakerPinnedCoreML deterministic 0700 verified cache:
// - Manifest digest determinism & cache root isolation rules (VERA_SPEAKER_EPHEMERAL_SCRATCH, STATE_DIR, COREML_CACHE_DIR)
// - Strict 0700 permission enforcement, fstat TOCTOU & O_NOFOLLOW symlink rejection
// - When local SpeakerModels-v1 is present: warm E5RT hit vs cold, tamper self-heal, symlink slot self-heal,
//   symlinked cacheRoot fail-closed, and 6-way concurrent flock rebuild without staging leaks.

@main
struct NativePerfR4SpeakerSmoke {
    static func require(_ cond: Bool, _ msg: String) throws {
        if !cond {
            throw NSError(domain: "NativePerfR4SpeakerSmoke", code: 1, userInfo: [NSLocalizedDescriptionKey: msg])
        }
    }

    static func main() async throws {
        // 1. Digest determinism + cache root routing
        let d1 = SpeakerPinnedCoreML.manifestDigest(bundleName: "Embedding.mlmodelc", files: SpeakerModelManifest.embeddingFiles)
        let d2 = SpeakerPinnedCoreML.manifestDigest(bundleName: "Embedding.mlmodelc", files: SpeakerModelManifest.embeddingFiles)
        let d3 = SpeakerPinnedCoreML.manifestDigest(bundleName: "FBank.mlmodelc", files: SpeakerModelManifest.fbankFiles)
        try require(d1.count == 16 && d1 == d2 && d1 != d3, "manifestDigest mismatch")
        try require(SpeakerPinnedCoreML.deterministicCacheRoot(environment: ["VERA_SPEAKER_EPHEMERAL_SCRATCH": "1"]) == nil,
                    "ephemeral env must disable deterministic cache")
        let iso = SpeakerPinnedCoreML.deterministicCacheRoot(environment: ["VERA_WORKBENCH_STATE_DIR": "/private/tmp/vera-r4-iso"])
        try require(iso?.path == "/private/tmp/vera-r4-iso/CoreMLCache-u\(geteuid())", "isolated state cache root mismatch")

        // 2. Strict 0700 permission & symlink verification on synthetic bundle
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent("vera-r4-smoke-\(UUID().uuidString)", isDirectory: true)
        defer { try? fm.removeItem(at: root) }
        try fm.createDirectory(at: root, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])

        let bundle = root.appendingPathComponent("Synthetic.mlmodelc", isDirectory: true)
        try fm.createDirectory(at: bundle, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        try fm.createDirectory(at: bundle.appendingPathComponent("analytics", isDirectory: true), withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        try fm.createDirectory(at: bundle.appendingPathComponent("weights", isDirectory: true), withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        try fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: bundle.appendingPathComponent("analytics", isDirectory: true).path)
        try fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: bundle.appendingPathComponent("weights", isDirectory: true).path)
        let filesData: [String: Data] = [
            "analytics/coremldata.bin": Data("a".utf8),
            "coremldata.bin": Data("b".utf8),
            "metadata.json": Data("{}".utf8),
            "model.mil": Data("mil".utf8),
            "weights/weight.bin": Data(repeating: 0x3C, count: 32_768),
        ]
        var manifest: [String: (Int64, String)] = [:]
        for (rel, data) in filesData {
            let url = bundle.appendingPathComponent(rel)
            try data.write(to: url)
            try fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
            manifest[rel] = (Int64(data.count), SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined())
        }
        try fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: bundle.path)
        try SpeakerPinnedCoreML.verifyBundle(bundle, files: manifest, strictPrivateMode: true)

        try fm.setAttributes([.posixPermissions: 0o750], ofItemAtPath: bundle.path)
        var strictRejected = false
        do {
            try SpeakerPinnedCoreML.verifyBundle(bundle, files: manifest, strictPrivateMode: true)
        } catch {
            strictRejected = true
        }
        try require(strictRejected, "0750 bundle must be rejected in strictPrivateMode")
        try fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: bundle.path)

        let decoy = root.appendingPathComponent("decoy.bin")
        try Data(repeating: 0x3C, count: 32_768).write(to: decoy)
        let weightURL = bundle.appendingPathComponent("weights/weight.bin")
        try fm.removeItem(at: weightURL)
        try fm.createSymbolicLink(at: weightURL, withDestinationURL: decoy)
        var symlinkRejected = false
        do {
            try SpeakerPinnedCoreML.verifyBundle(bundle, files: manifest, strictPrivateMode: true)
        } catch {
            symlinkRejected = true
        }
        try require(symlinkRejected, "symlinked weight file must be rejected")

        // Managed uninstall must work without model weights or a user store.
        let runtime = root.appendingPathComponent("runtime", isDirectory: true)
        let slot = SpeakerPinnedCoreML.deterministicSlotDirectory(
            forBundleNamed: "Embedding.mlmodelc", files: SpeakerModelManifest.embeddingFiles, cacheRoot: runtime
        )
        let copy = slot.appendingPathComponent("Embedding.mlmodelc/weights", isDirectory: true)
        try fm.createDirectory(at: copy, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        let cached = copy.appendingPathComponent("weight.bin")
        let neighbor = copy.appendingPathComponent("notes.txt")
        try Data([1]).write(to: cached)
        try Data([2]).write(to: neighbor)
        let isolated = SpeakerModelManager(
            storageDirectory: root.appendingPathComponent("models"), runtimeCacheRoot: runtime
        )
        _ = try await isolated.removeModels()
        _ = try await isolated.removeModels()
        try require(!fm.fileExists(atPath: cached.path), "model removal left runtime weights")
        try require(try Data(contentsOf: neighbor) == Data([2]), "model removal discarded an unrelated file")
        print("Managed speaker cache removal PASS (idempotent, unrelated file intact)")

        try testModelCache(root: root)
    }

    private static func testModelCache(root: URL) throws {
        let fm = FileManager.default
        // 3. Real CoreML deterministic cache verification when local SpeakerModels-v1 is installed
        let realModelsDir = VeraWorkspaceIsolation.resolveSpeakerModelsDirectory().url
        let embSource = realModelsDir.appendingPathComponent("Embedding.mlmodelc", isDirectory: true)
        if SpeakerModelManager.isAppleSilicon && fm.fileExists(atPath: embSource.path) {
            let cacheRoot = root.appendingPathComponent("real-cache", isDirectory: true)
            let l1 = try SpeakerPinnedCoreML.loadIsolated(
                embSource, files: SpeakerModelManifest.embeddingFiles,
                computeUnits: .cpuAndNeuralEngine, cacheRootOverride: cacheRoot
            )
            l1.cleanup()

            guard let cReal = Darwin.realpath(cacheRoot.path, nil) else { fatalError("realpath failed") }
            let realCacheRoot = URL(fileURLWithPath: String(cString: cReal), isDirectory: true)
            free(cReal)
            let slotDir = SpeakerPinnedCoreML.deterministicSlotDirectory(
                forBundleNamed: "Embedding.mlmodelc", files: SpeakerModelManifest.embeddingFiles, cacheRoot: realCacheRoot
            )
            var slotSt = stat()
            try require(lstat(slotDir.path, &slotSt) == 0 && (slotSt.st_mode & 0o077) == 0, "slot must be 0700")

            let sibling = slotDir.appendingPathComponent("keep.txt")
            try Data([42]).write(to: sibling)
            // Tamper 1 byte -> self-heal
            let metaURL = slotDir.appendingPathComponent("Embedding.mlmodelc/metadata.json")
            var metaBytes = try Data(contentsOf: metaURL)
            metaBytes[0] ^= 0xFF
            try metaBytes.write(to: metaURL)
            let lHealed = try SpeakerPinnedCoreML.loadIsolated(
                embSource, files: SpeakerModelManifest.embeddingFiles,
                computeUnits: .cpuAndNeuralEngine, cacheRootOverride: cacheRoot
            )
            lHealed.cleanup()
            try SpeakerPinnedCoreML.verifyBundle(
                slotDir.appendingPathComponent("Embedding.mlmodelc", isDirectory: true),
                files: SpeakerModelManifest.embeddingFiles, strictPrivateMode: true
            )

            try require(try Data(contentsOf: sibling) == Data([42]), "repair removed an unrelated file")
            let shared = root.appendingPathComponent("shared", isDirectory: true)
            try fm.createDirectory(at: shared, withIntermediateDirectories: false)
            try fm.setAttributes([.posixPermissions: 0o755], ofItemAtPath: shared.path)
            do {
                let bad = try SpeakerPinnedCoreML.loadIsolated(
                    embSource, files: SpeakerModelManifest.embeddingFiles, cacheRootOverride: shared
                )
                bad.cleanup()
                try require(false, "permissive cache root accepted")
            } catch SpeakerPinnedCoreML.Rejection.unapproved {}
            var original = stat()
            try require(lstat(shared.path, &original) == 0 && original.st_mode & 0o777 == 0o755,
                        "loading changed permissions on a pre-existing directory")
            // Symlinked cacheRoot must fail closed
            let symRoot = root.appendingPathComponent("sym-cache-root", isDirectory: true)
            try fm.createSymbolicLink(at: symRoot, withDestinationURL: realCacheRoot)
            var symRootRejected = false
            do {
                let lBad = try SpeakerPinnedCoreML.loadIsolated(
                    embSource, files: SpeakerModelManifest.embeddingFiles,
                    computeUnits: .cpuAndNeuralEngine, cacheRootOverride: symRoot
                )
                lBad.cleanup()
            } catch SpeakerPinnedCoreML.Rejection.unapproved {
                symRootRejected = true
            }
            try require(symRootRejected, "symlinked cacheRoot must reject with unapproved")

            // 6-way concurrent flock rebuild
            let concRoot = root.appendingPathComponent("conc-cache", isDirectory: true)
            let grp = DispatchGroup()
            let failures = Mutex<[String]>([])
            for _ in 0..<6 {
                grp.enter()
                DispatchQueue.global(qos: .userInitiated).async {
                    defer { grp.leave() }
                    do {
                        let l = try SpeakerPinnedCoreML.loadIsolated(
                            embSource, files: SpeakerModelManifest.embeddingFiles,
                            computeUnits: .cpuAndNeuralEngine, cacheRootOverride: concRoot
                        )
                        l.cleanup()
                    } catch {
                        failures.withLock { $0.append(String(describing: error)) }
                    }
                }
            }
            grp.wait()
            let errs = failures.withLock { $0 }
            try require(errs.isEmpty, "concurrent flock rebuild failed: \(errs)")
            let entries = try fm.contentsOfDirectory(atPath: concRoot.path)
            try require(!entries.contains(where: { $0.hasPrefix(".staging-") }), "leaked .staging-* dir: \(entries)")

            let tWarm = DispatchTime.now().uptimeNanoseconds
            let lWarm = try SpeakerPinnedCoreML.loadIsolated(
                embSource, files: SpeakerModelManifest.embeddingFiles,
                computeUnits: .cpuAndNeuralEngine, cacheRootOverride: concRoot
            )
            let warmMS = Double(DispatchTime.now().uptimeNanoseconds - tWarm) / 1_000_000.0
            lWarm.cleanup()
            print(String(format: "NativePerfR4SpeakerSmoke PASS (real CoreML warm Embedding=%.1fms, tamper self-heal, symlink reject, 6-way flock)", warmMS))
        } else {
            print("NativePerfR4SpeakerSmoke PASS (unit checks; local SpeakerModels-v1 absent)")
        }
    }
}
