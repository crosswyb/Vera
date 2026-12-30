import Darwin
import Foundation

/// A capture's reliable events stay on disk until the desktop receives a
/// durable backend acknowledgement. The directory contains no audio or keys.
public enum CaptureEventOutbox {
    public struct Manifest: Codable, Sendable {
        public let meetingID: String
        public let epoch: String
        public let sources: [AudioSourceKind]
        public let helperPID: Int32?
        public let ownerPID: Int32?

        public init(meetingID: String, epoch: String, sources: [AudioSourceKind],
                    helperPID: Int32? = nil, ownerPID: Int32? = nil) {
            self.meetingID = meetingID
            self.epoch = epoch
            self.sources = sources
            self.helperPID = helperPID
            self.ownerPID = ownerPID
        }

        public func write(to directory: URL) throws {
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true,
                                                     attributes: [.posixPermissions: 0o700])
            try JSONEncoder().encode(self).write(to: directory.appendingPathComponent("capture.json"), options: .atomic)
        }

        public static func read(from directory: URL) throws -> Self {
            try JSONDecoder().decode(Self.self, from: Data(contentsOf: directory.appendingPathComponent("capture.json")))
        }
    }

    public struct Seal: Codable, Sendable {
        public let saved: Bool
        public let hadAudio: Bool
        // Optional for journals created by older versions. Those journals can
        // still be drained, but cannot attest to an active recording on Quit.
        fileprivate let recordingProof: RecordingProof?

        public static func read(from directory: URL) throws -> Self {
            try JSONDecoder().decode(Self.self, from: Data(contentsOf: directory.appendingPathComponent("seal.json")))
        }

        public func reportsRecordingFailure(for manifest: Manifest) -> Bool {
            guard let proof = recordingProof, proof.meetingID == manifest.meetingID, proof.epoch == manifest.epoch else { return false }
            return proof.failed
        }

        public enum LocalRecordingResult {
            case allSourcesRecorded, availableAudioOnly, noAudio
        }

        /// Classifies locally sealed audio only. The backend still needs to
        /// acknowledge delivery before the meeting can be ended.
        public func replayableRecordings(for manifest: Manifest, in directory: URL) -> LocalRecordingResult? {
            guard saved, let proof = recordingProof, !proof.failed,
                  proof.meetingID == manifest.meetingID, proof.epoch == manifest.epoch else { return nil }
            let sources = Set(manifest.sources)
            guard !sources.isEmpty, sources.count == manifest.sources.count, !sources.contains(.file),
                  Set(proof.tracks.keys) == Set(sources.map(\.rawValue)),
                  directory.resolvingSymlinksInPath().path == directory.path,
                  (try? directory.resourceValues(forKeys: [.isDirectoryKey]).isDirectory) == true else { return nil }
            var hasRecording = false
            var allSourcesRecorded = true
            for source in sources {
                guard let receipt = proof.tracks[source.rawValue],
                      let path = try? CaptureRecording.fileURL(directory: directory, epoch: manifest.epoch, source: source)
                else { return nil }
                switch receipt.state {
                case "missing":
                    // A recorder that cleanly closed with zero frames did not
                    // create a CAF. Absence alone never proves that outcome.
                    guard receipt.frames == 0, receipt.sampleRate == 0,
                          CaptureRecording.isAbsent(at: path) else { return nil }
                    allSourcesRecorded = false
                case "saved", "partial":
                    guard let frames = receipt.frames, let rate = receipt.sampleRate,
                          CaptureRecording.hasReadableFrames(at: path, frames: frames, sampleRate: rate) else { return nil }
                    hasRecording = true
                    if receipt.state == "partial" { allSourcesRecorded = false }
                default:
                    return nil
                }
            }
            // Independent event observation must not contradict the local
            // receipts (e.g. transcript delivered, but both tracks claim empty).
            guard hasRecording == hadAudio else { return nil }
            if !hasRecording { return .noAudio }
            return allSourcesRecorded ? .allSourcesRecorded : .availableAudioOnly
        }
    }

    fileprivate struct TrackReceipt: Codable, Equatable, Sendable {
        let state: String?
        let frames: UInt64?
        let sampleRate: Double?
    }

    fileprivate struct RecordingProof: Codable, Sendable {
        let meetingID: String
        let epoch: String
        let tracks: [String: TrackReceipt]
        let failed: Bool
    }

    public static func reportsRecordingFailure(type: String, state: String?, code: String?) -> Bool {
        (type == "audio.recording" && state == "failed") || (type == "audio.error" && code == "recording_failed")
    }

    private static let eventSuffixBytes: [UInt8] = Array(".event.json".utf8)

    private static func hasEventSuffix(_ dName: UnsafePointer<CChar>, length: Int) -> Bool {
        let suffixLen = eventSuffixBytes.count
        guard length >= suffixLen else { return false }
        let start = length - suffixLen
        for i in 0..<suffixLen {
            if UInt8(bitPattern: dName[start + i]) != eventSuffixBytes[i] {
                return false
            }
        }
        return true
    }

    private static func forEachPendingName(in directory: URL, _ visit: (UnsafePointer<CChar>) -> Void) throws {
        guard let dir = Darwin.opendir(directory.path) else {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }
        defer { Darwin.closedir(dir) }
        while true {
            errno = 0
            guard let entry = Darwin.readdir(dir) else {
                guard errno == 0 else { throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno)) }
                return
            }
            let nameLen = Int(entry.pointee.d_namlen)
            if nameLen >= eventSuffixBytes.count {
                withUnsafePointer(to: entry.pointee.d_name) { ptr in
                    ptr.withMemoryRebound(to: CChar.self, capacity: nameLen + 1) { cStr in
                        if hasEventSuffix(cStr, length: nameLen) { visit(cStr) }
                    }
                }
            }
        }
    }

    public static func pendingCount(in directory: URL) throws -> Int {
        var count = 0
        try forEachPendingName(in: directory) { _ in count += 1 }
        return count
    }

    public static func pending(in directory: URL) throws -> [URL] {
        var names: [String] = []
        try forEachPendingName(in: directory) { names.append(String(cString: $0)) }
        names.sort()
        return names.map { directory.appendingPathComponent($0, isDirectory: false) }
    }

    private static func writeAtomically(_ data: Data, named filename: String, in directory: URL,
                                        replacing: Bool = false) throws {
        let dirFD = Darwin.open(directory.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard dirFD >= 0 else {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }
        defer { Darwin.close(dirFD) }
        let tmpName = ".\(UUID().uuidString).tmp"
        let fd = Darwin.openat(dirFD, tmpName, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else {
            throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
        }
        var closed = false
        do {
            try data.withUnsafeBytes { raw in
                guard let base = raw.baseAddress else { return }
                var offset = 0
                while offset < raw.count {
                    let written = Darwin.write(fd, base.advanced(by: offset), raw.count - offset)
                    if written < 0 {
                        if errno == EINTR { continue }
                        throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
                    }
                    guard written > 0 else { throw NSError(domain: NSPOSIXErrorDomain, code: Int(EIO)) }
                    offset += written
                }
            }
            if Darwin.close(fd) != 0 {
                closed = true
                throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
            }
            closed = true
            let flags = replacing ? 0 : UInt32(RENAME_EXCL)
            if Darwin.renameatx_np(dirFD, tmpName, dirFD, filename, flags) != 0 {
                throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
            }
        } catch {
            if !closed { _ = Darwin.close(fd) }
            _ = Darwin.unlinkat(dirFD, tmpName, 0)
            throw error
        }
    }

    public static func replaceable(_ type: String) -> Bool {
        type == "transcript.interim" || type == "audio.level"
    }

    public static let defaultMaxBatchEvents = 64
    public static let defaultMaxBatchBytes = 512 * 1024

    public struct QueuedRecord: Sendable {
        public let url: URL
        public let meetingID: String
        public let data: Data

        public init(url: URL, meetingID: String, data: Data) {
            self.url = url
            self.meetingID = meetingID
            self.data = data
        }
    }

    public struct PlannedBatch: Sendable {
        public let meetingID: String
        public let records: [QueuedRecord]
    }

    public struct BatchItemResult: Sendable, Equatable {
        public let canonicalSegmentID: String?
        public let currentRevision: Int?
        public let acousticRevision: Int?
        public let audioStartMS: Int?
        public let audioEndMS: Int?
        public let needsAcousticClassification: Bool
        public let seq: Int?
    }

    public struct BatchResponse: Sendable, Equatable {
        public let acceptedCount: Int
        public let failedIndex: Int?
        public let errorStatus: Int?
        public let items: [BatchItemResult]
        public let lastSeq: Int?
    }

    /// Groups consecutive outbox records belonging to the same meeting up to `maxEvents` and `maxBytes`
    /// while preserving strict FIFO order across all records and meeting transitions.
    public static func planBatches(
        _ records: [QueuedRecord],
        maxEvents: Int = defaultMaxBatchEvents,
        maxBytes: Int = defaultMaxBatchBytes
    ) -> [PlannedBatch] {
        guard !records.isEmpty else { return [] }
        let limitEvents = max(1, maxEvents)
        let limitBytes = max(1024, maxBytes)
        var batches: [PlannedBatch] = []
        var currentMeeting = records[0].meetingID
        var currentRecords: [QueuedRecord] = []
        var currentBytes = 13 // Empty JSON envelope, before the first event.

        for record in records {
            let addedBytes = record.data.count + (currentRecords.isEmpty ? 0 : 1)
            let sameMeeting = record.meetingID == currentMeeting
            let fitsCount = currentRecords.count < limitEvents
            let fitsBytes = currentRecords.isEmpty || (currentBytes + addedBytes <= limitBytes)
            if !currentRecords.isEmpty && (!sameMeeting || !fitsCount || !fitsBytes) {
                batches.append(PlannedBatch(meetingID: currentMeeting, records: currentRecords))
                currentMeeting = record.meetingID
                currentRecords = []
                currentBytes = 13
            }
            if currentRecords.isEmpty {
                currentMeeting = record.meetingID
                currentBytes = 13 + record.data.count
            } else {
                currentBytes += 1 + record.data.count
            }
            currentRecords.append(record)
        }
        if !currentRecords.isEmpty {
            batches.append(PlannedBatch(meetingID: currentMeeting, records: currentRecords))
        }
        return batches
    }

    /// Validates that each raw JSON blob looks like a JSON object and joins them into
    /// `{"events":[...]}` without redundant decode/re-encode overhead.
    public static func encodeBatchBody(_ payloads: [Data]) -> Data? {
        guard !payloads.isEmpty else { return nil }
        var totalBytes = 12 // `{"events":[` (11) + `]}` (2) - 1
        for payload in payloads {
            guard let first = payload.first(where: { !($0 == 0x20 || $0 == 0x09 || $0 == 0x0A || $0 == 0x0D) }),
                  let last = payload.last(where: { !($0 == 0x20 || $0 == 0x09 || $0 == 0x0A || $0 == 0x0D) }),
                  first == 0x7B, last == 0x7D else {
                return nil
            }
            totalBytes += payload.count + 1
        }
        var out = Data(capacity: totalBytes)
        out.append(contentsOf: #"{"events":["#.utf8)
        for (idx, payload) in payloads.enumerated() {
            if idx > 0 { out.append(0x2C) } // ','
            out.append(payload)
        }
        out.append(contentsOf: "]}".utf8)
        return out
    }

    /// Returns true when a batch HTTP 400 error body carries an item-level `failed_index`
    /// (meaning the batch JSON envelope parsed cleanly and item 0 failed schema/domain validation).
    /// Envelope-level 400 responses (missing `failed_index`, e.g. from a corrupt JSON record
    /// poisoning the joined batch array) return false so the caller can fall back to single-record
    /// drain for that batch without latching endpoint incompatibility.
    public static func hasItemLevelBatchFailure(_ data: Data?) -> Bool {
        guard let data,
              let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return false
        }
        return root["failed_index"] is Int
    }

    private struct BatchReceipt: Decodable {
        let accepted_count: Int
        let failed_index: Int?
        let error_status: Int?
        let last_seq: Int?
        let results: [Item]

        struct Item: Decodable {
            let meeting_id: String?
            let source_event_id: String?
            let type: String?
            let accepted: Bool?
            let seq: Int?
            let canonical_segment_id: String?
            let current_revision: Int?
            let acoustic_revision: Int?
            let audio_start_ms: Int?
            let audio_end_ms: Int?
            let needs_acoustic_classification: Bool?
        }
    }

    /// Validate the complete accepted prefix before deleting any outbox record.
    public static func parseBatchResponse(
        _ data: Data, expectedMaxCount: Int, records: [QueuedRecord]? = nil
    ) -> BatchResponse? {
        let decoder = JSONDecoder()
        guard let receipt = try? decoder.decode(BatchReceipt.self, from: data),
              receipt.accepted_count >= 0, receipt.accepted_count <= expectedMaxCount,
              receipt.results.count == receipt.accepted_count,
              records == nil || records?.count == expectedMaxCount else { return nil }
        if receipt.accepted_count < expectedMaxCount {
            guard receipt.failed_index == receipt.accepted_count,
                  let status = receipt.error_status, (400...599).contains(status) else { return nil }
        } else if receipt.failed_index != nil || receipt.error_status != nil {
            return nil
        }

        var items: [BatchItemResult] = []
        items.reserveCapacity(receipt.accepted_count)
        for (index, row) in receipt.results.enumerated() {
            guard row.accepted != false,
                  (row.seq ?? 0) > 0 || (row.accepted == true && row.type?.isEmpty == false) else { return nil }
            if let records {
                let queued = records[index]
                guard let event = try? decoder.decode(AudioEvent.self, from: queued.data),
                      queued.meetingID == event.meetingID, row.meeting_id == event.meetingID,
                      row.type == event.type,
                      row.source_event_id == "audio:\(event.captureEpoch):\(event.streamID):\(event.seq)" else { return nil }
                if let canonicalID = row.canonical_segment_id {
                    guard let sid = event.segmentID,
                          canonicalID == "\(event.captureEpoch):\(event.streamID):\(sid)" else { return nil }
                }
            }
            if row.needs_acoustic_classification == true {
                guard row.canonical_segment_id?.isEmpty == false,
                      (row.current_revision ?? 0) > 0, (row.acoustic_revision ?? 0) > 0,
                      let start = row.audio_start_ms, let end = row.audio_end_ms,
                      start >= 0, end > start else { return nil }
            }
            items.append(BatchItemResult(
                canonicalSegmentID: row.canonical_segment_id,
                currentRevision: row.current_revision,
                acousticRevision: row.acoustic_revision,
                audioStartMS: row.audio_start_ms,
                audioEndMS: row.audio_end_ms,
                needsAcousticClassification: row.needs_acoustic_classification == true,
                seq: row.seq
            ))
        }
        if let last = receipt.last_seq, items.last(where: { $0.seq != nil })?.seq != last { return nil }
        return BatchResponse(
            acceptedCount: receipt.accepted_count,
            failedIndex: receipt.failed_index,
            errorStatus: receipt.error_status,
            items: items,
            lastSeq: receipt.last_seq
        )
    }

    public final class Writer: @unchecked Sendable {
        private let directory: URL
        private let manifest: Manifest
        private let queue = DispatchQueue(label: "com.zsjh.audio.outbox", qos: .utility)
        private let lock = NSLock()
        private let eventLimit: Int
        private let queueLimit: Int
        private let onBacklog: @Sendable () -> Void
        private var queuedFinals = 0
        private var queuedControls = 0
        private var nextRecord = 0
        private var dropped: [AudioSourceKind: ClosedRange<Int>] = [:]
        private var backlogReported = false
        private var saved = true
        private var hadAudio = false
        private var recordings: [String: TrackReceipt] = [:]
        private var recordingFailed = false
        private var sealing = false
        // Accessed only on the disk queue. A failed atomic publication can be
        // retried without recording the coalesced gaps a second time.
        private struct DirectoryScanStamp: Equatable {
            let dev: dev_t
            let ino: UInt64
            let size: off_t
            let mtimeSec: Int
            let mtimeNsec: Int
            let ctimeSec: Int
            let ctimeNsec: Int
        }
        private let encoder = JSONEncoder()
        private var cachedPendingCount: Int?
        private var cachedDirStamp: DirectoryScanStamp?
        private var cachedDirScannedAt: ContinuousClock.Instant?
        private var sealedValue: Seal?
        private var sealError: Error?

        public init(directory: URL, manifest: Manifest, eventLimit: Int = 768, queueLimit: Int = 128,
                    onBacklog: @escaping @Sendable () -> Void = {}) {
            self.directory = directory
            self.manifest = manifest
            self.eventLimit = eventLimit
            self.queueLimit = queueLimit
            self.onBacklog = onBacklog
        }

        public func submit(_ event: AudioEvent) {
            // Model availability is reported to the desktop over JSONL.
            guard event.type != "audio.model_status" else { return }
            guard event.meetingID == manifest.meetingID, event.captureEpoch == manifest.epoch else { return }
            lock.lock()
            if (event.framesReceived ?? 0) > 0 || event.type == "transcript.final" { hadAudio = true }
            if sealing || CaptureEventOutbox.replaceable(event.type) { lock.unlock(); return }
            if CaptureEventOutbox.reportsRecordingFailure(type: event.type, state: event.state, code: event.code) {
                recordingFailed = true
            }
            if event.type == "audio.recording", manifest.sources.contains(event.source) {
                // These receipts must survive acknowledgement/removal of the
                // corresponding events while the final stop is still pending.
                let key = event.source.rawValue
                let rate = event.sampleRate.flatMap { $0.isFinite ? $0 : nil }
                let receipt = TrackReceipt(state: event.state, frames: event.framesReceived, sampleRate: rate)
                if let previous = recordings[key], previous != receipt { recordingFailed = true }
                recordings[key] = receipt
            }
            let final = event.type == "transcript.final"
            // Reserve independent space for close/recording/error events even
            // when a recognizer returns a burst of final text.
            if final && queuedFinals >= queueLimit {
                let notify = markDropped(event)
                lock.unlock()
                if notify { onBacklog() }
                return
            }
            if !final && queuedControls >= 128 {
                saved = false
                lock.unlock()
                return
            }
            if final { queuedFinals += 1 } else { queuedControls += 1 }
            queue.async { [self] in
                defer {
                    lock.lock()
                    if final { queuedFinals -= 1 } else { queuedControls -= 1 }
                    lock.unlock()
                }
                do {
                    let limit = eventLimit + (final ? 0 : 128)
                    let currentPending = try resolvePendingCount(limit: limit)
                    if currentPending >= limit {
                        recordDeliveryFailure(event, final: final)
                    } else {
                        try record(event)
                        cachedPendingCount = currentPending + 1
                        cachedDirStamp = nil
                    }
                } catch {
                    cachedPendingCount = nil
                    cachedDirStamp = nil
                    recordDeliveryFailure(event, final: final)
                }
            }
            lock.unlock()
        }

        /// Call after the audio core has closed the sources. Atomic publication
        /// of the seal follows every queued event and any collapsed loss range.
        public func seal() {
            lock.lock()
            let firstSeal = !sealing
            sealing = true
            queue.async { [self] in
                if firstSeal {
                    lock.lock()
                    let losses = dropped
                    var complete = saved
                    let recordedAudio = hadAudio
                    let proof = RecordingProof(meetingID: manifest.meetingID, epoch: manifest.epoch,
                                               tracks: recordings, failed: recordingFailed)
                    lock.unlock()
                    for (source, range) in losses {
                        var gap = AudioEvent(meetingID: manifest.meetingID, captureEpoch: manifest.epoch,
                                             streamID: "outbox-\(source.rawValue)-\(manifest.epoch)",
                                             seq: 1, type: "asr.gap", source: source)
                        gap.code = "delivery_backlog"
                        gap.audioStartMS = range.lowerBound
                        gap.audioEndMS = range.upperBound
                        do { try record(gap) } catch { complete = false }
                    }
                    sealedValue = Seal(saved: complete, hadAudio: recordedAudio, recordingProof: proof)
                }
                do {
                    let data = try encoder.encode(sealedValue)
                    try CaptureEventOutbox.writeAtomically(data, named: "seal.json", in: directory, replacing: true)
                    sealError = nil
                } catch {
                    sealError = error
                }
            }
            lock.unlock()
        }

        public func flush() async throws {
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
                queue.async { [self] in
                    if let sealError { continuation.resume(throwing: sealError) }
                    else { continuation.resume() }
                }
            }
        }

        /// Called under lock. Coalesce loss intervals by source so a slow or
        /// disconnected backend cannot cause growing memory or disk usage.
        private func markDropped(_ event: AudioEvent) -> Bool {
            if let start = event.audioStartMS, let end = event.audioEndMS, start <= end {
                let old = dropped[event.source]
                dropped[event.source] = min(old?.lowerBound ?? start, start)...max(old?.upperBound ?? end, end)
            } else {
                saved = false
            }
            guard !backlogReported else { return false }
            backlogReported = true
            return true
        }

        private func recordDeliveryFailure(_ event: AudioEvent, final: Bool) {
            lock.lock()
            let notify = final && markDropped(event)
            if !final { saved = false }
            lock.unlock()
            if notify { onBacklog() }
        }

        private func currentDirectoryStamp() throws -> DirectoryScanStamp {
            var st = stat()
            guard stat(directory.path, &st) == 0 else {
                throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
            }
            return DirectoryScanStamp(
                dev: st.st_dev,
                ino: st.st_ino,
                size: st.st_size,
                mtimeSec: st.st_mtimespec.tv_sec,
                mtimeNsec: st.st_mtimespec.tv_nsec,
                ctimeSec: st.st_ctimespec.tv_sec,
                ctimeNsec: st.st_ctimespec.tv_nsec
            )
        }

        private func resolvePendingCount(limit: Int) throws -> Int {
            // `cachedPendingCount` is an upper bound while this writer is the sole producer:
            // draining removes files externally, so `< limit` holds without rescanning disk.
            if let cached = cachedPendingCount, cached < limit {
                return cached
            }
            let stamp = try currentDirectoryStamp()
            if let cached = cachedPendingCount, cached >= limit,
               let lastStamp = cachedDirStamp, lastStamp == stamp,
               let scannedAt = cachedDirScannedAt,
               scannedAt.duration(to: .now) < .milliseconds(100) {
                return cached
            }
            let scanned = try CaptureEventOutbox.pendingCount(in: directory)
            cachedPendingCount = scanned
            cachedDirStamp = stamp
            cachedDirScannedAt = .now
            return scanned
        }

        private func record(_ event: AudioEvent) throws {
            // An interrupted capture can have holes after partial acknowledgements.
            // Append after its highest surviving sequence, never at count + 1.
            if nextRecord == 0 && cachedPendingCount != 0 {
                var highest = 0
                try CaptureEventOutbox.forEachPendingName(in: directory) { name in
                    let prefix = String(cString: name).dropLast(CaptureEventOutbox.eventSuffixBytes.count)
                    if prefix.count == 12, let number = Int(prefix) { highest = max(highest, number) }
                }
                nextRecord = highest
            }
            guard nextRecord < 999_999_999_999 else { throw NSError(domain: NSPOSIXErrorDomain, code: Int(EOVERFLOW)) }
            nextRecord += 1
            let name = String(format: "%012lld.event.json", Int64(nextRecord))
            let data = try encoder.encode(event)
            try CaptureEventOutbox.writeAtomically(data, named: name, in: directory)
        }
    }
}
