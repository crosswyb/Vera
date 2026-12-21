import CryptoKit
import Foundation

private struct Command: Decodable {
    let mode: String
    let workspace: String
    let project: String?
    let owner: String?
    let profile: String?
    let sample: String?
    let version: UInt64?
    let create: Bool?
    let port: Int?
    let agent: String?
    let token: String?
}

/// Deterministic bytes are solely used to create ciphertext in the initial
/// enrollment fixture. The separately launched eraser uses no provider.
private struct SyntheticKey: SpeakerMasterKeyProvider {
    func create(domain: UUID) throws -> SymmetricKey { try read(domain: domain) }
    func read(domain: UUID) throws -> SymmetricKey { SymmetricKey(data: Data(repeating: 37, count: 32)) }
    func delete(domain: UUID) throws { fatalError("cleanup must not call a key provider") }
}

@main private enum Smoke {
    private static func scoped(_ fields: [String]) -> UUID {
        let message = fields.map { "\($0.utf8.count):\($0)" }.joined()
        let prefix = Array(SHA256.hash(data: Data(message.utf8)).prefix(16))
        return UUID(uuid: (prefix[0],prefix[1],prefix[2],prefix[3],prefix[4],prefix[5],prefix[6],prefix[7],
                           prefix[8],prefix[9],prefix[10],prefix[11],prefix[12],prefix[13],prefix[14],prefix[15]))
    }

    private static func uuid(_ raw: String) -> UUID {
        let v = Array(raw)
        return UUID(uuidString: [String(v[..<8]),String(v[8..<12]),String(v[12..<16]),
                                 String(v[16..<20]),String(v[20...])].joined(separator: "-"))!
    }

    static func main() async {
        do {
            let input = FileHandle.standardInput.readDataToEndOfFile()
            guard input.count < 8192 else { exit(2) }
            let c = try JSONDecoder().decode(Command.self, from: input)
            let workspace = URL(fileURLWithPath: c.workspace, isDirectory: true)
            if c.mode == "cleanup" {
                let eraser = try SpeakerQACleanupOnly(workspace: workspace, port: c.port!, agent: c.agent!, token: c.token!)
                print(try await eraser.runOnce())
                return
            }
            guard c.mode == "seed" else { exit(2) }
            let root = workspace.deletingLastPathComponent()
                .appendingPathComponent(workspace.lastPathComponent.replacingOccurrences(
                    of:"vera-speaker-app-qa-",with:"vera-speaker-vault-qa-",options:.anchored),isDirectory:true)
            let project = c.project!, owner = c.owner!
            let scope = SpeakerVaultScope(project: scoped(["project",project]), owner: scoped(["owner",owner]),
                                          domain: scoped(["qa-vault-v1",root.path,project,owner]))
            let ref = SpeakerSampleVersion(scope: scope, profile: uuid(c.profile!), source: uuid(c.sample!),
                                           modelGeneration: UUID(uuidString:"4A0EC032-5346-4F00-B032-000000004801")!,
                                           version:c.version!)
            let vault = try SpeakerVault(parent: root, scope: scope, mode: c.create! ? .create : .use,
                                         keys: SyntheticKey(),ownerSessionActive:{ true }) {
                $0 == ref && $1 == .stage
            }
            try vault.recordClaimIntent(ref)
            try vault.stage(Data(repeating: 3, count: 64), as: ref)
            print("seeded")
        } catch {
            FileHandle.standardError.write(Data("synthetic speaker cleanup fixture did not complete\n".utf8))
            exit(3)
        }
    }
}
