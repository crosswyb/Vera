import Accelerate
import CoreML
import Darwin
import Foundation
import XCTest
@testable import AudioCore

final class NativePerfR3SpeakerCoordinatorTests: XCTestCase {
    // Independent naive Double-precision Kaldi FBank reference matching FBank.mlmodelc/model.mil op-for-op.
    private static func naiveKaldiFBankReference(samples16k: [Float], checkFrames: [Int]) -> [[Float]] {
        var tiled = [Float](repeating: 0, count: 160_000)
        let slice: ArraySlice<Float>
        if samples16k.count > 160_000 {
            let lo = (samples16k.count - 160_000) / 2
            slice = samples16k[lo..<(lo + 160_000)]
        } else {
            slice = samples16k[...]
        }
        let len = slice.count
        for i in 0..<160_000 {
            tiled[i] = slice[slice.startIndex + (i % len)] * 32_768.0
        }
        let win: [Double] = (0..<400).map { 0.54 - 0.46 * cos(2.0 * Double.pi * Double($0) / 399.0) }
        func hzToMel(_ f: Double) -> Double { 1127.0 * log(1.0 + f / 700.0) }
        let melLow = hzToMel(20.0)
        let melHigh = hzToMel(8000.0)
        let melDelta = (melHigh - melLow) / 81.0
        var fb = [[Double]](repeating: [Double](repeating: 0, count: 257), count: 80)
        for b in 0..<80 {
            let l = melLow + Double(b) * melDelta
            let c = melLow + Double(b + 1) * melDelta
            let r = melLow + Double(b + 2) * melDelta
            for k in 0..<257 {
                let fm = hzToMel(Double(k) * 16000.0 / 512.0)
                fb[b][k] = max(0.0, min((fm - l) / (c - l), (r - fm) / (r - c)))
            }
        }
        var out: [[Float]] = []
        for t in checkFrames {
            let base = t * 160
            var frame = [Double](repeating: 0, count: 400)
            var mean = 0.0
            for n in 0..<400 {
                let v = Double(tiled[base + n])
                frame[n] = v
                mean += v
            }
            mean /= 400.0
            for n in 0..<400 { frame[n] -= mean }
            var pre = [Double](repeating: 0, count: 400)
            pre[0] = (frame[0] - 0.97 * frame[0]) * win[0]
            for n in 1..<400 {
                pre[n] = (frame[n] - 0.97 * frame[n - 1]) * win[n]
            }
            var power = [Double](repeating: 0, count: 257)
            for k in 0..<257 {
                var re = 0.0
                var im = 0.0
                let w0 = -2.0 * Double.pi * Double(k) / 512.0
                for n in 0..<400 {
                    let angle = w0 * Double(n)
                    re += pre[n] * cos(angle)
                    im += pre[n] * sin(angle)
                }
                power[k] = re * re + im * im
            }
            var logMels = [Float](repeating: 0, count: 80)
            for b in 0..<80 {
                var sum = 0.0
                for k in 0..<257 { sum += fb[b][k] * power[k] }
                logMels[b] = Float(log(max(sum + 1e-6, 1e-6)))
            }
            out.append(logMels)
        }
        return out
    }

    func testAnalyticalFBankAccuracyShortLongFarFieldAndParallelDeterminism() {
        let fbank = AnalyticalFBank.shared
        var scratch = AnalyticalFBank.Scratch()

        // Multi-tone speech-like synthetic signals across 3 durations + far-field -46 dBFS + near-silence
        func synth(_ count: Int, amp: Float) -> [Float] {
            (0..<count).map { i in
                let t = Double(i) / 16_000.0
                let env = 0.5 + 0.5 * sin(2.0 * Double.pi * 2.3 * t)
                let sig = 0.45 * sin(2.0 * Double.pi * 185.0 * t)
                    + 0.30 * sin(2.0 * Double.pi * 620.0 * t)
                    + 0.25 * sin(2.0 * Double.pi * 1950.0 * t)
                return Float(env * sig) * amp
            }
        }

        let cases: [(String, [Float])] = [
            ("short_2.5s_tiled", synth(40_000, amp: 0.15)),
            ("exact_10s", synth(160_000, amp: 0.20)),
            ("long_14s_cropped", synth(224_000, amp: 0.18)),
            ("far_field_minus46dbfs", synth(64_000, amp: 0.005)),
            ("near_silence", [Float](repeating: 0.0, count: 32_000)),
        ]

        // Verify analytical FBank produces exact CMVN (zero per-bin mean), finite values, and exact parity
        // with independent naive Kaldi DFT reference (checking frame-to-frame differences invariant to CMVN mean).
        for (name, audio) in cases {
            let feats = fbank.computeFeatures(samples16k: audio[...], scratch: &scratch)
            XCTAssertEqual(feats.count, AnalyticalFBank.featureCount, "\(name) feature count")
            XCTAssertTrue(feats.allSatisfy(\.isFinite), "\(name) non-finite feature")
            for bin in 0..<80 {
                var mean: Float = 0
                feats.withUnsafeBufferPointer { buf in
                    vDSP_meanv(buf.baseAddress!.advanced(by: bin * 998), 1, &mean, 998)
                }
                XCTAssertLessThan(abs(mean), 1e-4, "\(name) bin \(bin) CMVN mean drift \(mean)")
            }
            if name != "near_silence" {
                let sampleFrames = [0, 17, 250, 777, 997]
                let refRaw = Self.naiveKaldiFBankReference(samples16k: audio, checkFrames: sampleFrames)
                // Compare (frame[t] - frame[0]) per bin, which cancels the constant per-bin CMVN mean!
                var maxDiff: Float = 0
                for idx in 1..<sampleFrames.count {
                    let t = sampleFrames[idx]
                    for b in 0..<80 {
                        let gotDelta = feats[b * 998 + t] - feats[b * 998 + sampleFrames[0]]
                        let refDelta = refRaw[idx][b] - refRaw[0][b]
                        maxDiff = max(maxDiff, abs(gotDelta - refDelta))
                    }
                }
                XCTAssertLessThan(maxDiff, 2e-3, "\(name) max delta vs naive Kaldi DFT too large: \(maxDiff)")
            }
        }

        // Verify parallel batch produces bit-exact output matching serial execution.
        let batchAudio = cases.map(\.1)
        let batchSlices = batchAudio.map { $0[...] }
        let serial = batchSlices.map { fbank.computeFeatures(samples16k: $0, scratch: &scratch) }
        let parallel = fbank.computeFeaturesBatchParallel(batchSlices)
        XCTAssertEqual(parallel.count, serial.count)
        for i in serial.indices {
            XCTAssertEqual(parallel[i], serial[i], "Parallel FBank mismatch at case \(i)")
        }

        // Verify direct write into [1, 1, 80, 998] MLMultiArray matches flat array bit-for-bit.
        if let arr = try? MLMultiArray(shape: [1, 1, 80, 998], dataType: .float32) {
            fbank.computeFeatures(samples16k: batchSlices[0], scratch: &scratch, into: arr)
            let ptr = arr.dataPointer.assumingMemoryBound(to: Float.self)
            for i in 0..<AnalyticalFBank.featureCount {
                if ptr[i] != serial[0][i] {
                    XCTFail("MLMultiArray write mismatch at \(i): \(ptr[i]) vs \(serial[0][i])")
                    break
                }
            }
        }
    }

    func testSpeakerGroupMedoidParityOutliersBimodalAnd6000SegmentScale() throws {
        func vec(_ pairs: [(Int, Float)], dim: Int = 256) -> [Float] {
            var v = [Float](repeating: 0, count: dim)
            for (i, w) in pairs { v[i] = w }
            return v
        }

        // 1..3 vectors: normalized average
        let a = vec([(0, 1.0)])
        let b = vec([(0, 0.8), (1, 0.6)])
        let q2 = try XCTUnwrap(SpeakerGroupMedoid.computeNormalizedQuery(from: [a, b]))
        XCTAssertEqual(q2.count, 256)
        var normSq: Float = 0
        vDSP_svesq(q2, 1, &normSq, 256)
        XCTAssertEqual(Double(normSq), 1.0, accuracy: 1e-5)

        // 1-of-5 outlier trimmed cleanly -> points strongly along dim 0
        let outlier = vec([(0, -1.0)])
        let qTrim = try XCTUnwrap(SpeakerGroupMedoid.computeNormalizedQuery(from: [a, a, a, a, outlier]))
        XCTAssertGreaterThan(qTrim[0], 0.9999)

        // 2-of-4 bimodal (< 75% inliers) -> abstains (nil)
        let ortho = vec([(1, 1.0)])
        XCTAssertNil(SpeakerGroupMedoid.computeNormalizedQuery(from: [a, a, ortho, ortho]))

        // Invalid / non-finite / wrong-dim inputs fail closed
        XCTAssertNil(SpeakerGroupMedoid.computeNormalizedQuery(from: []))
        XCTAssertNil(SpeakerGroupMedoid.computeNormalizedQuery(from: [[1, 0, 0]]))
        XCTAssertNil(SpeakerGroupMedoid.computeNormalizedQuery(from: [vec([(0, .nan)])]))

        // Harsh condition #1: 6,000-segment long meeting (5 speakers x 1,200 segs, 5% noise outliers)
        var byGroup: [String: [[Float]]] = [:]
        for spk in 0..<5 {
            var list: [[Float]] = []
            list.reserveCapacity(1_200)
            let base = spk * 16
            for i in 0..<1_200 {
                if i % 20 == 19 {
                    // 5% outlier turn (still >= 95% inliers >= 75%)
                    list.append(vec([(200 + (i % 40), 1.0)]))
                } else {
                    let j = Float((i % 7) - 3) * 0.04
                    list.append(vec([(base, 1.0), (base + 1, 0.2 + j), (base + 2, 0.1 - j)]))
                }
            }
            byGroup["g\(spk + 1)"] = list
        }

        let t0 = ContinuousClock.now
        let groupQueries = SpeakerGroupMedoid.computeGroupQueries(embeddingsByGroup: byGroup)
        let medoidElapsed = t0.duration(to: .now)
        XCTAssertEqual(groupQueries.count, 5)
        for spk in 0..<5 {
            let q = try XCTUnwrap(groupQueries["g\(spk + 1)"])
            XCTAssertGreaterThan(q[spk * 16], 0.95)
        }
        XCTAssertLessThan(medoidElapsed, .seconds(2), "6,000-segment medoid reduction unexpectedly slow: \(medoidElapsed)")

        // Measure embedding-only IPC payload compression ratio (6,000 vectors vs 5 group_queries)
        let fullBytes = try JSONEncoder().encode(byGroup).count
        let compactBytes = try JSONEncoder().encode(groupQueries).count
        let ratio = Double(fullBytes) / Double(max(1, compactBytes))
        XCTAssertGreaterThan(ratio, 500.0, "Expected >500x embedding payload reduction for 6,000 segs / 5 groups, got \(ratio)x")
    }

    func testPipeLineBatchReaderBurst2000LinesOrderOversizedAndBackpressure() async throws {
        // 1. 2,000-line burst: exact order preserved, batched into far fewer MainActor round-trips than 2,000.
        let pipe = Pipe()
        let reader = PipeLineBatchReader(pipe.fileHandleForReading, limit: 4_096, chunkSize: 4_096)

        final class Collector: @unchecked Sendable {
            let lock = NSLock()
            var received: [String] = []
            var batchCount = 0
            var maxBatchSize = 0
        }
        let collector = Collector()

        let expected: [String] = (0..<2_000).map { i in
            "{\"seq\":\(i),\"type\":\"transcript.interim\",\"text\":\"synthetic-turn-\(i)\"}"
        }

        await withCheckedContinuation { (done: CheckedContinuation<Void, Never>) in
            reader.startBatch(batch: { lines in
                let sem = DispatchSemaphore(value: 0)
                Task { @MainActor in
                    collector.lock.withLock {
                        collector.batchCount += 1
                        collector.maxBatchSize = max(collector.maxBatchSize, lines.count)
                        for data in lines {
                            collector.received.append(String(decoding: data, as: UTF8.self))
                        }
                    }
                    sem.signal()
                }
                sem.wait()
            }, ended: {
                done.resume()
            })

            DispatchQueue.global(qos: .userInitiated).async {
                let blob = Data((expected.joined(separator: "\n") + "\n").utf8)
                try? pipe.fileHandleForWriting.write(contentsOf: blob)
                try? pipe.fileHandleForWriting.close()
            }
        }

        XCTAssertEqual(collector.received, expected, "Batched pipe lines lost order or content")
        XCTAssertLessThan(collector.batchCount, 200, "Expected chunk batching (<200 batches for 2,000 lines), got \(collector.batchCount)")
        XCTAssertGreaterThan(collector.maxBatchSize, 10, "Expected multi-line batches per 4KB read")

        // 2. Oversized line in same 4KB chunk must still flush preceding valid lines before stopping.
        let overPipe = Pipe()
        let overReader = PipeLineBatchReader(overPipe.fileHandleForReading, limit: 32, chunkSize: 4_096)
        let overCollector = Collector()
        await withCheckedContinuation { (done: CheckedContinuation<Void, Never>) in
            overReader.startBatch(batch: { lines in
                overCollector.lock.withLock {
                    for d in lines { overCollector.received.append(String(decoding: d, as: UTF8.self)) }
                }
            }, ended: {
                done.resume()
            })
            DispatchQueue.global(qos: .userInitiated).async {
                let payload = "ok-1\nok-2\n" + String(repeating: "X", count: 40) + "\nafter-overflow\n"
                try? overPipe.fileHandleForWriting.write(contentsOf: Data(payload.utf8))
                try? overPipe.fileHandleForWriting.close()
            }
        }
        XCTAssertEqual(overCollector.received, ["ok-1", "ok-2"], "Valid lines preceding oversized line must be delivered exactly once")
    }
}
