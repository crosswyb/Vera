import Darwin
import Foundation

/// A capture's reliable events stay on disk until the desktop receives a
/// durable backend acknowledgement. The directory contains no audio or keys.
public enum CaptureEventOutbox {
    public struct Manifest: Codable, Sendable {
        public let meetingID: String
        public let epoch: String
        public let sources: [AudioSourceKind]

        public init(meetingID: String, epoch: String, sources: [AudioSourceKind]) {
            self.meetingID = meetingID
            self.epoch = epoch
            self.sources = sources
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
