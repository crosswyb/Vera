#if VERA_SPEAKER_VAULT_LAB
import Darwin
import Foundation

/// The only backend bytes permitted to cross the native lab boundary are
/// scoped identifiers, consent/lease versions and bounded state receipts.
/// The token belongs to the trusted local host, never a WebKit message.
final class SpeakerVaultLabBridge {
    enum Failure: Error {
        case invalid, http(Int), inactive
    }
    struct Source: Decodable, Equatable {
        let meetingID: String
        let segmentID: String
        let revision: UInt64
        let scope: [String]
        let grant: UInt64
        let sourceRange: [UInt64]
        let sealedSource: String
        let recordingID: String?
        let representation: SpeakerTrackArchiveReceipt?
        let archiveDirectory: String?
        private enum CodingKeys: String, CodingKey {
            case meetingID = "meeting_id", segmentID = "segment_id", sourceRange = "source_range"
            case sealedSource = "sealed_source", recordingID = "recording_id", revision, scope, grant, representation
            case archiveDirectory = "archive_directory"
        }

        var valid: Bool {
            !meetingID.isEmpty && !segmentID.isEmpty && revision > 0 && grant > 0 && scope.count == 3
                && ["system","microphone"].contains(scope[1]) && sourceRange.count == 2
                && sourceRange[0] < sourceRange[1] && sealedSource.count == 64
                && sealedSource.allSatisfy { $0.isASCII && $0.isHexDigit }
                && (representation.map {
                    $0.valid && $0.epoch == scope[0] && $0.source == scope[1] && $0.recordingID == recordingID
                } ?? true)
        }
    }
    struct Lease: Decodable {
        let sampleID: String
        let profileID: String
        let sampleVersion: UInt64
        let purpose: Purpose
        let lease: String
        let source: Source?
        let physicalVersion: UInt64?
        let modelGeneration: String?
        private enum CodingKeys: String, CodingKey {
            case sampleID = "sample_id", profileID = "profile_id", sampleVersion = "sample_version", purpose, lease, source
            case physicalVersion = "physical_version", modelGeneration = "model_generation"
        }
    }
    struct Pending: Decodable, Hashable {
        let sampleID: String
        let profileID: String
        let sampleVersion: UInt64
        let purpose: Purpose
        let physicalVersion: UInt64?
        let modelGeneration: String?
        private enum CodingKeys: String, CodingKey {
            case sampleID = "sample_id", profileID = "profile_id", sampleVersion = "sample_version", purpose
            case physicalVersion = "physical_version", modelGeneration = "model_generation"
        }
    }
    struct Queue: Decodable {
        let projectID: String
        let ownerID: String
        let items: [Pending]
        private enum CodingKeys: String, CodingKey {
            case projectID = "project_id", ownerID = "owner_id", items
        }
    }
    enum Purpose: String, Codable { case store, remove }
    enum Outcome: String, Encodable { case prepared, activated, removed, unavailable, unallocated }
    struct Receipt: Decodable {
        let state: String
        let sampleVersion: UInt64
        private enum CodingKeys: String, CodingKey { case state, sampleVersion = "sample_version" }
    }
    private struct Request: Encodable {
        let sampleVersion: UInt64
        let purpose: Purpose
    }
    private struct Response: Encodable {
        let sampleVersion: UInt64
        let lease: String
        let outcome: Outcome
        let modelGeneration: String?
    }
    private final class NoRedirect: NSObject, URLSessionTaskDelegate {
        func urlSession(_ session:URLSession, task:URLSessionTask, willPerformHTTPRedirection response:HTTPURLResponse,
                        newRequest request:URLRequest, completionHandler:@escaping (URLRequest?) -> Void) {
            completionHandler(nil)
        }
    }

    private let port: Int
    private let agent: String
    private let token: String
    private let session: URLSession

    init(port:Int,agent:String,token:String) throws {
        guard (1...65535).contains(port), (12...200).contains(agent.utf8.count),
              (12...200).contains(token.utf8.count) else { throw Failure.invalid }
        self.port = port
        self.agent = agent
        self.token = token
        let config = URLSessionConfiguration.ephemeral
        config.connectionProxyDictionary = [:]
        config.httpShouldSetCookies = false
        config.urlCache = nil
        config.timeoutIntervalForResource = 4
        self.session = URLSession(configuration:config,delegate:NoRedirect(),delegateQueue:nil)
    }
    deinit { session.invalidateAndCancel() }

    static func opaqueID(_ text:String) throws -> UUID {
        guard text.count == 32, text.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) else {
            throw Failure.invalid
        }
        let raw = Array(text)
        let groups = [String(raw[0..<8]),String(raw[8..<12]),String(raw[12..<16]),String(raw[16..<20]),String(raw[20..<32])]
        guard let uuid = UUID(uuidString:groups.joined(separator:"-")) else { throw Failure.invalid }
        return uuid
    }

    private func request<R:Decodable>(_ path:String, body:Data? = nil, resource:String = "speaker-profiles") async throws -> R {
        let url = URL(string:"http://127.0.0.1:\(port)/internal/live/v2/\(resource)/\(path)")!
        var request = URLRequest(url:url)
        request.setValue("Bearer " + agent,forHTTPHeaderField:"Authorization")
        request.setValue(token,forHTTPHeaderField:"X-Vera-Speaker-Vault-Token")
        if let body {
            request.httpMethod = "POST"
            request.setValue("application/json",forHTTPHeaderField:"Content-Type")
            request.httpBody = body
        }
        let (bytes,response) = try await session.bytes(for:request)
        guard let status = (response as? HTTPURLResponse)?.statusCode else { throw Failure.invalid }
        guard status == 200 else { throw Failure.http(status) }
        var data = Data()
        for try await byte in bytes {
            guard data.count < 8192 else { throw Failure.invalid }
            data.append(byte)
        }
        let decoder = JSONDecoder()
        return try decoder.decode(R.self,from:data)
    }

    private func request<T:Encodable,R:Decodable>(_ input:T, sample:String,path:String) async throws -> R {
        _ = try Self.opaqueID(sample)
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        return try await request("samples/\(sample)/\(path)",body:encoder.encode(input))
    }

    func pending() async throws -> Queue {
        let queue:Queue = try await request("pending")
        guard (1...128).contains(queue.projectID.utf8.count), (1...128).contains(queue.ownerID.utf8.count),
              queue.items.count <= 20, Set(queue.items).count == queue.items.count else { throw Failure.invalid }
        for item in queue.items {
            _ = try Self.opaqueID(item.sampleID)
            _ = try Self.opaqueID(item.profileID)
            guard item.sampleVersion > 0 else { throw Failure.invalid }
        }
        return queue
    }
    func claim(sample:String,profile:String,version:UInt64,purpose:Purpose) async throws -> Lease {
        let response:Lease = try await request(Request(sampleVersion:version,purpose:purpose),sample:sample,path:"claim")
        guard response.sampleID == sample, response.profileID == profile, response.sampleVersion == version,
              response.purpose == purpose, response.lease.count == 43,
              purpose == .store ? response.source?.valid == true : response.source == nil else { throw Failure.invalid }
        return response
    }
    func send(_ outcome:Outcome,lease:Lease,modelGeneration:UUID? = nil) async throws -> Receipt {
        let response:Receipt = try await request(Response(sampleVersion:lease.sampleVersion,lease:lease.lease,
                                                          outcome:outcome,modelGeneration:modelGeneration?.uuidString),
                                                 sample:lease.sampleID,path:"receipt")
        guard response.sampleVersion == lease.sampleVersion else { throw Failure.invalid }
        return response
    }

    /// The caller's separately authorized fixture issues a one-operation
    /// handle. Bytes are generated and consumed here on the native host.
    func store(sample:String,profile:String,version:UInt64, scope:SpeakerVaultScope, model:UUID,
               root:URL, keys:any SpeakerMasterKeyProvider, create:Bool, verify:Bool,
               selected: (SpeakerSelectedEmbeddingLab.ApprovedSource,URL)? = nil) async throws -> String {
        let localDeadline = ContinuousClock.now + .seconds(55)
        let lease = try await claim(sample:sample,profile:profile,version:version,purpose:.store)
        return try await storeClaimed(lease,scope:scope,model:model,root:root,keys:keys,create:create,verify:verify,
                                      deadline:localDeadline,selected:selected)
    }

    func storeClaimed(_ lease:Lease, scope:SpeakerVaultScope,model:UUID,root:URL,keys:any SpeakerMasterKeyProvider,
                      create:Bool,verify:Bool,deadline:ContinuousClock.Instant,
                      selected:(SpeakerSelectedEmbeddingLab.ApprovedSource,URL)?,
                      recoverPublished:Bool = false) async throws -> String {
        guard lease.purpose == .store else { throw Failure.invalid }
        let sampleRef = try SpeakerSampleVersion(scope:scope,profile:Self.opaqueID(lease.profileID),
                                                source:Self.opaqueID(lease.sampleID),modelGeneration:model,
                                                version:lease.sampleVersion)
        if let (source,_) = selected {
            guard let declared = lease.source, SpeakerSelectedEmbeddingLab.compatible(declared,with:source,for:sampleRef)
            else { throw Failure.inactive }
        }
        var localActive = false
        let vault = try SpeakerVault(parent:root,scope:scope,mode:create ? .create : .use,
                                     keys:keys,ownerSessionActive:{ !Task.isCancelled && !localActive && ContinuousClock.now < deadline }) { ref,use in
            ref == sampleRef && use == .stage && !localActive
        }
        if verify {
            try vault.verifyPublishedStage(sampleRef)
        } else if recoverPublished, try vault.hasPublishedStage(sampleRef) {
            // Publish succeeded but its wire receipt was interrupted. The
            // same valid, authorized version may be acknowledged without rewriting.
        } else if let (source,graphs) = selected {
            try SpeakerSelectedEmbeddingLab.withSealedTemplate(for:source,graphs:graphs,current:{
                !Task.isCancelled && !localActive && ContinuousClock.now < deadline
            }) {
                try vault.stage($0,as:sampleRef)
            }
        } else {
            let vector = (0..<32).map { index in Float(index)/32.0 - 0.5 }
            try vector.withUnsafeBytes { try vault.stage(Data($0),as:sampleRef) }
        }
        let prepared = try await send(.prepared,lease:lease,modelGeneration:model)
        guard prepared.state == "prepared" else { throw Failure.invalid }
        try vault.verifyPublishedStage(sampleRef)
        let activated = try await send(.activated,lease:lease,modelGeneration:model)
        guard activated.state == "active" else { throw Failure.invalid }
        localActive = true
        vault.invalidate()
        return activated.state
    }

    /// The physical version is the host's pinned staging reference. Backend
    /// withdrawal advances its separate logical version before issuing remove.
    func remove(sample:String,profile:String,version:UInt64, physicalVersion:UInt64,scope:SpeakerVaultScope,
                model:UUID,root:URL) async throws -> String {
        let lease = try await claim(sample:sample,profile:profile,version:version,purpose:.remove)
        let ref = try SpeakerSampleVersion(scope:scope,profile:Self.opaqueID(profile),source:Self.opaqueID(sample),
                                           modelGeneration:model,version:physicalVersion)
        let vault = try SpeakerVault(parent:root,scope:scope,mode:.cleanup,ownerSessionActive:{ true }) {
            $0 == ref && $1 == .erase
        }
        try vault.erase(ref)
        let removed = try await send(.removed,lease:lease)
        guard removed.state == "removed" else { throw Failure.invalid }
        return removed.state
    }
}

#if VERA_SPEAKER_QA && VERA_SPEAKER_MATCH_QA
extension SpeakerVaultLabBridge {
    struct MatchTemplate: Decodable, Equatable {
        let profileID: String
        let sampleID: String
        let sampleVersion: UInt64
        let grantVersion: UInt64
        let expiresAt: Double
        let repeated: Bool
        private enum CodingKeys: String, CodingKey {
            case profileID = "profile_id", sampleID = "sample_id", sampleVersion = "sample_version"
            case grantVersion = "grant_version", expiresAt = "expires_at", repeated
        }
    }
    struct MatchClaim: Decodable {
        let lease: String
        let ttlSeconds: Double
        let projectID: String
        let ownerID: String
        let libraryVersion: String
        let matchVersion: UInt64
        let streamID: String
        let authorizationExpiresAt: Double
        let source: Source
        let templates: [MatchTemplate]
        private enum CodingKeys: String, CodingKey {
            case lease, source, templates, ttlSeconds = "ttl_seconds", projectID = "project_id", ownerID = "owner_id"
            case libraryVersion = "library_version", matchVersion = "match_version"
            case streamID = "stream_id", authorizationExpiresAt = "authorization_expires_at"
        }
        func pinned(to earlier: Self) -> Bool {
            lease == earlier.lease && projectID == earlier.projectID && ownerID == earlier.ownerID
                && libraryVersion == earlier.libraryVersion && matchVersion == earlier.matchVersion && streamID == earlier.streamID
                && authorizationExpiresAt == earlier.authorizationExpiresAt && source == earlier.source
                && templates == earlier.templates
        }
    }
    private struct TaskRef: Decodable {
        let taskID: String
        private enum CodingKeys: String, CodingKey { case taskID = "task_id" }
    }
    private struct MatchQueue: Decodable { let items: [TaskRef] }
    private struct MatchReport: Encodable {
        let lease: String
        let state: String?
        let profileID: String?
        enum CodingKeys: String, CodingKey {
            case lease, state, profileID = "profile_id"
        }
        func encode(to encoder: Encoder) throws {
            var values = encoder.container(keyedBy:CodingKeys.self)
            try values.encode(lease,forKey:.lease)
            if let state {
                try values.encode(state,forKey:.state)
                if let profileID { try values.encode(profileID,forKey:.profileID) }
                else { try values.encodeNil(forKey:.profileID) }
            }
        }
    }
    private struct MatchStatus: Decodable { let state: String }

    func pendingMatches() async throws -> [String] {
        let queue: MatchQueue = try await request("pending",resource:"speaker-match")
        let ids = queue.items.map(\.taskID)
        guard ids.count <= 20, Set(ids).count == ids.count else { throw Failure.invalid }
        for id in ids { _ = try Self.opaqueID(id) }
        return ids
    }
    func claimMatch(_ task:String, previous: MatchClaim? = nil) async throws -> MatchClaim {
        _ = try Self.opaqueID(task)
        let phase = previous == nil ? "claim" : "current"
        let body: Data
        if let previous {
            body = try JSONEncoder().encode(MatchReport(lease:previous.lease,state:nil,profileID:nil))
        } else { body = Data("{}".utf8) }
        let reply: MatchClaim = try await request("\(task)/\(phase)",body:body,resource:"speaker-match")
        guard reply.lease.utf8.count == 43, reply.lease.utf8.allSatisfy({
                  (48...57).contains($0) || (65...90).contains($0) || (97...122).contains($0) || $0 == 45 || $0 == 95
              }), reply.ttlSeconds.isFinite, reply.ttlSeconds > 0, reply.ttlSeconds <= 60,
              (1...128).contains(reply.streamID.utf8.count), reply.matchVersion > 0,
              reply.libraryVersion.utf8.count == 64,
              reply.libraryVersion.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }),
              reply.authorizationExpiresAt.isFinite && reply.authorizationExpiresAt > Date().timeIntervalSince1970,
              reply.source.valid, reply.templates.count <= 40,
              Set(reply.templates.map(\.sampleID)).count == reply.templates.count,
              previous.map({reply.pinned(to:$0)}) ?? true else { throw Failure.invalid }
        return reply
    }
    func completeMatch(_ task:String, claim:MatchClaim, profile:String?) async throws {
        _ = try Self.opaqueID(task)
        if let profile { _ = try Self.opaqueID(profile) }
        let state = profile == nil ? "unknown" : "suggested"
        let body = try JSONEncoder().encode(MatchReport(lease:claim.lease,state:state,profileID:profile))
        let reply: MatchStatus = try await request("\(task)/complete",body:body,resource:"speaker-match")
        guard reply.state == state || (profile != nil && reply.state == "unknown") else { throw Failure.inactive }
    }
}
#endif

#if VERA_SPEAKER_QA && VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
extension SpeakerVaultLabBridge {
    struct LiveClaim: Decodable, Equatable {
        let taskID:String
        let lease:String
        let projectID:String
        let ownerID:String
        let streamID:String
        let epoch:String
        let source:String
        let firstFrame:UInt64
        let lastFrame:UInt64
        let attributionVersion:UInt64
        let useVersion:UInt64
        let libraryVersion:String
        let authorizationExpiresAt:Double
        let ttlSeconds:Double
        let templates:[MatchTemplate]
        enum CodingKeys:String,CodingKey {
            case taskID="task_id",lease,projectID="project_id",ownerID="owner_id",streamID="stream_id",epoch="capture_epoch"
            case source,firstFrame="first_frame",lastFrame="last_frame",attributionVersion="authorization_version"
            case useVersion="use_version",libraryVersion="library_version",authorizationExpiresAt="authorization_expires_at"
            case ttlSeconds="ttl_seconds",templates
        }
        func pins(_ original:Self) -> Bool {
            taskID == original.taskID && lease == original.lease && projectID == original.projectID && ownerID == original.ownerID
                && streamID == original.streamID && epoch == original.epoch && source == original.source
                && firstFrame == original.firstFrame && lastFrame == original.lastFrame
                && attributionVersion == original.attributionVersion && useVersion == original.useVersion
                && libraryVersion == original.libraryVersion && authorizationExpiresAt == original.authorizationExpiresAt
                && templates == original.templates
        }
    }
    struct LiveReference:Encodable {
        let segmentID:String
        let revision:Int
        enum CodingKeys:String,CodingKey { case segmentID="segment_id",revision }
    }
    private struct LiveReady:Decodable { let state:String }

    private static func liveResource(_ meeting:String) throws -> String {
        guard (1...100).contains(meeting.utf8.count),meeting.utf8.allSatisfy({
            (48...57).contains($0) || (65...90).contains($0) || (97...122).contains($0) || $0 == 45 || $0 == 95
        }) else { throw Failure.invalid }
        return "meetings/\(meeting)/speaker-live-match"
    }

    private func livePhase(_ phase:String,meeting:String,body:[String:Any]) async throws -> LiveClaim {
        let data=try JSONSerialization.data(withJSONObject:body)
        let reply:LiveClaim=try await request(phase,body:data,resource:Self.liveResource(meeting))
        _=try Self.opaqueID(reply.taskID)
        guard reply.lease.utf8.count == 43, reply.lease.utf8.allSatisfy({
            (48...57).contains($0) || (65...90).contains($0) || (97...122).contains($0) || $0 == 45 || $0 == 95
        }),reply.source == "microphone",reply.lastFrame > reply.firstFrame,reply.lastFrame - reply.firstFrame == 64_000,
              reply.firstFrame % 16 == 0,reply.ttlSeconds.isFinite,reply.ttlSeconds > 0,reply.ttlSeconds <= 60,
              reply.authorizationExpiresAt.isFinite,reply.authorizationExpiresAt > Date().timeIntervalSince1970,
              reply.attributionVersion > 0,reply.useVersion > 0,reply.libraryVersion.utf8.count == 64,
              reply.libraryVersion.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }),
              reply.templates.count <= 40,Set(reply.templates.map(\.sampleID)).count == reply.templates.count else { throw Failure.invalid }
        return reply
    }
    func claimLive(meeting:String,epoch:String,stream:String,first:UInt64,authorization:UInt64) async throws -> LiveClaim {
        let reply=try await livePhase("claim",meeting:meeting,body:[
            "capture_epoch":epoch,"stream_id":stream,"source":"microphone","authorization_version":authorization,
            "first_frame":first,"frame_count":64_000,"sample_rate":16_000])
        guard reply.firstFrame == first,reply.epoch == epoch,reply.streamID == stream,
              reply.attributionVersion == authorization else { throw Failure.inactive }
        return reply
    }
    func currentLive(meeting:String,loan:LiveClaim) async throws -> LiveClaim {
        let reply=try await livePhase("current",meeting:meeting,body:["task_id":loan.taskID,"lease":loan.lease])
        guard reply.pins(loan) else { throw Failure.inactive }
        return reply
    }
    func completeLive(meeting:String,loan:LiveClaim,profile:String?,reference:LiveReference?) async throws -> String {
        if let profile { _=try Self.opaqueID(profile); guard reference != nil else { throw Failure.invalid } }
        let body:[String:Any] = ["task_id":loan.taskID,"lease":loan.lease,"state":profile == nil ? "unknown" : "suggested",
            "profile_id":profile as Any? ?? NSNull(),
            "reference":reference.map { ["segment_id":$0.segmentID,"revision":$0.revision] } as Any? ?? NSNull(),
            "first_frame":loan.firstFrame,"last_frame":loan.lastFrame]
        let result:LiveReady=try await request("complete",body:JSONSerialization.data(withJSONObject:body),
                                               resource:Self.liveResource(meeting))
        guard ["unknown","suggested"].contains(result.state) else { throw Failure.inactive }
        return result.state
    }
}
#endif
#endif
