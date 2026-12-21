import AVFoundation
import Foundation

/// An explicit, one-track native grant, never a transcription/cloud speech lease.
struct SpeakerTrackGrant: Equatable {
    let id: UUID
    let meetingID: String
    let captureEpoch: String
    let source: AudioSourceKind
    let authorizationVersion: UInt64
    let sampleRate: Double
    let allowedFrames: Range<UInt64>
    let expires: ContinuousClock.Instant
}

/// Only immutable, bounded copies are offered to the optional side path. Nothing
/// here is Codable: this is not AudioEvent v1 or a WebKit/diagnostic payload.
struct SpeakerPCMWindow {
    let grantID: UUID
    let sequence: UInt64
    let frames: Range<UInt64>
    let channels: [Data]
    let suspectedBleed: Bool
    fileprivate let capturedAt: ContinuousClock.Instant
}

@MainActor
final class SpeakerAudioFeed {
    private(set) var grant: SpeakerTrackGrant?
    private(set) var droppedWindows: UInt64 = 0
    private(set) var lastGap: Range<UInt64>?
    private var missing: [Range<UInt64>] = []
    private var needsAuthorizedRescan = false
    private var expiryTask: Task<Void, Never>?
    private var nextSequence: UInt64 = 0
    private var endOfLastOffer: UInt64
    private var queue: [SpeakerPCMWindow] = []
    private let capacity: Int
    private let clock: () -> ContinuousClock.Instant

    // Only the isolated fixture currently supplies a grant. Production has no
    // enabled acoustic adapter until the model, privacy and evidence gates pass.
    init?(grant: SpeakerTrackGrant, capacity: Int = 8,
          clock: @escaping () -> ContinuousClock.Instant = { .now }) {
        guard (1...8).contains(capacity), grant.source != .file,
              !grant.meetingID.isEmpty, !grant.captureEpoch.isEmpty,
              grant.authorizationVersion > 0, !grant.allowedFrames.isEmpty,
              grant.sampleRate.isFinite, (8_000...192_000).contains(grant.sampleRate),
              grant.expires > clock() else { return nil }
        self.grant = grant
        self.capacity = capacity
        self.clock = clock
        self.endOfLastOffer = grant.allowedFrames.lowerBound
        self.expiryTask = Task { [weak self] in
            do { try await Task.sleep(until: grant.expires, clock: .continuous) } catch { return }
            self?.invalidate()
        }
    }

    deinit { expiryTask?.cancel() }

    private func recordGap(_ range: Range<UInt64>) {
        guard !range.isEmpty else { return }
        droppedWindows += 1
        lastGap = range
        // Keep bounded exact holes. If the ledger cannot represent another
        // disjoint gap, ask for a rescan within this grant, never across consent.
        guard !needsAuthorizedRescan else { return }
        var union = range
        missing.removeAll {
            guard $0.lowerBound <= union.upperBound, union.lowerBound <= $0.upperBound else { return false }
            union = min($0.lowerBound, union.lowerBound)..<max($0.upperBound, union.upperBound)
            return true
        }
        if missing.count < 16 {
            missing.append(union)
            missing.sort { $0.lowerBound < $1.lowerBound }
        } else {
            missing.removeAll()
            needsAuthorizedRescan = true
        }
    }

    func invalidate() {
        expiryTask?.cancel()
        expiryTask = nil
        grant = nil
        queue.removeAll(keepingCapacity: false)
        missing.removeAll(keepingCapacity: false)
        lastGap = nil
        needsAuthorizedRescan = false
    }

    func gaps(for expected: SpeakerTrackGrant) -> (intervals: [Range<UInt64>], rescanAuthorizedRange: Bool)? {
        guard let current = activeGrant(), current == expected else { return nil }
        return (missing, needsAuthorizedRescan)
    }

    private func activeGrant() -> SpeakerTrackGrant? {
        if let granted = grant, granted.expires <= clock() { invalidate() }
        return grant
    }

    func offer(_ buffer: AVAudioPCMBuffer, meetingID: String, epoch: String,
               source: AudioSourceKind, startFrame: UInt64, suspectedBleed: Bool) {
        guard let g = activeGrant(), g.meetingID == meetingID, g.captureEpoch == epoch,
              g.source == source else { return }
        guard g.sampleRate == buffer.format.sampleRate else { invalidate(); return }
        let count = UInt64(buffer.frameLength)
        guard count > 0, startFrame <= UInt64.max - count else { return }
        let range = startFrame..<(startFrame + count)
        // Crossing consent boundaries is never clipped or inferred. An invalid
        // rate or a stale capture epoch cannot donate samples to a newer grant.
        guard g.allowedFrames.lowerBound <= range.lowerBound,
              range.upperBound <= g.allowedFrames.upperBound,
              startFrame >= endOfLastOffer else { return }
        if endOfLastOffer < startFrame { recordGap(endOfLastOffer..<startFrame) }
        endOfLastOffer = range.upperBound
        nextSequence += 1
        guard count <= 8192, buffer.format.channelCount > 0, buffer.format.channelCount <= 2,
              buffer.format.commonFormat == .pcmFormatFloat32,
              !buffer.format.isInterleaved, let floats = buffer.floatChannelData else {
            recordGap(range)
            return
        }
        if queue.count == capacity { recordGap(queue.removeFirst().frames) }
        let byteCount = Int(count) * MemoryLayout<Float>.size
        let copy = (0..<Int(buffer.format.channelCount)).map { Data(bytes: floats[$0], count: byteCount) }
        queue.append(.init(grantID: g.id, sequence: nextSequence, frames: range,
                           channels: copy, suspectedBleed: suspectedBleed, capturedAt: clock()))
    }

    /// Receiver polls on its own schedule; capture never schedules one async job
    /// per frame and never waits for IPC, disk, model loading, or a consumer.
    func next(for expected: SpeakerTrackGrant) -> SpeakerPCMWindow? {
        guard let g = activeGrant(), g == expected else { return nil }
        let now = clock()
        while !queue.isEmpty {
            let window = queue.removeFirst()
            if now - window.capturedAt <= .seconds(1) { return window }
            recordGap(window.frames)
        }
        return nil
    }
}
