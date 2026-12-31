import AppKit
import AudioCore
import AVFoundation
import CoreAudio
import CryptoKit
import Foundation

private struct Command: Decodable {
    let command: String
    var meetingID: String?
    var source: AudioSourceKind?
    var sources: [AudioSourceKind]?
    var locale: String?
    var allowDownload: Bool?
    var seconds: Int?
    var processID: Int32?
    var recordingDirectory: String?
    var captureEpoch: String?
    var routeToken: String?
    var routeIDs: [String: String]?
    var outbox: String?
    var speech: SpeechSessionConfig?
    var leaseExpiresUptime: Double?
    var testID: String?
    var sampleVersion: String?
    var kind: String?
    var localProvider: String?
    var preferredLocalProvider: String?
    var fallbackToApple: Bool?
    var resumeCloudAudio: Bool?
    var hotwords: [String]?
    var speakerTracks: [SpeakerLiveTrackTarget]?
    var speakerPrebufferEnabled: Bool?
    var speakerSessionID: String?
    var authorizationGeneration: Int?
    var restoredAt: Double?
    var resumeRequestID: String?
    enum CodingKeys: String, CodingKey {
        case command, source, sources, locale, seconds, outbox, speech, kind, localProvider, hotwords
        case preferredLocalProvider = "preferred_local_provider"
        case fallbackToApple = "fallback_to_apple"
        case resumeCloudAudio = "resume_cloud_audio"
        case leaseExpiresUptime = "lease_expires_uptime", testID = "test_id"
        case sampleVersion = "sample_version"
        case routeToken = "route_token"
        case routeIDs = "route_ids"
        case meetingID = "meeting_id", allowDownload = "allow_download"
        case processID = "process_id"
        case recordingDirectory = "recording_directory", captureEpoch = "capture_epoch"
        case speakerTracks = "speaker_tracks"
        case speakerPrebufferEnabled = "speaker_prebuffer_enabled"
        case speakerSessionID = "speaker_session_id"
        case authorizationGeneration = "authorization_generation"
        case restoredAt = "restored_at"
        case resumeRequestID = "resume_request_id"
    }
}

/// Pipe writes stay off the capture actor. Durable events use the outbox;
/// the pipe is for display updates, control notices and probe results.
private final class JSONLWriter: @unchecked Sendable {
    private let queue = DispatchQueue(label: "com.zsjh.audio.jsonl")
    private let lock = NSLock()
    private let encoderLock = NSLock()
    private let encoder = JSONEncoder()
    private var pending = 0
    private var latest: [String: Data] = [:]
    private var failed = false
    var onFailure: (() -> Void)?

    func write(_ event: AudioEvent) {
        encoderLock.lock()
        let encoded = try? encoder.encode(event)
        encoderLock.unlock()
        guard let data = encoded else { return }
        let key = CaptureEventOutbox.replaceable(event.type)
            ? "\(event.streamID)/\(event.type)/\(event.segmentID ?? "")" : nil
        write(data, replacing: key)
    }

    func write(_ value: [String: Any]) {
        if let data = try? JSONSerialization.data(withJSONObject: value) { write(data, replacing: nil) }
    }

    private func write(_ payload: Data, replacing key: String?) {
        lock.lock()
        defer { lock.unlock() }
        guard !failed else { return }
        if let key {
            if latest[key] != nil { latest[key] = payload; return }
            guard latest.count < 32 else { return }
            latest[key] = payload
        } else {
            guard pending + payload.count <= 2_000_000 else { return }
            pending += payload.count
        }
        queue.async { [self] in
            lock.lock()
            let value = key.flatMap { latest.removeValue(forKey: $0) } ?? payload
            let outputAvailable = !failed
            lock.unlock()
            if outputAvailable {
                var line = value
                line.append(10)
                do { try FileHandle.standardOutput.write(contentsOf: line) }
                catch {
                    lock.lock(); let notify = !failed; failed = true; lock.unlock()
                    if notify { onFailure?() }
                }
            }
            if key == nil { lock.lock(); pending -= payload.count; lock.unlock() }
        }
    }

    func flush() async { await withCheckedContinuation { continuation in queue.async { continuation.resume() } } }
}

/// Query permission in the same helper identity that will actually capture.
@MainActor
final class ReadinessDevices {
    private let listener: AudioObjectPropertyListenerBlock
    nonisolated private static let input = kAudioHardwarePropertyDefaultInputDevice
    nonisolated private static let output = kAudioHardwarePropertyDefaultOutputDevice

    init(changed: @escaping @MainActor () -> Void) {
        listener = { _, _ in Task { @MainActor in changed() } }
        for selector in [Self.input, Self.output] {
            var address = Self.address(selector)
            AudioObjectAddPropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject), &address, .main, listener)
        }
    }

    deinit {
        for selector in [Self.input, Self.output] {
            var address = Self.address(selector)
            AudioObjectRemovePropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject), &address, .main, listener)
        }
    }

    nonisolated private static func address(_ selector: AudioObjectPropertySelector) -> AudioObjectPropertyAddress {
        AudioObjectPropertyAddress(mSelector: selector, mScope: kAudioObjectPropertyScopeGlobal,
                                   mElement: kAudioObjectPropertyElementMain)
    }

    private func device(_ selector: AudioObjectPropertySelector) -> (id: String, name: String) {
        var id = AudioObjectID(kAudioObjectUnknown)
        var size = UInt32(MemoryLayout<AudioObjectID>.size)
        var address = Self.address(selector)
        guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &address, 0, nil, &size, &id) == noErr,
              id != kAudioObjectUnknown else { return ("", "") }
        var name = "" as CFString
        address = Self.address(kAudioObjectPropertyName)
        size = UInt32(MemoryLayout<CFString>.size)
        let status = withUnsafeMutablePointer(to: &name) {
            AudioObjectGetPropertyData(id, &address, 0, nil, &size, $0)
        }
        return (String(id), status == noErr ? name as String : "")
    }

    func snapshot() -> [String: String] {
        let input = device(Self.input)
        let output = device(Self.output)
        let permission: String
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized: permission = "authorized"
        case .notDetermined: permission = "notDetermined"
        case .denied: permission = "denied"
        default: permission = "restricted"
        }
        return [
            "inputDeviceID": input.id, "inputDevice": input.name,
            "outputDeviceID": output.id, "outputDevice": output.name,
            "microphonePermission": permission,
        ]
    }
}

private func sampleURL() throws -> URL {
    guard let sample = Bundle.main.url(forResource: "speech-probe-zh-CN", withExtension: "wav"),
          FileManager.default.isReadableFile(atPath: sample.path) else {
        throw AudioCoreError.invalidConfig("缺少测试音频，请重新安装应用。")
    }
    return sample
}

// During synchronous HAL setup the main actor cannot handle stdin EOF.
// Only this pre-IO interval can exit without going through normal sealing.
final class InitialTapGuard: @unchecked Sendable {
    private let lock = NSLock()
    private var timer: DispatchSourceTimer?
    func setConfiguring(_ active: Bool) {
        lock.withLock {
            // Check on both edges too: permission can return between timer
            // ticks. A reparented helper must never start IO in that gap.
            if getppid() <= 1 { _exit(0) }
            timer?.cancel()
            timer = nil
            guard active else { return }
            let check = DispatchSource.makeTimerSource(queue: .global(qos: .userInitiated))
            check.schedule(deadline: .now() + .milliseconds(500), repeating: .milliseconds(250))
            check.setEventHandler { [weak self] in
                guard let self else { return }
                self.lock.withLock {
                    if self.timer != nil && getppid() <= 1 {
                        // The abandoned main thread may hold framework locks.
                        // No device has started, so no frames need draining.
                        _exit(0)
                    }
                }
            }
            timer = check
            check.resume()
        }
    }
}

@MainActor
private final class Host {
    let core = AudioCore()
    let writer = JSONLWriter()
    var startTask: Task<Void, Never>?
    var closing = false
    private var outbox: CaptureEventOutbox.Writer?
    private var lease: SpeechLease?
    private var probe: Task<Void, Never>?
    private var currentEpoch: String?
    private var probeID: String?
    private var readiness: Task<Void, Never>?
    private var readinessID: String?
    private var lastDevices: [String: String] = [:]
    private var routeToken: String?
    private lazy var devices = ReadinessDevices { [weak self] in self?.reportDevices() }
    private var sealingTask: Task<Void, Never>?
    private var resumeSequence: UInt64 = 0
    private var pendingResumeLeaseUptime: (epoch: String, expiresUptime: Double)?
    var currentLeaseForTesting: SpeechLease? { lease }

    init() {
        core.onRouteState = { [weak self] source, state, cloud in
            guard let self, let epoch = self.currentEpoch else { return }
            if cloud && (state == "reconnecting" || state == "consent") { self.routeToken = UUID().uuidString }
            self.writer.write(["type": "capture.route", "capture_epoch": epoch,
                               "source": source.rawValue, "state": state, "cloud": cloud,
                               "route_token": self.routeToken ?? ""])
        }
        core.onSpeakerAttached = { [weak self] meeting, epoch, sid, sources in
            guard let self, self.currentEpoch == epoch else { return }
            self.writer.write([
                "type": "speaker.attached",
                "meeting_id": meeting,
                "capture_epoch": epoch,
                "speaker_session_id": sid,
                "sources": sources,
            ])
        }
        core.onEvent = { [weak self] event in
            guard let self else { return }
            self.outbox?.submit(event)
            self.writer.write(event)
            if event.type == "audio.status", event.state == "stopped" {
                // The core may report a startup error immediately after a
                // failed stop. Schedule the seal after this delivery turns over.
                self.sealingTask?.cancel()
                self.sealingTask = Task { @MainActor [weak self, journal = self.outbox, lease = self.lease] in
                    lease?.revoke()
                    await self?.sealOutbox(journal, epoch: event.captureEpoch)
                }
            }
        }
        writer.onFailure = {
            FileHandle.standardError.write(Data("Audio display pipe unavailable; reliable events remain in the capture outbox.\n".utf8))
        }
    }

    private func startProbe(_ command: Command) {
        guard probe == nil, readiness == nil, let id = command.testID, let kind = command.kind,
              let config = command.speech, ["live", "file"].contains(kind) else { return }
        probeID = id
        probe = Task { @MainActor [weak self] in
            guard let self else { return }
            let start = ContinuousClock.now
            var report: [String: Any] = ["type": "speech.probe", "test_id": id, "succeeded": false, "text": ""]
            do {
                let sample = try sampleURL()
                let contents = try Data(contentsOf: sample, options: .mappedIfSafe)
                let version = SHA256.hash(data: contents).map { String(format: "%02x", $0) }.joined()
                guard version == command.sampleVersion else {
                    throw AudioCoreError.invalidConfig("测试音频与当前版本不一致，请重新安装应用。")
                }
                report["sample_version"] = version
                report["text"] = try await SpeechProbe.run(config: config, kind: kind, sampleURL: sample)
                report["succeeded"] = true
            } catch is CancellationError {
                report["error"] = "测试已取消。"
            } catch {
                report["error"] = error.localizedDescription
            }
            let elapsed = start.duration(to: .now).components
            report["duration_ms"] = max(0, Int(elapsed.seconds) * 1000 + Int(elapsed.attoseconds / 1_000_000_000_000_000))
            self.writer.write(report)
            self.probeID = nil
            self.probe = nil
        }
    }

    private func reportDevices() {
        let current = devices.snapshot()
        let previous = lastDevices
        lastDevices = current
        if !previous.isEmpty {
            if current["inputDeviceID"] != previous["inputDeviceID"] { core.routeChanged(.microphone) }
            if current["outputDeviceID"] != previous["outputDeviceID"] { core.routeChanged(.system) }
        }
        writer.write(["type": "readiness.devices", "devices": current])
    }

    private func startReadiness(_ command: Command) {
        guard let id = command.testID, UUID(uuidString: id) != nil else { return }
        func publish(_ result: [String: Any]) {
            writer.write(["type": "readiness.probe", "test_id": id, "result": result])
        }
        guard readiness == nil, probe == nil, core.state == "idle" || core.state == "stopped" else {
            publish(["status": "failed", "reason": "busy"])
            return
        }
        readinessID = id
        readiness = Task { @MainActor [self] in
            defer { readinessID = nil; readiness = nil }
            reportDevices()
            let result = await ReadinessProbe.run(source: command.source, provider: command.localProvider,
                                                  sample: command.source == nil ? try? sampleURL() : nil,
                                                  progress: publish)
            reportDevices()
            publish(Task.isCancelled ? ["status": "cancelled"] : result)
        }
    }

    private func remainingLease(_ command: Command) -> Double {
        max(0, (command.leaseExpiresUptime ?? 0) - ProcessInfo.processInfo.systemUptime)
    }

    func dispatch(_ line: String) {
        guard !closing else { return }
        guard line.utf8.count <= 16_384, let data = line.data(using: .utf8) else {
            core.reportError(code: "invalid_command", detail: "Command exceeds 16 KiB."); return
        }
        do {
            let command = try JSONDecoder().decode(Command.self, from: data)
            switch command.command {
            case "readiness_devices": reportDevices()
            case "readiness_probe": startReadiness(command)
            case "cancel_readiness_probe":
                if command.testID == readinessID { readiness?.cancel() }
            case "capture_probe":
                guard readiness == nil else { return }
                guard let meeting = command.meetingID, let processID = command.processID,
                      processID > 0, let seconds = command.seconds, (1...30).contains(seconds) else {
                    core.reportError(code: "invalid_command", detail: "capture_probe requires meeting_id, synthetic process_id, and seconds:1...30."); return
                }
                startTask = Task { [self] in
                    guard !closing, !Task.isCancelled else { return }
                    do {
                        try await core.start(AudioConfig(meetingID: meeting, transcribe: false, includedProcessID: processID,
                            recordingDirectory: command.recordingDirectory.map { URL(fileURLWithPath: $0, isDirectory: true) },
                            captureEpoch: command.captureEpoch))
                        try await Task.sleep(for: .seconds(seconds))
                        await core.stop()
                    } catch is CancellationError { }
                    catch { core.reportError(code: "capture_probe_failed", detail: error.localizedDescription) }
                }
            case "start":
                // Keep the active epoch, journal, lease and startup task intact.
                guard readiness == nil, core.state == "idle" || core.state == "stopped" else {
                    core.reportError(code: "start_rejected", detail: AudioCoreError.alreadyRunning.localizedDescription)
                    return
                }
                guard let meeting = command.meetingID else {
                    core.reportError(code: "invalid_command", detail: "start requires meeting_id."); return
                }
                reportDevices()
                resumeSequence &+= 1
                pendingResumeLeaseUptime = nil
                routeToken = nil
                currentEpoch = command.captureEpoch
                sealingTask?.cancel(); sealingTask = nil
                let sources = command.sources ?? [command.source ?? .system]
                if let directory = command.outbox, let epoch = command.captureEpoch {
                    outbox = CaptureEventOutbox.Writer(directory: URL(fileURLWithPath: directory, isDirectory: true),
                        manifest: .init(meetingID: meeting, epoch: epoch, sources: sources)) { [weak self] in
                        Task { @MainActor [weak self] in
                            guard let self, self.currentEpoch == epoch else { return }
                            self.core.pauseRecognitionForDeliveryBacklog()
                        }
                    }
                } else { outbox = nil }
                lease?.revoke()
                if let speech = command.speech, speech.provider != "qwen_local" && speech.provider != "apple_local" {
                    lease = SpeechLease(seconds: remainingLease(command))
                    for source in sources {
                        let key = source == .microphone ? "inputDeviceID" : "outputDeviceID"
                        if let expected = command.routeIDs,
                           expected[key] != lastDevices[key] || lastDevices[key]?.isEmpty != false {
                            lease?.revoke()
                        }
                    }
                } else {
                    lease = nil
                }
                // Enter preparing synchronously. A speaker_stop already waiting
                // on stdin must not race ahead of the initial capture grant.
                startTask = Task.immediate { @MainActor [self] in
                    guard !closing, !Task.isCancelled else { return }
                    do {
                        try await core.start(AudioConfig(meetingID: meeting,
                            sources: sources, locale: command.locale ?? "zh-CN",
                            includedProcessID: command.processID,
                            recordingDirectory: command.recordingDirectory.map { URL(fileURLWithPath: $0, isDirectory: true) },
                            captureEpoch: command.captureEpoch,
                            speakerLiveTargets: command.speakerTracks ?? [],
                            speakerPrebufferEnabled: command.speakerPrebufferEnabled ?? false,
                            speakerSessionID: command.speakerSessionID,
                            authorizationGeneration: command.authorizationGeneration), speech: command.speech, lease: lease,
                            onInitialTapSetup: command.outbox == nil ? nil : InitialTapGuard().setConfiguring)
                        if currentEpoch == command.captureEpoch, core.state == "running",
                           lease?.isValid == false, let first = sources.first {
                            // A route changed while waiting for permission or
                            // between registration and command delivery.
                            core.onRouteState?(first, "consent", true)
                        }
                    } catch AudioCoreError.microphoneDenied {
                        core.reportError(code: "microphone_denied", detail: "麦克风权限未开启，请在系统设置中允许真实交互使用麦克风，再重新开始收听。")
                    } catch AudioCoreError.systemAudioDenied {
                        core.reportError(code: "system_audio_denied", detail: "系统音频权限未开启，请在系统设置中允许真实交互录制系统音频，再重新开始收听。")
                    } catch { core.reportError(code: "start_rejected", detail: error.localizedDescription) }
                }
            case "speech_lease":
                if let ep = command.captureEpoch, ep == currentEpoch {
                    if let lease {
                        lease.renew(seconds: remainingLease(command))
                    } else if pendingResumeLeaseUptime?.epoch == ep, let exp = command.leaseExpiresUptime {
                        pendingResumeLeaseUptime = (epoch: ep, expiresUptime: max(pendingResumeLeaseUptime?.expiresUptime ?? 0, exp))
                    }
                }
            case "speech_revoke":
                if command.captureEpoch == currentEpoch {
                    resumeSequence &+= 1
                    pendingResumeLeaseUptime = nil
                    lease?.revoke()
                }
            case "switch_to_local_only", "switchToLocalOnly", "reverify_local_only", "reverifyLocalOnly":
                resumeSequence &+= 1
                pendingResumeLeaseUptime = nil
                let isReverify = (command.command == "reverify_local_only" || command.command == "reverifyLocalOnly")
                let targetMeeting = command.meetingID ?? ""
                let requestedEpoch = command.captureEpoch ?? currentEpoch ?? ""
                if !requestedEpoch.isEmpty, requestedEpoch == currentEpoch {
                    // Phase 1: synchronous instant cloud cut-off BEFORE lease revocation or async suspension,
                    // preventing DashScope lease-revoke failure handlers from hijacking fallback to apple_local.
                    _ = LiveCaptureRecognition.blockCloudImmediately(
                        meetingID: targetMeeting,
                        captureEpoch: requestedEpoch
                    )
                    lease?.revoke()
                    lease = nil
                    _ = core.updateCloudResumeGrant(epoch: requestedEpoch, lease: nil, provider: nil, clearQueueFenceWhenLocal: true)
                    let hooks = LocalHotTakeoverHooks(
                        preferredLocalProvider: command.preferredLocalProvider,
                        allowAppleFallback: command.fallbackToApple,
                        hotwords: command.hotwords ?? []
                    )
                    let startup = startTask
                    Task { @MainActor [weak self] in
                        guard let self else { return }
                        if self.core.state == "preparing" {
                            await startup?.value
                        }
                        let receipt = isReverify
                            ? await LiveCaptureRecognition.reverifyEpochLocalOnly(
                                meetingID: targetMeeting,
                                captureEpoch: requestedEpoch,
                                hooks: hooks
                            )
                            : await LiveCaptureRecognition.switchEpochToLocalOnly(
                                meetingID: targetMeeting,
                                captureEpoch: requestedEpoch,
                                hooks: hooks
                            )
                        if self.currentEpoch == requestedEpoch {
                            _ = self.core.updateCloudResumeGrant(
                                epoch: requestedEpoch,
                                lease: nil,
                                provider: receipt.fallbackProvider,
                                clearQueueFenceWhenLocal: true
                            )
                        }
                        self.writer.write(receipt.eventDictionary())
                    }
                } else {
                    let mismatch = LocalOnlySwitchReceipt(
                        meetingID: targetMeeting,
                        captureEpoch: requestedEpoch,
                        cloudStopped: currentEpoch == nil,
                        bufferCleared: currentEpoch == nil,
                        fallbackProvider: "local_asr_unavailable"
                    )
                    writer.write(mismatch.eventDictionary())
                }
            case "resume_from_local_only", "resumeFromLocalOnly":
                resumeSequence &+= 1
                let expectedSeq = resumeSequence
                let targetMeeting = command.meetingID ?? ""
                let requestedEpoch = command.captureEpoch ?? currentEpoch ?? ""
                let wantCloudAudio = command.resumeCloudAudio ?? false
                let resumeFenceUptime = DispatchTime.now().uptimeNanoseconds
                if !requestedEpoch.isEmpty, requestedEpoch == currentEpoch {
                    // B1 + B2: Synchronously fence ALL capture streams on EVERY resume (including text-only resume!)
                    // BEFORE lifting local-only or advancing recognizer generation, so pre-resume queued PCM is never
                    // uploaded to cloud OR attributed to the new text-model authorization generation!
                    core.fencePreResumeCaptureQueue(epoch: requestedEpoch, notBefore: resumeFenceUptime)
                }
                pendingResumeLeaseUptime = wantCloudAudio
                    ? (epoch: requestedEpoch, expiresUptime: command.leaseExpiresUptime ?? 0)
                    : nil
                let startup = startTask
                Task { @MainActor [weak self] in
                    guard let self, !self.closing else { return }
                    if !requestedEpoch.isEmpty, requestedEpoch == self.currentEpoch, self.core.state == "preparing" {
                        await startup?.value
                    }
                    guard !self.closing else { return }
                    let overrideUptime = (self.pendingResumeLeaseUptime?.epoch == requestedEpoch)
                        ? self.pendingResumeLeaseUptime?.expiresUptime
                        : nil
                    if self.resumeSequence == expectedSeq {
                        self.pendingResumeLeaseUptime = nil
                    }
                    guard self.resumeSequence == expectedSeq,
                          (requestedEpoch.isEmpty || self.currentEpoch == nil || self.currentEpoch == requestedEpoch) else {
                        var abortedReply: [String: Any] = [
                            "type": "speech.local_only_resumed",
                            "meeting_id": targetMeeting,
                            "capture_epoch": requestedEpoch,
                            "cloud_audio_resumed": false,
                            "buffer_cleared": false,
                        ]
                        if let reqID = command.resumeRequestID, !reqID.isEmpty {
                            abortedReply["resume_request_id"] = reqID
                        }
                        self.writer.write(abortedReply)
                        return
                    }
                    await self.finishResumeFromLocalOnly(
                        command,
                        targetMeeting: targetMeeting,
                        requestedEpoch: requestedEpoch,
                        expectedSeq: expectedSeq,
                        resumeFenceUptime: resumeFenceUptime,
                        overrideExpiresUptime: overrideUptime
                    )
                }
            case "speaker_arm":
                if let epoch = command.captureEpoch, epoch == currentEpoch,
                   let sid = command.speakerSessionID, !sid.isEmpty,
                   let starts = core.armSpeakerProcessing(epoch: epoch, sessionID: sid) {
                    var encodedStarts: [String: NSNumber] = [:]
                    for (k, v) in starts { encodedStarts[k] = NSNumber(value: v) }
                    writer.write([
                        "type": "speaker.armed",
                        "meeting_id": command.meetingID ?? "",
                        "capture_epoch": epoch,
                        "speaker_session_id": sid,
                        "authorized_start_frames": encodedStarts,
                    ])
                }
            case "speaker_attach":
                if let epoch = command.captureEpoch, epoch == currentEpoch,
                   let sid = command.speakerSessionID, !sid.isEmpty,
                   let tracks = command.speakerTracks, !tracks.isEmpty {
                    _ = core.attachSpeakerProcessing(epoch: epoch, sessionID: sid, targets: tracks)
                }
            case "speaker_stop":
                if let epoch = command.captureEpoch {
                    core.revokeSpeakerProcessing(epoch: epoch, sessionID: command.speakerSessionID)
                }
            case "speech_probe": startProbe(command)
            case "cancel_speech_probe":
                if command.testID == probeID { probe?.cancel() }
            case "resume_cloud":
                reportDevices()
                guard let epoch = command.captureEpoch, epoch == currentEpoch,
                      let token = command.routeToken, token == routeToken,
                      let speech = command.speech else { return }
                let fresh = SpeechLease(seconds: remainingLease(command))
                if core.replaceCloudGrant(epoch: epoch, speech: speech, lease: fresh) {
                    lease = fresh
                    routeToken = nil
                    writer.write(["type": "capture.cloud_resumed", "capture_epoch": epoch, "route_token": token])
                }
            case "retry_routes":
                if command.captureEpoch == currentEpoch { core.retryRoutes() }
            case "stop":
                if let epoch = command.captureEpoch, epoch != currentEpoch { return }
                resumeSequence &+= 1
                pendingResumeLeaseUptime = nil
                startTask?.cancel()
                Task { await core.stop() }
            case "status": core.reportStatus()
            case "model_status":
                Task {
                    let locale = command.locale ?? "zh-CN"
                    core.reportModelStatus(locale: locale, status: await LocalSpeechModels.status(locale: locale))
                }
            case "install_model":
                guard command.allowDownload == true else {
                    core.reportError(code: "download_not_requested", detail: "install_model requires allow_download:true."); return
                }
                Task {
                    let locale = command.locale ?? "zh-CN"
                    do {
                        try await LocalSpeechModels.install(locale: locale)
                        core.reportModelStatus(locale: locale, status: await LocalSpeechModels.status(locale: locale))
                    } catch { core.reportError(code: "model_install_failed", detail: error.localizedDescription) }
                }
            case "quit":
                closing = true; startTask?.cancel()
                Task { await finish(); exit(0) }
            default: core.reportError(code: "unknown_command", detail: "Use start, stop, status, model_status, install_model, capture_probe or quit.")
            }
        } catch { core.reportError(code: "invalid_command", detail: "Expected one JSON command per line.") }
    }

    func shutdown() async {
        closing = true; resumeSequence &+= 1; pendingResumeLeaseUptime = nil; startTask?.cancel()
        await finish()
    }

    private func finishResumeFromLocalOnly(
        _ command: Command,
        targetMeeting: String,
        requestedEpoch: String,
        expectedSeq: UInt64,
        resumeFenceUptime: UInt64,
        overrideExpiresUptime: Double?
    ) async {
        let wantCloudAudio = command.resumeCloudAudio ?? false
        if !requestedEpoch.isEmpty, requestedEpoch == currentEpoch {
            core.fencePreResumeCaptureQueue(epoch: requestedEpoch, notBefore: resumeFenceUptime)
        }
        var freshLease: SpeechLease?
        var validCloudSpeech: SpeechSessionConfig?
        if wantCloudAudio,
           !requestedEpoch.isEmpty,
           requestedEpoch == currentEpoch,
           let sp = command.speech,
           !sp.provider.isEmpty,
           sp.provider != "qwen_local",
           sp.provider != "apple_local",
           sp.provider != "local_asr_unavailable" {
            let effectiveUptime = max(command.leaseExpiresUptime ?? 0, overrideExpiresUptime ?? 0)
            let remaining: Double
            if effectiveUptime > 0 {
                remaining = max(0, effectiveUptime - ProcessInfo.processInfo.systemUptime)
            } else {
                remaining = remainingLease(command)
            }
            if remaining > 0 {
                let candidateLease = SpeechLease(seconds: remaining)
                if candidateLease.isValid {
                    freshLease = candidateLease
                    validCloudSpeech = sp
                    // Bind candidateLease to Host & AudioCore before awaiting `task-started` so route changes,
                    // `speech_revoke`, or `speech_lease` renewals during handshake take effect immediately!
                    lease?.revoke()
                    lease = candidateLease
                    _ = core.updateCloudResumeGrant(
                        epoch: requestedEpoch,
                        lease: candidateLease,
                        provider: sp.provider,
                        notBefore: resumeFenceUptime
                    )
                }
            }
        }
        let res = await LiveCaptureRecognition.resumeEpochFromLocalOnly(
            meetingID: targetMeeting,
            captureEpoch: requestedEpoch,
            resumeCloudAudio: wantCloudAudio && validCloudSpeech != nil && freshLease != nil,
            cloudConfig: validCloudSpeech,
            lease: freshLease,
            authorizationGeneration: command.authorizationGeneration,
            restoredAt: command.restoredAt ?? Date().timeIntervalSince1970,
            onAllTracksHandshakeConfirmed: { [weak self] in
                guard let self, !requestedEpoch.isEmpty, self.currentEpoch == requestedEpoch else { return }
                self.core.fencePreResumeCaptureQueue(
                    epoch: requestedEpoch,
                    notBefore: DispatchTime.now().uptimeNanoseconds
                )
            }
        )
        let confirmed = !closing
            && resumeSequence == expectedSeq
            && (requestedEpoch.isEmpty || currentEpoch == requestedEpoch)
            && res.cloudAudioResumed
            && validCloudSpeech != nil
            && (freshLease?.isValid == true)
        if !confirmed {
            freshLease?.revoke()
            if lease === freshLease {
                lease = nil
            }
            if wantCloudAudio {
                if resumeSequence == expectedSeq {
                    lease?.revoke()
                    lease = nil
                }
                if !requestedEpoch.isEmpty, requestedEpoch == currentEpoch, resumeSequence == expectedSeq {
                    _ = LiveCaptureRecognition.blockCloudImmediately(
                        meetingID: targetMeeting,
                        captureEpoch: requestedEpoch
                    )
                    _ = core.updateCloudResumeGrant(
                        epoch: requestedEpoch,
                        lease: nil,
                        provider: nil,
                        clearQueueFenceWhenLocal: true
                    )
                }
            }
        }
        var reply: [String: Any] = [
            "type": "speech.local_only_resumed",
            "meeting_id": targetMeeting,
            "capture_epoch": requestedEpoch,
            "cloud_audio_resumed": confirmed,
            "buffer_cleared": res.bufferCleared,
        ]
        if let reqID = command.resumeRequestID, !reqID.isEmpty {
            reply["resume_request_id"] = reqID
        }
        writer.write(reply)
    }

    private func finish() async {
        lease?.revoke()
        probe?.cancel()
        readiness?.cancel()
        await readiness?.value
        await core.stop()
        await QwenASRClient.shared.shutdown()
        await sealingTask?.value
        await writer.flush()
    }

    private func sealOutbox(_ journal: CaptureEventOutbox.Writer?, epoch: String) async {
        guard let journal else { return }
        for attempt in 0..<3 {
            guard !Task.isCancelled, currentEpoch == epoch else { return }
            journal.seal()
            do {
                try await journal.flush()
                return
            } catch {
                core.reportError(code: "outbox_seal_failed",
                    detail: "录音已停止，但收尾记录无法写入。请检查磁盘空间和会议目录权限；本机文件已保留。")
                guard attempt < 2 else { return }
                do { try await Task.sleep(for: .milliseconds(500 * (attempt + 1))) } catch { return }
            }
        }
    }
}

@main
struct AudioHelperMain {
    @MainActor static func main() async {
        signal(SIGPIPE, SIG_IGN)
        if CommandLine.arguments.contains("--help") {
            print("ZSJH AudioHelper: JSONL stdin commands start/stop/status/model_status/install_model/quit. No capture until explicit start. See native/README.md.")
            return
        }
        if CommandLine.arguments.contains("--speech-probe-info") {
            do {
                let info = try await AudioFileInfo.inspect(sampleURL())
                print("{\"ready\":true,\"duration_ms\":\(info.durationMS),\"bytes\":\(info.bytes)}")
            } catch {
                FileHandle.standardError.write(Data((error.localizedDescription + "\n").utf8))
                exit(66)
            }
            return
        }
        _ = NSApplication.shared
        NSApp.setActivationPolicy(.accessory)
        signal(SIGTERM, SIG_IGN)
        let sigTermSource = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .global(qos: .userInitiated))
        sigTermSource.setEventHandler {
            QwenASRClient.shared.terminateProcessSynchronously()
            VeraChildProcessRegistry.terminateDirectManagedChildrenSynchronously(names: ["ZSJHQwenASR"])
            exit(0)
        }
        sigTermSource.resume()
        let host = Host()
        if CommandLine.arguments.contains("--model-status") {
            let locale = "zh-CN"
            host.core.reportModelStatus(locale: locale, status: await LocalSpeechModels.status(locale: locale))
            await host.writer.flush(); return
        }
        let (commands, input) = AsyncStream.makeStream(of: String.self, bufferingPolicy: .bufferingOldest(32))
        DispatchQueue.global(qos: .userInitiated).async {
            while let line = readLine() {
                if case .dropped = input.yield(line) {
                    FileHandle.standardError.write(Data("Command queue exhausted; closing capture.\n".utf8))
                    break
                }
            }
            input.finish()
        }
        for await line in commands { host.dispatch(line) }
        await host.shutdown()
    }
}
