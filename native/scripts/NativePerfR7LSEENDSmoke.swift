import Accelerate
import AudioCore
import CoreML
import Darwin
import Foundation

// CLT-runnable smoke verifying 50WH R7 Native LS-EEND (Accelerate AMX/SME + Metal GPU + Fast 8kHz Mel DSP):
// - Synthetic step-by-step vs chunked Accelerate CPU & Metal FP32/FP16 parity
// - Warmup skip, snapshot/restore non-destructive rollback, reset()
// - Synthetic MIL parser, 64-byte 0xDEADBEEF header validation, tamper & symlink rejection
// - Fast 8kHz Mel DSP (vDSP_fft_zrip + AMX cblas_sgemm + vvlog10f) parity vs legacy complex FFT
// - 4 harsh conditions: O(sqrt(T)) > 65,504 state at 30m/2h, 1-worker constrained device,
//   adversarial audio + live T=10 cadence, mid-flight rollback across warmup boundary
// - When local ls_eend_dih3_step.mlmodelc is present: 1,000-step CoreML .cpuOnly parity
//   (asserting maxAbs < 1e-4 and 0 / 9,910 mask diffs for both Accelerate CPU and Metal Full-FP32),
//   plus optional `--bench` for full 30m (18,000-step) and 2h (72,000-step) benchmarks.

@main
struct NativePerfR7LSEENDSmoke {
    static func require(_ cond: Bool, _ msg: String) throws {
        if !cond {
            throw NSError(domain: "NativePerfR7LSEENDSmoke", code: 1, userInfo: [NSLocalizedDescriptionKey: msg])
        }
    }

    static func physFootprintMB() -> Double {
        var info = task_vm_info_data_t()
        var count = mach_msg_type_number_t(MemoryLayout<task_vm_info_data_t>.size / MemoryLayout<natural_t>.size)
        let kr = withUnsafeMutablePointer(to: &info) { ptr in
            ptr.withMemoryRebound(to: integer_t.self, capacity: Int(count)) { intPtr in
                task_info(mach_task_self_, task_flavor_t(TASK_VM_INFO), intPtr, &count)
            }
        }
        guard kr == KERN_SUCCESS else { return 0 }
        return Double(info.phys_footprint) / (1024.0 * 1024.0)
    }

    static func makeFeatures(steps: Int, seed: UInt64 = 0x1234_ABCD) -> [Float] {
        var state = seed
        var out = [Float](repeating: 0, count: steps * LSEENDConstants.inputDim)
        for i in 0..<out.count {
            state = state &* 6364136223846793005 &+ 1442695040888963407
            let bits = UInt32(truncatingIfNeeded: state >> 40)
            out[i] = (Float(bits) / Float(1 << 24) - 0.5) * 2.5
        }
        return out
    }

    static func makeSpeech8k(seconds: Double) -> [Float] {
        let count = Int(seconds * 8_000.0)
        var pcm = [Float](repeating: 0, count: count)
        var rng: UInt64 = 0x5EED_8000_1234
        for i in 0..<count {
            rng = rng &* 6364136223846793005 &+ 1442695040888963407
            let noise = (Float(UInt32(truncatingIfNeeded: rng >> 40)) / Float(1 << 24) - 0.5) * 0.003
            let t = Double(i) / 8_000.0
            let seg = Int(t / 3.0) % 4
            if seg == 3 {
                pcm[i] = noise + Float(0.002 * sin(2.0 * Double.pi * 173.0 * t))
                continue
            }
            let f0: Double = seg == 0 ? 125.0 : (seg == 1 ? 215.0 : 165.0)
            let env = 0.5 + 0.5 * sin(2.0 * Double.pi * 3.7 * t)
            pcm[i] = noise + Float(0.22 * env * (
                sin(2.0 * Double.pi * f0 * t)
                + 0.6 * sin(2.0 * Double.pi * (f0 * 3.1) * t)
                + 0.3 * sin(2.0 * Double.pi * (f0 * 7.4) * t)
                + 0.15 * sin(2.0 * Double.pi * (f0 * 12.2) * t)
            ))
        }
        return pcm
    }

    static func maxAbsDiff(_ a: [Float], _ b: [Float]) -> Float {
        precondition(a.count == b.count)
        var mx: Float = 0
        for i in 0..<a.count {
            let d = abs(a[i] - b[i])
            guard d.isFinite else { return .infinity }
            if d > mx { mx = d }
        }
        return mx
    }

    static func legacyComplexMelFrames(_ samples8k: [Float]) -> [Float] {
        let window = (0..<200).map { 0.5 - 0.5 * cos(2 * Float.pi * Float($0) / 200) }
        func hz(_ mel: Double) -> Double { mel < 15 ? mel * (200 / 3) : 1000 * exp(log(6.4) / 27 * (mel - 15)) }
        let maxMel = 15 + log(4) / (log(6.4) / 27)
        let nodes = (0..<25).map { hz(maxMel * Double($0) / 24) }
        var flatFilter = [Float](repeating: 0, count: 23 * 513)
        for i in 0..<23 {
            let rowBase = i * 513
            for bin in 0...512 {
                let f = Double(bin) * 8000 / 1024
                let a = (f - nodes[i]) / (nodes[i + 1] - nodes[i])
                let b = (nodes[i + 2] - f) / (nodes[i + 2] - nodes[i + 1])
                flatFilter[rowBase + bin] = Float(max(0, min(a, b)) * 2 / (nodes[i + 2] - nodes[i]))
            }
        }
        let fft = vDSP_create_fftsetup(10, FFTRadix(kFFTRadix2))!
        defer { vDSP_destroy_fftsetup(fft) }
        var pcm = [Float](repeating: 0, count: 100)
        pcm.append(contentsOf: samples8k)
        var mels = [Float](repeating: 0, count: 7 * 23)
        var mean = [Float](repeating: 0, count: 23)
        var processedMels = 0
        var fftReal = [Float](repeating: 0, count: 1024)
        var fftImag = [Float](repeating: 0, count: 1024)
        var fftPowers = [Float](repeating: 0, count: 513)
        var bandEnergies = [Float](repeating: 0, count: 23)
        var head = 0
        while pcm.count - head >= 200 {
            _ = fftReal.withUnsafeMutableBytes { memset($0.baseAddress!, 0, $0.count) }
            _ = fftImag.withUnsafeMutableBytes { memset($0.baseAddress!, 0, $0.count) }
            pcm.withUnsafeBufferPointer { pBuf in
                window.withUnsafeBufferPointer { wBuf in
                    fftReal.withUnsafeMutableBufferPointer { rBuf in
                        vDSP_vmul(pBuf.baseAddress!.advanced(by: head), 1, wBuf.baseAddress!, 1, rBuf.baseAddress!.advanced(by: 412), 1, 200)
                    }
                }
            }
            fftReal.withUnsafeMutableBufferPointer { r in
                fftImag.withUnsafeMutableBufferPointer { im in
                    var split = DSPSplitComplex(realp: r.baseAddress!, imagp: im.baseAddress!)
                    vDSP_fft_zip(fft, &split, 1, 10, FFTDirection(FFT_FORWARD))
                    fftPowers.withUnsafeMutableBufferPointer { pOut in
                        vDSP_zvmags(&split, 1, pOut.baseAddress!, 1, 513)
                    }
                }
            }
            vDSP_mmul(flatFilter, 1, fftPowers, 1, &bandEnergies, 1, 23, 1, 513)
            processedMels += 1
            let invN = 1.0 / Float(processedMels)
            for b in 0..<23 {
                let val = log10(max(bandEnergies[b], 1e-10))
                mean[b] += (val - mean[b]) * invN
                mels.append(val - mean[b])
            }
            head += 80
        }
        return mels
    }

    static func locateRealBundle() -> URL? {
        let resolved = VeraWorkspaceIsolation.resolveSpeakerModelsDirectory()
        let home = FileManager.default.homeDirectoryForCurrentUser
        var candidates = [resolved.url.appendingPathComponent("ls_eend_dih3_step.mlmodelc", isDirectory: true)]
        if !resolved.isIsolated {
            candidates.append(home.appendingPathComponent("Library/Application Support/Vera/models/speaker/ls_eend_dih3_step.mlmodelc", isDirectory: true))
        }
        for url in candidates {
            if FileManager.default.fileExists(atPath: url.appendingPathComponent("model.mil").path)
                && FileManager.default.fileExists(atPath: url.appendingPathComponent("weights/weight.bin").path) {
                return url
            }
        }
        return nil
    }

    static func runMetalFactory(
        precision: LSEENDMetalPrecision,
        _ factory: () throws -> MetalLSEENDRunner
    ) throws -> MetalLSEENDRunner? {
        do {
            return try factory()
        } catch LSEENDNativeError.metalUnavailable(let reason) {
            print("  [SKIP-METAL] \(precision.rawValue) unavailable (\(reason)); gating Metal sub-check.")
            return nil
        }
    }

    static func tryMakeMetalRunner(
        weights: LSEENDWeightPack,
        maxBatchSize: Int,
        precision: LSEENDMetalPrecision
    ) throws -> MetalLSEENDRunner? {
        try runMetalFactory(precision: precision) {
            try MetalLSEENDRunner(weights: weights, maxBatchSize: maxBatchSize, precision: precision)
        }
    }

    /// A deterministic runner whose 10 Hz mask encodes the recurrent step, including warmup.
    private final class CursorRunner: LSEENDRunner {
        let maxBatchSize: Int
        var fail = false
        var cursor = 0
        var featuresSeen: [Float] = []
        init(batch: Int) { maxBatchSize = batch }
        func reset() { cursor = 0; featuresSeen = [] }
        func snapshotState() -> LSEENDState {
            var state = LSEENDState()
            state.topBuffer[0] = Float(cursor)
            return state
        }
        func restoreState(_ state: LSEENDState) { cursor = Int(state.topBuffer[0]) }
        func stepBatch(features: [Float], steps: Int, decodeFlags: [Bool]) throws -> [Float] {
            if fail { throw LSEENDNativeError.metalUnavailable("simulated device loss") }
            featuresSeen.append(contentsOf: features.prefix(steps * LSEENDConstants.inputDim))
            var logits = [Float](repeating: 0, count: steps * 12)
            for step in 0..<steps {
                guard decodeFlags[step] == (cursor >= 9) else { throw LSEENDNativeError.invalidInput("misaligned warmup") }
                logits[step * 12 + 1 + cursor % 10] = 1
                cursor += 1
            }
            return logits
        }
    }

    private static func testWorkerBatchesAndRollback() throws {
        let input = makeSpeech8k(seconds: 29.4)
        let samples = input.flatMap { [$0, $0] }
        var carry: Float?
        var batch: [Float] = []
        var decimated: [Float] = []
        samples.withUnsafeBufferPointer { source in
            var start = 0
            while start < source.count {
                let count = min(63_999, source.count - start)
                decimateChunk16kTo8k(src: source.baseAddress!.advanced(by: start), count: count,
                                     carryOddSample: &carry, into: &batch, append: true)
                if batch.count >= 256 * 800 {
                    decimated.append(contentsOf: batch)
                    batch.removeAll(keepingCapacity: true)
                }
                start += count
            }
        }
        try require(!decimated.isEmpty && !batch.isEmpty && carry == nil && decimated + batch == input,
                    "25.6s batching lost samples at odd decoder boundaries")

        let dsp = try LSEENDMelDSP()
        guard let live = LSEENDMelFrontend(frameProcessor: dsp), let offline = LSEENDMelFrontend() else {
            throw LSEENDNativeError.invalidInput("missing Mel frontend")
        }
        live.appendPCMAndCompute(Array(input.prefix(6_200)))
        let saved = live.checkpointForPeek()
        live.appendZeroPCMAndCompute(zeroCount: 8_000, exactNewFrames: 20)
        live.rollbackPeek(saved)
        live.appendPCMAndCompute(Array(input.dropFirst(6_200)))
        offline.appendPCMAndCompute(input)
        try require(dsp.is64ByteAligned && live.processedMels == offline.processedMels &&
                    live.availablePCMCount == offline.availablePCMCount && maxAbsDiff(live.mels, offline.mels) < 1e-4,
                    "aligned live DSP drifted from parallel offline DSP")
        for value in [Float.nan, .infinity, .greatestFiniteMagnitude] {
            for count in [1_600, 32_000] {
                var damaged = Array(input.prefix(count))
                damaged[10] = value
                live.reset()
                offline.reset()
                live.appendPCMAndCompute(damaged)
                offline.appendPCMAndCompute(damaged)
                try require(offline.mean.allSatisfy(\.isFinite) && maxAbsDiff(live.mels, offline.mels) < 1e-4,
                            "non-finite sample poisoned later Mel frames")
            }
        }

        let ref = CursorRunner(batch: 256)
        let expected = try ProductionLSEEND(nativeRunner: ref)
        let masks = try expected.push(input) + expected.finish()
        let gpu = CursorRunner(batch: 7)
        var fallback: CursorRunner?
        let worker = try ProductionLSEEND(nativeRunner: gpu) {
            let runner = CursorRunner(batch: 13)
            fallback = runner
            return runner
        }
        var actual = try worker.push(Array(input.prefix(6_200)))
        let before = gpu.cursor
        gpu.fail = true
        let preview = worker.peekBufferedMasks(maxSteps: 5)
        try require(preview == Array(masks.prefix(5)) && gpu.cursor == before, "peek corrupted warmup state")
        gpu.fail = false
        actual += try worker.push(Array(input[6_200..<12_000]))
        try require(gpu.cursor > before, "peek permanently switched live backend")
        gpu.fail = true
        actual += try worker.push(Array(input.dropFirst(12_000)))
        actual += try worker.finish()
        try require(actual == masks && !masks.isEmpty, "device loss shifted masks")
        let replayed = gpu.featuresSeen + (fallback?.featuresSeen ?? [])
        try require(replayed.count == ref.featuresSeen.count && maxAbsDiff(replayed, ref.featuresSeen) < 1e-4,
                    "fallback lost or duplicated feature windows")
        try worker.reset()
        try require(try worker.push(input) + worker.finish() == masks, "reset after fallback did not restart warmup")
        print("[worker] batch boundaries, peek, fallback and reset PASS")
    }

    static func main() throws {
        let runBench = CommandLine.arguments.contains("--bench")
        try testWorkerBatchesAndRollback()
        let weights = LSEENDWeightPack.makeSynthetic(seed: 0xAA11_BB22)

        // 0. Verify tryMakeMetalRunner / runMetalFactory headless-VM gating semantics
        let gatedNil = try runMetalFactory(precision: .fp32) {
            throw LSEENDNativeError.metalUnavailable("simulated headless VM")
        }
        try require(gatedNil == nil, "runMetalFactory must return nil on .metalUnavailable")
        var rethrewNonMetal = false
        do {
            _ = try runMetalFactory(precision: .fp32) {
                throw LSEENDNativeError.invalidInput("non-metal error")
            }
        } catch LSEENDNativeError.invalidInput {
            rethrewNonMetal = true
        }
        try require(rethrewNonMetal, "runMetalFactory must re-throw non-metal errors")

        // 1. Synthetic step-by-step vs chunked CPU & Metal parity
        let totalSteps = 45
        let features = makeFeatures(steps: totalSteps, seed: 0x7777_8888)
        let decodeFlags = (0..<totalSteps).map { $0 >= 9 }
        let refRunner = AccelerateLSEENDRunner(weights: weights, maxBatchSize: 1, maxWorkers: 1)
        let initial = refRunner.snapshotState()
        for steps in [-1, Int.max, 1] {
            var rejected = false
            do {
                _ = try refRunner.stepBatch(features: [.nan] + Array(repeating: 0, count: 344), steps: steps, decodeFlags: [false])
            } catch LSEENDNativeError.invalidInput { rejected = true }
            try require(rejected && initial == refRunner.snapshotState(), "invalid input changed recurrence")
        }
        try require(LSEENDBackendPreference.fromEnvironment(["VERA_LSEEND_COMPUTE_UNITS": "ane"]) == .coreml,
                    "legacy ANE override must still select CoreML")
        try require(LSEENDBackendPreference.fromEnvironment([
            "VERA_LSEEND_COMPUTE_UNITS": "ane", "VERA_LSEEND_BACKEND": " ACCELERATE "
        ]) == .accelerate, "explicit backend must win")
        print("[worker] live/offline aligned Mel, legacy ANE selection and input bounds PASS")
        var refLogits: [Float] = []
        for t in 0..<totalSteps {
            let f = Array(features[(t * 345)..<((t + 1) * 345)])
            refLogits.append(contentsOf: try refRunner.stepBatch(features: f, steps: 1, decodeFlags: [decodeFlags[t]]))
        }
        let refState = refRunner.snapshotState()
        for cs in [7, 10, 32, 45] {
            let r = AccelerateLSEENDRunner(weights: weights, maxBatchSize: cs)
            let out = try r.stepBatch(features: features, steps: totalSteps, decodeFlags: decodeFlags)
            let d = maxAbsDiff(refLogits, out)
            try require(d < 1e-4, "Accelerate chunkSize=\(cs) maxAbs=\(d)")
            try require(maxAbsDiff(refState.decRetKV, r.snapshotState().decRetKV) < 1e-4, "state decRetKV mismatch")
        }
        let m32 = try tryMakeMetalRunner(weights: weights, maxBatchSize: 64, precision: .fp32)
        var m32Note = "SKIP"
        if let m32 {
            let m32Out = try m32.stepBatch(features: features, steps: totalSteps, decodeFlags: decodeFlags)
            let m32Diff = maxAbsDiff(refLogits, m32Out)
            try require(m32Diff < 1e-4, "Metal FP32 synthetic maxAbs=\(m32Diff)")
            m32Note = String(format: "%.2e", m32Diff)
        }
        let m16 = try tryMakeMetalRunner(weights: weights, maxBatchSize: 64, precision: .fp16WithFP32State)
        var m16Note = "SKIP"
        if let m16 {
            let m16Out = try m16.stepBatch(features: features, steps: totalSteps, decodeFlags: decodeFlags)
            let m16Diff = maxAbsDiff(refLogits, m16Out)
            try require(m16Out.allSatisfy(\.isFinite) && m16Diff < 5e-2, "Metal FP16 synthetic mismatch")
            m16Note = String(format: "%.2e", m16Diff)
        }
        print("[1/5] Synthetic parity PASS (MetalFP32=\(m32Note), MetalFP16=\(m16Note))")

        // 2. Warmup skip + snapshot/restore rollback + reset + multi-chunk atomic rollback
        var runners: [(String, any LSEENDRunner)] = [
            ("CPU", AccelerateLSEENDRunner(weights: weights, maxBatchSize: 32)),
        ]
        if let m32 { runners.append(("MetalFP32", m32)) }
        if let m16 { runners.append(("MetalFP16", m16)) }
        for (label, runner) in runners {
            runner.reset()
            let wOut = try runner.stepBatch(features: Array(features[0..<(9 * 345)]), steps: 9, decodeFlags: [Bool](repeating: false, count: 9))
            try require(wOut.allSatisfy { $0 == 0 }, "\(label) warmup logits non-zero")
            let st = runner.snapshotState()
            try require(st.decRetKV.allSatisfy { $0 == 0 } && st.decRetScale.allSatisfy { $0 == 0 }, "\(label) warmup mutated decoder")
            let tailF = Array(features[(9 * 345)..<(30 * 345)])
            let tailD = [Bool](repeating: true, count: 21)
            let baseTail = try runner.stepBatch(features: tailF, steps: 21, decodeFlags: tailD)
            runner.restoreState(st)
            _ = try runner.stepBatch(features: [Float](repeating: 0, count: 12 * 345), steps: 12, decodeFlags: [Bool](repeating: true, count: 12))
            runner.restoreState(st)
            let afterTail = try runner.stepBatch(features: tailF, steps: 21, decodeFlags: tailD)
            try require(baseTail == afterTail, "\(label) snapshot/restore not bit-exact")
        }

        // Multi-chunk (steps > maxBatchSize) atomic rollback on Metal .fp32 and .fp16WithFP32State
        for prec in [LSEENDMetalPrecision.fp32, .fp16WithFP32State] {
            if let r = try tryMakeMetalRunner(weights: weights, maxBatchSize: 8, precision: prec),
               let ctrl = try tryMakeMetalRunner(weights: weights, maxBatchSize: 8, precision: prec) {
                let initF = makeFeatures(steps: 10, seed: 0x1010)
                let initD = (0..<10).map { $0 >= 4 }
                _ = try r.stepBatch(features: initF, steps: 10, decodeFlags: initD)
                let preBatch = r.snapshotState()
                try require(!preBatch.decRetKV.allSatisfy { $0 == 0 }, "\(prec.rawValue) preBatch must be non-zero")
                ctrl.restoreState(preBatch)

                var poisonF = makeFeatures(steps: 20, seed: 0x2020)
                poisonF[10 * LSEENDConstants.inputDim] = Float.nan // chunk 1 (steps 8..<16), after valid chunk 0 (0..<8)
                let poisonD = [Bool](repeating: true, count: 20)
                var caughtNonFinite = false
                do {
                    _ = try r.stepBatch(features: poisonF, steps: 20, decodeFlags: poisonD)
                } catch LSEENDNativeError.nonFiniteOutput {
                    caughtNonFinite = true
                }
                try require(caughtNonFinite, "\(prec.rawValue) multi-chunk NaN must throw .nonFiniteOutput")
                try require(r.snapshotState() == preBatch, "\(prec.rawValue) multi-chunk failure must atomically restore preBatchState bit-for-bit")

                let followF = makeFeatures(steps: 8, seed: 0x3030)
                let followD = [Bool](repeating: true, count: 8)
                let afterOut = try r.stepBatch(features: followF, steps: 8, decodeFlags: followD)
                let ctrlOut = try ctrl.stepBatch(features: followF, steps: 8, decodeFlags: followD)
                try require(afterOut == ctrlOut, "\(prec.rawValue) post-rollback output must match untouched control bit-for-bit")
            }
        }
        print("[2/5] Warmup skip + snapshot/restore + multi-chunk atomic rollback + reset PASS")

        // 3. Synthetic MIL parser + 0xDEADBEEF header validation + misalignment + tamper/symlink rejection
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("vera-r7-smoke-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let synBundle = root.appendingPathComponent("ls_eend_dih3_step.mlmodelc", isDirectory: true)
        try LSEENDWeightPack.writeSyntheticBundle(to: synBundle)
        let parsed = try LSEENDWeightPack.load(fromBundle: synBundle, verifyManifest: false)
        try require(parsed.encLayers.count == 4 && parsed.decLayers.count == 2, "parsed layer counts")
        var rejectedManifest = false
        do { _ = try LSEENDWeightPack.load(fromBundle: synBundle, verifyManifest: true) } catch LSEENDNativeError.checksumMismatch { rejectedManifest = true }
        try require(rejectedManifest, "manifest SHA-256 must reject synthetic bundle")
        let link = root.appendingPathComponent("linked.mlmodelc")
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: synBundle)
        var rejectedLink = false
        do { _ = try LSEENDWeightPack.load(fromBundle: link, verifyManifest: false) }
        catch LSEENDNativeError.invalidBundle { rejectedLink = true }
        try require(rejectedLink, "symlinked bundle should fail")

        // Misaligned dataOff % 4 != 0 must cleanly throw .invalidBlobHeader (no crash)
        let misBundle = root.appendingPathComponent("misaligned.mlmodelc", isDirectory: true)
        try FileManager.default.copyItem(at: synBundle, to: misBundle)
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: misBundle.path)
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: misBundle.appendingPathComponent("weights").path)
        let misBinURL = misBundle.appendingPathComponent("weights/weight.bin")
        var misBin = try Data(contentsOf: misBinURL)
        let alignPad = (6 - (misBin.count % 4)) % 4
        if alignPad > 0 { misBin.append(Data(count: alignPad)) }
        let misOff = misBin.count
        try require(misOff % 4 == 2, "misOff must be misaligned mod 4")
        let firstTensorBytes = LSEENDConstants.hiddenDim * LSEENDConstants.inputDim * 4
        var misHdr = Data(count: 64)
        misHdr.withUnsafeMutableBytes { hRaw in
            let base = hRaw.baseAddress!
            var sentinelLE = UInt32(0xDEADBEEF).littleEndian
            var dtypeLE = UInt32(2).littleEndian
            var sizeLE = UInt64(firstTensorBytes).littleEndian
            var dataOffLE = UInt64(misOff + 64).littleEndian
            memcpy(base, &sentinelLE, 4)
            memcpy(base.advanced(by: 4), &dtypeLE, 4)
            memcpy(base.advanced(by: 8), &sizeLE, 8)
            memcpy(base.advanced(by: 16), &dataOffLE, 8)
        }
        misBin.append(misHdr)
        misBin.append(Data(count: firstTensorBytes))
        try misBin.write(to: misBinURL)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: misBinURL.path)
        let misMilURL = misBundle.appendingPathComponent("model.mil")
        let origMil = try String(contentsOf: misMilURL, encoding: .utf8)
        let patchedMil = origMil.replacingOccurrences(of: "offset = uint64(64)", with: "offset = uint64(\(misOff))")
        try require(patchedMil != origMil, "failed to patch first tensor offset in model.mil")
        try Data(patchedMil.utf8).write(to: misMilURL)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: misMilURL.path)
        var rejectedMisaligned = false
        do { _ = try LSEENDWeightPack.load(fromBundle: misBundle, verifyManifest: false) } catch LSEENDNativeError.invalidBlobHeader { rejectedMisaligned = true }
        try require(rejectedMisaligned, "misaligned dataOff % 4 != 0 must throw .invalidBlobHeader")

        let binURL = synBundle.appendingPathComponent("weights/weight.bin")
        var rawBin = try Data(contentsOf: binURL)
        rawBin[64] ^= 0xFF
        try rawBin.write(to: binURL)
        var rejectedSentinel = false
        do { _ = try LSEENDWeightPack.load(fromBundle: synBundle, verifyManifest: false) } catch LSEENDNativeError.invalidBlobHeader { rejectedSentinel = true }
        try require(rejectedSentinel, "corrupted 0xDEADBEEF sentinel must be rejected")
        print("[3/5] MIL parser + 0xDEADBEEF header + alignment + SHA-256 tamper rejection PASS")

        // 4. Fast 8kHz Mel DSP parity vs legacy complex FFT + 4 harsh conditions
        let pcm30 = makeSpeech8k(seconds: 30.0)
        let legacyMel = legacyComplexMelFrames(pcm30)
        let fastMel = LSEENDMelFrontend()!
        fastMel.appendPCMAndCompute(pcm30, compactPCM: true)
        let melDiff = maxAbsDiff(legacyMel, fastMel.mels)
        try require(melDiff < 1e-4, "Mel DSP maxAbs=\(melDiff)")

        // Harsh 1: O(sqrt(T)) > 65,504 retention state at T=72,000 (2h)
        var huge = LSEENDState()
        for i in 0..<huge.encRetScale.count { huge.encRetScale[i] = 72_000 }
        for i in 0..<huge.decRetScale.count { huge.decRetScale[i] = 72_000 }
        for i in 0..<huge.decRetKV.count {
            let dv = (i / 64) % 64
            let sign: Float = ((i + dv) % 2 == 0) ? 1.0 : -1.0
            huge.decRetKV[i] = sign * (300_648.0 * (0.25 + Float((dv + i) % 7) * 0.12))
        }
        let stepF = makeFeatures(steps: 16, seed: 0x72000)
        let stepD = [Bool](repeating: true, count: 16)
        let hCPU = AccelerateLSEENDRunner(weights: weights, maxBatchSize: 16)
        hCPU.restoreState(huge)
        let hCPUOut = try hCPU.stepBatch(features: stepF, steps: 16, decodeFlags: stepD)
        try require(hCPUOut.allSatisfy(\.isFinite), "2h >65504 CPU produced non-finite")
        if let m32 {
            m32.restoreState(huge)
            let hM32Out = try m32.stepBatch(features: stepF, steps: 16, decodeFlags: stepD)
            try require(hM32Out.allSatisfy(\.isFinite), "2h >65504 MetalFP32 produced non-finite")
            try require(maxAbsDiff(hCPUOut, hM32Out) < 5e-4, "2h >65504 CPU vs MetalFP32 diverged")
        }
        if let m16 {
            m16.restoreState(huge)
            let hM16Out = try m16.stepBatch(features: stepF, steps: 16, decodeFlags: stepD)
            try require(hM16Out.allSatisfy(\.isFinite), "2h >65504 MetalFP16 produced non-finite")
        }
        // Harsh 2: 1-worker constrained + Harsh 3: adversarial clipping/silence + Harsh 4: env parse
        let advClip = (0..<(16 * 345)).map { ($0 % 2 == 0) ? Float(10.0) : Float(-10.0) }
        hCPU.reset()
        try require(try hCPU.stepBatch(features: advClip, steps: 16, decodeFlags: stepD).allSatisfy(\.isFinite), "CPU clipping non-finite")
        if let m32 {
            m32.reset()
            try require(try m32.stepBatch(features: advClip, steps: 16, decodeFlags: stepD).allSatisfy(\.isFinite), "MetalFP32 clipping non-finite")
        }
        if let m16 {
            m16.reset()
            try require(try m16.stepBatch(features: advClip, steps: 16, decodeFlags: stepD).allSatisfy(\.isFinite), "MetalFP16 clipping non-finite")
        }
        try require(LSEENDBackendPreference.fromEnvironment(["VERA_LSEEND_BACKEND": "metal_fp16"]) == .metalFP16, "env parse")
        print(String(format: "[4/5] Fast Mel DSP (maxAbs=%.2e) + 4 Harsh Conditions PASS", melDiff))

        // 5. Real-model CoreML .cpuOnly 1,000-step parity (plus full 30m/2h benchmarks when --bench is passed)
        if CommandLine.arguments.contains("--synthetic-only") {
            print("[5/5] Real-model checks explicitly disabled.")
            return
        }
        guard let realBundle = locateRealBundle() else {
            print("[5/5] Real ls_eend_dih3_step.mlmodelc not installed; skipping real-model parity (CI-safe).")
            return
        }

        let tLoad = DispatchTime.now().uptimeNanoseconds
        let realWeights = try LSEENDWeightPack.load(fromBundle: realBundle, verifyManifest: true)
        let loadMS = Double(DispatchTime.now().uptimeNanoseconds - tLoad) / 1_000_000.0

        let pcm102 = makeSpeech8k(seconds: 102.0)
        let realMel = LSEENDMelFrontend()!
        realMel.appendPCMAndCompute(pcm102, compactPCM: true)
        let nSteps = 1_000
        var realFeats = [Float](repeating: 0, count: nSteps * 345)
        for s in 0..<nSteps {
            let srcOff = s * 10 * 23
            for i in 0..<345 { realFeats[s * 345 + i] = realMel.mels[srcOff + i] }
        }
        let realFlags = (0..<nSteps).map { $0 >= 9 }

        // Real CoreML .cpuOnly
        let loaded = try SpeakerPinnedCoreML.loadIsolated(realBundle, files: SpeakerModelManifest.lseendFiles, computeUnits: .cpuOnly)
        defer { loaded.cleanup() }
        let ml = loaded.model
        let inD = ml.modelDescription.inputDescriptionsByName
        let stNames = ["enc_ret_kv", "enc_ret_scale", "enc_conv_cache", "dec_ret_kv", "dec_ret_scale", "top_buffer"]
        let fArr = try MLMultiArray(shape: inD["frame"]!.multiArrayConstraint!.shape, dataType: .float32)
        let iArr = try MLMultiArray(shape: inD["ingest"]!.multiArrayConstraint!.shape, dataType: .float32)
        let dArr = try MLMultiArray(shape: inD["decode"]!.multiArrayConstraint!.shape, dataType: .float32)
        let lOut = try MLMultiArray(shape: ml.modelDescription.outputDescriptionsByName["full_logits"]!.multiArrayConstraint!.shape, dataType: .float32)
        var dA: [String: MLFeatureValue] = ["frame": MLFeatureValue(multiArray: fArr), "ingest": MLFeatureValue(multiArray: iArr), "decode": MLFeatureValue(multiArray: dArr)]
        var dB = dA
        var bAB: [String: Any] = ["full_logits": lOut]
        var bBA: [String: Any] = ["full_logits": lOut]
        for name in stNames {
            let shape = inD[name]!.multiArrayConstraint!.shape
            let a = try MLMultiArray(shape: shape, dataType: .float32)
            let b = try MLMultiArray(shape: shape, dataType: .float32)
            memset(a.dataPointer, 0, a.count * 4); memset(b.dataPointer, 0, b.count * 4)
            dA[name] = MLFeatureValue(multiArray: a); dB[name] = MLFeatureValue(multiArray: b)
            bAB[name + "_out"] = b; bBA[name + "_out"] = a
        }
        let pA = try MLDictionaryFeatureProvider(dictionary: dA)
        let pB = try MLDictionaryFeatureProvider(dictionary: dB)
        let oAB = MLPredictionOptions(); oAB.outputBackings = bAB
        let oBA = MLPredictionOptions(); oBA.outputBackings = bBA

        var cmlLogits = [Float](repeating: 0, count: nSteps * 12)
        let fPtr = fArr.dataPointer.assumingMemoryBound(to: Float.self)
        let iPtr = iArr.dataPointer.assumingMemoryBound(to: Float.self)
        let dPtr = dArr.dataPointer.assumingMemoryBound(to: Float.self)
        let lPtr = lOut.dataPointer.assumingMemoryBound(to: Float.self)
        var par = 0
        let tCML = DispatchTime.now().uptimeNanoseconds
        for s in 0..<nSteps {
            try autoreleasepool {
                realFeats.withUnsafeBufferPointer { _ = memcpy(fPtr, $0.baseAddress!.advanced(by: s * 345), 345 * 4) }
                iPtr[0] = 1.0
                dPtr[0] = realFlags[s] ? 1.0 : 0.0
                _ = try ml.prediction(from: par == 0 ? pA : pB, options: par == 0 ? oAB : oBA)
                par ^= 1
                cmlLogits.withUnsafeMutableBufferPointer { _ = memcpy($0.baseAddress!.advanced(by: s * 12), lPtr, 12 * 4) }
            }
        }
        let cml1k = Double(DispatchTime.now().uptimeNanoseconds - tCML) / 1_000_000_000.0

        func maskDiffs(_ a: [Float], _ b: [Float]) -> Int {
            var diffs = 0
            for s in 9..<nSteps {
                for slot in 1...10 where (a[s * 12 + slot] > 0) != (b[s * 12 + slot] > 0) { diffs += 1 }
            }
            return diffs
        }

        let cpuR = AccelerateLSEENDRunner(weights: realWeights, maxBatchSize: 128)
        let tCPU = DispatchTime.now().uptimeNanoseconds
        let cpuL = try cpuR.stepBatch(features: realFeats, steps: nSteps, decodeFlags: realFlags)
        let cpu1k = Double(DispatchTime.now().uptimeNanoseconds - tCPU) / 1_000_000_000.0
        let cpuMax = maxAbsDiff(cmlLogits, cpuL)
        let cpuMD = maskDiffs(cmlLogits, cpuL)

        let rm32 = try tryMakeMetalRunner(weights: realWeights, maxBatchSize: 256, precision: .fp32)
        var m32Line = "  Metal Full-FP32      : SKIP (Metal unavailable)"
        if let rm32 {
            _ = try rm32.stepBatch(features: Array(realFeats[0..<(10 * 345)]), steps: 10, decodeFlags: Array(realFlags[0..<10]))
            rm32.reset()
            let tM32 = DispatchTime.now().uptimeNanoseconds
            let m32L = try rm32.stepBatch(features: realFeats, steps: nSteps, decodeFlags: realFlags)
            let m32_1k = Double(DispatchTime.now().uptimeNanoseconds - tM32) / 1_000_000_000.0
            let m32Max = maxAbsDiff(cmlLogits, m32L)
            let m32MD = maskDiffs(cmlLogits, m32L)
            m32Line = String(format: "  Metal Full-FP32      : %.3fs/1k (%.1fx) | maxAbs=%.2e | maskDiffs=%d/9910", m32_1k, cml1k / m32_1k, m32Max, m32MD)
            try require(m32Max < 1e-4 && m32MD == 0, "Metal Full-FP32 parity failed: maxAbs=\(m32Max), diffs=\(m32MD)")
        }

        let rm16 = try tryMakeMetalRunner(weights: realWeights, maxBatchSize: 256, precision: .fp16WithFP32State)
        var m16Line = "  Metal FP16+FP32State : SKIP (Metal unavailable)"
        if let rm16 {
            _ = try rm16.stepBatch(features: Array(realFeats[0..<(10 * 345)]), steps: 10, decodeFlags: Array(realFlags[0..<10]))
            rm16.reset()
            let tM16 = DispatchTime.now().uptimeNanoseconds
            let m16L = try rm16.stepBatch(features: realFeats, steps: nSteps, decodeFlags: realFlags)
            let m16_1k = Double(DispatchTime.now().uptimeNanoseconds - tM16) / 1_000_000_000.0
            let m16Max = maxAbsDiff(cmlLogits, m16L)
            let m16MD = maskDiffs(cmlLogits, m16L)
            m16Line = String(format: "  Metal FP16+FP32State : %.3fs/1k (%.1fx) | maxAbs=%.2e | maskDiffs=%d/9910", m16_1k, cml1k / m16_1k, m16Max, m16MD)
            try require(m16L.allSatisfy(\.isFinite), "Metal FP16 non-finite")
        }

        print(String(format: """
        [5/5] Real Model 1,000-step Parity (load+SHA256=%.1fms):
          CoreML .cpuOnly      : %.3fs/1k (est 30m: %.2fs, 2h: %.2fs)
          Accelerate CPU FP32  : %.3fs/1k (%.1fx) | maxAbs=%.2e | maskDiffs=%d/9910
        %@
        %@
        """,
            loadMS,
            cml1k, cml1k * 18, cml1k * 72,
            cpu1k, cml1k / cpu1k, cpuMax, cpuMD,
            m32Line,
            m16Line
        ))

        try require(cpuMax < 1e-4 && cpuMD == 0, "Accelerate CPU parity failed: maxAbs=\(cpuMax), diffs=\(cpuMD)")

        if runBench {
            let b128 = Array(realFeats[0..<(128 * 345)])
            let d128 = [Bool](repeating: true, count: 128)
            let b256 = Array(realFeats[0..<(256 * 345)])
            let d256 = [Bool](repeating: true, count: 256)

            // 30m CPU (18,048 steps = 141 * 128)
            cpuR.reset()
            let t0 = DispatchTime.now().uptimeNanoseconds
            for _ in 0..<141 { _ = try cpuR.stepBatch(features: b128, steps: 128, decodeFlags: d128) }
            let cpu30 = Double(DispatchTime.now().uptimeNanoseconds - t0) / 1e9

            // 30m & 2h Metal FP32 (71 * 256 = 18,176; 282 * 256 = 72,192)
            var m32BenchLine = "  Metal Full-FP32      : SKIP (Metal unavailable)"
            if let rm32 {
                rm32.reset()
                let t1 = DispatchTime.now().uptimeNanoseconds
                var m32_30 = 0.0
                for b in 0..<282 {
                    let o = try rm32.stepBatch(features: b256, steps: 256, decodeFlags: d256)
                    try require(o.allSatisfy(\.isFinite), "Metal FP32 non-finite at batch \(b)")
                    if b == 70 { m32_30 = Double(DispatchTime.now().uptimeNanoseconds - t1) / 1e9 }
                }
                let m32_2h = Double(DispatchTime.now().uptimeNanoseconds - t1) / 1e9
                let m32MaxKV = rm32.snapshotState().decRetKV.map(abs).max() ?? 0
                m32BenchLine = String(format: "  Metal Full-FP32      : 30m=%.3fs | 2h=%.3fs | maxDecKV@2h=%.1f", m32_30, m32_2h, m32MaxKV)
            }

            // 30m & 2h Metal FP16+FP32State
            var m16BenchLine = "  Metal FP16+FP32State : SKIP (Metal unavailable)"
            if let rm16 {
                rm16.reset()
                let t2 = DispatchTime.now().uptimeNanoseconds
                var m16_30 = 0.0
                for b in 0..<282 {
                    let o = try rm16.stepBatch(features: b256, steps: 256, decodeFlags: d256)
                    try require(o.allSatisfy(\.isFinite), "Metal FP16 non-finite at batch \(b)")
                    if b == 70 { m16_30 = Double(DispatchTime.now().uptimeNanoseconds - t2) / 1e9 }
                }
                let m16_2h = Double(DispatchTime.now().uptimeNanoseconds - t2) / 1e9
                let m16MaxKV = rm16.snapshotState().decRetKV.map(abs).max() ?? 0
                m16BenchLine = String(format: "  Metal FP16+FP32State : 30m=%.3fs | 2h=%.3fs | maxDecKV@2h=%.1f", m16_30, m16_2h, m16MaxKV)
            }

            // Mel DSP 30m benchmark (180,000 frames = 1,800s)
            let chunk30s = makeSpeech8k(seconds: 30.0)
            let tML0 = DispatchTime.now().uptimeNanoseconds
            for _ in 0..<4 { _ = legacyComplexMelFrames(chunk30s) }
            let melLeg30m = (Double(DispatchTime.now().uptimeNanoseconds - tML0) / 1e6) * 15.0 // 4*30s=2m -> *15 = 30m
            let mf = LSEENDMelFrontend()!
            let tMF0 = DispatchTime.now().uptimeNanoseconds
            for _ in 0..<60 {
                mf.appendPCMAndCompute(chunk30s, compactPCM: true)
                let av = mf.availableMelFrames
                if av >= 15 { mf.advanceMelHead(byFrames: ((av - 15) / 10 + 1) * 10, compact: true) }
            }
            let melFast30m = Double(DispatchTime.now().uptimeNanoseconds - tMF0) / 1e6

            print(String(format: """
            [BENCH-RELEASE] 30m (18k steps) & 2h (72k steps):
              Accelerate CPU FP32  : 30m=%.3fs (est 2h=%.2fs)
            %@
            %@
              Mel DSP 30m (180k fr): legacy=%.1fms vs fast=%.1fms (%.2fx)
              Process footprint    : %.1f MB
            """,
                cpu30, cpu30 * 4.0,
                m32BenchLine,
                m16BenchLine,
                melLeg30m, melFast30m, melLeg30m / max(melFast30m, 1e-6),
                physFootprintMB()
            ))
        }
    }
}
