// Compiled alongside the production coordinator, isolated from DesktopHost.
@main
private struct SpeakerCoordinatorSmoke {
    static func main() async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let port = Int(CommandLine.arguments[2])!
        let supportsBackendWake = !CommandLine.arguments.contains("--legacy-backend")
        let revokedLog = root.appendingPathComponent("revoked.jsonl")
        let revokedLock = NSLock()
        let coordinator = SpeakerLocalCoordinator(
            vaultRoot: root.appendingPathComponent("vault", isDirectory: true),
            outputRoot: root, port: port, agentToken: "fixture", localSpeakerToken: "fixture",
            useLoginKeychainUnlock: false,
            supportsBackendWake: supportsBackendWake,
            extraWorkerEnvironmentKeys: [
                "FIXTURE_DIR", "DELAY_embed_cut", "DELAY_analyze_file", "GROUP_QUERY_MODE",
                "LIVE_READY_DELAY", "UTILITY_MODE", "UTILITY_CRASH_ON_REQ",
            ],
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
        await coordinator.verifyLoopbackProxyDisabled()
        await coordinator.verifyIdleBackoff(supportsBackendWake: supportsBackendWake)
        await coordinator.verifyTieredIdleBackoffPolicy()
        if CommandLine.arguments.contains("--live") {
            try await coordinator.exerciseLive()
            return
        }
        if CommandLine.arguments.contains("--mask-flush") {
            try await coordinator.exerciseMaskRetryAndFlush(root: root)
            return
        }
        if CommandLine.arguments.contains("--poll-resilience") {
            try await coordinator.exercisePollResilience(root: root)
            return
        }
        if CommandLine.arguments.contains("--r4-parallel-attach") {
            try await coordinator.exerciseR4ParallelAttachAndCancel(root: root)
            return
        }
        if CommandLine.arguments.contains("--r4-stale-idle") {
            await coordinator.verifyCancelledIdleCallback()
            return
        }
        let loop = Task { await coordinator.serve() }
        let wakeFlag = root.appendingPathComponent("wake")
        while !FileManager.default.fileExists(atPath: root.appendingPathComponent("finish").path) {
            if FileManager.default.fileExists(atPath: wakeFlag.path) {
                try? FileManager.default.removeItem(at: wakeFlag)
                await coordinator.wake()
                if CommandLine.arguments.contains("--r4-poll-race") {
                    try Data().write(to: root.appendingPathComponent("wake-ack"))
                }
            }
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
    func verifyIdleBackoff(supportsBackendWake: Bool) {
        let cap = supportsBackendWake ? 60_000 : 30_000
        precondition(pollIntervalMS == 800)
        for attempt in 1...10 {
            updatePollInterval(hasActiveWork: false, featureEnabled: false)
            precondition(pollIntervalMS == min(800 << attempt, cap))
        }
        updatePollInterval(hasActiveWork: false, featureEnabled: true)
        precondition(pollIntervalMS == 10_000)
        updatePollInterval(hasActiveWork: true, featureEnabled: false)
        precondition(pollIntervalMS == 800)
        for attempt in 1...10 {
            updatePollInterval(hasActiveWork: false, featureEnabled: true)
            precondition(pollIntervalMS == min(800 << attempt, 10_000))
        }
        updatePollInterval(hasActiveWork: true, featureEnabled: true)
        precondition(pollIntervalMS == 800)
    }

    func verifyLoopbackProxyDisabled() {
        let child = Self.makeWorkerEnvironment(extraKeys: [], hostEnvironment: [
            "VERA_SPEAKER_COREML_CACHE_DIR": "/fixture/models",
            "VERA_SPEAKER_EPHEMERAL_SCRATCH": "1",
            "SECRET_API_KEY_LEAK_PROBE": "fixture",
        ])
        precondition(child["VERA_SPEAKER_COREML_CACHE_DIR"] == "/fixture/models"
                     && child["VERA_SPEAKER_EPHEMERAL_SCRATCH"] == "1"
                     && child["SECRET_API_KEY_LEAK_PROBE"] == nil)
        let proxyDict = session.configuration.connectionProxyDictionary
        precondition(proxyDict != nil && proxyDict!.isEmpty,
                     "SpeakerLocalCoordinator URLSession must explicitly disable system proxies via connectionProxyDictionary = [:], got \(String(describing: proxyDict))")
        precondition(Self.maxDisabledIdlePollIntervalMS == 60_000 && Self.maxIdlePollIntervalMS == 60_000,
                     "Expected disabled idle backoff cap == 60,000ms (75x idle reduction), got \(Self.maxDisabledIdlePollIntervalMS)")
        precondition(Self.maxEnabledIdlePollIntervalMS == 10_000,
                     "Expected enabled idle backoff cap == 10,000ms (12.5x idle reduction), got \(Self.maxEnabledIdlePollIntervalMS)")
    }

    func verifyTieredIdleBackoffPolicy() {
        var disabledSeq: [Int] = []
        var cur = Self.activePollIntervalMS
        for _ in 0..<8 {
            cur = Self.nextIdlePollIntervalMS(currentMS: cur, featureEnabled: false)
            disabledSeq.append(cur)
        }
        precondition(disabledSeq == [1_600, 3_200, 6_400, 12_800, 25_600, 51_200, 60_000, 60_000],
                     "Unexpected disabled idle backoff sequence: \(disabledSeq)")

        var enabledSeq: [Int] = []
        cur = Self.activePollIntervalMS
        for _ in 0..<6 {
            cur = Self.nextIdlePollIntervalMS(currentMS: cur, featureEnabled: true)
            enabledSeq.append(cur)
        }
        precondition(enabledSeq == [1_600, 3_200, 6_400, 10_000, 10_000, 10_000],
                     "Unexpected enabled idle backoff sequence: \(enabledSeq)")

        // Transitioning from disabled 60s backoff to feature_enabled=true must clamp immediately to 10s.
        let clamped = Self.nextIdlePollIntervalMS(currentMS: Self.maxDisabledIdlePollIntervalMS, featureEnabled: true)
        precondition(clamped == Self.maxEnabledIdlePollIntervalMS,
                     "Expected 60s -> enabled clamp to 10,000ms, got \(clamped)")

        // Calling wake() must reset pollIntervalMS back to activePollIntervalMS (800ms).
        pollIntervalMS = Self.maxEnabledIdlePollIntervalMS
        wake()
        precondition(pollIntervalMS == Self.activePollIntervalMS,
                     "Expected wake() to reset pollIntervalMS to \(Self.activePollIntervalMS), got \(pollIntervalMS)")
        wakePending = false
    }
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

    func exerciseMaskRetryAndFlush(root: URL) async throws {
        // Session A: 3 progressive retries [600, 1200, 2400]ms -> maskDeferredSegments,
        // per-track watermark isolation (high system watermark must NOT evict microphone deferred segment!),
        // plus sleeping retry item + in-flight pre-flush race -> finishLiveSession flush & single post-flush retry.
        let sessionA = "ls_21_0123456789ab"
        adoptLiveSession(meetingID: "m", epoch: "e_mask", sessionID: sessionA)
        let targetsA = await attachLiveSession(meetingID: "m", epoch: "e_mask", sessionID: sessionA,
                                               sources: [.microphone, .system], helperPID: getpid())
        precondition(targetsA.count == 2)
        acknowledgeLiveTracks(sessionID: sessionA, sources: [.microphone, .system])
        precondition(liveSessionState == .running)

        classifyLiveSegment(meetingID: "m", epoch: "e_mask", sessionID: sessionA, source: .microphone,
                            segmentID: "seg_deferred", startMS: 0, endMS: 3200, revision: 1, acousticRevision: 1)
        let deferredMarker = root.appendingPathComponent("deferred_exhausted")
        for _ in 0..<350 where !FileManager.default.fileExists(atPath: deferredMarker.path) {
            try await Task.sleep(for: .milliseconds(20))
        }
        precondition(FileManager.default.fileExists(atPath: deferredMarker.path),
                     "seg_deferred did not complete 4 pre-flush attempts ([600, 1200, 2400]ms)")
        // Allow 4th pre-flush response to enter maskDeferredSegments.
        for _ in 0..<50 where maskDeferredSegments.isEmpty {
            try await Task.sleep(for: .milliseconds(10))
        }
        precondition(maskDeferredSegments.map(\.segmentID) == ["seg_deferred"],
                     "Expected seg_deferred in maskDeferredSegments, got \(maskDeferredSegments)")

        // Advance ONLY the .system track watermark to 95,000 ms (> 40,000 ms ahead of microphone seg_deferred at 3,200 ms)
        // and let a .system segment also exhaust retries into maskDeferredSegments: microphone seg_deferred MUST survive!
        classifyLiveSegment(meetingID: "m", epoch: "e_mask", sessionID: sessionA, source: .system,
                            segmentID: "seg_sys_far", startMS: 92_000, endMS: 95_200, revision: 1, acousticRevision: 1)
        let sysFarMarker = root.appendingPathComponent("sys_far_exhausted")
        for _ in 0..<350 where !FileManager.default.fileExists(atPath: sysFarMarker.path) {
            try await Task.sleep(for: .milliseconds(20))
        }
        precondition(FileManager.default.fileExists(atPath: sysFarMarker.path), "seg_sys_far did not complete 4 pre-flush attempts")
        for _ in 0..<50 where maskDeferredSegments.count < 2 {
            try await Task.sleep(for: .milliseconds(10))
        }
        precondition(Set(maskDeferredSegments.map(\.segmentID)) == ["seg_deferred", "seg_sys_far"],
                     "High .system watermark must not evict .microphone seg_deferred across tracks: \(maskDeferredSegments)")

        // Queue a sleeping retry segment (in its 600ms backoff window) and an in-flight pre-flush segment.
        classifyLiveSegment(meetingID: "m", epoch: "e_mask", sessionID: sessionA, source: .microphone,
                            segmentID: "seg_sleeping", startMS: 3200, endMS: 6400, revision: 1, acousticRevision: 1)
        let sleepingMarker = root.appendingPathComponent("sleeping_first_replied")
        for _ in 0..<100 where !FileManager.default.fileExists(atPath: sleepingMarker.path) {
            try await Task.sleep(for: .milliseconds(10))
        }
        precondition(FileManager.default.fileExists(atPath: sleepingMarker.path), "seg_sleeping first reply missing")
        for _ in 0..<50 where liveRetryTasks.isEmpty {
            try await Task.sleep(for: .milliseconds(10))
        }
        precondition(!liveRetryTasks.isEmpty, "Expected seg_sleeping scheduled in liveRetryTasks")

        classifyLiveSegment(meetingID: "m", epoch: "e_mask", sessionID: sessionA, source: .microphone,
                            segmentID: "seg_inflight", startMS: 6400, endMS: 9600, revision: 1, acousticRevision: 1)
        let inflightMarker = root.appendingPathComponent("inflight_started")
        for _ in 0..<100 where !FileManager.default.fileExists(atPath: inflightMarker.path) {
            try await Task.sleep(for: .milliseconds(10))
        }
        precondition(FileManager.default.fileExists(atPath: inflightMarker.path), "seg_inflight did not start")

        await finishLiveSession(sessionID: sessionA)
        precondition(liveSessionID == nil && maskDeferredSegments.isEmpty && liveRetryTasks.isEmpty)

        // Session B: stopLiveSession() (consent revocation) must NOT send flush and must NOT trigger post-revoke retries.
        let sessionB = "ls_22_0123456789ab"
        adoptLiveSession(meetingID: "m", epoch: "e_revoke", sessionID: sessionB)
        let targetsB = await attachLiveSession(meetingID: "m", epoch: "e_revoke", sessionID: sessionB,
                                               sources: [.microphone], helperPID: getpid())
        precondition(targetsB.count == 1)
        acknowledgeLiveTracks(sessionID: sessionB, sources: [.microphone])
        classifyLiveSegment(meetingID: "m", epoch: "e_revoke", sessionID: sessionB, source: .microphone,
                            segmentID: "seg_revoked", startMS: 0, endMS: 3200, revision: 1, acousticRevision: 1)
        let revokedFirstMarker = root.appendingPathComponent("revoked_first_replied")
        for _ in 0..<100 where !FileManager.default.fileExists(atPath: revokedFirstMarker.path) {
            try await Task.sleep(for: .milliseconds(10))
        }
        precondition(FileManager.default.fileExists(atPath: revokedFirstMarker.path), "seg_revoked first reply missing")
        for _ in 0..<50 where liveRetryTasks.isEmpty {
            try await Task.sleep(for: .milliseconds(10))
        }
        stopLiveSession(sessionID: sessionB)
        precondition(liveSessionID == nil && maskDeferredSegments.isEmpty && liveRetryTasks.isEmpty)
        try await Task.sleep(for: .milliseconds(750))
        print("Mask-incomplete progressive retry, post-flush latestRequests recovery & revoke zero-flush PASS")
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
        shutdown()
        await loop.value
    }

    func verifyCancelledIdleCallback() async {
        let pipe = Pipe()
        let replacement = UtilityWorkerSession(process: Process(), stdinHandle: pipe.fileHandleForWriting,
                                               stdoutHandle: pipe.fileHandleForReading)
        utilityWorker = replacement
        // Model the old sleep completing just before the actor cancels it for a new request.
        let expired = Task { self.reapUtilityWorkerIfIdle() }
        expired.cancel()
        await expired.value
        precondition(utilityWorker === replacement, "Cancelled idle callback discarded the replacement worker")
        utilityWorker = nil
    }

    func exerciseR4ParallelAttachAndCancel(root: URL) async throws {
        // 1. Verify dual-track attachLiveSession runs concurrently via withTaskGroup:
        // Mock worker sleeps 0.35s before emitting ready; serial takes >= 0.70s, parallel finishes < 0.65s!
        let parallelSID = "ls_41_0123456789ab"
        adoptLiveSession(meetingID: "m", epoch: "e_par", sessionID: parallelSID)
        let t0 = ContinuousClock.now
        let targets = await attachLiveSession(
            meetingID: "m", epoch: "e_par", sessionID: parallelSID,
            sources: [.microphone, .system], helperPID: getpid()
        )
        let elapsed = t0.duration(to: .now)
        precondition(targets.count == 2 && targets.map(\.source) == [.microphone, .system],
                     "Expected 2 ordered live targets, got \(targets)")
        precondition(elapsed < .milliseconds(650),
                     "Dual-track attachLiveSession took \(elapsed) (>= 650ms -> not running in parallel!)")
        // The helper has not acknowledged yet. A duplicate attach must not orphan the first pair.
        let duplicate = await attachLiveSession(
            meetingID: "m", epoch: "e_par", sessionID: parallelSID,
            sources: [.microphone, .system], helperPID: getpid()
        )
        precondition(duplicate.isEmpty && targets.allSatisfy { liveWorkers[$0.source]?.process.processIdentifier == $0.workerPID },
                     "Duplicate attach replaced a live worker before acknowledgement")
        stopLiveSession(sessionID: parallelSID)
        precondition(liveWorkers.isEmpty && startingWorkers.isEmpty)

        // 2. Mid-flight cancellation / session preemption during attachLiveSession must terminate BOTH
        // starting workers and clean up socket directories with zero orphan processes!
        let cancelSID = "ls_42_0123456789ab"
        adoptLiveSession(meetingID: "m", epoch: "e_cancel", sessionID: cancelSID)
        let attachTask = Task {
            await self.attachLiveSession(
                meetingID: "m", epoch: "e_cancel", sessionID: cancelSID,
                sources: [.microphone, .system], helperPID: getpid()
            )
        }
        // Wait until both mock workers have recorded their PIDs in live_pids.log
        let pidsFile = root.appendingPathComponent("live_pids.log")
        let waitStart = ContinuousClock.now
        while ContinuousClock.now - waitStart < .seconds(2) {
            if let txt = try? String(contentsOf: pidsFile, encoding: .utf8) {
                let count = txt.split(separator: "\n").count
                if count >= 4 { break } // 2 from test 1 + 2 from test 2
            }
            try await Task.sleep(for: .milliseconds(15))
        }
        // Preempt with stopLiveSession + task cancel while both workers are still initializing!
        stopLiveSession(sessionID: cancelSID)
        attachTask.cancel()
        let cancelledTargets = await attachTask.value
        precondition(cancelledTargets.isEmpty && liveWorkers.isEmpty && startingWorkers.isEmpty,
                     "Cancelled attachLiveSession must return [] and leave zero live/starting workers")
        // The fixture process exits immediately after this exercise. Keep it
        // alive until the loopback server has read both asynchronous close POSTs.
        let deadline = ContinuousClock.now + .seconds(3)
        for sessionID in [parallelSID, cancelSID] {
            let receipt = root.appendingPathComponent("closed-\(sessionID)")
            while !FileManager.default.fileExists(atPath: receipt.path), ContinuousClock.now < deadline {
                try await Task.sleep(for: .milliseconds(10))
            }
            precondition(FileManager.default.fileExists(atPath: receipt.path), "Missing close for \(sessionID)")
        }
        shutdown()
        print("R4 parallel attachLiveSession (\(elapsed)) + mid-flight cancel zero-orphan PASS")
    }
}
