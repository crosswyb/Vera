#if VERA_SPEAKER_WORKER_LAB
import Darwin
import Foundation

public struct SpeakerWorkerLabControl: Codable {
    public let hostPID: Int32
    public let sourcePID: Int32
    public let captureSocket: String
    public let resultSocket: String
    public let modelPath: String
    public let grant: UUID
    public let project: UUID
    public let meeting: UUID
    public let epoch: UUID
    public let purpose: String
    public let authorizationVersion: UInt64
    public let firstFrame: UInt64
    public let lastFrame: UInt64
    public let untilUptimeNS: UInt64

    public init(hostPID:Int32, sourcePID:Int32, captureSocket:String, resultSocket:String, modelPath:String,
                grant:UUID, project:UUID, meeting:UUID, epoch:UUID, purpose:String,
                authorizationVersion:UInt64, firstFrame:UInt64, lastFrame:UInt64, untilUptimeNS:UInt64) {
        self.hostPID = hostPID; self.sourcePID = sourcePID; self.captureSocket = captureSocket; self.resultSocket = resultSocket
        self.modelPath = modelPath
        self.grant = grant; self.project = project; self.meeting = meeting; self.epoch = epoch
        self.purpose = purpose; self.authorizationVersion = authorizationVersion
        self.firstFrame = firstFrame; self.lastFrame = lastFrame; self.untilUptimeNS = untilUptimeNS
    }

    public func scope() throws -> SpeakerChannelScope {
        let now = DispatchTime.now().uptimeNanoseconds
        guard hostPID > 0, sourcePID > 0, untilUptimeNS > now, untilUptimeNS - now <= 60_000_000_000,
              firstFrame < lastFrame, firstFrame.isMultiple(of:800), lastFrame.isMultiple(of:800),
              lastFrame - firstFrame <= 480_000,
              let purpose = SpeakerChannelScope.Purpose(rawValue:purpose),
              purpose != .approvedEnrollment, authorizationVersion > 0 else {
            throw SpeakerPeerChannel.Failure.stale
        }
        return .init(grant:grant,project:project,meeting:meeting,epoch:epoch,
                     track:purpose == .liveDiarization ? "system" : "archived",purpose:purpose,
                     authorizationVersion:authorizationVersion,allowedFrames:firstFrame..<lastFrame,
                     deadline:.now + .nanoseconds(Int64(untilUptimeNS-now)))
    }
}

/// QA-only AF_UNIX adapter. Parent and worker must agree on a private socket
/// root before receiving a descriptor. SpeakerPeerChannel subsequently
/// verifies actual kernel peer UID/PID and live scoped capability.
public enum SpeakerWorkerLabSocket {
    static func address<T>(_ path: String,_ f: (UnsafePointer<sockaddr>,socklen_t) throws -> T) throws -> T {
        var a = sockaddr_un()
        let count = MemoryLayout.size(ofValue:a)
        let bytes = Array(path.utf8CString)
        guard bytes.count <= MemoryLayout.size(ofValue:a.sun_path), !path.utf8.contains(0) else {
            throw SpeakerPeerChannel.Failure.invalidFrame
        }
        a.sun_family = sa_family_t(AF_UNIX)
        a.sun_len = UInt8(count)
        withUnsafeMutableBytes(of:&a.sun_path) { out in bytes.withUnsafeBytes { out.copyBytes(from:$0) } }
        return try withUnsafePointer(to:&a) { pointer in
            try pointer.withMemoryRebound(to:sockaddr.self,capacity:1) { try f($0,socklen_t(count)) }
        }
    }

    public static func verifyRoot(_ path: String) throws {
        let directory = URL(fileURLWithPath:path).deletingLastPathComponent().path
        let prefix = "/private/tmp/vera-speaker-worker-"
        var info = stat()
        guard directory.hasPrefix(prefix), !directory.dropFirst(prefix.count).contains("/"),
              lstat(directory,&info) == 0, info.st_uid == geteuid(),
              info.st_mode & S_IFMT == S_IFDIR, info.st_mode & 0o777 == 0o700 else {
            throw SpeakerPeerChannel.Failure.wrongPeer
        }
    }

    public static func listen(_ path:String) throws -> Int32 {
        try verifyRoot(path)
        let fd = socket(AF_UNIX,SOCK_STREAM,0)
        guard fd >= 0 else { throw SpeakerPeerChannel.Failure.unavailable }
        do {
            _ = fcntl(fd,F_SETFD,FD_CLOEXEC)
            guard try address(path,{ bind(fd,$0,$1) }) == 0, Darwin.listen(fd,1) == 0 else {
                throw SpeakerPeerChannel.Failure.unavailable
            }
            return fd
        } catch { close(fd); throw error }
    }

    public static func accept(_ fd:Int32,timeout: Int32 = 5_000) throws -> Int32 {
        var item = pollfd(fd:fd,events:Int16(POLLIN),revents:0)
        guard poll(&item,1,timeout) == 1 else { throw SpeakerPeerChannel.Failure.unavailable }
        let child = Darwin.accept(fd,nil,nil)
        guard child >= 0 else { throw SpeakerPeerChannel.Failure.unavailable }
        return child
    }

    public static func connect(_ path:String) throws -> Int32 {
        try verifyRoot(path)
        let end = ContinuousClock.now + .seconds(5)
        repeat {
            let fd = socket(AF_UNIX,SOCK_STREAM,0)
            guard fd >= 0 else { throw SpeakerPeerChannel.Failure.unavailable }
            _ = fcntl(fd,F_SETFD,FD_CLOEXEC)
            if try address(path,{ Darwin.connect(fd,$0,$1) }) == 0 { return fd }
            close(fd)
            usleep(1000)
        } while ContinuousClock.now < end
        throw SpeakerPeerChannel.Failure.unavailable
    }
}
#endif

#if VERA_SPEAKER_WORKER_LAB
/// Host-owned process lifecycle for the explicitly compiled local trial.
/// Caller runs startup and collection off the capture/control queues. In
/// production this type is absent, not exposed as a runtime preference.
public final class SpeakerWorkerLabSession {
    private let child: Process
    private let scope: SpeakerChannelScope
    private let channel: SpeakerPeerChannel
    private let path: String

    public init(executable:URL, request:SpeakerWorkerLabControl, scope:SpeakerChannelScope,
                current:@escaping () -> SpeakerChannelScope?, startSource:(pid_t) throws -> Void) throws {
        guard request.hostPID == getpid(), request.grant == scope.grant,
              request.project == scope.project, request.meeting == scope.meeting, request.epoch == scope.epoch,
              request.purpose == scope.purpose.rawValue, request.authorizationVersion == scope.authorizationVersion,
              request.firstFrame == scope.allowedFrames.lowerBound, request.lastFrame == scope.allowedFrames.upperBound,
              current() == scope else { throw SpeakerPeerChannel.Failure.stale }
        let listener = try SpeakerWorkerLabSocket.listen(request.resultSocket)
        defer { close(listener) }
        let child = Process(), stdin = Pipe()
        child.executableURL = executable
        child.standardInput = stdin
        child.standardOutput = FileHandle.nullDevice
        child.standardError = FileHandle.standardError
        do {
            try child.run()
            try stdin.fileHandleForWriting.write(contentsOf:JSONEncoder().encode(request))
            try stdin.fileHandleForWriting.close()
            try startSource(child.processIdentifier)
            let fd = try SpeakerWorkerLabSocket.accept(listener)
            let link = try SpeakerPeerChannel(ownedFD:fd,expectedPID:child.processIdentifier,scope:scope,current:current)
            guard try link.send(Data([1]),sequence:1,frames:scope.allowedFrames.lowerBound..<(scope.allowedFrames.lowerBound+1),
                                for:scope.grant) == .written else { throw SpeakerPeerChannel.Failure.unavailable }
            self.channel = link
        } catch {
            if child.isRunning { child.terminate() }
            unlink(request.resultSocket)
            throw error
        }
        self.path = request.resultSocket
        self.child = child
        self.scope = scope
    }

    deinit { stop(); unlink(path) }
    public func stop() {
        channel.invalidate()
        if child.isRunning { child.terminate() }
    }
    public func waitForExit() -> Int32 {
        child.waitUntilExit()
        return child.terminationStatus
    }

    public func poll() throws -> SpeakerPeerChannel.Receipt? { try channel.receive(for:scope.grant) }

    /// Return only fresh timing and grant-local indexes, not arbitrary
    /// process output. The host does not log this or expose it to JS/Python.
    public func accept(_ receipt:SpeakerPeerChannel.Receipt, apply:(Range<UInt64>,[UInt8],Bool) throws -> Void) throws {
        try channel.commit(receipt,for:scope.grant) { payload in
            let slots = Array(payload.dropFirst(2))
            guard payload.count >= 2, let count = payload.first, [0,1].contains(payload[1]),
                  slots.count == Int(count),
                  slots.count <= 10, Set(slots).count == slots.count, slots.allSatisfy({ (1...10).contains($0) }),
                  receipt.frames.count == 800 else { throw SpeakerPeerChannel.Failure.invalidFrame }
            try apply(receipt.frames,slots,payload[1] == 1)
        }
    }
}
#endif
