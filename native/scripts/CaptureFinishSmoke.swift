// Appended to the real DesktopHost source by test-capture-finish.sh. Uses
// offscreen AppKit windows and synthetic inputs, never a real meeting.
private final class FixtureTranscriptPlayer: AVAudioPlayer {
    var starts = 0
    var stops = 0
    var canPlay = true
    override func play() -> Bool { starts += 1; return canPlay }
    override func stop() { stops += 1 }
}

private final class FixtureCaptureAck: URLProtocol, @unchecked Sendable {
    private static let lock = NSLock()
    private static var received: [String] = []
    private static var quitFinishAttempts = 0
    static var paths: [String] { lock.lock(); defer { lock.unlock() }; return received }
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        let url = request.url!, path = url.path
        if path == "/live/v2/settings" {
            precondition(url.host == "127.0.0.1" && request.value(forHTTPHeaderField: "Authorization") == "Bearer fixture-owner")
            let settings = #"{"revision":8,"speech":{"live_provider":"dashscope","file_provider":"deepseek"}}"#
            let response = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: Data(settings.utf8))
            client?.urlProtocolDidFinishLoading(self)
            return
        }
        precondition(url.host == "127.0.0.1" && request.value(forHTTPHeaderField: "Authorization") == "Bearer fixture-agent")
        let isFinish = path.hasSuffix("/capture/finish")
        if path.hasSuffix("/capture/release") {
            precondition(request.value(forHTTPHeaderField: "X-ZSJH-Speech-Token") == "fixture-speech")
            if path.contains("/synthetic-route/") || path.contains("/synthetic-refusal/") {
                let response = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
                client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
                client?.urlProtocol(self, didLoad: Data(#"{"state":"pending_review"}"#.utf8))
                client?.urlProtocolDidFinishLoading(self)
                return
            }
            // A rejected handoff must still block quit and retain the journal.
            let response = HTTPURLResponse(url: url, statusCode: 409, httpVersion: nil, headerFields: nil)!
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocolDidFinishLoading(self)
            return
        }
        precondition(isFinish || path.hasSuffix("/audio-events") || path.hasSuffix("/synthetic-route/controls"))
        if path.hasSuffix("/synthetic-refusal/audio-events") {
            let response = HTTPURLResponse(url: url, statusCode: 409, httpVersion: nil, headerFields: nil)!
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocolDidFinishLoading(self)
            return
        }
        if isFinish { precondition(request.value(forHTTPHeaderField: "X-ZSJH-Speech-Token") == "fixture-speech") }
        Self.lock.lock()
        let fixtureReply: String
        if path.hasSuffix("/synthetic-refusal/capture/finish") {
            fixtureReply = #"{"state":"with_gaps"}"#
        } else if path == "/live/v2/meetings/synthetic-route/capture/finish" {
            fixtureReply = #"{"state":"failed"}"#
        } else if path == "/live/v2/meetings/synthetic-quit/capture/finish" {
            Self.quitFinishAttempts += 1
            fixtureReply = Self.quitFinishAttempts == 1 ? #"{"state":"failed"}"# : #"{"state":"complete"}"#
        } else {
            Self.received.append(path)
            fixtureReply = isFinish ? #"{"state":"no_audio"}"# : "{}"
        }
        Self.lock.unlock()
        let response = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data(fixtureReply.utf8))
        client?.urlProtocolDidFinishLoading(self)
    }
    override func stopLoading() {}
}

private final class FixtureQuitAudioSource: CapturedAudioSource {
    var onAudio: ((AVAudioPCMBuffer) -> Void)?
    var onRateChange: (() -> Void)?
    var onFailure: ((String) -> Void)?
    var firstPacket: AVAudioPCMBuffer?
    func start() throws {
        if let firstPacket { onAudio?(firstPacket) }
    }
    func stop() {}
}

private func verifyOriginalSaveStaging() throws {
    let files = FileManager.default
    let root = files.temporaryDirectory.resolvingSymlinksInPath().appendingPathComponent(UUID().uuidString)
    try files.createDirectory(at: root, withIntermediateDirectories: false)
    defer { try? files.removeItem(at: root) }
    let source = root.appendingPathComponent("synthetic.caf")
    let format = AVAudioFormat(standardFormatWithSampleRate: 16000, channels: 1)!
    let recording = try AVAudioFile(forWriting: source, settings: format.settings)
    let block = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 1600)!
    block.frameLength = 1600
    block.floatChannelData?[0].initialize(repeating: 0.1, count: 1600)
    try recording.write(from: block)
    recording.close()
    let data = try Data(contentsOf: source)
    let choice = DeletedOriginalChoice(ticket: "", source: "system", fileExtension: "caf", frames: 1600,
                                       bytes: Int64(data.count))
    let destination = root.appendingPathComponent("chosen.caf")
    func cleaned() throws {
        precondition(try! files.contentsOfDirectory(atPath: root.path).allSatisfy { !$0.hasPrefix(".vera-original-") })
    }
    func discardStage() throws {
        let unused = try OriginalSaveStaging.prepare(source, destination: destination, choice: choice)
        let actual = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        precondition(!files.fileExists(atPath: destination.path) && unused.digest == actual)
    }
    try discardStage()
    try cleaned()
    do {
        let stage = try OriginalSaveStaging.prepare(source, destination: destination, choice: choice)
        if let stageFolder = try files.contentsOfDirectory(atPath: root.path).first(where: { $0.hasPrefix(".vera-original-") }) {
            let stagedPath = root.appendingPathComponent(stageFolder).appendingPathComponent("original.caf").path
            var before = stat()
            precondition(lstat(stagedPath, &before) == 0)
            usleep(5_000)
            let xattrVal = Array("utf-8".utf8)
            let rc = xattrVal.withUnsafeBytes { raw in
                setxattr(stagedPath, "com.apple.TextEncoding", raw.baseAddress, raw.count, 0, XATTR_NOFOLLOW)
            }
            precondition(rc == 0, "setxattr on staged original failed")
            var after = stat()
            precondition(lstat(stagedPath, &after) == 0)
            precondition(after.st_mtimespec.tv_sec == before.st_mtimespec.tv_sec
                         && after.st_mtimespec.tv_nsec == before.st_mtimespec.tv_nsec,
                         "xattr mutation must not alter mtime")
            precondition(after.st_ctimespec.tv_sec != before.st_ctimespec.tv_sec
                         || after.st_ctimespec.tv_nsec != before.st_ctimespec.tv_nsec,
                         "xattr mutation must advance ctime to exercise P1-M1")
        } else {
            preconditionFailure("Expected hidden .vera-original-* staging folder")
        }
        try stage.publish()
    }
    let published = try Data(contentsOf: destination)
    let permissions = try files.attributesOfItem(atPath: destination.path)[.posixPermissions] as? NSNumber
    precondition(published == data && permissions?.intValue == 0o600)
    try files.removeItem(at: destination)
    try cleaned()
    do {
        let stage = try OriginalSaveStaging.prepare(source, destination: destination, choice: choice)
        if let stageFolder = try files.contentsOfDirectory(atPath: root.path).first(where: { $0.hasPrefix(".vera-original-") }) {
            let stagedPath = root.appendingPathComponent(stageFolder).appendingPathComponent("original.caf").path
            var st = stat()
            precondition(lstat(stagedPath, &st) == 0)
            var times = [st.st_atimespec, timespec(tv_sec: st.st_mtimespec.tv_sec + 2, tv_nsec: st.st_mtimespec.tv_nsec)]
            precondition(utimensat(AT_FDCWD, stagedPath, &times, AT_SYMLINK_NOFOLLOW) == 0)
        }
        var rejectedMtimeTamper = false
        do { try stage.publish() }
        catch { rejectedMtimeTamper = true }
        precondition(rejectedMtimeTamper && !files.fileExists(atPath: destination.path),
                     "mtime mutation on staged file must still fail closed")
    }
    try cleaned()
    do {
        let stage = try OriginalSaveStaging.prepare(source, destination: destination, choice: choice)
        try Data("existing".utf8).write(to: destination)
        do {
            try stage.publish()
            preconditionFailure("Publication cannot overwrite an existing file")
        } catch {
            precondition(error.localizedDescription.contains("未写入"))
        }
    }
    precondition(try! String(contentsOf: destination, encoding: .utf8) == "existing")
    try cleaned()
    let unexpected = DeletedOriginalChoice(ticket: "", source: "system", fileExtension: "caf",
                                          frames: 1200, bytes: Int64(data.count))
    do {
        _ = try OriginalSaveStaging.prepare(source, destination: root.appendingPathComponent("wrong.caf"), choice: unexpected)
        preconditionFailure("Recorded frame count is required for a live original")
    } catch {
        precondition(!files.fileExists(atPath: root.appendingPathComponent("wrong.caf").path))
    }
    try cleaned()
    print("Original save staging passed: validates synthetic CAF, cancellation leaves no stage or target, exclusive atomic 0600 publication, existing file preserved.")
}

extension DesktopController {
    @MainActor static func verifyWorkspacePreferences() {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        let a = SpeakerQAWorkspace(root: root.appendingPathComponent("first"), cleanupOnly: false)
        let b = SpeakerQAWorkspace(root: root.appendingPathComponent("second"), cleanupOnly: false)
        let signed = workspacePreferences(stateDirectory: a.state, hasTeamID: true)
        precondition(signed === UserDefaults.standard, "Signed hosts retain their original preference domain")
        let first = DesktopController(speakerQA: a)
        let other = DesktopController(speakerQA: b)
        guard let prefs = first.preferences, let otherPrefs = other.preferences,
              prefs !== UserDefaults.standard, otherPrefs !== UserDefaults.standard else {
            preconditionFailure("A test workspace must never use the installed application preference domain")
        }
        defer {
            prefs.removePersistentDomain(forName: workspacePreferenceDomain(a.state))
            otherPrefs.removePersistentDomain(forName: workspacePreferenceDomain(b.state))
        }
        precondition(workspacePreferenceDomain(a.state) != workspacePreferenceDomain(b.state))
        precondition(workspacePreferenceDomain(a.state) == workspacePreferenceDomain(a.root.appendingPathComponent("./state/")))
        first.applyThemePreference("dark")
        prefs.set("b", forKey: "layoutPreference")
        prefs.set("compact", forKey: "densityPreference")
        first.selectInput(.microphone)
        first.selectInput(.system)
        let restored = DesktopController(speakerQA: a)
        precondition(restored.themePreference == "dark" && restored.layoutPreference == "b")
        precondition(restored.densityPreference == "compact")
        precondition(restored.liveInput.input == .system && restored.liveInput.revision == 2)
        let independent = DesktopController(speakerQA: b)
        precondition(independent.themePreference == "system" && independent.layoutPreference == "a")
        precondition(independent.densityPreference == "comfortable")
        precondition(independent.liveInput.input == .system && independent.liveInput.revision == 0)
        NSApp.appearance = nil
        print("Workspace preference isolation passed: signed default, two unsigned state roots, same-root reload.")
    }

    @MainActor static func verifyLiveInputSelection() throws {
        let domain = "vera.source-test." + UUID().uuidString
        let preferences = UserDefaults(suiteName: domain)!
        defer { preferences.removePersistentDomain(forName: domain) }
        preferences.set("microphone", forKey: "liveAudioInput")
        let host = DesktopController()
        host.liveInput = LiveInputSelection(defaults: preferences)
        precondition(host.liveInput.input == .microphone && host.liveInput.revision == 0)

        func registeredRevision(_ input: LiveAudioInput, provider: String = "dashscope") throws -> Int? {
            let data = try host.recordingBody(epoch: "fixture", input: input, provider: provider, speakerReady: true)
            let request = try JSONSerialization.jsonObject(with: data) as! [String: Any]
            precondition(request["sources"] as? [String] == input.sources.map(\.rawValue))
            return request["source_revision"] as? Int
        }
        let planned = try registeredRevision(.both)
        precondition(planned == 1 && host.liveInput.revision == 0, "Registration changed the selection before startup")
        host.selectInput(.both)
        host.selectInput(.both)
        let registered = try registeredRevision(.both)
        precondition(registered == planned && host.liveInput.revision == 1)
        host.selectInput(.microphone)
        let restored = LiveInputSelection(defaults: UserDefaults(suiteName: domain)!)
        precondition(restored.input == .microphone && restored.revision == 2,
                     "Returning to the previous source must not restore a prior cloud grant")
        for local in ["apple_local", "qwen_local"] {
            let revision = try registeredRevision(.system, provider: local)
            precondition(revision == nil)
        }
        preferences.set(9_007_199_254_740_991, forKey: "liveAudioInputRevision")
        host.liveInput = LiveInputSelection(defaults: preferences)
        let wrapped = try registeredRevision(.system)
        host.selectInput(.system)
        precondition(wrapped == 1 && host.liveInput.revision == 1)
        print("Audio input revision passed (projection, repeat, reload, local registration, JS upper bound).")
    }

    @MainActor static func verifySpeechSelectionIsolation() async throws {
        let host = DesktopController()
        host.port = 9999
        host.ownerToken = "fixture-owner"
        let transport = URLSessionConfiguration.ephemeral
        transport.protocolClasses = [FixtureCaptureAck.self]
        host.session = URLSession(configuration: transport)
        defer { host.session.invalidateAndCancel() }
        let local = ExpectedSpeech(message: ["expectedSpeechProvider": "apple_local"])!
        try host.verifySpeechSelection(local, provider: host.speechFileProvider)
        let menuChoices = ["apple_local", "qwen_local"].map { provider in
            let choice = ExpectedSpeech(localProvider: provider)!
            precondition(choice.provider == provider && choice.revision == nil)
            return choice
        }
        try await host.refreshSpeechConfiguration()
        precondition(ExpectedSpeech(localProvider: host.speechLiveProvider) == nil,
                     "Cloud speech must go through the workbench confirmation flow")
        for choice in menuChoices {
            try host.verifySpeechSelection(choice, provider: choice.provider)
            do {
                try host.verifySpeechSelection(choice, provider: host.speechLiveProvider)
                preconditionFailure("A local menu action changed to cloud during refresh")
            } catch let error as DesktopError {
                precondition(error.message.contains("重新确认"))
            }
        }
        for provider in [host.speechFileProvider, host.speechLiveProvider] {
            let prior = ExpectedSpeech(message: ["expectedSpeechProvider": provider, "expectedSpeechRevision": 7])!
            for stale in [local, prior] {
                do {
                    try host.verifySpeechSelection(stale, provider: provider)
                    preconditionFailure("Stale speech settings were accepted")
                } catch let error as DesktopError {
                    precondition(error.message.contains("重新确认"))
                }
            }
            let current = ExpectedSpeech(message: ["expectedSpeechProvider": provider, "expectedSpeechRevision": 8])!
            try host.verifySpeechSelection(current, provider: provider)
            try host.verifySpeechSelection(nil, provider: provider)
        }
        precondition(ExpectedSpeech(message: ["expectedSpeechProvider": "deepseek"]) == nil)
        precondition(ExpectedSpeech(message: ["expectedSpeechProvider": "deepseek", "expectedSpeechRevision": true]) == nil)
        print("Speech selection refresh passed (file/live, provider change, revision change, retry, legacy, local menu).")
    }

    @MainActor static func verifyAudioSelectionIsolation() async throws {
        let host = DesktopController()
        func sample(_ id: String) -> SelectedAudio {
            let url = FileManager.default.temporaryDirectory.appendingPathComponent("\(id).wav")
            return SelectedAudio(id: id, url: url,
                                 info: AudioFileInfo(name: url.lastPathComponent, durationMS: 500, bytes: 16_044),
                                 digest: String(repeating: "a", count: 64))
        }
        let first = sample("first")
        let second = sample("second")
        host.readAudioSelection(requestID: "previous", fallback: "fixture") { first }
        await host.audioSelectionTask?.value
        let picker = UUID()
        host.pendingAudioPicker = (picker, "retry")
        host.finishAudioPicker(token: picker, url: nil)
        precondition(host.selectedAudio?.id == first.id && host.audioSelectionRequestID == "previous",
                     "Cancelling the system picker lost the existing retry selection")

        let abandoned = UUID()
        host.pendingAudioPicker = (abandoned, "discarded")
        host.discardAudioSelection(requestID: "discarded")
        host.finishAudioPicker(token: abandoned, url: second.url)
        precondition(host.audioSelectionTask == nil && host.selectedAudio?.id == first.id,
                     "A late picker callback replaced a different selection")

        host.selectedAudioError = "previous error"
        host.useMeetingAudio(meeting: "m", fileID: "recording", requestID: "resume")
        precondition(host.selectedAudio == nil && host.selectedAudioError.isEmpty && host.audioSelectionRequestID == "resume",
                     "Meeting audio reused a previous file or error before lookup completed")
        let lookup = host.audioSelectionTask
        host.discardAudioSelection(requestID: "previous")
        precondition(lookup?.isCancelled == false, "Stale discard cancelled a new meeting lookup")
        host.discardAudioSelection(requestID: "resume")
        await lookup?.value
        precondition(lookup?.isCancelled == true && host.audioSelectionRequestID == nil && host.selectedAudio == nil)

        // Simulate a non-cooperative reader returning after a same-dialog change or a new dialog.
        for lateFailure in [false, true] {
            var release: CheckedContinuation<Void, Never>?
            host.readAudioSelection(requestID: "a", fallback: "fixture") {
                await withCheckedContinuation { release = $0 }
                if lateFailure { throw DesktopError(message: "obsolete failure") }
                return first
            }
            let obsolete = host.audioSelectionTask
            while release == nil { await Task.yield() }
            let next = lateFailure ? "b" : "a"
            host.readAudioSelection(requestID: next, fallback: "fixture") { second }
            await host.audioSelectionTask?.value
            release?.resume()
            await obsolete?.value
            precondition(host.selectedAudio?.id == second.id && host.audioSelectionRequestID == next
                         && host.selectedAudioError.isEmpty, "An obsolete selection overwrote the newer file")
            host.discardAudioSelection(requestID: next)
            precondition(host.selectedAudio == nil && host.audioSelectionRequestID == nil)
        }
        host.readAudioSelection(requestID: "failed", fallback: "fixture") { throw DesktopError(message: "current failure") }
        await host.audioSelectionTask?.value
        precondition(host.audioSelectionRequestID == "failed" && host.selectedAudioError == "current failure")
        host.discardAudioSelection(requestID: "failed")
        precondition(host.selectedAudioError.isEmpty && host.audioSelectionRequestID == nil)
        print("Audio selection isolation passed (picker cancel, meeting lookup, late callbacks and matched discard).")
    }

    @MainActor static func verifyReadinessIsolation() throws {
        let env = try makeBackendEnvironment(
            hostEnvironment: ["VERA_FIRST_RUN_ENABLED": "0", "VERA_READINESS_ENABLED": "1"],
            baseEnvironment: [:])
        precondition(env["VERA_FIRST_RUN_ENABLED"] == "0" && env["VERA_READINESS_ENABLED"] == "1")
        let host = DesktopController()
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/cat")
        let input = Pipe()
        process.standardInput = input
        process.standardOutput = FileHandle.nullDevice
        try process.run()
        defer { try? input.fileHandleForWriting.close(); process.waitUntilExit() }
        host.helper = process
        host.backend = process
        host.helperInput = input.fileHandleForWriting
        host.pageLoaded = true
        host.port = 1
        let request = UUID().uuidString
        let trial = ["audioSource": "microphone"]
        host.updateReadinessDevices(["inputDeviceID": "1", "microphonePermission": "notDetermined"])
        host.invalidateSystemTrialIfNeeded("org.example.playback")
        precondition(host.systemAudioGeneration == 0)
        host.invalidateSystemTrialIfNeeded("com.apple.systempreferences")
        precondition(host.systemAudioGeneration == 1)
        host.startReadiness(id: request, body: ["audioSource": "system", "expectedSpeechProvider": "cloud"])
        precondition(host.readinessProbe?["reason"] as? String == "invalid" && host.readinessToken == nil)
        host.startReadiness(id: request, body: ["audioSource": "system", "speechPurpose": "file"])
        precondition(host.readinessProbe?["reason"] as? String == "invalid" && host.readinessToken == nil)
        host.startReadiness(id: request, body: ["audioSource": "system", "speechPurpose": "speaker"])
        precondition(host.readinessProbe?["reason"] as? String == "invalid" && host.readinessToken == nil)
        let low = ["segment_id": "low", "quality": "speech", "group": "one"]
        var high = ["segment_id": "high", "quality": "speech", "group": "one"]
        precondition(!SpeakerLocalCoordinator.distinctSyntheticVoices(["ok": true, "segments": [low, high]]))
        high["group"] = "two"
        precondition(SpeakerLocalCoordinator.distinctSyntheticVoices(["ok": true, "segments": [low, high]]))
        high["quality"] = "overlap"
        precondition(!SpeakerLocalCoordinator.distinctSyntheticVoices(["ok": true, "segments": [low, high]]))
        let phrase = URL(fileURLWithPath: "native/Sources/AudioCore/Resources/speech-probe-zh-CN.wav")
        if FileManager.default.fileExists(atPath: phrase.path) {
            let clip = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".wav")
            defer { try? FileManager.default.removeItem(at: clip) }
            let ranges = try SpeakerLocalCoordinator.renderSyntheticVoices(phrase, to: clip)
            let audio = try AVAudioFile(forReading: clip)
            precondition(ranges.count == 2 && Int(audio.length / 16) == ranges[1]["end_ms"] as? Int)
        }
        host.activeMeeting = "synthetic-recording"
        host.startReadiness(id: request, body: trial)
        precondition(host.readinessProbe?["reason"] as? String == "busy" && host.readinessToken == nil)
        host.activeMeeting = nil
        host.beginningCapture = true
        host.startReadiness(id: request, body: trial)
        precondition(host.readinessProbe?["reason"] as? String == "busy" && host.readinessToken == nil)
        host.beginningCapture = false
        host.startReadiness(id: request, body: trial)
        let first = host.readinessToken!
        host.startReadiness(id: request, body: trial)
        precondition(host.readinessToken == first && !host.canPrepareSpeech)
        host.updateReadinessDevices(["inputDeviceID": "1", "microphonePermission": "authorized"])
        precondition(host.readinessProbe?["status"] as? String == "running")
        host.updateReadinessDevices(["inputDeviceID": "2", "microphonePermission": "authorized"])
        precondition(host.readinessProbe?["reason"] as? String == "deviceChanged" && !host.canPrepareSpeech)
        let late = ["status": "passed", "text": "迟到的合成文字"]
        host.receiveReadiness(token: first, result: late)
        precondition(host.readinessProbe?["text"] == nil && host.canPrepareSpeech)
        host.startReadiness(id: request, body: trial)
        let second = host.readinessToken!
        host.receiveReadiness(token: first, result: late)
        precondition(host.readinessToken == second && host.readinessProbe?["text"] == nil)
        host.receiveReadiness(token: second, result: ["status": "signal"])
        precondition(host.readinessProbe?["status"] as? String == "signal" && host.canPrepareSpeech)
        host.cancelReadiness()
        precondition(host.readinessProbe?["text"] == nil)
        host.startReadiness(id: request, body: trial)
        let stuck = host.readinessToken!
        host.cancelReadiness()
        host.readinessTeardownExpired(token: first)
        precondition(host.readinessToken == stuck && !host.canReconnectBackend)
        host.readinessTeardownExpired(token: stuck)
        precondition(host.readinessToken == nil && host.canReconnectBackend && !host.canPrepareSpeech)
        host.receiveReadiness(token: stuck, result: late)
        precondition(host.readinessProbe?["text"] == nil)
        print("Readiness isolation passed (busy, local-only, route change, cancellation and late replies).")
    }

    @MainActor static func verifySpeakerReceipts() async throws {
        let sid = "ls_9_23456789abcd"
        let active: [String: Any] = ["capture_epoch": "e", "speaker_live": ["enabled": true, "live_session_id": sid]]
        precondition(registeredSpeakerSession(active, epoch: "e") == sid)
        precondition(registeredSpeakerSession(active, epoch: "other") == nil)
        precondition(registeredSpeakerSession([:], epoch: "e") == nil)
        for invalid in ["", "provisional", "e", "ls_0_23456789abcd", "ls_1_12345"] {
            let input: [String: Any] = ["capture_epoch": "e", "speaker_live": ["enabled": true, "live_session_id": invalid]]
            precondition(registeredSpeakerSession(input, epoch: "e") == nil)
        }
        let host = DesktopController()
        host.speakerAttachTimeout = .milliseconds(80)
        host.speakerAttachPollInterval = .milliseconds(5)
        let sources: [AudioSourceKind] = [.microphone, .system]
        let targets = sources.map { SpeakerLiveTrackTarget(source: $0, socketPath: "/tmp/synthetic", workerPID: 123) }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/cat")
        let input = Pipe()
        let output = Pipe()
        process.standardInput = input
        process.standardOutput = output
        try process.run()
        defer { if process.isRunning { process.terminate() } }
        host.helper = process
        host.helperInput = input.fileHandleForWriting
        host.activeSpeakerSessionID = sid
        host.activeMeeting = "m"
        host.activeEpoch = "e"
        host.activeSpeakerSources = sources
        host.captureState = "starting"
        func receive(_ tracks: [String], meeting: String = "m", epoch: String = "e", session: String = sid) throws {
            let receipt: [String: Any] = [
                "type": "speaker.attached", "meeting_id": meeting, "capture_epoch": epoch,
                "speaker_session_id": session, "sources": tracks,
            ]
            host.audioLine(try JSONSerialization.data(withJSONObject: receipt))
        }
        func readCommand() async throws -> [String] {
            let file = output.fileHandleForReading
            for _ in 0..<750 {
                var item = pollfd(fd: file.fileDescriptor, events: Int16(POLLIN), revents: 0)
                if poll(&item, 1, 0) > 0 {
                    let row = try JSONSerialization.jsonObject(with: file.availableData) as! [String: Any]
                    precondition(row["speaker_session_id"] as? String == sid)
                    if row["command"] as? String == "speaker_stop" { return ["stop"] }
                    return (row["speaker_tracks"] as! [[String: Any]]).map { $0["source"] as! String }
                }
                try await Task.sleep(for: .milliseconds(2))
            }
            throw DesktopError(message: "分人挂接命令超时")
        }
        let first = Task {
            await host.attachSpeakerTargets(targets, meetingID: "m", epoch: "e", sessionID: sid)
        }
        let initial = try await readCommand()
        precondition(initial == ["microphone", "system"])
        try receive(["microphone", "system"], epoch: "other")
        try receive(["microphone", "system"], meeting: "other")
        try receive(["microphone", "system"], session: "old")
        try receive(["microphone", "unknown"])
        precondition(host.attachedSpeakerSources.isEmpty)
        // Strictly preserve permissionDelay > speakerAttachTimeout (120ms > 80ms) while in "starting".
        try await Task.sleep(for: .milliseconds(120))
        host.captureState = "listening"
        try receive(["microphone"])
        let retry = try await readCommand()
        precondition(retry == ["system"])
        try receive(["microphone", "system"])
        let attached = await first.value
        precondition(attached && host.speakerLiveWarning == nil)
        host.attachedSpeakerSources = [.microphone]
        let failure = Task {
            await host.attachSpeakerTargets(targets, meetingID: "m", epoch: "e", sessionID: sid)
        }
        for _ in 0..<3 {
            let command = try await readCommand()
            precondition(command == ["system"])
        }
        let success = await failure.value
        let stop = try await readCommand()
        precondition(!success && stop == ["stop"] && host.captureState == "listening")
        precondition(host.activeSpeakerSessionID == nil && host.speakerLiveWarning?.contains("录音和转写继续") == true)
        try input.fileHandleForWriting.close()
        process.waitUntilExit()
        print("Host speaker grant, permission wait (> attach timeout), partial ACK, 2 retries, wrong epoch, degraded status PASS")

        // Cancel before the first drain enters the main actor, then replace
        // it immediately. The stale task must leave the next session intact.
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let coord = SpeakerLocalCoordinator(vaultRoot: root, outputRoot: root, port: 0,
                                            agentToken: "", localSpeakerToken: "",
                                            useLoginKeychainUnlock: false, onMeetingUpdated: { _ in })
        host.enqueueLiveSegmentClassification(.init(coord: coord, meetingID: "m", epoch: "e", sessionID: sid,
                                                     source: .system, segmentID: "one", startMS: 0, endMS: 500,
                                                     revision: 1, acousticRevision: 1))
        guard let retiring = host.liveClassifyDrainTask else { throw DesktopError(message: "Missing drain") }
        host.cancelSpeakerAttachment()
        let replacement = Task { @MainActor in }
        host.liveClassifyDrainTask = replacement
        await retiring.value
        precondition(host.liveClassifyDrainTask == replacement && host.pendingLiveClassifyQueue.isEmpty)
        host.cancelSpeakerAttachment()
        print("Cancelled live classification drain preserved its successor.")
    }

    @MainActor static func verifyTranscriptAudio() async throws {
        let root = FileManager.default.temporaryDirectory.resolvingSymlinksInPath().appendingPathComponent(UUID().uuidString)
        let folder = root.appendingPathComponent("meeting")
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let url = folder.appendingPathComponent("merge.m4a")
        try Data("invalid synthetic audio".utf8).write(to: url)
        let host = DesktopController()
        let merged: [String: Any] = ["state": "saved", "path": "meeting/merge.m4a", "epoch_count": 1,
            "alignment_warning": false, "source_ids": ["e:microphone"], "duration_ms": 1450]
        let info: [String: Any] = ["output_root": root.path, "directory": "meeting", "merged_audio": merged]
        let source: [String: Any] = ["source": "microphone", "capture_epoch": "e",
            "recording_id": "merged", "playback_via": "merged_audio", "audio_end_ms": 1500,
            "playback_identity": try Self.playbackIdentity(url)]
        let playable = try host.resolveTranscriptAudio(source, meeting: info)
        precondition(playable.path == url.path)
        do { _ = try Self.transcriptAudioPlayer(playable); preconditionFailure("corrupt audio played") }
        catch let error as DesktopError { precondition(error.message.contains("音频") && !error.message.contains("OSStatus")) }
        for change: [String: Any] in [["source": "system"], ["capture_epoch": "other"], ["audio_end_ms": 1501]] {
            let wrong = source.merging(change) { _, new in new }
            precondition((try? host.resolveTranscriptAudio(wrong, meeting: info)) == nil)
        }
        try Data("different file".utf8).write(to: url, options: .atomic)
        precondition((try? host.resolveTranscriptAudio(source, meeting: info)) == nil)
        try FileManager.default.removeItem(at: url)
        precondition((try? host.resolveTranscriptAudio(source, meeting: info)) == nil)
        let caf = folder.appendingPathComponent("valid.caf")
        let format = AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1)!
        let audio = try AVAudioFile(forWriting: caf, settings: format.settings)
        let pcm = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 32_016)!
        pcm.frameLength = 32_016
        pcm.floatChannelData![0].initialize(repeating: 0.05, count: 32_016)
        try audio.write(from: pcm)
        audio.close()
        let duration = try Self.transcriptAudioPlayer(caf).duration
        let valid = try Self.playbackRange(start: 100, end: 2051, duration: duration)
        precondition(valid.lowerBound == 0 && valid.upperBound == duration)
        precondition((try? Self.playbackRange(start: 100, end: 2052, duration: duration)) == nil)
        precondition((try? Self.playbackRange(start: 2001, end: 2040, duration: duration)) == nil)
        print("transcript audio identity, bounds and localized decode failure passed")

        // Exercise the production lifetime without ever opening an audio output.
        host.activeMeeting = "background-fixture"
        host.activeEpoch = "capture-epoch"
        host.captureState = "listening"
        defer { host.activeMeeting = nil }
        let clip = try FixtureTranscriptPlayer(contentsOf: caf)
        try await host.playTranscriptClip(clip, range: 0..<0)
        precondition(clip.starts == 1 && clip.stops == 1 && host.transcriptPlayer == nil)
        clip.canPlay = false
        do {
            try await host.playTranscriptClip(clip, range: valid)
            preconditionFailure("Rejected playback reported success")
        } catch let error as DesktopError {
            precondition(error.message.contains("无法播放"))
        }
        precondition(clip.stops == 2 && host.transcriptPlayer == nil)

        let first = try FixtureTranscriptPlayer(contentsOf: caf)
        let playing = Task { @MainActor in
            do {
                try await host.playTranscriptClip(first, range: 0..<60)
                preconditionFailure("Dismissed playback ran to completion")
            } catch is CancellationError {
                // Expected when the source dialog closes.
            } catch { preconditionFailure("Unexpected playback error") }
        }
        host.transcriptPlayback = ("first", playing)
        let deadline = ContinuousClock.now.advanced(by: .seconds(2))
        while first.starts == 0 && ContinuousClock.now < deadline { await Task.yield() }
        precondition(first.starts == 1)
        host.stopTranscriptPlayback(requestID: "stale")
        precondition(!playing.isCancelled && host.transcriptPlayer === first && first.stops == 0)
        host.stopTranscriptPlayback(requestID: "first")
        precondition(playing.isCancelled && first.stops == 1 && host.transcriptPlayback == nil && host.transcriptPlayer == nil)
        let next = try FixtureTranscriptPlayer(contentsOf: caf)
        host.transcriptPlayer = next
        await playing.value
        precondition(host.transcriptPlayer === next && next.stops == 0)
        host.windowWillClose(Notification(name: NSWindow.willCloseNotification))
        precondition(host.transcriptPlayer == nil && next.stops == 1)

        // A close before the first suspension must cancel even a legacy request.
        host.playTranscriptSource(meeting: "synthetic", segmentID: "clip", revision: 1)
        let pending = host.transcriptPlayback!.task
        host.stopTranscriptPlayback(requestID: "stale")
        precondition(!pending.isCancelled)
        host.windowWillClose(Notification(name: NSWindow.willCloseNotification))
        precondition(pending.isCancelled && host.transcriptPlayback == nil)
        // A reopened window can already own another task when the old one unwinds.
        let successor = Task { @MainActor in }
        host.transcriptPlayback = ("new-window", successor)
        await pending.value
        host.stopTranscriptPlayback(requestID: "stale")
        precondition(host.transcriptPlayback?.task == successor && host.transcriptPlayer == nil)
        host.stopTranscriptPlayback(requestID: "new-window")
        precondition(host.transcriptPlayback == nil)
        precondition(host.activeMeeting == "background-fixture" && host.activeEpoch == "capture-epoch")
        precondition(host.captureState == "listening" && !host.captureInputsStopped)
        print("Transcript playback released on finish, rejection, dismissal, replacement and window close.")
    }

    @MainActor static func verifyQuitRequiresLocalReceipt() async throws {
        let host = DesktopController()
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        defer { try? FileManager.default.removeItem(at: root) }

        func begin() throws -> (CaptureEventOutbox.Manifest, URL, CaptureEventOutbox.Writer) {
            let epoch = UUID().uuidString
            let dir = root.appendingPathComponent(epoch)
            let manifest = CaptureEventOutbox.Manifest(meetingID: "synthetic-quit", epoch: epoch, sources: [.system, .microphone])
            try manifest.write(to: dir)
            host.activeEpoch = epoch; host.activeMeeting = manifest.meetingID; host.activeOutbox = dir
            host.activeRecordingDirectory = root.resolvingSymlinksInPath()
            host.captureState = "stopping"
            return (manifest, dir, .init(directory: dir, manifest: manifest))
        }

        func readyTrack(_ source: AudioSourceKind, for manifest: CaptureEventOutbox.Manifest,
                        to journal: CaptureEventOutbox.Writer) throws -> URL {
            let format = AVAudioFormat(standardFormatWithSampleRate: 16000, channels: 1)!
            let samples = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 1600)!
            samples.frameLength = 1600
            samples.floatChannelData?[0].initialize(repeating: 0.1, count: 1600)
            let recorder = try CaptureRecording(directory: root, epoch: manifest.epoch, source: source)
            try recorder.append(samples)
            recorder.close()
            precondition(recorder.hasReadableFrames())
            var event = AudioEvent(meetingID: manifest.meetingID, captureEpoch: manifest.epoch,
                                   streamID: source.rawValue, seq: 1, type: "audio.recording", source: source)
            event.state = "saved"; event.framesReceived = recorder.frames; event.sampleRate = recorder.sampleRate
            journal.submit(event)
            return recorder.url
        }

        func quitIsAllowed(deadline: ContinuousClock.Instant = .now) async -> Bool {
            host.quitting = true
            return await host.finishRequestedQuit(meeting: host.activeMeeting, deadline: deadline)
        }

        let (_, legacyDir, emptyJournal) = try begin()
        let unsealed = await quitIsAllowed()
        precondition(!unsealed && !host.quitting)
        emptyJournal.seal(); try await emptyJournal.flush()
        let queueOnly = await quitIsAllowed()
        precondition(!queueOnly && !host.quitting)
        try Data(#"{"saved":true,"hadAudio":true}"#.utf8).write(to: legacyDir.appendingPathComponent("seal.json"))
        let oldQueueOnly = await quitIsAllowed()
        precondition(!oldQueueOnly && !host.quitting)

        let (incomplete, _, oneTrack) = try begin()
        _ = try readyTrack(.system, for: incomplete, to: oneTrack)
        oneTrack.seal(); try await oneTrack.flush()
        let missingSource = await quitIsAllowed()
        precondition(!missingSource && !host.quitting)

        let (failed, failureDir, failedJournal) = try begin()
        _ = try readyTrack(.system, for: failed, to: failedJournal)
        var failure = AudioEvent(meetingID: failed.meetingID, captureEpoch: failed.epoch,
                                 streamID: "microphone", seq: 1, type: "audio.recording", source: .microphone)
        failure.state = "failed"; failure.code = "recording_failed"
        failedJournal.submit(failure); failedJournal.seal(); try await failedJournal.flush()
        precondition(try! CaptureEventOutbox.Seal.read(from: failureDir).saved)
        let failureRequested = ContinuousClock.now
        let failedTrack = await quitIsAllowed(deadline: failureRequested.advanced(by: .seconds(5)))
        precondition(!failedTrack && !host.quitting && failureRequested.duration(to: .now) < .seconds(2))

        let (failedBeforeSeal, _, _) = try begin()
        var confirmedFailure = AudioEvent(meetingID: failedBeforeSeal.meetingID, captureEpoch: failedBeforeSeal.epoch,
                                          streamID: "system", seq: 1, type: "audio.recording", source: .system)
        confirmedFailure.state = "failed"; confirmedFailure.code = "recording_unreadable"
        host.audioLine(try JSONEncoder().encode(confirmedFailure))
        let failureBeforeSealRequested = ContinuousClock.now
        let refusedBeforeSeal = await quitIsAllowed(deadline: failureBeforeSealRequested.advanced(by: .seconds(5)))
        precondition(!refusedBeforeSeal && !host.quitting && failureBeforeSealRequested.duration(to: .now) < .seconds(2))

        func closeWithCore(audio: AudioSourceKind?, graceful: Bool) async throws -> (CaptureEventOutbox.Manifest, URL, [AudioEvent]) {
            let (manifest, directory, journal) = try begin()
            let system = FixtureQuitAudioSource(), microphone = FixtureQuitAudioSource()
            let core = AudioCore(makeSource: { kind, _ in kind == .system ? system : microphone },
                                 requestMicrophoneAccess: { true })
            var receipts = [AudioEvent]()
            core.onEvent = { event in
                if event.type == "audio.recording" { receipts.append(event) }
                journal.submit(event)
            }
            try await core.start(.init(meetingID: manifest.meetingID, sources: manifest.sources, transcribe: false,
                                       recordingDirectory: root, captureEpoch: manifest.epoch))
            if let audio {
                let format = AVAudioFormat(standardFormatWithSampleRate: 16000, channels: 1)!
                let samples = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 1600)!
                samples.frameLength = 1600
                samples.floatChannelData?[0].initialize(repeating: 0.1, count: 1600)
                (audio == .system ? system : microphone).onAudio?(samples)
                let path = try CaptureRecording.fileURL(directory: root, epoch: manifest.epoch, source: audio)
                let deadline = ContinuousClock.now.advanced(by: .seconds(1))
                while !FileManager.default.fileExists(atPath: path.path) && ContinuousClock.now < deadline {
                    try await Task.sleep(for: .milliseconds(5))
                }
                precondition(FileManager.default.fileExists(atPath: path.path))
            }
            await core.stop(graceful: graceful)
            journal.seal(); try await journal.flush()
            return (manifest, directory, receipts)
        }

        let (silent, silentDir, silentReceipts) = try await closeWithCore(audio: nil, graceful: true)
        precondition(silentReceipts.count == 2 &&
                     silentReceipts.allSatisfy { $0.state == "missing" && $0.framesReceived == 0 && $0.sampleRate == 0 })
        let silentQuit = await quitIsAllowed()
        precondition(silentQuit && host.replayableActiveRecordings == .noAudio &&
                     host.status.contains("没有录到音频") && host.captureFinish == nil &&
                     host.activeMeeting == silent.meetingID && FileManager.default.fileExists(atPath: silentDir.path))
        // A missing receipt cannot excuse an unexpected file at its registered
        // source path, even when the sealed journal says no audio.
        let unexpected = try CaptureRecording.fileURL(directory: root, epoch: silent.epoch, source: .system)
        try Data("not an empty source".utf8).write(to: unexpected)
        let unexpectedFile = await quitIsAllowed()
        precondition(!unexpectedFile && !host.quitting)
        try FileManager.default.removeItem(at: unexpected)

        let (onlyMicrophone, mixedDir, mixedReceipts) = try await closeWithCore(audio: .microphone, graceful: true)
        precondition(mixedReceipts.count == 2 &&
                     mixedReceipts.contains { $0.source == .system && $0.state == "missing" && $0.framesReceived == 0 } &&
                     mixedReceipts.contains { $0.source == .microphone && $0.state == "saved" })
        let mixedQuit = await quitIsAllowed()
        precondition(mixedQuit && host.replayableActiveRecordings == .availableAudioOnly &&
                     host.status.contains("录音不完整") && host.captureFinish == nil &&
                     host.activeMeeting == onlyMicrophone.meetingID && FileManager.default.fileExists(atPath: mixedDir.path))

        let (partial, partialDir, partialReceipts) = try await closeWithCore(audio: .system, graceful: false)
        precondition(partialReceipts.count == 2 &&
                     partialReceipts.contains { $0.source == .system && $0.state == "partial" } &&
                     partialReceipts.contains { $0.source == .microphone && $0.state == "missing" })
        let partialQuit = await quitIsAllowed()
        precondition(partialQuit && host.replayableActiveRecordings == .availableAudioOnly &&
                     host.status.contains("录音不完整") && host.captureFinish == nil &&
                     host.activeMeeting == partial.meetingID && FileManager.default.fileExists(atPath: partialDir.path))
        let partialPath = try CaptureRecording.fileURL(directory: root, epoch: partial.epoch, source: .system)
        // A different frame count cannot satisfy that receipt, even if the
        // new file at the same path is a valid CAF.
        try FileManager.default.removeItem(at: partialPath)
        let unavailablePartial = await quitIsAllowed()
        precondition(!unavailablePartial && !host.quitting)
        let other = try CaptureRecording(directory: root, epoch: partial.epoch, source: .system)
        let otherFormat = AVAudioFormat(standardFormatWithSampleRate: 16000, channels: 1)!
        try other.appendSilence(frames: 1601, format: otherFormat)
        other.close()
        precondition(other.hasReadableFrames())
        let differentFrames = await quitIsAllowed()
        precondition(!differentFrames && !host.quitting)
        print("Quit boundary passed for actual AudioCore receipts: all empty, saved + closed-empty, readable partial + closed-empty. No premature acknowledgement; missing/mismatched partial and unexpected empty-source file refused.")

        let (complete, directory, journal) = try begin()
        _ = try readyTrack(.system, for: complete, to: journal)
        let microphoneFile = try readyTrack(.microphone, for: complete, to: journal)
        journal.seal(); try await journal.flush()
        let acknowledged = try CaptureEventOutbox.pending(in: directory)
        // A recording event may already be acknowledged independently of the
        // final capture request; the seal must preserve the receipt.
        for event in acknowledged { try FileManager.default.removeItem(at: event) }
        host.captureFinish = "failed" // The bridge can do this without an audio write failure.
        let committedTracks = await quitIsAllowed()
        precondition(acknowledged.count == 2 && committedTracks)
        precondition(host.activeMeeting == complete.meetingID && host.captureFinish == "failed")
        host.activeEpoch = UUID().uuidString
        host.activeRecordingDirectory = root.resolvingSymlinksInPath()
        let stale = await quitIsAllowed()
        precondition(!stale && !host.quitting)
        host.activeEpoch = complete.epoch
        host.activeRecordingDirectory = root.resolvingSymlinksInPath()
        let temporarilyUnavailable = root.appendingPathComponent("unavailable-fixture.caf")
        try FileManager.default.moveItem(at: microphoneFile, to: temporarilyUnavailable)
        let unavailableTrack = await quitIsAllowed()
        precondition(!unavailableTrack && !host.quitting)
        try FileManager.default.moveItem(at: temporarilyUnavailable, to: microphoneFile)

        let transport = URLSessionConfiguration.ephemeral
        transport.protocolClasses = [FixtureCaptureAck.self]
        host.session = URLSession(configuration: transport)
        host.resumeSession = host.session
        host.port = 12345; host.agentToken = "fixture-agent"; host.speechToken = "fixture-speech"
        host.processActiveOutbox(complete, directory: directory)
        await host.outboxTask?.value
        precondition(host.activeCaptureFinishRejected && host.replayableActiveRecordings == .allSourcesRecorded)
        host.captureInputsStopped = true
        try Data(complete.epoch.utf8).write(to: directory.appendingPathComponent("end.request"))
        precondition(!host.hasDurableEndHandoff)
        let knownRejection = await quitIsAllowed()
        precondition(!knownRejection && !host.quitting)
        precondition(host.applicationShouldTerminate(NSApp) == .terminateCancel &&
                     !host.quitting && host.captureFinish == "failed" && host.captureState == "error")
        // The same normal retry path may later receive a positive ACK.
        try FileManager.default.removeItem(at: directory.appendingPathComponent("end.request"))
        host.processActiveOutbox(complete, directory: directory)
        await host.outboxTask?.value
        precondition(host.activeMeeting == nil && host.captureFinish == "complete" &&
                     !host.activeCaptureFinishRejected && !FileManager.default.fileExists(atPath: directory.path))
        let idle = await quitIsAllowed()
        precondition(idle)

        // V2.1 Part D: single-snapshot quit verification (late failing seal,
        // failure + release coexistence, corrupted seal/manifest, empty IDs,
        // and late succeeding seal).
        let (lateFailManifest, lateFailDir, lateFailJournal) = try begin()
        _ = try readyTrack(.system, for: lateFailManifest, to: lateFailJournal)
        host.captureInputsStopped = true
        try Data(lateFailManifest.epoch.utf8).write(to: lateFailDir.appendingPathComponent("end.request"))
        var injectedLateFail = false
        host.testOnQuitSnapshotEvaluated = { _ in
            if !injectedLateFail {
                injectedLateFail = true
                var bad = AudioEvent(meetingID: lateFailManifest.meetingID, captureEpoch: lateFailManifest.epoch,
                                     streamID: "microphone", seq: 1, type: "audio.recording", source: .microphone)
                bad.state = "failed"; bad.code = "recording_failed"
                lateFailJournal.submit(bad)
                lateFailJournal.seal()
                let deadline = ContinuousClock.now.advanced(by: .seconds(1))
                while !FileManager.default.fileExists(atPath: lateFailDir.appendingPathComponent("seal.json").path)
                        && ContinuousClock.now < deadline {
                    usleep(2000)
                }
            }
        }
        let firstLateCheck = await quitIsAllowed(deadline: .now.advanced(by: .milliseconds(250)))
        let secondLateCheck = await quitIsAllowed()
        host.testOnQuitSnapshotEvaluated = nil
        precondition(injectedLateFail && !firstLateCheck && !secondLateCheck && !host.quitting)

        // Failure seal + valid release marker must still refuse quit (failure-first).
        try Data("\(lateFailManifest.epoch) inputs_stopped".utf8).write(
            to: lateFailDir.appendingPathComponent("released"), options: .atomic)
        precondition(!host.hasDurableEndHandoff)
        let failureWithRelease = await quitIsAllowed()
        precondition(!failureWithRelease && !host.quitting)

        // Corrupted seal.json must refuse quit.
        let (corruptManifest, corruptDir, _) = try begin()
        host.captureInputsStopped = true
        try Data(corruptManifest.epoch.utf8).write(to: corruptDir.appendingPathComponent("end.request"))
        try Data("\(corruptManifest.epoch) inputs_stopped".utf8).write(
            to: corruptDir.appendingPathComponent("released"), options: .atomic)
        try Data("{corrupt-json".utf8).write(to: corruptDir.appendingPathComponent("seal.json"), options: .atomic)
        precondition(host.activeCaptureHasConfirmedFailure && !host.hasDurableEndHandoff)
        let corruptQuit = await quitIsAllowed()
        precondition(!corruptQuit && !host.quitting)

        // Empty activeMeeting / activeEpoch must be refused by boundManifest.
        let savedMeeting = host.activeMeeting
        let savedEpoch = host.activeEpoch
        host.activeMeeting = ""
        precondition(host.replayableActiveRecordings == nil && !host.hasDurableEndHandoff)
        host.activeMeeting = savedMeeting
        host.activeEpoch = ""
        precondition(host.replayableActiveRecordings == nil && !host.hasDurableEndHandoff)
        host.activeEpoch = savedEpoch

        // Exited helper (helper == nil) writing a failing seal.json right after
        // exposing release must still be caught by the unconditional recheck.
        let (exitedFailManifest, exitedFailDir, exitedFailJournal) = try begin()
        _ = try readyTrack(.system, for: exitedFailManifest, to: exitedFailJournal)
        host.captureInputsStopped = true
        host.helper = nil
        try Data(exitedFailManifest.epoch.utf8).write(to: exitedFailDir.appendingPathComponent("end.request"))
        try Data("\(exitedFailManifest.epoch) inputs_stopped".utf8).write(
            to: exitedFailDir.appendingPathComponent("released"), options: .atomic)
        var injectedAfterFirstSnapshot = false
        host.testOnQuitSnapshotEvaluated = { _ in
            if !injectedAfterFirstSnapshot {
                injectedAfterFirstSnapshot = true
                var bad = AudioEvent(meetingID: exitedFailManifest.meetingID, captureEpoch: exitedFailManifest.epoch,
                                     streamID: "microphone", seq: 1, type: "audio.recording", source: .microphone)
                bad.state = "failed"; bad.code = "recording_failed"
                exitedFailJournal.submit(bad)
                exitedFailJournal.seal()
                let waitEnd = ContinuousClock.now.advanced(by: .seconds(1))
                while !FileManager.default.fileExists(atPath: exitedFailDir.appendingPathComponent("seal.json").path)
                        && ContinuousClock.now < waitEnd {
                    usleep(2000)
                }
            }
        }
        let exitedHelperFailQuit = await quitIsAllowed()
        host.testOnQuitSnapshotEvaluated = nil
        precondition(injectedAfterFirstSnapshot && !exitedHelperFailQuit && !host.quitting)

        // Late succeeding seal allows quit cleanly.
        let (lateOkManifest, lateOkDir, lateOkJournal) = try begin()
        _ = try readyTrack(.system, for: lateOkManifest, to: lateOkJournal)
        _ = try readyTrack(.microphone, for: lateOkManifest, to: lateOkJournal)
        host.captureInputsStopped = true
        try Data(lateOkManifest.epoch.utf8).write(to: lateOkDir.appendingPathComponent("end.request"))
        lateOkJournal.seal(); try await lateOkJournal.flush()
        let lateOkQuit = await quitIsAllowed()
        precondition(lateOkQuit)
        print("Quit boundary passed: queue-only, missing/failed, unavailable file, stale epoch and explicit rejection denied; two closed tracks replayable without final ACK; accepted retry clears refusal; idle quits; V2.1 Part D late-failure/corrupt/empty-id/release-coexistence verified.")
    }

    @MainActor static func verifyLateHelperExit() async throws {
        let host = DesktopController()
        let owner = Process()
        owner.executableURL = URL(fileURLWithPath: "/usr/bin/true")
        try owner.run()
        owner.waitUntilExit()
        let helper = Process()
        helper.executableURL = URL(fileURLWithPath: "/bin/sleep")
        helper.arguments = ["30"]
        try helper.run()
        defer { if helper.isRunning { helper.terminate() } }
        let epoch = UUID().uuidString
        let directory = host.outboxRoot.appendingPathComponent(epoch)
        let manifest = CaptureEventOutbox.Manifest(meetingID: "synthetic-route", epoch: epoch,
            sources: [.system], helperPID: helper.processIdentifier, ownerPID: owner.processIdentifier)
        try manifest.write(to: directory)
        defer { try? FileManager.default.removeItem(at: directory) }
        let live = CaptureEventOutbox.Manifest(meetingID: "synthetic-route", epoch: epoch,
            sources: [.system], helperPID: helper.processIdentifier, ownerPID: getpid())
        precondition(!host.previousOwnerExited(live) && host.retiringHelpers.isEmpty)
        host.replaySavedCaptures()
        await host.replayTask?.value
        precondition(host.retiringHelpers.count == 1 && host.releaseEvidence(manifest, in: directory) == nil)
        // Hold up the replay queue until another meeting submits a retry
        // behind the one-shot exit event. Neither retry may displace the other.
        let (gate, resume) = AsyncStream<Void>.makeStream()
        host.replayTask = Task { for await _ in gate {} }
        helper.terminate()
        helper.waitUntilExit()
        let deadline = ContinuousClock.now.advanced(by: .seconds(5))
        while !host.retiringHelpers.isEmpty, ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(20))
        }
        precondition(host.retiringHelpers.isEmpty && host.releaseEvidence(manifest, in: directory) == nil)
        host.replaySavedCaptures(only: "other-meeting")
        resume.finish()
        await host.replayTask?.value
        precondition(host.releaseEvidence(manifest, in: directory) == "helper_exited",
                     "another meeting cancelled the late helper exit")
        print("Late helper exit rechecked without another launch")
    }

    @MainActor static func verifyConfigRecovery() async throws {
        let host = DesktopController()
        let isolated = ProcessInfo.processInfo.environment["VERA_WORKBENCH_STATE_DIR"]
        guard let isolated, host.stateDirectory == URL(fileURLWithPath: isolated, isDirectory: true).standardizedFileURL else {
            throw DesktopError(message: "Headless recovery fixture requires its own temporary state directory.")
        }
        let transport = URLSessionConfiguration.ephemeral
        transport.protocolClasses = [FixtureCaptureAck.self]
        host.session = URLSession(configuration: transport)
        host.resumeSession = host.session
        host.pageLoaded = true
        let meeting = "synthetic-config", epoch = UUID().uuidString
        let directory = host.outboxRoot.appendingPathComponent(epoch)
        let manifest = CaptureEventOutbox.Manifest(meetingID: meeting, epoch: epoch, sources: [.system])
        try manifest.write(to: directory)
        let log = CaptureEventOutbox.Writer(directory: directory, manifest: manifest)
        var event = AudioEvent(meetingID: meeting, captureEpoch: epoch, streamID: "fixture", seq: 1, type: "audio.recording", source: .system)
        event.state = "missing"
        log.submit(event); log.seal(); try await log.flush()
        host.activeEpoch = epoch; host.activeMeeting = meeting; host.activeOutbox = directory
        // Emulate the documented exit result, never weaken/create filesystem permissions.
        let refusal = Process()
        refusal.executableURL = URL(fileURLWithPath: "/bin/sh"); refusal.arguments = ["-c", "exit 78"]
        host.backend = refusal
        try refusal.run(); refusal.waitUntilExit(); host.backendExited(refusal)
        host.failBridge("合成组件的后续退出")
        precondition(host.privateStateRejected && host.recoveryMessage == DesktopController.privateStateError && host.canReconnectBackend)
        precondition(host.replayableActiveRecordings == nil && !host.hostReady)
        do {
            _ = try await host.drainOutbox(manifest, directory: directory)
            preconditionFailure("configuration refusal must leave the receipt unread and undelivered")
        } catch { precondition(error.localizedDescription == DesktopController.privateStateError) }
        let retained = try CaptureEventOutbox.pending(in: directory)
        precondition(retained.count == 1 && FixtureCaptureAck.paths.isEmpty && host.captureFinish != "complete")
        // Drive the real authenticated-ready and post-reconnect replay paths,
        // substituting an in-process URLProtocol for the local backend.
        let ready = Data(#"{"type":"ready","port":12345,"owner_token":"fixture-owner","agent_token":"fixture-agent","speech_token":"fixture-speech"}"#.utf8)
        try await withCheckedThrowingContinuation { (c: CheckedContinuation<Void, Error>) in
            host.readyWaiter = c; host.backendLine(ready)
        }
        host.resumeCaptureDeliveryAfterReconnect()
        let deadline = ContinuousClock.now.advanced(by: .seconds(3))
        while host.activeMeeting != nil && ContinuousClock.now < deadline { try await Task.sleep(for: .milliseconds(20)) }
        guard host.activeMeeting == nil else {
            host.outboxTask?.cancel(); host.replayTask?.cancel()
            throw DesktopError(message: "Sealed fixture receipt timed out; received: \(FixtureCaptureAck.paths)")
        }
        await host.replayTask?.value
        precondition(FixtureCaptureAck.paths == ["/internal/live/v2/meetings/\(meeting)/audio-events", "/live/v2/meetings/\(meeting)/capture/finish"])
        precondition(host.captureFinish == "no_audio" && host.activeMeeting == nil && !FileManager.default.fileExists(atPath: directory.path))
        // An interrupted unsealed capture can replay known events but cannot finish.
        let interrupted = UUID().uuidString
        let old = host.outboxRoot.appendingPathComponent(interrupted)
        let unfinished = CaptureEventOutbox.Manifest(meetingID: meeting, epoch: interrupted, sources: [.system])
        try unfinished.write(to: old)
        let writer = CaptureEventOutbox.Writer(directory: old, manifest: unfinished)
        var partial = AudioEvent(meetingID: meeting, captureEpoch: interrupted, streamID: "known", seq: 1, type: "audio.recording", source: .system)
        partial.state = "missing"
        writer.submit(partial); try await writer.flush()
        host.activeEpoch = interrupted; host.activeMeeting = meeting; host.activeOutbox = old
        host.releaseInterruptedCapture()
        host.resumeCaptureDeliveryAfterReconnect()
        await host.replayTask?.value
        precondition(FixtureCaptureAck.paths.count == 3 && FixtureCaptureAck.paths.last?.hasSuffix("/audio-events") == true)
        precondition(host.captureFinish == "failed" && FileManager.default.fileExists(atPath: old.path))
        for sealed in [true, false] {
            let id = UUID().uuidString, mid = "synthetic-route"
            let folder = host.outboxRoot.appendingPathComponent(id)
            let manifest = CaptureEventOutbox.Manifest(meetingID: mid, epoch: id, sources: [.microphone])
            try manifest.write(to: folder)
            if sealed {
                let journal = CaptureEventOutbox.Writer(directory: folder, manifest: manifest)
                var failed = AudioEvent(meetingID: mid, captureEpoch: id, streamID: "mic", seq: 1,
                                        type: "audio.recording", source: .microphone)
                failed.state = "failed"
                journal.submit(failed); journal.seal(); try await journal.flush()
            } else {
                let result = try await host.drainOutbox(manifest, directory: folder)
                precondition(result == nil)
                host.markRelease(folder, manifest, evidence: "helper_exited")
            }
            host.activeMeeting = mid; host.activeEpoch = id; host.activeOutbox = folder
            host.captureState = "listening"
            host.audioLine(try JSONSerialization.data(withJSONObject: ["type":"capture.route", "capture_epoch": id,
                "source":"microphone", "state":"reconnecting", "cloud":true, "route_token":"scope"]))
            precondition(host.routeRequiresConsent && host.routeStates["microphone"] == "reconnecting")
            host.audioLine(try JSONSerialization.data(withJSONObject: ["type":"capture.route", "capture_epoch": interrupted,
                "source":"microphone", "state":"running"]))
            precondition(host.routeStates["microphone"] == "reconnecting")
            try Data(id.utf8).write(to: folder.appendingPathComponent("end.request"), options: .atomic)
            host.processActiveOutbox(manifest, directory: folder)
            let limit = ContinuousClock.now.advanced(by: .seconds(2))
            while host.activeMeeting != nil && ContinuousClock.now < limit { try await Task.sleep(for: .milliseconds(20)) }
            precondition(host.captureFinish == "pending_review" && host.activeMeeting == nil)
            precondition(!host.routeRequiresConsent && host.routeStates.isEmpty)
            precondition(FileManager.default.fileExists(atPath: folder.path))
            precondition(!FileManager.default.fileExists(atPath: folder.appendingPathComponent("end.request").path))
            precondition(FixtureCaptureAck.paths.last?.hasSuffix("/synthetic-route/controls") == true)
        }
        let rejected = UUID().uuidString, mid = "synthetic-refusal"
        let folder = host.outboxRoot.appendingPathComponent(rejected)
        let refusedManifest = CaptureEventOutbox.Manifest(meetingID: mid, epoch: rejected, sources: [.microphone])
        try refusedManifest.write(to: folder)
        let journal = CaptureEventOutbox.Writer(directory: folder, manifest: refusedManifest)
        var receipt = AudioEvent(meetingID: mid, captureEpoch: rejected, streamID: "mic", seq: 1,
                                 type: "audio.recording", source: .microphone)
        receipt.state = "failed"
        journal.submit(receipt); journal.seal(); try await journal.flush()
        host.captureFinishMeetingId = mid; host.pendingReviewEpoch = rejected
        host.captureFinish = "pending_review"
        host.replaySavedCaptures(only: mid)
        await host.replayTask?.value
        precondition(host.captureFinish == "with_gaps" && !FileManager.default.fileExists(atPath: folder.path))
        let archived = host.outboxRoot.appendingPathComponent("reviewed-" + rejected)
        let preservedCount = try CaptureEventOutbox.pendingCount(in: archived)
        precondition(preservedCount == 1)
        print("Config-recovery receipt passed, including review with a refused event retained outside replay.")
    }

    @MainActor static func verifyCaptureFinishWatchdog() async throws {
        func require(_ condition: @autoclosure () throws -> Bool, _ message: String) throws {
            if try condition() == false { throw DesktopError(message: message) }
        }
        let lifecycle = DesktopController()
        try require(!lifecycle.applicationShouldTerminateAfterLastWindowClosed(NSApp),
                    "closing the last window terminates background transcription and research")
        lifecycle.window = NSWindow(contentRect: NSRect(x: -20000, y: -20000, width: 80, height: 80),
                                    styleMask: [.titled, .closable], backing: .buffered, defer: false)
        lifecycle.window.isReleasedWhenClosed = false
        lifecycle.activeInput = "audio_file"
        lifecycle.activeMeeting = "synthetic-background-import"
        lifecycle.captureState = "importing"
        try require(lifecycle.backgroundMeeting == nil, "file import appeared as live recording")
        var backgroundTicks = 0
        lifecycle.fileTask = Task { @MainActor in
            while !Task.isCancelled {
                backgroundTicks += 1
                try? await Task.sleep(for: .milliseconds(5))
            }
        }
        lifecycle.window.close()
        try await Task.sleep(for: .milliseconds(40))
        try require(backgroundTicks > 0 && lifecycle.fileTask?.isCancelled == false && !lifecycle.quitting,
                    "closing the window cancelled the active import")
        try require(lifecycle.applicationShouldHandleReopen(NSApp, hasVisibleWindows: false) && lifecycle.window.isVisible,
                    "Dock reopen did not restore the retained window")
        lifecycle.fileTask?.cancel()
        lifecycle.window.close()
        let cancelled = DesktopController()
        cancelled.window = lifecycle.window
        cancelled.activeEpoch = UUID().uuidString
        cancelled.activeMeeting = "synthetic-cancelled-quit"
        cancelled.captureState = "error"
        cancelled.captureFinish = "failed"
        cancelled.status = "请检查磁盘空间"
        cancelled.activeCaptureFinishRejected = true
        cancelled.captureInputsStopped = true
        try require(cancelled.applicationShouldTerminate(NSApp) == .terminateCancel,
                    "rejected capture allowed quit")
        try require(cancelled.window.isVisible && !cancelled.window.subtitle.isEmpty,
                    "cancelled quit left the user with no window or explanation")
        try require(cancelled.captureFinish == "failed" && cancelled.captureState == "error" &&
                    cancelled.status == "请检查磁盘空间",
                    "quit obscured the rejected receipt")
        cancelled.window.close()
        cancelled.activeCaptureFinishRejected = false
        cancelled.captureInputsStopped = false
        cancelled.captureState = "stopping"
        cancelled.quitting = true
        let allowed = await cancelled.finishRequestedQuit(meeting: cancelled.activeMeeting, deadline: .now)
        try require(!allowed && cancelled.window.isVisible && !cancelled.quitting &&
                    !cancelled.captureInputsStopped && !cancelled.window.subtitle.isEmpty,
                    "deferred quit lost the window or fabricated input release")
        cancelled.activeMeeting = nil
        try require(cancelled.window.subtitle.isEmpty && cancelled.applicationShouldTerminate(NSApp) == .terminateNow,
                    "cancelled quit leaked into the next meeting")
        cancelled.window.close()
        let importing = DesktopController()
        importing.window = lifecycle.window
        importing.activeInput = "audio_file"
        importing.activeMeeting = "synthetic-import"
        importing.fileTask = Task {}
        importing.quitting = true
        let importAllowed = await importing.finishRequestedQuit(meeting: importing.activeMeeting, deadline: .now)
        try require(!importAllowed && !importing.quitting && importing.window.isVisible &&
                    importing.window.subtitle.contains("导入"), "unconfirmed import allowed quit")
        importing.fileTask = nil
        importing.activeMeeting = nil
        importing.window.close()
        let core = AudioCore()
        var stopAcknowledgements = 0
        core.onEvent = { event in
            if event.type == "audio.status", event.state == "stopped" { stopAcknowledgements += 1 }
        }
        await core.stop()
        await core.stop()
        try require(stopAcknowledgements == 2, "repeated stop must acknowledge closure again so sealing can retry")
        func fixture() throws -> (DesktopController, Process, URL) {
            let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false)
            let input = Pipe()
            let process = Process()
            process.executableURL = URL(fileURLWithPath: "/bin/cat")
            process.standardInput = input
            let commandLog = directory.appendingPathComponent("commands.jsonl")
            FileManager.default.createFile(atPath: commandLog.path, contents: Data())
            process.standardOutput = try FileHandle(forWritingTo: commandLog)
            process.standardError = FileHandle.nullDevice
            try process.run()
            let controller = DesktopController()
            controller.helper = process
            controller.helperInput = input.fileHandleForWriting
            controller.activeMeeting = "meeting"
            controller.activeEpoch = "epoch-1"
            controller.activeOutbox = directory
            controller.captureState = "listening"
            return (controller, process, directory)
        }
        func stopped(_ controller: DesktopController, epoch: String) throws {
            controller.audioLine(try JSONSerialization.data(withJSONObject: [
                "type": "audio.status", "state": "stopped", "meeting_id": "meeting", "capture_epoch": epoch,
            ]))
        }
        func sealFailure(_ controller: DesktopController) throws {
            controller.audioLine(try JSONSerialization.data(withJSONObject: [
                "type": "audio.error", "code": "outbox_seal_failed", "state": "stopped",
                "meeting_id": "meeting", "capture_epoch": "epoch-1",
            ]))
        }
        func stopCommands(in directory: URL) throws -> Int {
            let data = try Data(contentsOf: directory.appendingPathComponent("commands.jsonl"))
            return try data.split(separator: 10).filter { line in
                let command = try JSONSerialization.jsonObject(with: Data(line)) as? [String: Any]
                return command?["command"] as? String == "stop"
            }.count
        }

        do {
            let (controller, child, dir) = try fixture()
            controller.window = lifecycle.window
            defer {
                controller.stopWatchdog?.cancel()
                controller.activeMeeting = nil
                controller.window.close()
                try? controller.helperInput?.close()
                child.waitUntilExit()
                try? FileManager.default.removeItem(at: dir)
            }
            controller.originalSaveTask = Task {}
            try require(controller.applicationShouldTerminate(NSApp) == .terminateCancel &&
                        controller.captureState == "listening" && controller.window.subtitle.contains("另存"),
                        "cancelled original copy changed unrelated capture")
            controller.originalSaveTask = nil
            try sealFailure(controller)
            let error = controller.status
            try require(controller.applicationShouldTerminate(NSApp) == .terminateCancel &&
                        controller.captureState == "error" && controller.status == error &&
                        controller.captureFinish == "failed", "quit restarted a failed seal")
            try controller.helperInput?.close()
            child.waitUntilExit()
            try require(try stopCommands(in: dir) == 0, "quit sent an unsolicited Stop")
        }
        // A recording failure can arrive before the helper confirms input
        // release. A refused quit must still issue Stop, exactly once.
        do {
            let (controller, child, dir) = try fixture()
            defer {
                controller.stopWatchdog?.cancel()
                controller.activeMeeting = nil
                try? controller.helperInput?.close()
                child.waitUntilExit()
                try? FileManager.default.removeItem(at: dir)
            }
            controller.audioLine(try JSONSerialization.data(withJSONObject: [
                "type": "audio.recording", "state": "failed", "source": "system",
                "meeting_id": "meeting", "capture_epoch": "epoch-1",
            ]))
            for _ in 0..<2 {
                try require(controller.applicationShouldTerminate(NSApp) == .terminateCancel &&
                            controller.captureState == "stopping" && !controller.captureInputsStopped,
                            "failed recording concealed a still-running input")
            }
            try controller.helperInput?.close()
            child.waitUntilExit()
            try require(try stopCommands(in: dir) == 1, "refused quit lost or duplicated Stop")
        }
        print("Cancelled quit restores the window, preserves failure and requests input release.")

        // EOF can arrive after the backend has already cleared the epoch.
        // A replacement should then receive the next start, not a dead pipe.
        let retiring = DesktopController()
        retiring.helperExecutableOverride = URL(fileURLWithPath: "/bin/cat")
        try retiring.launchHelper()
        let originalChild = retiring.helper
        defer {
            retiring.closing = true
            try? retiring.helperInput?.close()
            retiring.helper?.waitUntilExit()
        }
        retiring.retiringHelper = originalChild
        try retiring.helperInput?.close()
        retiring.helperInput = nil
        let retireDeadline = ContinuousClock.now.advanced(by: .seconds(3))
        while retiring.helper === originalChild, .now < retireDeadline {
            try await Task.sleep(for: .milliseconds(10))
        }
        try require(retiring.helper !== originalChild && retiring.helper?.isRunning == true &&
                    retiring.helperInput != nil && !retiring.bridgeFailed, "expected stop EOF disabled the next capture")
        let completed = try fixture()
        let unfinished = try fixture()
        let nextEpoch = try fixture()
        let fixtures = [completed, unfinished, nextEpoch]
        for (controller, _, _) in fixtures {
            controller.stopWatchdogTimeout = .milliseconds(150)
        }
        defer {
            for (controller, process, directory) in fixtures {
                controller.closing = true
                controller.stopWatchdog?.cancel()
                try? controller.helperInput?.close()
                if process.isRunning { process.terminate() }
                try? FileManager.default.removeItem(at: directory)
            }
        }
        try require(!completed.0.canReconnectBackend, "reconnect was allowed while the helper was still recording")
        let oldBackend = Process()
        oldBackend.executableURL = URL(fileURLWithPath: "/usr/bin/true")
        try oldBackend.run()
        oldBackend.waitUntilExit()
        let unbound = DesktopController()
        unbound.backendExited(oldBackend)
        try require(!unbound.bridgeFailed, "a retired backend callback failed the current bridge")
        let speech = completed.0
        func speechEvent(_ type: String, _ fields: [String: String]) throws {
            var event = fields
            event["type"] = type; event["source"] = "system"
            event["meeting_id"] = "meeting"; event["capture_epoch"] = "epoch-1"
            speech.audioLine(try JSONSerialization.data(withJSONObject: event))
        }
        try speechEvent("asr.error", ["provider": "apple_local", "code": "speech_model_unavailable", "detail": "合成模型不可用"])
        try require(speech.transcription["system"]?["state"] == "error" &&
                    speech.transcription["system"]?["detail"] == "合成模型不可用", "native state discarded the ASR failure")
        try speechEvent("asr.status", ["provider": "apple_local", "state": "paused", "code": "speech_model_unavailable",
                                      "detail": "转写暂停，录音继续。合成模型不可用"])
        try require(speech.captureState == "listening" &&
                    speech.transcription["system"]?["detail"] == "转写暂停，录音继续。合成模型不可用",
                    "pausing ASR lost the failure reason or changed capture state")
        try speechEvent("asr.gap", ["code": "speech_model_unavailable"])
        try require(speech.transcription["system"]?["state"] == "paused", "gap erased the recognizer state")
        try speechEvent("asr.status", ["provider": "apple_local", "state": "running"])
        try require(speech.transcription["system"]?["code"] == nil && speech.transcription["system"]?["detail"] == nil,
                    "recovery retained a stale failure")
        let models = DesktopController()
        models.port = 9999
        models.pageLoaded = true
        models.backend = completed.1
        models.helper = completed.1
        models.modelState = "installed"
        models.fileModelState = "installed"
        try require(models.canStart && models.canImport && !models.installItem.isEnabled,
                    "installed models did not enable live capture and file import")
        let pendingStart = models.captureGeneration
        models.beginningCapture = true
        try require(models.liveStartIsCurrent(pendingStart), "valid pending start was refused")
        models.originalSaveTask = Task {}
        try require(models.applicationShouldTerminate(NSApp) == .terminateCancel &&
                    models.originalSaveTask?.isCancelled == true && !models.quitting &&
                    !models.liveStartIsCurrent(pendingStart), "late startup could open inputs after cancelled quit")
        models.originalSaveTask = nil
        models.beginningCapture = false
        try require(models.canStart && models.liveStartIsCurrent(models.captureGeneration),
                    "fresh start stayed disabled after cancelled quit")
        models.activeMeeting = "meeting"
        models.captureState = "listening"
        core.onEvent = { event in
            if let data = try? JSONEncoder().encode(event) { models.audioLine(data) }
        }
        core.reportModelStatus(locale: "zh-CN", status: "downloadable")
        try require(models.modelState == "downloadable" && models.fileModelState == "installed" &&
                    models.captureState == "listening" && !models.installItem.isEnabled,
                    "live model status changed file readiness or interrupted active capture")
        models.activeMeeting = nil
        try require(!models.canStart && models.canImport && models.installItem.isEnabled,
                    "missing live model did not offer installation independently of file import")
        core.reportModelStatus(locale: "zh-CN", status: "installed")
        try require(models.canStart && !models.installItem.isEnabled,
                    "successful live model installation did not restore capture readiness")
        completed.0.stopWithStatus("fixture stop")
        try stopped(completed.0, epoch: "epoch-1")
        try require(completed.0.canReconnectBackend && !completed.0.statusStopItem.isEnabled,
                    "stopped inputs blocked backend recovery or still offered Stop")
        unfinished.0.stopWithStatus("fixture stop")
        // A stopped event from an older epoch cannot authorize keeping a
        // newer capture alive after its stop deadline.
        try stopped(nextEpoch.0, epoch: "epoch-1")
        nextEpoch.0.activeEpoch = "epoch-2"
        nextEpoch.0.captureState = "listening"
        nextEpoch.0.stopWithStatus("fixture stop")
        try stopped(nextEpoch.0, epoch: "epoch-1")

        let deadline = ContinuousClock.now.advanced(by: .seconds(2))
        while fixtures.contains(where: { $0.0.captureState != "error" }), .now < deadline {
            try await Task.sleep(for: .milliseconds(5))
        }
        try require(fixtures.allSatisfy { $0.0.captureState == "error" }, "stop watchdog did not report a retryable error")
        try require(completed.1.isRunning && completed.0.helperInput != nil && completed.0.canStop,
                    "seal failure killed an already stopped helper, making retry impossible")
        try require(unfinished.0.helperInput == nil, "unconfirmed capture did not receive EOF")
        try require(nextEpoch.0.helperInput == nil, "new epoch retained the previous stopped flag")
        // Delayed seal failures can arrive after the watchdog has exposed an
        // error. They must not send Stop and reset the helper's retry budget.
        try require(try stopCommands(in: completed.2) == 1, "fixture did not send its initial stop")
        for _ in 0..<3 { try sealFailure(completed.0) }
        try require(completed.0.captureState == "error" && completed.0.captureFinish == "failed" && completed.0.canStop,
                    "seal failure automatically restarted stopping instead of remaining retryable")
        try await Task.sleep(for: .milliseconds(20))
        try require(try stopCommands(in: completed.2) == 1, "seal failure sent an unsolicited stop command")
        // The still-alive helper accepts the user's retry command.
        completed.0.stopWithStatus("fixture retry")
        try require(completed.0.captureState == "stopping" && completed.0.captureFinish == nil,
                    "retry did not clear the previous failure and restart finalization")
        try await Task.sleep(for: .milliseconds(20))
        try require(try stopCommands(in: completed.2) == 2, "explicit retry did not send exactly one new stop")
        try stopped(completed.0, epoch: "epoch-1")
        for _ in 0..<3 { try sealFailure(completed.0) }
        try require(completed.0.captureState == "error" && completed.0.canStop,
                    "seal failure during explicit retry did not remain retryable")
        try await Task.sleep(for: .milliseconds(20))
        try require(try stopCommands(in: completed.2) == 2, "retry failure restarted stopping without a user command")
        if unfinished.1.isRunning { unfinished.1.terminate(); unfinished.1.waitUntilExit() }
        let interrupted = unfinished.0
        try require(interrupted.canReconnectBackend, "an exited helper with an unsealed journal blocked recovery")
        interrupted.releaseInterruptedCapture()
        try require(interrupted.activeMeeting == nil && interrupted.captureFinish == "failed" &&
                    interrupted.captureProblemCode == "capture_interrupted" && FileManager.default.fileExists(atPath: unfinished.2.path),
                    "helper failure retired the journal or incorrectly reported successful finalization")

        // Startup selection race & pre-registration file import failure attribution
        let raceHost = DesktopController()
        var selectionReads = 0
        let stagedSelections = ["", "wb-previous", "wb-target-import"]
        let resolvedMeeting = try await raceHost.resolveStartupSelectedMeeting(
            expected: "wb-target-import",
            mismatchMessage: "会议已切换，请重新导入。",
            pollInterval: .milliseconds(5),
            timeout: .milliseconds(200)
        ) {
            defer { selectionReads += 1 }
            let idx = min(selectionReads, stagedSelections.count - 1)
            let value = stagedSelections[idx]
            guard raceHost.validMeetingID(value) else {
                throw DesktopError(message: "请先在应用选择一场进行中的会议。")
            }
            return value
        }
        try require(resolvedMeeting == "wb-target-import" && selectionReads == 3,
                    "startup selection fence did not wait for delayed DOM commit")

        var mismatchCaught = false
        do {
            _ = try await raceHost.resolveStartupSelectedMeeting(
                expected: "wb-expected",
                mismatchMessage: "会议已切换，请重新导入。",
                pollInterval: .milliseconds(5),
                timeout: .milliseconds(30)
            ) {
                "wb-other"
            }
        } catch {
            mismatchCaught = error.localizedDescription == "会议已切换，请重新导入。"
        }
        try require(mismatchCaught, "persistent meeting mismatch did not report localized switch error")

        let wavURL = URL(fileURLWithPath: "/tmp/synthetic-smoke-sample.wav")
        let inspectedInfo = AudioFileInfo(name: "sample.wav", durationMS: 500, bytes: 16_044)
        let preRegHost = DesktopController()
        preRegHost.port = 9999
        preRegHost.pageLoaded = true
        preRegHost.backend = completed.1
        preRegHost.helper = completed.1
        preRegHost.fileModelState = "installed"
        preRegHost.audioSelectionRequestID = "retry-after-pre-registration"
        preRegHost.selectedAudio = SelectedAudio(
            id: "file-smoke-1",
            url: wavURL,
            info: inspectedInfo,
            digest: String(repeating: "a", count: 64)
        )
        // Unloaded webView URL simulates pre-registration failure before /audio-import commits
        preRegHost.beginFileImport(meeting: "wb-unregistered-import", fileID: "file-smoke-1")
        preRegHost.discardAudioSelection(requestID: "retry-after-pre-registration")
        let preRegDeadline = ContinuousClock.now.advanced(by: .seconds(2))
        while preRegHost.fileTask != nil, .now < preRegDeadline {
            try await Task.sleep(for: .milliseconds(10))
        }
        try require(preRegHost.captureState == "error" &&
                    preRegHost.captureFinish == "failed" &&
                    preRegHost.captureFinishMeetingId == "wb-unregistered-import" &&
                    preRegHost.selectedAudio?.id == "file-smoke-1" &&
                    preRegHost.audioSelectionRequestID == "retry-after-pre-registration" &&
                    !preRegHost.selectedAudioError.isEmpty,
                    "pre-registration file import failure dropped meeting attribution or cleared selectedAudio")

        let browsing = DesktopController()
        var stateQueries = 0
        let mockState: (String) async throws -> String = { id in
            stateQueries += 1
            if id == "ended-archive" { return "ended" }
            if id == "other-active" { return "active" }
            throw DesktopError(message: "transient lookup error")
        }
        let sameStop = await browsing.shouldStopCaptureForSelection(capturing: "live-meeting", selected: "live-meeting", stateProvider: mockState)
        try require(!sameStop && stateQueries == 0, "viewing the capturing meeting itself triggered a stop or network query")
        let endedStopFirst = await browsing.shouldStopCaptureForSelection(capturing: "live-meeting", selected: "ended-archive", stateProvider: mockState)
        let endedStopCached = await browsing.shouldStopCaptureForSelection(capturing: "live-meeting", selected: "ended-archive", stateProvider: mockState)
        try require(!endedStopFirst && !endedStopCached && stateQueries == 1,
                    "browsing an ended meeting stopped active capture or failed to cache ended state")
        let transientStop = await browsing.shouldStopCaptureForSelection(capturing: "live-meeting", selected: "missing-404", stateProvider: mockState)
        try require(!transientStop, "transient snapshot failure while browsing killed active capture")
        let otherActiveStop = await browsing.shouldStopCaptureForSelection(capturing: "live-meeting", selected: "other-active", stateProvider: mockState)
        try require(otherActiveStop, "switching to another active meeting failed to stop previous capture")

        // Pre-seal system_sleep must NOT prematurely claim audio is saved, and post-seal problem copy reflects true finish state
        let sleepHost = try fixture()
        defer {
            sleepHost.0.closing = true
            sleepHost.0.stopWatchdog?.cancel()
            try? sleepHost.0.helperInput?.close()
            if sleepHost.1.isRunning { sleepHost.1.terminate() }
            try? FileManager.default.removeItem(at: sleepHost.2)
        }
        sleepHost.0.audioLine(try JSONSerialization.data(withJSONObject: [
            "type": "audio.gap", "code": "system_sleep",
            "meeting_id": "meeting", "capture_epoch": "epoch-1",
        ]))
        try require(sleepHost.0.captureProblemCode == "system_sleep" &&
                    !(sleepHost.0.captureProblem?.contains("已保存") ?? true),
                    "pre-seal system_sleep prematurely claimed recording was saved")
        try require(sleepHost.0.resolvedInterruptionProblem(code: "system_sleep", finishState: "no_audio")?.contains("尚未录到有效音频") == true &&
                    sleepHost.0.resolvedInterruptionProblem(code: "system_sleep", finishState: "no_audio")?.contains("已保存") == false,
                    "no_audio system_sleep problem copy claimed recording was saved")
        try require(sleepHost.0.resolvedInterruptionProblem(code: "system_sleep", finishState: "with_gaps")?.contains("休眠前可用录音已保存") == true,
                    "with_gaps system_sleep problem copy did not confirm saved recording")
        try require(sleepHost.0.resolvedInterruptionProblem(code: "system_sleep", finishState: "failed")?.contains("保存尚未确认") == true,
                    "failed system_sleep problem copy did not warn about unconfirmed save")

        // Parallel startup cleanup & early model_status preservation:
        // 1. teardownStartupHelper() detaches `helper` before terminating so terminationHandler
        //    never invokes failBridge() or overwrites a backend startup error, and reaps the child.
        let startupHost = DesktopController()
        let sleepProc = Process()
        let sleepPipe = Pipe()
        sleepProc.executableURL = URL(fileURLWithPath: "/bin/sleep")
        sleepProc.arguments = ["30"]
        sleepProc.standardInput = sleepPipe
        sleepProc.standardOutput = FileHandle.nullDevice
        sleepProc.standardError = FileHandle.nullDevice
        sleepProc.terminationHandler = { [weak startupHost] process in
            Task { @MainActor in
                guard let startupHost, !startupHost.closing, startupHost.helper === process else { return }
                startupHost.failBridge("音频组件已退出，收听已停止。")
            }
        }
        try sleepProc.run()
        startupHost.helper = sleepProc
        startupHost.helperInput = sleepPipe.fileHandleForWriting
        startupHost.teardownStartupHelper()
        let killDeadline = ContinuousClock.now.advanced(by: .seconds(2))
        while sleepProc.isRunning && .now < killDeadline {
            try await Task.sleep(for: .milliseconds(10))
        }
        try await Task.sleep(for: .milliseconds(30))
        try require(!sleepProc.isRunning, "teardownStartupHelper left an orphan helper process running")
        try require(startupHost.helper == nil && startupHost.helperInput == nil,
                    "teardownStartupHelper did not clear helper references")
        try require(!startupHost.bridgeFailed,
                    "teardownStartupHelper triggered failBridge and risked overwriting backend startup error")

        // 2. Early audio.model_status arriving during concurrent bootBackend() must set modelState
        //    and status cleanly (not remain stuck at unknown).
        let earlyStatusHost = DesktopController()
        try require(earlyStatusHost.modelState == "unknown", "expected initial modelState == unknown")
        earlyStatusHost.audioLine(try JSONSerialization.data(withJSONObject: [
            "type": "audio.model_status",
            "state": "downloadable",
        ]))
        try require(earlyStatusHost.modelState == "downloadable" &&
                    earlyStatusHost.status == "请先安装中文识别模型",
                    "early audio.model_status did not populate modelState/status before workbench load")

        // A helper exit during backend startup must not let Retry replace the
        // process whose ready continuation is still waiting for its handshake.
        let pendingHost = DesktopController()
        pendingHost.initialStartupInProgress = true
        pendingHost.failBridge("合成音频组件退出")
        try require(pendingHost.bridgeFailed && !pendingHost.startupFailed && !pendingHost.canReconnectBackend,
                    "early helper exit exposed Retry before initial startup settled")
        let syntheticReady = Data(#"{"type":"ready","port":12345,"owner_token":"fixture-owner","agent_token":"fixture-agent"}"#.utf8)
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            pendingHost.readyWaiter = continuation
            pendingHost.retryStartup()
            pendingHost.backendLine(syntheticReady)
        }
        pendingHost.initialStartupInProgress = false
        try require(pendingHost.port == 12345 && !pendingHost.recoveryInProgress && pendingHost.canReconnectBackend,
                    "startup failure did not release Retry after the original handshake")

        let closedHost = DesktopController()
        closedHost.closing = true
        let originalStatus = closedHost.status
        await closedHost.performInitialStartup()
        try require(closedHost.status == originalStatus && closedHost.backend == nil && closedHost.helper == nil,
                    "a deferred cold start ran after termination")

        print("Capture finish and recovery passed: recording blocks reconnect, ended archives browse without interrupting capture, stopped inputs and a dead helper allow recovery, the unsealed journal remains, save retries remain explicit, startup DOM race fences hold, sleep save status copy is truthful, and parallel startup teardown/early model_status contracts hold.")
    }

    @MainActor static func verifyParallelStartupFailureRecovery() async throws {
        func require(_ condition: @autoclosure () throws -> Bool, _ message: String) throws {
            if try condition() == false { throw DesktopError(message: message) }
        }
        func writeExecutableScript(_ url: URL, body: String) throws {
            try Data(body.utf8).write(to: url)
            _ = Darwin.chmod(url.path, 0o700)
        }
        func readPIDs(from url: URL) throws -> [pid_t] {
            let text = try String(contentsOf: url, encoding: .utf8)
            return text.split(whereSeparator: \.isNewline).compactMap { pid_t($0.trimmingCharacters(in: .whitespaces)) }
        }
        func isProcessAlive(_ pid: pid_t) -> Bool {
            guard pid > 0 else { return false }
            if Darwin.kill(pid, 0) == 0 { return true }
            return errno == EPERM
        }
        func makeStubHost(backend: URL, helper: URL) -> DesktopController {
            let host = DesktopController()
            let config = URLSessionConfiguration.ephemeral
            config.protocolClasses = [FixtureStartupStubProtocol.self]
            host.session = URLSession(configuration: config)
            host.resumeSession = host.session
            host.backendExecutableOverride = backend
            host.helperExecutableOverride = helper
            return host
        }
        func shutdownHost(_ host: DesktopController) async {
            host.closing = true
            let b = host.backend
            let h = host.helper
            host.backend = nil
            host.helper = nil
            try? host.helperInput?.close()
            host.helperInput = nil
            if b?.isRunning == true { b?.terminate() }
            if h?.isRunning == true { h?.terminate() }
            let deadline = ContinuousClock.now.advanced(by: .seconds(2))
            while (b?.isRunning == true || h?.isRunning == true) && .now < deadline {
                try? await Task.sleep(for: .milliseconds(10))
            }
        }

        let files = FileManager.default
        let dir = files.temporaryDirectory.resolvingSymlinksInPath()
            .appendingPathComponent("vera-parallel-startup-" + UUID().uuidString, isDirectory: true)
        try files.createDirectory(at: dir, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        defer { try? files.removeItem(at: dir) }

        // Case 1: Parallel AudioHelper crashes WHILE bootBackend() is awaiting ready, and bootBackend()
        // subsequently succeeds. Initial startup catch must terminate BOTH backend & helper (0 orphans),
        // clear bridgeFailed so canReconnectBackend == true, and retryStartup() -> reconnectHost() must succeed.
        let backend1 = dir.appendingPathComponent("backend1.sh")
        let helper1 = dir.appendingPathComponent("helper1.sh")
        let backend1PIDs = dir.appendingPathComponent("backend1.pids")
        let helper1PIDs = dir.appendingPathComponent("helper1.pids")
        let helper1Crashed = dir.appendingPathComponent("helper1.crashed")
        let backend1FirstDone = dir.appendingPathComponent("backend1.first_done")
        try writeExecutableScript(backend1, body: """
        #!/bin/sh
        if [ "$1" = "init" ]; then
          exit 0
        fi
        echo "$$" >> "\(backend1PIDs.path)"
        if [ ! -f "\(backend1FirstDone.path)" ]; then
          i=0
          while [ ! -f "\(helper1Crashed.path)" ] && [ "$i" -lt 300 ]; do
            sleep 0.01
            i=$((i + 1))
          done
          sleep 0.05
          touch "\(backend1FirstDone.path)"
        fi
        printf '{"type":"ready","port":18765,"owner_token":"fixture-owner","agent_token":"fixture-agent","speech_token":"fixture-speech"}\\n'
        exec /bin/sleep 30
        """)
        try writeExecutableScript(helper1, body: """
        #!/bin/sh
        echo "$$" >> "\(helper1PIDs.path)"
        if [ ! -f "\(helper1Crashed.path)" ]; then
          sleep 0.02
          touch "\(helper1Crashed.path)"
          exit 42
        fi
        exec /bin/cat
        """)

        let host1 = makeStubHost(backend: backend1, helper: helper1)
        let bootStart = ContinuousClock.now
        await host1.performInitialStartup()
        let bootElapsed = bootStart.duration(to: .now)
        try require(bootElapsed < .seconds(2),
                    "parallel AudioHelper did not launch concurrently during bootBackend() (elapsed: \(bootElapsed))")
        try require(host1.backend == nil && host1.port == 0 && host1.ownerToken.isEmpty &&
                    host1.agentToken.isEmpty && host1.speechToken.isEmpty,
                    "failed initial startup left backend reference, port, or tokens populated")
        try require(host1.helper == nil && host1.helperInput == nil,
                    "failed initial startup left helper or helperInput populated")
        try require(!host1.bridgeFailed && host1.captureState == "idle" &&
                    host1.startupFailed && !host1.hostReady && host1.canReconnectBackend,
                    "failed initial startup left bridgeFailed=true or bricked canReconnectBackend")
        let b1PIDsInitial = try readPIDs(from: backend1PIDs)
        let h1PIDsInitial = try readPIDs(from: helper1PIDs)
        try require(b1PIDsInitial.count == 1 && h1PIDsInitial.count == 1,
                    "expected 1 backend and 1 helper launch during initial startup")
        try require(!isProcessAlive(b1PIDsInitial[0]),
                    "failed initial startup left orphan backend process PID \(b1PIDsInitial[0]) running")
        try require(!isProcessAlive(h1PIDsInitial[0]),
                    "failed initial startup left orphan helper process PID \(h1PIDsInitial[0]) running")

        host1.retryStartup()
        try require(host1.recoveryInProgress, "retryStartup() did not invoke reconnectHost()")
        let retry1Deadline = ContinuousClock.now.advanced(by: .seconds(5))
        while host1.recoveryInProgress && .now < retry1Deadline {
            try await Task.sleep(for: .milliseconds(10))
        }
        try require(!host1.recoveryInProgress, "retryStartup() timed out")
        try require(!host1.startupFailed && !host1.bridgeFailed && host1.hostReady && host1.port == 18765,
                    "retryStartup() did not recover host cleanly (startupFailed=\(host1.startupFailed), bridgeFailed=\(host1.bridgeFailed), hostReady=\(host1.hostReady), port=\(host1.port))")
        try require(host1.backend?.isRunning == true && host1.helper?.isRunning == true,
                    "retryStartup() did not leave both replacement backend and helper running")
        let replacementHelperPID = host1.helper?.processIdentifier ?? 0
        try require(replacementHelperPID > 0 && replacementHelperPID != h1PIDsInitial[0] && isProcessAlive(replacementHelperPID),
                    "retryStartup() did not spawn a fresh helper PID")
        let b1PIDsAfter = try readPIDs(from: backend1PIDs)
        var h1PIDsAfter = try readPIDs(from: helper1PIDs)
        let helperLogDeadline = ContinuousClock.now.advanced(by: .seconds(2))
        while h1PIDsAfter.count < 2 && .now < helperLogDeadline {
            try await Task.sleep(for: .milliseconds(5))
            h1PIDsAfter = (try? readPIDs(from: helper1PIDs)) ?? h1PIDsAfter
        }
        try require(b1PIDsAfter.count == 2 && b1PIDsAfter[1] != b1PIDsAfter[0] && isProcessAlive(b1PIDsAfter[1]),
                    "retryStartup() did not start a fresh backend process")
        try require(h1PIDsAfter.count == 2 && h1PIDsAfter[1] == replacementHelperPID && isProcessAlive(h1PIDsAfter[1]),
                    "retryStartup() did not start a fresh helper process")
        await shutdownHost(host1)

        // Case 2: Parallel AudioHelper crashes AND bootBackend() also fails.
        // Catch must clear bridgeFailed so retryStartup() -> reconnectHost() still recovers cleanly.
        let backend2 = dir.appendingPathComponent("backend2.sh")
        let helper2 = dir.appendingPathComponent("helper2.sh")
        let backend2PIDs = dir.appendingPathComponent("backend2.pids")
        let helper2PIDs = dir.appendingPathComponent("helper2.pids")
        let helper2Crashed = dir.appendingPathComponent("helper2.crashed")
        let backend2FailedOnce = dir.appendingPathComponent("backend2.failed_once")
        try writeExecutableScript(backend2, body: """
        #!/bin/sh
        if [ "$1" = "init" ]; then
          exit 0
        fi
        echo "$$" >> "\(backend2PIDs.path)"
        if [ ! -f "\(backend2FailedOnce.path)" ]; then
          i=0
          while [ ! -f "\(helper2Crashed.path)" ] && [ "$i" -lt 300 ]; do
            sleep 0.01
            i=$((i + 1))
          done
          sleep 0.05
          touch "\(backend2FailedOnce.path)"
          exit 1
        fi
        printf '{"type":"ready","port":18766,"owner_token":"fixture-owner","agent_token":"fixture-agent","speech_token":"fixture-speech"}\\n'
        exec /bin/sleep 30
        """)
        try writeExecutableScript(helper2, body: """
        #!/bin/sh
        echo "$$" >> "\(helper2PIDs.path)"
        if [ ! -f "\(helper2Crashed.path)" ]; then
          sleep 0.02
          touch "\(helper2Crashed.path)"
          exit 43
        fi
        exec /bin/cat
        """)

        let host2 = makeStubHost(backend: backend2, helper: helper2)
        await host2.performInitialStartup()
        try require(host2.backend == nil && host2.helper == nil && host2.port == 0,
                    "dual startup failure did not clear backend/helper state")
        try require(!host2.bridgeFailed && host2.startupFailed && !host2.hostReady && host2.canReconnectBackend,
                    "dual startup failure left bridgeFailed=true or blocked retry")
        let b2PIDsInitial = try readPIDs(from: backend2PIDs)
        let h2PIDsInitial = try readPIDs(from: helper2PIDs)
        try require(b2PIDsInitial.count == 1 && !isProcessAlive(b2PIDsInitial[0]) &&
                    h2PIDsInitial.count == 1 && !isProcessAlive(h2PIDsInitial[0]),
                    "dual startup failure left orphan processes running")
        host2.retryStartup()
        try require(host2.recoveryInProgress, "retryStartup() after dual failure did not start reconnectHost()")
        let retry2Deadline = ContinuousClock.now.advanced(by: .seconds(5))
        while host2.recoveryInProgress && .now < retry2Deadline {
            try await Task.sleep(for: .milliseconds(10))
        }
        try require(!host2.recoveryInProgress && !host2.startupFailed && !host2.bridgeFailed &&
                    host2.hostReady && host2.port == 18766,
                    "retryStartup() after dual failure did not recover cleanly")
        await shutdownHost(host2)

        // Case 3: bootBackend() succeeds while concurrent launchHelper() throws synchronously
        // (helperLaunchedConcurrently == false). Catch must still tear down the running backend.
        let backend3 = dir.appendingPathComponent("backend3.sh")
        let backend3PIDs = dir.appendingPathComponent("backend3.pids")
        let missingHelper = dir.appendingPathComponent("nonexistent-helper")
        try writeExecutableScript(backend3, body: """
        #!/bin/sh
        if [ "$1" = "init" ]; then
          exit 0
        fi
        echo "$$" >> "\(backend3PIDs.path)"
        printf '{"type":"ready","port":18767,"owner_token":"fixture-owner","agent_token":"fixture-agent","speech_token":"fixture-speech"}\\n'
        exec /bin/sleep 30
        """)
        let host3 = makeStubHost(backend: backend3, helper: missingHelper)
        await host3.performInitialStartup()
        let b3PIDsInitial = try readPIDs(from: backend3PIDs)
        try require(b3PIDsInitial.count == 1 && !isProcessAlive(b3PIDsInitial[0]),
                    "synchronous helper launch failure orphaned backend PID \(b3PIDsInitial)")
        try require(host3.backend == nil && host3.port == 0 && !host3.bridgeFailed && host3.canReconnectBackend,
                    "synchronous helper launch failure left backend/bridge state dirty")
        host3.helperExecutableOverride = helper1
        host3.retryStartup()
        let retry3Deadline = ContinuousClock.now.advanced(by: .seconds(5))
        while host3.recoveryInProgress && .now < retry3Deadline {
            try await Task.sleep(for: .milliseconds(10))
        }
        try require(!host3.recoveryInProgress && !host3.startupFailed && !host3.bridgeFailed &&
                    host3.hostReady && host3.port == 18767,
                    "retryStartup() after synchronous helper launch failure did not recover cleanly")
        await shutdownHost(host3)

        print("Parallel startup failure recovery passed: helper crash during bootBackend (backend ok/fail) and sync helper launch error terminate both backend & helper (0 orphans), clear bridgeFailed, preserve canReconnectBackend, and retryStartup() recovers cleanly.")
    }
}

/// Exercise the actual verified Unix socket and decode only synthetic fixture PCM.
private final class FixtureSpeakerSocket {
    let target: SpeakerLiveTrackTarget
    private var listener: Int32 = -1
    private var client: Int32 = -1

    init(_ source: AudioSourceKind, ready: Bool = true) throws {
        let name = "vera-" + UUID().uuidString.prefix(16)
        let path = FileManager.default.temporaryDirectory.appendingPathComponent(name).path
        target = .init(source: source, socketPath: path, workerPID: getpid())
        if ready { try start() }
    }

    func start() throws { listener = try SpeakerLiveSocket.listen(path: target.socketPath) }

    func closeClient() {
        if client >= 0 { Darwin.close(client); client = -1 }
    }

    private func readable(_ fd: Int32, wait: Int32) -> Bool {
        var pfd = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
        return poll(&pfd, 1, wait) > 0 && pfd.revents & Int16(POLLIN) != 0
    }

    var hasConnection: Bool { readable(listener, wait: 0) }

    var disconnected: Bool {
        var byte: UInt8 = 0
        return client >= 0 && recv(client, &byte, 1, MSG_PEEK | MSG_DONTWAIT) == 0
    }

    var hasSamples: Bool {
        if client < 0 && hasConnection { client = Darwin.accept(listener, nil, nil) }
        var byte: UInt8 = 0
        return client >= 0 && recv(client, &byte, 1, MSG_PEEK | MSG_DONTWAIT) > 0
    }

    private func read(_ count: Int) throws -> Data {
        var data = Data(count: count)
        try data.withUnsafeMutableBytes { bytes in
            var position = 0
            while position < count {
                guard readable(client, wait: 1500) else { throw DesktopError(message: "Missing speaker PCM") }
                let n = Darwin.read(client, bytes.baseAddress!.advanced(by: position), count - position)
                guard n > 0 else { throw DesktopError(message: "Truncated speaker PCM") }
                position += n
            }
        }
        return data
    }

    func packet() throws -> (start: UInt64, samples: [Float]) {
        if client < 0 {
            guard readable(listener, wait: 1500) else { throw DesktopError(message: "No speaker connection") }
            client = Darwin.accept(listener, nil, nil)
            guard client >= 0 else { throw DesktopError(message: "Speaker accept failed") }
        }
        let header = try read(16)
        let start = header.withUnsafeBytes { $0.loadUnaligned(fromByteOffset: 4, as: UInt64.self).littleEndian }
        let count = header.withUnsafeBytes { Int($0.loadUnaligned(fromByteOffset: 12, as: UInt32.self).littleEndian) }
        precondition(header.withUnsafeBytes { $0.loadUnaligned(as: UInt32.self).littleEndian } == SpeakerLiveSocket.magic)
        precondition((1...SpeakerLiveSocket.maxPacketSamples).contains(count))
        let data = try read(count * MemoryLayout<Float>.size)
        return (start, data.withUnsafeBytes { Array($0.bindMemory(to: Float.self)) })
    }

    func rawHeader() throws -> (magic: UInt32, start: UInt64, count: Int) {
        if client < 0 {
            guard readable(listener, wait: 1500) else { throw DesktopError(message: "No speaker connection") }
            client = Darwin.accept(listener, nil, nil)
            guard client >= 0 else { throw DesktopError(message: "Speaker accept failed") }
        }
        let header = try read(16)
        let magic = header.withUnsafeBytes { $0.loadUnaligned(as: UInt32.self).littleEndian }
        let start = header.withUnsafeBytes { $0.loadUnaligned(fromByteOffset: 4, as: UInt64.self).littleEndian }
        let count = header.withUnsafeBytes { Int($0.loadUnaligned(fromByteOffset: 12, as: UInt32.self).littleEndian) }
        return (magic, start, count)
    }

    deinit {
        if client >= 0 { Darwin.close(client) }
        if listener >= 0 {
            Darwin.close(listener)
            unlink(target.socketPath)
        }
    }
}

private func speakerPCM(_ value: Float, frames: Int, rate: Double = 16_000,
                        interleaved: Bool = false) -> AVAudioPCMBuffer {
    let fmt = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: rate, channels: interleaved ? 2 : 1,
                            interleaved: interleaved)!
    let buffer = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: AVAudioFrameCount(frames))!
    buffer.frameLength = buffer.frameCapacity
    buffer.floatChannelData![0].initialize(repeating: value, count: frames * Int(fmt.channelCount))
    return buffer
}

@MainActor private let fixtureHelperSource = FixtureQuitAudioSource()

// Exercise the next recording after an interrupted round with the same core.
// A nonempty file on one channel cannot stand in for the other channel.
@MainActor
private func verifyReopenedTracks() async throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
    defer { try? FileManager.default.removeItem(at: root) }
    let mic = FixtureQuitAudioSource(), system = FixtureQuitAudioSource()
    let core = AudioCore(makeSource: { kind, _ in kind == .microphone ? mic : system },
                         requestMicrophoneAccess: { true })
    let tracks: [(AudioSourceKind, FixtureQuitAudioSource, Float)] = [
        (.system, system, 0.25), (.microphone, mic, -0.5)
    ]
    var receipts = [AudioEvent]()
    core.onEvent = { if $0.type == "audio.recording" { receipts.append($0) } }
    let missingTracks: [AudioSourceKind?] = [.system, nil, .microphone, nil]
    for missing in missingTracks {
        let epoch = UUID().uuidString
        receipts.removeAll()
        try await core.start(.init(meetingID: "fixture-" + epoch, sources: [.system, .microphone],
                                   transcribe: false, recordingDirectory: root, captureEpoch: epoch))
        for (kind, source, marker) in tracks where kind != missing {
            for value in [marker, 0, -marker] {
                source.onAudio?(speakerPCM(value, frames: 320))
            }
        }
        await core.stop()
        precondition(receipts.count == tracks.count)
        for (kind, _, marker) in tracks {
            let event = receipts.first { $0.source == kind && $0.captureEpoch == epoch }
            let url = try CaptureRecording.fileURL(directory: root, epoch: epoch, source: kind)
            if kind == missing {
                precondition(event?.state == "missing" && event?.framesReceived == 0 &&
                             !FileManager.default.fileExists(atPath: url.path))
                continue
            }
            precondition(event?.state == "saved" && event?.framesReceived == 960)
            let file = try AVAudioFile(forReading: url)
            let buffer = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: 960)!
            try file.read(into: buffer)
            precondition(file.length == 960 && buffer.frameLength == 960)
            let samples = buffer.floatChannelData![0]
            for i in 0..<960 {
                precondition(samples[i] == (i < 320 ? marker : i < 640 ? 0 : -marker))
            }
        }
    }
    print("Both tracks verified independently after each single-source gap, including normal silence.")
}

@MainActor
private func verifyCaptureBoundaries() async throws {
    var failures: [String] = []
    let sid = "ls_1_0123456789ab"
    for conflict in [#"{"command":"start","meeting_id":"rejected","capture_epoch":"other"}"#,
                     #"{"command":"start","meeting_id":"rejected"}"#] {
        let host = Host()
        var rejected = false
        let forward = host.core.onEvent
        host.core.onEvent = { event in
            if event.code == "start_rejected" && event.captureEpoch == "active" { rejected = true }
            forward?(event)
        }
        let socket = try FixtureSpeakerSocket(.system)
        let command: [String: Any] = ["command": "start", "meeting_id": "fixture", "capture_epoch": "active",
            "speaker_session_id": sid, "speaker_prebuffer_enabled": true,
            "speaker_tracks": [["source": "system", "socket_path": socket.target.socketPath, "worker_pid": getpid()]]]
        host.dispatch(String(decoding: try JSONSerialization.data(withJSONObject: command), as: UTF8.self))
        await host.startTask?.value
        fixtureHelperSource.onAudio?(speakerPCM(0.5, frames: 320))
        try await waitForSpeakerFixture { socket.hasSamples }
        let first = try socket.packet()
        precondition(first.samples == Array(repeating: 0.5, count: 320))
        host.dispatch(conflict)
        await host.startTask?.value
        precondition(rejected && host.core.state == "running")
        host.dispatch(#"{"command":"speaker_stop","capture_epoch":"active","speaker_session_id":"ls_1_0123456789ab"}"#)
        fixtureHelperSource.onAudio?(speakerPCM(-0.75, frames: 320))
        try await waitForSpeakerFixture { socket.disconnected || socket.hasSamples }
        if socket.hasSamples { failures.append("stop ignored after " + conflict) }
        await host.shutdown()
    }

    var now: UInt64 = 20_000_000_000
    let relay = ConsentGatedSpeakerRelay(clock: { now })
    relay.arm(sessionID: sid, authorizedStartFrameSourceRate: 0, sourceSampleRate: 16_000)
    now += 10_000_000
    let impossible = speakerPCM(0.5, frames: 1600)
    for i in 0..<1440 { impossible.floatChannelData![0][i] = -0.75 }
    relay.enqueue(relay.capturePacket(impossible, bufferStartNs: now, usesDeviceClock: true), startFrameSourceRate: 0)
    if relay.syncBufferedSummaryForTesting().sampleCount != 0 { failures.append("future samples accepted") }
    relay.close()

    let mic = FixtureQuitAudioSource(), system = FixtureQuitAudioSource()
    let core = AudioCore(makeSource: { kind, _ in kind == .microphone ? mic : system }, requestMicrophoneAccess: { true })
    try await core.start(.init(meetingID: "fixture", sources: [.system, .microphone], transcribe: false,
                               captureEpoch: "active", speakerPrebufferEnabled: true, speakerSessionID: "provisional"))
    let slow = try FixtureSpeakerSocket(.system, ready: false), fast = try FixtureSpeakerSocket(.microphone)
    if core.attachSpeakerProcessing(epoch: "active", sessionID: "provisional", targets: [slow.target]) {
        failures.append("provisional session accepted")
    }
    precondition(core.armSpeakerProcessing(epoch: "active", sessionID: sid) != nil)
    var receipts: [[String]] = []
    core.onSpeakerAttached = { _, _, _, sources in receipts.append(sources) }
    func attach(_ socket: FixtureSpeakerSocket) {
        precondition(core.attachSpeakerProcessing(epoch: "active", sessionID: sid, targets: [socket.target]))
    }
    attach(slow)
    attach(fast)
    try await waitForSpeakerFixture { receipts.first == ["microphone"] }
    try slow.start()
    try await waitForSpeakerFixture { slow.hasConnection && fast.hasConnection }
    mic.onAudio?(speakerPCM(0.25, frames: 320))
    system.onAudio?(speakerPCM(0.5, frames: 320))
    try await waitForSpeakerFixture { fast.hasSamples && slow.hasSamples }
    let micPacket = try fast.packet(), systemPacket = try slow.packet()
    precondition(micPacket.samples.count == 320 && systemPacket.samples.count == 320)
    do { try await waitForSpeakerFixture { receipts.last == ["microphone", "system"] } }
    catch { failures.append("missing cumulative receipt") }
    let replacement = try FixtureSpeakerSocket(.system)
    let count = receipts.count
    attach(replacement)
    try await waitForSpeakerFixture { receipts.count > count }
    system.onAudio?(speakerPCM(0.125, frames: 320))
    if replacement.hasConnection {
        try await waitForSpeakerFixture { replacement.hasSamples }
        let packet = try replacement.packet()
        precondition(packet.samples == Array(repeating: 0.125, count: 320))
        precondition(receipts.last == ["microphone", "system"])
        try await waitForSpeakerFixture { slow.disconnected }
        let beforeRetry = receipts.count
        attach(replacement)
        try await waitForSpeakerFixture { receipts.count > beforeRetry }
        precondition(!replacement.hasConnection && !replacement.disconnected)
        let wrongPID = SpeakerLiveTrackTarget(source: .system, socketPath: replacement.target.socketPath,
                                              workerPID: getpid() + 1)
        let beforeMismatch = receipts.count
        precondition(core.attachSpeakerProcessing(epoch: "active", sessionID: sid, targets: [wrongPID]))
        try await waitForSpeakerFixture { receipts.count > beforeMismatch && replacement.disconnected }
        precondition(receipts.last == ["microphone"])
    } else {
        failures.append("replacement disconnected")
        try await waitForSpeakerFixture { slow.hasSamples || slow.disconnected }
    }
    await core.stop()
    if slow.hasSamples { failures.append("old endpoint received replacement PCM") }
    guard failures.isEmpty else { throw DesktopError(message: failures.joined(separator: ", ")) }
    print("Capture start conflicts, callback duration, registered sessions, concurrent tracks and replacement passed.")
}

private func verifySpeakerResampling() throws {
    func waveform(rate: Int, oldValue: Float, byTime: Bool) throws -> [Float] {
        var now: UInt64 = 20_000_000_000
        let relay = ConsentGatedSpeakerRelay(clock: { now })
        defer { relay.close() }
        let sid = "ls_7_0123456789ab"
        let start = UInt64(19 * rate)
        // Exercise each lower bound independently. With the explicit frame
        // bound disabled, only the clock can exclude the unauthorized second.
        relay.arm(sessionID: sid, authorizedStartFrameSourceRate: byTime ? start : UInt64(20 * rate),
                  sourceSampleRate: Double(rate))
        let source = speakerPCM(0.5, frames: rate * 2, rate: Double(rate), interleaved: rate == 48_000)
        let oldSamples = rate * Int(source.format.channelCount)
        for i in 0..<oldSamples { source.floatChannelData![0][i] = oldValue }
        now = 21_000_000_000
        let packet = relay.capturePacket(source, bufferStartNs: byTime ? 19_000_000_000 : nil,
                                         usesDeviceClock: byTime)
        relay.enqueue(packet, startFrameSourceRate: start)
        // A discontinuity closes the resampler's first run. Read the actual
        // filter tail too, without filling the missing second after it.
        relay.enqueue(speakerPCM(0.25, frames: 512, rate: Double(rate), interleaved: rate == 48_000),
                      startFrameSourceRate: UInt64(22 * rate), sourceSampleRate: Double(rate))
        let socket = try FixtureSpeakerSocket(.system)
        precondition(relay.attach(sessionID: sid, target: socket.target))
        var samples: [Float] = []
        while samples.count < 16_000 {
            let next = try socket.packet()
            precondition(next.start == 320_000 + UInt64(samples.count))
            samples.append(contentsOf: next.samples)
        }
        let afterGap = try socket.packet()
        precondition(samples.count == 16_000 && afterGap.start == 352_000)
        return samples
    }

    for rate in [44_100, 48_000] {
        let first = try waveform(rate: rate, oldValue: -0.75, byTime: false)
        let second = try waveform(rate: rate, oldValue: 0.875, byTime: true)
        precondition(first == second && first[8_000] > 0.49, "Old samples affected resampling at \(rate)")
        print("Speaker waveform \(rate) Hz passed, \(first.count) retained samples, 0 differences.")
    }

    var now: UInt64 = 19_900_000_000
    let relay = ConsentGatedSpeakerRelay(clock: { now })
    let sid = "ls_8_0123456789ab"
    relay.arm(sessionID: sid, authorizedStartFrameSourceRate: 0, sourceSampleRate: 16_000)
    let old = speakerPCM(-0.75, frames: 1_600)
    let start = now
    now = 20_000_000_000
    let previous = relay.capturePacket(old, bufferStartNs: start, usesDeviceClock: true)
    let missing = try FixtureSpeakerSocket(.system, ready: false)
    precondition(relay.attach(sessionID: sid, target: missing.target))
    relay.revoke(sessionID: sid)
    relay.arm(sessionID: sid, authorizedStartFrameSourceRate: 0, sourceSampleRate: 16_000)
    try missing.start()
    relay.enqueue(previous, startFrameSourceRate: 320_000)
    for startNs: UInt64? in [nil, 0, 18_000_000_000, 20_000_000_001] {
        let uncertain = relay.capturePacket(old, bufferStartNs: startNs, usesDeviceClock: true)
        relay.enqueue(uncertain, startFrameSourceRate: 320_000)
    }
    precondition(relay.syncBufferedSummaryForTesting().sampleCount == 0)
    let fresh = speakerPCM(0.5, frames: 1_600)
    fresh.floatChannelData![0][0] = -0.75
    now = 20_100_000_000
    let packet = relay.capturePacket(fresh, bufferStartNs: 19_999_999_999, usesDeviceClock: true)
    relay.enqueue(packet, startFrameSourceRate: 320_000)
    let socket = try FixtureSpeakerSocket(.system)
    precondition(relay.attach(sessionID: sid, target: socket.target))
    let wave = try socket.packet()
    precondition(!missing.hasConnection && wave.start == 320_001 && wave.samples.count == 1_599)
    precondition(wave.samples.allSatisfy { $0 == 0.5 })
    relay.close()
}

private func verifyConsentGatedSpeakerRelay() throws {
    let relay = ConsentGatedSpeakerRelay()
    // 1. Disarmed by default: zero buffering when OFF (G3).
    relay.enqueue(speakerPCM(0.25, frames: 1600), startFrameSourceRate: 0, sourceSampleRate: 16_000)
    let offState = relay.syncBufferedSummaryForTesting()
    precondition(!offState.armed && offState.sampleCount == 0, "Disarmed relay must never buffer audio")

    // 2. Arm at frame 320_000 (20s): pre-20s frames dropped, >= 20s frames buffered (No Look-Behind).
    let authFloor = relay.arm(sessionID: "ls_9_0123456789ab", authorizedStartFrameSourceRate: 320_000, sourceSampleRate: 16_000)
    precondition(authFloor == 320_000)
    for start: UInt64 in [192_000, 288_000] {
        relay.enqueue(speakerPCM(-0.75, frames: start == 192_000 ? 16_000 : 1_600),
                      startFrameSourceRate: start, sourceSampleRate: 16_000)
        let old = relay.syncBufferedSummaryForTesting()
        guard old.sampleCount == 0 else {
            throw DesktopError(message: "Retained \(old.sampleCount) frames from unauthorized packet at \(start)")
        }
    }
    let crossing = speakerPCM(0.50, frames: 32_000)
    for i in 0..<16_000 { crossing.floatChannelData![0][i] = -0.75 }
    relay.enqueue(crossing, startFrameSourceRate: 304_000, sourceSampleRate: 16_000)
    let armedState = relay.syncBufferedSummaryForTesting()
    precondition(armedState.armed && armedState.sampleCount == 16_000 && armedState.minStartFrame == 320_000,
                 "Armed relay leaked pre-authorization frames: \(armedState)")

    let overlap = speakerPCM(0.25, frames: 2_000)
    for i in 0..<1_000 { overlap.floatChannelData![0][i] = -0.75 }
    relay.enqueue(overlap, startFrameSourceRate: 335_000, sourceSampleRate: 16_000)
    relay.enqueue(speakerPCM(0.125, frames: 800), startFrameSourceRate: 340_000, sourceSampleRate: 16_000)
    let socket = try FixtureSpeakerSocket(.system)
    precondition(relay.attach(sessionID: "ls_9_0123456789ab", target: socket.target))
    let first = try socket.packet(), second = try socket.packet(), third = try socket.packet()
    precondition(first.start == 320_000 && first.samples.count == 16_000 && first.samples.allSatisfy { $0 == 0.5 })
    precondition(second.start == 336_000 && second.samples.count == 1_000 && second.samples.allSatisfy { $0 == 0.25 })
    precondition(third.start == 340_000 && third.samples.count == 800)

    // 3. Wrong session revoke does not drop active session; matching revoke zeroes and deallocates immediately.
    relay.arm(sessionID: "ls_9_0123456789ab", authorizedStartFrameSourceRate: 0, sourceSampleRate: 16_000)
    relay.enqueue(speakerPCM(0.25, frames: 1600), startFrameSourceRate: 0, sourceSampleRate: 16_000)
    precondition(relay.syncBufferedSummaryForTesting().sampleCount == 1600)
    relay.revoke(sessionID: "ls_10_0123456789ab")
    precondition(relay.syncBufferedSummaryForTesting().armed)
    relay.revoke(sessionID: "ls_9_0123456789ab")
    let revokedState = relay.syncBufferedSummaryForTesting()
    precondition(!revokedState.armed && revokedState.sampleCount == 0 && revokedState.minStartFrame == nil,
                 "Revoked relay did not zero/clear pre-buffer")

    // 4. Large prebuffer (>256 KiB socket buffer) flushes cleanly even when peer delays draining 60 ms
    // (> old 20 ms EAGAIN timeout), and stays attached for subsequent live packets.
    let burstSession = "ls_11_0123456789ab"
    relay.arm(sessionID: burstSession, authorizedStartFrameSourceRate: 0, sourceSampleRate: 16_000)
    let chunkCount = 10
    let chunkFrames = 8_000
    for idx in 0..<chunkCount {
        relay.enqueue(speakerPCM(Float(idx + 1) * 0.05, frames: chunkFrames),
                      startFrameSourceRate: UInt64(idx * chunkFrames), sourceSampleRate: 16_000)
    }
    let preBurstState = relay.syncBufferedSummaryForTesting()
    precondition(preBurstState.armed && preBurstState.sampleCount == chunkCount * chunkFrames,
                 "Expected \(chunkCount * chunkFrames) buffered samples before attach, got \(preBurstState)")
    let slowSocket = try FixtureSpeakerSocket(.system)
    let readerDone = DispatchSemaphore(value: 0)
    var readError: Error?
    var receivedPackets: [(start: UInt64, count: Int, first: Float)] = []
    DispatchQueue.global(qos: .userInitiated).async {
        defer { readerDone.signal() }
        // Delay accepting/draining by 60 ms to force EAGAIN backpressure beyond the legacy 20 ms cliff.
        Thread.sleep(forTimeInterval: 0.06)
        do {
            for _ in 0..<(chunkCount + 1) {
                let pkt = try slowSocket.packet()
                receivedPackets.append((pkt.start, pkt.samples.count, pkt.samples.first ?? -1))
            }
        } catch {
            readError = error
        }
    }
    precondition(relay.attach(sessionID: burstSession, target: slowSocket.target),
                 "Large prebuffer attach must survive 60 ms reader stall without dropping")
    // Verify socket remained attached for post-attach live audio.
    relay.enqueue(speakerPCM(0.95, frames: 1_600),
                  startFrameSourceRate: UInt64(chunkCount * chunkFrames), sourceSampleRate: 16_000)
    precondition(readerDone.wait(timeout: .now() + .seconds(3)) == .success, "Delayed reader timed out")
    if let readError { throw readError }
    precondition(receivedPackets.count == chunkCount + 1, "Expected \(chunkCount + 1) packets, got \(receivedPackets.count)")
    for idx in 0..<chunkCount {
        precondition(receivedPackets[idx].start == UInt64(idx * chunkFrames) && receivedPackets[idx].count == chunkFrames,
                     "Prebuffer packet \(idx) mismatch: \(receivedPackets[idx])")
    }
    let liveTail = receivedPackets[chunkCount]
    precondition(liveTail.start == UInt64(chunkCount * chunkFrames) && liveTail.count == 1_600 && abs(liveTail.first - 0.95) < 0.001,
                 "Post-attach live packet mismatch: \(liveTail)")

    // 5. Steady-state peer disconnect must invoke onDisconnect so host can retry or degrade (NEW-03).
    let disconnectSem = DispatchSemaphore(value: 0)
    final class DisconnectedBox: @unchecked Sendable { var sessionID: String? }
    let disconnected = DisconnectedBox()
    relay.setOnDisconnect { sid in
        disconnected.sessionID = sid
        disconnectSem.signal()
    }
    slowSocket.closeClient()
    for extra in 1...4 {
        relay.enqueue(speakerPCM(0.75, frames: 1_600),
                      startFrameSourceRate: UInt64(chunkCount * chunkFrames + extra * 1_600),
                      sourceSampleRate: 16_000)
    }
    precondition(disconnectSem.wait(timeout: .now() + .seconds(2)) == .success && disconnected.sessionID == burstSession,
                 "Steady-state disconnect must trigger onDisconnect for active session")
    precondition(!relay.isAttached(sessionID: burstSession), "Relay must clear attached state after steady-state disconnect")
    relay.close()
    print("ConsentGatedSpeakerRelay passed: default-off zero-buffer, arm at 20s drops 12-20s look-behind, session-scoped revoke zeroes buffer, 320 KB delayed-reader prebuffer flush, steady-state onDisconnect.")
}

@MainActor
private func waitForSpeakerFixture(_ condition: () -> Bool) async throws {
    let deadline = ContinuousClock.now + .seconds(3)
    while !condition() {
        guard ContinuousClock.now < deadline else { throw DesktopError(message: "Speaker fixture timed out") }
        try await Task.sleep(for: .milliseconds(5))
    }
}

@MainActor
private func verifySpeakerBackpressure() async throws {
    let source = FixtureQuitAudioSource()
    let core = AudioCore(makeSource: { _, _ in source })
    let sid = "ls_2_0123456789ab"
    let socket = try FixtureSpeakerSocket(.system)
    var receipts: [[String]] = []
    core.onSpeakerAttached = { _, _, _, sources in receipts.append(sources) }
    var recorded: UInt64 = 0
    core.onEvent = { event in
        if event.type == "audio.level" { recorded = event.framesReceived ?? 0 }
        precondition(event.type != "audio.gap" && event.type != "audio.error")
    }
    try await core.start(.init(meetingID: "fixture", sources: [.system], transcribe: false,
                               captureEpoch: "slow", speakerLiveTargets: [socket.target],
                               speakerPrebufferEnabled: true, speakerSessionID: sid))
    try await waitForSpeakerFixture { receipts.last == ["system"] }
    // Stall the verified peer after a successful attachment. Main capture must keep advancing.
    let block = speakerPCM(0, frames: 16_000)
    // Keep the peer stalled for all 12 seconds of PCM, but let capture
    // consume each burst so this exercises speaker backpressure alone.
    for batch in 1...4 {
        for _ in 0..<3 { source.onAudio?(block) }
        let expected = UInt64(batch * 48_000)
        try await waitForSpeakerFixture { core.reportStatus(); return recorded == expected }
    }
    try await waitForSpeakerFixture { receipts.last == [] }
    precondition(core.state == "running")
    core.revokeSpeakerProcessing(epoch: "slow", sessionID: sid)
    let replacement = try FixtureSpeakerSocket(.system)
    precondition(!core.attachSpeakerProcessing(epoch: "slow", sessionID: sid, targets: [replacement.target]))
    await core.stop()
    precondition(!replacement.hasConnection)

    // Verify graceful stop drains authorized PCM and emits the zero-sample VSPK EOF marker.
    let gracefulSource = FixtureQuitAudioSource()
    let gracefulCore = AudioCore(makeSource: { _, _ in gracefulSource })
    let gracefulSocket = try FixtureSpeakerSocket(.system)
    var gracefulAttached = false
    gracefulCore.onSpeakerAttached = { _, _, _, sources in
        if sources == ["system"] { gracefulAttached = true }
    }
    var gracefulFrames: UInt64 = 0
    gracefulCore.onEvent = { event in
        if event.type == "audio.level" { gracefulFrames = event.framesReceived ?? 0 }
    }
    try await gracefulCore.start(.init(meetingID: "fixture", sources: [.system], transcribe: false,
                                       captureEpoch: "graceful-eof", speakerLiveTargets: [gracefulSocket.target],
                                       speakerPrebufferEnabled: true, speakerSessionID: "ls_12_0123456789ab"))
    try await waitForSpeakerFixture { gracefulAttached }
    gracefulSource.onAudio?(speakerPCM(0.25, frames: 320))
    try await waitForSpeakerFixture { gracefulCore.reportStatus(); return gracefulFrames == 320 }
    let livePkt = try gracefulSocket.packet()
    precondition(livePkt.start == 0 && livePkt.samples.count == 320)
    await gracefulCore.stop(graceful: true)
    let eofHdr = try gracefulSocket.rawHeader()
    precondition(eofHdr.magic == SpeakerLiveSocket.magic && eofHdr.start == 320 && eofHdr.count == 0,
                 "Graceful stop must emit zero-sample VSPK end-of-input marker, got \(eofHdr)")
    print("Speaker backpressure reported after attach, full capture continued, revoke blocked retry, and graceful VSPK EOF marker verified.")
}

extension DesktopController {
    @MainActor static func verifyHostAuditContracts() async throws {
        let fakeHome = URL(fileURLWithPath: "/tmp/synthetic-home", isDirectory: true)
        let fakeAppSupport = fakeHome.appendingPathComponent("Library/Application Support", isDirectory: true)

        // 1. Workspace & model isolation matrix: unsigned builds always isolate (bypass env removed; half-config isolated)
        let unsignedDefault = VeraWorkspaceIsolation.resolveWorkspaceDirectories(
            environment: [:], hasTeamID: false, uid: 501, homeDirectory: fakeHome, createUnsignedDirectories: false
        )
        precondition(unsignedDefault.stateDirectoryIsCustom
                     && unsignedDefault.outputRootIsCustom
                     && unsignedDefault.isUnsignedFallback
                     && unsignedDefault.stateDirectory.path.hasPrefix("/private/tmp/vera-unsigned-501")
                     && unsignedDefault.outputRoot.path.hasPrefix("/private/tmp/vera-unsigned-501"),
                     "Unsigned ad-hoc build without overrides must isolate away from ~/Library/Application Support/ZSJH: \(unsignedDefault)")

        let legacyBypassAttempt = VeraWorkspaceIsolation.resolveWorkspaceDirectories(
            environment: ["VERA_ALLOW_UNSIGNED_DEFAULT_WORKSPACE": "1"],
            hasTeamID: false, uid: 501, homeDirectory: fakeHome, createUnsignedDirectories: false
        )
        precondition(legacyBypassAttempt.stateDirectoryIsCustom
                     && legacyBypassAttempt.outputRootIsCustom
                     && legacyBypassAttempt.isUnsignedFallback
                     && legacyBypassAttempt.stateDirectory.path.hasPrefix("/private/tmp/vera-unsigned-501")
                     && legacyBypassAttempt.outputRoot.path.hasPrefix("/private/tmp/vera-unsigned-501"),
                     "Removed VERA_ALLOW_UNSIGNED_DEFAULT_WORKSPACE=1 must never unlock production paths for unsigned builds: \(legacyBypassAttempt)")

        let halfStateOnly = VeraWorkspaceIsolation.resolveWorkspaceDirectories(
            environment: ["VERA_WORKBENCH_STATE_DIR": "/tmp/custom-only-state"],
            hasTeamID: false, uid: 501, homeDirectory: fakeHome, createUnsignedDirectories: false
        )
        precondition(halfStateOnly.stateDirectoryIsCustom
                     && halfStateOnly.outputRootIsCustom
                     && halfStateOnly.isUnsignedFallback
                     && halfStateOnly.stateDirectory.path == "/tmp/custom-only-state"
                     && halfStateOnly.outputRoot.path == "/private/tmp/vera-unsigned-501/Meetings",
                     "Unsigned build with only VERA_WORKBENCH_STATE_DIR must still isolate outputRoot: \(halfStateOnly)")

        let halfOutputOnly = VeraWorkspaceIsolation.resolveWorkspaceDirectories(
            environment: ["VERA_WORKBENCH_OUTPUT_ROOT": "/tmp/custom-only-output"],
            hasTeamID: false, uid: 501, homeDirectory: fakeHome, createUnsignedDirectories: false
        )
        precondition(halfOutputOnly.stateDirectoryIsCustom
                     && halfOutputOnly.outputRootIsCustom
                     && halfOutputOnly.isUnsignedFallback
                     && halfOutputOnly.outputRoot.path == "/tmp/custom-only-output"
                     && halfOutputOnly.stateDirectory.path == "/private/tmp/vera-unsigned-501/Workbench",
                     "Unsigned build with only VERA_WORKBENCH_OUTPUT_ROOT must still isolate stateDirectory: \(halfOutputOnly)")

        let unsignedModels = VeraWorkspaceIsolation.resolveSpeakerModelsDirectory(
            environment: [:], hasTeamID: false, uid: 501, appSupportDirectory: fakeAppSupport, homeDirectory: fakeHome
        )
        let unsignedQwen = VeraWorkspaceIsolation.resolveQwenModelDirectory(
            environment: [:], hasTeamID: false, uid: 501, appSupportDirectory: fakeAppSupport, homeDirectory: fakeHome
        )
        precondition(unsignedModels.isIsolated && unsignedModels.url.path.hasPrefix("/private/tmp/vera-unsigned-501"),
                     "Unsigned speaker models must isolate under unsigned state dir")
        precondition(unsignedQwen.isIsolated && unsignedQwen.url.path.hasPrefix("/private/tmp/vera-unsigned-501"),
                     "Unsigned Qwen models must isolate under unsigned state dir")

        let relativeModelEnv = [
            "VERA_SPEAKER_MODELS_DIR": "relative/speaker-models",
            "VERA_QWEN_MODEL_DIR": "relative/qwen-models",
        ]
        let relSpeaker = VeraWorkspaceIsolation.resolveSpeakerModelsDirectory(
            environment: relativeModelEnv, hasTeamID: true, uid: 501, appSupportDirectory: fakeAppSupport, homeDirectory: fakeHome
        )
        let relQwen = VeraWorkspaceIsolation.resolveQwenModelDirectory(
            environment: relativeModelEnv, hasTeamID: true, uid: 501, appSupportDirectory: fakeAppSupport, homeDirectory: fakeHome
        )
        precondition(!relSpeaker.isIsolated && !relQwen.isIsolated,
                     "Relative VERA_*_MODEL_DIR values must be rejected by resolveExplicitDirectory")

        let signedDefault = VeraWorkspaceIsolation.resolveWorkspaceDirectories(
            environment: [:], hasTeamID: true, uid: 501, homeDirectory: fakeHome, createUnsignedDirectories: false
        )
        precondition(!signedDefault.stateDirectoryIsCustom
                     && !signedDefault.outputRootIsCustom
                     && !signedDefault.isUnsignedFallback
                     && signedDefault.stateDirectory.path == fakeHome.appendingPathComponent("Library/Application Support/ZSJH/Workbench").path
                     && signedDefault.outputRoot.path == fakeHome.appendingPathComponent("Documents/ZSJH/Meetings").path,
                     "Signed build without overrides must use standard user directories")

        let signedCustomEnv = ["VERA_WORKBENCH_STATE_DIR": "/tmp/custom-vera-state"]
        let signedCustomSpeaker = VeraWorkspaceIsolation.resolveSpeakerModelsDirectory(
            environment: signedCustomEnv, hasTeamID: true, uid: 501, appSupportDirectory: fakeAppSupport, homeDirectory: fakeHome
        )
        let signedCustomQwen = VeraWorkspaceIsolation.resolveQwenModelDirectory(
            environment: signedCustomEnv, hasTeamID: true, uid: 501, appSupportDirectory: fakeAppSupport, homeDirectory: fakeHome
        )
        precondition(signedCustomSpeaker.isIsolated && signedCustomSpeaker.url.path.hasPrefix("/tmp/custom-vera-state/Models/"),
                     "Custom VERA_WORKBENCH_STATE_DIR must isolate SpeakerModels")
        precondition(signedCustomQwen.isIsolated && signedCustomQwen.url.path.hasPrefix("/tmp/custom-vera-state/Models/"),
                     "Custom VERA_WORKBENCH_STATE_DIR must isolate Qwen model dir")

        // 1b. Dual-process makeChildEnvironment model directory forwarding & isInstalled() parity
        let tmpRoot = URL(fileURLWithPath: "/private/tmp/vera-hc-" + UUID().uuidString.prefix(8), isDirectory: true)
        try FileManager.default.createDirectory(at: tmpRoot, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        defer { try? FileManager.default.removeItem(at: tmpRoot) }

        let explicitQwenDir = tmpRoot.appendingPathComponent("explicit-qwen", isDirectory: true)
        let explicitSpeakerDir = tmpRoot.appendingPathComponent("explicit-speaker", isDirectory: true)
        let explicitStateDir = tmpRoot.appendingPathComponent("explicit-state", isDirectory: true)
        let explicitOutDir = tmpRoot.appendingPathComponent("explicit-out", isDirectory: true)
        for d in [explicitQwenDir, explicitSpeakerDir, explicitStateDir, explicitOutDir] {
            try FileManager.default.createDirectory(at: d, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            _ = Darwin.chmod(d.path, 0o700)
        }
        // Seed synthetic 1-file Qwen & Speaker models with 0600 receipts
        let qwenPayload = Data("synthetic-qwen-cfg".utf8)
        let qwenHash = SHA256.hash(data: qwenPayload).map { String(format: "%02x", $0) }.joined()
        let qwenFileURL = explicitQwenDir.appendingPathComponent("config.json")
        try qwenPayload.write(to: qwenFileURL)
        _ = Darwin.chmod(qwenFileURL.path, 0o600)
        let qwenReceiptObj: [String: Any] = [
            "repoID": QwenModelManifest.repoID,
            "revision": QwenModelManifest.revision,
            "totalBytes": qwenPayload.count,
            "verifiedAt": 1_700_000_000.0,
            "files": ["config.json": qwenPayload.count],
        ]
        let qwenReceiptURL = explicitQwenDir.appendingPathComponent(QwenModelManifest.receiptFileName)
        try JSONSerialization.data(withJSONObject: qwenReceiptObj).write(to: qwenReceiptURL)
        _ = Darwin.chmod(qwenReceiptURL.path, 0o600)

        let spkPayload = Data("synthetic-spk-meta".utf8)
        let spkHash = SHA256.hash(data: spkPayload).map { String(format: "%02x", $0) }.joined()
        let spkBundleDir = explicitSpeakerDir.appendingPathComponent("FBank.mlmodelc", isDirectory: true)
        try FileManager.default.createDirectory(at: spkBundleDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        _ = Darwin.chmod(spkBundleDir.path, 0o700)
        let spkFileURL = spkBundleDir.appendingPathComponent("metadata.json")
        try spkPayload.write(to: spkFileURL)
        _ = Darwin.chmod(spkFileURL.path, 0o600)
        let spkReceiptObj: [String: Any] = [
            "modelID": SpeakerModelManifest.modelID,
            "lseendRevision": SpeakerModelManifest.lseendRevision,
            "community1Revision": SpeakerModelManifest.community1Revision,
            "totalBytes": spkPayload.count,
            "verifiedAt": 1_700_000_000.0,
            "files": ["FBank.mlmodelc/metadata.json": spkPayload.count],
        ]
        let spkReceiptURL = explicitSpeakerDir.appendingPathComponent(SpeakerModelManifest.receiptFileName)
        try JSONSerialization.data(withJSONObject: spkReceiptObj).write(to: spkReceiptURL)
        _ = Darwin.chmod(spkReceiptURL.path, 0o600)

        // Pass /tmp symlink variant in hostEnv to verify resolvingSymlinksInPath() parity across parent & child
        let symlinkQwenPath = explicitQwenDir.path.replacingOccurrences(of: "/private/tmp/", with: "/tmp/")
        let symlinkSpeakerPath = explicitSpeakerDir.path.replacingOccurrences(of: "/private/tmp/", with: "/tmp/")
        let modelHostEnv: [String: String] = [
            "HOME": fakeHome.path,
            "VERA_QWEN_MODEL_DIR": symlinkQwenPath,
            "VERA_SPEAKER_MODELS_DIR": symlinkSpeakerPath,
            "UNAPPROVED_HOST_MARKER": "dropped",
        ]
        let forwardedChildEnv = Self.makeChildEnvironment(
            hostEnvironment: modelHostEnv,
            stateDirectoryOverride: explicitStateDir,
            outputRootOverride: explicitOutDir
        )
        precondition(forwardedChildEnv["UNAPPROVED_HOST_MARKER"] == nil,
                     "makeChildEnvironment leaked unapproved host variable")
        let parentQwenResolved = VeraWorkspaceIsolation.resolveQwenModelDirectory(
            environment: modelHostEnv, hasTeamID: false, uid: 501, appSupportDirectory: fakeAppSupport, homeDirectory: fakeHome
        )
        let childQwenResolved = VeraWorkspaceIsolation.resolveQwenModelDirectory(
            environment: forwardedChildEnv, hasTeamID: false, uid: 501, appSupportDirectory: fakeAppSupport, homeDirectory: fakeHome
        )
        let parentSpkResolved = VeraWorkspaceIsolation.resolveSpeakerModelsDirectory(
            environment: modelHostEnv, hasTeamID: false, uid: 501, appSupportDirectory: fakeAppSupport, homeDirectory: fakeHome
        )
        let childSpkResolved = VeraWorkspaceIsolation.resolveSpeakerModelsDirectory(
            environment: forwardedChildEnv, hasTeamID: false, uid: 501, appSupportDirectory: fakeAppSupport, homeDirectory: fakeHome
        )
        precondition(parentQwenResolved.url.resolvingSymlinksInPath() == childQwenResolved.url.resolvingSymlinksInPath(),
                     "Parent vs AudioHelper Qwen model path mismatch: \(parentQwenResolved.url) vs \(childQwenResolved.url)")
        precondition(parentSpkResolved.url.resolvingSymlinksInPath() == childSpkResolved.url.resolvingSymlinksInPath(),
                     "Parent vs AudioHelper Speaker model path mismatch: \(parentSpkResolved.url) vs \(childSpkResolved.url)")

        let qwenSpec = [QwenModelFileSpec(name: "config.json", bytes: Int64(qwenPayload.count), sha256: qwenHash)]
        let spkSpec = [SpeakerModelFileSpec(
            localPath: "FBank.mlmodelc/metadata.json",
            repoID: SpeakerModelManifest.community1RepoID,
            revision: SpeakerModelManifest.community1Revision,
            remotePath: "FBank.mlmodelc/metadata.json",
            bytes: Int64(spkPayload.count),
            sha256: spkHash
        )]
        let parentQwenInstalled = await QwenModelManager(storageDirectory: parentQwenResolved.url, files: qwenSpec, sources: []).isInstalled()
        let childQwenInstalled = await QwenModelManager(storageDirectory: childQwenResolved.url, files: qwenSpec, sources: []).isInstalled()
        let parentSpkInstalled = await SpeakerModelManager(storageDirectory: parentSpkResolved.url, files: spkSpec, mirrors: []).isInstalled()
        let childSpkInstalled = await SpeakerModelManager(storageDirectory: childSpkResolved.url, files: spkSpec, mirrors: []).isInstalled()
        precondition(parentQwenInstalled && childQwenInstalled && parentSpkInstalled && childSpkInstalled,
                     "Parent and AudioHelper child must observe identical isInstalled() == true state")

        let relChildEnv = Self.makeChildEnvironment(
            hostEnvironment: relativeModelEnv,
            stateDirectoryOverride: explicitStateDir,
            outputRootOverride: explicitOutDir
        )
        precondition(relChildEnv["VERA_QWEN_MODEL_DIR"] == nil && relChildEnv["VERA_SPEAKER_MODELS_DIR"] == nil,
                     "makeChildEnvironment must not forward relative model directories")

        // 2. Long-timeout transport routing (120s resumeSession vs 3s session)
        precondition(Self.usesLongTimeoutTransport(path: "/internal/live/v2/meetings/m1/audio-import/finish", owner: false, hasBody: true))
        precondition(Self.usesLongTimeoutTransport(path: "/live/v2/meetings/m1/capture/finish", owner: false, hasBody: true))
        precondition(Self.usesLongTimeoutTransport(path: "/live/v2/vaults/native-select", owner: true, hasBody: true))
        precondition(Self.usesLongTimeoutTransport(path: "/internal/live/v2/meetings/m1/audio-import/resume", owner: false, hasBody: true))
        precondition(Self.usesLongTimeoutTransport(path: "/live/v2/meetings/m1/transcript/seg-1", owner: true, hasBody: false))
        precondition(!Self.usesLongTimeoutTransport(path: "/internal/live/v2/meetings/m1/audio-events", owner: false, hasBody: true))
        precondition(!Self.usesLongTimeoutTransport(path: "/live/v2/settings", owner: true, hasBody: false))

        // 3. VERA_MINUTES_V2 candidate-default ON, 4-state precedence, process-level latching & makeBackendEnvironment
        for disabledRaw in ["0", "false", "FALSE", "no", " No "] {
            precondition(Self.isMinutesV2Disabled(disabledRaw), "Expected disabled VERA_MINUTES_V2 for \(disabledRaw)")
        }
        for enabledRaw: String? in [nil, "", "   ", "1", "true", "TRUE", "yes", "2"] {
            precondition(!Self.isMinutesV2Disabled(enabledRaw), "Expected enabled VERA_MINUTES_V2 for \(String(describing: enabledRaw))")
        }
        let envFile = tmpRoot.appendingPathComponent("workbench.env")
        precondition(Self.resolveMinutesV2Enabled(hostEnvironment: [:], envFileURL: envFile) == true,
                     "Missing workbench.env + unset host env must default VERA_MINUTES_V2 to enabled")

        try Data("""
        # Synthetic config comment
        export VERA_MINUTES_V2 = "0"
        SYNTHETIC_HOST_OPTION=plain_value # trailing comment
        """.utf8).write(to: envFile)
        _ = Darwin.chmod(envFile.path, 0o600)
        precondition(Self.readEnvFileValue(key: "VERA_MINUTES_V2", envFileURL: envFile) == "0")
        precondition(Self.readEnvFileValue(key: "SYNTHETIC_HOST_OPTION", envFileURL: envFile) == "plain_value")
        precondition(Self.resolveMinutesV2Enabled(hostEnvironment: [:], envFileURL: envFile) == false,
                     "workbench.env VERA_MINUTES_V2=0 must disable Minutes v2 when host env is unset")
        precondition(Self.resolveMinutesV2Enabled(hostEnvironment: ["VERA_MINUTES_V2": "   "], envFileURL: envFile) == false,
                     "Blank host VERA_MINUTES_V2 must fall through to workbench.env VERA_MINUTES_V2=0")
        precondition(Self.resolveMinutesV2Enabled(hostEnvironment: ["VERA_MINUTES_V2": "1"], envFileURL: envFile) == true,
                     "Host VERA_MINUTES_V2=1 must override workbench.env VERA_MINUTES_V2=0")

        try Data("VERA_MINUTES_V2=1\n".utf8).write(to: envFile)
        _ = Darwin.chmod(envFile.path, 0o600)
        precondition(Self.resolveMinutesV2Enabled(hostEnvironment: ["VERA_MINUTES_V2": "false"], envFileURL: envFile) == false,
                     "Host VERA_MINUTES_V2=false must override workbench.env VERA_MINUTES_V2=1")

        // Process-level latching: editing workbench.env mid-run must not mutate isMinutesV2Enabled until refreshLatchedMinutesV2 runs
        let latchHost = DesktopController()
        latchHost.refreshLatchedMinutesV2(hostEnvironment: [:], envFileURL: envFile)
        precondition(latchHost.isMinutesV2Enabled == true, "Expected latched Minutes v2 == true")
        try Data("VERA_MINUTES_V2=0\n".utf8).write(to: envFile)
        _ = Darwin.chmod(envFile.path, 0o600)
        precondition(latchHost.isMinutesV2Enabled == true,
                     "isMinutesV2Enabled must remain latched across on-disk workbench.env edits prior to backend restart")
        latchHost.refreshLatchedMinutesV2(hostEnvironment: [:], envFileURL: envFile)
        precondition(latchHost.isMinutesV2Enabled == false,
                     "refreshLatchedMinutesV2 on backend restart must pick up workbench.env VERA_MINUTES_V2=0")

        // 4-state makeBackendEnvironment check: unset / blank / disabled / enabled
        let backendUnset = try Self.makeBackendEnvironment(
            hostEnvironment: ["UNAPPROVED_HOST_MARKER": "dropped"],
            baseEnvironment: ["PATH": "/usr/bin:/bin"],
            bundleValue: { _ in "synthetic" }
        )
        precondition(backendUnset["VERA_MINUTES_V2"] == nil && backendUnset["UNAPPROVED_HOST_MARKER"] == nil,
                     "Unset host VERA_MINUTES_V2 must not inject VERA_MINUTES_V2 into backendEnvironment")

        let backendBlank = try Self.makeBackendEnvironment(
            hostEnvironment: ["VERA_MINUTES_V2": "   "],
            baseEnvironment: ["PATH": "/usr/bin:/bin"],
            bundleValue: { _ in "synthetic" }
        )
        precondition(backendBlank["VERA_MINUTES_V2"] == nil,
                     "Blank host VERA_MINUTES_V2 must not inject VERA_MINUTES_V2 into backendEnvironment")

        for rawOff in ["0", "false", "no"] {
            let backendOff = try Self.makeBackendEnvironment(
                hostEnvironment: ["VERA_MINUTES_V2": rawOff],
                baseEnvironment: ["PATH": "/usr/bin:/bin"],
                bundleValue: { _ in "synthetic" }
            )
            precondition(backendOff["VERA_MINUTES_V2"] == "0",
                         "Disabled host VERA_MINUTES_V2=\(rawOff) must inject 0")
        }

        let backendEnv = try Self.makeBackendEnvironment(
            hostEnvironment: [
                "VERA_MINUTES_V2": "yes",
                "VERA_MINUTES_AUTHORITY_ROOT": "/tmp/synthetic-minutes-authority",
                "UNAPPROVED_HOST_MARKER": "dropped",
            ],
            baseEnvironment: ["PATH": "/usr/bin:/bin"],
            bundleValue: { _ in "synthetic" }
        )
        precondition(backendEnv["VERA_MINUTES_V2"] == "1"
                     && backendEnv["VERA_MINUTES_AUTHORITY_ROOT"] == "/tmp/synthetic-minutes-authority"
                     && backendEnv["UNAPPROVED_HOST_MARKER"] == nil,
                     "makeBackendEnvironment failed VERA_MINUTES_V2 / VERA_MINUTES_AUTHORITY_ROOT forwarding")

        // speakerQA non-cleanup & cleanup modes must explicitly inject VERA_MINUTES_V2=0 into backend environment
        // matching DesktopController(speakerQA:)'s latchedMinutesV2Enabled == false contract.
        let qaWorkspace = SpeakerQAWorkspace(root: tmpRoot.appendingPathComponent("qa-root", isDirectory: true), cleanupOnly: false)
        let qaHost = DesktopController(speakerQA: qaWorkspace)
        precondition(qaHost.isMinutesV2Enabled == false, "speakerQA DesktopController must latch Minutes v2 to false")
        let qaBase = Self.makeSpeakerQABaseEnvironment(
            speakerQA: qaWorkspace,
            stateDirectory: qaHost.stateDirectory,
            outputRoot: qaHost.outputRoot
        )
        let qaBackendEnv = try Self.makeBackendEnvironment(
            hostEnvironment: [:],
            baseEnvironment: qaBase,
            bundleValue: { _ in "synthetic" }
        )
        precondition(qaBackendEnv["VERA_MINUTES_V2"] == "0",
                     "speakerQA backendEnvironment must explicitly carry VERA_MINUTES_V2=0 to match native host")

        // 4. Stale live-socket directory cleanup must remove empty/dead-socket dirs and spare active listeners
        let emptyLiveDir = tmpRoot.appendingPathComponent("vera-spk-live-empty", isDirectory: true)
        let deadLiveDir = tmpRoot.appendingPathComponent("vera-spk-live-dead", isDirectory: true)
        let activeLiveDir = tmpRoot.appendingPathComponent("vera-spk-live-active", isDirectory: true)
        for d in [emptyLiveDir, deadLiveDir, activeLiveDir] {
            try FileManager.default.createDirectory(at: d, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        }
        let deadSockPath = deadLiveDir.appendingPathComponent("track.sock").path
        let deadListenFD = try SpeakerLiveSocket.listen(path: deadSockPath)
        Darwin.close(deadListenFD) // Closes listener while leaving stale socket inode on disk
        let activeSockPath = activeLiveDir.appendingPathComponent("track.sock").path
        let activeListenFD = try SpeakerLiveSocket.listen(path: activeSockPath)
        defer {
            Darwin.close(activeListenFD)
            _ = Darwin.unlink(activeSockPath)
        }
        VeraChildProcessRegistry.cleanupStaleLiveSocketDirectories(tmpRoot: tmpRoot.path)
        precondition(!FileManager.default.fileExists(atPath: emptyLiveDir.path), "Empty vera-spk-live-* dir was not cleaned")
        precondition(!FileManager.default.fileExists(atPath: deadLiveDir.path), "Dead-socket vera-spk-live-* dir was not cleaned")
        precondition(FileManager.default.fileExists(atPath: activeSockPath), "Active listening vera-spk-live-* socket was wrongly removed")
        print("Host audit contracts passed: unsigned isolation, long-timeout routing, VERA_MINUTES_V2/workbench.env parity, and stale socket cleanup.")
    }
}

@MainActor
private func verifySpeakerBacklog() async throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
    defer { try? FileManager.default.removeItem(at: root) }
    for count in [64, 128, 150] {
        let epoch = "queue-\(count)"
        let source = FixtureQuitAudioSource()
        let core = AudioCore(makeSource: { _, _ in source })
        var recorded: UInt64 = 0
        core.onEvent = { event in
            if event.type == "audio.level" { recorded = event.framesReceived ?? 0 }
            precondition(event.type != "audio.gap" && event.type != "audio.error")
        }
        try await core.start(.init(meetingID: "fixture", sources: [.system], transcribe: false,
                                   recordingDirectory: root, captureEpoch: epoch))
        // Do not yield the main actor until every old callback has run.
        let old = speakerPCM(-0.75, frames: 320)
        for _ in 0..<count { source.onAudio?(old) }
        let start = UInt64(count * 320)
        let sid = "ls_1_0123456789ab"
        precondition(core.armSpeakerProcessing(epoch: epoch, sessionID: sid) == ["system": start])
        if count == 150 {
            // At 20 ms per packet the full three-second backlog needs room.
            try await waitForSpeakerFixture { core.reportStatus(); return recorded > 0 }
        }
        source.onAudio?(speakerPCM(0.5, frames: 320))
        try await waitForSpeakerFixture { core.reportStatus(); return recorded == start + 320 }
        let socket = try FixtureSpeakerSocket(.system)
        precondition(core.attachSpeakerProcessing(epoch: epoch, sessionID: sid, targets: [socket.target]))
        let wave = try socket.packet()
        precondition(wave.start == start && wave.samples.count == 320 && wave.samples.allSatisfy { $0 == 0.5 })
        await core.stop()
        let url = try CaptureRecording.fileURL(directory: root, epoch: epoch, source: .system)
        let file = try AVAudioFile(forReading: url)
        precondition(file.length == Int64(start) + 320)
        let block = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: 4_096)!
        var samples: [Float] = []
        while samples.count < file.length {
            try file.read(into: block, frameCount: block.frameCapacity)
            guard block.frameLength > 0 else { break }
            samples.append(contentsOf: UnsafeBufferPointer(start: block.floatChannelData![0], count: Int(block.frameLength)))
        }
        precondition(samples.count == Int(file.length), "CAF short read \(samples.count) / \(file.length)")
        precondition(samples.prefix(Int(start)).allSatisfy { $0 == -0.75 }, "Missing old PCM in main recording")
        precondition(samples.suffix(320).allSatisfy { $0 == 0.5 }, "Unexpected last CAF sample \(samples.last!)")
        print("Speaker backlog \(count) passed, CAF \(file.length) frames, speaker 320 frames starting at \(start).")
    }
}

@MainActor
private func verifySpeakerPreparation() async throws {
    let mic = FixtureQuitAudioSource(), system = FixtureQuitAudioSource()
    mic.firstPacket = speakerPCM(0.25, frames: 1600)
    system.firstPacket = speakerPCM(0.50, frames: 1600)
    let microphone = try FixtureSpeakerSocket(.microphone)
    let desktop = try FixtureSpeakerSocket(.system, ready: false)
    let core = AudioCore(makeSource: { kind, _ in kind == .microphone ? mic : system },
                         requestMicrophoneAccess: {
                             try? await Task.sleep(for: .milliseconds(40))
                             return true
                         })
    var acknowledgements: [[String]] = []
    let sid = "ls_2_0123456789ab"
    core.onSpeakerAttached = { meeting, epoch, session, attached in
        precondition(meeting == "fixture" && session == sid && epoch == "delayed")
        acknowledgements.append(attached)
    }
    let startup = Task.immediate { @MainActor in
        try await core.start(.init(meetingID: "fixture", sources: [.system, .microphone], transcribe: false,
                                   captureEpoch: "delayed", speakerPrebufferEnabled: true, speakerSessionID: sid))
    }
    precondition(core.state == "preparing")
    precondition(!core.attachSpeakerProcessing(epoch: "old", sessionID: sid, targets: [microphone.target]))
    precondition(!core.attachSpeakerProcessing(epoch: "delayed", sessionID: "stale", targets: [microphone.target]))
    precondition(core.attachSpeakerProcessing(epoch: "delayed", sessionID: sid,
                                              targets: [desktop.target, microphone.target]))
    try await startup.value
    try await waitForSpeakerFixture { acknowledgements.count == 1 }
    precondition(acknowledgements == [["microphone"]])
    let first = try microphone.packet()
    precondition(first.start == 0 && first.samples.count == 1600 && first.samples.allSatisfy { $0 == 0.25 })
    try desktop.start()
    precondition(core.attachSpeakerProcessing(epoch: "delayed", sessionID: sid, targets: [desktop.target]))
    try await waitForSpeakerFixture { acknowledgements.count == 2 }
    precondition(acknowledgements.last == ["microphone", "system"])
    let retry = try desktop.packet()
    precondition(retry.start == 0 && retry.samples.count == 1600 && retry.samples.allSatisfy { $0 == 0.5 })
    core.revokeSpeakerProcessing(epoch: "old", sessionID: sid)
    core.revokeSpeakerProcessing(epoch: "delayed", sessionID: "stale")
    mic.onAudio?(speakerPCM(0.125, frames: 1600))
    try await Task.sleep(for: .milliseconds(10))
    let continued = try microphone.packet()
    precondition(continued.start == 1600 && continued.samples.allSatisfy { $0 == 0.125 })
    await core.stop()

    // Stop beats an initial grant and any pending attachment. No delayed
    // callback from the old epoch can reactivate it or connect the wrong peer.
    let stale = try FixtureSpeakerSocket(.microphone)
    let cancelled = Task.immediate { @MainActor in
        try await core.start(.init(meetingID: "fixture", sources: [.microphone], transcribe: false,
                                   captureEpoch: "cancelled", speakerLiveTargets: [stale.target],
                                   speakerPrebufferEnabled: true, speakerSessionID: "ls_3_0123456789ab"))
    }
    precondition(core.state == "preparing")
    core.revokeSpeakerProcessing(epoch: "cancelled", sessionID: "ls_3_0123456789ab")
    core.revokeSpeakerProcessing(epoch: "cancelled", sessionID: "ls_4_0123456789ab")
    precondition(core.armSpeakerProcessing(epoch: "cancelled", sessionID: "ls_4_0123456789ab") == nil)
    precondition(core.armSpeakerProcessing(epoch: "cancelled", sessionID: "ls_3_0123456789ab") == nil)
    precondition(!core.attachSpeakerProcessing(epoch: "cancelled", sessionID: "ls_3_0123456789ab", targets: [stale.target]))
    precondition(core.armSpeakerProcessing(epoch: "cancelled", sessionID: "ls_5_0123456789ab") == ["microphone": 0])
    precondition(core.attachSpeakerProcessing(epoch: "cancelled", sessionID: "ls_5_0123456789ab", targets: [stale.target]))
    core.revokeSpeakerProcessing(epoch: "cancelled")
    try await cancelled.value
    precondition(!core.attachSpeakerProcessing(epoch: "cancelled", sessionID: "ls_5_0123456789ab", targets: [stale.target]))
    precondition(core.state == "running" && !stale.hasConnection)
    await core.stop()

    let off = try FixtureSpeakerSocket(.system)
    for (enabled, candidate) in [(false, "ls_6_0123456789ab" as String?), (true, nil), (true, ""), (true, "bad id"), (true, "off")] {
        try await core.start(.init(meetingID: "fixture", sources: [.system], transcribe: false, captureEpoch: "off",
                                   speakerLiveTargets: [off.target], speakerPrebufferEnabled: enabled,
                                   speakerSessionID: candidate))
        precondition(core.state == "running")
        precondition(!core.attachSpeakerProcessing(epoch: "off", sessionID: candidate ?? "off", targets: [off.target]))
        await core.stop()
    }
    precondition(!off.hasConnection && acknowledgements.count == 2)
    print("Speaker preparation passed, permission delay, missing track retry, frame 0, scoped stop and default off.")
}

private final class FixtureTimedSpeakerInput: TimestampedAudioSource {
    var onAudio: ((AVAudioPCMBuffer) -> Void)?
    var onTimedAudio: ((AVAudioPCMBuffer, AudioCaptureTiming) -> Void)?
    var onRateChange: (() -> Void)?
    var onFailure: ((String) -> Void)?
    func start() throws {}
    func stop() {}
}

@MainActor
private func verifyAuthorizedFirstSecond() async throws {
    let source = FixtureTimedSpeakerInput()
    let core = AudioCore(makeSource: { _, _ in source })
    var received: UInt64 = 0
    core.onEvent = { if $0.type == "audio.level" { received = $0.framesReceived ?? 0 } }
    let sid = "ls_1_0123456789ab"
    try await core.start(.init(meetingID: "fixture", sources: [.system], transcribe: false, captureEpoch: "timed",
                               speakerPrebufferEnabled: true, speakerSessionID: sid))
    let batchStart = AudioGetCurrentHostTime()
    try await Task.sleep(for: .milliseconds(25))
    for i in 0..<50 {
        source.deliver(speakerPCM(Float(i + 1) / 64, frames: 320), hostTime: batchStart)
        if (i + 1) % 8 == 0 {
            // Wait for real conversion progress before the next artificial
            // burst. The side channel deliberately drops excess pending PCM.
            try await waitForSpeakerFixture {
                core.bufferedSpeakerSamplesForTesting(.system) == (i + 1) * 320
            }
        }
    }
    // Invalid hardware times must leave a gap only on the speaker side.
    source.deliver(speakerPCM(-0.75, frames: 320), hostTime: nil)
    source.deliver(speakerPCM(-0.75, frames: 320), hostTime: 1)
    let finalStart = AudioGetCurrentHostTime()
    try await Task.sleep(for: .milliseconds(22))
    source.deliver(speakerPCM(0.25, frames: 320), hostTime: finalStart)
    try await waitForSpeakerFixture { core.reportStatus(); return received == 16_960 }
    let socket = try FixtureSpeakerSocket(.system)
    precondition(core.attachSpeakerProcessing(epoch: "timed", sessionID: sid, targets: [socket.target]))
    for i in 0..<50 {
        let packet = try socket.packet()
        precondition(packet.start == UInt64(i * 320) && packet.samples.count == 320)
        precondition(packet.samples.allSatisfy { $0 == Float(i + 1) / 64 })
    }
    let afterGap = try socket.packet()
    precondition(afterGap.start == 16_640 && afterGap.samples.allSatisfy { $0 == 0.25 })
    await core.stop()
    print("First authorized second passed, 50 timestamped packets, 16,000 samples, uncertain 640-frame gap preserved.")
}

private final class FixtureStartupStubProtocol: URLProtocol, @unchecked Sendable {
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        let url = request.url!
        let response = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data("{}".utf8))
        client?.urlProtocolDidFinishLoading(self)
    }
    override func stopLoading() {}
}


private final class FixtureBatchOutboxProtocol: URLProtocol, @unchecked Sendable {
    enum Mode {
        case normalBatch
        case partialFailAt3
        case partialFailWith404At2
        case disconnectOnceThenRecover
        case legacyStatus(Int)
        case deletedMeeting404(String)
        case validateJSONOrEnvelope400
        case itemZero400WithFailedIndex
    }
    private static let lock = NSLock()
    static var mode: Mode = .normalBatch
    static var paths: [String] = []
    static var batchSizes: [Int] = []
    static var disconnectFired = false

    static func reset(_ nextMode: Mode) {
        lock.withLock {
            mode = nextMode
            paths = []
            batchSizes = []
            disconnectFired = false
        }
    }

    static func snapshot() -> (paths: [String], batchSizes: [Int]) {
        lock.withLock { (paths, batchSizes) }
    }

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    private func bodyData() -> Data {
        if let d = request.httpBody { return d }
        guard let stream = request.httpBodyStream else { return Data() }
        stream.open()
        defer { stream.close() }
        var out = Data()
        var buf = [UInt8](repeating: 0, count: 4096)
        while stream.hasBytesAvailable {
            let n = stream.read(&buf, maxLength: buf.count)
            if n <= 0 { break }
            out.append(buf, count: n)
        }
        return out
    }

    override func startLoading() {
        let url = request.url!
        let path = url.path
        let rawBody = bodyData()
        let curMode: Mode = Self.lock.withLock {
            Self.paths.append(path)
            return Self.mode
        }

        if path.hasSuffix("/speech-session/lease"), case .legacyStatus(let code) = curMode {
            let resp = HTTPURLResponse(url: url, statusCode: code, httpVersion: nil, headerFields: nil)!
            client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: Data(#"{"error":"fixture lease ended"}"#.utf8))
            client?.urlProtocolDidFinishLoading(self)
            return
        }
        if path.hasSuffix("/audio-events/batch") {
            let parsed = (try? JSONSerialization.jsonObject(with: rawBody)) as? [String: Any]
            let events = (parsed?["events"] as? [[String: Any]]) ?? []
            Self.lock.withLock { Self.batchSizes.append(events.count) }

            switch curMode {
            case .legacyStatus(let code):
                let resp = HTTPURLResponse(url: url, statusCode: code, httpVersion: nil, headerFields: nil)!
                client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
                client?.urlProtocol(self, didLoad: Data(#"{"error":"unsupported"}"#.utf8))
                client?.urlProtocolDidFinishLoading(self)
                return
            case .deletedMeeting404(let deletedID):
                if path.contains("/meetings/\(deletedID)/") {
                    let resp = HTTPURLResponse(url: url, statusCode: 404, httpVersion: nil, headerFields: nil)!
                    client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
                    client?.urlProtocol(self, didLoad: Data(#"{"error":"meeting not found"}"#.utf8))
                    client?.urlProtocolDidFinishLoading(self)
                    return
                }
            case .validateJSONOrEnvelope400:
                if parsed == nil {
                    let resp = HTTPURLResponse(url: url, statusCode: 400, httpVersion: nil, headerFields: nil)!
                    client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
                    client?.urlProtocol(self, didLoad: Data(#"{"error":"请求必须是 JSON 对象"}"#.utf8))
                    client?.urlProtocolDidFinishLoading(self)
                    return
                }
            case .itemZero400WithFailedIndex:
                let payload: [String: Any] = [
                    "error": "字段或动作不符合实时契约",
                    "accepted_count": 0,
                    "failed_index": 0,
                    "error_status": 400,
                    "results": [],
                ]
                let data = try! JSONSerialization.data(withJSONObject: payload)
                let resp = HTTPURLResponse(url: url, statusCode: 400, httpVersion: nil, headerFields: nil)!
                client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
                client?.urlProtocol(self, didLoad: data)
                client?.urlProtocolDidFinishLoading(self)
                return
            case .partialFailWith404At2:
                let accepted = min(2, events.count)
                let results: [[String: Any]] = (0..<accepted).map { idx in
                    let ev = events[idx]
                    let seg = ev["segment_id"] as? String ?? "s\(idx)"
                    return [
                        "seq": idx + 1,
                        "meeting_id": ev["meeting_id"] as! String,
                        "type": ev["type"] as! String,
                        "source_event_id": "audio:\(ev["capture_epoch"]!):\(ev["stream_id"]!):\(ev["seq"]!)",
                        "canonical_segment_id": "\(ev["capture_epoch"]!):\(ev["stream_id"]!):\(seg)",
                        "current_revision": 1,
                        "acoustic_revision": 1,
                        "audio_start_ms": ev["audio_start_ms"] as? Int ?? 0,
                        "audio_end_ms": ev["audio_end_ms"] as? Int ?? 500,
                        "needs_acoustic_classification": false,
                    ]
                }
                let payload: [String: Any] = [
                    "accepted_count": accepted,
                    "failed_index": accepted,
                    "error_status": 404,
                    "error_body": ["error": "not found"],
                    "results": results,
                    "last_seq": accepted,
                ]
                let data = try! JSONSerialization.data(withJSONObject: payload)
                let resp = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
                client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
                client?.urlProtocol(self, didLoad: data)
                client?.urlProtocolDidFinishLoading(self)
                return
            case .disconnectOnceThenRecover:
                let shouldDrop: Bool = Self.lock.withLock {
                    if !Self.disconnectFired { Self.disconnectFired = true; return true }
                    return false
                }
                if shouldDrop {
                    client?.urlProtocol(self, didFailWithError: URLError(.networkConnectionLost))
                    return
                }
            case .partialFailAt3:
                let accepted = min(3, events.count)
                let results: [[String: Any]] = (0..<accepted).map { idx in
                    let ev = events[idx]
                    let seg = ev["segment_id"] as? String ?? "s\(idx)"
                    let sMS = ev["audio_start_ms"] as? Int ?? (idx * 500)
                    let eMS = ev["audio_end_ms"] as? Int ?? ((idx + 1) * 500)
                    return [
                        "seq": idx + 1,
                        "meeting_id": ev["meeting_id"] as! String,
                        "type": ev["type"] as! String,
                        "source_event_id": "audio:\(ev["capture_epoch"]!):\(ev["stream_id"]!):\(ev["seq"]!)",
                        "canonical_segment_id": "\(ev["capture_epoch"]!):\(ev["stream_id"]!):\(seg)",
                        "current_revision": 1,
                        "acoustic_revision": 1,
                        "audio_start_ms": sMS,
                        "audio_end_ms": eMS,
                        "needs_acoustic_classification": true,
                    ]
                }
                let payload: [String: Any] = [
                    "accepted_count": accepted,
                    "failed_index": accepted,
                    "error_status": 409,
                    "error_body": ["error": "conflict"],
                    "results": results,
                    "last_seq": accepted,
                ]
                let data = try! JSONSerialization.data(withJSONObject: payload)
                let resp = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
                client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
                client?.urlProtocol(self, didLoad: data)
                client?.urlProtocolDidFinishLoading(self)
                return
            case .normalBatch:
                break
            }
            let results: [[String: Any]] = events.enumerated().map { idx, ev in
                let seg = ev["segment_id"] as? String ?? "s\(idx)"
                return [
                    "seq": idx + 1,
                    "meeting_id": ev["meeting_id"] as! String,
                    "type": ev["type"] as! String,
                    "source_event_id": "audio:\(ev["capture_epoch"]!):\(ev["stream_id"]!):\(ev["seq"]!)",
                    "canonical_segment_id": "\(ev["capture_epoch"]!):\(ev["stream_id"]!):\(seg)",
                    "current_revision": 1,
                    "acoustic_revision": 1,
                    "audio_start_ms": ev["audio_start_ms"] as? Int ?? 0,
                    "audio_end_ms": ev["audio_end_ms"] as? Int ?? 500,
                    "needs_acoustic_classification": false,
                ]
            }
            let payload: [String: Any] = [
                "accepted_count": events.count,
                "results": results,
                "last_seq": events.count,
            ]
            let data = try! JSONSerialization.data(withJSONObject: payload)
            let resp = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
            client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: data)
            client?.urlProtocolDidFinishLoading(self)
            return
        }

        if case .deletedMeeting404(let deletedID) = curMode, path.contains("/meetings/\(deletedID)/") {
            let resp = HTTPURLResponse(url: url, statusCode: 404, httpVersion: nil, headerFields: nil)!
            client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: Data(#"{"error":"meeting not found"}"#.utf8))
            client?.urlProtocolDidFinishLoading(self)
            return
        }
        if case .validateJSONOrEnvelope400 = curMode,
           (try? JSONSerialization.jsonObject(with: rawBody)) == nil {
            let resp = HTTPURLResponse(url: url, statusCode: 400, httpVersion: nil, headerFields: nil)!
            client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: Data(#"{"error":"invalid json"}"#.utf8))
            client?.urlProtocolDidFinishLoading(self)
            return
        }
        let resp = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
        client?.urlProtocol(self, didReceive: resp, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data("{}".utf8))
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

extension DesktopController {
    @MainActor static func verifyOutboxBatchReplayAndFallback() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("vera-r7-host-outbox-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        defer { try? FileManager.default.removeItem(at: root) }

        func makeHost() -> DesktopController {
            let host = DesktopController()
            let cfg = URLSessionConfiguration.ephemeral
            cfg.protocolClasses = [FixtureBatchOutboxProtocol.self]
            host.session = URLSession(configuration: cfg)
            host.resumeSession = host.session
            host.port = 12345
            host.agentToken = "fixture-agent"
            host.speechToken = "fixture-speech"
            return host
        }

        func populateOutbox(_ dir: URL, meeting: String, epoch: String, count: Int) throws -> CaptureEventOutbox.Manifest {
            let manifest = CaptureEventOutbox.Manifest(meetingID: meeting, epoch: epoch, sources: [.system])
            try manifest.write(to: dir)
            let encoder = JSONEncoder()
            for i in 1...count {
                var ev = AudioEvent(meetingID: meeting, captureEpoch: epoch, streamID: "system-\(epoch)",
                                    seq: i, type: "transcript.final", source: .system)
                ev.segmentID = "seg-\(i)"
                ev.revision = 1
                ev.audioStartMS = (i - 1) * 500
                ev.audioEndMS = i * 500
                ev.text = "合成批量测试第\(i)句"
                let name = String(format: "%012d.event.json", i)
                try encoder.encode(ev).write(to: dir.appendingPathComponent(name))
            }
            return manifest
        }

        // A settings conflict is terminal on the first reply, even with a JSON error body.
        let speechHost = makeHost()
        speechHost.activeMeeting = "m-lease"
        speechHost.activeEpoch = "epoch"
        speechHost.activeInput = "audio_file"
        let lease = SpeechLease(seconds: 30)
        speechHost.fileLease = lease
        FixtureBatchOutboxProtocol.reset(.legacyStatus(409))
        speechHost.renewSpeechLease(meeting: "m-lease", epoch: "epoch", kind: "file", sources: [.file])
        speechHost.recheckSpeechLease?()
        await speechHost.speechLeaseTask?.value
        precondition(!lease.isValid && speechHost.recheckSpeechLease == nil)
        precondition(FixtureBatchOutboxProtocol.snapshot().paths == ["/live/v2/meetings/m-lease/speech-session/lease"])

        // 1. 200-event batch replay collapses 200 RTTs into 4 batch RTTs (64+64+64+8)
        let dir200 = root.appendingPathComponent("batch-200", isDirectory: true)
        let m200 = try populateOutbox(dir200, meeting: "m-batch-200", epoch: UUID().uuidString, count: 200)
        FixtureBatchOutboxProtocol.reset(.normalBatch)
        let host1 = makeHost()
        _ = try await host1.drainOutbox(m200, directory: dir200)
        let snap1 = FixtureBatchOutboxProtocol.snapshot()
        let pending200 = try CaptureEventOutbox.pendingCount(in: dir200)
        precondition(pending200 == 0, "All 200 outbox records must be drained")
        precondition(snap1.paths.count == 4 && snap1.batchSizes == [64, 64, 64, 8],
                     "Expected 4 batch RTTs [64,64,64,8], got \(snap1.batchSizes)")

        // 2. Mid-batch partial failure (accepted_count=3, failed_index=3, 409):
        //    deletes strictly files 1..3, preserves 4..6 on disk, and enqueues PendingLiveClassifyDispatch ONLY for 1..3 in FIFO order!
        let dirPartial = root.appendingPathComponent("batch-partial", isDirectory: true)
        let epPartial = UUID().uuidString
        let mPartial = try populateOutbox(dirPartial, meeting: "m-partial", epoch: epPartial, count: 6)
        FixtureBatchOutboxProtocol.reset(.partialFailAt3)
        let host2 = makeHost()
        let coord = SpeakerLocalCoordinator(vaultRoot: root, outputRoot: root, port: 0,
                                            agentToken: "", localSpeakerToken: "",
                                            useLoginKeychainUnlock: false, onMeetingUpdated: { _ in })
        host2.speakerLocalCoordinator = coord
        host2.activeMeeting = "m-partial"
        host2.activeEpoch = epPartial
        host2.activeSpeakerSessionID = "ls_7_abcdef012345"
        // Hold liveClassifyDrainTask non-nil so newly enqueued items stay observable in pendingLiveClassifyQueue in FIFO order!
        let holdDrain: Task<Void, Never> = Task { @MainActor in _ = try? await Task.sleep(for: .seconds(5)) }
        host2.liveClassifyDrainTask = holdDrain
        defer { holdDrain.cancel() }
        var sawPartialErr = false
        do {
            _ = try await host2.drainOutbox(mPartial, directory: dirPartial)
        } catch let err as HTTPFailure {
            sawPartialErr = (err.status == 409)
        }
        precondition(sawPartialErr, "Partial batch failure must surface 409 HTTPFailure")
        let remainingPartial = try CaptureEventOutbox.pending(in: dirPartial).map(\.lastPathComponent)
        precondition(remainingPartial == ["000000000004.event.json", "000000000005.event.json", "000000000006.event.json"],
                     "Only committed prefix 1..3 may be deleted; remaining=\(remainingPartial)")
        let queuedIDs = host2.pendingLiveClassifyQueue.map(\.segmentID)
        precondition(queuedIDs == (1...3).map({ "\(epPartial):system-\(epPartial):seg-\($0)" }),
                     "PendingLiveClassifyDispatch must preserve exact FIFO order for committed prefix ONLY, got \(queuedIDs)")

        // 3. Mid-drain HTTP disconnect retry without duplicates or loss
        let dirDrop = root.appendingPathComponent("batch-drop", isDirectory: true)
        let mDrop = try populateOutbox(dirDrop, meeting: "m-drop", epoch: UUID().uuidString, count: 10)
        FixtureBatchOutboxProtocol.reset(.disconnectOnceThenRecover)
        let host3 = makeHost()
        var dropped = false
        do { _ = try await host3.drainOutbox(mDrop, directory: dirDrop) } catch { dropped = true }
        let pendingDropBefore = try CaptureEventOutbox.pendingCount(in: dirDrop)
        precondition(dropped && pendingDropBefore == 10,
                     "Disconnected batch must leave all 10 files intact on disk")
        _ = try await host3.drainOutbox(mDrop, directory: dirDrop)
        let pendingDropAfter = try CaptureEventOutbox.pendingCount(in: dirDrop)
        precondition(pendingDropAfter == 0, "Retry after disconnect must drain all 10 files cleanly")

        // 4. Bulletproof 404 and 405 legacy backend fallback to single-event /audio-events:
        //    proves legacy 404 latches ONLY after record 0 succeeds on /audio-events, and subsequent drains stay latched.
        for code in [404, 405] {
            let dirLegacy = root.appendingPathComponent("batch-legacy-\(code)", isDirectory: true)
            let mLegacy = try populateOutbox(dirLegacy, meeting: "m-legacy-\(code)", epoch: UUID().uuidString, count: 5)
            FixtureBatchOutboxProtocol.reset(.legacyStatus(code))
            let hostLegacy = makeHost()
            _ = try await hostLegacy.drainOutbox(mLegacy, directory: dirLegacy)
            let snapL = FixtureBatchOutboxProtocol.snapshot()
            let pendingLegacy = try CaptureEventOutbox.pendingCount(in: dirLegacy)
            precondition(pendingLegacy == 0, "Legacy \(code) fallback must drain all 5 records")
            precondition(hostLegacy.audioBatchEndpointUnsupported == true, "Legacy \(code) must latch after fallback")
            precondition(snapL.paths.first?.hasSuffix("/audio-events/batch") == true, "Must probe /batch first")
            precondition(snapL.paths.dropFirst().count == 5 && snapL.paths.dropFirst().allSatisfy { $0.hasSuffix("/audio-events") },
                         "Legacy \(code) fallback must switch immediately to single /audio-events, got \(snapL.paths)")
            // Second drain on the same host skips /audio-events/batch completely
            let dirLegacy2 = root.appendingPathComponent("batch-legacy-\(code)-second", isDirectory: true)
            let mLegacy2 = try populateOutbox(dirLegacy2, meeting: "m-legacy-\(code)-2", epoch: UUID().uuidString, count: 3)
            FixtureBatchOutboxProtocol.reset(.legacyStatus(code))
            _ = try await hostLegacy.drainOutbox(mLegacy2, directory: dirLegacy2)
            let snapL2 = FixtureBatchOutboxProtocol.snapshot()
            precondition(snapL2.paths.count == 3 && snapL2.paths.allSatisfy { $0.hasSuffix("/audio-events") },
                         "Latched legacy \(code) host must skip /batch on subsequent drains, got \(snapL2.paths)")
        }

        // 5. Deleted-meeting 404 MUST NOT latch audioBatchEndpointUnsupported:
        //    both /batch and /audio-events return 404 for m-deleted; a subsequent valid meeting on the SAME host MUST still use /audio-events/batch!
        let dirDeleted = root.appendingPathComponent("batch-deleted-404", isDirectory: true)
        let mDeleted = try populateOutbox(dirDeleted, meeting: "m-deleted", epoch: UUID().uuidString, count: 4)
        let dirValidAfterDeleted = root.appendingPathComponent("batch-valid-after-deleted", isDirectory: true)
        let mValidAfterDeleted = try populateOutbox(dirValidAfterDeleted, meeting: "m-valid-after-deleted", epoch: UUID().uuidString, count: 4)
        FixtureBatchOutboxProtocol.reset(.deletedMeeting404("m-deleted"))
        let hostDeleted = makeHost()
        var sawDeleted404 = false
        do {
            _ = try await hostDeleted.drainOutbox(mDeleted, directory: dirDeleted)
        } catch let err as HTTPFailure {
            sawDeleted404 = (err.status == 404)
        }
        precondition(sawDeleted404, "Deleted-meeting 404 must propagate HTTPFailure(404)")
        precondition(hostDeleted.audioBatchEndpointUnsupported == false,
                     "Deleted-meeting 404 must NEVER latch audioBatchEndpointUnsupported")
        let pendingDeleted = try CaptureEventOutbox.pendingCount(in: dirDeleted)
        precondition(pendingDeleted == 4,
                     "Deleted-meeting 404 must leave all 4 records untouched")
        FixtureBatchOutboxProtocol.reset(.deletedMeeting404("m-deleted"))
        _ = try await hostDeleted.drainOutbox(mValidAfterDeleted, directory: dirValidAfterDeleted)
        let snapValidAfter = FixtureBatchOutboxProtocol.snapshot()
        precondition(snapValidAfter.paths == ["/internal/live/v2/meetings/m-valid-after-deleted/audio-events/batch"],
                     "Valid meeting after deleted-meeting 404 must still use /audio-events/batch, got \(snapValidAfter.paths)")
        let pendingValidAfter = try CaptureEventOutbox.pendingCount(in: dirValidAfterDeleted)
        precondition(pendingValidAfter == 0)

        // 6. Partial-failure response with acceptedCount > 0 and errorStatus == 404:
        //    MUST delete ONLY 0..<acceptedCount and throw 404 directly WITHOUT self-catching, latching, or double-sending!
        let dirPartial404 = root.appendingPathComponent("batch-partial-404", isDirectory: true)
        let mPartial404 = try populateOutbox(dirPartial404, meeting: "m-partial-404", epoch: UUID().uuidString, count: 5)
        FixtureBatchOutboxProtocol.reset(.partialFailWith404At2)
        let hostPartial404 = makeHost()
        var sawPartial404 = false
        do {
            _ = try await hostPartial404.drainOutbox(mPartial404, directory: dirPartial404)
        } catch let err as HTTPFailure {
            sawPartial404 = (err.status == 404)
        }
        let snapP404 = FixtureBatchOutboxProtocol.snapshot()
        let remP404 = try CaptureEventOutbox.pending(in: dirPartial404).map(\.lastPathComponent)
        precondition(sawPartial404, "Partial 404 must surface HTTPFailure(404)")
        precondition(hostPartial404.audioBatchEndpointUnsupported == false,
                     "Partial 404 must NEVER latch audioBatchEndpointUnsupported")
        precondition(snapP404.paths == ["/internal/live/v2/meetings/m-partial-404/audio-events/batch"],
                     "Partial 404 must NOT self-catch or double-send records via /audio-events, got \(snapP404.paths)")
        precondition(remP404 == ["000000000003.event.json", "000000000004.event.json", "000000000005.event.json"],
                     "Partial 404 must delete ONLY 1..2 and preserve 3..5, got \(remP404)")

        // 7. Corrupt single record poisoning a batch (envelope-level 400 with NO failed_index):
        //    falls back to single-record drain for that batch WITHOUT latching so valid records 1..2 commit and 3..5 stay on disk.
        let dirCorrupt = root.appendingPathComponent("batch-corrupt-400", isDirectory: true)
        let mCorrupt = try populateOutbox(dirCorrupt, meeting: "m-corrupt", epoch: UUID().uuidString, count: 5)
        try Data(#"{"type": corrupt}"#.utf8).write(to: dirCorrupt.appendingPathComponent("000000000003.event.json"))
        FixtureBatchOutboxProtocol.reset(.validateJSONOrEnvelope400)
        let hostCorrupt = makeHost()
        var sawCorrupt400 = false
        do {
            _ = try await hostCorrupt.drainOutbox(mCorrupt, directory: dirCorrupt)
        } catch let err as HTTPFailure {
            sawCorrupt400 = (err.status == 400)
        }
        let snapCorrupt = FixtureBatchOutboxProtocol.snapshot()
        let remCorrupt = try CaptureEventOutbox.pending(in: dirCorrupt).map(\.lastPathComponent)
        precondition(sawCorrupt400, "Corrupt record 3 must surface HTTPFailure(400)")
        precondition(hostCorrupt.audioBatchEndpointUnsupported == false,
                     "Envelope-level 400 fallback must NOT latch audioBatchEndpointUnsupported")
        precondition(snapCorrupt.paths.count == 4 && snapCorrupt.paths[0].hasSuffix("/audio-events/batch")
                     && snapCorrupt.paths.dropFirst().allSatisfy { $0.hasSuffix("/audio-events") },
                     "Corrupt batch must fall back to single-record drain up to corrupt index 3, got \(snapCorrupt.paths)")
        precondition(remCorrupt == ["000000000003.event.json", "000000000004.event.json", "000000000005.event.json"],
                     "Valid prefix 1..2 must commit while corrupt 3..5 stay on disk, got \(remCorrupt)")

        // 8. Item-level index-0 HTTP 400 WITH failed_index: must throw directly without single-record retry or latching.
        let dirItem0 = root.appendingPathComponent("batch-item0-400", isDirectory: true)
        let mItem0 = try populateOutbox(dirItem0, meeting: "m-item0-400", epoch: UUID().uuidString, count: 3)
        FixtureBatchOutboxProtocol.reset(.itemZero400WithFailedIndex)
        let hostItem0 = makeHost()
        var sawItem0400 = false
        do {
            _ = try await hostItem0.drainOutbox(mItem0, directory: dirItem0)
        } catch let err as HTTPFailure {
            sawItem0400 = (err.status == 400)
        }
        let snapItem0 = FixtureBatchOutboxProtocol.snapshot()
        precondition(sawItem0400 && hostItem0.audioBatchEndpointUnsupported == false
                     && snapItem0.paths == ["/internal/live/v2/meetings/m-item0-400/audio-events/batch"],
                     "Item-0 400 with failed_index must propagate directly without single fallback, got \(snapItem0.paths)")

        print("DesktopHost outbox batching PASS: 200->4 RTTs, partial 409/404 prefix deletion, disconnect retry, deleted-meeting 404 non-latch, legacy 404/405 latch, envelope-400 corrupt-record fallback.")
    }
}

@main
struct CaptureFinishSmokeMain {
    @MainActor static func main() async throws {
        signal(SIGPIPE, SIG_IGN)
        _ = NSApplication.shared
        NSApp.setActivationPolicy(.prohibited)
        try DesktopController.verifyReadinessIsolation()
        if CommandLine.arguments.contains("--readiness-only") { return }
        try verifyOriginalSaveStaging()
        DesktopController.verifyWorkspacePreferences()
        try DesktopController.verifyLiveInputSelection()
        try await DesktopController.verifySpeechSelectionIsolation()
        try await DesktopController.verifyAudioSelectionIsolation()
        try await DesktopController.verifyHostAuditContracts()
        try await DesktopController.verifyTranscriptAudio()
        try await verifyReopenedTracks()
        try await DesktopController.verifySpeakerReceipts()
        try await verifyCaptureBoundaries()
        try verifyConsentGatedSpeakerRelay()
        try verifySpeakerResampling()
        try await verifySpeakerBacklog()
        try await verifySpeakerBackpressure()
        try await verifySpeakerPreparation()
        try await verifyAuthorizedFirstSecond()
        try await DesktopController.verifyQuitRequiresLocalReceipt()
        try await DesktopController.verifyLateHelperExit()
        try await DesktopController.verifyConfigRecovery()
        try await DesktopController.verifyOutboxBatchReplayAndFallback()
        if CommandLine.arguments.contains("--headless-quit-only") { return }
        try await DesktopController.verifyCaptureFinishWatchdog()
        try await DesktopController.verifyParallelStartupFailureRecovery()
    }
}
