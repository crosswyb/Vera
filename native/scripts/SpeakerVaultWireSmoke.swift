#if VERA_SPEAKER_VAULT_LAB
import CryptoKit
import Darwin
import Foundation

private struct FixtureCommand: Decodable {
    struct Selected: Decodable {
        let directory: String
        let leaf: String
        let size: Int64
        let device: Int32
        let inode: UInt64
        let modifiedSeconds: Int
        let modifiedNanoseconds: Int
        let sealedSource: String
        let meetingID: String
        let segmentID: String
        let revision: UInt64
        let consentVersion: UInt64
        let startMS: UInt64
        let endMS: UInt64
        let graphs: String
        let archive: SpeakerTrackArchiveReceipt?
    }
    let selected: Selected?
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
                var selected: (SpeakerSelectedEmbeddingLab.ApprovedSource,URL)?
                if let proof = c.selected {
                    guard proof.startMS < proof.endMS else { exit(3) }
                    selected = (.init(directory:URL(fileURLWithPath:proof.directory,isDirectory:true),leaf:proof.leaf,
                        sealedIdentity:SpeakerFileIdentity(device:proof.device,inode:proof.inode),sealedSize:proof.size,
                        sealedModifiedSeconds:proof.modifiedSeconds,sealedModifiedNanoseconds:proof.modifiedNanoseconds,
                        sourceToken:proof.sealedSource,meetingID:proof.meetingID,segmentID:proof.segmentID,
                        revision:proof.revision,project:c.project,modelGeneration:c.model,
                        selected:proof.startMS..<proof.endMS,consentVersion:proof.consentVersion,archive:proof.archive),
                        URL(fileURLWithPath:proof.graphs,isDirectory:true))
                }
                state = try await host.store(sample:c.sample,profile:c.profile,version:c.sampleVersion,scope:scope,
                                             model:c.model,root:root,keys:FixtureKeys(),create:c.create,verify:c.verify,selected:selected)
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
