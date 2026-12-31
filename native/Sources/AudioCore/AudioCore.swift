import Accelerate
import AppKit
import AVFoundation
import Foundation

/// Owns capture and local recording. Recognition uses the task's fixed speech
/// configuration and cannot stop the capture devices.
@MainActor
public final class AudioCore {
    public var onEvent: ((AudioEvent) -> Void)?
    public var onRouteState: ((AudioSourceKind, String, Bool) -> Void)?
    private var captureLease: SpeechLease?
    public var onSpeakerAttached: ((_ meeting: String, _ epoch: String, _ sessionID: String, _ sources: [String]) -> Void)?
    public private(set) var state = "idle"
    private var config: AudioConfig?
    private var activeSpeechProvider: String?
    private var generation: UUID?
    private var epoch = UUID().uuidString
    private var controlSeq = 0
    private var streams: [CaptureStream] = []
    private final class SpeakerSession {
        let id: String
        let starts: [String: UInt64]
        var pendingTargets: [AudioSourceKind: SpeakerLiveTrackTarget] = [:]

        init(id: String, starts: [String: UInt64]) {
            self.id = id
            self.starts = starts
        }
    }
    private var speakerSession: SpeakerSession?
    private var retiredSpeakerSessions: Set<String> = []
    private var echoTracker = EchoBleedTracker()
    private var stopTask: Task<Void, Never>?
    private var sleepObserver: NSObjectProtocol?

    private let makeSource: (AudioSourceKind, AudioConfig) -> any CapturedAudioSource
    private let makeSocket: ((URLRequest) -> any DashScopeSocket)?
    private let retryDelay: (@Sendable (Int) -> Duration)?
    private let makeSpeakerFeed: ((String, String, AudioSourceKind) -> SpeakerAudioFeed?)?
    private let requestMicrophoneAccess: () async -> Bool

    public convenience init() {
        self.init(makeSource: { kind, config in
            if kind == .system {
                let tap = SystemAudioTap()
                tap.includedProcessID = config.includedProcessID
                return tap
            }
            return MicrophoneSource()
        })
    }

    init(makeSource: @escaping (AudioSourceKind, AudioConfig) -> any CapturedAudioSource,
         makeSocket: ((URLRequest) -> any DashScopeSocket)? = nil,
         retryDelay: (@Sendable (Int) -> Duration)? = nil,
         makeSpeakerFeed: ((String, String, AudioSourceKind) -> SpeakerAudioFeed?)? = nil,
         requestMicrophoneAccess: @escaping () async -> Bool = { await AVCaptureDevice.requestAccess(for: .audio) }) {
        self.makeSpeakerFeed = makeSpeakerFeed
        self.requestMicrophoneAccess = requestMicrophoneAccess
        self.makeSource = makeSource
        self.makeSocket = makeSocket
        self.retryDelay = retryDelay
    }

    public func start(_ requested: AudioConfig, speech: SpeechSessionConfig? = nil, lease: SpeechLease? = nil,
                      onInitialTapSetup: ((Bool) -> Void)? = nil) async throws {
        #if !arch(arm64)
        throw AudioCoreError.unsupportedMachine
        #endif
        guard !requested.meetingID.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              requested.meetingID.count <= 200, !requested.sources.isEmpty,
              Set(requested.sources).count == requested.sources.count, !requested.sources.contains(.file),
              requested.locale.count <= 80 else {
            throw AudioCoreError.invalidConfig("meeting_id, unique sources and a valid locale are required.")
        }
        if (state == "preparing" || state == "running") && config == requested {
            reportStatus(); return
        }
        guard state == "idle" || state == "stopped" else { throw AudioCoreError.alreadyRunning }
        let token = UUID()
        generation = token; epoch = requested.captureEpoch ?? UUID().uuidString; controlSeq = 0
        config = requested; activeSpeechProvider = speech?.provider; state = "preparing"
        captureLease = lease
        speakerSession = nil
        retiredSpeakerSessions.removeAll()
        if requested.speakerPrebufferEnabled, let sid = requested.speakerSessionID,
           let captureEpoch = requested.captureEpoch {
            _ = armSpeakerProcessing(epoch: captureEpoch, sessionID: sid)
            if !requested.speakerLiveTargets.isEmpty {
                attachSpeakerProcessing(epoch: captureEpoch, sessionID: sid, targets: requested.speakerLiveTargets)
            }
        }
        reportStatus()
        do {
            if requested.sources.contains(.microphone) {
                let permitted = await requestMicrophoneAccess()
                guard generation == token, !Task.isCancelled else { return }
                guard permitted else { throw AudioCoreError.microphoneDenied }
            }
            echoTracker = EchoBleedTracker()
            let epochStartNs = DispatchTime.now().uptimeNanoseconds
            let overflowGate = FailureGate()
            for kind in requested.sources {
                guard generation == token, !Task.isCancelled else { return }
                let stream = try CaptureStream(config: requested, epoch: epoch, epochStartNs: epochStartNs, kind: kind,
                                           makeSource: { [makeSource] in makeSource(kind, requested) },
                                           onRoute: { [weak self] status in
                    guard let self, self.generation == token else { return }
                    if status == "reconnecting" { self.captureLease?.revoke() }
                    self.onRouteState?(kind, status, self.captureLease != nil)
                },
                                           echoTracker: echoTracker, overflowGate: overflowGate,
                                           speakerFeed: makeSpeakerFeed?(requested.meetingID, epoch, kind),
                                           onEvent: { [weak self] event in self?.onEvent?(event) },
                                           onFailure: { [weak self] code, detail in
                    self?.failCapture(code: code, detail: detail)
                })
                streams.append(stream)
                // Permission may have taken seconds. Apply the latest grant
                // before start(), which can synchronously deliver the first PCM.
                if let session = speakerSession {
                    _ = stream.armSpeakerProcessing(sessionID: session.id)
                }
            }
            if let session = speakerSession, !session.pendingTargets.isEmpty {
                let targets = Array(session.pendingTargets.values)
                session.pendingTargets.removeAll()
                attachSpeakerProcessing(epoch: epoch, sessionID: session.id, targets: targets)
            }
            for (index, stream) in streams.enumerated() {
                guard generation == token, !Task.isCancelled else { return }
                try stream.start(initialTapSetup: index == 0 ? onInitialTapSetup : nil)
            }
            guard generation == token else { return }
            state = "running"
            sleepObserver = NSWorkspace.shared.notificationCenter.addObserver(
                forName: NSWorkspace.willSleepNotification, object: nil, queue: .main
            ) { [weak self] _ in
                Task { @MainActor in
                    guard self?.generation == token else { return }
                    self?.failCapture(code: "system_sleep", detail: "System sleep interrupted capture; restart creates a new epoch.")
                }
            }
            reportStatus()
            for stream in streams {
                stream.startRecognition(speech: speech, lease: lease, makeSocket: makeSocket, retryDelay: retryDelay) { [weak self] status in
                    self?.reportModelStatus(locale: requested.locale, status: status)
                }
            }
        } catch {
            guard generation == token else { return }
            await stop(graceful: false)
            throw error
        }
    }

    public func routeChanged(_ kind: AudioSourceKind) {
        guard generation != nil, config?.sources.contains(kind) == true else { return }
        if state == "preparing", let captureLease {
            captureLease.revoke()
            return
        }
        guard state == "running" else { return }
        streams.first { $0.kind == kind }?.routeChanged()
    }

    public func retryRoutes() {
        guard state == "running", generation != nil else { return }
        for stream in streams where stream.isReconnecting { stream.routeChanged() }
    }

    public func replaceCloudGrant(epoch expected: String, speech: SpeechSessionConfig, lease: SpeechLease) -> Bool {
        guard expected == epoch, state == "running", activeSpeechProvider == speech.provider,
              captureLease?.isValid == false, lease.isValid,
              !streams.contains(where: { $0.isReconnecting }) else { return false }
        captureLease = lease
        let now = DispatchTime.now().uptimeNanoseconds
        for stream in streams { stream.replaceCloudGrant(speech, lease: lease, notBefore: now) }
        return true
    }

    public func fencePreResumeCaptureQueue(epoch expected: String, notBefore: UInt64 = DispatchTime.now().uptimeNanoseconds) {
        guard expected == epoch, (state == "running" || state == "preparing") else { return }
        for stream in streams {
            stream.setCloudNotBefore(notBefore)
        }
    }

    public func clearCloudCaptureQueueFenceForLocalASR(epoch expected: String) {
        guard expected == epoch, (state == "running" || state == "preparing") else { return }
        for stream in streams {
            stream.setCloudNotBefore(nil)
        }
    }

    @discardableResult
    public func updateCloudResumeGrant(
        epoch expected: String,
        lease: SpeechLease?,
        provider: String?,
        notBefore: UInt64? = nil,
        clearQueueFenceWhenLocal: Bool = false
    ) -> Bool {
        guard expected == epoch, (state == "running" || state == "preparing") else { return false }
        if let lease, lease.isValid, let provider,
           !provider.isEmpty,
           provider != "qwen_local",
           provider != "apple_local",
           provider != "local_asr_unavailable" {
            if captureLease !== lease {
                captureLease?.revoke()
            }
            captureLease = lease
            activeSpeechProvider = provider
            if let notBefore {
                for stream in streams { stream.setCloudNotBefore(notBefore) }
            }
            return true
        }
        captureLease?.revoke()
        captureLease = nil
        if clearQueueFenceWhenLocal {
            for stream in streams { stream.setCloudNotBefore(nil) }
        }
        if let provider, !provider.isEmpty {
            activeSpeechProvider = provider
        } else if activeSpeechProvider != "qwen_local" && activeSpeechProvider != "apple_local" {
            activeSpeechProvider = nil
        }
        return false
    }

    /// Device release occurs synchronously before the first await. Repeated stop is safe.
    public func stop(graceful: Bool = true) async {
        generation = nil
        if let sleepObserver { NSWorkspace.shared.notificationCenter.removeObserver(sleepObserver) }
        sleepObserver = nil
        if let stopTask { await stopTask.value; return }
        let epochStopNs = DispatchTime.now().uptimeNanoseconds
        let finishing = streams
        // Keep the grant reachable for scoped revocation until the authorized tail drains.
        for stream in finishing { stream.halt(discardBuffered: !graceful) }
        let stopBudgetSeconds = activeSpeechProvider == "qwen_local" ? 6 : 4
        activeSpeechProvider = nil
        let deadline = ContinuousClock.now.advanced(by: .seconds(stopBudgetSeconds))
        state = "stopping"
        reportStatus()
        let task = Task { @MainActor [self] in
            // Start both tasks before awaiting either so neither source consumes
            // the other's finalization time.
            let sourceTasks = finishing.map { stream in
                Task { @MainActor in await stream.finish(graceful: graceful, deadline: deadline, epochStopNs: epochStopNs) }
            }
            for sourceTask in sourceTasks { await sourceTask.value }
            streams = []
            speakerSession = nil
            stopTask = nil
            state = "stopped"
            reportStatus()
        }
        stopTask = task
        await task.value
    }

    #if VERA_SPEAKER_QA && VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
    func qaOriginalFrame(meeting:String,epoch:String,source:AudioSourceKind) -> UInt64? {
        guard state == "running", config?.meetingID == meeting, self.epoch == epoch,
              let stream = streams.first(where:{ $0.kind == source }) else { return nil }
        return stream.qaOriginalFrame
    }

    func qaSetLiveSpeakerFeed(_ feed:SpeakerAudioFeed?,grant:SpeakerTrackGrant) -> Bool {
        guard state == "running", config?.meetingID == grant.meetingID, epoch == grant.captureEpoch,
              let stream = streams.first(where:{ $0.kind == grant.source }) else { return false }
        return stream.qaSetLiveSpeakerFeed(feed,grant:grant)
    }

    func qaSyntheticAnchor(grant:SpeakerTrackGrant, segment:String) -> AudioEvent? {
        guard state == "running",config?.meetingID == grant.meetingID,epoch == grant.captureEpoch,
              let stream=streams.first(where:{ $0.kind == grant.source }) else { return nil }
        return stream.qaSyntheticAnchor(grant:grant,segment:segment)
    }
    #endif

    nonisolated public static func isValidSpeakerSessionID(_ sessionID: String) -> Bool {
        sessionID.range(of: #"\Als_[1-9][0-9]{0,18}_[0-9a-f]{12}\z"#, options: .regularExpression) != nil
    }

    /// A pending device has not delivered any packets. Its first allowed frame
    /// is zero even when the microphone permission prompt is still open.
    public func armSpeakerProcessing(epoch expectedEpoch: String, sessionID: String) -> [String: UInt64]? {
        guard (state == "running" || state == "preparing"), epoch == expectedEpoch, !epoch.isEmpty,
              let config, sessionID != epoch, !retiredSpeakerSessions.contains(sessionID),
              Self.isValidSpeakerSessionID(sessionID) else { return nil }
        if let session = speakerSession {
            if session.id == sessionID { return session.starts }
            retiredSpeakerSessions.insert(session.id)
        }
        var starts: [String: UInt64] = [:]
        for kind in config.sources {
            let stream = streams.first { $0.kind == kind }
            starts[kind.rawValue] = stream?.armSpeakerProcessing(sessionID: sessionID) ?? 0
        }
        speakerSession = SpeakerSession(id: sessionID, starts: starts)
        return starts
    }

    /// A timestamped fixture can advance faster than the bounded side queue.
    /// Only inspect the prebuffer before a receiver attaches.
    func bufferedSpeakerSamplesForTesting(_ source: AudioSourceKind) -> Int? {
        streams.first { $0.kind == source }?.bufferedSpeakerSamplesForTesting
    }

    /// The return value only acknowledges receipt. Report the actual cumulative
    /// set of verified connections after every requested track has settled.
    @discardableResult
    public func attachSpeakerProcessing(epoch expectedEpoch: String, sessionID: String, targets: [SpeakerLiveTrackTarget]) -> Bool {
        guard (state == "running" || state == "preparing"), epoch == expectedEpoch,
              let session = speakerSession, session.id == sessionID, !targets.isEmpty else { return false }
        if state == "preparing", streams.isEmpty {
            for target in targets { session.pendingTargets[target.source] = target }
            return true
        }
        let group = DispatchGroup()
        let report: @MainActor @Sendable () -> Void = { [weak self] in
            guard let self, self.epoch == expectedEpoch, self.state == "running",
                  self.speakerSession === session,
                  let meeting = self.config?.meetingID else { return }
            let sources = self.streams.filter { $0.isSpeakerAttached(sessionID: sessionID) }
                .map { $0.kind.rawValue }.sorted()
            self.onSpeakerAttached?(meeting, expectedEpoch, sessionID, sources)
        }
        for target in targets {
            guard let stream = streams.first(where: { $0.kind == target.source }) else { continue }
            group.enter()
            stream.attachSpeakerProcessing(sessionID: sessionID, target: target, disconnected: {
                DispatchQueue.main.async(execute: report)
            }) { group.leave() }
        }
        group.notify(queue: .main, execute: report)
        return true
    }

    /// Revoke acoustic processing without changing audio consent, release,
    /// recording, or ASR. Optionally scoped to a specific epoch and session ID.
    public func revokeSpeakerProcessing(epoch expectedEpoch: String? = nil, sessionID: String? = nil) {
        if let expectedEpoch, self.epoch != expectedEpoch { return }
        if let sessionID, speakerSession?.id != sessionID {
            // A scoped stop may outrun a delayed arm for the same registration.
            retiredSpeakerSessions.insert(sessionID)
            return
        }
        if let session = speakerSession { retiredSpeakerSessions.insert(session.id) }
        speakerSession = nil
        for stream in streams { stream.revokeSpeakerProcessing(sessionID: sessionID) }
    }

    public func pauseRecognitionForDeliveryBacklog() {
        for stream in streams { stream.pauseRecognitionForDeliveryBacklog() }
    }

    public func reportStatus() {
        var event = controlEvent(type: "audio.status")
        event.state = state
        event.code = config?.transcribe == false ? "capture_only" : nil
        event.detail = state == "running" ? "Local capture active. System audio permission cannot be inferred from silence." : nil
        onEvent?(event)
        for stream in streams { stream.reportLevel() }
    }

    public func reportError(code: String, detail: String) {
        var event = controlEvent(type: "audio.error")
        event.state = state; event.code = code; event.detail = detail
        onEvent?(event)
    }

    public func reportModelStatus(locale: String, status: String) {
        var event = controlEvent(type: "audio.model_status")
        event.state = status; event.detail = locale
        onEvent?(event)
    }

    private func failCapture(code: String, detail: String) {
        guard state == "running" || state == "preparing" else { return }
        var event = controlEvent(type: "audio.gap")
        event.code = code; event.detail = detail
        onEvent?(event)
        // Stop every input immediately; an error in one source must be visible.
        for stream in streams {
            stream.halt(discardBuffered: true, preserveRecording: code == "capture_overflow")
        }
        Task { await stop(graceful: false) }
    }

    private func controlEvent(type: String) -> AudioEvent {
        controlSeq += 1
        return AudioEvent(meetingID: config?.meetingID ?? "", captureEpoch: epoch,
                          streamID: "control-\(epoch)", seq: controlSeq,
                          type: type, source: .system)
    }
}

@MainActor
private final class CaptureStream {
    private let config: AudioConfig
    private let epoch: String
    private let epochStartNs: UInt64
    #if VERA_SPEAKER_QA && VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
    fileprivate let kind: AudioSourceKind
    private var speakerFeed: SpeakerAudioFeed?
    #else
    fileprivate let kind: AudioSourceKind
    private let speakerFeed: SpeakerAudioFeed?
    #endif
    private let echoTracker: EchoBleedTracker
    private var vad: AdaptiveSpeechVAD
    private let onEvent: (AudioEvent) -> Void
    private let onFailure: (String, String) -> Void
    private var source: any CapturedAudioSource
    private let makeSource: () -> any CapturedAudioSource
    private let onRoute: (String) -> Void
    private var reconnectTask: Task<Void, Never>?
    private var reconnectDeadline: ContinuousClock.Instant?
    private var interruptedAtMS: Int?
    private var routeFormat: AVAudioFormat?
    private var converter: AVAudioConverter?
    private var hadRouteGap = false
    private var cloudNotBefore: UInt64?
    var isReconnecting: Bool { interruptedAtMS != nil }
    private var recognition: LiveCaptureRecognition?
    private var seq = 0
    private var inputTask: Task<Void, Never>?
    private var silenceWatchdog: Task<Void, Never>?
    private typealias QueuedInput = (packet: ConsentGatedSpeakerRelay.CapturePacket, cost: CaptureBacklog.Cost)
    private var input: AsyncStream<QueuedInput>.Continuation?
    private var failureGate = FailureGate()
    private let overflowGate: FailureGate
    private var consumedInputFrames: UInt64 = 0
    private var stopped = false
    private var failed = false
    private var recordingWriteFailed = false
    private var recordingOnly = false
    private var hasReceivedRealAudio = false
    private var gapFillActive = false
    private var lastRealAudioNs: UInt64 = 0
    private var recordingFormat: AVAudioFormat?
    private var frames: UInt64 = 0
    private var nonSilentFrames: UInt64 = 0
    private var sampleRate: Double = 0
    private var lastRMS: Float = 0
    private var seconds = 0.0
    private var lastLevelSeconds = 0.0
    private let recording: RecordingWriter?
    private let liveSpeakerRelay = ConsentGatedSpeakerRelay()

    init(config: AudioConfig, epoch: String, epochStartNs: UInt64, kind: AudioSourceKind,
         makeSource: @escaping () -> any CapturedAudioSource, onRoute: @escaping (String) -> Void,
         echoTracker: EchoBleedTracker, overflowGate: FailureGate, speakerFeed: SpeakerAudioFeed?,
         onEvent: @escaping (AudioEvent) -> Void, onFailure: @escaping (String, String) -> Void) throws {
        self.config = config; self.epoch = epoch; self.epochStartNs = epochStartNs; self.kind = kind
        self.makeSource = makeSource; self.source = makeSource(); self.onRoute = onRoute
        self.speakerFeed = speakerFeed
        self.overflowGate = overflowGate
        self.echoTracker = echoTracker; self.vad = AdaptiveSpeechVAD(source: kind)
        self.onEvent = onEvent; self.onFailure = onFailure
        self.recording = try config.recordingDirectory.map { try RecordingWriter(directory: $0, epoch: epoch, source: kind) }
        self.recording?.onError = { [weak self] in self?.recordingError($0) }
    }

    func start(initialTapSetup: ((Bool) -> Void)? = nil) throws {
        let backlog = CaptureBacklog()
        let (buffers, continuation) = AsyncStream.makeStream(of: QueuedInput.self,
                                                           bufferingPolicy: .bufferingOldest(CaptureBacklog.maxPackets))
        input = continuation
        let gate = failureGate
        let fail: (String, String) -> Void = { [weak self] code, detail in
            guard gate.claim(code, detail) else { return }
            Task { @MainActor in
                guard let self, self.failureGate === gate, !self.stopped else { return }
                if code == "device_changed" { self.routeChanged() }
                else { self.fail(code: code, detail: detail) }
            }
        }
        let timedSource = source as? any TimestampedAudioSource
        let usesDeviceClock = timedSource != nil || source.alignsToWallClock
        let receive: (AVAudioPCMBuffer, AudioCaptureTiming) -> Void = { [liveSpeakerRelay] buffer, timing in
            guard gate.failure == nil, buffer.frameLength > 0 else { return }
            let cost = CaptureBacklog.Cost(buffer)
            guard backlog.reserve(cost) else {
                fail("capture_overflow", AudioCoreError.inputOverflow.localizedDescription)
                return
            }
            let packet = liveSpeakerRelay.capturePacket(buffer, bufferStartNs: timing.firstSampleNs,
                                                        usesDeviceClock: usesDeviceClock, callbackNs: timing.callbackNs)
            switch continuation.yield((packet, cost)) {
            case .enqueued: break
            case .terminated: backlog.release(cost)
            default:
                backlog.release(cost)
                fail("capture_overflow", AudioCoreError.inputOverflow.localizedDescription)
            }
        }
        if let timedSource {
            timedSource.onTimedAudio = receive
        } else {
            source.onAudio = { receive($0, .init(firstSampleHostTime: nil)) }
        }
        source.onFailure = { fail("capture_failed", $0) }
        source.onRateChange = { fail("device_changed", "Input route changed.") }
        inputTask = Task { [weak self] in
            guard let self else { return }
            for await (packet, cost) in buffers {
                backlog.release(cost)
                guard !Task.isCancelled, self.failureGate === gate else { break }
                guard packet.buffer.frameLength > 0 else { continue }
                if let current = self.routeFormat, current != packet.buffer.format {
                    self.routeChanged()
                    break
                }
                self.routeFormat = packet.buffer.format
                let buffer: AVAudioPCMBuffer
                do { buffer = try self.normalize(packet.buffer) }
                catch { self.routeChanged(); break }
                guard buffer.frameLength > 0 else { continue }
                let nowNs = packet.callbackNs
                let rate = buffer.format.sampleRate
                let bufDurNs = UInt64((Double(buffer.frameLength) / rate * 1_000_000_000.0).rounded())
                let bufStartNs = nowNs > bufDurNs ? nowNs - bufDurNs : nowNs
                let resuming = self.isReconnecting
                if resuming {
                    let start = packet.bufferStartNs ?? bufStartNs
                    let elapsed = start > self.epochStartNs ? Double(start - self.epochStartNs) / 1e9 : 0
                    // Jump the logical clock only. The raw recording stays
                    // compact; the mixer and source player use the gap map.
                    let target = max(self.frames, UInt64((elapsed * rate).rounded()))
                    if !self.recordingOnly {
                        self.recognition?.resumeAfterDeviceChange(skipping: Int(target - self.frames), rate: rate)
                    }
                    self.frames = target
                    self.seconds = Double(target) / rate
                    self.finishRouteGap(endMS: Int((self.seconds * 1000).rounded()))
                    self.gapFillActive = false
                    self.lastRealAudioNs = nowNs
                    if !self.stopped { self.onRoute("running") }
                    if self.source.alignsToWallClock { self.startSilenceWatchdog() }
                }
                do {
                    if !self.hasReceivedRealAudio {
                        self.hasReceivedRealAudio = true
                        self.recordingFormat = buffer.format
                        self.sampleRate = rate
                        self.lastRealAudioNs = nowNs
                        if self.source.alignsToWallClock {
                            if !resuming, bufStartNs > self.epochStartNs {
                                let leadingNs = bufStartNs - self.epochStartNs
                                if leadingNs >= 120_000_000 {
                                    let leadingFrames = UInt64((Double(leadingNs) / 1_000_000_000.0 * rate).rounded())
                                    try self.appendAlignedSilence(frames: leadingFrames, format: buffer.format, feedRecognition: false, advanceLeadingRecognition: true)
                                }
                            }
                            self.startSilenceWatchdog()
                        }
                    } else {
                        if self.source.alignsToWallClock,
                           self.gapFillActive || (nowNs > self.lastRealAudioNs && nowNs - self.lastRealAudioNs >= 150_000_000) {
                            let expectedStartFrames = bufStartNs > self.epochStartNs
                                ? UInt64((Double(bufStartNs - self.epochStartNs) / 1_000_000_000.0 * rate).rounded())
                                : 0
                            if expectedStartFrames > self.frames {
                                let gapFrames = expectedStartFrames - self.frames
                                let minGapFrames = self.gapFillActive ? UInt64(0.04 * rate) : UInt64(0.12 * rate)
                                if gapFrames >= minGapFrames {
                                    try self.appendAlignedSilence(frames: gapFrames, format: buffer.format, feedRecognition: true)
                                }
                            }
                        }
                        self.gapFillActive = false
                        self.lastRealAudioNs = nowNs
                    }
                    try self.recording?.append(buffer)
                }
                catch {
                    self.recordingError(error)
                    break
                }
                let sampleStart = self.frames
                self.consumedInputFrames = packet.inputStartFrame + UInt64(packet.buffer.frameLength)
                if self.recordingOnly {
                    self.observe(buffer)
                    await Task.yield()
                    continue
                }
                let vadResult = self.vad.process(buffer)
                self.observe(buffer, precomputedRMS: vadResult.rms)
                var suspectedBleed = false
                // A queued packet's callback time cannot prove capture after consent.
                let mayRecognize = self.cloudNotBefore.map { fence in
                    packet.bufferStartNs.map { $0 >= fence } ?? false
                } ?? true
                if !mayRecognize {
                    self.recognition?.advanceTimelineWithoutSending(frames: Int(buffer.frameLength))
                } else if self.kind == .system {
                    self.echoTracker.recordSystemPlayback(rms: vadResult.rms, timestampNs: nowNs)
                    self.recognition?.receive(buffer, voiced: vadResult.isSpeech)
                } else {
                    let filtered = self.echoTracker.filterMicrophoneForASR(
                        buffer, micRMS: vadResult.rms, noiseFloor: vadResult.noiseFloor,
                        vadSpeech: vadResult.isSpeech, timestampNs: nowNs
                    )
                    suspectedBleed = filtered.suppressed
                    self.recognition?.receive(filtered.buffer, voiced: filtered.voiced)
                }
                self.speakerFeed?.offer(buffer, meetingID: self.config.meetingID, epoch: self.epoch,
                                        source: self.kind, startFrame: sampleStart, suspectedBleed: suspectedBleed)
                if self.converter == nil {
                    self.liveSpeakerRelay.enqueue(packet, startFrameSourceRate: sampleStart)
                }
                await Task.yield()
            }
        }
        if let tap = source as? SystemAudioTap, let initialTapSetup {
            try tap.start(setup: initialTapSetup)
        } else {
            try source.start()
        }
        guard !isReconnecting else { return }
        var event = makeEvent(type: "audio.ready")
        event.state = "running"
        event.code = config.transcribe ? "transcription_requested" : "capture_only"
        event.detail = "Capture started; nonzero samples and transcription still require observation."
        onEvent(event)
    }

    // Recreate only this input. Each listener and consumer is scoped to a
    // distinct gate so a late notification cannot tear down its successor.
    func routeChanged() {
        guard !stopped, !failed else { return }
        if !isReconnecting {
            interruptedAtMS = Int((seconds * 1000).rounded())
            hadRouteGap = true
            onRoute("reconnecting")
            recognition?.interruptForDeviceChange()
            vad = AdaptiveSpeechVAD(source: kind)
            echoTracker.resetPlayback()
        }
        reconnectTask?.cancel()
        detachRoute()
        let deadline = reconnectDeadline ?? ContinuousClock.now.advanced(by: .seconds(8))
        reconnectDeadline = deadline
        reconnectTask = Task { @MainActor [weak self] in
            for delay in [300, 500, 1000, 2000] {
                guard ContinuousClock.now.advanced(by: .milliseconds(delay)) < deadline else { break }
                do { try await Task.sleep(for: .milliseconds(delay)) } catch { return }
                guard let self, !self.stopped, self.isReconnecting, !Task.isCancelled else { return }
                self.source = self.makeSource()
                do {
                    try self.start()
                    let started = DispatchTime.now().uptimeNanoseconds
                    try await Task.sleep(until: min(deadline, ContinuousClock.now.advanced(by: .seconds(2))), clock: .continuous)
                    guard self.isReconnecting, !Task.isCancelled else { return }
                    // A connected tap may have no callbacks until playback.
                    // Keep the tap, without inventing a first hardware frame.
                    if self.kind == .system, self.failureGate.failure == nil {
                        self.resumeSilentTap(started: started)
                        return
                    }
                } catch is CancellationError { return }
                catch { if Task.isCancelled { return } }
                self.detachRoute()
            }
            guard !Task.isCancelled else { return }
            self?.reconnectDeadline = nil
            self?.onRoute("waiting")
        }
    }

    private func resumeSilentTap(started: UInt64) {
        if let format = recordingFormat {
            let rate = format.sampleRate
            let elapsed = started > epochStartNs ? Double(started - epochStartNs) / 1e9 : 0
            let target = max(frames, UInt64((elapsed * rate).rounded()))
            recognition?.resumeAfterDeviceChange(skipping: Int(target - frames), rate: rate)
            frames = target
            seconds = Double(frames) / rate
            finishRouteGap(endMS: Int((seconds * 1000).rounded()))
            lastRealAudioNs = started
            if source.alignsToWallClock { startSilenceWatchdog() }
        } else {
            // A track silent since launch still uses normal first-buffer
            // alignment. There is no previous recording clock to advance.
            recognition?.resumeAfterDeviceChange(skipping: 0, rate: 0)
            interruptedAtMS = nil
            reconnectDeadline = nil
            reconnectTask = nil
            hadRouteGap = false
        }
        onRoute("standby")
    }

    func replaceCloudGrant(_ speech: SpeechSessionConfig, lease: SpeechLease, notBefore: UInt64) {
        cloudNotBefore = notBefore
        recognition?.replaceCloudGrant(speech, lease: lease)
    }

    func setCloudNotBefore(_ fence: UInt64?) {
        cloudNotBefore = fence
    }

    private func detachRoute() {
        _ = failureGate.claim("device_changed", "")
        failureGate = FailureGate()
        inputTask?.cancel(); input?.finish()
        silenceWatchdog?.cancel(); silenceWatchdog = nil
        source.stop()
        converter = nil; routeFormat = nil
    }

    private func finishRouteGap(endMS: Int) {
        guard let start = interruptedAtMS else { return }
        reconnectTask?.cancel(); reconnectTask = nil
        reconnectDeadline = nil
        interruptedAtMS = nil
        var gap = makeEvent(type: "audio.gap")
        gap.code = "route_interrupted"
        gap.audioStartMS = start
        gap.audioEndMS = max(start, endMS)
        onEvent(gap)
    }

    // The CAF and recognition clock retain the first route's format.
    // Conversion runs on the consumer, never the hardware callback.
    private func normalize(_ input: AVAudioPCMBuffer) throws -> AVAudioPCMBuffer {
        guard let target = recordingFormat, target != input.format else { return input }
        if converter == nil {
            converter = AVAudioConverter(from: input.format, to: target)
            converter?.primeMethod = .none
            // The old voice grant is expressed in raw source frames.
            liveSpeakerRelay.revoke()
        }
        let count = ceil(Double(input.frameLength) * target.sampleRate / input.format.sampleRate) + 64
        guard count.isFinite, count > 0, count < Double(UInt32.max), let converter,
              let result = AVAudioPCMBuffer(pcmFormat: target, frameCapacity: AVAudioFrameCount(count))
        else { throw AudioCoreError.conversionFailed }
        var supplied = false
        var error: NSError?
        let status = converter.convert(to: result, error: &error) { _, state in
            if supplied { state.pointee = .noDataNow; return nil }
            supplied = true; state.pointee = .haveData; return input
        }
        guard status != .error, error == nil else { throw AudioCoreError.conversionFailed }
        return result
    }

    func startRecognition(speech: SpeechSessionConfig?, lease: SpeechLease?,
                          makeSocket: ((URLRequest) -> any DashScopeSocket)?,
                          retryDelay: (@Sendable (Int) -> Duration)? = nil,
                          onModelStatus: @escaping (String) -> Void) {
        guard config.transcribe else { return }
        if let retryDelay {
            recognition = LiveCaptureRecognition(config: config, speech: speech, lease: lease, makeSocket: makeSocket,
                retryDelay: retryDelay, onModelStatus: onModelStatus,
                onEvent: { [weak self] type, provider, state, code, detail, interval in
                    guard let self else { return }
                    var event = self.makeEvent(type: type)
                    event.provider = provider
                    event.state = state
                    event.code = code
                    event.detail = detail
                    event.audioStartMS = interval?.lowerBound
                    event.audioEndMS = interval?.upperBound
                    self.onEvent(event)
                }, onChange: { [weak self] change, provider in self?.emit(change, provider: provider) })
        } else {
            recognition = LiveCaptureRecognition(config: config, speech: speech, lease: lease, makeSocket: makeSocket,
                onModelStatus: onModelStatus,
                onEvent: { [weak self] type, provider, state, code, detail, interval in
                    guard let self else { return }
                    var event = self.makeEvent(type: type)
                    event.provider = provider
                    event.state = state
                    event.code = code
                    event.detail = detail
                    event.audioStartMS = interval?.lowerBound
                    event.audioEndMS = interval?.upperBound
                    self.onEvent(event)
                }, onChange: { [weak self] change, provider in self?.emit(change, provider: provider) })
        }
        recognition?.start()
    }

    func pauseRecognitionForDeliveryBacklog() { recognition?.pauseForDeliveryBacklog() }

    func armSpeakerProcessing(sessionID: String) -> UInt64 {
        guard !stopped, !failed else { return 0 }
        return liveSpeakerRelay.arm(sessionID: sessionID, authorizedStartFrameSourceRate: frames,
                                    sourceSampleRate: sampleRate > 0 ? sampleRate : 16_000,
                                    consumedInputFrames: consumedInputFrames)
    }

    func isSpeakerAttached(sessionID: String) -> Bool {
        liveSpeakerRelay.isAttached(sessionID: sessionID)
    }

    var bufferedSpeakerSamplesForTesting: Int {
        liveSpeakerRelay.syncBufferedSummaryForTesting().sampleCount
    }

    func attachSpeakerProcessing(sessionID: String, target: SpeakerLiveTrackTarget,
                                 disconnected: @escaping @Sendable () -> Void,
                                 completion: @escaping @Sendable () -> Void) {
        guard !stopped, !failed else { completion(); return }
        liveSpeakerRelay.attach(sessionID: sessionID, target: target, disconnected: disconnected) { _ in completion() }
    }

    func revokeSpeakerProcessing(sessionID: String? = nil) {
        if sessionID == nil {
            speakerFeed?.invalidate()
        }
        liveSpeakerRelay.revoke(sessionID: sessionID)
    }

    #if VERA_SPEAKER_QA && VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
    var qaOriginalFrame: UInt64 { frames }

    func qaSetLiveSpeakerFeed(_ feed:SpeakerAudioFeed?,grant:SpeakerTrackGrant) -> Bool {
        guard !stopped, !failed else { return false }
        if let feed {
            guard feed.grant == grant, speakerFeed?.grant == nil, frames <= grant.allowedFrames.lowerBound,
                  !hasReceivedRealAudio || sampleRate == grant.sampleRate else { return false }
        } else if speakerFeed?.grant != grant { return false }
        speakerFeed?.invalidate()
        speakerFeed = feed
        return true
    }

    func qaSyntheticAnchor(grant:SpeakerTrackGrant,segment:String) -> AudioEvent? {
        guard !stopped,!failed, speakerFeed?.grant == grant,grant.allowedFrames.upperBound <= frames,
              !segment.isEmpty,segment.utf8.count <= 60,grant.allowedFrames.lowerBound % 16 == 0,
              grant.allowedFrames.upperBound % 16 == 0 else { return nil }
        var annotation=makeEvent(type:"transcript.final")
        annotation.segmentID=segment
        annotation.revision=1
        annotation.audioStartMS=Int(grant.allowedFrames.lowerBound / 16)
        annotation.audioEndMS=Int(grant.allowedFrames.upperBound / 16)
        annotation.text="数字合成试验：此行是本机时间锚点，不是语音转写。"
        return annotation
    }
    #endif

    func halt(discardBuffered: Bool = false, preserveRecording: Bool = false) {
        // An overflow may be delivered before the consumer gets its first
        // turn. Preserve accepted PCM without feeding ASR or speaker analysis.
        if preserveRecording && recording != nil { recordingOnly = true }
        speakerFeed?.invalidate()
        if discardBuffered { liveSpeakerRelay.close() }
        silenceWatchdog?.cancel()
        silenceWatchdog = nil
        if discardBuffered && !recordingOnly { inputTask?.cancel() }
        guard !stopped else { return }
        stopped = true
        reconnectTask?.cancel(); reconnectTask = nil
        recognition?.prepareToStop()
        source.stop()
        // A synchronous final drain can overflow the bounded input before
        // the scheduled main-actor failure callback gets its turn.
        if let (code, detail) = failureGate.failure, code != "device_changed" {
            fail(code: code, detail: detail)
        }
        input?.finish()
    }

    func finish(graceful: Bool, deadline: ContinuousClock.Instant, epochStopNs: UInt64 = DispatchTime.now().uptimeNanoseconds) async {
        halt(discardBuffered: !graceful)
        await inputTask?.value
        // A user stop can win the race with the scheduled failure stop.
        // Neither track may pad or claim a complete capture after overflow.
        let graceful = graceful && !recordingOnly
        async let finishSpeaker: Void = liveSpeakerRelay.finish()
        let routeStillDown = isReconnecting
        finishRouteGap(endMS: epochStopNs > epochStartNs ? Int((epochStopNs - epochStartNs) / 1_000_000) : 0)
        if source.alignsToWallClock, graceful, !routeStillDown, hasReceivedRealAudio, !failed, !recordingWriteFailed,
           let format = recordingFormat, epochStopNs > epochStartNs {
            let targetEndFrames = UInt64((Double(epochStopNs - epochStartNs) / 1_000_000_000.0 * format.sampleRate).rounded())
            if targetEndFrames > frames {
                let tailFrames = targetEndFrames - frames
                if tailFrames >= UInt64(0.05 * format.sampleRate) && tailFrames <= UInt64(3600 * format.sampleRate) {
                    do { try appendAlignedSilence(frames: tailFrames, format: format, feedRecognition: false) }
                    catch { recordingError(error) }
                }
            }
        }
        // Close the file even if the recognition service never returns its tail.
        if let recording = await recording?.finish() {
            if recording.writeFailed { reportWriteFailure() }
            var event = makeEvent(type: "audio.recording")
            if recordingWriteFailed {
                event.state = "failed"
                event.code = "recording_failed"
                event.detail = "录音写入失败，无法确认保存。"
            } else if recording.frames == 0 && recording.verified {
                event.state = "missing"
            } else if recording.verified {
                event.state = failed || !graceful || hadRouteGap ? "partial" : "saved"
            } else {
                event.state = "failed"
                event.code = "recording_unreadable"
                event.detail = "录音关闭后读取失败，无法确认保存。"
            }
            event.framesReceived = recording.frames
            event.sampleRate = recording.sampleRate
            event.audioEndMS = recording.sampleRate > 0 ? Int(Double(recording.frames) / recording.sampleRate * 1000) : 0
            onEvent(event)
        }
        // The recording receipt is independent of whether the recognizer finishes.
        // Journal it before awaiting inference; audio.stopped still follows the ASR tail.
        await recognition?.finish(graceful: graceful, deadline: deadline)
        await finishSpeaker
        reportLevel()
        var event = makeEvent(type: "audio.stopped")
        event.state = "stopped"; onEvent(event)
    }

    private func recordingError(_ error: Error) {
        if case AudioCoreError.inputOverflow = error {
            fail(code: "capture_overflow", detail: AudioCoreError.inputOverflow.localizedDescription)
        } else {
            reportWriteFailure()
        }
    }

    private func reportWriteFailure() {
        guard !recordingWriteFailed else { return }
        recordingWriteFailed = true
        let detail = "Local recording could not be written; capture stopped."
        if failed {
            // The earlier interruption already stopped the devices, but
            // cannot mask a later failure while writing the accepted prefix.
            var event = makeEvent(type: "audio.error")
            event.code = "recording_failed"
            event.detail = detail
            onEvent(event)
        } else {
            fail(code: "recording_failed", detail: detail)
        }
    }

    private func fail(code: String, detail: String) {
        guard !failed else { return }
        failed = true
        if code == "capture_overflow" {
            recordingOnly = recording != nil
            guard overflowGate.claim(code, detail) else { return }
        }
        if stopped {
            // A disk error while draining capture must still mark the recording
            // failed, even though the hardware has already stopped.
            var event = makeEvent(type: code == "capture_overflow" ? "audio.gap" : "audio.error")
            event.code = code
            event.detail = detail
            onEvent(event)
            return
        }
        halt(discardBuffered: true)
        onFailure(code, "\(kind.rawValue): \(detail)")
    }

    private func makeZeroBuffer(frames count: AVAudioFrameCount, format: AVAudioFormat) -> AVAudioPCMBuffer? {
        guard count > 0, let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: count) else { return nil }
        buffer.frameLength = count
        let list = UnsafeMutableAudioBufferListPointer(buffer.mutableAudioBufferList)
        for item in list {
            if let data = item.mData, item.mDataByteSize > 0 {
                memset(data, 0, Int(item.mDataByteSize))
            }
        }
        return buffer
    }

    private func startSilenceWatchdog() {
        guard silenceWatchdog == nil, !stopped else { return }
        silenceWatchdog = Task { @MainActor [weak self] in
            while !Task.isCancelled {
                do { try await Task.sleep(for: .milliseconds(200)) } catch { return }
                guard let self, !Task.isCancelled, !self.stopped, !self.failed else { return }
                let tickNs = DispatchTime.now().uptimeNanoseconds
                guard tickNs > self.lastRealAudioNs, tickNs - self.lastRealAudioNs >= 250_000_000 else { continue }
                // Check in handoff order. The tap publishes completion only
                // after the relay has counted the packet in its input cursor.
                guard !self.isReconnecting, self.hasReceivedRealAudio, let fmt = self.recordingFormat,
                      !self.source.hasPendingAudio,
                      !self.liveSpeakerRelay.hasQueuedInput(after: self.consumedInputFrames) else { continue }
                self.gapFillActive = true
                let marginNs: UInt64 = 100_000_000
                let targetNs = tickNs > self.epochStartNs + marginNs ? tickNs - self.epochStartNs - marginNs : 0
                let targetFrames = UInt64((Double(targetNs) / 1_000_000_000.0 * fmt.sampleRate).rounded())
                if targetFrames > self.frames {
                    do {
                        try self.appendAlignedSilence(frames: targetFrames - self.frames, format: fmt, feedRecognition: true)
                    } catch {
                        self.recordingError(error)
                        return
                    }
                }
            }
        }
    }

    private func appendAlignedSilence(frames count: UInt64, format: AVAudioFormat, feedRecognition: Bool, advanceLeadingRecognition: Bool = false) throws {
        guard count > 0 else { return }
        try recording?.appendSilence(frames: count, format: format)
        if !feedRecognition || recordingOnly {
            frames += count
            seconds += Double(count) / format.sampleRate
            if advanceLeadingRecognition && !recordingOnly {
                recognition?.advanceLeadingSilence(frames: Int(count), sampleRate: format.sampleRate)
            }
            return
        }
        let maxRecognizedFrames = UInt64(2.0 * format.sampleRate)
        let recognizedFrames: UInt64
        let skippedFrames: UInt64
        if count > maxRecognizedFrames {
            recognizedFrames = UInt64(1.0 * format.sampleRate)
            skippedFrames = count - recognizedFrames
        } else {
            recognizedFrames = count
            skippedFrames = 0
        }
        var remaining = recognizedFrames
        while remaining > 0 {
            let batch = AVAudioFrameCount(min(remaining, 4096))
            guard let chunk = makeZeroBuffer(frames: batch, format: format) else {
                throw AudioCoreError.conversionFailed
            }
            observe(chunk, precomputedRMS: 0)
            if kind == .system {
                echoTracker.recordSystemPlayback(rms: 0, timestampNs: DispatchTime.now().uptimeNanoseconds)
            }
            recognition?.receive(chunk, voiced: false)
            remaining -= UInt64(batch)
        }
        if skippedFrames > 0 {
            frames += skippedFrames
            seconds += Double(skippedFrames) / format.sampleRate
            recognition?.advanceTimelineWithoutSending(frames: Int(skippedFrames))
        }
    }

    private func observe(_ buffer: AVAudioPCMBuffer, precomputedRMS: Float? = nil) {
        sampleRate = buffer.format.sampleRate
        let count = Int(buffer.frameLength)
        frames += UInt64(count)
        seconds += Double(count) / sampleRate
        if let precomputedRMS {
            lastRMS = precomputedRMS
        } else if let samples = buffer.floatChannelData, count > 0 {
            var rms: Float = 0
            vDSP_rmsqv(samples[0], 1, &rms, vDSP_Length(count))
            lastRMS = rms
        } else { lastRMS = 0 }
        if lastRMS > 0.0001 { nonSilentFrames += UInt64(count) }
        if seconds - lastLevelSeconds >= 1 { reportLevel(); lastLevelSeconds = seconds }
    }

    func reportLevel() {
        var event = makeEvent(type: "audio.level")
        event.rms = lastRMS; event.framesReceived = frames
        event.nonSilentFrames = nonSilentFrames; event.sampleRate = sampleRate
        event.audioEndMS = Int((seconds * 1000).rounded())
        onEvent(event)
    }

    private func emit(_ change: TranscriptChange, provider: String) {
        var event = makeEvent(type: change.type)
        event.segmentID = change.segmentID; event.revision = change.revision
        event.supersedesRevision = change.supersedesRevision
        event.audioStartMS = change.startMS; event.audioEndMS = change.endMS
        event.text = change.text; event.provider = provider
        event.code = change.code
        if let prov = recognition?.provenanceForSegment(startMS: change.startMS, endMS: change.endMS) {
            event.authorizationGeneration = prov.authorizationGeneration
            event.captureStartedAt = prov.captureStartedAt
            event.captureEndedAt = prov.captureEndedAt
        } else {
            event.authorizationGeneration = config.authorizationGeneration
        }
        onEvent(event)
    }

    private func makeEvent(type: String) -> AudioEvent {
        seq += 1
        return AudioEvent(meetingID: config.meetingID, captureEpoch: epoch,
                          streamID: "\(kind.rawValue)-\(epoch)", seq: seq, type: type, source: kind)
    }
}

/// A time budget handles small device packets; the other bounds also cover
/// oversized backing stores and a flood of very short packets.
final class CaptureBacklog: @unchecked Sendable {
    static let maxPackets = 2048
    private let lock = NSLock()
    private var count = 0
    private var duration = 0.0
    private var bytes = 0

    struct Cost {
        let seconds: Double
        let bytes: Int
        init(_ buffer: AVAudioPCMBuffer) {
            let format = buffer.format
            seconds = Double(buffer.frameLength) / format.sampleRate
            let planes = format.isInterleaved ? 1 : Int(format.channelCount)
            bytes = Int(buffer.frameCapacity) * Int(format.streamDescription.pointee.mBytesPerFrame) * planes
        }
        // Silence is represented by a single command, synthesized in small
        // chunks on disk. It does not retain any PCM.
        init() { seconds = 0; bytes = 0 }
    }

    func reserve(_ cost: Cost) -> Bool {
        lock.withLock {
            guard count < Self.maxPackets, cost.seconds >= 0,
                  duration + cost.seconds <= 3.0 + 1e-9,
                  cost.bytes <= 8 * 1024 * 1024 - bytes else { return false }
            count += 1
            duration += cost.seconds
            bytes += cost.bytes
            return true
        }
    }

    func release(_ cost: Cost) {
        lock.withLock {
            count -= 1
            duration = count == 0 ? 0 : duration - cost.seconds
            bytes -= cost.bytes
        }
    }
}

/// The capture actor submits packets in timeline order. Only this serial
/// queue may touch the CAF, even when stop races with an asynchronous failure.
@MainActor
final class RecordingWriter {
    struct Receipt {
        let frames: UInt64
        let sampleRate: Double
        let writeFailed: Bool
        let verified: Bool
    }

    /// Confined to queue after construction. No buffer or file handle is
    /// exposed back to the capture actor.
    private final class Sink: @unchecked Sendable {
        let recording: CaptureRecording
        var failed = false
        init(_ recording: CaptureRecording) { self.recording = recording }
    }
    private let queue: DispatchQueue
    private let sink: Sink
    private let backlog = CaptureBacklog()
    private var overflowed = false
    var onError: ((Error) -> Void)?

    init(directory: URL, epoch: String, source: AudioSourceKind, target: DispatchQueue? = nil) throws {
        queue = DispatchQueue(label: "vera.capture.writer." + source.rawValue, qos: .userInitiated, target: target)
        sink = try Sink(CaptureRecording(directory: directory, epoch: epoch, source: source))
    }

    private func reserve(_ cost: CaptureBacklog.Cost) throws {
        // Never resume writing after skipping a command, even if the disk
        // catches up while the input queue is being drained.
        guard !overflowed, backlog.reserve(cost) else {
            overflowed = true
            throw AudioCoreError.inputOverflow
        }
    }

    func append(_ buffer: AVAudioPCMBuffer) throws {
        let cost = CaptureBacklog.Cost(buffer)
        try reserve(cost)
        guard let snapshot = buffer.copy() as? AVAudioPCMBuffer else {
            backlog.release(cost)
            throw AudioCoreError.conversionFailed
        }
        enqueue(cost) { try $0.append(snapshot) }
    }

    func appendSilence(frames: UInt64, format: AVAudioFormat) throws {
        let cost = CaptureBacklog.Cost()
        try reserve(cost)
        enqueue(cost) { try $0.appendSilence(frames: frames, format: format) }
    }

    private func enqueue(_ cost: CaptureBacklog.Cost, write: @escaping (CaptureRecording) throws -> Void) {
        queue.async { [sink, backlog, onError] in
            defer { backlog.release(cost) }
            guard !sink.failed else { return }
            do { try write(sink.recording) }
            catch {
                sink.failed = true
                sink.recording.close()
                DispatchQueue.main.async { onError?(error) }
            }
        }
    }

    func finish() async -> Receipt {
        await withCheckedContinuation { continuation in
            queue.async { [sink] in
                let recording = sink.recording
                recording.close()
                let verified = recording.frames == 0
                    ? recording.confirmedEmpty() : recording.hasReadableFrames()
                continuation.resume(returning: Receipt(frames: recording.frames, sampleRate: recording.sampleRate,
                                                      writeFailed: sink.failed, verified: verified))
            }
        }
    }
}

/// Limits a failing render callback to one pending main-actor notification.
private final class FailureGate: @unchecked Sendable {
    private let lock = NSLock()
    private var firstFailure: (String, String)?
    var failure: (String, String)? { lock.withLock { firstFailure } }
    func claim(_ code: String, _ detail: String) -> Bool {
        lock.lock(); defer { lock.unlock() }
        guard firstFailure == nil else { return false }
        firstFailure = (code, detail)
        return true
    }
}
