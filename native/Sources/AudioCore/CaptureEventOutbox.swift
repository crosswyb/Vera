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

    public static func pending(in directory: URL) throws -> [URL] {
        try FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil)
            .filter { $0.lastPathComponent.hasSuffix(".event.json") }
            .sorted { $0.lastPathComponent < $1.lastPathComponent }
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
                    if (try CaptureEventOutbox.pending(in: directory)).count >= limit {
                        recordDeliveryFailure(event, final: final)
                    } else {
                        try record(event)
                    }
                } catch {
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
                    try JSONEncoder().encode(sealedValue).write(to: directory.appendingPathComponent("seal.json"), options: .atomic)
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

        private func record(_ event: AudioEvent) throws {
            nextRecord += 1
            let name = String(format: "%012d.event.json", nextRecord)
            try JSONEncoder().encode(event).write(to: directory.appendingPathComponent(name), options: .atomic)
        }
    }
}
