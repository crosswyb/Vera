#if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB
import CryptoKit
import Darwin
import Foundation

/// The signed release has no instance of this coordinator. An isolated QA
/// workbench accepts only the selected AAC receipt from its own backend.
actor SpeakerQAVaultCoordinator {
    private final class SessionKeys: SpeakerMasterKeyProvider {
        var values: [UUID:SymmetricKey] = [:]
        func create(domain:UUID) throws -> SymmetricKey {
            guard values[domain] == nil else { throw SpeakerVaultError.conflict }
            let key = SymmetricKey(size:.bits256)
            values[domain] = key
            return key
        }
        func read(domain:UUID) throws -> SymmetricKey {
            guard let key = values[domain] else { throw SpeakerVaultError.unavailable }
            return key
        }
        func delete(domain:UUID) throws { values.removeValue(forKey:domain) }
    }

    private let root: URL
    private let output: URL
    private let graphs: URL
    private let bridge: SpeakerVaultLabBridge
    private let keys = SessionKeys()
    private var attempts: [SpeakerVaultLabBridge.Pending:Int] = [:]
    private var binding: SpeakerVaultScope?
    private var rootIdentity: SpeakerFileIdentity?

    init(workspace:URL,output:URL,port:Int,agent:String,token:String) throws {
        self.root = workspace.deletingLastPathComponent()
            .appendingPathComponent(workspace.lastPathComponent.replacingOccurrences(
                of:"vera-speaker-app-qa-",with:"vera-speaker-vault-qa-",options:.anchored),isDirectory:true)
        guard workspace != root else { throw SpeakerVaultError.unsafeDirectory }
        self.output = output
        self.graphs = workspace.appendingPathComponent("tmp/pinned-enrollment",isDirectory:true)
        self.bridge = try SpeakerVaultLabBridge(port:port,agent:agent,token:token)
    }

    private static func identifier(_ fields:[String]) -> UUID {
        let input = fields.map { "\($0.utf8.count):\($0)" }.joined()
        let digest = Array(SHA256.hash(data:Data(input.utf8)).prefix(16))
        return UUID(uuid:(digest[0],digest[1],digest[2],digest[3],digest[4],digest[5],digest[6],digest[7],
                          digest[8],digest[9],digest[10],digest[11],digest[12],digest[13],digest[14],digest[15]))
    }

    private func scope(for queue:SpeakerVaultLabBridge.Queue) throws -> SpeakerVaultScope {
        let result = SpeakerVaultScope(project:Self.identifier(["project",queue.projectID]),
                                       owner:Self.identifier(["owner",queue.ownerID]),
                                       domain:Self.identifier(["qa-vault-v1",root.path,queue.projectID,queue.ownerID]))
        if let binding, binding != result { throw SpeakerVaultError.unauthorized }
        binding = result
        return result
    }

    private func validateRoot(create:Bool) throws {
        if create, mkdir(root.path,0o700) != 0, errno != EEXIST { throw SpeakerVaultError.unavailable }
        let fd = open(root.path,O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else { throw SpeakerVaultError.unavailable }
        defer { close(fd) }
        var st = stat()
        guard fstat(fd,&st) == 0, st.st_uid == geteuid(), st.st_mode & S_IFMT == S_IFDIR,
              st.st_mode & 0o777 == 0o700 else { throw SpeakerVaultError.unsafeDirectory }
        let actual = SpeakerFileIdentity(st)
        if let rootIdentity, rootIdentity != actual { throw SpeakerVaultError.unsafeDirectory }
        rootIdentity = actual
    }

    private func prepareScope(_ scope:SpeakerVaultScope) throws {
        try validateRoot(create:true)
        let leaf = [scope.owner,scope.project,scope.domain].map(\.uuidString).joined(separator:".")
        var info = stat()
        let noDomain = lstat(root.appendingPathComponent(leaf).path,&info) != 0 && errno == ENOENT
        guard noDomain || keys.values[scope.domain] != nil else { throw SpeakerVaultError.unavailable }
        if noDomain {
            _ = try SpeakerVault(parent:root,scope:scope,mode:.create,keys:keys,ownerSessionActive:{ !Task.isCancelled }) {_,_ in false}
        }
    }

    private func selected(_ source:SpeakerVaultLabBridge.Source,scope:SpeakerVaultScope) throws -> SpeakerSelectedEmbeddingLab.ApprovedSource {
        guard let receipt = source.representation, receipt.valid,
              let leaf = source.archiveDirectory, !leaf.isEmpty, leaf != ".", leaf != "..",
              !leaf.hasPrefix("."), !leaf.contains("/"), !leaf.utf8.contains(0), leaf.utf8.count <= 255 else {
            throw SpeakerVaultLabBridge.Failure.invalid
        }
        let directory = output.appendingPathComponent(leaf,isDirectory:true)
        guard directory.deletingLastPathComponent().standardizedFileURL == output.standardizedFileURL,
              directory.resolvingSymlinksInPath().standardizedFileURL == directory.standardizedFileURL else {
            throw SpeakerVaultError.unsafeDirectory
        }
        let range = source.sourceRange[0]..<source.sourceRange[1]
        let duration = range.upperBound - range.lowerBound
        guard duration == 10_000 || (3_000...8_000).contains(duration) else { throw SpeakerVaultLabBridge.Failure.invalid }
        let model = duration == 10_000 ? SpeakerSelectedEmbeddingLab.archiveFullGeneration
                                      : SpeakerSelectedEmbeddingLab.archiveRepeatedGeneration
        guard let dev = Int32(exactly:receipt.identity[0]),
              let inode = UInt64(exactly:receipt.identity[1]) else { throw SpeakerVaultError.corrupt }
        return SpeakerSelectedEmbeddingLab.ApprovedSource(
            directory:directory,leaf:receipt.leaf,sealedIdentity:.init(device:dev,inode:inode),
            sealedSize:receipt.identity[2],sealedModifiedSeconds:Int(receipt.identity[3] / 1_000_000_000),
            sealedModifiedNanoseconds:Int(receipt.identity[3] % 1_000_000_000),sourceToken:source.sealedSource,
            meetingID:source.meetingID,segmentID:source.segmentID,revision:source.revision,project:scope.project,
            modelGeneration:model,selected:range,consentVersion:source.grant,archive:receipt)
    }

    private func run(_ item:SpeakerVaultLabBridge.Pending,scope:SpeakerVaultScope) async throws {
        try Task.checkCancellation()
        if item.purpose == .store {
            // Missing graphs do not start a store lease. Normal WebKit and
            // optional U2 tests stay available in a vault-disabled QA build.
            for name in ["FBank.mlmodelc","Embedding.mlmodelc"] {
                var info = stat()
                guard lstat(graphs.appendingPathComponent(name).path,&info) == 0,
                      info.st_mode & S_IFMT == S_IFDIR else { throw SpeakerVaultError.unavailable }
            }
            try prepareScope(scope)
            try reserve(item,scope:scope)
            let deadline = ContinuousClock.now + .seconds(55)
            let lease = try await bridge.claim(sample:item.sampleID,profile:item.profileID,version:item.sampleVersion,purpose:.store)
            guard lease.physicalVersion == item.sampleVersion, let source = lease.source else { throw SpeakerVaultError.unauthorized }
            let approved = try selected(source,scope:scope)
            _ = try await bridge.storeClaimed(lease,scope:scope,model:approved.modelGeneration,
                      root:root,keys:keys,create:false,verify:false,deadline:deadline,selected:(approved,graphs),recoverPublished:true)
        } else {
            guard let physicalVersion = item.physicalVersion, physicalVersion < item.sampleVersion else {
                throw SpeakerVaultError.unauthorized
            }
            try validateRoot(create:false)
            let lease = try await bridge.claim(sample:item.sampleID,profile:item.profileID,version:item.sampleVersion,purpose:.remove)
            guard lease.physicalVersion == physicalVersion else { throw SpeakerVaultError.unauthorized }
            // Both fixed QA encoder generations use the same package and
            // authorization. The exact scope/id/version is never enumerated
            // from filesystem entries. A changed inode remains quarantined.
            let refs = try references(item,scope:scope,version:physicalVersion)
            let vault = try SpeakerVault(parent:root,scope:scope,mode:.cleanup,
                                          ownerSessionActive:{ !Task.isCancelled }) { ref, action in
                refs.contains(ref) && action == .erase
            }
            var erased = false
            for ref in refs {
                if try vault.erase(ref,attestUnallocated:true) == .removed { erased = true }
            }
            guard erased || refs.allSatisfy({ (try? vault.hasClaimIntent($0)) == true }) else {
                throw SpeakerVaultError.unavailable
            }
            let result = try await bridge.send(erased ? .removed : .unallocated,lease:lease)
            guard result.state == "removed" else { throw SpeakerVaultLabBridge.Failure.invalid }
        }
    }

    private func references(_ item:SpeakerVaultLabBridge.Pending,scope:SpeakerVaultScope,version:UInt64) throws -> [SpeakerSampleVersion] {
        let ids = (try SpeakerVaultLabBridge.opaqueID(item.profileID),try SpeakerVaultLabBridge.opaqueID(item.sampleID))
        return [SpeakerSelectedEmbeddingLab.archiveFullGeneration,SpeakerSelectedEmbeddingLab.archiveRepeatedGeneration].map {
            SpeakerSampleVersion(scope:scope,profile:ids.0,source:ids.1,modelGeneration:$0,version:version)
        }
    }

    private func reserve(_ item:SpeakerVaultLabBridge.Pending,scope:SpeakerVaultScope) throws {
        let refs = try references(item,scope:scope,version:item.sampleVersion)
        let vault = try SpeakerVault(parent:root,scope:scope,mode:.use,keys:keys,
                                     ownerSessionActive:{ !Task.isCancelled }) { refs.contains($0) && $1 == .stage }
        for ref in refs { try vault.recordClaimIntent(ref) }
    }

    func serve() async {
        while !Task.isCancelled {
            do {
                let queue = try await bridge.pending()
                let scope = try self.scope(for:queue)
                let present = Set(queue.items)
                attempts = attempts.filter { present.contains($0.key) }
                // Never process multiple jobs for one vault concurrently. React
                // controls stop finding an enrollment as soon as it is revoked.
                let ordered = queue.items.filter { $0.purpose == .remove } + queue.items.filter { $0.purpose == .store }
                for item in ordered where attempts[item,default:0] < 3 {
                    attempts[item,default:0] += 1
                    do { try await run(item,scope:scope) }
                    catch { if Task.isCancelled { return } }
                }
            } catch {
                if Task.isCancelled { return }
            }
            do { try await Task.sleep(for:.seconds(2)) } catch { return }
        }
    }
}
#endif
