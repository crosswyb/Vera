import CoreML
import CryptoKit
import Darwin
import Foundation
import Synchronization
import XCTest
@testable import AudioCore

final class NativePerfR4SpeakerCoreMLTests: XCTestCase {
    private func makeSyntheticBundle(at dir: URL, name: String = "Synthetic.mlmodelc") throws -> (url: URL, files: [String: (Int64, String)]) {
        let fm = FileManager.default
        let bundle = dir.appendingPathComponent(name, isDirectory: true)
        try fm.createDirectory(at: bundle, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        try fm.createDirectory(at: bundle.appendingPathComponent("analytics", isDirectory: true), withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        try fm.createDirectory(at: bundle.appendingPathComponent("weights", isDirectory: true), withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        try fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: bundle.appendingPathComponent("analytics", isDirectory: true).path)
        try fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: bundle.appendingPathComponent("weights", isDirectory: true).path)
        let contents: [String: Data] = [
            "analytics/coremldata.bin": Data("synthetic-analytics-v1".utf8),
            "coremldata.bin": Data("synthetic-coremldata-v1".utf8),
            "metadata.json": Data("{\"synthetic\":true}".utf8),
            "model.mil": Data("program(1.0) {}".utf8),
            "weights/weight.bin": Data(repeating: 0x5A, count: 65_536),
        ]
        var manifest: [String: (Int64, String)] = [:]
        for (rel, data) in contents {
            let dest = bundle.appendingPathComponent(rel)
            try data.write(to: dest)
            try fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: dest.path)
            let sha = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
            manifest[rel] = (Int64(data.count), sha)
        }
        try fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: bundle.path)
        return (bundle, manifest)
    }

    func testManifestDigestAndCacheRootResolution() {
        let d1 = SpeakerPinnedCoreML.manifestDigest(bundleName: "Embedding.mlmodelc", files: SpeakerModelManifest.embeddingFiles)
        let d2 = SpeakerPinnedCoreML.manifestDigest(bundleName: "Embedding.mlmodelc", files: SpeakerModelManifest.embeddingFiles)
        let d3 = SpeakerPinnedCoreML.manifestDigest(bundleName: "FBank.mlmodelc", files: SpeakerModelManifest.fbankFiles)
        XCTAssertEqual(d1.count, 16)
        XCTAssertEqual(d1, d2)
        XCTAssertNotEqual(d1, d3)

        XCTAssertNil(SpeakerPinnedCoreML.deterministicCacheRoot(environment: ["VERA_SPEAKER_EPHEMERAL_SCRATCH": "1"]))
        let explicit = SpeakerPinnedCoreML.deterministicCacheRoot(environment: ["VERA_SPEAKER_COREML_CACHE_DIR": "/private/tmp/vera-test-cache"])
        XCTAssertEqual(explicit?.path, "/private/tmp/vera-test-cache")
        let isolated = SpeakerPinnedCoreML.deterministicCacheRoot(environment: ["VERA_WORKBENCH_STATE_DIR": "/private/tmp/vera-state-iso"])
        XCTAssertEqual(isolated?.path, "/private/tmp/vera-state-iso/CoreMLCache-u\(geteuid())")
    }

    func testRemovingModelsOnlyClearsPinnedRuntimeArtifacts() async throws {
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent("vera-runtime-\(UUID().uuidString)", isDirectory: true)
        defer { try? fm.removeItem(at: root) }
        let slot = SpeakerPinnedCoreML.deterministicSlotDirectory(
            forBundleNamed: "Embedding.mlmodelc", files: SpeakerModelManifest.embeddingFiles, cacheRoot: root
        )
        let bundle = slot.appendingPathComponent("Embedding.mlmodelc", isDirectory: true)
        try fm.createDirectory(at: bundle, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        let owned = bundle.appendingPathComponent("metadata.json")
        let other = bundle.appendingPathComponent("unrelated.txt")
        try Data([1]).write(to: owned)
        try Data([2]).write(to: other)
        let manager = SpeakerModelManager(
            storageDirectory: root.appendingPathComponent("fixture-store"), runtimeCacheRoot: root
        )
        _ = try await manager.removeModels()
        _ = try await manager.removeModels()
        XCTAssertFalse(fm.fileExists(atPath: owned.path))
        XCTAssertEqual(try Data(contentsOf: other), Data([2]))
    }

    func testVerifyBundleStrictModeRejectsSymlinkAndPermissiveMode() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("vera-r4-strict-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: root) }
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])

        let (bundle, manifest) = try makeSyntheticBundle(at: root)
        try SpeakerPinnedCoreML.verifyBundle(bundle, files: manifest, strictPrivateMode: true)

        // Group-readable 0750 passes non-strict (0o022) but MUST fail strictPrivateMode (0o077).
        try FileManager.default.setAttributes([.posixPermissions: 0o750], ofItemAtPath: bundle.path)
        try SpeakerPinnedCoreML.verifyBundle(bundle, files: manifest, strictPrivateMode: false)
        XCTAssertThrowsError(try SpeakerPinnedCoreML.verifyBundle(bundle, files: manifest, strictPrivateMode: true))
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: bundle.path)

        // Symlinked weight file MUST be rejected via lstat + O_NOFOLLOW.
        let decoy = root.appendingPathComponent("decoy.bin")
        try Data(repeating: 0x5A, count: 65_536).write(to: decoy)
        let weightURL = bundle.appendingPathComponent("weights/weight.bin")
        try FileManager.default.removeItem(at: weightURL)
        try FileManager.default.createSymbolicLink(at: weightURL, withDestinationURL: decoy)
        XCTAssertThrowsError(try SpeakerPinnedCoreML.verifyBundle(bundle, files: manifest, strictPrivateMode: true))
    }

    func testDeterministicCacheTamperSelfHealSymlinkRejectionAndConcurrentFlock() throws {
        guard SpeakerModelManager.isAppleSilicon else { return }
        let realModelsDir = VeraWorkspaceIsolation.resolveSpeakerModelsDirectory().url
        let embSource = realModelsDir.appendingPathComponent("Embedding.mlmodelc", isDirectory: true)
        guard FileManager.default.fileExists(atPath: embSource.path) else {
            throw XCTSkip("Local SpeakerModels-v1 not installed at \(embSource.path)")
        }

        let root = FileManager.default.temporaryDirectory.appendingPathComponent("vera-r4-coreml-cache-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: root) }
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        let cacheRoot = root.appendingPathComponent("cache", isDirectory: true)

        // 1. Cold populate + warm cache hit with strict 0700 permissions
        let loaded1 = try SpeakerPinnedCoreML.loadIsolated(
            embSource, files: SpeakerModelManifest.embeddingFiles,
            computeUnits: .cpuAndNeuralEngine, cacheRootOverride: cacheRoot
        )
        loaded1.cleanup()
        let realCacheRoot = URL(fileURLWithPath: String(cString: Darwin.realpath(cacheRoot.path, nil)!), isDirectory: true)
        let slotDir = SpeakerPinnedCoreML.deterministicSlotDirectory(
            forBundleNamed: "Embedding.mlmodelc", files: SpeakerModelManifest.embeddingFiles, cacheRoot: realCacheRoot
        )
        var slotSt = stat()
        XCTAssertEqual(lstat(slotDir.path, &slotSt), 0)
        XCTAssertEqual(slotSt.st_mode & 0o077, 0, "Slot directory must be strictly 0700")

        let tWarm = DispatchTime.now().uptimeNanoseconds
        let loadedWarm = try SpeakerPinnedCoreML.loadIsolated(
            embSource, files: SpeakerModelManifest.embeddingFiles,
            computeUnits: .cpuAndNeuralEngine, cacheRootOverride: cacheRoot
        )
        let warmMS = Double(DispatchTime.now().uptimeNanoseconds - tWarm) / 1_000_000.0
        loadedWarm.cleanup()

        // 2. Tamper cached file (flip 1 byte) -> single-pass SHA-256 detects corruption and self-heals from sourceBundle!
        let cachedMeta = slotDir.appendingPathComponent("Embedding.mlmodelc/metadata.json")
        var bytes = try Data(contentsOf: cachedMeta)
        bytes[0] ^= 0xFF
        try bytes.write(to: cachedMeta)
        XCTAssertThrowsError(try SpeakerPinnedCoreML.verifyBundle(
            slotDir.appendingPathComponent("Embedding.mlmodelc", isDirectory: true),
            files: SpeakerModelManifest.embeddingFiles, strictPrivateMode: true
        ))
        let healed = try SpeakerPinnedCoreML.loadIsolated(
            embSource, files: SpeakerModelManifest.embeddingFiles,
            computeUnits: .cpuAndNeuralEngine, cacheRootOverride: cacheRoot
        )
        healed.cleanup()
        try SpeakerPinnedCoreML.verifyBundle(
            slotDir.appendingPathComponent("Embedding.mlmodelc", isDirectory: true),
            files: SpeakerModelManifest.embeddingFiles, strictPrivateMode: true
        )

        // 3. Replace slotDir with a symlink -> self-heals by unlinking symlink (never following it) and rebuilding 0700 dir.
        let decoyTarget = root.appendingPathComponent("decoy-dir", isDirectory: true)
        try FileManager.default.createDirectory(at: decoyTarget, withIntermediateDirectories: true)
        try FileManager.default.removeItem(at: slotDir)
        try FileManager.default.createSymbolicLink(at: slotDir, withDestinationURL: decoyTarget)
        let healedSymlink = try SpeakerPinnedCoreML.loadIsolated(
            embSource, files: SpeakerModelManifest.embeddingFiles,
            computeUnits: .cpuAndNeuralEngine, cacheRootOverride: cacheRoot
        )
        healedSymlink.cleanup()
        XCTAssertEqual(lstat(slotDir.path, &slotSt), 0)
        XCTAssertEqual(slotSt.st_mode & S_IFMT, S_IFDIR)
        XCTAssertTrue(FileManager.default.fileExists(atPath: decoyTarget.path), "Decoy target must not be deleted through symlink")

        // 4. Symlinked cacheRoot itself MUST fail closed with Rejection.unapproved!
        let symlinkCacheRoot = root.appendingPathComponent("symlink-cache-root", isDirectory: true)
        try FileManager.default.createSymbolicLink(at: symlinkCacheRoot, withDestinationURL: decoyTarget)
        XCTAssertThrowsError(try SpeakerPinnedCoreML.loadIsolated(
            embSource, files: SpeakerModelManifest.embeddingFiles,
            computeUnits: .cpuAndNeuralEngine, cacheRootOverride: symlinkCacheRoot
        ))

        // 5. Concurrent flock load stress (6 concurrent threads rebuilding a cold slot simultaneously)
        let concCacheRoot = root.appendingPathComponent("concurrent-cache", isDirectory: true)
        let group = DispatchGroup()
        let failures = Mutex<[String]>([])
        for _ in 0..<6 {
            group.enter()
            DispatchQueue.global(qos: .userInitiated).async {
                defer { group.leave() }
                do {
                    let loaded = try SpeakerPinnedCoreML.loadIsolated(
                        embSource, files: SpeakerModelManifest.embeddingFiles,
                        computeUnits: .cpuAndNeuralEngine, cacheRootOverride: concCacheRoot
                    )
                    loaded.cleanup()
                } catch {
                    failures.withLock { $0.append(String(describing: error)) }
                }
            }
        }
        group.wait()
        let errors = failures.withLock { $0 }
        XCTAssertTrue(errors.isEmpty, "Concurrent flock CoreML cache loads failed: \(errors)")
        let concEntries = try FileManager.default.contentsOfDirectory(atPath: concCacheRoot.path)
        XCTAssertFalse(concEntries.contains(where: { $0.hasPrefix(".staging-") }), "Zero .staging-* leaks allowed")
        XCTAssertLessThan(warmMS, 250.0, "Warm deterministic Embedding load should be fast (<250ms), got \(warmMS)ms")
    }
}
