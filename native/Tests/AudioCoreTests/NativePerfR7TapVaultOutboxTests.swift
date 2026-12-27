import AVFoundation
import Darwin
import Foundation
import XCTest
@testable import AudioCore

final class NativePerfR7TapVaultOutboxTests: XCTestCase {
    func testSystemAudioTapRingBitExactStereoAndMonoParityAndHostTime() throws {
        let monoFmt = try XCTUnwrap(AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 48_000, channels: 1, interleaved: false))
        var delivered: [(samples: [Float], hostTime: UInt64?)] = []
        let ring = SystemAudioTapRing(
            monoFormat: monoFmt,
            channelCount: 2,
            sampleCapacity: 4_096, // small power-of-2 ring to force heavy wrap-around!
            packetCapacity: 64,
            autoStartConsumer: false,
            onBuffer: { buf, timing in
                XCTAssertEqual(timing.callbackHostTime, UInt64(delivered.count + 1))
                let n = Int(buf.frameLength)
                let ptr = buf.floatChannelData![0]
                delivered.append((Array(UnsafeBufferPointer(start: ptr, count: n)), timing.firstSampleHostTime))
            },
            onFailure: { msg in
                XCTFail("Unexpected tap ring failure: \(msg)")
            }
        )

        var expectedAll: [(samples: [Float], hostTime: UInt64?)] = []
        var totalFrames = 0
        // Push 110,000+ frames across varying chunk sizes (non-divisors of 4096 to hit every wrap offset).
        let chunkSizes: [UInt32] = [127, 256, 333, 512, 777, 1024]
        for pkt in 0..<240 {
            let n = chunkSizes[pkt % chunkSizes.count]
            let count = Int(n)
            var left = [Float](repeating: 0, count: count)
            var right = [Float](repeating: 0, count: count)
            var expected = [Float](repeating: 0, count: count)
            for i in 0..<count {
                let x = Float(totalFrames + i)
                let l = sin(x * 0.0173) * 0.75 + Float((i % 7) - 3) * 0.03125
                let r = cos(x * 0.0291) * 0.65 - Float((i % 5) - 2) * 0.0625
                left[i] = l
                right[i] = r
                expected[i] = (l + r) * 0.5
            }
            let hasHT = (pkt % 7) != 0
            let ht: UInt64 = hasHT ? (100_000_000_000 &+ UInt64(pkt) &* 10_666_667) : 0
            let ok = left.withUnsafeBufferPointer { lp in
                right.withUnsafeBufferPointer { rp in
                    ring.pushFromRT(left: lp.baseAddress!, right: rp.baseAddress!, channelCount: 2, frames: n,
                                    hasHostTime: hasHT, hostTime: ht, callbackHostTime: UInt64(pkt + 1))
                }
            }
            XCTAssertTrue(ok, "pushFromRT failed unexpectedly at pkt \(pkt)")
            expectedAll.append((expected, hasHT ? ht : nil))
            totalFrames += count
            if pkt % 4 == 3 {
                ring.drainAvailable()
            }
        }
        ring.drainAvailable()
        XCTAssertGreaterThan(totalFrames, 100_000)
        XCTAssertEqual(delivered.count, expectedAll.count)

        var maxAbsErr: Float = 0
        var hostTimeMismatch = 0
        for i in 0..<delivered.count {
            XCTAssertEqual(delivered[i].samples.count, expectedAll[i].samples.count)
            if delivered[i].hostTime != expectedAll[i].hostTime {
                hostTimeMismatch += 1
            }
            for j in 0..<delivered[i].samples.count {
                let err = abs(delivered[i].samples[j] - expectedAll[i].samples[j])
                if err > maxAbsErr { maxAbsErr = err }
            }
        }
        XCTAssertEqual(maxAbsErr, 0.0, "vDSP_vasm downmix must be bit-exact (0.00e+00), got \(maxAbsErr)")
        XCTAssertEqual(hostTimeMismatch, 0, "hostTimeErr must be 0")

        // Mono 1-channel passthrough parity check
        var monoDelivered: [Float] = []
        let monoRing = SystemAudioTapRing(
            monoFormat: monoFmt,
            channelCount: 1,
            sampleCapacity: 512,
            packetCapacity: 16,
            autoStartConsumer: false,
            onBuffer: { buf, _ in
                monoDelivered.append(contentsOf: UnsafeBufferPointer(start: buf.floatChannelData![0], count: Int(buf.frameLength)))
            },
            onFailure: { XCTFail("Unexpected mono failure: \($0)") }
        )
        let monoSrc: [Float] = (0..<700).map { Float($0) * 0.001 - 0.35 }
        monoSrc.withUnsafeBufferPointer { p in
            XCTAssertTrue(monoRing.pushFromRT(left: p.baseAddress!, right: nil, channelCount: 1, frames: 350, hasHostTime: true, hostTime: 42))
            monoRing.drainAvailable()
            XCTAssertTrue(monoRing.pushFromRT(left: p.baseAddress!.advanced(by: 350), right: nil, channelCount: 1, frames: 350, hasHostTime: true, hostTime: 84))
            monoRing.drainAvailable()
        }
        XCTAssertEqual(monoDelivered, monoSrc)
    }

    func testDelayedTapCannotAuthorizeOldOrImpossibleDeviceAudio() throws {
        var now: UInt64 = 1_000_000_000
        let relay = ConsentGatedSpeakerRelay(clock: { now })
        defer { relay.close() }
        let sid = "ls_1_0123456789ab"
        let format = try XCTUnwrap(AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1))
        let pcm = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 320))
        pcm.frameLength = 320
        pcm.floatChannelData![0].initialize(repeating: 0.125, count: 320)
        relay.arm(sessionID: sid, authorizedStartFrameSourceRate: 0, sourceSampleRate: 16_000)
        now = 1_020_000_000
        let old = relay.capturePacket(pcm, bufferStartNs: 1_000_000_000, usesDeviceClock: true)
        XCTAssertEqual(old.sessionID, sid)
        XCTAssertEqual(old.callbackNs, now)
        relay.revoke(sessionID: sid)
        now = 1_030_000_000
        relay.arm(sessionID: sid, authorizedStartFrameSourceRate: 0, sourceSampleRate: 16_000)
        now = 1_200_000_000
        relay.enqueue(old, startFrameSourceRate: 0)
        // Delayed delivery must not legitimize a missing device timestamp, a
        // pre-grant packet, a not-yet-captured suffix or an invalid callback.
        let invalid: [(UInt64?, UInt64)] = [
            (nil, 1_100_000_000), (0, 1_100_000_000), (1_000_000_000, 1_020_000_000),
            (1_110_000_000, 1_100_000_000), (1_090_000_000, 1_100_000_000),
            (1_040_000_000, 0), (1_040_000_000, now + 1),
        ]
        for (start, callback) in invalid {
            let packet = relay.capturePacket(pcm, bufferStartNs: start, usesDeviceClock: true, callbackNs: callback)
            XCTAssertNil(packet.sessionID)
            XCTAssertEqual(packet.callbackNs, callback > 0 && callback <= now ? callback : now)
            relay.enqueue(packet, startFrameSourceRate: 0)
        }
        XCTAssertEqual(relay.syncBufferedSummaryForTesting().sampleCount, 0)
        // A valid 20 ms buffer straddling reauthorization keeps the last 10 ms.
        let split = relay.capturePacket(pcm, bufferStartNs: 1_020_000_000, usesDeviceClock: true, callbackNs: 1_040_000_000)
        relay.enqueue(split, startFrameSourceRate: 0)
        let summary = relay.syncBufferedSummaryForTesting()
        XCTAssertEqual(summary.sampleCount, 160)
        XCTAssertEqual(summary.minStartFrame, 160)
    }

    func testSystemAudioTapRingZeroBufferAliasingUnder100xWrapAround() throws {
        let monoFmt = try XCTUnwrap(AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 16_000, channels: 1, interleaved: false))
        // Simulate LiveCaptureRecognition.tail retaining 10s+ of AVAudioPCMBuffer instances
        // while a tiny 2,048-sample ring wraps around >100x!
        var retainedTail: [AVAudioPCMBuffer] = []
        var expectedFirstSamples: [Float] = []
        var expectedLastSamples: [Float] = []

        let ring = SystemAudioTapRing(
            monoFormat: monoFmt,
            channelCount: 2,
            sampleCapacity: 2_048,
            packetCapacity: 32,
            autoStartConsumer: false,
            onBuffer: { buf, _ in
                retainedTail.append(buf)
            },
            onFailure: { XCTFail("Unexpected failure: \($0)") }
        )

        let frames: UInt32 = 512
        let packets = 420 // 420 * 512 = 215,040 samples -> 105x full ring overwrites, 13.4s @ 16 kHz!
        var left = [Float](repeating: 0, count: Int(frames))
        var right = [Float](repeating: 0, count: Int(frames))
        for pkt in 0..<packets {
            let baseVal = Float(pkt + 1) * 0.001
            for i in 0..<Int(frames) {
                left[i] = baseVal + Float(i) * 1e-6
                right[i] = baseVal + Float(i) * 1e-6
            }
            expectedFirstSamples.append(baseVal)
            expectedLastSamples.append(baseVal + Float(Int(frames) - 1) * 1e-6)
            left.withUnsafeBufferPointer { lp in
                right.withUnsafeBufferPointer { rp in
                    XCTAssertTrue(ring.pushFromRT(left: lp.baseAddress!, right: rp.baseAddress!, channelCount: 2, frames: frames, hasHostTime: true, hostTime: UInt64(pkt)))
                }
            }
            ring.drainAvailable()
        }

        XCTAssertEqual(retainedTail.count, packets)
        for pkt in 0..<packets {
            let buf = retainedTail[pkt]
            XCTAssertEqual(buf.frameLength, frames)
            let ptr = buf.floatChannelData![0]
            XCTAssertEqual(ptr[0], expectedFirstSamples[pkt], "Aliasing corrupted retained buffer \(pkt) start")
            XCTAssertEqual(ptr[Int(frames) - 1], expectedLastSamples[pkt], "Aliasing corrupted retained buffer \(pkt) end")
        }
    }

    func testSystemAudioTapRingOverflowDropCountersMemoryBudgetAndRapidTeardown() throws {
        let monoFmt = try XCTUnwrap(AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 48_000, channels: 1, interleaved: false))
        let defaultRing = SystemAudioTapRing(
            monoFormat: monoFmt,
            autoStartConsumer: false,
            onBuffer: { _, _ in },
            onFailure: { _ in }
        )
        XCTAssertLessThanOrEqual(defaultRing.estimatedMemoryBytes, 2 * 1024 * 1024, "Default ring RAM must stay <= 2 MB")

        // Overflow drop accounting without blocking
        var overflowErrors = 0
        let smallRing = SystemAudioTapRing(
            monoFormat: monoFmt,
            sampleCapacity: 1_024,
            packetCapacity: 4,
            autoStartConsumer: false,
            onBuffer: { _, _ in },
            onFailure: { _ in overflowErrors += 1 }
        )
        let zeros = [Float](repeating: 0.25, count: 512)
        zeros.withUnsafeBufferPointer { p in
            XCTAssertTrue(smallRing.pushFromRT(left: p.baseAddress!, right: p.baseAddress!, channelCount: 2, frames: 512, hasHostTime: false, hostTime: 0))
            XCTAssertTrue(smallRing.pushFromRT(left: p.baseAddress!, right: p.baseAddress!, channelCount: 2, frames: 512, hasHostTime: false, hostTime: 0))
            // Ring sample capacity (1024) is now full; next 3 pushes must drop cleanly without blocking.
            XCTAssertFalse(smallRing.pushFromRT(left: p.baseAddress!, right: p.baseAddress!, channelCount: 2, frames: 512, hasHostTime: false, hostTime: 0))
            XCTAssertFalse(smallRing.pushFromRT(left: p.baseAddress!, right: p.baseAddress!, channelCount: 2, frames: 256, hasHostTime: false, hostTime: 0))
        }
        XCTAssertEqual(smallRing.droppedPacketCount, 2)
        XCTAssertEqual(smallRing.droppedFrameCount, 768)
        XCTAssertEqual(smallRing.drainAvailable(), 2)
        smallRing.stopAndWait()
        XCTAssertEqual(overflowErrors, 1)

        // Rapid start/stop/cancel teardown cycles under live consumer wakeup
        for cycle in 0..<25 {
            let received = NSLock()
            var count = 0
            let liveRing = SystemAudioTapRing(
                monoFormat: monoFmt,
                sampleCapacity: 8_192,
                packetCapacity: 64,
                autoStartConsumer: true,
                onBuffer: { buf, _ in
                    received.withLock { count += Int(buf.frameLength) }
                },
                onFailure: { _ in }
            )
            zeros.withUnsafeBufferPointer { p in
                for i in 0..<12 {
                    _ = liveRing.pushFromRT(left: p.baseAddress!, right: p.baseAddress!, channelCount: 2, frames: 256, hasHostTime: true, hostTime: UInt64(cycle * 100 + i))
                }
            }
            liveRing.stopAndWait()
            XCTAssertEqual(received.withLock { count }, 12 * 256)
            // Further RT pushes after stop must cleanly return false and never deliver.
            let afterStop = zeros.withUnsafeBufferPointer { p in
                liveRing.pushFromRT(left: p.baseAddress!, right: p.baseAddress!, channelCount: 2, frames: 256, hasHostTime: false, hostTime: 0)
            }
            XCTAssertFalse(afterStop)
            let countAtStop = received.withLock { count }
            Thread.sleep(forTimeInterval: 0.002)
            XCTAssertEqual(received.withLock { count }, countAtStop, "No deliveries may fire after stopAndWait()")
        }
    }

    func testCaptureEventOutboxBatchPlannerMultiMeetingByteCapAndResponseParsing() {
        let baseURL = URL(fileURLWithPath: "/tmp/outbox-unit")
        let sample = Data(#"{"seq":1,"type":"transcript.final"}"#.utf8)
        // Multi-meeting consecutive grouping preserves FIFO across transitions (m1, m1, m2, m2, m2, m1 -> 3 batches)
        let mixed: [CaptureEventOutbox.QueuedRecord] = [
            .init(url: baseURL.appendingPathComponent("1.event.json"), meetingID: "m1", data: sample),
            .init(url: baseURL.appendingPathComponent("2.event.json"), meetingID: "m1", data: sample),
            .init(url: baseURL.appendingPathComponent("3.event.json"), meetingID: "m2", data: sample),
            .init(url: baseURL.appendingPathComponent("4.event.json"), meetingID: "m2", data: sample),
            .init(url: baseURL.appendingPathComponent("5.event.json"), meetingID: "m2", data: sample),
            .init(url: baseURL.appendingPathComponent("6.event.json"), meetingID: "m1", data: sample),
        ]
        let planned = CaptureEventOutbox.planBatches(mixed, maxEvents: 64, maxBytes: 512 * 1024)
        XCTAssertEqual(planned.map(\.meetingID), ["m1", "m2", "m1"])
        XCTAssertEqual(planned.map { $0.records.count }, [2, 3, 1])

        // Byte cap & event count cap splitting
        let bigPayload = Data(("{\"text\":\"" + String(repeating: "a", count: 600) + "\"}").utf8)
        let many = (0..<10).map {
            CaptureEventOutbox.QueuedRecord(url: baseURL.appendingPathComponent("\($0).event.json"), meetingID: "m1", data: bigPayload)
        }
        let byteSplit = CaptureEventOutbox.planBatches(many, maxEvents: 64, maxBytes: 1_500)
        XCTAssertEqual(byteSplit.map { $0.records.count }, [2, 2, 2, 2, 2])

        let countSplit = CaptureEventOutbox.planBatches(
            (0..<130).map { .init(url: baseURL.appendingPathComponent("\($0).event.json"), meetingID: "m1", data: sample) },
            maxEvents: 64,
            maxBytes: 512 * 1024
        )
        XCTAssertEqual(countSplit.map { $0.records.count }, [64, 64, 2])

        // Batch body encoding & malformed JSON rejection
        let encoded = CaptureEventOutbox.encodeBatchBody([sample, sample])
        XCTAssertEqual(encoded, Data(#"{"events":[{"seq":1,"type":"transcript.final"},{"seq":1,"type":"transcript.final"}]}"#.utf8))
        XCTAssertNil(CaptureEventOutbox.encodeBatchBody([sample, Data("not-json".utf8)]))

        // Response parsing: partial commit + FIFO failure metadata
        let partialJSON = Data(#"{"accepted_count":2,"failed_index":2,"error_status":409,"last_seq":12,"results":[{"seq":11,"canonical_segment_id":"e:s:1","current_revision":1,"acoustic_revision":1,"audio_start_ms":0,"audio_end_ms":500,"needs_acoustic_classification":true},{"seq":12,"canonical_segment_id":"e:s:2","current_revision":1,"acoustic_revision":1,"audio_start_ms":500,"audio_end_ms":1000,"needs_acoustic_classification":false}]}"#.utf8)
        let parsed = CaptureEventOutbox.parseBatchResponse(partialJSON, expectedMaxCount: 4)
        XCTAssertEqual(parsed?.acceptedCount, 2)
        XCTAssertEqual(parsed?.failedIndex, 2)
        XCTAssertEqual(parsed?.errorStatus, 409)
        XCTAssertEqual(parsed?.lastSeq, 12)
        XCTAssertEqual(parsed?.items.count, 2)
        XCTAssertEqual(parsed?.items[0].needsAcousticClassification, true)
        XCTAssertEqual(parsed?.items[1].needsAcousticClassification, false)

        // Inconsistent failed_index != accepted_count must fail closed (nil)
        let inconsistent = Data(#"{"accepted_count":2,"failed_index":3,"results":[{},{}]}"#.utf8)
        XCTAssertNil(CaptureEventOutbox.parseBatchResponse(inconsistent, expectedMaxCount: 4))
        for malformed in [
            #"{"accepted_count":1,"results":[{}]}"#,
            #"{"accepted_count":true,"results":[{"seq":1}]}"#,
            #"{"accepted_count":2,"results":[{"seq":1},{"seq":2}],"failed_index":2,"error_status":409}"#,
            #"{"accepted_count":2,"results":[{},{}]}"#,
            #"{"accepted_count":1,"results":[{"seq":1}],"failed_index":1,"error_status":200}"#,
        ] {
            XCTAssertNil(CaptureEventOutbox.parseBatchResponse(Data(malformed.utf8), expectedMaxCount: 2))
        }

        // Item-level vs envelope-level 400 classification
        XCTAssertTrue(CaptureEventOutbox.hasItemLevelBatchFailure(Data(#"{"error":"bad","failed_index":0}"#.utf8)))
        XCTAssertFalse(CaptureEventOutbox.hasItemLevelBatchFailure(Data(#"{"error":"请求必须是 JSON 对象"}"#.utf8)))
        XCTAssertFalse(CaptureEventOutbox.hasItemLevelBatchFailure(Data("not-json".utf8)))
        XCTAssertFalse(CaptureEventOutbox.hasItemLevelBatchFailure(nil))
    }

    func testImportProgressThrottleInitialIntervalTerminalAndCancelSemantics() {
        let t0 = ContinuousClock.now
        var throttle = ImportProgressThrottle(minInterval: .seconds(1), totalMS: 120_000, initialMS: 0)
        var emitted: [Int] = []

        if let initMS = throttle.emitInitialIfNeeded(now: t0) {
            emitted.append(initMS)
        }
        // Simulate 2,000 rapid Apple local results over 4.5 seconds (every 2.25ms).
        for i in 1...2_000 {
            let now = t0.advanced(by: .microseconds(Int64(i) * 2_250))
            let processedMS = min(119_500, i * 60)
            if let ms = throttle.shouldEmitIntermediate(processedMS: processedMS, now: now) {
                emitted.append(ms)
            }
        }
        if let terminalMS = throttle.emitTerminalIfNeeded(finalMS: 120_000, now: t0.advanced(by: .milliseconds(4_600))) {
            emitted.append(terminalMS)
        }

        XCTAssertEqual(emitted.first, 0, "Initial 0% progress must always be emitted")
        XCTAssertEqual(emitted.last, 120_000, "Terminal 100% progress must always be emitted")
        XCTAssertLessThanOrEqual(emitted.count, 7, "2,000 rapid updates over 4.5s must throttle to <=7 events, got \(emitted.count)")
        XCTAssertEqual(emitted, emitted.sorted(), "Emitted progress must be strictly non-decreasing")

        // Cancelled mid-stream: never calls emitTerminalIfNeeded -> last emitted stays < 100%
        var cancelThrottle = ImportProgressThrottle(minInterval: .seconds(1), totalMS: 60_000, initialMS: 0)
        var cancelEmitted: [Int] = []
        if let initMS = cancelThrottle.emitInitialIfNeeded(now: t0) { cancelEmitted.append(initMS) }
        if let mid = cancelThrottle.shouldEmitIntermediate(processedMS: 15_000, now: t0.advanced(by: .milliseconds(1_200))) {
            cancelEmitted.append(mid)
        }
        XCTAssertEqual(cancelEmitted, [0, 15_000])

        // A final speech result can arrive before the analyzer itself finishes.
        // Failure or cancellation at that point must not have published 100%.
        for processed in [60_000, 60_050] {
            let next = t0.advanced(by: .seconds(3))
            XCTAssertNil(cancelThrottle.shouldEmitIntermediate(processedMS: processed, now: next))
            XCTAssertEqual(cancelThrottle.lastEmittedMS, 15_000)
            var window = ImportProgressThrottle(totalMS: 60_000, initialMS: 30_000)
            XCTAssertNil(window.shouldEmitIntermediate(processedMS: processed, now: next))
            XCTAssertEqual(window.lastEmittedMS, 30_000)
            XCTAssertEqual(window.emitTerminalIfNeeded(now: next), 60_000)
            XCTAssertNil(window.emitTerminalIfNeeded(now: next))
        }
        XCTAssertEqual(cancelThrottle.emitTerminalIfNeeded(now: t0.advanced(by: .seconds(4))), 60_000)
        XCTAssertNil(cancelThrottle.emitTerminalIfNeeded(now: t0.advanced(by: .seconds(5))))
    }
}
