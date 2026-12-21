#if VERA_SPEAKER_QA && VERA_SPEAKER_WORKER_LAB
import AVFoundation
import CryptoKit
import Darwin
import Foundation

/// Uses the same AudioCore entry and frame queue, with an in-process synthetic
/// source in place of a device. This type does not exist in the released build.
@MainActor
public enum SpeakerQACaptureHarness {
    public struct Assessment: Codable {
        public let baselineFrames: Int64
        public let activeFrames: Int64
        public let withdrawnFrames: Int64
        public let identicalTail: Bool
        public let recordingEvents: [Int]
        public let modelMode: String
        public let windowsBeforeStop: Int
        public let authorizedTailWindows: Int
        public let finalFrame: UInt64?
        public let windowsBeforeWithdrawal: Int
        public let windowsAfterWithdrawal: Int
        public let noIdentityOutput: Bool
        public let noMicrophoneRequested: Bool
        public let baselineStopMS: Int64
        public let activeStopMS: Int64

        public var originalPreserved: Bool {
            baselineFrames == 19_200 && activeFrames == baselineFrames && withdrawnFrames == baselineFrames
                && identicalTail && recordingEvents == [1,1,1] && noIdentityOutput && noMicrophoneRequested
        }
        public var acousticPathPassed: Bool {
            originalPreserved && modelMode == "pinned_coreml" && windowsBeforeStop == 15
                && authorizedTailWindows == 9 && finalFrame == 19_200
                && windowsBeforeWithdrawal > 0 && windowsAfterWithdrawal == 0
        }
    }
    private enum Failure: Error { case invalidFixture, sealedAudio }
    private enum Trial { case baseline, normal, withdraw }
    private static let width = 800
    private static let count = 24
    private static let length = UInt64(width * count)
    private static let rate = 8_000.0

    private final class ToneTrack: CapturedAudioSource {
        var onAudio: ((AVAudioPCMBuffer) -> Void)?
        var onRateChange: (() -> Void)?
        var onFailure: ((String) -> Void)?
        func start() throws {}
        func stop() {}

        func sample(at index: Int) throws {
            guard let format = AVAudioFormat(standardFormatWithSampleRate:8_000,channels:1),
                  let buffer = AVAudioPCMBuffer(pcmFormat:format,frameCapacity:800),
                  let body = buffer.floatChannelData?[0] else { throw Failure.invalidFixture }
            buffer.frameLength = 800
            for i in 0..<800 {
                let t = Double(index*800+i)/8_000
                let base = index % 7 < 4 ? 283.0 : 462.0
                body[i] = Float((0.08 + sin(t*2)*0.06)*sin(t*2*Double.pi*base))
            }
            onAudio?(buffer)
        }
    }

    private final class SideState: @unchecked Sendable {
        struct Reading {
            var status = "opening"
            var windows = 0
            var tail = 0
            var finalFrame: UInt64?
            var authorized = true
            var afterStop = false
            var finalInputAcknowledged = false
            var done = false
        }
        private var state = Reading()
        private let lock = NSLock()
        func get() -> Reading { lock.withLock { state } }
        func ready() { lock.withLock { state.status = "pinned_coreml" } }
        func terminal(unavailable:Bool) {
            lock.withLock {
                if unavailable, state.authorized { state.status = "model_unavailable" }
                state.done = true
            }
        }
        func closedOriginal() { lock.withLock { state.afterStop = true } }
        func acknowledgedFinalInput() { lock.withLock { state.finalInputAcknowledged = true } }
        func revoke() { lock.withLock { state.authorized = false } }
        func accepted(_ range:Range<UInt64>,isTail:Bool) {
            lock.withLock {
                guard state.authorized else { return }
                state.windows += 1
                state.finalFrame = range.upperBound
                if isTail { state.tail += 1 }
            }
        }
    }

    private struct TrialResult {
        let frames: Int64
        let tail: SHA256.Digest
        let recordings: Int
        let noUnexpectedPayload: Bool
        let didRequestMicrophone: Bool
        let worker: SideState.Reading?
        let beforeWithdrawal: Int
        let stopMS: Int64
    }

    public static func run(root:URL, worker:URL?, model:URL?) async throws -> Assessment {
        let paths = root.appendingPathComponent("speaker-native-capture-" + UUID().uuidString,isDirectory:true)
        try FileManager.default.createDirectory(at:paths,withIntermediateDirectories:false,attributes:[.posixPermissions:0o700])
        // No deletion of state or recordings outside this fresh dedicated area.
        let baseline = try await capture(.baseline,paths,worker:nil,model:nil)
        let active = try await capture(.normal,paths,worker:worker,model:model)
        let withdrawn = try await capture(.withdraw,paths,worker:worker,model:model)
        let mode = active.worker?.status ?? "model_unavailable"
        return Assessment(baselineFrames:baseline.frames,activeFrames:active.frames,withdrawnFrames:withdrawn.frames,
                          identicalTail:baseline.tail == active.tail && baseline.tail == withdrawn.tail,
                          recordingEvents:[baseline.recordings,active.recordings,withdrawn.recordings],
                          modelMode:mode,windowsBeforeStop:(active.worker?.windows ?? 0)-(active.worker?.tail ?? 0),
                          authorizedTailWindows:active.worker?.tail ?? 0,finalFrame:active.worker?.finalFrame,
                          windowsBeforeWithdrawal:withdrawn.beforeWithdrawal,
                          windowsAfterWithdrawal:max(0,(withdrawn.worker?.windows ?? 0)-withdrawn.beforeWithdrawal),
                          noIdentityOutput:baseline.noUnexpectedPayload && active.noUnexpectedPayload && withdrawn.noUnexpectedPayload,
                          noMicrophoneRequested:!(baseline.didRequestMicrophone || active.didRequestMicrophone || withdrawn.didRequestMicrophone),
                          baselineStopMS:baseline.stopMS,activeStopMS:active.stopMS)
    }

    private static func capture(_ trial:Trial,_ folder:URL,worker:URL?,model:URL?) async throws -> TrialResult {
        let track = ToneTrack()
        let epoch = UUID(), meeting = UUID()
        let workGrant = UUID()
        let until = DispatchTime.now().uptimeNanoseconds + 15_000_000_000
        let consent = SpeakerTrackGrant(id:workGrant,meetingID:meeting.uuidString,captureEpoch:epoch.uuidString,source:.system,
                                        authorizationVersion:1,sampleRate:rate,allowedFrames:0..<length,expires:.now + .seconds(15))
        let state = SideState()
        let offer = SpeakerAudioFeed(grant:consent)
        let feed = trial == .baseline || worker == nil || model == nil ? nil : offer
        var microphone = false
        let core = AudioCore(makeSource:{ _,_ in track },
                             makeSpeakerFeed:{ _,_,_ in feed },
                             requestMicrophoneAccess:{ microphone = true; return false })
        var events: [AudioEvent] = []
        core.onEvent = { events.append($0) }
        var detached: Task<Void,Never>?
        if let worker, let model, let feed {
            detached = Task.detached(priority:.utility) {
                await driveWorker(worker:worker,model:model,grant:consent,until:until,feed:feed,state:state,
                                  project:UUID(),meeting:meeting,epoch:epoch)
            }
            let warmupEnd = ContinuousClock.now + .seconds(4)
            // This is the explicit trial preflight, not a recorder stop guard.
            while state.get().status == "opening", !state.get().done, ContinuousClock.now < warmupEnd {
                try await Task.sleep(for:.milliseconds(5))
            }
            if state.get().status != "pinned_coreml" { state.terminal(unavailable:true); state.revoke() }
        }
        defer { state.revoke(); detached?.cancel() }
        try await core.start(.init(meetingID:meeting.uuidString,sources:[.system],locale:"zh-CN",
                                   transcribe:false,recordingDirectory:folder,captureEpoch:epoch.uuidString))
        var beforeWithdrawal = 0
        for index in 0..<count {
            try track.sample(at:index)
            try await Task.sleep(for:.milliseconds(28))
            if trial == .withdraw && index == 17 {
                // Pair the real capture feed invalidation with application-side
                // result revocation. Continued recording is independent.
                state.revoke()
                beforeWithdrawal = state.get().windows
                core.revokeSpeakerProcessing()
            }
        }
        if trial == .normal, state.get().status == "pinned_coreml" {
            let queued = ContinuousClock.now + .milliseconds(150)
            while !state.get().finalInputAcknowledged && !state.get().done && ContinuousClock.now < queued {
                try await Task.sleep(for:.milliseconds(1))
            }
        }
        let beforeStop = ContinuousClock.now
        await core.stop()
        state.closedOriginal()
        let stop = beforeStop.duration(to:.now)
        let ms = stop.components.seconds*1_000 + stop.components.attoseconds/1_000_000_000_000_000
        let url = try CaptureRecording.fileURL(directory:folder,epoch:epoch.uuidString,source:.system)
        let audio = try AVAudioFile(forReading:url)
        guard audio.length == Int64(length), audio.processingFormat.sampleRate == rate,
              let tail = AVAudioPCMBuffer(pcmFormat:audio.processingFormat,frameCapacity:800) else {
            throw Failure.sealedAudio
        }
        audio.framePosition = audio.length - 800
        try audio.read(into:tail,frameCount:800)
        guard tail.frameLength == 800, let samples = tail.floatChannelData?[0] else { throw Failure.sealedAudio }
        let digest = SHA256.hash(data:Data(bytes:samples,count:800*MemoryLayout<Float>.size))
        // Collect already computed/authorized tail results only after the
        // independent recorder closes. UI can see the captured file immediately.
        if detached != nil {
            let tailDeadline = ContinuousClock.now + .seconds(3)
            while !state.get().done && ContinuousClock.now < tailDeadline {
                try await Task.sleep(for:.milliseconds(5))
            }
        }
        return TrialResult(frames:audio.length,tail:digest,
                           recordings:events.filter { $0.type == "audio.recording" && $0.state == "saved" }.count,
                           noUnexpectedPayload:events.allSatisfy { !$0.type.contains("speaker") },
                           didRequestMicrophone:microphone,worker:detached == nil ? nil : state.get(),
                           beforeWithdrawal:beforeWithdrawal,stopMS:ms)
    }

    private nonisolated static func driveWorker(worker:URL,model:URL,grant:SpeakerTrackGrant,
                                                until:UInt64,feed:SpeakerAudioFeed,state:SideState,
                                                project:UUID,meeting:UUID,epoch:UUID) async {
        var temporary = Array("/private/tmp/vera-speaker-worker-XXXXXX".utf8CString)
        guard mkdtemp(&temporary) != nil else { state.terminal(unavailable:true); return }
        let root = URL(fileURLWithPath:String(cString:temporary),isDirectory:true)
        defer { try? FileManager.default.removeItem(at:root) }
        var failed = true
        defer { state.terminal(unavailable:failed) }
        do {
            let pinned = root.appendingPathComponent("audio.mlmodelc",isDirectory:true)
            try FileManager.default.copyItem(at:model,to:pinned)
            try FileManager.default.setAttributes([.posixPermissions:0o700],ofItemAtPath:pinned.path)
            let request = SpeakerWorkerLabControl(hostPID:getpid(),sourcePID:getpid(),
                captureSocket:root.appendingPathComponent("pcm").path,resultSocket:root.appendingPathComponent("out").path,
                modelPath:pinned.path,grant:grant.id,project:project,meeting:meeting,epoch:epoch,purpose:"liveDiarization",
                authorizationVersion:grant.authorizationVersion,firstFrame:grant.allowedFrames.lowerBound,
                lastFrame:grant.allowedFrames.upperBound,untilUptimeNS:until)
            let scope = try request.scope()
            let allow = { state.get().authorized ? scope : nil }
            var pipe: SpeakerPeerChannel?
            let workerSession = try SpeakerWorkerLabSession(executable:worker,request:request,scope:scope,current:allow) { pid in
                pipe = try SpeakerPeerChannel(ownedFD:SpeakerWorkerLabSocket.connect(request.captureSocket),
                                              expectedPID:pid,scope:scope,current:allow)
            }
            guard let pipe else { throw Failure.invalidFixture }
            defer { workerSession.stop() }
            let deadline = scope.deadline
            while state.get().authorized, !Task.isCancelled, ContinuousClock.now < deadline {
                if let ready = try pipe.receive(for:grant.id) {
                    try pipe.commit(ready,for:grant.id) { data in
                        guard data == Data([2]) else { throw Failure.invalidFixture }
                    }
                    state.ready()
                    break
                }
                try await Task.sleep(for:.milliseconds(1))
            }
            var sent = UInt64(0)
            var acknowledged = UInt64(0)
            var closed = false
            while state.get().authorized, !Task.isCancelled, ContinuousClock.now < deadline {
                if let next = try? pipe.receive(for:grant.id) {
                    try pipe.commit(next,for:grant.id) { data in
                        guard data == Data([1]), next.sequence == acknowledged+2 else { throw Failure.invalidFixture }
                        acknowledged += 1
                        if next.frames.upperBound == scope.allowedFrames.upperBound { state.acknowledgedFinalInput() }
                    }
                }
                if state.get().afterStop, state.get().finalInputAcknowledged, !closed {
                    let end = scope.allowedFrames.upperBound
                    closed = try pipe.send(Data([3]),sequence:sent+1,frames:(end-1)..<end,for:grant.id) == .written
                }
                // The bounded capture queue stays independent of worker credit.
                // A stalled lane never makes the audio producer wait.
                if sent == acknowledged, let frame = await feed.next(for:grant) {
                    guard frame.channels.count == 1 else { throw Failure.invalidFixture }
                    if try pipe.send(frame.channels[0],sequence:sent+1,frames:frame.frames,for:grant.id) == .written {
                        sent += 1
                    }
                }
                do {
                    if let result = try workerSession.poll() {
                        try workerSession.accept(result) { range,_,tail in state.accepted(range,isTail:tail) }
                    }
                } catch SpeakerPeerChannel.Failure.unavailable {
                    failed = workerSession.waitForExit() != 0
                    return
                }
                try await Task.sleep(for:.milliseconds(1))
            }
            failed = state.get().authorized
        } catch {
            failed = state.get().authorized
        }
    }
}
#endif
