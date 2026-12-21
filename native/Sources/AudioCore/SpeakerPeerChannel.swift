import Darwin
import Foundation

/// Issued only by the trusted host after matching independent consent. No
/// ambient meeting or transcription lease is sufficient for this connection.
public struct SpeakerChannelScope: Equatable {
    public enum Purpose: String { case liveDiarization, authorizedReprocess, approvedEnrollment }
    public let grant: UUID
    public let project: UUID
    public let meeting: UUID
    public let epoch: UUID
    public let track: String
    public let purpose: Purpose
    public let authorizationVersion: UInt64
    public let allowedFrames: Range<UInt64>
    public let deadline: ContinuousClock.Instant
    public init(grant:UUID, project:UUID, meeting:UUID, epoch:UUID, track:String,
                purpose:Purpose, authorizationVersion:UInt64,
                allowedFrames:Range<UInt64>, deadline:ContinuousClock.Instant) {
        self.grant = grant; self.project = project; self.meeting = meeting; self.epoch = epoch
        self.track = track; self.purpose = purpose; self.authorizationVersion = authorizationVersion
        self.allowedFrames = allowedFrames; self.deadline = deadline
    }
}

/// Dedicated, bounded native channel. Owner calls this on the side-path serial
/// executor (never the recording/control queue). No reconnect or implicit
/// authentication on an old peer. A partially written frame cannot be reused.
public final class SpeakerPeerChannel {
    public enum Failure: Error { case wrongPeer, stale, invalidFrame, unavailable }
    public enum Sent { case written, dropped }
    private var fd: Int32
    public struct Receipt {
        fileprivate let channel: UUID
        public let sequence: UInt64
        public let frames: Range<UInt64>
        /// Missing or displaced frames since the last applied receipt.
        public let uncoveredSequences: Range<UInt64>?
    }
    private var pending: (receipt: Receipt, bytes: Data)?
    private let scope: SpeakerChannelScope
    private let lifecycle: () -> SpeakerChannelScope?
    private let channelID = UUID()
    private let lock = NSRecursiveLock()
    private var expiry: DispatchWorkItem?
    private var committed: UInt64 = 0
    private var input = Data()
    private var sent: UInt64 = 0
    private var received: UInt64 = 0
    private static let header = 16 + 8 + 8 + 8 + 4
    static let maxPayload = 65_536

    /// Consumes ownedFD, including on failure. expectedPID must come from the
    /// host's live child Process or the parent's private control pipe, never a
    /// PID claimed by the connecting peer.
    public init(ownedFD: Int32, expectedPID: pid_t, scope: SpeakerChannelScope,
         current: @escaping () -> SpeakerChannelScope?) throws {
        fd = ownedFD
        self.scope = scope
        self.lifecycle = current
        guard scope.authorizationVersion > 0, !scope.allowedFrames.isEmpty, ["system", "microphone", "archived"].contains(scope.track),
              (scope.track != "archived" || scope.purpose != .liveDiarization),
              scope.deadline > .now, current() == scope else {
            invalidate()
            throw Failure.stale
        }
        var family = sockaddr_storage()
        var addrLength = socklen_t(MemoryLayout.size(ofValue: family))
        let peerResult = withUnsafeMutablePointer(to: &family) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { getpeername(ownedFD, $0, &addrLength) }
        }
        var uid: uid_t = 0
        var gid: gid_t = 0
        var pid: pid_t = 0
        var length = socklen_t(MemoryLayout.size(ofValue: pid))
        var noSignal: Int32 = 1
        let oldFlags = fcntl(ownedFD, F_GETFL)
        guard peerResult == 0, family.ss_family == AF_UNIX,
              expectedPID > 0, getpeereid(ownedFD, &uid, &gid) == 0, uid == geteuid(),
              getsockopt(ownedFD, SOL_LOCAL, LOCAL_PEERPID, &pid, &length) == 0, pid == expectedPID,
              oldFlags >= 0, fcntl(ownedFD, F_SETFL, oldFlags | O_NONBLOCK) == 0,
              fcntl(ownedFD, F_SETFD, FD_CLOEXEC) == 0,
              setsockopt(ownedFD, SOL_SOCKET, SO_NOSIGPIPE, &noSignal,
                         socklen_t(MemoryLayout.size(ofValue: noSignal))) == 0 else {
            invalidate()
            throw Failure.wrongPeer
        }
        let remaining = ContinuousClock.now.duration(to:scope.deadline).components
        // Grants are naturally short-lived. Overflow or a stale grant closes
        // immediately rather than scheduling a wrapped expiry in the future.
        guard remaining.seconds >= 0, remaining.seconds <= 86_400 else {
            invalidate()
            throw Failure.stale
        }
        let ns = Int(remaining.seconds) * 1_000_000_000 + Int(remaining.attoseconds / 1_000_000_000)
        let expiration = DispatchWorkItem { [weak self] in self?.invalidate() }
        self.expiry = expiration
        DispatchQueue.global(qos:.utility).asyncAfter(deadline:.now() + .nanoseconds(ns), execute:expiration)
    }

    deinit { invalidate() }
    /// The host actively calls this on stop/withdrawal/session switch before
    /// a new worker starts. Buffered PCM/result bytes are no longer usable.
    public func invalidate() {
        lock.lock()
        defer { lock.unlock() }
        expiry?.cancel()
        expiry = nil
        if fd >= 0 { shutdown(fd, SHUT_RDWR); close(fd); fd = -1 }
        input.removeAll(keepingCapacity: false)
        pending = nil
    }

    private func validate(_ expected: UUID) throws {
        guard fd >= 0, expected == scope.grant else { throw Failure.stale }
        guard scope.deadline > .now, lifecycle() == scope else {
            invalidate()
            throw Failure.stale
        }
    }

    /// Recheck at the instant a native result is applied. Caller must update
    /// the consent ledger and run this short commit under the same host-side
    /// serialization; an asynchronous consumer must not retain the payload.
    public func commit(_ receipt: Receipt, for expected: UUID, apply: (Data) throws -> Void) throws {
        lock.lock()
        defer { lock.unlock() }
        try validate(expected)
        guard receipt.channel == channelID, receipt.sequence > committed,
              let pending, pending.receipt.sequence == receipt.sequence else { throw Failure.stale }
        self.pending = nil
        committed = receipt.sequence
        try apply(pending.bytes)
    }

    public func send(_ data: Data, sequence: UInt64, frames: Range<UInt64>, for expected: UUID) throws -> Sent {
        lock.lock()
        defer { lock.unlock() }
        try validate(expected)
        guard !data.isEmpty, data.count <= Self.maxPayload, sequence > sent,
              !frames.isEmpty, frames.lowerBound >= scope.allowedFrames.lowerBound,
              frames.upperBound <= scope.allowedFrames.upperBound else {
            throw Failure.invalidFrame
        }
        var token = scope.grant.uuid
        var seq = sequence.bigEndian
        var start = frames.lowerBound.bigEndian
        var end = frames.upperBound.bigEndian
        var size = UInt32(data.count).bigEndian
        var frame = Swift.withUnsafeBytes(of: &token) { Data($0) }
        Swift.withUnsafeBytes(of: &seq) { frame.append(contentsOf: $0) }
        Swift.withUnsafeBytes(of: &start) { frame.append(contentsOf: $0) }
        Swift.withUnsafeBytes(of: &end) { frame.append(contentsOf: $0) }
        Swift.withUnsafeBytes(of: &size) { frame.append(contentsOf: $0) }
        frame.append(data)
        let result = frame.withUnsafeBytes { Darwin.send(fd, $0.baseAddress, $0.count, 0) }
        sent = sequence // don't retry an old window after backpressure
        if result < 0, errno == EAGAIN || errno == EWOULDBLOCK { return .dropped }
        guard result == frame.count else { invalidate(); throw Failure.unavailable }
        return .written
    }

    /// Read at most one complete frame per poll. All buffering is bounded and
    /// all frames are tied to a single authorization generation on both ends.
    public func receive(for expected: UUID) throws -> Receipt? {
        lock.lock()
        defer { lock.unlock() }
        try validate(expected)
        if input.count < Self.header {
            try readAvailable(limit: Self.header - input.count)
            if input.count < Self.header { return nil }
        }
        let (matches, seq, start, end, size) = input.withUnsafeBytes { raw -> (Bool, UInt64, UInt64, UInt64, Int) in
            let receivedID = UUID(uuid: raw.loadUnaligned(as: uuid_t.self))
            return (receivedID == scope.grant,
                    raw.loadUnaligned(fromByteOffset: 16, as: UInt64.self).bigEndian,
                    raw.loadUnaligned(fromByteOffset: 24, as: UInt64.self).bigEndian,
                    raw.loadUnaligned(fromByteOffset: 32, as: UInt64.self).bigEndian,
                    Int(raw.loadUnaligned(fromByteOffset: 40, as: UInt32.self).bigEndian))
        }
        guard matches, seq > received, (1...Self.maxPayload).contains(size),
              start < end, start >= scope.allowedFrames.lowerBound,
              end <= scope.allowedFrames.upperBound else {
            invalidate(); throw Failure.invalidFrame
        }
        let needed = Self.header + size - input.count
        if needed > 0 { try readAvailable(limit: needed) }
        guard input.count == Self.header + size else { return nil }
        let payload = Data(input.dropFirst(Self.header))
        input.removeAll(keepingCapacity: true)
        try validate(expected)
        received = seq
        let gap = seq - committed > 1 ? (committed + 1)..<seq : nil
        let receipt = Receipt(channel:channelID, sequence:seq, frames:start..<end, uncoveredSequences:gap)
        pending = (receipt, payload)
        return receipt
    }

    private func readAvailable(limit: Int) throws {
        var bytes = [UInt8](repeating: 0, count: limit)
        let n = recv(fd, &bytes, limit, 0)
        if n < 0, errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR { return }
        guard n > 0 else { invalidate(); throw Failure.unavailable }
        input.append(contentsOf: bytes.prefix(n))
    }
}
