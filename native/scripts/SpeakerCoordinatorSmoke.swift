// Compiled alongside the production coordinator, isolated from DesktopHost.
@main
private struct SpeakerCoordinatorSmoke {
    static func main() async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let port = Int(CommandLine.arguments[2])!
        let revokedLog = root.appendingPathComponent("revoked.jsonl")
        let revokedLock = NSLock()
        let coordinator = SpeakerLocalCoordinator(
            vaultRoot: root.appendingPathComponent("vault", isDirectory: true),
            outputRoot: root, port: port, agentToken: "fixture", localSpeakerToken: "fixture",
            useLoginKeychainUnlock: false,
            extraWorkerEnvironmentKeys: ["FIXTURE_DIR", "DELAY_embed_cut", "DELAY_analyze_file"],
            onMeetingUpdated: { _ in },
            onLiveSessionRevoked: { mid, ep, sid, unexpected in
                let obj: [String: Any] = [
                    "meeting_id": mid,
                    "epoch": ep,
                    "session_id": sid ?? "",
                    "unexpected": unexpected,
                ]
                guard let data = try? JSONSerialization.data(withJSONObject: obj),
                      let line = String(data: data, encoding: .utf8) else { return }
                revokedLock.lock()
                defer { revokedLock.unlock() }
                let entry = Data((line + "\n").utf8)
                if FileManager.default.fileExists(atPath: revokedLog.path),
                   let fh = try? FileHandle(forWritingTo: revokedLog) {
                    defer { try? fh.close() }
                    _ = try? fh.seekToEnd()
                    try? fh.write(contentsOf: entry)
                } else {
                    try? entry.write(to: revokedLog)
                }
            }
        )
        signal(SIGPIPE, SIG_IGN)
        if CommandLine.arguments.contains("--live") {
            try await coordinator.exerciseLive()
            return
        }
        if CommandLine.arguments.contains("--poll-resilience") {
            try await coordinator.exercisePollResilience(root: root)
            return
        }
        let loop = Task { await coordinator.serve() }
        while !FileManager.default.fileExists(atPath: root.appendingPathComponent("finish").path) {
            try await Task.sleep(for: .milliseconds(30))
        }
        loop.cancel()
        await coordinator.shutdown()
        await loop.value
    }
}

// This extension is only concatenated into the temporary smoke binary.
private extension SpeakerTemplateStore {
    func delayReads() { Thread.sleep(forTimeInterval: 0.5) }
}

private extension SpeakerLocalCoordinator {
    func exerciseLive() async throws {
        func send(_ name: String, _ revision: Int, start: Int = 0, generation: Int? = nil) {
            classifyLiveSegment(meetingID: "m", epoch: "e", sessionID: "ls_1_0123456789ab", source: .microphone,
                                segmentID: name, startMS: start, endMS: 3200, revision: revision,
                                acousticRevision: generation ?? revision)
        }
        let first = "ls_1_0123456789ab"
        let second = "ls_2_0123456789ab"
        let third = "ls_3_0123456789ab"
        Task { await store.delayReads() }
        let began = ContinuousClock.now
        adoptLiveSession(meetingID: "m", epoch: "e", sessionID: first)
        let elapsed = began.duration(to: .now)
        precondition(elapsed < .milliseconds(200))
        print("Registration adoption with concurrent 500ms config and vault delay: \(elapsed)")
        let targets = await attachLiveSession(meetingID: "m", epoch: "e", sessionID: first,
                                              sources: [.microphone, .system], helperPID: getpid())
        precondition(targets.count == 2 && liveSessionState == .starting)
        send("aba", 1)
        precondition(pendingLiveSegments.count == 1)
        acknowledgeLiveTracks(sessionID: first, sources: [.microphone])
        precondition(liveSessionState == .starting)
        acknowledgeLiveTracks(sessionID: first, sources: [.microphone, .system])
        precondition(liveSessionState == .running)
        send("aba", 2, start: 200)
        send("aba", 3)
        send("aba", 4, generation: 3) // same audio, spelling only
        send("rejected", 1)
        send("delayed", 1)
        let waitStart = ContinuousClock.now
        await finishLiveSession(sessionID: first)
        let drained = waitStart.duration(to: .now)
        precondition(drained > .milliseconds(600) && drained < .milliseconds(2600))
        precondition(liveSessionID == nil)
        print("350ms inference + HTTP acknowledgement drained in \(drained)")
        adoptLiveSession(meetingID: "m", epoch: "e", sessionID: second)
        _ = await attachLiveSession(meetingID: "m", epoch: "e", sessionID: second,
                                    sources: [.microphone], helperPID: getpid())
        acknowledgeLiveTracks(sessionID: second, sources: [.microphone])
        classifyLiveSegment(meetingID: "m", epoch: "e", sessionID: second, source: .microphone,
                            segmentID: "never", startMS: 0, endMS: 3200, revision: 1, acousticRevision: 1)
        let timeout = ContinuousClock.now
        await finishLiveSession(sessionID: second)
        let expired = timeout.duration(to: .now)
        precondition(expired >= .milliseconds(2400) && expired < .milliseconds(2750))
        precondition(liveSessionID == nil)
        print("Silent worker deadline \(expired)")
        adoptLiveSession(meetingID: "m", epoch: "e", sessionID: third)
        classifyLiveSegment(meetingID: "m", epoch: "e", sessionID: third, source: .microphone,
                            segmentID: "pending", startMS: 0, endMS: 3200, revision: 1, acousticRevision: 1)
        let drain = Task { await finishLiveSession(sessionID: third) }
        try await Task.sleep(for: .milliseconds(75))
        let next = "ls_4_0123456789ab"
        adoptLiveSession(meetingID: "m", epoch: "f", sessionID: next)
        await drain.value
        stopLiveSession(sessionID: third)
        precondition(liveSessionID == next && pendingLiveSegments.isEmpty)
        let oldRequest = Task { await enableDuringCapture(meetingID: "m", epoch: "lagging") }
        let marker = outputRoot.appendingPathComponent("allocation-started")
        for _ in 0..<200 where !FileManager.default.fileExists(atPath: marker.path) {
            try await Task.sleep(for: .milliseconds(10))
        }
        precondition(FileManager.default.fileExists(atPath: marker.path))
        let newer = "ls_6_0123456789ab"
        adoptLiveSession(meetingID: "m", epoch: "new", sessionID: newer)
        let late = await oldRequest.value
        let invalid = await enableDuringCapture(meetingID: "m", epoch: "invalid")
        adoptLiveSession(meetingID: "m", epoch: "invalid", sessionID: "provisional")
        if late != nil || invalid != nil || liveSessionID != newer {
            print("Late allocation, invalid grant or provisional ID displaced a new session")
            exit(1)
        }
        stopLiveSession(sessionID: newer)
        stopLiveSession(sessionID: next)
        print("New-session preemption, partial tracks and stale-stop rejection PASS")
    }

    func exercisePollResilience(root: URL) async throws {
        let first = "ls_9_0123456789ab"
        adoptLiveSession(meetingID: "m", epoch: "e", sessionID: first)
        _ = await attachLiveSession(meetingID: "m", epoch: "e", sessionID: first,
                                    sources: [.microphone], helperPID: getpid())
        acknowledgeLiveTracks(sessionID: first, sources: [.microphone])
        let loop = Task { await serve() }
        let adoptSecondFlag = root.appendingPathComponent("adopt_second")
        let adoptThirdFlag = root.appendingPathComponent("adopt_third")
        let adoptFourthFlag = root.appendingPathComponent("adopt_fourth")
        var adoptedSecond = false
        var adoptedThird = false
        var adoptedFourth = false
        while !FileManager.default.fileExists(atPath: root.appendingPathComponent("finish").path) {
            if !adoptedSecond && FileManager.default.fileExists(atPath: adoptSecondFlag.path) {
                adoptedSecond = true
                let second = "ls_10_0123456789ab"
                adoptLiveSession(meetingID: "m", epoch: "e2", sessionID: second)
                _ = await attachLiveSession(meetingID: "m", epoch: "e2", sessionID: second,
                                            sources: [.microphone], helperPID: getpid())
                acknowledgeLiveTracks(sessionID: second, sources: [.microphone])
            }
            if !adoptedThird && FileManager.default.fileExists(atPath: adoptThirdFlag.path) {
                adoptedThird = true
                let third = "ls_11_0123456789ab"
                adoptLiveSession(meetingID: "m", epoch: "e3", sessionID: third)
                _ = await attachLiveSession(meetingID: "m", epoch: "e3", sessionID: third,
                                            sources: [.microphone], helperPID: getpid())
                acknowledgeLiveTracks(sessionID: third, sources: [.microphone])
            }
            if !adoptedFourth && FileManager.default.fileExists(atPath: adoptFourthFlag.path) {
                adoptedFourth = true
                let fourth = "ls_12_0123456789ab"
                adoptLiveSession(meetingID: "m", epoch: "e4", sessionID: fourth)
                _ = await attachLiveSession(meetingID: "m", epoch: "e4", sessionID: fourth,
                                            sources: [.microphone], helperPID: getpid())
                acknowledgeLiveTracks(sessionID: fourth, sources: [.microphone])
            }
            try await Task.sleep(for: .milliseconds(30))
        }
        loop.cancel()
        await shutdown()
        await loop.value
    }
}
