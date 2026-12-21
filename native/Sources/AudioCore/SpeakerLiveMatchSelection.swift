#if VERA_SPEAKER_QA && VERA_SPEAKER_MATCH_QA
import Foundation

/// Native-only preflight for a *different* purpose from archive reprocessing
/// or within-meeting clustering. A future host must authenticate the current
/// live permit AND acquire independently eligible, same-clock gallery/encoder.
struct SpeakerLiveMatchPermit: Equatable {
    let project: UUID
    let owner: UUID
    let streamID: String
    let useVersion: UInt64
    let grant: SpeakerTrackGrant
}

/// Disposable authorized PCM passed only between native components. Do not
/// serialize this or persist an embedding. The producer does no model work.
struct SpeakerLiveMatchInput: Sendable {
    let id: UUID
    let frames: Range<UInt64>
    let samples: [Float]
}

@MainActor
final class SpeakerLiveMatchSelection {
    private let permit: SpeakerLiveMatchPermit
    private let clock: () -> ContinuousClock.Instant
    private let current: () -> SpeakerLiveMatchPermit?
    private let count: Int
    private var nextFrame: UInt64
    private var nextSequence: UInt64?
    private var samples: [Float] = []
    private var pending: UUID?
    private(set) var rejected = false

    init?(permit: SpeakerLiveMatchPermit, current: @escaping () -> SpeakerLiveMatchPermit?,
          clock: @escaping () -> ContinuousClock.Instant = { .now }) {
        let range = permit.grant.allowedFrames
        let frames = range.upperBound - range.lowerBound
        guard permit.grant.source != .file, permit.grant.sampleRate == 16_000,
              (48_000...128_000).contains(frames) || frames == 160_000,
              permit.useVersion > 0, permit.grant.authorizationVersion > 0,
              !permit.streamID.isEmpty, permit.streamID.utf8.count <= 112,
              permit.grant.expires > clock(), permit == current() else { return nil }
        self.permit = permit
        self.current = current
        self.clock = clock
        self.count = Int(frames)
        self.nextFrame = permit.grant.allowedFrames.lowerBound
        self.samples.reserveCapacity(Int(frames))
    }

    /// Poll bounded queue on the native side. Existing capture continues even
    /// if the selected cut drops or is rejected. No inference on MainActor.
    func poll(_ feed: SpeakerAudioFeed) -> SpeakerLiveMatchInput? {
        guard !rejected, pending == nil, verify(feed) else { return nil }
        guard let gaps = feed.gaps(for: permit.grant), !gaps.rescanAuthorizedRange,
              gaps.intervals.isEmpty else { invalidate(); return nil }
        for _ in 0..<8 {
            guard let next = feed.next(for: permit.grant) else { return nil }
            guard verify(feed), !next.suspectedBleed, next.grantID == permit.grant.id,
                  next.frames.lowerBound == nextFrame, !next.frames.isEmpty,
                  next.frames.upperBound <= permit.grant.allowedFrames.upperBound, next.channels.count == 1,
                  samples.count <= count - next.frames.count,
                  next.channels[0].count == next.frames.count * MemoryLayout<Float>.stride,
                  nextSequence == nil || nextSequence == next.sequence, next.sequence < UInt64.max else {
                invalidate()
                return nil
            }
            let frames = next.frames.count
            var floats = [Float](repeating: 0, count: frames)
            _ = floats.withUnsafeMutableBytes { next.channels[0].copyBytes(to: $0) }
            guard floats.allSatisfy({ $0.isFinite && abs($0) <= 1 }) else { invalidate(); return nil }
            samples.append(contentsOf: floats)
            nextFrame = next.frames.upperBound
            nextSequence = next.sequence + 1
            if samples.count == count {
                guard verify(feed), samples.contains(where: { abs($0) >= 0.01 }) else {
                    invalidate()
                    return nil
                }
                let id = UUID()
                pending = id
                let result = SpeakerLiveMatchInput(id: id, frames: permit.grant.allowedFrames, samples: samples)
                samples.removeAll(keepingCapacity: false)
                return result
            }
        }
        return nil
    }

    /// Consume a detached worker's right to publish once. Stopping the real
    /// AudioCore feed, expiry, logout, participant changes or revocation all
    /// fail this final check, even if the worker already finished math.
    func finish(_ id: UUID, at feed: SpeakerAudioFeed) -> Bool {
        guard !rejected, pending == id, verify(feed) else { return false }
        invalidate()
        return true
    }

    func invalidate() {
        samples.removeAll(keepingCapacity: false)
        pending = nil
        rejected = true
    }

    private func verify(_ feed: SpeakerAudioFeed) -> Bool {
        guard feed.grant == permit.grant, permit == current(), clock() < permit.grant.expires else {
            invalidate()
            return false
        }
        return true
    }
}
#endif
