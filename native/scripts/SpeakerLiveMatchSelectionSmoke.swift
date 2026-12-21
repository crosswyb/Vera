// Actual AudioCore owns the recording and its native dry-run source. No device.
import AVFoundation
import Foundation

private final class DigitalTrack: CapturedAudioSource {
    var onAudio: ((AVAudioPCMBuffer) -> Void)?
    var onRateChange: (() -> Void)?
    var onFailure: ((String) -> Void)?
    func start() throws {}
    func stop() {}
    func chunk(_ index: Int, silent: Bool = false) -> AVAudioPCMBuffer {
        let format = AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1)!
        let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 800)!
        buffer.frameLength = 800
        let samples = buffer.floatChannelData![0]
        for i in 0..<800 {
            samples[i] = silent ? 0 : Float(0.1 * sin(Double(index * 800 + i) * Double.pi * 0.031))
        }
        return buffer
    }
}

@main
private struct SpeakerLiveMatchSelectionSmoke {
    @MainActor static func main() async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let grant = SpeakerTrackGrant(id: UUID(), meetingID: "synthetic-live-B", captureEpoch: "capture-1",
                                      source: .system, authorizationVersion: 1, sampleRate: 16_000,
                                      allowedFrames: 0..<48_000, expires: .now + .seconds(25))
        let permit = SpeakerLiveMatchPermit(project: UUID(), owner: UUID(), streamID: "approved-digital-stream",
                                            useVersion: 1, grant: grant)
        var fresh: SpeakerLiveMatchPermit? = permit
        let feed = SpeakerAudioFeed(grant:grant)!
        let selected = SpeakerLiveMatchSelection(permit:permit, current:{ fresh })!
        let track = DigitalTrack()
        let recorder = AudioCore(makeSource:{ _,_ in track }, makeSpeakerFeed:{ _,_,_ in feed },
                                 requestMicrophoneAccess:{ fatalError("no real microphone in synthetic fixture") })
        var events = [AudioEvent]()
        recorder.onEvent = { events.append($0) }
        try await recorder.start(.init(meetingID:grant.meetingID,sources:[.system],locale:"zh-CN",transcribe:false,
                                       recordingDirectory:root,captureEpoch:grant.captureEpoch))
        var count = 0
        var approved: SpeakerLiveMatchInput?
        for index in 0..<60 {
            track.onAudio?(track.chunk(index))
            try await Task.sleep(for:.milliseconds(4))
            if let hit = selected.poll(feed) {
                count += 1
                approved = hit
            }
        }
        guard let approved else { fatalError("no original PCM from the actual active AudioCore feed") }
        precondition(count == 1 && approved.samples.count == 48_000 && approved.frames == grant.allowedFrames)
        let expected = (0..<800).map { Float(0.1 * sin(Double($0) * Double.pi * 0.031)) }
        precondition(Array(approved.samples.prefix(800)) == expected)
        await recorder.stop()
        precondition(!selected.finish(approved.id,at:feed))
        let url = try CaptureRecording.fileURL(directory:root,epoch:grant.captureEpoch,source:.system)
        let stored = try AVAudioFile(forReading:url)
        precondition(stored.length == 48_000 && events.filter { $0.type == "audio.recording" && $0.state == "saved" }.count == 1)
        precondition(!events.contains(where:{ $0.type.contains("speaker") }))

        // Use the same bounded capture queue's normal gap/bleed/scoping metadata.
        for failure in ["bleed", "missingFrame", "expired", "revoked", "silence"] {
            let testFeed = SpeakerAudioFeed(grant:grant)!
            fresh = permit
            let selection = SpeakerLiveMatchSelection(permit:permit,current:{ fresh })!
            for i in 0..<60 {
                if failure == "missingFrame" && i == 2 { continue }
                if failure == "expired" && i == 2 { testFeed.invalidate() }
                if failure == "revoked" && i == 2 { fresh = nil }
                testFeed.offer(track.chunk(i,silent:failure == "silence"),meetingID:grant.meetingID,
                               epoch:grant.captureEpoch,source:grant.source,startFrame:UInt64(i*800),
                               suspectedBleed:failure == "bleed" && i == 2)
                precondition(selection.poll(testFeed) == nil)
            }
            precondition(selection.rejected)
        }
        fresh = permit
        let freshFeed = SpeakerAudioFeed(grant:grant)!
        let later = SpeakerLiveMatchSelection(permit:permit,current:{ fresh })!
        var last: SpeakerLiveMatchInput?
        for i in 0..<60 {
            freshFeed.offer(track.chunk(i),meetingID:grant.meetingID,epoch:grant.captureEpoch,source:grant.source,
                            startFrame:UInt64(i*800),suspectedBleed:false)
            last = later.poll(freshFeed) ?? last
        }
        precondition(later.finish(last!.id,at:freshFeed))
        precondition(!later.finish(last!.id,at:freshFeed))
        print("live QA collector: active original input, clean stop, five rejected conditions, one-shot output")
    }
}
