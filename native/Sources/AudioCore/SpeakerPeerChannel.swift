import Darwin
import Foundation

/// Dedicated, bounded native channel. Owner calls this on the side-path serial
/// executor (never the recording/control queue). No reconnect or implicit
/// authentication on an old peer. A partially written frame cannot be reused.
final class SpeakerPeerChannel {
    enum Failure: Error { case wrongPeer, stale, invalidFrame, unavailable }
    enum Sent { case written, dropped }
    private var fd: Int32
    private let grant: UUID
    private var input = Data()
    private var sent: UInt64 = 0
    private var received: UInt64 = 0
    private static let header = 16 + 8 + 4
    static let maxPayload = 65_536

    /// Consumes ownedFD, including on failure. expectedPID must come from the
    /// host's live child Process or the parent's private control pipe, never a
    /// PID claimed by the connecting peer.
    init(ownedFD: Int32, expectedPID: pid_t, grant: UUID) throws {
        fd = ownedFD
        self.grant = grant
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
    }

    deinit { invalidate() }
    func invalidate() {
        if fd >= 0 { shutdown(fd, SHUT_RDWR); close(fd); fd = -1 }
        input.removeAll(keepingCapacity: false)
    }

    private func validate(_ expected: UUID) throws {
        guard fd >= 0, expected == grant else { throw Failure.stale }
    }

    func send(_ data: Data, sequence: UInt64, for expected: UUID) throws -> Sent {
        try validate(expected)
        guard !data.isEmpty, data.count <= Self.maxPayload, sequence > sent else {
            throw Failure.invalidFrame
        }
        var token = grant.uuid
        var seq = sequence.bigEndian
        var size = UInt32(data.count).bigEndian
        var frame = Swift.withUnsafeBytes(of: &token) { Data($0) }
        Swift.withUnsafeBytes(of: &seq) { frame.append(contentsOf: $0) }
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
    func receive(for expected: UUID) throws -> (UInt64, Data)? {
        try validate(expected)
        if input.count < Self.header {
            try readAvailable(limit: Self.header - input.count)
            if input.count < Self.header { return nil }
        }
        let (matches, seq, size) = input.withUnsafeBytes { raw -> (Bool, UInt64, Int) in
            let receivedID = UUID(uuid: raw.loadUnaligned(as: uuid_t.self))
            return (receivedID == grant,
                    raw.loadUnaligned(fromByteOffset: 16, as: UInt64.self).bigEndian,
                    Int(raw.loadUnaligned(fromByteOffset: 24, as: UInt32.self).bigEndian))
        }
        guard matches, seq > received, (1...Self.maxPayload).contains(size) else {
            invalidate(); throw Failure.invalidFrame
        }
        let needed = Self.header + size - input.count
        if needed > 0 { try readAvailable(limit: needed) }
        guard input.count == Self.header + size else { return nil }
        let payload = Data(input.dropFirst(Self.header))
        input.removeAll(keepingCapacity: true)
        received = seq
        return (seq, payload)
    }

    private func readAvailable(limit: Int) throws {
        var bytes = [UInt8](repeating: 0, count: limit)
        let n = recv(fd, &bytes, limit, 0)
        if n < 0, errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR { return }
        guard n > 0 else { invalidate(); throw Failure.unavailable }
        input.append(contentsOf: bytes.prefix(n))
    }
}
