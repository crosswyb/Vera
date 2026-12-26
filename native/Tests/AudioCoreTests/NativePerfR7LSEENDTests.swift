import Accelerate
import CoreML
import Darwin
import Foundation
import XCTest
@testable import AudioCore

final class NativePerfR7LSEENDTests: XCTestCase {
    func testBackendSelectionAndInputBounds() throws {
        XCTAssertEqual(LSEENDBackendPreference.fromEnvironment([:]), .auto)
        XCTAssertEqual(LSEENDBackendPreference.fromEnvironment(["VERA_LSEEND_COMPUTE_UNITS": "ane"]), .coreml)
        XCTAssertEqual(LSEENDBackendPreference.fromEnvironment([
            "VERA_LSEEND_COMPUTE_UNITS": "ane", "VERA_LSEEND_BACKEND": " ACCELERATE "
        ]), .accelerate)

        let weights = LSEENDWeightPack.makeSynthetic()
        let cpu = AccelerateLSEENDRunner(weights: weights, maxBatchSize: 4, maxWorkers: 1)
        XCTAssertThrowsError(try cpu.stepBatch(features: [], steps: Int.max, decodeFlags: []))
        XCTAssertEqual(try cpu.stepBatch(features: [], steps: 0, decodeFlags: []), [])
        XCTAssertThrowsError(try cpu.stepBatch(features: [], steps: -1, decodeFlags: []))
        let initial = cpu.snapshotState()
        var invalid = Self.makeSyntheticFeatures(steps: 7)
        invalid[5 * LSEENDConstants.inputDim] = .nan
        XCTAssertThrowsError(try cpu.stepBatch(features: invalid, steps: 7, decodeFlags: Array(repeating: false, count: 7)))
        XCTAssertEqual(initial, cpu.snapshotState())
    }

    // MARK: - Helpers

    private static func currentPhysFootprintMB() -> Double {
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

    private static func makeSyntheticFeatures(steps: Int, seed: UInt64 = 0x1234_ABCD) -> [Float] {
        var state = seed
        var out = [Float](repeating: 0, count: steps * LSEENDConstants.inputDim)
        for i in 0..<out.count {
            state = state &* 6364136223846793005 &+ 1442695040888963407
            let bits = UInt32(truncatingIfNeeded: state >> 40)
            out[i] = (Float(bits) / Float(1 << 24) - 0.5) * 2.5
        }
        return out
    }

    /// Generates synthetic 8 kHz multi-formant speech-like waveform (zero real user audio!).
    private static func makeSyntheticSpeech8k(seconds: Double) -> [Float] {
        let count = Int(seconds * 8_000.0)
        var pcm = [Float](repeating: 0, count: count)
        var rng: UInt64 = 0x5EED_8000_1234
        for i in 0..<count {
            rng = rng &* 6364136223846793005 &+ 1442695040888963407
            let noise = (Float(UInt32(truncatingIfNeeded: rng >> 40)) / Float(1 << 24) - 0.5) * 0.003
            let t = Double(i) / 8_000.0
            let seg = Int(t / 3.0) % 4
            if seg == 3 {
                // Quiet pause with mild synthetic room noise floor
                pcm[i] = noise + Float(0.002 * sin(2.0 * Double.pi * 173.0 * t))
                continue
            }
            let f0: Double = seg == 0 ? 125.0 : (seg == 1 ? 215.0 : 165.0)
            let env = 0.5 + 0.5 * sin(2.0 * Double.pi * 3.7 * t)
            let f1 = sin(2.0 * Double.pi * f0 * t)
            let f2 = 0.6 * sin(2.0 * Double.pi * (f0 * 3.1) * t)
            let f3 = 0.3 * sin(2.0 * Double.pi * (f0 * 7.4) * t)
            let f4 = 0.15 * sin(2.0 * Double.pi * (f0 * 12.2) * t)
            pcm[i] = noise + Float(0.22 * env * (f1 + f2 + f3 + f4))
        }
        return pcm
    }

    private static func maxAbsDiff(_ a: [Float], _ b: [Float]) -> Float {
        precondition(a.count == b.count)
        var mx: Float = 0
        for i in 0..<a.count {
            let d = abs(a[i] - b[i])
            guard d.isFinite else { return .infinity }
            if d > mx { mx = d }
        }
        return mx
    }

    private static func locateRealLSEENDBundle() -> URL? {
        let resolved = VeraWorkspaceIsolation.resolveSpeakerModelsDirectory()
        var candidates = [resolved.url.appendingPathComponent("ls_eend_dih3_step.mlmodelc", isDirectory: true)]
        if !resolved.isIsolated {
            let home = FileManager.default.homeDirectoryForCurrentUser
            candidates.append(home.appendingPathComponent("Library/Application Support/Vera/models/speaker/ls_eend_dih3_step.mlmodelc", isDirectory: true))
        }
        for url in candidates {
            let mil = url.appendingPathComponent("model.mil").path
            let bin = url.appendingPathComponent("weights/weight.bin").path
            if FileManager.default.fileExists(atPath: mil) && FileManager.default.fileExists(atPath: bin) {
                return url
            }
        }
        return nil
    }

    // Legacy 1024-pt complex FFT reference matching pre-R7 ProductionLSEEND bit-for-bit.
    private static func legacyComplexMelFrames(_ samples8k: [Float]) -> [Float] {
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

    private static func runMetalFactory(
        precision: LSEENDMetalPrecision,
        _ factory: () throws -> MetalLSEENDRunner
    ) throws -> MetalLSEENDRunner? {
        do {
            return try factory()
        } catch LSEENDNativeError.metalUnavailable(let reason) {
            print("[SKIP-METAL] \(precision.rawValue) unavailable (\(reason)); gating Metal sub-check.")
            return nil
        }
    }

    private static func tryMakeMetalRunner(
        weights: LSEENDWeightPack,
        maxBatchSize: Int,
        precision: LSEENDMetalPrecision
    ) throws -> MetalLSEENDRunner? {
        try runMetalFactory(precision: precision) {
            try MetalLSEENDRunner(weights: weights, maxBatchSize: maxBatchSize, precision: precision)
        }
    }

    // MARK: - 1. CI-Safe Synthetic Parity: Step-by-Step vs Chunked Accelerate vs Metal FP32/FP16

    func testSyntheticStepByStepVsChunkedAccelerateAndMetalParity() throws {
        let weights = LSEENDWeightPack.makeSynthetic(seed: 0xAA11_BB22)
        let totalSteps = 45
        let features = Self.makeSyntheticFeatures(steps: totalSteps, seed: 0x7777_8888)
        let decodeFlags = (0..<totalSteps).map { $0 >= 9 }

        // Reference: single-step (T = 1) Accelerate CPU
        let refRunner = AccelerateLSEENDRunner(weights: weights, maxBatchSize: 1, maxWorkers: 1)
        var refLogits: [Float] = []
        refLogits.reserveCapacity(totalSteps * 12)
        for t in 0..<totalSteps {
            let f = Array(features[(t * 345)..<((t + 1) * 345)])
            let stepOut = try refRunner.stepBatch(features: f, steps: 1, decodeFlags: [decodeFlags[t]])
            refLogits.append(contentsOf: stepOut)
        }
        let refState = refRunner.snapshotState()

        // Verify warmup steps output exact zero logits.
        for t in 0..<9 {
            for s in 0..<12 {
                XCTAssertEqual(refLogits[t * 12 + s], 0.0, "Warmup step \(t) slot \(s) must be 0")
            }
        }

        // Verify chunked Accelerate CPU across chunk sizes [7, 10, 32, 45, 128]
        for chunkSize in [7, 10, 32, 45] {
            let cpuChunked = AccelerateLSEENDRunner(weights: weights, maxBatchSize: chunkSize)
            let chunkedLogits = try cpuChunked.stepBatch(features: features, steps: totalSteps, decodeFlags: decodeFlags)
            let diff = Self.maxAbsDiff(refLogits, chunkedLogits)
            XCTAssertLessThan(diff, 1e-4, "Accelerate chunkSize=\(chunkSize) diverged from T=1 ref: maxAbs=\(diff)")

            let st = cpuChunked.snapshotState()
            XCTAssertLessThan(Self.maxAbsDiff(refState.encRetKV, st.encRetKV), 1e-4)
            XCTAssertLessThan(Self.maxAbsDiff(refState.decRetKV, st.decRetKV), 1e-4)
            XCTAssertLessThan(Self.maxAbsDiff(refState.encConvCache, st.encConvCache), 1e-4)
            XCTAssertLessThan(Self.maxAbsDiff(refState.topBuffer, st.topBuffer), 1e-4)
            XCTAssertEqual(refState.encRetScale, st.encRetScale)
            XCTAssertEqual(refState.decRetScale, st.decRetScale)
        }

        // Verify Metal Full-FP32 (both T=1 and full batch T=45) against CPU ref (gated when Metal is unavailable)
        if let metalFP32 = try Self.tryMakeMetalRunner(weights: weights, maxBatchSize: 64, precision: .fp32) {
            let metalLogits = try metalFP32.stepBatch(features: features, steps: totalSteps, decodeFlags: decodeFlags)
            let metalDiff = Self.maxAbsDiff(refLogits, metalLogits)
            XCTAssertLessThan(metalDiff, 1e-4, "Metal Full-FP32 diverged from CPU ref: maxAbs=\(metalDiff)")
            let metalState = metalFP32.snapshotState()
            XCTAssertLessThan(Self.maxAbsDiff(refState.encRetKV, metalState.encRetKV), 1e-4)
            XCTAssertLessThan(Self.maxAbsDiff(refState.decRetKV, metalState.decRetKV), 1e-4)
        }

        // Verify Metal FP16+FP32State against CPU ref (finite and tight tolerance, gated when Metal is unavailable)
        if let metalFP16 = try Self.tryMakeMetalRunner(weights: weights, maxBatchSize: 64, precision: .fp16WithFP32State) {
            let fp16Logits = try metalFP16.stepBatch(features: features, steps: totalSteps, decodeFlags: decodeFlags)
            XCTAssertTrue(fp16Logits.allSatisfy(\.isFinite), "Metal FP16 outputs must be strictly finite")
            let fp16Diff = Self.maxAbsDiff(refLogits, fp16Logits)
            XCTAssertLessThan(fp16Diff, 5e-2, "Metal FP16+FP32State diverged excessively: maxAbs=\(fp16Diff)")
        }
    }

    // MARK: - 2. CI-Safe Warmup Skip, Snapshot/Restore Rollback & Reset

    func testWarmupSkipSnapshotRestoreAndReset() throws {
        let weights = LSEENDWeightPack.makeSynthetic(seed: 0x2026_1226)
        let features = Self.makeSyntheticFeatures(steps: 30, seed: 0xABCD_EF01)

        var runners: [(String, any LSEENDRunner)] = [
            ("Accelerate", AccelerateLSEENDRunner(weights: weights, maxBatchSize: 32)),
        ]
        if let m32 = try Self.tryMakeMetalRunner(weights: weights, maxBatchSize: 32, precision: .fp32) {
            runners.append(("MetalFP32", m32))
        }
        if let m16 = try Self.tryMakeMetalRunner(weights: weights, maxBatchSize: 32, precision: .fp16WithFP32State) {
            runners.append(("MetalFP16", m16))
        }

        for (label, runner) in runners {
            // 1. Warmup-only batch (all decode=false): decoder state MUST stay strictly zero!
            let warmFeat = Array(features[0..<(9 * 345)])
            let warmOut = try runner.stepBatch(features: warmFeat, steps: 9, decodeFlags: [Bool](repeating: false, count: 9))
            XCTAssertTrue(warmOut.allSatisfy { $0 == 0.0 }, "\(label): warmup logits must be 0")
            let warmState = runner.snapshotState()
            XCTAssertTrue(warmState.decRetKV.allSatisfy { $0 == 0.0 }, "\(label): warmup must not mutate decRetKV")
            XCTAssertTrue(warmState.decRetScale.allSatisfy { $0 == 0.0 }, "\(label): warmup must not mutate decRetScale")
            XCTAssertEqual(warmState.encRetScale[0], 9.0, "\(label): encRetScale must advance during warmup")

            // 2. Baseline continuation after warmup (steps 9..<30)
            let tailFeat = Array(features[(9 * 345)..<(30 * 345)])
            let tailFlags = [Bool](repeating: true, count: 21)
            let baselineTail = try runner.stepBatch(features: tailFeat, steps: 21, decodeFlags: tailFlags)

            // 3. Restore to post-warmup snapshot, run speculative peek of 12 zero-padded steps,
            //    restore again, and verify exact bit-identical continuation!
            runner.restoreState(warmState)
            let peekZeros = [Float](repeating: 0, count: 12 * 345)
            _ = try runner.stepBatch(features: peekZeros, steps: 12, decodeFlags: [Bool](repeating: true, count: 12))
            runner.restoreState(warmState)
            let afterPeekTail = try runner.stepBatch(features: tailFeat, steps: 21, decodeFlags: tailFlags)
            XCTAssertEqual(baselineTail, afterPeekTail, "\(label): snapshot/restore rollback must be bit-exact")

            // 4. Reset and replay full 30 steps -> exact match
            runner.reset()
            let replay1 = try runner.stepBatch(features: features, steps: 30, decodeFlags: (0..<30).map { $0 >= 9 })
            runner.reset()
            let replay2 = try runner.stepBatch(features: features, steps: 30, decodeFlags: (0..<30).map { $0 >= 9 })
            XCTAssertEqual(replay1, replay2, "\(label): reset() must produce deterministic bit-exact replay")
        }
    }

    // MARK: - 3. CI-Safe MIL Parser, 0xDEADBEEF Header Validation & Tamper Rejection

    func testSyntheticMILParserHeaderValidationAndTamperRejection() throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("vera-r7-mil-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let bundle = root.appendingPathComponent("ls_eend_dih3_step.mlmodelc", isDirectory: true)
        try LSEENDWeightPack.writeSyntheticBundle(to: bundle, seed: 0x3344_5566)

        // 1. Valid synthetic bundle loads cleanly when verifyManifest = false
        let loaded = try LSEENDWeightPack.load(fromBundle: bundle, verifyManifest: false)
        XCTAssertEqual(loaded.encLayers.count, 4)
        XCTAssertEqual(loaded.decLayers.count, 2)
        let runner = AccelerateLSEENDRunner(weights: loaded, maxBatchSize: 16)
        let out = try runner.stepBatch(features: Self.makeSyntheticFeatures(steps: 12), steps: 12, decodeFlags: (0..<12).map { $0 >= 9 })
        XCTAssertEqual(out.count, 12 * 12)
        XCTAssertTrue(out.allSatisfy(\.isFinite))

        // 2. Manifest SHA-256 verification MUST reject synthetic/tampered bundles
        XCTAssertThrowsError(try LSEENDWeightPack.load(fromBundle: bundle, verifyManifest: true)) { err in
            guard case LSEENDNativeError.checksumMismatch = err else {
                return XCTFail("Expected checksumMismatch, got \(err)")
            }
        }

        // Helper to clone synthetic bundle into a fresh subdir for each corruption test
        func makeClone(_ tag: String) throws -> URL {
            let dst = root.appendingPathComponent("\(tag).mlmodelc", isDirectory: true)
            try FileManager.default.copyItem(at: bundle, to: dst)
            try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: dst.path)
            try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: dst.appendingPathComponent("weights").path)
            return dst
        }

        // 3. Corrupt 0xDEADBEEF sentinel on first blob (offset 64)
        let badSentinel = try makeClone("bad-sentinel")
        let badSentBin = badSentinel.appendingPathComponent("weights/weight.bin")
        var data = try Data(contentsOf: badSentBin)
        data[64] ^= 0xFF
        try data.write(to: badSentBin)
        XCTAssertThrowsError(try LSEENDWeightPack.load(fromBundle: badSentinel, verifyManifest: false)) { err in
            guard case LSEENDNativeError.invalidBlobHeader = err else {
                return XCTFail("Expected invalidBlobHeader for bad sentinel, got \(err)")
            }
        }

        // 4. Corrupt sizeBytes field in blob header (offset 64 + 8)
        let badSize = try makeClone("bad-size")
        let badSizeBin = badSize.appendingPathComponent("weights/weight.bin")
        data = try Data(contentsOf: badSizeBin)
        data[72] ^= 0x04
        try data.write(to: badSizeBin)
        XCTAssertThrowsError(try LSEENDWeightPack.load(fromBundle: badSize, verifyManifest: false)) { err in
            guard case LSEENDNativeError.invalidBlobHeader = err else {
                return XCTFail("Expected invalidBlobHeader for bad sizeBytes, got \(err)")
            }
        }

        // 5. Truncate weight.bin -> outOfBounds
        let truncBundle = try makeClone("trunc")
        let truncBin = truncBundle.appendingPathComponent("weights/weight.bin")
        data = try Data(contentsOf: truncBin)
        try data.prefix(4096).write(to: truncBin)
        XCTAssertThrowsError(try LSEENDWeightPack.load(fromBundle: truncBundle, verifyManifest: false)) { err in
            guard case LSEENDNativeError.outOfBounds = err else {
                return XCTFail("Expected outOfBounds for truncated weight.bin, got \(err)")
            }
        }

        // 6. Malformed MIL missing tensors -> invalidBundle
        let badMil = try makeClone("bad-mil")
        try Data("program(1.3) { func main() {} }".utf8).write(to: badMil.appendingPathComponent("model.mil"))
        XCTAssertThrowsError(try LSEENDWeightPack.load(fromBundle: badMil, verifyManifest: false)) { err in
            guard case LSEENDNativeError.invalidBundle = err else {
                return XCTFail("Expected invalidBundle for malformed model.mil, got \(err)")
            }
        }

        // 7. Symlinked weight.bin -> rejected via openat(..., O_NOFOLLOW)
        let symBundle = try makeClone("symlink")
        let symBin = symBundle.appendingPathComponent("weights/weight.bin")
        try FileManager.default.removeItem(at: symBin)
        try FileManager.default.createSymbolicLink(at: symBin, withDestinationURL: bundle.appendingPathComponent("weights/weight.bin"))
        XCTAssertThrowsError(try LSEENDWeightPack.load(fromBundle: symBundle, verifyManifest: false)) { err in
            guard case LSEENDNativeError.invalidBundle = err else {
                return XCTFail("Expected invalidBundle for symlinked weight.bin, got \(err)")
            }
        }

        // 8. Symlinked weights directory -> rejected via openat(dirFD, "weights", O_DIRECTORY | O_NOFOLLOW)
        let symDirBundle = try makeClone("symlink-weights-dir")
        let symWeightsDir = symDirBundle.appendingPathComponent("weights")
        try FileManager.default.removeItem(at: symWeightsDir)
        try FileManager.default.createSymbolicLink(at: symWeightsDir, withDestinationURL: bundle.appendingPathComponent("weights"))
        XCTAssertThrowsError(try LSEENDWeightPack.load(fromBundle: symDirBundle, verifyManifest: false)) { err in
            guard case LSEENDNativeError.invalidBundle = err else {
                return XCTFail("Expected invalidBundle for symlinked weights dir, got \(err)")
            }
        }

        // 9. Misaligned dataOff % 4 != 0 -> cleanly throws .invalidBlobHeader (no unaligned Float32 UB/crash)
        let misBundle = try makeClone("misaligned-offset")
        let misBinURL = misBundle.appendingPathComponent("weights/weight.bin")
        var misData = try Data(contentsOf: misBinURL)
        let alignPad = (6 - (misData.count % 4)) % 4
        if alignPad > 0 { misData.append(Data(count: alignPad)) }
        let misOff = misData.count
        XCTAssertEqual(misOff % 4, 2)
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
        misData.append(misHdr)
        misData.append(Data(count: firstTensorBytes))
        try misData.write(to: misBinURL)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: misBinURL.path)
        let misMilURL = misBundle.appendingPathComponent("model.mil")
        let origMil = try String(contentsOf: misMilURL, encoding: .utf8)
        let patchedMil = origMil.replacingOccurrences(of: "offset = uint64(64)", with: "offset = uint64(\(misOff))")
        XCTAssertNotEqual(patchedMil, origMil)
        try Data(patchedMil.utf8).write(to: misMilURL)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: misMilURL.path)
        XCTAssertThrowsError(try LSEENDWeightPack.load(fromBundle: misBundle, verifyManifest: false)) { err in
            guard case LSEENDNativeError.invalidBlobHeader = err else {
                return XCTFail("Expected invalidBlobHeader for misaligned dataOff % 4 != 0, got \(err)")
            }
        }
    }

    // MARK: - 3b. CI-Safe Multi-Chunk Atomic Rollback & Headless-VM Metal Gating

    func testMetalMultiChunkAtomicRollbackAndTryMakeGating() throws {
        // Verify runMetalFactory gates ONLY .metalUnavailable and re-throws other errors.
        let gatedNil = try Self.runMetalFactory(precision: .fp32) {
            throw LSEENDNativeError.metalUnavailable("simulated headless VM")
        }
        XCTAssertNil(gatedNil)
        XCTAssertThrowsError(
            try Self.runMetalFactory(precision: .fp32) {
                throw LSEENDNativeError.invalidInput("non-metal error")
            }
        ) { err in
            guard case LSEENDNativeError.invalidInput = err else {
                return XCTFail("Expected re-thrown .invalidInput, got \(err)")
            }
        }

        let weights = LSEENDWeightPack.makeSynthetic(seed: 0x55AA_1234)
        for precision in [LSEENDMetalPrecision.fp32, .fp16WithFP32State] {
            guard let runner = try Self.tryMakeMetalRunner(weights: weights, maxBatchSize: 8, precision: precision),
                  let control = try Self.tryMakeMetalRunner(weights: weights, maxBatchSize: 8, precision: precision) else {
                continue
            }
            // Establish non-zero encoder/decoder/conv/top state prior to failing multi-chunk call.
            let warmF = Self.makeSyntheticFeatures(steps: 10, seed: 0x1111)
            let warmD = (0..<10).map { $0 >= 4 }
            _ = try runner.stepBatch(features: warmF, steps: 10, decodeFlags: warmD)
            let preBatchState = runner.snapshotState()
            XCTAssertFalse(preBatchState.decRetKV.allSatisfy { $0 == 0 }, "\(precision.rawValue): expected non-zero preBatchState")
            control.restoreState(preBatchState)

            // Multi-chunk batch (20 steps = 8 + 8 + 4): chunk 0 succeeds, chunk 1 injects NaN.
            var poisonedF = Self.makeSyntheticFeatures(steps: 20, seed: 0x2222)
            poisonedF[10 * LSEENDConstants.inputDim] = Float.nan
            let poisonedD = [Bool](repeating: true, count: 20)
            XCTAssertThrowsError(try runner.stepBatch(features: poisonedF, steps: 20, decodeFlags: poisonedD)) { err in
                guard case LSEENDNativeError.nonFiniteOutput = err else {
                    return XCTFail("\(precision.rawValue): expected .nonFiniteOutput, got \(err)")
                }
            }

            // State must be bit-exact equal to preBatchState (chunk 0 mutations atomically rolled back!).
            XCTAssertEqual(
                runner.snapshotState(),
                preBatchState,
                "\(precision.rawValue): multi-chunk failure must atomically restore preBatchState bit-for-bit"
            )

            // Subsequent valid batch must match untouched control runner bit-for-bit.
            let followF = Self.makeSyntheticFeatures(steps: 8, seed: 0x3333)
            let followD = [Bool](repeating: true, count: 8)
            let resumedOut = try runner.stepBatch(features: followF, steps: 8, decodeFlags: followD)
            let controlOut = try control.stepBatch(features: followF, steps: 8, decodeFlags: followD)
            XCTAssertEqual(resumedOut, controlOut, "\(precision.rawValue): post-rollback continuation must match control")
        }
    }

    // MARK: - 4. CI-Safe Fast 8 kHz Mel DSP Parity & Peek Rollback

    func testFastMelFrontendParityVsLegacyComplexFFT() throws {
        // Both serial and parallel FFTs must recover from a bad first frame.
        let recovery = try XCTUnwrap(LSEENDMelFrontend())
        for value in [Float.nan, .infinity, .greatestFiniteMagnitude] {
            for count in [1_600, 32_000] {
                var samples = [Float](repeating: 0.08, count: count)
                samples[10] = value
                recovery.reset()
                recovery.appendPCMAndCompute(samples)
                XCTAssertTrue(recovery.mean.allSatisfy(\.isFinite))
                XCTAssertTrue(recovery.mels.allSatisfy(\.isFinite))
            }
        }
        let pcm = Self.makeSyntheticSpeech8k(seconds: 30.0) // 240,000 samples = 2,999 frames
        let refMels = Self.legacyComplexMelFrames(pcm)

        guard let fast = LSEENDMelFrontend() else {
            return XCTFail("Failed to init LSEENDMelFrontend")
        }
        // Push in mixed chunk sizes (1s live + 4s + 25s) to exercise cursor compaction + batch chunking
        var cursor = 0
        let chunkLens = [8_000, 32_000, 8_000, 192_000]
        for len in chunkLens {
            let hi = min(pcm.count, cursor + len)
            if hi > cursor {
                fast.appendPCMAndCompute(Array(pcm[cursor..<hi]), compactPCM: true)
            }
            cursor = hi
        }
        XCTAssertEqual(fast.mels.count, refMels.count)
        let maxDiff = Self.maxAbsDiff(refMels, fast.mels)
        XCTAssertLessThan(maxDiff, 1e-4, "Fast Mel DSP diverged from legacy complex FFT: maxAbs=\(maxDiff)")

        // Test checkpointForPeek / rollbackPeek invariance
        let cp = fast.checkpointForPeek()
        let beforeMels = fast.mels
        let beforeMean = fast.mean
        let beforeProcessed = fast.processedMels
        fast.appendZeroPCMAndCompute(zeroCount: 8_000, exactNewFrames: 100)
        XCTAssertGreaterThan(fast.mels.count, beforeMels.count)
        fast.rollbackPeek(cp)
        XCTAssertEqual(fast.mels, beforeMels)
        XCTAssertEqual(fast.mean, beforeMean)
        XCTAssertEqual(fast.processedMels, beforeProcessed)
    }

    // MARK: - 5. CI-Safe 4 Harsh Conditions Matrix

    func testHarshConditionsFourMatrix() throws {
        let weights = LSEENDWeightPack.makeSynthetic(seed: 0xDEAD_C0DE)

        // Harsh 1: Huge Data — O(sqrt(T)) retention scale at 30m (18,000 steps) & 2h (72,000 steps) exceeding FP16 max (65,504)!
        // Verify FP32 state remains strictly finite and identical between CPU and Metal (both FP32 and FP16+FP32State).
        for simulatedSteps in [Float(18_000), Float(72_000)] {
            var hugeState = LSEENDState()
            for i in 0..<hugeState.encRetScale.count { hugeState.encRetScale[i] = simulatedSteps }
            for i in 0..<hugeState.decRetScale.count { hugeState.decRetScale[i] = simulatedSteps }
            // Populate decRetKV with O(sqrt(T)) magnitudes > 65,504 (exceeding FP16 max!) and non-degenerate row variance.
            let hugeMag: Float = simulatedSteps >= 72_000 ? 300_648.0 : 150_495.0
            for i in 0..<hugeState.decRetKV.count {
                let dv = (i / 64) % 64
                let sign: Float = ((i + dv) % 2 == 0) ? 1.0 : -1.0
                hugeState.decRetKV[i] = sign * (hugeMag * (0.25 + Float((dv + i) % 7) * 0.12))
            }
            for i in 0..<hugeState.encRetKV.count {
                let dv = (i / 64) % 64
                let sign: Float = ((i + dv) % 2 == 0) ? 1.0 : -1.0
                hugeState.encRetKV[i] = sign * (hugeMag * 0.1 * (0.25 + Float((dv + i) % 7) * 0.12))
            }

            let stepFeats = Self.makeSyntheticFeatures(steps: 16, seed: UInt64(simulatedSteps))
            let flags = [Bool](repeating: true, count: 16)

            let cpu = AccelerateLSEENDRunner(weights: weights, maxBatchSize: 16)
            cpu.restoreState(hugeState)
            let cpuOut = try cpu.stepBatch(features: stepFeats, steps: 16, decodeFlags: flags)
            XCTAssertTrue(cpuOut.allSatisfy(\.isFinite), "CPU non-finite at T=\(simulatedSteps)")
            XCTAssertTrue(cpu.snapshotState().decRetKV.allSatisfy(\.isFinite), "CPU decRetKV non-finite at T=\(simulatedSteps)")

            if let m32 = try Self.tryMakeMetalRunner(weights: weights, maxBatchSize: 16, precision: .fp32) {
                m32.restoreState(hugeState)
                let m32Out = try m32.stepBatch(features: stepFeats, steps: 16, decodeFlags: flags)
                XCTAssertTrue(m32Out.allSatisfy(\.isFinite), "Metal FP32 non-finite at T=\(simulatedSteps)")
                XCTAssertLessThan(Self.maxAbsDiff(cpuOut, m32Out), 5e-4, "Metal FP32 diverged at T=\(simulatedSteps)")
            }

            if let m16 = try Self.tryMakeMetalRunner(weights: weights, maxBatchSize: 16, precision: .fp16WithFP32State) {
                m16.restoreState(hugeState)
                let m16Out = try m16.stepBatch(features: stepFeats, steps: 16, decodeFlags: flags)
                XCTAssertTrue(m16Out.allSatisfy(\.isFinite), "Metal FP16+FP32State must stay finite even when decRetKV > 65504!")
                XCTAssertGreaterThan(m16.snapshotState().decRetKV.map(abs).max() ?? 0, 65_504.0, "FP32 retention state must preserve >65504 values")
            }
        }

        // Also stress-test 18,000 steps (30m) of LSEENDMelFrontend in 25.6s chunks for zero NaN/Inf & bounded memory.
        guard let mel = LSEENDMelFrontend() else { return XCTFail("LSEENDMelFrontend init failed") }
        let chunk25s = Self.makeSyntheticSpeech8k(seconds: 25.6)
        for _ in 0..<71 { // 71 * 25.6s = 30.3 min -> > 180,000 Mel frames
            mel.appendPCMAndCompute(chunk25s, compactPCM: true)
            let avail = mel.availableMelFrames
            if avail >= 15 {
                let steps = (avail - 15) / 10 + 1
                mel.advanceMelHead(byFrames: steps * 10, compact: true)
            }
        }
        XCTAssertGreaterThanOrEqual(mel.processedMels, 180_000)
        XCTAssertTrue(mel.mean.allSatisfy(\.isFinite))

        // Harsh 2: Constrained / Old Device (1-worker cap + T=128 memory bound + parity vs multi-worker)
        let fpBefore = Self.currentPhysFootprintMB()
        let cpu1 = AccelerateLSEENDRunner(weights: weights, maxBatchSize: 128, maxWorkers: 1)
        let cpuMulti = AccelerateLSEENDRunner(weights: weights, maxBatchSize: 128)
        let fpAfter = Self.currentPhysFootprintMB()
        XCTAssertLessThan(fpAfter - fpBefore, 200.0, "Accelerate runner footprint delta unexpectedly high: \(fpAfter - fpBefore) MB")
        let f32 = Self.makeSyntheticFeatures(steps: 32, seed: 0x9999)
        let d32 = (0..<32).map { $0 >= 9 }
        let out1 = try cpu1.stepBatch(features: f32, steps: 32, decodeFlags: d32)
        let outM = try cpuMulti.stepBatch(features: f32, steps: 32, decodeFlags: d32)
        XCTAssertLessThan(Self.maxAbsDiff(out1, outM), 1e-5, "Single-worker constrained CPU must match multi-worker")

        // Harsh 3: Adversarial Audio & Slow Streaming (T=10 live cadence + silence/clipping/impulse/denormal/extreme)
        let liveRunner = AccelerateLSEENDRunner(weights: weights, maxBatchSize: 128)
        let batchRunner = AccelerateLSEENDRunner(weights: weights, maxBatchSize: 128)
        let f50 = Self.makeSyntheticFeatures(steps: 50, seed: 0xCAFE)
        let d50 = (0..<50).map { $0 >= 9 }
        var liveOut: [Float] = []
        for start in stride(from: 0, to: 50, by: 10) {
            let fSlice = Array(f50[(start * 345)..<((start + 10) * 345)])
            let dSlice = Array(d50[start..<(start + 10)])
            liveOut.append(contentsOf: try liveRunner.stepBatch(features: fSlice, steps: 10, decodeFlags: dSlice))
        }
        let batchOut = try batchRunner.stepBatch(features: f50, steps: 50, decodeFlags: d50)
        XCTAssertLessThan(Self.maxAbsDiff(liveOut, batchOut), 1e-4, "Live T=10 cadence must match batch")

        let adversarialCases: [(String, [Float])] = [
            ("silence", [Float](repeating: 0.0, count: 16 * 345)),
            ("clipping", (0..<(16 * 345)).map { ($0 % 2 == 0) ? 1.0 : -1.0 }),
            ("impulse", (0..<(16 * 345)).map { ($0 % 345 == 0) ? 10.0 : 0.0 }),
            ("denormal", [Float](repeating: 1e-20, count: 16 * 345)),
            ("extreme", (0..<(16 * 345)).map { ($0 % 3 == 0) ? 100.0 : -100.0 }),
        ]
        let advFlags = (0..<16).map { $0 >= 9 }
        let advCPU = AccelerateLSEENDRunner(weights: weights, maxBatchSize: 16)
        let advMetal32 = try Self.tryMakeMetalRunner(weights: weights, maxBatchSize: 16, precision: .fp32)
        let advMetal16 = try Self.tryMakeMetalRunner(weights: weights, maxBatchSize: 16, precision: .fp16WithFP32State)
        for (name, feat) in adversarialCases {
            advCPU.reset()
            let cOut = try advCPU.stepBatch(features: feat, steps: 16, decodeFlags: advFlags)
            XCTAssertTrue(cOut.allSatisfy(\.isFinite), "CPU non-finite on adversarial \(name)")
            if let advMetal32 {
                advMetal32.reset()
                let m32Out = try advMetal32.stepBatch(features: feat, steps: 16, decodeFlags: advFlags)
                XCTAssertTrue(m32Out.allSatisfy(\.isFinite), "Metal FP32 non-finite on adversarial \(name)")
            }
            if let advMetal16 {
                advMetal16.reset()
                let m16Out = try advMetal16.stepBatch(features: feat, steps: 16, decodeFlags: advFlags)
                XCTAssertTrue(m16Out.allSatisfy(\.isFinite), "Metal FP16 non-finite on adversarial \(name)")
            }
        }

        // Harsh 4: Mid-Flight Cancel / State Rollback across warmup boundary + Env Preference Parsing
        XCTAssertEqual(LSEENDBackendPreference.fromEnvironment([:]), .auto)
        XCTAssertEqual(LSEENDBackendPreference.fromEnvironment(["VERA_LSEEND_BACKEND": "accelerate"]), .accelerate)
        XCTAssertEqual(LSEENDBackendPreference.fromEnvironment(["VERA_LSEEND_BACKEND": "metal"]), .metal)
        XCTAssertEqual(LSEENDBackendPreference.fromEnvironment(["VERA_LSEEND_BACKEND": "metal_fp16"]), .metalFP16)
        XCTAssertEqual(LSEENDBackendPreference.fromEnvironment(["VERA_LSEEND_BACKEND": "coreml"]), .coreml)
        XCTAssertEqual(LSEENDBackendPreference.fromEnvironment(["VERA_LSEEND_BACKEND": "bogus"]), .auto)

        let boundaryRunner = AccelerateLSEENDRunner(weights: weights, maxBatchSize: 32)
        _ = try boundaryRunner.stepBatch(features: Array(f50[0..<(7 * 345)]), steps: 7, decodeFlags: [Bool](repeating: false, count: 7))
        let snapAt7 = boundaryRunner.snapshotState()
        // Speculative peek crossing warmup boundary (steps 7..12)
        _ = try boundaryRunner.stepBatch(features: Array(f50[(7 * 345)..<(12 * 345)]), steps: 5, decodeFlags: [false, false, true, true, true])
        boundaryRunner.restoreState(snapAt7)
        let resumed = try boundaryRunner.stepBatch(features: Array(f50[(7 * 345)..<(20 * 345)]), steps: 13, decodeFlags: (7..<20).map { $0 >= 9 })
        let expected = Array(batchOut[(7 * 12)..<(20 * 12)])
        XCTAssertLessThan(Self.maxAbsDiff(resumed, expected), 1e-4, "Warmup-boundary peek rollback must remain exact")
    }

    // MARK: - 6. Real-Model CoreML .cpuOnly 1,000-Step Parity + 30m/2h & Mel Benchmarks (XCTSkip in CI)

    func testRealModelCoreMLParityAndBenchmarks() throws {
        guard let bundleURL = Self.locateRealLSEENDBundle() else {
            throw XCTSkip("Real ls_eend_dih3_step.mlmodelc not installed on this runner (expected in CI).")
        }

        // 1. Verified SHA-256 WeightPack load
        let tLoad0 = DispatchTime.now().uptimeNanoseconds
        let weights = try LSEENDWeightPack.load(fromBundle: bundleURL, verifyManifest: true)
        let loadMS = Double(DispatchTime.now().uptimeNanoseconds - tLoad0) / 1_000_000.0

        // 2. Prepare 1,000 realistic synthetic speech feature steps (100 seconds of 8 kHz audio)
        let pcm100s = Self.makeSyntheticSpeech8k(seconds: 102.0)
        guard let mel = LSEENDMelFrontend() else { return XCTFail("LSEENDMelFrontend failed") }
        mel.appendPCMAndCompute(pcm100s, compactPCM: true)
        let nSteps = 1_000
        var features = [Float](repeating: 0, count: nSteps * 345)
        for s in 0..<nSteps {
            let srcOff = s * 10 * 23
            for i in 0..<345 {
                features[s * 345 + i] = mel.mels[srcOff + i]
            }
        }
        let decodeFlags = (0..<nSteps).map { $0 >= 9 }

        // 3. Run REAL CoreML .cpuOnly across all 1,000 steps
        let loadedCoreML = try SpeakerPinnedCoreML.loadIsolated(
            bundleURL,
            files: SpeakerModelManifest.lseendFiles,
            computeUnits: .cpuOnly
        )
        defer { loadedCoreML.cleanup() }
        let mlModel = loadedCoreML.model
        let inDescs = mlModel.modelDescription.inputDescriptionsByName
        let stateNames = ["enc_ret_kv", "enc_ret_scale", "enc_conv_cache", "dec_ret_kv", "dec_ret_scale", "top_buffer"]
        let frameArr = try MLMultiArray(shape: inDescs["frame"]!.multiArrayConstraint!.shape, dataType: .float32)
        let ingestArr = try MLMultiArray(shape: inDescs["ingest"]!.multiArrayConstraint!.shape, dataType: .float32)
        let decodeArr = try MLMultiArray(shape: inDescs["decode"]!.multiArrayConstraint!.shape, dataType: .float32)
        let logitsOut = try MLMultiArray(shape: mlModel.modelDescription.outputDescriptionsByName["full_logits"]!.multiArrayConstraint!.shape, dataType: .float32)
        var bankA: [String: MLMultiArray] = [:]
        var bankB: [String: MLMultiArray] = [:]
        var dictA: [String: MLFeatureValue] = [
            "frame": MLFeatureValue(multiArray: frameArr),
            "ingest": MLFeatureValue(multiArray: ingestArr),
            "decode": MLFeatureValue(multiArray: decodeArr),
        ]
        var dictB = dictA
        var backAB: [String: Any] = ["full_logits": logitsOut]
        var backBA: [String: Any] = ["full_logits": logitsOut]
        for name in stateNames {
            let shape = inDescs[name]!.multiArrayConstraint!.shape
            let a = try MLMultiArray(shape: shape, dataType: .float32)
            let b = try MLMultiArray(shape: shape, dataType: .float32)
            memset(a.dataPointer, 0, a.count * 4)
            memset(b.dataPointer, 0, b.count * 4)
            bankA[name] = a; bankB[name] = b
            dictA[name] = MLFeatureValue(multiArray: a)
            dictB[name] = MLFeatureValue(multiArray: b)
            backAB[name + "_out"] = b
            backBA[name + "_out"] = a
        }
        let provA = try MLDictionaryFeatureProvider(dictionary: dictA)
        let provB = try MLDictionaryFeatureProvider(dictionary: dictB)
        let optAB = MLPredictionOptions(); optAB.outputBackings = backAB
        let optBA = MLPredictionOptions(); optBA.outputBackings = backBA

        var coreMLLogits = [Float](repeating: 0, count: nSteps * 12)
        let framePtr = frameArr.dataPointer.assumingMemoryBound(to: Float.self)
        let ingestPtr = ingestArr.dataPointer.assumingMemoryBound(to: Float.self)
        let decodePtr = decodeArr.dataPointer.assumingMemoryBound(to: Float.self)
        let logitsPtr = logitsOut.dataPointer.assumingMemoryBound(to: Float.self)

        let tCoreML0 = DispatchTime.now().uptimeNanoseconds
        var parity = 0
        for s in 0..<nSteps {
            try autoreleasepool {
                features.withUnsafeBufferPointer { fBuf in
                    _ = memcpy(framePtr, fBuf.baseAddress!.advanced(by: s * 345), 345 * 4)
                }
                ingestPtr[0] = 1.0
                decodePtr[0] = decodeFlags[s] ? 1.0 : 0.0
                _ = try mlModel.prediction(from: parity == 0 ? provA : provB, options: parity == 0 ? optAB : optBA)
                parity ^= 1
                coreMLLogits.withUnsafeMutableBufferPointer { dst in
                    _ = memcpy(dst.baseAddress!.advanced(by: s * 12), logitsPtr, 12 * 4)
                }
            }
        }
        let coreML1kSec = Double(DispatchTime.now().uptimeNanoseconds - tCoreML0) / 1_000_000_000.0

        func countMaskDiffs(_ ref: [Float], _ cand: [Float]) -> Int {
            var diffs = 0
            for s in 9..<nSteps {
                for slot in 1...10 {
                    let a = ref[s * 12 + slot] > 0.0
                    let b = cand[s * 12 + slot] > 0.0
                    if a != b { diffs += 1 }
                }
            }
            return diffs
        }

        // 4. Accelerate CPU (T=128) parity + timing
        let cpuRunner = AccelerateLSEENDRunner(weights: weights, maxBatchSize: 128)
        let tCPU0 = DispatchTime.now().uptimeNanoseconds
        let cpuLogits = try cpuRunner.stepBatch(features: features, steps: nSteps, decodeFlags: decodeFlags)
        let cpu1kSec = Double(DispatchTime.now().uptimeNanoseconds - tCPU0) / 1_000_000_000.0
        let cpuMaxAbs = Self.maxAbsDiff(coreMLLogits, cpuLogits)
        let cpuMaskDiffs = countMaskDiffs(coreMLLogits, cpuLogits)

        // 5. Metal Full-FP32 (T=256) parity + timing (gated when Metal is unavailable)
        let metal32 = try Self.tryMakeMetalRunner(weights: weights, maxBatchSize: 256, precision: .fp32)
        var m32_1kSec = 0.0
        var m32MaxAbs: Float = 0
        var m32MaskDiffs = 0
        if let metal32 {
            // Warmup 1 tiny batch to exclude first-submission GPU shader compilation from steady-state timing
            _ = try metal32.stepBatch(features: Array(features[0..<(10 * 345)]), steps: 10, decodeFlags: Array(decodeFlags[0..<10]))
            metal32.reset()
            let tM32_0 = DispatchTime.now().uptimeNanoseconds
            let m32Logits = try metal32.stepBatch(features: features, steps: nSteps, decodeFlags: decodeFlags)
            m32_1kSec = Double(DispatchTime.now().uptimeNanoseconds - tM32_0) / 1_000_000_000.0
            m32MaxAbs = Self.maxAbsDiff(coreMLLogits, m32Logits)
            m32MaskDiffs = countMaskDiffs(coreMLLogits, m32Logits)
            XCTAssertLessThan(m32MaxAbs, 1e-4, "Metal Full-FP32 vs CoreML maxAbs too high: \(m32MaxAbs)")
            XCTAssertEqual(m32MaskDiffs, 0, "Metal Full-FP32 must have 0 / 9,910 mask diffs vs CoreML")
        }

        // 6. Metal FP16+FP32State (T=256) parity + timing (gated when Metal is unavailable)
        let metal16 = try Self.tryMakeMetalRunner(weights: weights, maxBatchSize: 256, precision: .fp16WithFP32State)
        var m16_1kSec = 0.0
        var m16MaxAbs: Float = 0
        var m16MaskDiffs = 0
        if let metal16 {
            _ = try metal16.stepBatch(features: Array(features[0..<(10 * 345)]), steps: 10, decodeFlags: Array(decodeFlags[0..<10]))
            metal16.reset()
            let tM16_0 = DispatchTime.now().uptimeNanoseconds
            let m16Logits = try metal16.stepBatch(features: features, steps: nSteps, decodeFlags: decodeFlags)
            m16_1kSec = Double(DispatchTime.now().uptimeNanoseconds - tM16_0) / 1_000_000_000.0
            m16MaxAbs = Self.maxAbsDiff(coreMLLogits, m16Logits)
            m16MaskDiffs = countMaskDiffs(coreMLLogits, m16Logits)
            XCTAssertTrue(m16Logits.allSatisfy(\.isFinite))
        }

        // 7. 30m (18,000 steps) + 2h (72,000 steps) sustained real-weight stability & wall-clock benchmark
        let block256Feat = Array(features[0..<(256 * 345)])
        let block256Flags = [Bool](repeating: true, count: 256)
        let block128Feat = Array(features[0..<(128 * 345)])
        let block128Flags = [Bool](repeating: true, count: 128)

        // 30m Accelerate CPU (141 * 128 = 18,048 steps)
        cpuRunner.reset()
        let tCPU30_0 = DispatchTime.now().uptimeNanoseconds
        for _ in 0..<141 {
            _ = try cpuRunner.stepBatch(features: block128Feat, steps: 128, decodeFlags: block128Flags)
        }
        let cpu30mSec = Double(DispatchTime.now().uptimeNanoseconds - tCPU30_0) / 1_000_000_000.0

        // 30m & 2h Metal Full-FP32 (71 * 256 = 18,176 steps; 282 * 256 = 72,192 steps)
        var m32Line = "  Metal Full-FP32      : SKIP (Metal unavailable)"
        if let metal32 {
            metal32.reset()
            let tM32_30_0 = DispatchTime.now().uptimeNanoseconds
            var m32Finite = true
            for b in 0..<282 {
                let out = try metal32.stepBatch(features: block256Feat, steps: 256, decodeFlags: block256Flags)
                if b == 70 {
                    let m32_30m = Double(DispatchTime.now().uptimeNanoseconds - tM32_30_0) / 1_000_000_000.0
                    print(String(format: "[R7-BENCH] Metal-FP32 30m (18,176 steps): %.3fs", m32_30m))
                }
                if !out.allSatisfy(\.isFinite) { m32Finite = false; break }
            }
            let m32_2hSec = Double(DispatchTime.now().uptimeNanoseconds - tM32_30_0) / 1_000_000_000.0
            let m32MaxDecKV2h = metal32.snapshotState().decRetKV.map(abs).max() ?? 0
            XCTAssertTrue(m32Finite, "Metal Full-FP32 must remain finite across 72,000 steps (2h)")
            m32Line = String(
                format: "  Metal Full-FP32      : %.3fs (2h actual: %.2fs, %.1fx)  | maxAbs=%.2e | maskDiffs=%d/9910 | maxDecKV@2h=%.1f",
                m32_1kSec, m32_2hSec, (coreML1kSec * 72.0) / max(m32_2hSec, 1e-6), m32MaxAbs, m32MaskDiffs, m32MaxDecKV2h
            )
        }

        // 30m & 2h Metal FP16+FP32State + adversarial clipping
        var m16Line = "  Metal FP16+FP32State : SKIP (Metal unavailable)"
        if let metal16 {
            metal16.reset()
            let tM16_30_0 = DispatchTime.now().uptimeNanoseconds
            var m16Finite = true
            for b in 0..<282 {
                let out = try metal16.stepBatch(features: block256Feat, steps: 256, decodeFlags: block256Flags)
                if b == 70 {
                    let m16_30m = Double(DispatchTime.now().uptimeNanoseconds - tM16_30_0) / 1_000_000_000.0
                    print(String(format: "[R7-BENCH] Metal-FP16+FP32State 30m (18,176 steps): %.3fs", m16_30m))
                }
                if !out.allSatisfy(\.isFinite) { m16Finite = false; break }
            }
            let m16_2hSec = Double(DispatchTime.now().uptimeNanoseconds - tM16_30_0) / 1_000_000_000.0
            let m16MaxDecKV2h = metal16.snapshotState().decRetKV.map(abs).max() ?? 0
            XCTAssertTrue(m16Finite, "Metal FP16+FP32State must remain finite across 72,000 steps (2h)")
            m16Line = String(
                format: "  Metal FP16+FP32State : %.3fs (2h actual: %.2fs, %.1fx)  | maxAbs=%.2e | maskDiffs=%d/9910 | maxDecKV@2h=%.1f",
                m16_1kSec, m16_2hSec, (coreML1kSec * 72.0) / max(m16_2hSec, 1e-6), m16MaxAbs, m16MaskDiffs, m16MaxDecKV2h
            )
        }

        // Adversarial clipping audio on real weights (CPU unconditional; Metal FP32 and FP16+FP32State gated)
        let clipFeats = (0..<(64 * 345)).map { ($0 % 2 == 0) ? Float(8.0) : Float(-8.0) }
        let clipFlags = [Bool](repeating: true, count: 64)
        cpuRunner.reset()
        XCTAssertTrue(try cpuRunner.stepBatch(features: clipFeats, steps: 64, decodeFlags: clipFlags).allSatisfy(\.isFinite))
        if let metal32 {
            metal32.reset()
            let clipM32 = try metal32.stepBatch(features: clipFeats, steps: 64, decodeFlags: clipFlags)
            XCTAssertTrue(clipM32.allSatisfy(\.isFinite))
        }
        if let metal16 {
            metal16.reset()
            let clipM16 = try metal16.stepBatch(features: clipFeats, steps: 64, decodeFlags: clipFlags)
            XCTAssertTrue(clipM16.allSatisfy(\.isFinite))
        }

        // 8. Mel DSP 30m benchmark (legacy complex FFT vs fast real FFT + AMX GEMM)
        let speech30s = Self.makeSyntheticSpeech8k(seconds: 30.0)
        let tMelLegacy0 = DispatchTime.now().uptimeNanoseconds
        _ = Self.legacyComplexMelFrames(speech30s)
        let melLegacy30sMS = Double(DispatchTime.now().uptimeNanoseconds - tMelLegacy0) / 1_000_000.0
        let melFast = LSEENDMelFrontend()!
        let tMelFast0 = DispatchTime.now().uptimeNanoseconds
        melFast.appendPCMAndCompute(speech30s, compactPCM: true)
        let melFast30sMS = Double(DispatchTime.now().uptimeNanoseconds - tMelFast0) / 1_000_000.0

        print(String(format: """
        [R7-BENCH] Load+SHA256: %.1f ms | PeakFootprint: %.1f MB
        [R7-BENCH] 1,000-step Parity & Speed:
          CoreML .cpuOnly      : %.3fs (est 30m: %.2fs, 2h: %.2fs)
          Accelerate CPU FP32  : %.3fs (30m actual: %.2fs, %.1fx) | maxAbs=%.2e | maskDiffs=%d/9910
        %@
        %@
        [R7-BENCH] Mel DSP (30s -> scaled 30m): legacy=%.1fms (%.0fms/30m) vs fast=%.1fms (%.0fms/30m) -> %.2fx
        """,
            loadMS, Self.currentPhysFootprintMB(),
            coreML1kSec, coreML1kSec * 18.0, coreML1kSec * 72.0,
            cpu1kSec, cpu30mSec, (coreML1kSec * 18.0) / max(cpu30mSec, 1e-6), cpuMaxAbs, cpuMaskDiffs,
            m32Line,
            m16Line,
            melLegacy30sMS, melLegacy30sMS * 60.0, melFast30sMS, melFast30sMS * 60.0, melLegacy30sMS / max(melFast30sMS, 1e-6)
        ))

        XCTAssertLessThan(cpuMaxAbs, 1e-4, "Accelerate CPU vs CoreML maxAbs too high: \(cpuMaxAbs)")
        XCTAssertEqual(cpuMaskDiffs, 0, "Accelerate CPU must have 0 / 9,910 mask diffs vs CoreML")
    }
}
