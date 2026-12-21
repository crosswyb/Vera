#if VERA_SPEAKER_QA || VERA_SPEAKER_CLEANUP_TEST
import CryptoKit
import Darwin
import Foundation

/// Opens existing, receipt-bound QA vault generations in erase-only mode.
/// This executor has no dependency on model loading, AudioCore, the active QA
/// coordinator, or a Keychain provider. It is harmless if launched without a
/// current, scoped backend cleanup authority; it creates neither vault nor key.
actor SpeakerQACleanupOnly {
    enum Failure: Error { case rejected, unavailable }

    private struct Item: Codable, Hashable {
        let sampleID: String
        let profileID: String
        let sampleVersion: UInt64
        let physicalVersion: UInt64
        let purpose: String
        let lease: String?
        let modelGeneration: String?
        enum CodingKeys: String, CodingKey {
            case sampleID = "sample_id", profileID = "profile_id", sampleVersion = "sample_version"
            case physicalVersion = "physical_version", purpose, lease, modelGeneration = "model_generation"
        }
    }

    private struct Page: Decodable {
        let projectID: String
        let ownerID: String
        let items: [Item]
        enum CodingKeys: String, CodingKey { case projectID = "project_id", ownerID = "owner_id", items }
    }

    private struct Receipt: Decodable {
        let state: String
        let sampleVersion: UInt64
        enum CodingKeys: String, CodingKey { case state, sampleVersion = "sample_version" }
    }

    private final class NoRedirect: NSObject, URLSessionTaskDelegate {
        func urlSession(_ session: URLSession, task: URLSessionTask,
                        willPerformHTTPRedirection response: HTTPURLResponse, newRequest: URLRequest,
                        completionHandler: @escaping (URLRequest?) -> Void) {
            completionHandler(nil)
        }
    }

    private let workspace: URL
    private let root: URL
    private let port: Int
    private let agent: String
    private let token: String
    private let session: URLSession
    private var vaultRootIdentity: SpeakerFileIdentity?
    private var authority: SpeakerVaultScope?

    // These are the two *legacy physical addresses* used by the QA enrollment
    // sender. A future generation needs an explicit on-disk compatibility
    // decision; no floating model name/URL is accepted by this eraser.
    private static let knownGenerations = [
        UUID(uuidString: "4A0EC032-5346-4F00-B032-000000004801")!,
        UUID(uuidString: "4A0EC032-5346-4F00-B032-000000004802")!,
    ]

    init(workspace: URL, port: Int, agent: String, token: String) throws {
        guard (1...65535).contains(port), (16...200).contains(agent.utf8.count),
              Self.tokenWellFormed(token) else { throw Failure.rejected }
        // The legacy scope ID incorporates the literal trusted /private/tmp
        // spelling. Foundation's standardizedFileURL rewrites it to /tmp.
        let resolved = workspace
        let prefix = "vera-speaker-app-qa-"
        let suffix = resolved.lastPathComponent
        let opaque = String(suffix.dropFirst(prefix.count))
        guard workspace.isFileURL, workspace.deletingLastPathComponent().path == "/private/tmp",
              suffix.hasPrefix(prefix), (5...64).contains(opaque.utf8.count),
              opaque.utf8.allSatisfy({ (48...57).contains($0) || (65...90).contains($0) || (97...122).contains($0) || $0 == 45 }),
              workspace.path == "/private/tmp/" + suffix else {
            throw Failure.rejected
        }
        self.workspace = resolved
        self.root = resolved.deletingLastPathComponent().appendingPathComponent("vera-speaker-vault-qa-" + opaque,
                                                                               isDirectory: true)
        self.port = port
        self.agent = agent
        self.token = token
        let cfg = URLSessionConfiguration.ephemeral
        cfg.connectionProxyDictionary = [:]
        cfg.httpShouldSetCookies = false
        cfg.urlCache = nil
        cfg.timeoutIntervalForResource = 4
        self.session = URLSession(configuration: cfg, delegate: NoRedirect(), delegateQueue: nil)
    }

    deinit { session.invalidateAndCancel() }

    private static func lowerHex(_ value: String) -> Bool {
        value.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
    }

    private static func tokenWellFormed(_ token: String) -> Bool {
        token.utf8.count == 43 && token.utf8.allSatisfy {
            (48...57).contains($0) || (65...90).contains($0) || (97...122).contains($0) || $0 == 45 || $0 == 95
        }
    }

    private static func opaque(_ raw: String) throws -> UUID {
        guard raw.utf8.count == 32, lowerHex(raw) else { throw Failure.rejected }
        let text = Array(raw)
        guard let id = UUID(uuidString: [String(text[..<8]), String(text[8..<12]), String(text[12..<16]),
                                         String(text[16..<20]), String(text[20...])].joined(separator:"-"))
        else { throw Failure.rejected }
        return id
    }

    private static func scopedID(_ fields: [String]) -> UUID {
        let name = fields.map { "\($0.utf8.count):\($0)" }.joined()
        let digest = Array(SHA256.hash(data: Data(name.utf8)).prefix(16))
        return UUID(uuid: (digest[0], digest[1], digest[2], digest[3], digest[4], digest[5], digest[6], digest[7],
                           digest[8], digest[9], digest[10], digest[11], digest[12], digest[13], digest[14], digest[15]))
    }

    private func consume<R: Decodable>(_ path: String, body: Data? = nil) async throws -> R {
        try Task.checkCancellation()
        let url = URL(string: "http://127.0.0.1:\(port)/internal/live/v2/speaker-cleanup/\(path)")!
        var req = URLRequest(url: url)
        req.setValue("Bearer " + agent, forHTTPHeaderField: "Authorization")
        req.setValue(token, forHTTPHeaderField: "X-Vera-Speaker-Cleanup-Token")
        if let body {
            req.httpMethod = "POST"
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.httpBody = body
        }
        let (bytes, response) = try await session.bytes(for: req)
        guard (response as? HTTPURLResponse)?.statusCode == 200 else { throw Failure.unavailable }
        var payload = Data()
        for try await value in bytes {
            guard payload.count < 8192 else { throw Failure.rejected }
            payload.append(value)
        }
        return try JSONDecoder().decode(R.self, from: payload)
    }

    private func existingRoot() throws {
        var work = stat()
        guard lstat(workspace.path, &work) == 0, work.st_mode & S_IFMT == S_IFDIR,
              work.st_uid == geteuid(), work.st_mode & 0o777 == 0o700 else { throw Failure.rejected }
        let fd = open(root.path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_DIRECTORY)
        guard fd >= 0 else { throw Failure.unavailable }
        defer { close(fd) }
        var statBuf = stat()
        guard fstat(fd, &statBuf) == 0, statBuf.st_uid == geteuid(),
              statBuf.st_mode & S_IFMT == S_IFDIR, statBuf.st_mode & 0o777 == 0o700 else { throw Failure.rejected }
        let id = SpeakerFileIdentity(statBuf)
        if let vaultRootIdentity, vaultRootIdentity != id { throw Failure.rejected }
        vaultRootIdentity = id
    }

    func runOnce() async throws -> Int {
        let page: Page = try await consume("pending")
        guard (1...128).contains(page.projectID.utf8.count), (1...128).contains(page.ownerID.utf8.count),
              page.items.count <= 20, Set(page.items).count == page.items.count else { throw Failure.rejected }
        let scope = SpeakerVaultScope(project: Self.scopedID(["project", page.projectID]),
                                      owner: Self.scopedID(["owner", page.ownerID]),
                                      domain: Self.scopedID(["qa-vault-v1", root.path, page.projectID, page.ownerID]))
        if let authority, authority != scope { throw Failure.rejected }
        authority = scope
        var confirmed = 0
        for item in page.items {
            try Task.checkCancellation()
            let pid = try Self.opaque(item.profileID), sid = try Self.opaque(item.sampleID)
            guard item.purpose == "remove", item.sampleVersion > 0,
                  item.physicalVersion > 0, item.lease == nil else { throw Failure.rejected }
            var generations = Self.knownGenerations
            if let recorded = item.modelGeneration, let parsed = UUID(uuidString: recorded),
               !generations.contains(parsed) {
                generations.append(parsed)
            }
            let refs = generations.map {
                SpeakerSampleVersion(scope: scope, profile: pid, source: sid, modelGeneration: $0,
                                     version: item.physicalVersion)
            }
            do { try existingRoot() } catch { continue }  // No trusted device; pending, not removed.
            let claim = try JSONSerialization.data(withJSONObject: ["sample_version": item.sampleVersion,
                                                                     "purpose": "remove"])
            let base = "samples/\(item.sampleID)"
            let deadline = ContinuousClock.now + .seconds(24)
            let claimed: Item
            do { claimed = try await consume(base + "/claim", body: claim) } catch { continue }
            guard claimed.sampleID == item.sampleID, claimed.profileID == item.profileID,
                  claimed.sampleVersion == item.sampleVersion, claimed.physicalVersion == item.physicalVersion,
                  claimed.purpose == "remove", let lease = claimed.lease, Self.tokenWellFormed(lease) else {
                throw Failure.rejected
            }
            var outcome = "unavailable"
            do {
                let vault = try SpeakerVault(parent: root, scope: scope, mode: .cleanup,
                                             ownerSessionActive: { !Task.isCancelled && ContinuousClock.now < deadline }) {
                    refs.contains($0) && $1 == .erase
                }
                var didErase = false
                for ref in refs {
                    let result = try vault.erase(ref, attestUnallocated: true)
                    if result == .removed { didErase = true }
                }
                if didErase { outcome = "removed" }
                else if refs.allSatisfy({ (try? vault.hasClaimIntent($0)) == true }) { outcome = "unallocated" }
                vault.invalidate()
            } catch { /* either registered address unavailable: never claim removal */ }
            let body = try JSONSerialization.data(withJSONObject: ["sample_version": item.sampleVersion,
                                                                    "lease": lease, "outcome": outcome])
            do {
                let receipt: Receipt = try await consume(base + "/receipt", body: body)
                if receipt.sampleVersion == item.sampleVersion, receipt.state == "removed",
                   outcome != "unavailable" { confirmed += 1 }
            } catch { /* the next lease can attest idempotent absence on the same inode register */ }
        }
        return confirmed
    }

    func serve() async {
        while !Task.isCancelled {
            _ = try? await runOnce()
            do { try await Task.sleep(for: .seconds(3)) }
            catch { break }
        }
    }
}
#endif
