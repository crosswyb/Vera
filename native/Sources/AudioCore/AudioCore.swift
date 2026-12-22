import AppKit
import AVFoundation
import Foundation

/// Owns capture and local recording. Recognition uses the task's fixed speech
/// configuration and cannot stop the capture devices.
@MainActor
public final class AudioCore {
    public var onEvent: ((AudioEvent) -> Void)?
    public private(set) var state = "idle"
    private var config: AudioConfig?
    private var activeSpeechProvider: String?
    private var generation: UUID?
    private var epoch = UUID().uuidString
    private var controlSeq = 0
    private var streams: [CaptureStream] = []
    private var echoTracker = EchoBleedTracker()
    private var stopTask: Task<Void, Never>?
    private var sleepObserver: NSObjectProtocol?

    private let makeSource: (AudioSourceKind, AudioConfig) -> any CapturedAudioSource
    private let makeSocket: ((URLRequest) -> any DashScopeSocket)?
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
         makeSpeakerFeed: ((String, String, AudioSourceKind) -> SpeakerAudioFeed?)? = nil,
         requestMicrophoneAccess: @escaping () async -> Bool = { await AVCaptureDevice.requestAccess(for: .audio) }) {
        self.makeSpeakerFeed = makeSpeakerFeed
        self.requestMicrophoneAccess = requestMicrophoneAccess
        self.makeSource = makeSource
        self.makeSocket = makeSocket
    }

    public func start(_ requested: AudioConfig, speech: SpeechSessionConfig? = nil, lease: SpeechLease? = nil) async throws {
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
        reportStatus()
        do {
            if requested.sources.contains(.microphone) {
                let permitted = await requestMicrophoneAccess()
                guard generation == token, !Task.isCancelled else { return }
                guard permitted else { throw AudioCoreError.microphoneDenied }
            }
            echoTracker = EchoBleedTracker()
            let epochStartNs = DispatchTime.now().uptimeNanoseconds
            for kind in requested.sources {
                guard generation == token, !Task.isCancelled else { return }
                let stream = try CaptureStream(config: requested, epoch: epoch, epochStartNs: epochStartNs, kind: kind,
                                           source: makeSource(kind, requested),
                                           echoTracker: echoTracker,
                                           speakerFeed: makeSpeakerFeed?(requested.meetingID, epoch, kind),
                                           onEvent: { [weak self] event in self?.onEvent?(event) },
                                           onFailure: { [weak self] code, detail in
                    self?.failCapture(code: code, detail: detail)
                })
                streams.append(stream)
                try stream.start()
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
                stream.startRecognition(speech: speech, lease: lease, makeSocket: makeSocket) { [weak self] status in
                    self?.reportModelStatus(locale: requested.locale, status: status)
                }
            }
        } catch {
            guard generation == token else { return }
            await stop(graceful: false)
            throw error
        }
    }

    /// Device release occurs synchronously before the first await. Repeated stop is safe.
    public func stop(graceful: Bool = true) async {
        generation = nil
        if let sleepObserver { NSWorkspace.shared.notificationCenter.removeObserver(sleepObserver) }
        sleepObserver = nil
        if let stopTask { await stopTask.value; return }
        let epochStopNs = DispatchTime.now().uptimeNanoseconds
        let finishing = streams
        streams = []
        for stream in finishing { stream.halt() }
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

    /// Arm consent-gated live speaker pre-buffering from each active stream's current frame forward (No Look-Behind).
    public func armSpeakerProcessing(epoch expectedEpoch: String, sessionID: String) -> [String: UInt64]? {
        guard (state == "running" || state == "preparing"), self.epoch == expectedEpoch else { return nil }
        var starts: [String: UInt64] = [:]
        for stream in streams where stream.kind == .microphone || stream.kind == .system {
            starts[stream.kind.rawValue] = stream.armSpeakerProcessing(sessionID: sessionID)
        }
        return starts
    }

    /// Attach kernel-verified SpeakerWorker sockets for an armed live session.
    @discardableResult
    public func attachSpeakerProcessing(epoch expectedEpoch: String, sessionID: String, targets: [SpeakerLiveTrackTarget]) -> Bool {
        guard (state == "running" || state == "preparing"), self.epoch == expectedEpoch else { return false }
        var attachedAny = false
        for target in targets {
            if let stream = streams.first(where: { $0.kind == target.source }) {
                if stream.attachSpeakerProcessing(sessionID: sessionID, target: target) {
                    attachedAny = true
                }
            }
        }
        return attachedAny
    }

    /// Revoke acoustic processing without changing audio consent, release,
    /// recording, or ASR. Optionally scoped to a specific epoch and session ID.
    public func revokeSpeakerProcessing(epoch expectedEpoch: String? = nil, sessionID: String? = nil) {
        if let expectedEpoch, self.epoch != expectedEpoch { return }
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
        for stream in streams { stream.halt(discardBuffered: true) }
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
    private let vad: AdaptiveSpeechVAD
    private let onEvent: (AudioEvent) -> Void
    private let onFailure: (String, String) -> Void
    private let source: any CapturedAudioSource
    private var recognition: LiveCaptureRecognition?
    private var seq = 0
    private var inputTask: Task<Void, Never>?
    private var silenceWatchdog: Task<Void, Never>?
    private var input: AsyncStream<AVAudioPCMBuffer>.Continuation?
    private var stopped = false
    private var failed = false
    private var recordingWriteFailed = false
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
    private let recording: CaptureRecording?
    private let liveSpeakerRelay = ConsentGatedSpeakerRelay()

    init(config: AudioConfig, epoch: String, epochStartNs: UInt64, kind: AudioSourceKind, source: any CapturedAudioSource,
         echoTracker: EchoBleedTracker, speakerFeed: SpeakerAudioFeed?,
         onEvent: @escaping (AudioEvent) -> Void, onFailure: @escaping (String, String) -> Void) throws {
        self.config = config; self.epoch = epoch; self.epochStartNs = epochStartNs; self.kind = kind; self.source = source
        self.speakerFeed = speakerFeed
        self.echoTracker = echoTracker; self.vad = AdaptiveSpeechVAD(source: kind)
        self.onEvent = onEvent; self.onFailure = onFailure
        self.recording = try config.recordingDirectory.map { try CaptureRecording(directory: $0, epoch: epoch, source: kind) }
        if let target = config.speakerLiveTargets.first(where: { $0.source == kind }) {
            let sid = config.speakerSessionID ?? epoch
            liveSpeakerRelay.arm(sessionID: sid, authorizedStartFrameSourceRate: 0, sourceSampleRate: 16_000)
            _ = liveSpeakerRelay.attach(sessionID: sid, target: target)
        } else if config.speakerPrebufferEnabled, kind == .microphone || kind == .system {
            let sid = config.speakerSessionID ?? epoch
            liveSpeakerRelay.arm(sessionID: sid, authorizedStartFrameSourceRate: 0, sourceSampleRate: 16_000)
        }
    }

    func start() throws {
        let (buffers, continuation) = AsyncStream.makeStream(of: AVAudioPCMBuffer.self, bufferingPolicy: .bufferingOldest(128))
        input = continuation
        let gate = FailureGate()
        let fail: (String, String) -> Void = { [weak self] code, detail in
            guard gate.claim() else { return }
            Task { @MainActor in self?.fail(code: code, detail: detail) }
        }
        source.onAudio = { buffer in
            if case .dropped = continuation.yield(buffer) {
                fail("capture_overflow", AudioCoreError.inputOverflow.localizedDescription)
            }
        }
        source.onFailure = { fail("capture_failed", $0) }
        source.onRateChange = { fail("device_changed", "Audio device changed; restart capture to create a new epoch.") }
        inputTask = Task { [weak self] in
            guard let self else { return }
            for await buffer in buffers {
                guard !Task.isCancelled else { break }
                guard buffer.frameLength > 0 else { continue }
                if self.sampleRate > 0, self.sampleRate != buffer.format.sampleRate {
                    self.fail(code: "device_changed", detail: "Audio device changed; restart capture to create a new epoch.")
                    break
                }
                let nowNs = DispatchTime.now().uptimeNanoseconds
                let rate = buffer.format.sampleRate
                let bufDurNs = UInt64((Double(buffer.frameLength) / rate * 1_000_000_000.0).rounded())
                let bufStartNs = nowNs > bufDurNs ? nowNs - bufDurNs : nowNs
                do {
                    if !self.hasReceivedRealAudio {
                        self.hasReceivedRealAudio = true
                        self.recordingFormat = buffer.format
                        self.sampleRate = rate
                        self.lastRealAudioNs = nowNs
                        if self.source.alignsToWallClock {
                            if bufStartNs > self.epochStartNs {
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
                    self.recordingWriteFailed = true
                    self.fail(code: "recording_failed", detail: "Local recording could not be written; capture stopped.")
                    break
                }
                let sampleStart = self.frames
                self.observe(buffer)
                let vadResult = self.vad.process(buffer)
                var suspectedBleed = false
                if self.kind == .system {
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
                self.liveSpeakerRelay.enqueue(buffer, startFrameSourceRate: sampleStart, sourceSampleRate: rate)
                await Task.yield()
            }
        }
        try source.start()
        var event = makeEvent(type: "audio.ready")
        event.state = "running"
        event.code = config.transcribe ? "transcription_requested" : "capture_only"
        event.detail = "Capture started; nonzero samples and transcription still require observation."
        onEvent(event)
    }

    func startRecognition(speech: SpeechSessionConfig?, lease: SpeechLease?,
                          makeSocket: ((URLRequest) -> any DashScopeSocket)?,
                          onModelStatus: @escaping (String) -> Void) {
        guard config.transcribe else { return }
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
        recognition?.start()
    }

    func pauseRecognitionForDeliveryBacklog() { recognition?.pauseForDeliveryBacklog() }

    func armSpeakerProcessing(sessionID: String) -> UInt64 {
        guard !stopped, !failed else { return 0 }
        let rate = sampleRate > 0 ? sampleRate : 48_000.0
        return liveSpeakerRelay.arm(sessionID: sessionID, authorizedStartFrameSourceRate: frames, sourceSampleRate: rate)
    }

    func attachSpeakerProcessing(sessionID: String, target: SpeakerLiveTrackTarget) -> Bool {
        guard !stopped, !failed else { return false }
        return liveSpeakerRelay.attach(sessionID: sessionID, target: target)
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

    func halt(discardBuffered: Bool = false) {
        revokeSpeakerProcessing()
        liveSpeakerRelay.close()
        silenceWatchdog?.cancel()
        silenceWatchdog = nil
        if discardBuffered { inputTask?.cancel() }
        guard !stopped else { return }
        stopped = true
        recognition?.prepareToStop()
        source.stop()
        input?.finish()
    }

    func finish(graceful: Bool, deadline: ContinuousClock.Instant, epochStopNs: UInt64 = DispatchTime.now().uptimeNanoseconds) async {
        halt(discardBuffered: !graceful)
        await inputTask?.value
        if source.alignsToWallClock, graceful, hasReceivedRealAudio, !failed, !recordingWriteFailed,
           let format = recordingFormat, epochStopNs > epochStartNs {
            let targetEndFrames = UInt64((Double(epochStopNs - epochStartNs) / 1_000_000_000.0 * format.sampleRate).rounded())
            if targetEndFrames > frames {
                let tailFrames = targetEndFrames - frames
                if tailFrames >= UInt64(0.05 * format.sampleRate) && tailFrames <= UInt64(3600 * format.sampleRate) {
                    do { try appendAlignedSilence(frames: tailFrames, format: format, feedRecognition: false) }
                    catch { recordingWriteFailed = true }
                }
            }
        }
        // Close the file even if the recognition service never returns its tail.
        recording?.close()
        if let recording {
            var event = makeEvent(type: "audio.recording")
            if recordingWriteFailed {
                event.state = "failed"
                event.code = "recording_failed"
                event.detail = "录音写入失败，无法确认保存。"
            } else if recording.frames == 0 && !failed {
                event.state = "missing"
            } else if recording.hasReadableFrames() {
                event.state = failed || !graceful ? "partial" : "saved"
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
        reportLevel()
        var event = makeEvent(type: "audio.stopped")
        event.state = "stopped"; onEvent(event)
    }

    private func fail(code: String, detail: String) {
        guard !failed else { return }
        failed = true
        if stopped {
            // A disk error while draining capture must still mark the recording
            // failed, even though the hardware has already stopped.
            var event = makeEvent(type: "audio.error")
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
        guard silenceWatchdog == nil else { return }
        silenceWatchdog = Task { @MainActor [weak self] in
            while !Task.isCancelled {
                do { try await Task.sleep(for: .milliseconds(200)) } catch { return }
                guard let self, !Task.isCancelled, !self.stopped, !self.failed else { return }
                guard self.hasReceivedRealAudio, let fmt = self.recordingFormat else { continue }
                let tickNs = DispatchTime.now().uptimeNanoseconds
                guard tickNs > self.lastRealAudioNs, tickNs - self.lastRealAudioNs >= 250_000_000 else { continue }
                self.gapFillActive = true
                let marginNs: UInt64 = 100_000_000
                let targetNs = tickNs > self.epochStartNs + marginNs ? tickNs - self.epochStartNs - marginNs : 0
                let targetFrames = UInt64((Double(targetNs) / 1_000_000_000.0 * fmt.sampleRate).rounded())
                if targetFrames > self.frames {
                    do {
                        try self.appendAlignedSilence(frames: targetFrames - self.frames, format: fmt, feedRecognition: true)
                    } catch {
                        self.recordingWriteFailed = true
                        self.fail(code: "recording_failed", detail: "Local recording could not be written; capture stopped.")
                        return
                    }
                }
            }
        }
    }

    private func appendAlignedSilence(frames count: UInt64, format: AVAudioFormat, feedRecognition: Bool, advanceLeadingRecognition: Bool = false) throws {
        guard count > 0 else { return }
        if !feedRecognition {
            try recording?.appendSilence(frames: count, format: format)
            frames += count
            seconds += Double(count) / format.sampleRate
            if advanceLeadingRecognition {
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
            try recording?.append(chunk)
            observe(chunk)
            if kind == .system {
                echoTracker.recordSystemPlayback(rms: 0, timestampNs: DispatchTime.now().uptimeNanoseconds)
            }
            recognition?.receive(chunk, voiced: false)
            remaining -= UInt64(batch)
        }
        if skippedFrames > 0 {
            try recording?.appendSilence(frames: skippedFrames, format: format)
            frames += skippedFrames
            seconds += Double(skippedFrames) / format.sampleRate
            recognition?.advanceTimelineWithoutSending(frames: Int(skippedFrames))
        }
    }

    private func observe(_ buffer: AVAudioPCMBuffer) {
        sampleRate = buffer.format.sampleRate
        let count = Int(buffer.frameLength)
        frames += UInt64(count)
        seconds += Double(count) / sampleRate
        if let samples = buffer.floatChannelData, count > 0 {
            var energy: Float = 0
            for index in 0..<count { energy += samples[0][index] * samples[0][index] }
            lastRMS = sqrt(energy / Float(count))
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
        onEvent(event)
    }

    private func makeEvent(type: String) -> AudioEvent {
        seq += 1
        return AudioEvent(meetingID: config.meetingID, captureEpoch: epoch,
                          streamID: "\(kind.rawValue)-\(epoch)", seq: seq, type: type, source: kind)
    }
}

/// Limits a failing render callback to one pending main-actor notification.
private final class FailureGate: @unchecked Sendable {
    private let lock = NSLock()
    private var failed = false
    func claim() -> Bool {
        lock.lock(); defer { lock.unlock() }
        if failed { return false }
        failed = true; return true
    }
}
