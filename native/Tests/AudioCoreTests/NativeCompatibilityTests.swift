import Foundation
import XCTest
@testable import AudioCore

final class NativeCompatibilityTests: XCTestCase {
    func testAudioEventMatchesFoundationAcrossGregorianCutover() {
        let reference = ISO8601DateFormatter()
        let cutover = -12_219_292_800.0
        let timestamps = [
            -62_167_219_200.0, -62_135_596_800.0, -14_831_769_600.0,
            cutover - 1, cutover - 0.001, cutover - 0.0004, cutover, cutover + 1,
            253_402_300_799.0, 253_402_300_800.0
        ]
        for timestamp in timestamps {
            let date = Date(timeIntervalSince1970: timestamp)
            let event = AudioEvent(meetingID: "synthetic", captureEpoch: "epoch", streamID: "track",
                                   seq: 1, type: "audio.status", source: .system, now: date)
            XCTAssertEqual(event.occurredAt, reference.string(from: date), "Timestamp \(timestamp)")
        }
    }
}
