@testable import AudioCore
import CryptoKit
import Foundation

// No sockets, model files or global URLProtocol registration. Each manager uses
// its own temporary directory and an explicit empty list of external cache roots.
private final class ModelFixture: URLProtocol, @unchecked Sendable {
    static let payload = Data(repeating: 0x41, count: 2 << 20)
    static let digest = SHA256.hash(data: payload).map { String(format: "%02x", $0) }.joined()
    static let prefixEdited = DispatchSemaphore(value: 0)

    override class func canInit(with request: URLRequest) -> Bool { request.url?.scheme == "fixture" }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        let url = request.url!
        let scenario = url.host!
        let half = Self.payload.count / 2
        let range = request.value(forHTTPHeaderField: "Range")
        if ["resume", "ignored", "missing", "wrongend"].contains(scenario) {
            precondition(range == "bytes=\(half)-")
        }
        let resume = range != nil && scenario != "ignored"
        let offset = resume ? half : 0
        let status = scenario == "unexpected" ? 201 : (resume ? 206 : 200)
        var headers = ["Content-Length": String(Self.payload.count - offset)]
        if resume && scenario != "missing" {
            let end = Self.payload.count - (scenario == "wrongend" ? 2 : 1)
            headers["Content-Range"] = "bytes \(half)-\(end)/\(Self.payload.count)"
        }
        let response = HTTPURLResponse(url: url, statusCode: status, httpVersion: "HTTP/1.1", headerFields: headers)!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        if scenario == "cancel" && !resume {
            client?.urlProtocol(self, didLoad: Self.payload.prefix(half))
            return
        }
        if scenario == "prefix" {
            // The second chunk crosses both managers' progress intervals. The
            // last chunk is not delivered until the earlier prefix was edited.
            client?.urlProtocol(self, didLoad: Self.payload.prefix(half / 2))
            Thread.sleep(forTimeInterval: 0.35)
            client?.urlProtocol(self, didLoad: Self.payload.subdata(in: half / 2 ..< half))
            guard Self.prefixEdited.wait(timeout: .now() + 5) == .success else {
                fatalError("Missing mid-download progress callback")
            }
            client?.urlProtocol(self, didLoad: Self.payload.suffix(half))
        } else {
            client?.urlProtocol(self, didLoad: Self.payload.dropFirst(offset))
        }
        client?.urlProtocolDidFinishLoading(self)
    }
}

private enum Manager {
    case qwen(QwenModelManager)
    case speaker(SpeakerModelManager)

    init(speaker: Bool, scenario: String, directory: URL) {
        let base = "fixture://\(scenario)"
        let bytes = Int64(ModelFixture.payload.count)
        let hash = ModelFixture.digest
        if speaker {
            let spec = SpeakerModelFileSpec(localPath: "model.bin", repoID: "synthetic", revision: "v1",
                                            remotePath: "model.bin", bytes: bytes, sha256: hash)
            let mirror = SpeakerDownloadMirror(id: "sample", label: "Sample", host: base)
            self = .speaker(SpeakerModelManager(storageDirectory: directory, files: [spec],
                                               mirrors: [mirror], cacheRootsOverride: []))
        } else {
            let spec = QwenModelFileSpec(name: "model.bin", bytes: bytes, sha256: hash)
            let source = QwenDownloadSource(id: "sample", label: "Sample", baseURL: base)
            self = .qwen(QwenModelManager(storageDirectory: directory, files: [spec],
                                         sources: [source], cacheRootsOverride: []))
        }
    }

    func install(_ progress: @escaping @Sendable (String, Int64) -> Void = { _, _ in }) async throws -> String {
        switch self {
        case .qwen(let manager):
            return try await manager.downloadAndInstall(minimumFreeBytes: 0) {
                progress($0.status, $0.downloadedBytes)
            }.status
        case .speaker(let manager):
            return try await manager.downloadAndInstall {
                progress($0.status, $0.downloadedBytes)
            }.status
        }
    }

    func cancel() async {
        switch self {
        case .qwen(let manager): await manager.cancelDownload()
        case .speaker(let manager): await manager.cancelDownload()
        }
    }

    func checkInstalled() async throws -> Bool {
        switch self {
        case .qwen(let manager): return try await manager.verifyIntegrity()
        case .speaker(let manager): return await manager.isInstalled()
        }
    }

    func remove() async throws {
        switch self {
        case .qwen(let manager): _ = try await manager.removeModel()
        case .speaker(let manager): _ = try await manager.removeModels()
        }
    }
}

@main private enum ModelInstallIntegritySmoke {
    static func main() async throws {
        guard QwenModelManager.isAppleSilicon && SpeakerModelManager.isAppleSilicon else { return }
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("vera-model-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: root) }
        try await ChunkedDownloadSession.$testProtocol.withValue(ModelFixture.self) {
            for speaker in [false, true] {
                for scenario in ["normal", "resume", "ignored", "missing", "wrongend", "unexpected",
                                 "replace", "inplace", "prefix", "final", "rescan", "unchanged", "cancel"] {
                    let directory = root.appendingPathComponent("\(speaker)-\(scenario)")
                    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
                    try await exercise(Manager(speaker: speaker, scenario: scenario, directory: directory),
                                       scenario: scenario, directory: directory)
                }
            }
        }
        print("ModelInstallIntegritySmoke passed")
    }

    static func overwriteFirstByte(_ file: URL) throws {
        let handle = try FileHandle(forWritingTo: file)
        defer { try? handle.close() }
        try handle.write(contentsOf: Data([0x42]))
        try handle.synchronize()
    }

    static func exercise(_ manager: Manager, scenario: String, directory: URL) async throws {
        let fm = FileManager.default
        let final = directory.appendingPathComponent("model.bin")
        let part = final.appendingPathExtension("part")
        let receipt = directory.appendingPathComponent("manifest-receipt.json")
        let half = ModelFixture.payload.count / 2
        if ["resume", "ignored", "missing", "wrongend"].contains(scenario) {
            try ModelFixture.payload.prefix(half).write(to: part)
        }
        if scenario == "rescan" || scenario == "unchanged" {
            let initial = try await manager.install()
            precondition(initial == "installed")
            let before = try ModelFileStamp(final)
            let beforeReceipt = try ModelFileStamp(receipt)
            let valid = try await manager.checkInstalled()
            precondition(valid)
            try before.check(final)
            try beforeReceipt.check(receipt)
            if scenario == "unchanged" {
                let checked = try await manager.install()
                precondition(checked == "installed")
                try before.check(final)
                let actual = try Data(contentsOf: final)
                precondition(actual == ModelFixture.payload && fm.fileExists(atPath: receipt.path))
                return
            }
        }
        if scenario == "cancel" {
            let first = Task { try await manager.install() }
            let deadline = ContinuousClock.now + .seconds(5)
            while (try? ModelFileStamp(part).size) != Int64(half) {
                precondition(ContinuousClock.now < deadline, "First chunk not written")
                try await Task.sleep(for: .milliseconds(5))
            }
            do {
                try await manager.remove()
                fatalError("Removal overlapped a running transfer")
            } catch QwenModelError.downloadInProgress {} catch SpeakerModelError.downloadInProgress {}
            do {
                _ = try await manager.install()
                fatalError("Second install overlapped a running transfer")
            } catch QwenModelError.downloadInProgress {} catch SpeakerModelError.downloadInProgress {}
            await manager.cancel()
            // Restart immediately after cancel, before joining the original caller.
            let restarted = try await manager.install()
            precondition(restarted == "installed")
            do {
                _ = try await first.value
                fatalError("Cancelled download reported success")
            } catch QwenModelError.cancelled {} catch SpeakerModelError.cancelled {}
        } else {
            let shouldInstall = ["normal", "resume", "ignored"].contains(scenario)
            do {
                let status = try await manager.install { phase, bytes in
                    if scenario == "prefix" && phase == "downloading" && bytes == Int64(half) {
                        try! overwriteFirstByte(part)
                        ModelFixture.prefixEdited.signal()
                    }
                    guard phase == "verifying" else { return }
                    if FileManager.default.fileExists(atPath: part.path) {
                        if scenario == "replace" {
                            try! Data(repeating: 0x42, count: ModelFixture.payload.count).write(to: part, options: .atomic)
                        } else if scenario == "inplace" {
                            try! overwriteFirstByte(part)
                        }
                    } else if scenario == "final" || scenario == "rescan" {
                        try! overwriteFirstByte(final)
                    }
                }
                precondition(shouldInstall && status == "installed", "Unexpected success for \(scenario)")
            } catch {
                guard !shouldInstall else { throw error }
                precondition(!fm.fileExists(atPath: receipt.path), "Receipt created for \(scenario)")
                let installed = try await manager.checkInstalled()
                precondition(!installed)
                if scenario == "missing" || scenario == "wrongend" {
                    let retained = try Data(contentsOf: part)
                    precondition(retained == ModelFixture.payload.prefix(half))
                }
                return
            }
        }
        let actual = try Data(contentsOf: final)
        precondition(actual == ModelFixture.payload && fm.fileExists(atPath: receipt.path))
    }
}
