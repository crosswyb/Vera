#if VERA_SPEAKER_QA && VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
import AVFoundation
import Darwin
import Foundation

/// A distinct AppKit QA build can replace the *device* only, not the recorder,
/// clock or side-feed. Never calls TCC or a hardware API.
@MainActor
public final class SpeakerQALiveDigitalCapture {
    public enum Signal: String, Sendable { case reference, unrelated, silence, overlapping }
    public struct Scope: Equatable, Sendable {
        public let job: UUID
        public let project: UUID
        public let owner: UUID
        public let meeting: String
        public let epoch: String
        public let stream: String
        public let attributionVersion: UInt64
        public let useVersion:UInt64
        public let frames: Range<UInt64>
        public let expires: ContinuousClock.Instant
        public init(job:UUID,project:UUID,owner:UUID,meeting:String,epoch:String,stream:String,
                    attributionVersion:UInt64,useVersion:UInt64,frames:Range<UInt64>,expires:ContinuousClock.Instant) {
            self.job=job; self.project=project; self.owner=owner; self.meeting=meeting; self.epoch=epoch
            self.stream=stream; self.attributionVersion=attributionVersion; self.useVersion=useVersion
            self.frames=frames; self.expires=expires
        }
    }
    public struct Cut: Sendable {
        public let id: UUID
        public let frames: Range<UInt64>
        public let samples: [Float]
    }
    public enum Failure: Error { case invalidScope, expired, inputDenied }

    private final class Source: CapturedAudioSource {
        var onAudio: ((AVAudioPCMBuffer) -> Void)?
        var onRateChange: (() -> Void)?
        var onFailure: ((String) -> Void)?
        private let signal:Signal
        private var clock: Task<Void,Never>?
        private var cursor = 0
        init(_ signal:Signal) { self.signal = signal }
        func start() throws {
            guard clock == nil else { return }
            clock = Task { @MainActor [weak self] in
                let clock = ContinuousClock()
                var next = clock.now
                while let self, !Task.isCancelled {
                    if self.cursor >= 16_000 * 180 { self.onFailure?("qa_duration_limit"); return }
                    do {
                        try self.emit()
                        next = max(next + .milliseconds(20),clock.now)
                        try await clock.sleep(until:next)
                    } catch {
                        if !Task.isCancelled { self.onFailure?("qa_signal_error") }
                        return
                    }
                }
            }
        }
        private func emit() throws {
            guard let format = AVAudioFormat(standardFormatWithSampleRate:16000,channels:1),
                  let b = AVAudioPCMBuffer(pcmFormat:format,frameCapacity:320),
                  let values = b.floatChannelData?[0] else { throw Failure.inputDenied }
            b.frameLength = 320
            for i in 0..<320 {
                let absolute = Double(cursor + i)
                // Match the deterministic A archive's signal family, not text
                // or a saved clip. This stream exists regardless of consent.
                let t = absolute / 16000
                let one = (6500.0 / 32768) * (0.6 + 0.15 * sin(absolute * 3 / 3720)) * sin(2 * Double.pi * 229*t)
                let two = 0.12 * (0.5 + 0.5 * sin(7*t)) * sin(2 * Double.pi * 733*t)
                switch signal {
                case .reference: values[i] = Float(one)
                case .unrelated: values[i] = Float(two)
                case .silence: values[i] = 0
                case .overlapping: values[i] = Float(one+two)
                }
            }
            cursor += 320
            onAudio?(b)
        }
        func stop() { clock?.cancel(); clock = nil }
    }

    public let meeting:String
    public let epoch:String
    public var stream:String { "microphone-" + epoch }
    public private(set) var actualFirstMatchedFrame:UInt64?
    private let source:Source
    private let signal:Signal
    private lazy var recorder = AudioCore(makeSource:{ [source] _,_ in source },
                                          requestMicrophoneAccess:{ true /* sole source is synthetic, no TCC API */ })
    private var activeScope:Scope?
    private var publicationScope:Scope?
    private var feed:SpeakerAudioFeed?
    private var selection:SpeakerLiveMatchSelection?
    private let directory:URL

    public init(meeting:String,epoch:String,directory:URL,signal:Signal) throws {
        var st = stat()
        guard !meeting.isEmpty,!epoch.isEmpty, meeting.utf8.count <= 100,epoch.utf8.count <= 96,
              lstat(directory.path,&st) == 0, st.st_uid == geteuid(),
              st.st_mode & S_IFMT == S_IFDIR, st.st_mode & 0o777 == 0o700,
              directory.path.hasPrefix("/private/tmp/vera-speaker-app-qa-"),
              directory.resolvingSymlinksInPath().standardizedFileURL == directory.standardizedFileURL else {
            throw Failure.inputDenied
        }
        self.meeting=meeting; self.epoch=epoch; self.source=Source(signal); self.signal=signal; self.directory=directory
    }

    public func start(event:@escaping(AudioEvent)->Void) async throws {
        recorder.onEvent = event
        try await recorder.start(.init(meetingID:meeting,sources:[.microphone],locale:"zh-CN",
                transcribe:false,recordingDirectory:directory,captureEpoch:epoch))
    }

    public var originalFrame:UInt64? { recorder.qaOriginalFrame(meeting:meeting,epoch:epoch,source:.microphone) }

    public func futureFrame() -> UInt64? {
        guard let frame=originalFrame,frame > 0,frame <= UInt64.max - 22_400 else { return nil }
        return (frame + 6_400 + 15_999) / 16_000 * 16_000
    }

    public func arm(_ scope:Scope, proposedFirst:UInt64) throws {
        guard scope.meeting == meeting,scope.epoch == epoch,scope.stream == stream,
              scope.frames.lowerBound == proposedFirst,scope.frames.count == 64_000,
              scope.frames.lowerBound % 320 == 0, scope.expires > .now,
              let frame=originalFrame,frame < proposedFirst,
              feed == nil, publicationScope == nil else { throw Failure.invalidScope }
        // The lab generator gives this synthetic-only overlap truth; it is
        // never treated as real speaker/echo discrimination.
        guard signal != .overlapping else { throw Failure.inputDenied }
        let grant = SpeakerTrackGrant(id:scope.job,meetingID:meeting,captureEpoch:epoch,source:.microphone,
              authorizationVersion:scope.attributionVersion,sampleRate:16_000,allowedFrames:scope.frames,expires:scope.expires)
        guard let feed=SpeakerAudioFeed(grant:grant) else { throw Failure.invalidScope }
        let permit = SpeakerLiveMatchPermit(project:scope.project,owner:scope.owner,streamID:stream,useVersion:scope.useVersion,grant:grant)
        activeScope=scope
        guard let selection=SpeakerLiveMatchSelection(permit:permit,current:{ [weak self] in
            self?.activeScope == scope ? permit : nil
        }), recorder.qaSetLiveSpeakerFeed(feed,grant:grant) else {
            activeScope=nil
            throw Failure.invalidScope
        }
        self.feed=feed; self.selection=selection
        actualFirstMatchedFrame=nil
    }

    public func next(_ scope:Scope) throws -> Cut? {
        guard activeScope == scope, scope.expires > .now,let selection,let feed else { throw Failure.expired }
        if let cut=selection.poll(feed) {
            actualFirstMatchedFrame=cut.frames.lowerBound
            return .init(id:cut.id,frames:cut.frames,samples:cut.samples)
        }
        if selection.rejected { throw Failure.inputDenied }
        return nil
    }

    public func anchor(_ cut:Cut,scope:Scope) -> AudioEvent? {
        guard cut.frames == scope.frames,activeScope == scope,scope.expires > .now,
              actualFirstMatchedFrame == cut.frames.lowerBound,let grant=feed?.grant else { return nil }
        return recorder.qaSyntheticAnchor(grant:grant,segment:"synthetic-" + cut.id.uuidString.prefix(20).lowercased())
    }

    /// Precisely one local result fence. It may only be used for the pending
    /// loan from this capture. The backend separately validates its own lease.
    public func finish(_ cut:Cut,scope:Scope) -> Bool {
        guard activeScope == scope,let selection,let feed,selection.finish(cut.id,at:feed) else { return false }
        revoke()
        publicationScope=scope
        return true
    }

    public func isCapturing(_ scope:Scope) -> Bool {
        meeting == scope.meeting && epoch == scope.epoch && stream == scope.stream && originalFrame != nil
            && scope.expires > .now && (activeScope == scope || publicationScope == scope)
    }

    public func revoke() {
        if let grant=feed?.grant { _ = recorder.qaSetLiveSpeakerFeed(nil,grant:grant) }
        selection?.invalidate(); feed?.invalidate()
        activeScope=nil; publicationScope=nil; feed=nil; selection=nil
    }

    public func stop() async {
        revoke()
        await recorder.stop()
    }
}
#endif
