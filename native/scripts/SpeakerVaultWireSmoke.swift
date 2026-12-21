#if VERA_SPEAKER_VAULT_LAB
import CryptoKit
import Darwin
import Foundation

private struct FixtureCommand: Decodable {
    let port: Int
    let agent: String
    let vaultToken: String
    let root: String
    let project: UUID
    let owner: UUID
    let domain: UUID
    let model: UUID
    let profile: String
    let sample: String
    let sampleVersion: UInt64
    let physicalVersion: UInt64
    let create: Bool
    let verify: Bool
    let operation: SpeakerVaultLabBridge.Purpose
}

/// Fixed synthesized key permits exercising a real close/reopen across native
/// test processes. It never goes into the candidate application or Keychain.
private struct FixtureKeys: SpeakerMasterKeyProvider {
    private func key() -> SymmetricKey { SymmetricKey(data:Data(repeating:0x7b,count:32)) }
    func create(domain:UUID) throws -> SymmetricKey { key() }
    func read(domain:UUID) throws -> SymmetricKey { key() }
    func delete(domain:UUID) throws {}
}

@main enum SpeakerVaultWireSmoke {
    static func main() async {
        do {
            let bytes = FileHandle.standardInput.readDataToEndOfFile()
            guard bytes.count <= 8192, CommandLine.arguments.count == 1 else { exit(3) }
            let c = try JSONDecoder().decode(FixtureCommand.self,from:bytes)
            let root = URL(fileURLWithPath:c.root,isDirectory:true)
            let scope = SpeakerVaultScope(project:c.project,owner:c.owner,domain:c.domain)
            let host = try SpeakerVaultLabBridge(port:c.port,agent:c.agent,token:c.vaultToken)
            let state: String
            switch c.operation {
            case .store:
                state = try await host.store(sample:c.sample,profile:c.profile,version:c.sampleVersion,scope:scope,
                                             model:c.model,root:root,keys:FixtureKeys(),create:c.create,verify:c.verify)
            case .remove:
                state = try await host.remove(sample:c.sample,profile:c.profile,version:c.sampleVersion,physicalVersion:c.physicalVersion,
                                              scope:scope,model:c.model,root:root)
            }
            print(state)
        } catch SpeakerVaultLabBridge.Failure.http(409) {
            print("stale")
            exit(4)
        } catch SpeakerVaultLabBridge.Failure.http(404) {
            print("unavailable")
            exit(4)
        } catch {
            print("isolated_native_failure")
            exit(3)
        }
    }
}
#endif
