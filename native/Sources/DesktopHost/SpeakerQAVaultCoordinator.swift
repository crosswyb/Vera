#if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB
import CryptoKit
import Darwin
import Foundation
import Security
#if VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
import AudioCore
#endif

/// The signed release has no instance of this coordinator. An isolated QA
/// workbench accepts only the selected AAC receipt from its own backend and
/// binds its synthetic templates to a workspace-local file keychain (never
/// touching the user's login keychain or production signing identity).
actor SpeakerQAVaultCoordinator {
    private static let qaKeychainService = "dev.vera.speaker-qa.vault.v1"
    private static let qaKeychainFile = "qa-isolated.keychain-db"
    private static let qaKeychainSecret = ".qa-keychain-pass"

    private let root: URL
    private let output: URL
    private let graphs: URL
    private let bridge: SpeakerVaultLabBridge
    private let pollInterval: Duration
    private var attempts: [SpeakerVaultLabBridge.Pending:Int] = [:]
    private var binding: SpeakerVaultScope?
    private var rootIdentity: SpeakerFileIdentity?

    init(workspace:URL,output:URL,port:Int,agent:String,token:String,pollInterval:Duration = .seconds(2)) throws {
        self.root = workspace.deletingLastPathComponent()
            .appendingPathComponent(workspace.lastPathComponent.replacingOccurrences(
                of:"vera-speaker-app-qa-",with:"vera-speaker-vault-qa-",options:.anchored),isDirectory:true)
        guard workspace != root else { throw SpeakerVaultError.unsafeDirectory }
        self.output = output
        self.graphs = workspace.appendingPathComponent("tmp/pinned-enrollment",isDirectory:true)
        self.bridge = try SpeakerVaultLabBridge(port:port,agent:agent,token:token)
        self.pollInterval = pollInterval
    }

    private static func identifier(_ fields:[String]) -> UUID {
        let input = fields.map { "\($0.utf8.count):\($0)" }.joined()
        let digest = Array(SHA256.hash(data:Data(input.utf8)).prefix(16))
        return UUID(uuid:(digest[0],digest[1],digest[2],digest[3],digest[4],digest[5],digest[6],digest[7],
                          digest[8],digest[9],digest[10],digest[11],digest[12],digest[13],digest[14],digest[15]))
    }

    private func scope(for queue:SpeakerVaultLabBridge.Queue) throws -> SpeakerVaultScope {
        try scope(project:queue.projectID,owner:queue.ownerID)
    }

    private func scope(project:String,owner:String) throws -> SpeakerVaultScope {
        let result = SpeakerVaultScope(project:Self.identifier(["project",project]),
                                       owner:Self.identifier(["owner",owner]),
                                       domain:Self.identifier(["qa-vault-v1",root.path,project,owner]))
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

    private func readPrivatePassphrase(_ url:URL) throws -> [UInt8] {
        let fd = open(url.path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        guard fd >= 0 else { throw SpeakerVaultError.unavailable }
        defer { close(fd) }
        var st = stat()
        guard fstat(fd, &st) == 0, st.st_uid == geteuid(), st.st_mode & S_IFMT == S_IFREG,
              st.st_nlink == 1, st.st_mode & 0o777 == 0o600, st.st_size == 64 else {
            throw SpeakerVaultError.unavailable
        }
        guard let data = try FileHandle(fileDescriptor: fd, closeOnDealloc: false).read(upToCount: 65),
              data.count == 64 else { throw SpeakerVaultError.unavailable }
        return Array(data)
    }

    private func excludeFromBackup(_ url:URL) throws {
        var mutable = url
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try mutable.setResourceValues(values)
    }

    private func qaKeys(create:Bool) throws -> FileKeychainSpeakerKeys {
        try validateRoot(create:create)
        let kcURL = root.appendingPathComponent(Self.qaKeychainFile)
        let passURL = root.appendingPathComponent(Self.qaKeychainSecret)
        let passBytes: [UInt8]
        if create {
            var existing = stat()
            guard lstat(kcURL.path, &existing) != 0, errno == ENOENT,
                  lstat(passURL.path, &existing) != 0, errno == ENOENT else {
                throw SpeakerVaultError.conflict
            }
            let random = SymmetricKey(size: .bits256).withUnsafeBytes {
                $0.map { String(format: "%02x", $0) }.joined()
            }
            let raw = Data(random.utf8)
            let fd = open(passURL.path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
            guard fd >= 0 else { throw SpeakerVaultError.conflict }
            defer { close(fd) }
            try FileHandle(fileDescriptor: fd, closeOnDealloc: false).write(contentsOf: raw)
            guard fsync(fd) == 0 else { throw SpeakerVaultError.unavailable }
            try excludeFromBackup(passURL)
            passBytes = Array(raw)
            var created: SecKeychain?
            let status = SecKeychainCreate(kcURL.path, UInt32(passBytes.count), passBytes, false, nil, &created)
            guard status == errSecSuccess, created != nil else { throw SpeakerVaultError.unavailable }
            guard chmod(kcURL.path, 0o600) == 0 else { throw SpeakerVaultError.unsafeDirectory }
            try excludeFromBackup(kcURL)
        } else {
            passBytes = try readPrivatePassphrase(passURL)
            var info = stat()
            guard lstat(kcURL.path, &info) == 0, info.st_uid == geteuid(),
                  info.st_mode & S_IFMT == S_IFREG, info.st_nlink == 1,
                  info.st_mode & 0o077 == 0 else { throw SpeakerVaultError.unavailable }
        }
        let target = try SpeakerKeychainTarget(path: kcURL.path)
        return FileKeychainSpeakerKeys(target: target, service: Self.qaKeychainService) { keychain in
            let unlockStatus = SecKeychainUnlock(keychain, UInt32(passBytes.count), passBytes, true)
            guard unlockStatus == errSecSuccess else { throw SpeakerVaultError.unavailable }
        }
    }

    private func prepareScope(_ scope:SpeakerVaultScope) throws -> FileKeychainSpeakerKeys {
        try validateRoot(create:true)
        let leaf = [scope.owner,scope.project,scope.domain].map(\.uuidString).joined(separator:".")
        var info = stat()
        let noDomain = lstat(root.appendingPathComponent(leaf).path,&info) != 0 && errno == ENOENT
        if noDomain {
            let createdKeys = try qaKeys(create:true)
            _ = try SpeakerVault(parent:root,scope:scope,mode:.create,keys:createdKeys,ownerSessionActive:{ !Task.isCancelled }) {_,_ in false}
            // securityd atomically rewrites the keychain file on SecItemAdd;
            // re-enforce 0600 permissions, backup exclusion, and capture the settled target inode.
            let kcURL = root.appendingPathComponent(Self.qaKeychainFile)
            guard chmod(kcURL.path, 0o600) == 0 else { throw SpeakerVaultError.unsafeDirectory }
            try excludeFromBackup(kcURL)
            return try qaKeys(create:false)
        }
        let keys = try qaKeys(create:false)
        _ = try SpeakerVault(parent:root,scope:scope,mode:.use,keys:keys,ownerSessionActive:{ !Task.isCancelled }) {_,_ in false}
        return keys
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
            let keys = try prepareScope(scope)
            try reserve(item,scope:scope,keys:keys)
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
            let refs = try references(item,scope:scope,version:physicalVersion,extraGeneration:lease.modelGeneration ?? item.modelGeneration)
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

    private func references(_ item:SpeakerVaultLabBridge.Pending,scope:SpeakerVaultScope,version:UInt64,extraGeneration:String? = nil) throws -> [SpeakerSampleVersion] {
        let ids = (try SpeakerVaultLabBridge.opaqueID(item.profileID),try SpeakerVaultLabBridge.opaqueID(item.sampleID))
        var generations = [SpeakerSelectedEmbeddingLab.archiveFullGeneration,SpeakerSelectedEmbeddingLab.archiveRepeatedGeneration]
        if let extraGeneration, let parsed = UUID(uuidString: extraGeneration), !generations.contains(parsed) {
            generations.append(parsed)
        }
        return generations.map {
            SpeakerSampleVersion(scope:scope,profile:ids.0,source:ids.1,modelGeneration:$0,version:version)
        }
    }

    private func reserve(_ item:SpeakerVaultLabBridge.Pending,scope:SpeakerVaultScope,keys:any SpeakerMasterKeyProvider) throws {
        let refs = try references(item,scope:scope,version:item.sampleVersion)
        let vault = try SpeakerVault(parent:root,scope:scope,mode:.use,keys:keys,
                                     ownerSessionActive:{ !Task.isCancelled }) { refs.contains($0) && $1 == .stage }
        for ref in refs { try vault.recordClaimIntent(ref) }
    }

    func serve(onPendingStorePoll: (@Sendable () -> Void)? = nil) async {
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
                if ordered.contains(where: { $0.purpose == .store }) { onPendingStorePoll?() }
                #if VERA_SPEAKER_MATCH_QA
                // Cleanup always takes priority over the optional synthetic
                // comparison lane. Do not block AppKit or run two vault jobs.
                for task in try await bridge.pendingMatches().prefix(2) {
                    do { try await match(task,queue:queue,scope:scope) }
                    catch { if Task.isCancelled { return } }
                }
                #endif
            } catch {
                if Task.isCancelled { return }
            }
            do { try await Task.sleep(for:pollInterval) } catch { return }
        }
    }
}

#if VERA_SPEAKER_MATCH_QA
extension SpeakerQAVaultCoordinator {
    private func match(_ task:String, queue:SpeakerVaultLabBridge.Queue, scope:SpeakerVaultScope) async throws {
        let began = ContinuousClock.now
        let lease = try await bridge.claimMatch(task)
        guard lease.projectID == queue.projectID, lease.ownerID == queue.ownerID else {
            throw SpeakerVaultError.unauthorized
        }
        let dateLimit = Date(timeIntervalSince1970:lease.authorizationExpiresAt)
        var deadline = began + .seconds(lease.ttlSeconds)
        func live() -> Bool {
            !Task.isCancelled && ContinuousClock.now < deadline && Date() < dateLimit
        }
        func recheck() async throws {
            guard live() else { throw SpeakerVaultError.unauthorized }
            let from = ContinuousClock.now
            let check = try await bridge.claimMatch(task,previous:lease)
            deadline = min(deadline,from + .seconds(check.ttlSeconds))
            guard live() else { throw SpeakerVaultError.unauthorized }
        }
        var suggestion: String?
        do {
            // Only authorized, archived, single microphone-source laboratory
            // signals. Existing storage permission cannot manufacture a match.
            guard lease.source.scope[1] == "microphone", !lease.templates.isEmpty else {
                throw SpeakerVaultError.unauthorized
            }
            let source = try selected(lease.source,scope:scope)
            let repeated = source.modelGeneration == SpeakerSelectedEmbeddingLab.archiveRepeatedGeneration
            let encoder = SpeakerMatcher.qaArchiveEncoder(repeated:repeated)
            guard encoder.generation == source.modelGeneration,
                  lease.templates.allSatisfy({ $0.repeated == repeated && $0.sampleVersion > 0
                         && $0.grantVersion > 0 && $0.expiresAt.isFinite && Date(timeIntervalSince1970:$0.expiresAt) > Date() }) else {
                throw SpeakerVaultError.unauthorized
            }
            let samples: [SpeakerMatcher.Sample] = try lease.templates.map { item in
                let profile = try SpeakerVaultLabBridge.opaqueID(item.profileID)
                let sample = try SpeakerVaultLabBridge.opaqueID(item.sampleID)
                let ref = SpeakerSampleVersion(scope:scope,profile:profile,source:sample,
                                                modelGeneration:encoder.generation,version:item.sampleVersion)
                return .init(ref:ref,enrollment:.authorized(grantVersion:item.grantVersion),
                             encoder:encoder,scene:.roomMic,expires:Date(timeIntervalSince1970:item.expiresAt))
            }
            try await recheck()
            var query: [Float] = []
            var clock: (Range<UInt64>,UInt64,UInt64)?
            try SpeakerSelectedEmbeddingLab.withNativeFeatures(for:source,graphs:graphs,current:live) { vector,cut in
                guard let mono = cut.pcm.floatChannelData?[0] else { throw SpeakerVaultError.unavailable }
                // Fixed conservative digitized-signal gate for this QA fixture
                // only. It cannot distinguish a human, overlap, or silence in
                // field data, and does not extend an authorized window.
                let count = Int(cut.pcm.frameLength)
                let active = stride(from:0,to:count,by:160).reduce(0) { frames, start in
                    let end = min(start + 160,count)
                    let rms2 = (start..<end).reduce(0.0) { sum,idx in
                        let value = Double(mono[idx])
                        return sum + value * value
                    } / Double(end - start)
                    return frames + (rms2.isFinite && rms2 >= 0.000081 ? end - start : 0)
                }
                let limited = min(cut.inputFrames.upperBound - cut.inputFrames.lowerBound,
                                  UInt64(active) * cut.inputRate / 16000)
                guard limited >= 2 * cut.inputRate else { throw SpeakerVaultError.unavailable }
                clock = (cut.inputFrames,cut.inputRate,limited)
                query = vector
            }
            guard let (range,rate,voiced) = clock,
                  let library = UInt64(lease.libraryVersion.prefix(16),radix:16), library > 0 else {
                throw SpeakerVaultError.unavailable
            }
            try await recheck()
            try validateRoot(create:false)
            let grantID = Self.identifier(["qa-match-purpose",queue.projectID,queue.ownerID,lease.source.meetingID,task,
                                          String(lease.source.grant),String(lease.matchVersion)])
            let lineage = Self.identifier(["qa-match-turn",lease.source.meetingID,lease.streamID,lease.source.segmentID])
            let auth = SpeakerMatcher.Scope(vault:scope,meeting:lease.source.meetingID,stream:lease.streamID,
                epoch:lease.source.scope[0],track:.microphone,grantID:grantID,grantVersion:lease.matchVersion,
                sourceRate:Int(rate),allowedFrames:range)
            let ticket = SpeakerMatcher.Ticket(scope:auth,lineage:lineage,evidenceVersion:lease.source.revision,
                libraryVersion:library,encoder:encoder,scene:.roomMic)
            let status = SpeakerMatcher.Snapshot(ticket:ticket,recognitionAllowed:true,leaseEnd:deadline,
                                                grantEnd:dateLimit,samples:samples)
            let refs = samples.map(\.ref)
            let keys = try qaKeys(create:false)
            let vault = try SpeakerVault(parent:root,scope:scope,mode:.use,keys:keys,ownerSessionActive:live) { ref,op in
                op == .read && refs.contains(ref) && live()
            }
            let window = SpeakerMatcher.Window(ticket:ticket,turn:lineage,frames:range,voicedFrames:voiced,
                                               quality:.cleanSingleVoice,embedding:query)
            let result = SpeakerMatcher.qaArchive(repeated:repeated).decide(ticket,windows:[window],
                        current:{ live() ? status : nil },read: { ref in
                guard live(), let sealed = try? vault.read(ref), sealed.count == encoder.dimension * MemoryLayout<Float>.size else {
                    return nil
                }
                return sealed.withUnsafeBytes { bytes in
                    (0..<encoder.dimension).map { bytes.loadUnaligned(fromByteOffset:$0*MemoryLayout<Float>.size,as:Float.self) }
                }
            })
            if case .suggestion(let id) = result {
                suggestion = id.uuidString.replacingOccurrences(of:"-",with:"").lowercased()
            }
            // An automatic/native-conflict result cannot be projected through
            // this contract. Suggestions remain opaque and do not update names.
        } catch {
            suggestion = nil
        }
        try await recheck()
        try await bridge.completeMatch(task,claim:lease,profile:suggestion)
    }
}
#endif

#if VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
extension SpeakerQAVaultCoordinator {
    func liveCaptureScope(meeting:String,loan:SpeakerVaultLabBridge.LiveClaim,deadline:ContinuousClock.Instant) throws
        -> SpeakerQALiveDigitalCapture.Scope {
        let vault = try scope(project:loan.projectID,owner:loan.ownerID)
        return .init(job:try SpeakerVaultLabBridge.opaqueID(loan.taskID),project:vault.project,owner:vault.owner,
              meeting:meeting,epoch:loan.epoch,stream:loan.streamID,attributionVersion:loan.attributionVersion,
              useVersion:loan.useVersion,frames:loan.firstFrame..<loan.lastFrame,expires:deadline)
    }

    /// Runs on the vault actor, never on AudioCore's capture queue or AppKit.
    /// A and B share the pinned 16 kHz selected-window encoder in this
    /// digitized QA rehearsal only; no field operating point is established.
    func scoreLive(_ cut:SpeakerQALiveDigitalCapture.Cut,scope permit:SpeakerQALiveDigitalCapture.Scope,
                   loan:SpeakerVaultLabBridge.LiveClaim) throws -> String? {
        guard cut.frames == permit.frames,cut.samples.count == 64_000,
              let library=UInt64(loan.libraryVersion.prefix(16),radix:16),library > 0,
              !loan.templates.isEmpty else { return nil }
        let date=Date(timeIntervalSince1970:loan.authorizationExpiresAt)
        func live() -> Bool { !Task.isCancelled && permit.expires > .now && date > Date() }
        guard live() else { return nil }
        let vaultScope=try scope(project:loan.projectID,owner:loan.ownerID)
        guard permit.project == vaultScope.project,permit.owner == vaultScope.owner else { throw SpeakerVaultError.unauthorized }
        let voiced=stride(from:0,to:cut.samples.count,by:160).reduce(0) { sum,start in
            let power = cut.samples[start..<(start+160)].reduce(0.0) { $0 + Double($1) * Double($1) } / 160
            return sum + (power.isFinite && power >= 0.000081 ? 160 : 0)
        }
        guard voiced >= 32_000,loan.templates.allSatisfy({ $0.repeated && $0.sampleVersion > 0 && $0.grantVersion > 0
                  && $0.expiresAt.isFinite && Date(timeIntervalSince1970:$0.expiresAt) > Date() }) else { return nil }
        let encoder=SpeakerMatcher.qaArchiveEncoder(repeated:true)
        let templates:[SpeakerMatcher.Sample] = try loan.templates.map { item in
            let ref=SpeakerSampleVersion(scope:vaultScope,profile:try SpeakerVaultLabBridge.opaqueID(item.profileID),
                    source:try SpeakerVaultLabBridge.opaqueID(item.sampleID),modelGeneration:encoder.generation,version:item.sampleVersion)
            return .init(ref:ref,enrollment:.authorized(grantVersion:item.grantVersion),encoder:encoder,scene:.roomMic,
                         expires:Date(timeIntervalSince1970:item.expiresAt))
        }
        let vector=try SpeakerSelectedEmbeddingLab.liveFeatures(samples:cut.samples,graphs:graphs,current:live)
        guard live() else { return nil }
        let auth=SpeakerMatcher.Scope(vault:vaultScope,meeting:permit.meeting,stream:permit.stream,epoch:permit.epoch,
                track:.microphone,grantID:permit.job,grantVersion:permit.useVersion,sourceRate:16_000,allowedFrames:permit.frames)
        let ticket=SpeakerMatcher.Ticket(scope:auth,lineage:cut.id,evidenceVersion:1,libraryVersion:library,
                 encoder:encoder,scene:.roomMic)
        let snapshot=SpeakerMatcher.Snapshot(ticket:ticket,recognitionAllowed:true,leaseEnd:permit.expires,
                                             grantEnd:date,samples:templates)
        let refs=templates.map(\.ref)
        try validateRoot(create:false)
        let keys = try qaKeys(create:false)
        let vault=try SpeakerVault(parent:root,scope:vaultScope,mode:.use,keys:keys,ownerSessionActive:live) { ref,use in
            use == .read && refs.contains(ref) && live()
        }
        let window=SpeakerMatcher.Window(ticket:ticket,turn:cut.id,frames:cut.frames,voicedFrames:UInt64(voiced),
                                          quality:.cleanSingleVoice,embedding:vector)
        let decision=SpeakerMatcher.qaLive().decide(ticket,windows:[window],
                   current:{ live() ? snapshot : nil },read:{ ref in
            guard live(),let bytes=try? vault.read(ref),bytes.count == encoder.dimension * MemoryLayout<Float>.size else { return nil }
            return bytes.withUnsafeBytes { data in
                (0..<encoder.dimension).map { data.loadUnaligned(fromByteOffset:$0*MemoryLayout<Float>.size,as:Float.self) }
            }
        })
        guard live(), case .suggestion(let id)=decision else { return nil }
        return id.uuidString.replacingOccurrences(of:"-",with:"").lowercased()
    }
}
#endif
#endif
