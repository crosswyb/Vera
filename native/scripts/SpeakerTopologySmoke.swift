@testable import AudioCore
import Darwin
import Foundation

/// A40 transport comparison, not acoustic inference. All child processes execute
/// this same test binary with a deterministic, non-speech payload. Only aggregate
/// times and resident bytes are reported; the IPC token travels via an explicit
/// dedicated stdin, never the shell, status/recording JSONL or an app log.
private let batches = 24
private let fixture = Data(repeating: 0x31, count: 4096)
private enum Probe: Error { case failed(String) }
private func check(_ b: @autoclosure () throws -> Bool, _ why: String) throws {
    if try !b() { throw Probe.failed(why) }
}
private struct Control: Codable {
    let path: String
    let expectedPID: Int32
    let grant: UUID
}
private struct Child {
    let process: Process
    let input: FileHandle
    let output: FileHandle
    init(_ role: String) throws {
        let p = Process(), stdin = Pipe(), stdout = Pipe()
        p.executableURL = URL(fileURLWithPath: CommandLine.arguments[0])
        p.arguments = [role]; p.standardInput = stdin; p.standardOutput = stdout
        p.standardError = FileHandle.nullDevice
        try p.run()
        self.process = p
        self.input = stdin.fileHandleForWriting
        self.output = stdout.fileHandleForReading
    }
    func control(_ c: Control) throws {
        try input.write(contentsOf: JSONEncoder().encode(c))
        try input.close()
    }
    func ensureExit() throws {
        process.waitUntilExit()
        try check(process.terminationStatus == 0, "child to exit successfully")
    }
    func killIfRunning() {
        if process.isRunning { process.terminate(); process.waitUntilExit() }
    }
}
private func clockNS() -> UInt64 { DispatchTime.now().uptimeNanoseconds }
private func rss() -> UInt64 {
    var u = rusage()
    _ = getrusage(RUSAGE_SELF, &u)
    return UInt64(max(0,u.ru_maxrss))
}
private func be(_ n: UInt64) -> Data {
    var n = n.bigEndian
    return withUnsafeBytes(of: &n) { Data($0) }
}
private func scalar(_ d: Data) throws -> UInt64 {
    try check(d.count == 8, "scalar size")
    return d.withUnsafeBytes { $0.loadUnaligned(as: UInt64.self).bigEndian }
}
private func exact(_ f: FileHandle, _ size: Int) throws -> Data {
    var d = Data()
    while d.count < size {
        guard let more = try f.read(upToCount: size-d.count), !more.isEmpty else { throw Probe.failed("short explicit pipe") }
        d.append(more)
    }
    return d
}
private func address<T>(_ path: String, _ operation: (UnsafePointer<sockaddr>, socklen_t) throws -> T) throws -> T {
    var a = sockaddr_un()
    let size = MemoryLayout.size(ofValue: a)
    let chars = Array(path.utf8CString)
    try check(chars.count <= MemoryLayout.size(ofValue: a.sun_path), "socket path too long")
    a.sun_family = sa_family_t(AF_UNIX)
    a.sun_len = UInt8(size)
    withUnsafeMutableBytes(of: &a.sun_path) { dest in
        chars.withUnsafeBytes { dest.copyBytes(from:$0) }
    }
    return try withUnsafePointer(to:&a) { ptr in
        try ptr.withMemoryRebound(to:sockaddr.self, capacity:1) { try operation($0,socklen_t(size)) }
    }
}
private func listenUnix(_ path: String) throws -> Int32 {
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    try check(fd >= 0, "socket")
    do {
        try address(path) { a,n in try check(bind(fd,a,n) == 0 && listen(fd,2) == 0, "local listener") }
        return fd
    } catch { close(fd); throw error }
}
private func connectUnix(_ path: String) throws -> Int32 {
    let deadline = clockNS() + 2_000_000_000
    repeat {
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        try check(fd >= 0, "socket")
        if try address(path, { connect(fd,$0,$1) }) == 0 { return fd }
        close(fd)
        usleep(1_000)
    } while clockNS() < deadline
    throw Probe.failed("local child connection")
}
private func accepted(_ listener: Int32) throws -> Int32 {
    var p = pollfd(fd: listener, events: Int16(POLLIN), revents: 0)
    try check(poll(&p, 1, 3000) == 1, "connection timeout")
    let fd = accept(listener, nil, nil)
    try check(fd >= 0, "accept local child")
    return fd
}
private func fixtureScope(_ grant: UUID, seconds: Double = 10) -> SpeakerChannelScope {
    .init(grant:grant, project:UUID(), meeting:UUID(), epoch:UUID(), track:"system",
          purpose:.liveDiarization, authorizationVersion:1, allowedFrames:0..<100_000, deadline:.now + .seconds(seconds))
}
private func connected(_ fd:Int32, pid:Int32, grant:UUID) throws -> SpeakerPeerChannel {
    let scope = fixtureScope(grant)
    return try SpeakerPeerChannel(ownedFD:fd, expectedPID:pid, scope:scope, current:{ scope })
}
private func receive(_ c: SpeakerPeerChannel, grant: UUID) throws -> Data {
    let deadline = clockNS() + 2_000_000_000
    repeat {
        if let receipt = try c.receive(for:grant) {
            var bytes = Data()
            try c.commit(receipt, for:grant) { bytes = $0 }
            return bytes
        }
        usleep(200)
    } while clockNS() < deadline
    throw Probe.failed("result timeout")
}
private func send(_ c: SpeakerPeerChannel, _ d: Data, _ seq: Int, _ grant: UUID) throws {
    try check(try c.send(d, sequence:UInt64(seq), frames:UInt64(seq)..<UInt64(seq+1), for:grant) == .written, "unexpected gap")
}
private func workerReply(_ bytes: Data, _ sequence: Int) throws -> Data {
    try check(bytes == fixture, "unaltered synthetic sample")
    return be(UInt64(sequence))
}

@main enum SpeakerTopologySmoke {
    static func main() throws {
        // Terminates test fixture even if a faulty child blocks unexpectedly.
        alarm(20)
        if CommandLine.arguments.count > 1 {
            try child(role: CommandLine.arguments[1])
            return
        }
        // AF_UNIX paths have a fixed byte limit. No named object outside this
        // mkdtemp directory; explicitly restrict it before any listener binds.
        var name = Array("/tmp/vera-speaker-a40.XXXXXX".utf8CString)
        guard mkdtemp(&name) != nil else { throw Probe.failed("private directory") }
        let root = String(cString: name)
        defer { try? FileManager.default.removeItem(atPath:root) }
        try runA(root: root)
        try runB(root: root)
        try stressAndDeny(root: root)
        try liveRevocation(root:root)
        let after = try Child("direct-worker-once")
        defer { after.killIfRunning() }
        try after.input.write(contentsOf: fixture); try after.input.close()
        try check(try scalar(exact(after.output,8)) == 1,"post-stop independent process")
        try after.ensureExit()
        print("PASS: explicit parent pipes, verified local PID/UID, stale grant denied, wrong peer rejected, stalled consumer dropped/disconnected, independent post-stop worker. No live capture, model or human input.")
    }

    private static func child(role: String) throws {
        let stdin = FileHandle.standardInput, stdout = FileHandle.standardOutput
        if role == "direct-worker" || role == "direct-worker-once" {
            for i in 1...(role == "direct-worker" ? batches : 1) {
                try stdout.write(contentsOf: workerReply(exact(stdin,fixture.count),i))
            }
            try stdout.write(contentsOf:be(rss()))
            return
        }
        let info = try JSONDecoder().decode(Control.self, from:stdin.readDataToEndOfFile())
        if role == "host-owned-worker" {
            let listener = try listenUnix(info.path)
            defer { close(listener); unlink(info.path) }
            let link = try connected(accepted(listener),pid:info.expectedPID,grant:info.grant)
            for i in 1...batches {
                let reply = try workerReply(receive(link,grant:info.grant),i)
                try stdout.write(contentsOf:reply)
                try send(link,Data([1]),i,info.grant)
            }
            try stdout.write(contentsOf:be(rss()))
            return
        }
        let link = try connected(connectUnix(info.path),pid:info.expectedPID,grant:info.grant)
        if role == "stale-writer" || role == "discontinuous-writer" {
            try send(link,fixture,role == "stale-writer" ? 1 : 3,info.grant)
            // Keep the kernel process identity live through the receiver's
            // PID check. The receiver closes the socket after the assertion.
            let until = clockNS() + 2_000_000_000
            repeat {
                do { _ = try link.receive(for:info.grant) }
                catch SpeakerPeerChannel.Failure.unavailable { return }
                usleep(500)
            } while clockNS() < until
            throw Probe.failed("receiver did not close fixture connection")
        }
        if role == "stalled-consumer" {
            sleep(4); return
        }
        if role == "helper-owns-worker" {
            let worker = try Child("direct-worker")
            defer { worker.killIfRunning() }
            for i in 1...batches {
                try worker.input.write(contentsOf:fixture)
                // Worker stdout is private to the helper. The extra hop is a
                // dedicated local channel, not the helper's display stdout.
                try send(link,exact(worker.output,8),i,info.grant)
                _ = try receive(link,grant:info.grant)
            }
            try stdout.write(contentsOf:exact(worker.output,8))
            try worker.ensureExit()
        } else if role == "helper-feeds-worker" {
            for i in 1...batches {
                try send(link,fixture,i,info.grant)
                _ = try receive(link,grant:info.grant)
            }
        } else { throw Probe.failed("unrecognized fixture role") }
        try stdout.write(contentsOf:be(rss()))
    }

    private static func report(_ method: String,_ first: UInt64,_ finish: UInt64,_ helper: UInt64,_ worker: UInt64) {
        print("topology=\(method) n=\(batches) first_result_ms=\(Double(first)/1e6) child_join_ms=\(Double(finish)/1e6) helper_peak_rss_bytes=\(helper) worker_peak_rss_bytes=\(worker) synthetic_gaps=0")
        fflush(stdout)
    }
    private static func runA(root: String) throws {
        let path = root + "/a", g = UUID(), start = clockNS()
        let listener = try listenUnix(path)
        defer { close(listener); unlink(path) }
        let helper = try Child("helper-owns-worker")
        defer { helper.killIfRunning() }
        try helper.control(.init(path:path,expectedPID:getpid(),grant:g))
        let link = try connected(accepted(listener),pid:helper.process.processIdentifier,grant:g)
        var first: UInt64 = 0
        for i in 1...batches {
            try check(try scalar(receive(link,grant:g)) == UInt64(i),"direct and relayed parent pipe")
            if i == 1 { first = clockNS()-start }
            try send(link,Data([1]),i,g)
        }
        let end = clockNS()
        let workerRSS = try scalar(exact(helper.output,8)), helperRSS = try scalar(exact(helper.output,8))
        try helper.ensureExit()
        report("A",first,clockNS()-end,helperRSS,workerRSS)
    }
    private static func runB(root: String) throws {
        let path = root + "/b", g = UUID(), start = clockNS()
        let worker = try Child("host-owned-worker")
        defer { worker.killIfRunning() }
        let helper = try Child("helper-feeds-worker")
        defer { helper.killIfRunning() }
        try worker.control(.init(path:path,expectedPID:helper.process.processIdentifier,grant:g))
        try helper.control(.init(path:path,expectedPID:worker.process.processIdentifier,grant:g))
        var first: UInt64 = 0
        for i in 1...batches {
            try check(try scalar(exact(worker.output,8)) == UInt64(i),"dedicated worker result")
            if i == 1 { first = clockNS()-start }
        }
        let end = clockNS()
        let workerRSS = try scalar(exact(worker.output,8)), helperRSS = try scalar(exact(helper.output,8))
        try helper.ensureExit(); try worker.ensureExit()
        report("B",first,clockNS()-end,helperRSS,workerRSS)
    }
    private static func liveRevocation(root: String) throws {
        let gapPath = root + "/gap", grant = UUID()
        let listener = try listenUnix(gapPath)
        defer { close(listener); unlink(gapPath) }
        let source = try Child("discontinuous-writer")
        defer { source.killIfRunning() }
        try source.control(.init(path:gapPath,expectedPID:getpid(),grant:grant))
        let peer = try connected(accepted(listener),pid:source.process.processIdentifier,grant:grant)
        var sequenceGap: Range<UInt64>?
        for _ in 0..<100 {
            if let receipt = try peer.receive(for:grant) {
                sequenceGap = receipt.uncoveredSequences
                try check(receipt.frames == 3..<4, "track range survives framing")
                try peer.commit(receipt,for:grant) { _ in }
                do {
                    try peer.commit(receipt,for:grant) { _ in }
                    throw Probe.failed("same receipt applied twice")
                } catch SpeakerPeerChannel.Failure.stale {}
                break
            }
            usleep(500)
        }
        try check(sequenceGap == 1..<3, "missing sequence interval attached to receipt")
        peer.invalidate()
        try source.ensureExit()
        for (index, variant) in ["stop","revoked","track","meeting","epoch","purpose","version","window","expiry"].enumerated() {
            let path = root + "/c\(index)", g = UUID()
            let listener = try listenUnix(path)
            defer { close(listener); unlink(path) }
            let worker = try Child("stale-writer")
            defer { worker.killIfRunning() }
            let original = fixtureScope(g,seconds:variant == "expiry" ? 0.25 : 10)
            var current: SpeakerChannelScope? = original
            try worker.control(.init(path:path,expectedPID:getpid(),grant:g))
            let link = try SpeakerPeerChannel(ownedFD:accepted(listener),
                                               expectedPID:worker.process.processIdentifier,
                                               scope:original,current:{ current })
            var receipt: SpeakerPeerChannel.Receipt?
            for _ in 0..<100 {
                receipt = try link.receive(for:g)
                if receipt != nil { break }
                usleep(500)
            }
            guard let receipt else { throw Probe.failed("missing live result") }
            switch variant {
            case "stop": link.invalidate()
            case "revoked": current = nil
            case "expiry": usleep(300_000)
            default:
                current = .init(grant:g,project:original.project,
                                meeting:variant == "meeting" ? UUID() : original.meeting,
                                epoch:variant == "epoch" ? UUID() : original.epoch,
                                track:variant == "track" ? "microphone" : original.track,
                                purpose:variant == "purpose" ? .approvedEnrollment : original.purpose,
                                authorizationVersion:original.authorizationVersion + (variant == "version" ? 1 : 0),
                                allowedFrames:variant == "window" ? 2..<10_000 : original.allowedFrames,
                                deadline:original.deadline)
            }
            do {
                try link.commit(receipt,for:g) { _ in throw Probe.failed("late result reached storage boundary") }
                throw Probe.failed("late result unexpectedly accepted")
            } catch SpeakerPeerChannel.Failure.stale {}
            do {
                _ = try link.send(Data([1]),sequence:1,frames:0..<1,for:g)
                throw Probe.failed("outbound after invalidation")
            } catch SpeakerPeerChannel.Failure.stale {}
            try worker.ensureExit()
        }
    }

    private static func stressAndDeny(root: String) throws {
        // Reconnect a genuine child of the correct PID/UID using an old
        // grant. Its frame must fail at the new receiver, across real IPC.
        let stalePath = root + "/stale"
        let quarantine = try listenUnix(stalePath)
        defer { close(quarantine); unlink(stalePath) }
        let stale = try Child("stale-writer")
        defer { stale.killIfRunning() }
        let current = UUID()
        try stale.control(.init(path:stalePath,expectedPID:getpid(),grant:UUID()))
        let newLink = try connected(accepted(quarantine),pid:stale.process.processIdentifier,grant:current)
        do {
            _ = try receive(newLink,grant:current)
            throw Probe.failed("accepted previous grant after reconnection")
        } catch SpeakerPeerChannel.Failure.invalidFrame {}
        try stale.ensureExit()
        for wrongPeer in [true,false] {
            let path = root + (wrongPeer ? "/denied" : "/pressure"), g = UUID()
            let listener = try listenUnix(path)
            defer { close(listener); unlink(path) }
            let task = try Child("stalled-consumer")
            defer { task.killIfRunning() }
            try task.control(.init(path:path,expectedPID:getpid(),grant:g))
            let fd = try accepted(listener)
            if wrongPeer {
                do {
                    _ = try connected(fd,pid:getpid(),grant:g)
                    throw Probe.failed("accepted different process")
                } catch SpeakerPeerChannel.Failure.wrongPeer { continue }
            }
            let link = try connected(fd,pid:task.process.processIdentifier,grant:g)
            do {
                _ = try link.send(fixture,sequence:1,frames:0..<1,for:UUID())
                throw Probe.failed("accepted obsolete grant")
            } catch SpeakerPeerChannel.Failure.stale {}
            let start = clockNS()
            var pressure = false
            for n in 1...2048 {
                do {
                    if try link.send(fixture,sequence:UInt64(n),frames:0..<1,for:g) == .dropped { pressure = true; break }
                } catch SpeakerPeerChannel.Failure.unavailable { pressure = true; break }
            }
            link.invalidate()
            try check(pressure && clockNS()-start < 1_000_000_000,"backpressure didn't block")
            task.killIfRunning()
            do {
                _ = try link.receive(for:g)
                throw Probe.failed("revoked connection reopened")
            } catch SpeakerPeerChannel.Failure.stale {}
        }
    }
}
