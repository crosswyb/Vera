#if VERA_SPEAKER_WORKER_LAB
import Darwin
import Foundation

private enum SmokeError: Error { case test(String) }
private func require(_ condition: @autoclosure () throws -> Bool,_ message:String) throws {
    if try !condition() { throw SmokeError.test(message) }
}
private let chunkCount: UInt64 = 24

private struct SourceControl: Codable {
    let request:SpeakerWorkerLabControl
    let workerPID:Int32
}
private struct Child {
    let process:Process
    let control:FileHandle
    init(_ tool:URL,args:[String] = []) throws {
        let p = Process(), pipe = Pipe()
        p.executableURL = tool; p.arguments = args
        p.standardInput = pipe
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        try p.run()
        self.process = p
        self.control = pipe.fileHandleForWriting
    }
    func start<T:Codable>(_ request:T) throws {
        try control.write(contentsOf:JSONEncoder().encode(request))
        try control.close()
    }
    func end() {
        if process.isRunning { process.terminate(); process.waitUntilExit() }
    }
}

@main enum SpeakerWorkerLabSmoke {
    static func main() throws {
        signal(SIGPIPE,SIG_IGN)
        alarm(25)
        let arguments = CommandLine.arguments
        if arguments.count == 2, arguments[1] == "--synthetic-source" {
            try source()
            return
        }
        guard arguments.count == 3 else { throw SmokeError.test("pass lab worker and pinned offline model") }
        let worker = URL(fileURLWithPath:arguments[1]), model = URL(fileURLWithPath:arguments[2],isDirectory:true)
        var path = Array("/private/tmp/vera-speaker-worker-XXXXXX".utf8CString)
        guard mkdtemp(&path) != nil else { throw SmokeError.test("private lab directory") }
        let root = URL(fileURLWithPath:String(cString:path),isDirectory:true)
        defer { try? FileManager.default.removeItem(at:root) }
        let isolatedModel = root.appendingPathComponent("pinned.mlmodelc",isDirectory:true)
        try FileManager.default.copyItem(at:model,to:isolatedModel)
        try FileManager.default.setAttributes([.posixPermissions:0o700],ofItemAtPath:isolatedModel.path)
        let live = try run(worker,isolatedModel,root,"liveDiarization",withdraw:false)
        let withdrawn = try run(worker,isolatedModel,root,"liveDiarization",withdraw:true)
        let after = try run(worker,isolatedModel,root,"authorizedReprocess",withdraw:false)
        let missing = try run(worker,root.appendingPathComponent("missing.mlmodelc"),root,"liveDiarization",withdraw:false,expectFailure:true)
        // The isolated copy is ours, never the user's staged source bundle.
        let metadata = isolatedModel.appendingPathComponent("metadata.json")
        var bytes = try Data(contentsOf:metadata)
        bytes[bytes.startIndex] ^= 1
        try bytes.write(to:metadata)
        let changed = try run(worker,isolatedModel,root,"liveDiarization",withdraw:false,expectFailure:true)
        try require(live > 0 && after > 0 && withdrawn == 0 && missing == 0 && changed == 0,"no bypass")
        print("PASS: CoreML LS-EEND synthetic windows \(live); revoked commits \(withdrawn); independent reprocess \(after); missing/changed model results \(missing)/\(changed).")
    }

    static func source() throws {
        let config = try JSONDecoder().decode(SourceControl.self,from:FileHandle.standardInput.readDataToEndOfFile())
        let c = config.request, scope = try c.scope()
        try require(getppid() == c.hostPID && getpid() == c.sourcePID,"source launch identity")
        let wire = try SpeakerPeerChannel(ownedFD:SpeakerWorkerLabSocket.connect(c.captureSocket),
                                          expectedPID:config.workerPID,scope:scope,current:{ scope })
        repeat {
            if let receipt = try wire.receive(for:c.grant) {
                try wire.commit(receipt,for:c.grant) { bytes in
                    try require(bytes == Data([2]),"worker ready before PCM")
                }
                break
            }
            usleep(250)
        } while ContinuousClock.now < scope.deadline
        for index in 0..<chunkCount {
            var bytes = Data()
            for sample in 0..<800 {
                let t = Double(index*800+UInt64(sample))/8000
                let value = Float((0.08 + sin(t*2)*0.06)*sin(t*2*Double.pi*(index % 7 < 4 ? 283 : 462)))
                var bits = value.bitPattern.littleEndian
                withUnsafeBytes(of:&bits) { bytes.append(contentsOf:$0) }
            }
            let begin = index*800+c.firstFrame
            switch try wire.send(bytes,sequence:index+1,frames:begin..<(begin+800),for:c.grant) {
            case .dropped: throw SmokeError.test("unexpected source pressure")
            case .written: break
            }
            var accepted = false
            repeat {
                if let receipt = try wire.receive(for:c.grant) {
                    try wire.commit(receipt,for:c.grant) { bytes in
                        try require(bytes == Data([1]) && receipt.sequence == index+2,"worker input receipt")
                    }
                    accepted = true
                    break
                }
                usleep(250)
            } while ContinuousClock.now < scope.deadline
            try require(accepted,"worker acknowledged synthetic PCM")
        }
        try require(try wire.send(Data([3]),sequence:chunkCount+1,
                                  frames:(c.lastFrame-1)..<c.lastFrame,for:c.grant) == .written,
                    "explicit normal close for authorized source tail")
    }

    static func run(_ tool:URL,_ model:URL,_ root:URL,_ purpose:String,withdraw:Bool,expectFailure:Bool = false) throws -> Int {
        let identifier = String(UUID().uuidString.prefix(8))
        let capture = root.appendingPathComponent("a-"+identifier).path
        let result = root.appendingPathComponent("b-"+identifier).path
        defer { unlink(capture) }
        let generator = try Child(URL(fileURLWithPath:CommandLine.arguments[0]),args:["--synthetic-source"])
        defer { generator.end() }
        let request = SpeakerWorkerLabControl(hostPID:getpid(),sourcePID:generator.process.processIdentifier,
            captureSocket:capture,resultSocket:result,modelPath:model.path,grant:UUID(),project:UUID(),meeting:UUID(),
            epoch:UUID(),purpose:purpose,authorizationVersion:1,firstFrame:0,lastFrame:chunkCount*800,
            untilUptimeNS:DispatchTime.now().uptimeNanoseconds+5_000_000_000)
        let scope = try request.scope()
        var current: SpeakerChannelScope? = scope
        let session = try SpeakerWorkerLabSession(executable:tool, request:request,scope:scope,current:{ current }) { workerPID in
            try generator.start(SourceControl(request:request,workerPID:workerPID))
        }
        var results = 0
        var lastFrame: UInt64 = 0
        repeat {
            do {
                guard let receipt = try session.poll() else { usleep(500); continue }
                if withdraw {
                    current = nil
                    do {
                        try session.accept(receipt) { _,_,_ in throw SmokeError.test("late result applied") }
                        throw SmokeError.test("late result escaped")
                    } catch SpeakerPeerChannel.Failure.stale { return results }
                }
                guard !expectFailure else { throw SmokeError.test("unapproved model emitted data") }
                try session.accept(receipt) { frames,_,_ in
                    try require(frames.count == 800 && frames.upperBound <= chunkCount*800 &&
                                frames.lowerBound >= lastFrame,"output window lies within scope")
                    lastFrame = frames.upperBound
                }
                results += 1
            } catch SpeakerPeerChannel.Failure.unavailable {
                try require(session.waitForExit() == (expectFailure ? 69 : 0),"worker exits with checked policy status")
                try require(expectFailure || (lastFrame == chunkCount*800 && results == Int(chunkCount)),
                            "normal stop preserves the entire authorized tail")
                return results
            }
        } while ContinuousClock.now < scope.deadline
        throw SmokeError.test("worker exceeded fixture deadline")
    }
}
#endif
