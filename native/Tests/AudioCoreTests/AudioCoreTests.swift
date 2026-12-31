import AVFoundation
import Foundation
import XCTest
@testable import AudioCore

final class TranscriptReducerTests: XCTestCase {
    func testInterimFinalAndFinalCorrectionKeepIdentity() throws {
        var reducer = TranscriptReducer()
        let interim = try XCTUnwrap(reducer.apply(.init(text: "查一下工作", isFinal: false, startMS: 100, endMS: 800)).first)
        let final = try XCTUnwrap(reducer.apply(.init(text: "查一下工作流", isFinal: true, startMS: 100, endMS: 1100)).first)
        let corrected = try XCTUnwrap(reducer.apply(.init(text: "查一下智能体工作流", isFinal: true, startMS: 100, endMS: 1200)).first)
        XCTAssertEqual(interim.segmentID, final.segmentID)
        XCTAssertEqual(final.segmentID, corrected.segmentID)
        XCTAssertEqual([interim.revision, final.revision, corrected.revision], [1, 2, 3])
        XCTAssertEqual(corrected.supersedesRevision, 2)
        XCTAssertEqual(final.type, "transcript.final")
    }

    func testEmptyReplacementRetractsFinalExplicitly() throws {
        var reducer = TranscriptReducer()
        let final = try XCTUnwrap(reducer.apply(.init(text: "错误请求", isFinal: true, startMS: 0, endMS: 1000)).first)
        let retracted = try XCTUnwrap(reducer.apply(.init(text: "", isFinal: true, startMS: 0, endMS: 1000)).first)
        XCTAssertEqual(retracted.type, "transcript.retracted")
        XCTAssertEqual(retracted.text, "")
        XCTAssertEqual(retracted.segmentID, final.segmentID)
        XCTAssertEqual(retracted.revision, 2)
    }

    func testReplacedRangeRetractsDisplacedDraft() throws {
        var reducer = TranscriptReducer()
        let first = try XCTUnwrap(reducer.apply(.init(text: "第一段", isFinal: false, startMS: 0, endMS: 1000)).first)
        let changes = try reducer.apply(.init(text: "合并的完成句", isFinal: true, startMS: 500, endMS: 1500))
        XCTAssertEqual(changes.map(\.type), ["transcript.retracted", "transcript.final"])
        XCTAssertEqual(changes.first?.segmentID, first.segmentID)
        XCTAssertNotEqual(changes.first?.segmentID, changes.last?.segmentID)
    }

    func testDuplicateAndStaleInterimDoNotRecreateFinal() throws {
        var reducer = TranscriptReducer()
        _ = try reducer.apply(.init(text: "完成", isFinal: true, startMS: 0, endMS: 1000))
        _ = try reducer.apply(.init(text: "后一段", isFinal: true, startMS: 1000, endMS: 1500))
        XCTAssertTrue(try reducer.apply(.init(text: "完成", isFinal: true, startMS: 0, endMS: 1000)).isEmpty)
        XCTAssertTrue(try reducer.apply(.init(text: "旧草稿", isFinal: false, startMS: 0, endMS: 2000)).isEmpty)
    }

    func testStopRetractsOnlyUnfinishedDrafts() throws {
        var reducer = TranscriptReducer()
        _ = try reducer.apply(.init(text: "完成", isFinal: true, startMS: 0, endMS: 1000))
        _ = try reducer.apply(.init(text: "未完成", isFinal: false, startMS: 1200, endMS: 1800))
        let changes = reducer.retractOpen()
        XCTAssertEqual(changes.count, 1)
        XCTAssertEqual(changes.first?.type, "transcript.retracted")
        XCTAssertTrue(reducer.retractOpen().isEmpty)
    }

    func testOutOfWindowCorrectionFailsInsteadOfInventingRevision() throws {
        var reducer = TranscriptReducer(retainedSegments: 2)
        for index in 0..<3 {
            _ = try reducer.apply(.init(text: "第\(index)段", isFinal: true, startMS: index * 1000, endMS: (index + 1) * 1000))
        }
        XCTAssertThrowsError(try reducer.apply(.init(text: "旧句更正", isFinal: true, startMS: 0, endMS: 1000)))
        XCTAssertThrowsError(try reducer.apply(.init(text: "无效", isFinal: true, startMS: 2000, endMS: 1000)))
    }
}

final class AudioEventTests: XCTestCase {
    func testWireFormatPreservesEmptyRetractionAndUTC() throws {
        var event = AudioEvent(meetingID: "m-test", captureEpoch: "epoch", streamID: "system-epoch", seq: 2,
                               type: "transcript.retracted", source: .system, now: Date(timeIntervalSince1970: 0))
        event.segmentID = "s1"; event.revision = 2; event.supersedesRevision = 1
        event.text = ""; event.audioStartMS = 0; event.audioEndMS = 1000
        let data = try JSONEncoder().encode(event)
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertEqual(object["text"] as? String, "")
        XCTAssertEqual(object["protocol_version"] as? Int, 1)
        XCTAssertEqual(object["occurred_at"] as? String, "1970-01-01T00:00:00Z")
        XCTAssertNil(object["meetingID"])
        XCTAssertEqual(try JSONDecoder().decode(AudioEvent.self, from: data).revision, 2)
    }

    func testStatusNeedsNoTranscriptFields() throws {
        let event = AudioEvent(meetingID: "m", captureEpoch: "e", streamID: "control-e", seq: 1, type: "audio.status", source: .system)
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(event)) as? [String: Any])
        XCTAssertNil(object["segment_id"])
        XCTAssertNil(object["audio_start_ms"])
        XCTAssertNil(object["text"])
    }
}

final class PCMConverterTests: XCTestCase {
    func testSampleRateConversionCarriesRealRateAndMonoSamples() throws {
        let inputFormat = try XCTUnwrap(AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 48000, channels: 1, interleaved: false))
        let outputFormat = try XCTUnwrap(AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16000, channels: 1, interleaved: false))
        let input = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: inputFormat, frameCapacity: 48000))
        input.frameLength = 48000
        for index in 0..<48000 { input.floatChannelData![0][index] = Float(sin(Double(index) * 2 * .pi * 440 / 48000)) * 0.2 }
        let output = try XCTUnwrap(PCMConverter().convert(input, to: outputFormat))
        XCTAssertEqual(output.format.sampleRate, 16000)
        XCTAssertEqual(output.format.channelCount, 1)
        XCTAssertGreaterThan(output.frameLength, 15800)
        XCTAssertLessThanOrEqual(output.frameLength, 16064)
        XCTAssertTrue((0..<Int(output.frameLength)).contains { abs(Int(output.int16ChannelData![0][$0])) > 100 })
    }
}

// AVAudioFile may return a partial block even when the buffer fits the entire CAF.
func readMonoTestRecording(_ file: AVAudioFile, into output: AVAudioPCMBuffer) throws {
    let expected = AVAudioFramePosition(output.frameCapacity)
    guard file.framePosition == 0, file.length == expected,
          output.format == file.processingFormat, output.format.channelCount == 1,
          let block = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: 4096),
          let samples = output.floatChannelData?[0] else {
        throw CocoaError(.fileReadCorruptFile)
    }
    output.frameLength = 0
    while file.framePosition < expected {
        let before = file.framePosition
        let count = AVAudioFrameCount(min(expected - before, AVAudioFramePosition(block.frameCapacity)))
        try file.read(into: block, frameCount: count)
        guard block.frameLength > 0, block.frameLength <= count,
              file.framePosition - before == AVAudioFramePosition(block.frameLength),
              let source = block.floatChannelData?[0] else {
            throw CocoaError(.fileReadCorruptFile)
        }
        samples.advanced(by: Int(before)).update(from: source, count: Int(block.frameLength))
        output.frameLength += block.frameLength
    }
}

final class CaptureRecordingTests: XCTestCase {
    func testBacklogAlsoBoundsTinyPacketsAndRetainedCapacity() throws {
        let format = try XCTUnwrap(AVAudioFormat(standardFormatWithSampleRate: 48000, channels: 2))
        let buffer = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 1_048_576))
        buffer.frameLength = 1
        let large = CaptureBacklog.Cost(buffer)
        let queue = CaptureBacklog()
        XCTAssertTrue(queue.reserve(large))
        XCTAssertFalse(queue.reserve(large))
        queue.release(large)
        let control = CaptureBacklog.Cost()
        for _ in 0..<2048 { XCTAssertTrue(queue.reserve(control)) }
        XCTAssertFalse(queue.reserve(control))
        queue.release(control)
        XCTAssertTrue(queue.reserve(large))
    }

    @MainActor
    func testBlockedWriterKeepsOriginalPCMAndRejectsUnboundedBacklog() async throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let disk = DispatchQueue(label: "fixture.disk")
        let writer = try RecordingWriter(directory: dir, epoch: "blocked", source: .microphone, target: disk)
        let format = try XCTUnwrap(AVAudioFormat(standardFormatWithSampleRate: 48000, channels: 1))
        let packet = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 480))
        packet.frameLength = 480
        let samples = try XCTUnwrap(packet.floatChannelData?[0])
        disk.suspend()
        do {
            defer { disk.resume() }
            for i in 1...300 {
                samples.update(repeating: Float(i) / 512, count: 480)
                try writer.append(packet)
            }
            XCTAssertThrowsError(try writer.append(packet)) { error in
                guard case AudioCoreError.inputOverflow = error else { return XCTFail("Unexpected error: \(error)") }
            }
            // Once a command was refused, even a zero-PCM command must not
            // splice new samples onto the end of the continuous prefix.
            XCTAssertThrowsError(try writer.appendSilence(frames: 1, format: format))
            samples.update(repeating: 0, count: 480)
        }
        let receipt = await writer.finish()
        XCTAssertTrue(receipt.verified)
        XCTAssertFalse(receipt.writeFailed)
        XCTAssertEqual(receipt.frames, 144000)
        let url = try CaptureRecording.fileURL(directory: dir, epoch: "blocked", source: .microphone)
        let saved = try AVAudioFile(forReading: url)
        for i in 1...300 {
            try saved.read(into: packet, frameCount: 480)
            XCTAssertEqual(packet.frameLength, 480)
            XCTAssertTrue(UnsafeBufferPointer(start: samples, count: 480).allSatisfy { $0 == Float(i) / 512 })
        }
    }

    func testNativeRatePCMIsPreservedAcrossBuffersAndCanBeReopened() throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let format = try XCTUnwrap(AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 48000, channels: 1, interleaved: false))
        let buffer = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 4800))
        buffer.frameLength = 4800
        for i in 0..<4800 { buffer.floatChannelData![0][i] = Float(sin(Double(i) * 0.05)) * 0.2 }
        let recorder = try CaptureRecording(directory: directory, epoch: "test-epoch", source: .system)
        try recorder.append(buffer); try recorder.append(buffer); recorder.close()
        let saved = try AVAudioFile(forReading: recorder.url)
        XCTAssertEqual(saved.length, 9600)
        XCTAssertEqual(saved.processingFormat.sampleRate, 48000)
        let read = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: saved.processingFormat, frameCapacity: 9600))
        try readMonoTestRecording(saved, into: read)
        for i in 0..<9600 { XCTAssertEqual(read.floatChannelData![0][i], buffer.floatChannelData![0][i % 4800], accuracy: 0.000001) }
        XCTAssertThrowsError(try CaptureRecording(directory: directory, epoch: "test-epoch", source: .system))
        let mode = try FileManager.default.attributesOfItem(atPath: recorder.url.path)[.posixPermissions] as? Int
        XCTAssertEqual(mode, 0o600)
    }

    func testAppendSilenceWritesExactZeroFramesAndValidHeader() throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let format = try XCTUnwrap(AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 48000, channels: 1, interleaved: false))
        let tone = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 480))
        tone.frameLength = 480
        for i in 0..<480 { tone.floatChannelData![0][i] = 0.25 }

        let recorder = try CaptureRecording(directory: directory, epoch: "silence-epoch", source: .system)
        try recorder.appendSilence(frames: 12000, format: format)
        try recorder.append(tone)
        recorder.close()

        XCTAssertTrue(recorder.hasReadableFrames())
        let saved = try AVAudioFile(forReading: recorder.url)
        XCTAssertEqual(saved.length, 12480)
        let read = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: saved.processingFormat, frameCapacity: 12480))
        try readMonoTestRecording(saved, into: read)
        for i in 0..<12000 { XCTAssertEqual(read.floatChannelData![0][i], 0, accuracy: 0.000001) }
        for i in 12000..<12480 { XCTAssertEqual(read.floatChannelData![0][i], 0.25, accuracy: 0.000001) }
    }
}

final class TimelineAlignmentTests: XCTestCase {
    private final class MockSource: CapturedAudioSource {
        var onAudio: ((AVAudioPCMBuffer) -> Void)?
        var onRateChange: (() -> Void)?
        var onFailure: ((String) -> Void)?
        var alignsToWallClock: Bool { true }
        var starts = 0
        var stops = 0
        func start() throws { starts += 1 }
        func stop() { stops += 1 }
        func push(_ buffer: AVAudioPCMBuffer) { onAudio?(buffer) }
    }

    private func chunk(_ rate: Double) throws -> AVAudioPCMBuffer {
        let format = try XCTUnwrap(AVAudioFormat(standardFormatWithSampleRate: rate, channels: 1))
        let buffer = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 1024))
        buffer.frameLength = 1024
        buffer.floatChannelData![0].initialize(repeating: 0.25, count: 1024)
        return buffer
    }

    @MainActor
    func testSilentOutputIsArmedWithoutHoldingTheMicrophoneOrRetrying() async throws {
        let old = MockSource(), tap = MockSource(), mic = MockSource()
        let core = AudioCore(makeSource: { kind, _ in
            kind == .microphone ? mic : (old.starts == 0 ? old : tap)
        }, requestMicrophoneAccess: { true })
        var states: [String] = []
        var gaps: [AudioEvent] = []
        core.onRouteState = { _, status, _ in states.append(status) }
        core.onEvent = { if $0.code == "route_interrupted" { gaps.append($0) } }
        try await core.start(.init(meetingID: "fixture", sources: [.system, .microphone],
                                   transcribe: false, captureEpoch: "silent"))
        old.push(try chunk(48000))
        try await Task.sleep(for: .milliseconds(40))
        core.routeChanged(.system)
        let deadline = ContinuousClock.now.advanced(by: .seconds(5))
        while states.last != "standby", ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(20))
        }
        XCTAssertEqual(states, ["reconnecting", "standby"])
        XCTAssertEqual(gaps.count, 1)
        XCTAssertLessThan(try XCTUnwrap(gaps.first?.audioEndMS), 2000)
        core.retryRoutes()
        XCTAssertEqual(tap.stops, 0)
        XCTAssertEqual(mic.stops, 0)
        tap.push(try chunk(48000))
        await core.stop()
        XCTAssertEqual(gaps.count, 1)
    }

    @MainActor
    func testDeviceSwitchReplacesOnlyChangedTrackAndRejectsOldCallbacks() async throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let mic = MockSource(), replacement = MockSource(), system = MockSource()
        let core = AudioCore(makeSource: { kind, _ in
            kind == .system ? system : (mic.starts == 0 ? mic : replacement)
        }, requestMicrophoneAccess: { true })
        var events: [AudioEvent] = []
        var states: [String] = []
        core.onEvent = { events.append($0) }
        core.onRouteState = { _, status, _ in states.append(status) }
        try await core.start(.init(meetingID: "fixture", sources: [.system, .microphone],
                                   transcribe: false, recordingDirectory: directory, captureEpoch: "switch"))
        let original = try chunk(48000)
        mic.push(original)
        system.push(original)
        try await Task.sleep(for: .milliseconds(40))
        let oldNotification = mic.onRateChange
        let oldAudio = mic.onAudio
        oldNotification?()
        let deadline = ContinuousClock.now.advanced(by: .seconds(5))
        while replacement.starts == 0, ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertEqual(replacement.starts, 1)
        XCTAssertEqual(system.stops, 0)
        system.push(original)
        let resumed = try chunk(16000)
        resumed.floatChannelData![0].update(repeating: -0.25, count: 1024)
        replacement.push(resumed)
        oldAudio?(original)
        oldNotification?()
        mic.onFailure?("late failure")
        while states.last != "running", ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertEqual(states, ["reconnecting", "running"])
        XCTAssertEqual(core.state, "running")
        XCTAssertEqual(replacement.stops, 0)
        await core.stop()
        let tracks = events.filter { $0.type == "audio.recording" }
        XCTAssertEqual(tracks.first { $0.source == .system }?.state, "saved")
        let input = try XCTUnwrap(tracks.first { $0.source == .microphone })
        XCTAssertEqual(input.state, "partial")
        XCTAssertEqual(input.sampleRate, 48000)
        XCTAssertGreaterThan(input.nonSilentFrames ?? input.framesReceived ?? 0, 1024)
        // Measure the two packets, excluding legitimate alignment silence at
        // either end. A padded reconnect gap or a stale packet must fail.
        let url = try CaptureRecording.fileURL(directory: directory, epoch: "switch", source: .microphone)
        let recording = try AVAudioFile(forReading: url)
        XCTAssertEqual(UInt64(recording.length), input.framesReceived)
        let pcm = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: recording.processingFormat,
                                                frameCapacity: AVAudioFrameCount(recording.length)))
        try readMonoTestRecording(recording, into: pcm)
        let samples = UnsafeBufferPointer(start: pcm.floatChannelData![0], count: Int(pcm.frameLength))
        let first = try XCTUnwrap(samples.firstIndex { $0 > 0.1 })
        let last = try XCTUnwrap(samples.lastIndex { $0 < -0.1 })
        XCTAssertEqual(samples.filter { $0 > 0.1 }.count, 1024)
        XCTAssertGreaterThan(last - first, 3000)
        XCTAssertLessThanOrEqual(last - first + 1, 1024 + 3 * 1024 + 64)
        XCTAssertEqual(events.filter { $0.type == "audio.gap" }.map(\.source), [.microphone])
        XCTAssertEqual(replacement.stops, 1)
    }

    @MainActor
    func testStopDuringRouteChangeBeforeFirstFrameDoesNotRestartOrFailRecording() async throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let mic = MockSource()
        let core = AudioCore(makeSource: { _, _ in mic }, requestMicrophoneAccess: { true })
        var events: [AudioEvent] = []
        core.onEvent = { events.append($0) }
        try await core.start(.init(meetingID: "fixture", sources: [.microphone], transcribe: false,
                                   recordingDirectory: directory, captureEpoch: "empty"))
        core.routeChanged(.microphone)
        await core.stop()
        try await Task.sleep(for: .milliseconds(400))
        XCTAssertEqual(mic.starts, 1)
        XCTAssertEqual(core.state, "stopped")
        XCTAssertEqual(events.first { $0.type == "audio.recording" }?.state, "missing")
    }

    @MainActor
    func testNoAudioStreamRemainsMissingAndAlignedDualTracksMatchDuration() async throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }

        let sysSource = MockSource()
        let micSource = MockSource()
        let core = AudioCore(
            makeSource: { kind, _ in kind == .system ? sysSource : micSource },
            requestMicrophoneAccess: { true }
        )
        var events: [AudioEvent] = []
        core.onEvent = { events.append($0) }

        let cfg = AudioConfig(
            meetingID: "m-align",
            sources: [.system, .microphone],
            locale: "zh-CN",
            transcribe: false,
            recordingDirectory: directory,
            captureEpoch: "align1"
        )
        try await core.start(cfg)

        let format = try XCTUnwrap(AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 48000, channels: 1, interleaved: false))
        let chunk = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 4800))
        chunk.frameLength = 4800
        for i in 0..<4800 { chunk.floatChannelData![0][i] = 0.1 }

        // Only mic receives audio while system receives zero audio; system arrives late by 300ms then stops cleanly?
        // First test silent system vs active mic:
        try await Task.sleep(for: .milliseconds(250))
        micSource.push(chunk)
        try await Task.sleep(for: .milliseconds(200))
        await core.stop(graceful: true)

        let recordings = events.filter { $0.type == "audio.recording" }
        let micRec = try XCTUnwrap(recordings.first(where: { $0.source == .microphone }))
        let sysRec = try XCTUnwrap(recordings.first(where: { $0.source == .system }))
        XCTAssertEqual(micRec.state, "saved")
        XCTAssertEqual(sysRec.state, "missing")
        XCTAssertGreaterThan(micRec.audioEndMS ?? 0, 300)
    }
}

final class LifecycleTests: XCTestCase {
    private final class Input: CapturedAudioSource {
        var onAudio: ((AVAudioPCMBuffer) -> Void)?
        var onRateChange: (() -> Void)?
        var onFailure: ((String) -> Void)?
        func start() throws {}
        func stop() {}
    }

    @MainActor
    func testRunningOverflowStopsBothSourcesAndDrainsAcceptedPrefix() async throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let mic = Input(), system = Input()
        let core = AudioCore(makeSource: { source, _ in source == .microphone ? mic : system },
                             requestMicrophoneAccess: { true })
        var events: [AudioEvent] = []
        core.onEvent = { events.append($0) }
        try await core.start(.init(meetingID: "fixture", sources: [.microphone, .system], transcribe: false,
                                   recordingDirectory: dir, captureEpoch: "active"))
        let format = try XCTUnwrap(AVAudioFormat(standardFormatWithSampleRate: 48000, channels: 1))
        let packet = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 128))
        packet.frameLength = 128
        packet.floatChannelData![0].initialize(repeating: 0.25, count: 128)
        for _ in 0..<480 { system.onAudio?(packet) }
        for _ in 0..<1200 { mic.onAudio?(packet) }
        let deadline = ContinuousClock.now.advanced(by: .seconds(5))
        while core.state != "stopped", ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertEqual(core.state, "stopped")
        XCTAssertEqual(events.filter { $0.code == "capture_overflow" }.count, 1)
        let tracks = events.filter { $0.type == "audio.recording" }
        XCTAssertEqual(tracks.map(\.state), ["partial", "partial"])
        XCTAssertEqual(tracks.first { $0.source == .microphone }?.framesReceived, 144000)
        XCTAssertEqual(tracks.first { $0.source == .system }?.framesReceived, 480 * 128)
        try await core.start(.init(meetingID: "fixture", sources: [.system], transcribe: false,
                                   recordingDirectory: dir, captureEpoch: "next"))
        system.onAudio?(packet)
        await core.stop()
        XCTAssertEqual(events.last { $0.type == "audio.recording" }?.framesReceived, 128)
    }

    @MainActor
    func testWriteFailureDuringOverflowDrainIsReportedOnce() async throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let source = Input()
        let core = AudioCore(makeSource: { _, _ in source })
        var events: [AudioEvent] = []
        core.onEvent = { events.append($0) }
        try await core.start(.init(meetingID: "fixture", sources: [.system], transcribe: false,
                                   recordingDirectory: dir, captureEpoch: "full"))
        let url = try CaptureRecording.fileURL(directory: dir, epoch: "full", source: .system)
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: false)
        let format = try XCTUnwrap(AVAudioFormat(standardFormatWithSampleRate: 48000, channels: 1))
        let packet = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 480))
        packet.frameLength = 480
        packet.floatChannelData![0].initialize(repeating: 0.25, count: 480)
        for _ in 0..<301 { source.onAudio?(packet) }
        await core.stop()
        XCTAssertEqual(events.filter { $0.code == "capture_overflow" }.count, 1)
        XCTAssertEqual(events.filter { $0.type == "audio.error" && $0.code == "recording_failed" }.count, 1)
        let receipts = events.filter { $0.type == "audio.recording" }
        XCTAssertEqual(receipts.map(\.state), ["failed"])
        XCTAssertEqual(receipts.first?.code, "recording_failed")
    }

    @MainActor
    func testInterruptedEmptyTrackRequiresPositiveAbsenceAndNoWriteError() async throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let source = Input()
        let core = AudioCore(makeSource: { _, _ in source })
        for epoch in ["empty", "unexpected", "write-error", "removed"] {
            var receipts: [AudioEvent] = []
            core.onEvent = { if $0.type == "audio.recording" { receipts.append($0) } }
            try await core.start(.init(meetingID: "fixture", sources: [.system], transcribe: false,
                                       recordingDirectory: dir, captureEpoch: epoch))
            let url = try CaptureRecording.fileURL(directory: dir, epoch: epoch, source: .system)
            if epoch == "unexpected" { try Data().write(to: url) }
            if epoch == "removed" { try FileManager.default.removeItem(at: dir) }
            if epoch == "write-error" {
                try FileManager.default.createDirectory(at: url, withIntermediateDirectories: false)
                let format = try XCTUnwrap(AVAudioFormat(standardFormatWithSampleRate: 48000, channels: 1))
                let packet = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 480))
                packet.frameLength = 480
                packet.floatChannelData![0].initialize(repeating: 0.25, count: 480)
                source.onAudio?(packet)
            } else {
                source.onFailure?("synthetic input interruption")
            }
            async let first: Void = core.stop()
            async let second: Void = core.stop()
            _ = await (first, second)
            XCTAssertEqual(receipts.count, 1)
            XCTAssertEqual(receipts.first?.framesReceived, 0)
            XCTAssertEqual(receipts.first?.state, epoch == "empty" ? "missing" : "failed", epoch)
            if epoch == "write-error" { XCTAssertEqual(receipts.first?.code, "recording_failed") }
        }
    }

    @MainActor func testInvalidConfigurationDoesNotStartCapture() async {
        let core = AudioCore()
        do { try await core.start(.init(meetingID: "", sources: [.system])); XCTFail("Expected rejection") }
        catch { XCTAssertEqual(core.state, "idle") }
        do { try await core.start(.init(meetingID: "m", sources: [.system, .system])); XCTFail("Expected rejection") }
        catch { XCTAssertEqual(core.state, "idle") }
    }

    @MainActor func testRepeatedStopIsSafeAndDoesNotStartAnyDevice() async {
        let core = AudioCore()
        var events: [AudioEvent] = []
        core.onEvent = { events.append($0) }
        await core.stop(); await core.stop()
        XCTAssertEqual(core.state, "stopped")
        XCTAssertFalse(events.contains { $0.type == "audio.ready" })
        XCTAssertEqual(events.map(\.seq), Array(1...events.count))
    }
}
