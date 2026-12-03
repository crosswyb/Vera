import AVFoundation
import XCTest
@testable import AudioCore

final class RelistenWindowTests: XCTestCase {
    func testDecoderReadsOnlyTheRequestedTimeInterval() async throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let format = try XCTUnwrap(AVAudioFormat(standardFormatWithSampleRate: 48000, channels: 1))
        let buffer = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 48000))
        buffer.frameLength = 48000
        for frame in 0..<48000 {
            buffer.floatChannelData![0][frame] = (12000..<24000).contains(frame) ? 0.5 : 0
        }
        let recorder = try CaptureRecording(directory: directory, epoch: "window", source: .system)
        try recorder.append(buffer)
        recorder.close()
        let range = CMTimeRange(start: CMTime(value: 1, timescale: 4), duration: CMTime(value: 1, timescale: 4))
        let decoder = try await FileAudioDecoder.open(AVURLAsset(url: recorder.url), range: range)
        defer { decoder.cancel() }
        var frames = 0
        while let samples = try decoder.nextBuffer() {
            let count = Int(samples.frameLength)
            let values = try XCTUnwrap(samples.floatChannelData)
            XCTAssertTrue((0..<count).allSatisfy { abs(values[0][$0] - 0.5) < 0.0001 })
            frames += count
        }
        XCTAssertEqual(frames, 12000)
    }
}
