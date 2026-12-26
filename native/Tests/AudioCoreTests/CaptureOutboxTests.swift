import AVFoundation
import XCTest
@testable import AudioCore

final class CaptureOutboxTests: XCTestCase {
    func testSealWriteFailureIsReportedAndCanRetryWithoutDuplicatingGaps() async throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: directory) }
        let manifest = CaptureEventOutbox.Manifest(meetingID: "meeting", epoch: "epoch", sources: [.system])
        try manifest.write(to: directory)
        let writer = CaptureEventOutbox.Writer(directory: directory, manifest: manifest, eventLimit: 0)
        var final = AudioEvent(meetingID: "meeting", captureEpoch: "epoch", streamID: "system", seq: 1,
                               type: "transcript.final", source: .system)
        final.audioStartMS = 0; final.audioEndMS = 100; final.segmentID = "s1"; final.revision = 1; final.text = "合成"
        writer.submit(final)
        let sealURL = directory.appendingPathComponent("seal.json")
        try FileManager.default.createDirectory(at: sealURL, withIntermediateDirectories: false)
        writer.seal()
        do {
            try await writer.flush()
            XCTFail("Failed seal write was reported as successful")
        } catch { }
        XCTAssertEqual(try CaptureEventOutbox.pending(in: directory).count, 1)
        try FileManager.default.removeItem(at: sealURL)
        writer.seal()
        try await writer.flush()
        XCTAssertTrue(try CaptureEventOutbox.Seal.read(from: directory).saved)
        XCTAssertEqual(try CaptureEventOutbox.pending(in: directory).count, 1)
    }

    func testBlockedDeliveryKeepsBothRecordingsAndSealsExplicitGaps() async throws {
        let parent = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: parent) }
        let outbox = parent.appendingPathComponent("events")
        let manifest = CaptureEventOutbox.Manifest(meetingID: "meeting", epoch: "epoch", sources: [.system, .microphone])
        try manifest.write(to: outbox)
        let writer = CaptureEventOutbox.Writer(directory: outbox, manifest: manifest, eventLimit: 2)
        let format = try XCTUnwrap(AVAudioFormat(standardFormatWithSampleRate: 16000, channels: 1))
        let buffer = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 1600))
        buffer.frameLength = 1600
        buffer.floatChannelData?[0].initialize(repeating: 0.1, count: 1600)
        for source in manifest.sources {
            let recorder = try CaptureRecording(directory: parent, epoch: manifest.epoch, source: source)
            for sequence in 1...30 {
                try recorder.append(buffer)
                var final = AudioEvent(meetingID: manifest.meetingID, captureEpoch: manifest.epoch,
                                       streamID: source.rawValue, seq: sequence, type: "transcript.final", source: source)
                final.segmentID = "s\(sequence)"; final.revision = 1; final.text = "合成测试"
                final.audioStartMS = (sequence - 1) * 100; final.audioEndMS = sequence * 100
                writer.submit(final)
            }
            recorder.close()
            let audio = try AVAudioFile(forReading: recorder.url)
            XCTAssertEqual(audio.length, 48000)
            let decoded = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: audio.processingFormat, frameCapacity: 48000))
            try readMonoTestRecording(audio, into: decoded)
            XCTAssertEqual(decoded.frameLength, 48000)
            var saved = AudioEvent(meetingID: manifest.meetingID, captureEpoch: manifest.epoch,
                                   streamID: source.rawValue, seq: 31, type: "audio.recording", source: source)
            saved.state = "saved"; saved.framesReceived = recorder.frames; saved.audioEndMS = 3000
            writer.submit(saved)
        }
        writer.seal()
        try await writer.flush()
        let records = try CaptureEventOutbox.pending(in: outbox)
        let events = try records.map { try JSONDecoder().decode(AudioEvent.self, from: Data(contentsOf: $0)) }
        XCTAssertEqual(events.filter { $0.type == "transcript.final" }.count, 2)
        XCTAssertEqual(events.filter { $0.type == "audio.recording" }.count, 2)
        let gaps = events.filter { $0.type == "asr.gap" }
        XCTAssertEqual(Set(gaps.map(\.source)), Set(manifest.sources))
        XCTAssertTrue(gaps.allSatisfy { ($0.audioStartMS ?? 3000) < 3000 && $0.audioEndMS == 3000 })
        let seal = try CaptureEventOutbox.Seal.read(from: outbox)
        XCTAssertTrue(seal.saved); XCTAssertTrue(seal.hadAudio)
        try FileManager.default.removeItem(at: records[0])
        XCTAssertEqual(try CaptureEventOutbox.pending(in: outbox), Array(records.dropFirst()))
        XCTAssertEqual(try CaptureEventOutbox.pendingCount(in: outbox), records.count - 1)
    }

    func testPendingCountHonorsPreexistingLegacyFilesAndIgnoresInterruptedTmp() async throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: directory) }
        let manifest = CaptureEventOutbox.Manifest(meetingID: "meeting", epoch: "epoch", sources: [.system])
        try manifest.write(to: directory)

        // Pre-populate one N-1 legacy .event.json file and one simulated crash-left .tmp file.
        var legacy = AudioEvent(meetingID: "meeting", captureEpoch: "epoch", streamID: "system", seq: 1,
                                type: "transcript.final", source: .system)
        legacy.segmentID = "legacy-1"; legacy.revision = 1; legacy.text = "旧版本落盘事件"
        legacy.audioStartMS = 0; legacy.audioEndMS = 100
        try JSONEncoder().encode(legacy).write(to: directory.appendingPathComponent("000000000000.event.json"))
        try Data("{\"truncated".utf8).write(to: directory.appendingPathComponent(".000000000001.event.json.tmp"))

        XCTAssertEqual(try CaptureEventOutbox.pendingCount(in: directory), 1)
        XCTAssertEqual(try CaptureEventOutbox.pending(in: directory).map(\.lastPathComponent), ["000000000000.event.json"])

        // Writer with eventLimit=2 should accept only 1 more final before coalescing into an asr.gap.
        let writer = CaptureEventOutbox.Writer(directory: directory, manifest: manifest, eventLimit: 2)
        for seq in 2...4 {
            var ev = AudioEvent(meetingID: "meeting", captureEpoch: "epoch", streamID: "system", seq: seq,
                                type: "transcript.final", source: .system)
            ev.segmentID = "new-\(seq)"; ev.revision = 1; ev.text = "新事件 \(seq)"
            ev.audioStartMS = (seq - 1) * 100; ev.audioEndMS = seq * 100
            writer.submit(ev)
        }
        writer.seal()
        try await writer.flush()

        let pending = try CaptureEventOutbox.pending(in: directory)
        XCTAssertEqual(try CaptureEventOutbox.pendingCount(in: directory), pending.count)
        let decoded = try pending.map { try JSONDecoder().decode(AudioEvent.self, from: Data(contentsOf: $0)) }
        XCTAssertEqual(decoded.filter { $0.type == "transcript.final" }.count, 2)
        XCTAssertEqual(decoded.filter { $0.type == "asr.gap" }.count, 1)
        XCTAssertTrue(try CaptureEventOutbox.Seal.read(from: directory).saved)
    }

    func testBacklogReconnectResumesImmediatelyAfterExternalDrain() async throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: directory) }
        let manifest = CaptureEventOutbox.Manifest(meetingID: "meeting", epoch: "epoch", sources: [.system])
        try manifest.write(to: directory)

        let writer = CaptureEventOutbox.Writer(directory: directory, manifest: manifest, eventLimit: 3, queueLimit: 32)
        for seq in 1...5 {
            var ev = AudioEvent(meetingID: "meeting", captureEpoch: "epoch", streamID: "system", seq: seq,
                                type: "transcript.final", source: .system)
            ev.segmentID = "s\(seq)"; ev.revision = 1; ev.text = "断网积压 \(seq)"
            ev.audioStartMS = (seq - 1) * 100; ev.audioEndMS = seq * 100
            writer.submit(ev)
        }
        try await writer.flush()
        let firstBatch = try CaptureEventOutbox.pending(in: directory)
        XCTAssertEqual(firstBatch.count, 3)

        // Simulate DesktopHost reconnecting and draining 2 acknowledged events externally.
        try FileManager.default.removeItem(at: firstBatch[0])
        try FileManager.default.removeItem(at: firstBatch[1])
        XCTAssertEqual(try CaptureEventOutbox.pendingCount(in: directory), 1)

        // Submitting immediately must observe the drained space without waiting on any stale cache.
        var resumed = AudioEvent(meetingID: "meeting", captureEpoch: "epoch", streamID: "system", seq: 6,
                                 type: "transcript.final", source: .system)
        resumed.segmentID = "s6"; resumed.revision = 1; resumed.text = "重连恢复"
        resumed.audioStartMS = 500; resumed.audioEndMS = 600
        writer.submit(resumed)
        try await writer.flush()

        let afterResume = try CaptureEventOutbox.pending(in: directory)
        XCTAssertEqual(afterResume.count, 2)
        let lastEvent = try JSONDecoder().decode(AudioEvent.self, from: Data(contentsOf: XCTUnwrap(afterResume.last)))
        XCTAssertEqual(lastEvent.segmentID, "s6")
    }
}
