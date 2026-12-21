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
    struct Source: Decodable {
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
        private enum CodingKeys: String, CodingKey {
            case sampleID = "sample_id", profileID = "profile_id", sampleVersion = "sample_version", purpose, lease, source
            case physicalVersion = "physical_version"
        }
    }
    struct Pending: Decodable, Hashable {
        let sampleID: String
        let profileID: String
        let sampleVersion: UInt64
        let purpose: Purpose
        let physicalVersion: UInt64?
        private enum CodingKeys: String, CodingKey {
            case sampleID = "sample_id", profileID = "profile_id", sampleVersion = "sample_version", purpose
            case physicalVersion = "physical_version"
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

    private func request<R:Decodable>(_ path:String, body:Data? = nil) async throws -> R {
        let url = URL(string:"http://127.0.0.1:\(port)/internal/live/v2/speaker-profiles/\(path)")!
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
    func send(_ outcome:Outcome,lease:Lease) async throws -> Receipt {
        let response:Receipt = try await request(Response(sampleVersion:lease.sampleVersion,lease:lease.lease,outcome:outcome),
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
        let prepared = try await send(.prepared,lease:lease)
        guard prepared.state == "prepared" else { throw Failure.invalid }
        try vault.verifyPublishedStage(sampleRef)
        let activated = try await send(.activated,lease:lease)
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
#endif
