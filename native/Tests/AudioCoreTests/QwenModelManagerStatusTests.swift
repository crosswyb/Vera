import CryptoKit
import Darwin
import Foundation
import XCTest
@testable import AudioCore

final class QwenModelManagerStatusTests: XCTestCase {
    func testStatusSnapshotSkipsLocalCacheScanOnceInstalled() async throws {
        guard QwenModelManager.isAppleSilicon else { return }
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent("qwen-status-\(UUID().uuidString)", isDirectory: true)
        defer { try? fm.removeItem(at: root) }

        let storage = root.appendingPathComponent("storage", isDirectory: true)
        let hub = root.appendingPathComponent("hf-hub", isDirectory: true)
        try fm.createDirectory(at: storage, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])

        let payload = Data("synthetic-qwen-config".utf8)
        let digest = SHA256.hash(data: payload).map { String(format: "%02x", $0) }.joined()
        let spec = QwenModelFileSpec(name: "config.json", bytes: Int64(payload.count), sha256: digest)

        let snapDir = hub
            .appendingPathComponent("models--mlx-community--Qwen3-ASR-1.7B-8bit", isDirectory: true)
            .appendingPathComponent("snapshots", isDirectory: true)
            .appendingPathComponent(QwenModelManifest.revision, isDirectory: true)
        try fm.createDirectory(at: snapDir, withIntermediateDirectories: true)
        try payload.write(to: snapDir.appendingPathComponent(spec.name))

        let manager = QwenModelManager(
            storageDirectory: storage,
            files: [spec],
            sources: [],
            cacheRootsOverride: [hub]
        )

        let before = await manager.statusSnapshot()
        XCTAssertEqual(before.status, "not_installed")
        XCTAssertTrue(before.hasLocalCache)

        let imported = try await manager.importFromLocalCache()
        XCTAssertEqual(imported.status, "installed")
        XCTAssertFalse(imported.hasLocalCache)

        let after = await manager.statusSnapshot()
        XCTAssertEqual(after.status, "installed")
        XCTAssertFalse(after.hasLocalCache)
    }
}
