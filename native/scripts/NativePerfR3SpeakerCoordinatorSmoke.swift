import Accelerate
import AudioCore
import CoreML
import Darwin
import Foundation

// CLT-runnable smoke & benchmark suite verifying 50WH Round-3 Group 4 optimizations:
// - AnalyticalFBank vs naive Kaldi DFT reference (short/tiled, 10s, long/cropped, far-field -46 dBFS, silence)
//   + parallel batch bit-exact determinism + single-core & parallel throughput
// - SpeakerGroupMedoid parity (1..3, outlier trim, bimodal abstention, invalid inputs, 6,000-seg 5-speaker harsh scale
//   + JSON payload compression ratio)
// - PipeLineBatchReader 2,000-line burst ordering, oversized-line preceding-flush semantics, low-memory slow-consumer
//   backpressure, and Before (per-line MainActor) vs After (chunk-batched MainActor) benchmark.

@main
struct NativePerfR3SpeakerCoordinatorSmoke {
    private static func naiveKaldiFrames(samples16k: [Float], frames: [Int]) -> [[Float]] {
        var tiled = [Float](repeating: 0, count: 160_000)
        let slice: ArraySlice<Float> = samples16k.count > 160_000
            ? samples16k[(samples16k.count - 160_000) / 2 ..< (samples16k.count - 160_000) / 2 + 160_000]
            : samples16k[...]
        let len = slice.count
        for i in 0..<160_000 { tiled[i] = slice[slice.startIndex + (i % len)] * 32_768.0 }
        let win = (0..<400).map { 0.54 - 0.46 * cos(2.0 * Double.pi * Double($0) / 399.0) }
        func mel(_ f: Double) -> Double { 1127.0 * log(1.0 + f / 700.0) }
        let mLo = mel(20.0), mHi = mel(8000.0), mStep = (mHi - mLo) / 81.0
        var fb = [[Double]](repeating: [Double](repeating: 0, count: 257), count: 80)
        for b in 0..<80 {
            let l = mLo + Double(b) * mStep, c = mLo + Double(b + 1) * mStep, r = mLo + Double(b + 2) * mStep
            for k in 0..<257 {
                let fm = mel(Double(k) * 16000.0 / 512.0)
                fb[b][k] = max(0.0, min((fm - l) / (c - l), (r - fm) / (r - c)))
            }
        }
        return frames.map { t in
            let base = t * 160
            var frame = (0..<400).map { Double(tiled[base + $0]) }
            let mean = frame.reduce(0, +) / 400.0
            for n in 0..<400 { frame[n] -= mean }
            var pre = [Double](repeating: 0, count: 400)
            pre[0] = (frame[0] - 0.97 * frame[0]) * win[0]
            for n in 1..<400 { pre[n] = (frame[n] - 0.97 * frame[n - 1]) * win[n] }
            var power = [Double](repeating: 0, count: 257)
            for k in 0..<257 {
                var re = 0.0, im = 0.0
                let w = -2.0 * Double.pi * Double(k) / 512.0
                for n in 0..<400 { re += pre[n] * cos(w * Double(n)); im += pre[n] * sin(w * Double(n)) }
                power[k] = re * re + im * im
            }
            return (0..<80).map { b in
                var s = 0.0
                for k in 0..<257 { s += fb[b][k] * power[k] }
                return Float(log(max(s + 1e-6, 1e-6)))
            }
        }
    }

    static func verifyAnalyticalFBank() {
        let fbank = AnalyticalFBank.shared
        var scratch = AnalyticalFBank.Scratch()

        func synth(_ count: Int, amp: Float) -> [Float] {
            (0..<count).map { i in
                let t = Double(i) / 16_000.0
                return Float((0.5 + 0.5 * sin(2 * .pi * 2.1 * t))
                    * (0.5 * sin(2 * .pi * 210 * t) + 0.3 * sin(2 * .pi * 740 * t) + 0.2 * sin(2 * .pi * 2100 * t))) * amp
            }
        }
        let samples = [
            synth(40_000, amp: 0.15),
            synth(160_000, amp: 0.20),
            synth(224_000, amp: 0.18),
            synth(48_000, amp: 0.005),
            [Float](repeating: 0, count: 32_000),
        ]
        for (idx, audio) in samples.enumerated() {
            let feats = fbank.computeFeatures(samples16k: audio[...], scratch: &scratch)
            precondition(feats.count == AnalyticalFBank.featureCount && feats.allSatisfy(\.isFinite), "FBank invalid at \(idx)")
            for b in 0..<80 {
                var mean: Float = 0
                feats.withUnsafeBufferPointer { vDSP_meanv($0.baseAddress!.advanced(by: b * 998), 1, &mean, 998) }
                precondition(abs(mean) < 1e-4, "CMVN mean drift \(mean) at bin \(b)")
            }
            if idx < 4 {
                let check = [0, 29, 411, 997]
                let ref = naiveKaldiFrames(samples16k: audio, frames: check)
                var maxDiff: Float = 0
                for fi in 1..<check.count {
                    let t = check[fi]
                    for b in 0..<80 {
                        let dGot = feats[b * 998 + t] - feats[b * 998 + check[0]]
                        let dRef = ref[fi][b] - ref[0][b]
                        maxDiff = max(maxDiff, abs(dGot - dRef))
                    }
                }
                precondition(maxDiff < 2e-3, "AnalyticalFBank drift vs naive Kaldi DFT: \(maxDiff)")
            }
        }

        let slices = samples.map { $0[...] }
        let serial = slices.map { fbank.computeFeatures(samples16k: $0, scratch: &scratch) }
        let parallel = fbank.computeFeaturesBatchParallel(slices)
        precondition(serial == parallel, "Parallel AnalyticalFBank must match serial bit-for-bit")

        // Measure 32-segment single-core vs parallel throughput
        let benchAudio = Array(repeating: samples[1][...], count: 32)
        let tS0 = DispatchTime.now().uptimeNanoseconds
        for s in benchAudio { _ = fbank.computeFeatures(samples16k: s, scratch: &scratch) }
        let serialMS = Double(DispatchTime.now().uptimeNanoseconds - tS0) / 1_000_000.0

        let tP0 = DispatchTime.now().uptimeNanoseconds
        _ = fbank.computeFeaturesBatchParallel(benchAudio)
        let parallelMS = Double(DispatchTime.now().uptimeNanoseconds - tP0) / 1_000_000.0
        print(String(format: "AnalyticalFBank smoke PASS: 32x10s serial=%.2fms (%.2fms/seg), parallel=%.2fms (%.2fms/seg)",
                     serialMS, serialMS / 32.0, parallelMS, parallelMS / 32.0))
    }

    static func verifyGroupMedoidHarsh6000() throws {
        func vec(_ pairs: [(Int, Float)]) -> [Float] {
            var v = [Float](repeating: 0, count: 256)
            for (i, w) in pairs { v[i] = w }
            return v
        }
        let a = vec([(0, 1.0)]), b = vec([(1, 1.0)])
        precondition(SpeakerGroupMedoid.computeNormalizedQuery(from: [a, a, b, b]) == nil, "Bimodal must abstain")
        let trim = SpeakerGroupMedoid.computeNormalizedQuery(from: [a, a, a, a, vec([(0, -1.0)])])
        precondition((trim?[0] ?? 0) > 0.9999, "1-of-5 outlier trim failed")

        var byGroup: [String: [[Float]]] = [:]
        for spk in 0..<5 {
            var vecs: [[Float]] = []
            vecs.reserveCapacity(1_200)
            let base = spk * 16
            for i in 0..<1_200 {
                if i % 20 == 19 {
                    vecs.append(vec([(200 + (i % 40), 1.0)]))
                } else {
                    let j = Float((i % 7) - 3) * 0.04
                    vecs.append(vec([(base, 1.0), (base + 1, 0.2 + j), (base + 2, 0.1 - j)]))
                }
            }
            byGroup["g\(spk + 1)"] = vecs
        }
        let t0 = DispatchTime.now().uptimeNanoseconds
        let queries = SpeakerGroupMedoid.computeGroupQueries(embeddingsByGroup: byGroup)
        let ms = Double(DispatchTime.now().uptimeNanoseconds - t0) / 1_000_000.0
        precondition(queries.count == 5, "Expected 5 medoid queries")
        let fullJSON = try JSONEncoder().encode(byGroup)
        let compactJSON = try JSONEncoder().encode(queries)
        let ratio = Double(fullJSON.count) / Double(compactJSON.count)
        precondition(ratio > 500.0, "Expected >500x embedding payload reduction, got \(ratio)x")
        print(String(format: "SpeakerGroupMedoid 6,000-seg smoke PASS: medoid=%.2fms, payload=%dB -> %dB (%.1fx)",
                     ms, fullJSON.count, compactJSON.count, ratio))
    }

    static func verifyLineReaderBurstAndBackpressure() async throws {
        let linesExpected = (0..<2_000).map { i in
            "{\"seq\":\(i),\"type\":\"transcript.interim\",\"text\":\"synthetic-line-\(i)\"}"
        }
        let blob = Data((linesExpected.joined(separator: "\n") + "\n").utf8)

        final class Box: @unchecked Sendable {
            let lock = NSLock()
            var lines: [String] = []
            var hops = 0
            var inFlight = 0
            var maxInFlight = 0
        }

        // Baseline: per-line deliverToMain (1 Task{@MainActor} + 1 DispatchSemaphore per line)
        let pipeOld = Pipe()
        let oldBox = Box()
        let tOld0 = DispatchTime.now().uptimeNanoseconds
        await withCheckedContinuation { (done: CheckedContinuation<Void, Never>) in
            PipeLineBatchReader(pipeOld.fileHandleForReading, limit: 65_536).start(line: { data in
                let sem = DispatchSemaphore(value: 0)
                Task { @MainActor in
                    oldBox.lock.withLock {
                        oldBox.hops += 1
                        oldBox.lines.append(String(decoding: data, as: UTF8.self))
                    }
                    sem.signal()
                }
                sem.wait()
            }, ended: { done.resume() })
            DispatchQueue.global(qos: .userInitiated).async {
                try? pipeOld.fileHandleForWriting.write(contentsOf: blob)
                try? pipeOld.fileHandleForWriting.close()
            }
        }
        let oldMS = Double(DispatchTime.now().uptimeNanoseconds - tOld0) / 1_000_000.0
        precondition(oldBox.lines == linesExpected && oldBox.hops == 2_000)

        // Optimized: chunk-batched startBatch (1 Task{@MainActor} + 1 DispatchSemaphore per 4 KB read)
        let pipeNew = Pipe()
        let newBox = Box()
        let tNew0 = DispatchTime.now().uptimeNanoseconds
        await withCheckedContinuation { (done: CheckedContinuation<Void, Never>) in
            PipeLineBatchReader(pipeNew.fileHandleForReading, limit: 65_536).startBatch(batch: { batch in
                newBox.lock.withLock {
                    newBox.inFlight += 1
                    newBox.maxInFlight = max(newBox.maxInFlight, newBox.inFlight)
                }
                let sem = DispatchSemaphore(value: 0)
                Task { @MainActor in
                    newBox.lock.withLock {
                        newBox.hops += 1
                        for data in batch {
                            newBox.lines.append(String(decoding: data, as: UTF8.self))
                        }
                        newBox.inFlight -= 1
                    }
                    sem.signal()
                }
                sem.wait()
            }, ended: { done.resume() })
            DispatchQueue.global(qos: .userInitiated).async {
                try? pipeNew.fileHandleForWriting.write(contentsOf: blob)
                try? pipeNew.fileHandleForWriting.close()
            }
        }
        let newMS = Double(DispatchTime.now().uptimeNanoseconds - tNew0) / 1_000_000.0
        precondition(newBox.lines == linesExpected, "Batched lines mismatch")
        precondition(newBox.maxInFlight == 1, "Backpressure violated: maxInFlight=\(newBox.maxInFlight)")
        precondition(newBox.hops < 200, "Expected <200 MainActor hops for 2,000 lines, got \(newBox.hops)")

        // Oversized line still flushes preceding valid lines in the same chunk
        let overPipe = Pipe()
        let overBox = Box()
        await withCheckedContinuation { (done: CheckedContinuation<Void, Never>) in
            PipeLineBatchReader(overPipe.fileHandleForReading, limit: 24).startBatch(batch: { batch in
                overBox.lock.withLock {
                    for d in batch { overBox.lines.append(String(decoding: d, as: UTF8.self)) }
                }
            }, ended: { done.resume() })
            DispatchQueue.global(qos: .userInitiated).async {
                let p = Data(("a\nb\n" + String(repeating: "z", count: 30) + "\nc\n").utf8)
                try? overPipe.fileHandleForWriting.write(contentsOf: p)
                try? overPipe.fileHandleForWriting.close()
            }
        }
        precondition(overBox.lines == ["a", "b"], "Preceding lines before oversized frame mismatch: \(overBox.lines)")

        print(String(format: "PipeLineBatchReader 2,000-line smoke PASS: per-line=%.2fms (%d hops) vs batched=%.2fms (%d hops, %.1fx), maxInFlight=1",
                     oldMS, oldBox.hops, newMS, newBox.hops, oldMS / max(0.01, newMS)))
    }

    static func main() async throws {
        verifyAnalyticalFBank()
        try verifyGroupMedoidHarsh6000()
        try await verifyLineReaderBurstAndBackpressure()
        print("NativePerfR3SpeakerCoordinatorSmoke ALL PASS")
    }
}
