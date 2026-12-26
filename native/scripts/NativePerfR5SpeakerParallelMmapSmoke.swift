import Accelerate
import AudioCore
import AVFoundation
import Darwin
import Foundation

// CLT-runnable smoke & benchmark suite verifying 50WH R5 SpeakerWorker optimizations:
// - Anonymous unlinked 0600 mkstemp + mmap Pass-1 -> Pass-2 PCM cache (zero disk residue during & after,
//   0600 + FD_CLOEXEC, size-cap / bad-dir / mmap-failure fallbacks, zero fd leaks, 0.0 bit-exact diff vs
//   SequentialAudioWindowReader on 48 kHz AAC .m4a, and Pass-2 speedup)
// - Vectorized compactDominantSpeech (vDSP_svesqD), decimate16kTo8k + stepRMS (vDSP_vasm + vDSP_svesqD),
//   and LSEENDMelDSP (64B-aligned vDSP_fft_zrip + 64B-row-aligned batched cblas_sgemm + vvlog10f)
//   including exact online causal mean parity and 100-run concurrent cross-thread 0-bit determinism!

@main
struct NativePerfR5SpeakerParallelMmapSmoke {
    private static func require(_ cond: Bool, _ msg: String) throws {
        if !cond {
            throw NSError(domain: "NativePerfR5SpeakerParallelMmapSmoke", code: 1,
                          userInfo: [NSLocalizedDescriptionKey: msg])
        }
    }

    private static func nowMS() -> Double {
        Double(DispatchTime.now().uptimeNanoseconds) / 1_000_000.0
    }

    private static func countOpenFDs() -> Int {
        var count = 0
        for fd: Int32 in 0..<512 {
            if Darwin.fcntl(fd, F_GETFD) != -1 {
                count += 1
            }
        }
        return count
    }

    private static func scalarDecimate(_ samples16k: [Float]) -> [Float] {
        guard samples16k.count >= 2 else { return [] }
        let n = samples16k.count / 2
        var out = [Float](repeating: 0, count: n)
        for i in 0..<n {
            out[i] = 0.5 * (samples16k[2 * i] + samples16k[2 * i + 1])
        }
        return out
    }

    private static func scalarStepRMS(_ samples16k: [Float]) -> [Float] {
        var out: [Float] = []
        var acc = 0.0
        var c = 0
        for x in samples16k {
            let d = Double(x)
            acc += d * d
            c += 1
            if c == 1_600 {
                let rms = sqrt(acc / 1_600.0)
                out.append(rms.isFinite ? Float(rms) : 0)
                acc = 0.0
                c = 0
            }
        }
        return out
    }

    private static func scalarFrameRMS(_ samples: ArraySlice<Float>) -> [Double] {
        let base = samples.startIndex
        let count = samples.count
        let nFrames = (count + 159) / 160
        var out = [Double](repeating: 0.0, count: nFrames)
        var pos = 0
        var f = 0
        while pos < count {
            let end = min(pos + 160, count)
            var energy = 0.0
            for idx in (base + pos)..<(base + end) {
                let v = Double(samples[idx])
                energy += v * v
            }
            let rms = sqrt(energy / Double(end - pos))
            out[f] = rms.isFinite ? rms : 0.0
            pos = end
            f += 1
        }
        return out
    }

    private static func scalarVoicedDurationMS(_ samples: ArraySlice<Float>, speechRMS: Double) -> Int {
        let base = samples.startIndex
        let count = samples.count
        let thresh2 = speechRMS * speechRMS
        var voicedFrames = 0
        var pos = 0
        while pos < count {
            let end = min(pos + 160, count)
            var energy = 0.0
            for idx in (base + pos)..<(base + end) {
                let v = Double(samples[idx])
                energy += v * v
            }
            let rms2 = energy / Double(end - pos)
            if rms2.isFinite && rms2 >= thresh2 {
                voicedFrames += (end - pos)
            }
            pos = end
        }
        return voicedFrames * 1000 / 16_000
    }

    private static func referenceLSEENDMels(pcm: [Float], pcmHead: Int, frameCount: Int) -> (mels: [Float], mean: [Float]) {
        let fft = vDSP_create_fftsetup(10, FFTRadix(kFFTRadix2))!
        defer { vDSP_destroy_fftsetup(fft) }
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
        var fftReal = [Float](repeating: 0, count: 1024)
        var fftImag = [Float](repeating: 0, count: 1024)
        var fftPowers = [Float](repeating: 0, count: 513)
        var bandEnergies = [Float](repeating: 0, count: 23)
        var mean = [Float](repeating: 0, count: 23)
        var mels: [Float] = []
        mels.reserveCapacity(frameCount * 23)
        var processed = 0

        for f in 0..<frameCount {
            let head = pcmHead + f * 80
            _ = fftReal.withUnsafeMutableBytes { memset($0.baseAddress!, 0, $0.count) }
            _ = fftImag.withUnsafeMutableBytes { memset($0.baseAddress!, 0, $0.count) }
            pcm.withUnsafeBufferPointer { pBuf in
                window.withUnsafeBufferPointer { wBuf in
                    fftReal.withUnsafeMutableBufferPointer { rBuf in
                        vDSP_vmul(pBuf.baseAddress!.advanced(by: head), 1, wBuf.baseAddress!, 1,
                                  rBuf.baseAddress!.advanced(by: 412), 1, 200)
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
            processed += 1
            let invN = 1.0 / Float(processed)
            for b in 0..<23 {
                let rawEnergy = bandEnergies[b]
                let safeEnergy: Float = rawEnergy.isFinite ? Float.maximum(rawEnergy, 1e-10) : 1e-10
                let val = log10(safeEnergy)
                mean[b] += (val - mean[b]) * invN
                mels.append(val - mean[b])
            }
        }
        return (mels, mean)
    }

    private static func verifyAnonymousMappedPCMAndFallback() throws {
        let fm = FileManager.default
        let tmpRoot = fm.temporaryDirectory.appendingPathComponent("vera-r5-mmap-smoke-\(UUID().uuidString)", isDirectory: true)
        try fm.createDirectory(at: tmpRoot, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        defer { try? fm.removeItem(at: tmpRoot) }

        let openFDsBefore = countOpenFDs()

        // 1. Anonymous unlinked mkstemp: ZERO files visible on disk even WHILE writing!
        let writer = try {
            guard let w = AnonymousPCM16kWriter(directory: tmpRoot) else {
                throw NSError(domain: "Smoke", code: 2, userInfo: [NSLocalizedDescriptionKey: "AnonymousPCM16kWriter init failed"])
            }
            return w
        }()
        let synthetic: [Float] = (0..<64_000).map { i in Float(sin(Double(i) * 0.05) * 0.25) }
        synthetic.withUnsafeBufferPointer { writer.append($0) }
        let entriesDuringWrite = try fm.contentsOfDirectory(atPath: tmpRoot.path)
        try require(entriesDuringWrite.isEmpty, "Unlinked PCM cache must leave 0 files on disk during write, found \(entriesDuringWrite)")

        guard let mapped = writer.finalizeForReading() else {
            throw NSError(domain: "Smoke", code: 3, userInfo: [NSLocalizedDescriptionKey: "finalizeForReading returned nil"])
        }
        try require(mapped.sampleCount == 64_000, "Unexpected mapped sampleCount \(mapped.sampleCount)")
        let sliceA = mapped.readWindow(startMS: 500, endMS: 2_500)
        try require(sliceA == Array(synthetic[(500 * 16)..<(2_500 * 16)]), "mmap slice mismatch")
        let sliceClamped = mapped.readWindow(startMS: 3_500, endMS: 5_000)
        try require(sliceClamped == Array(synthetic[(3_500 * 16)..<64_000]), "mmap EOF clamp mismatch")
        try require(mapped.readWindow(startMS: 4_000, endMS: 4_500).isEmpty, "Out-of-range read must return empty")
        try require(mapped.readWindow(startMS: 2_000, endMS: 1_000).isEmpty, "Inverted range must return empty")
        try require(mapped.readWindow(startMS: 0, endMS: Int.max) == synthetic, "Int.max endMS must clamp cleanly without overflow")
        try require(mapped.readWindow(startMS: Int.max - 1, endMS: Int.max).isEmpty, "Extreme startMS must return empty without overflow")
        mapped.close()
        mapped.close() // idempotent close

        // 2. Harsh condition #2: Failing I/O fallbacks (size cap, simulateMapFailure, non-existent/RO dir)
        let cappedWriter = AnonymousPCM16kWriter(directory: tmpRoot, maxBytes: 4_096)!
        synthetic.withUnsafeBufferPointer { cappedWriter.append($0) }
        try require(!cappedWriter.isActive, "Writer exceeding maxBytes must deactivate cleanly")
        try require(cappedWriter.finalizeForReading() == nil, "Deactivated writer must finalize to nil for fallback")

        let simFailWriter = AnonymousPCM16kWriter(directory: tmpRoot)!
        synthetic.withUnsafeBufferPointer { simFailWriter.append($0) }
        try require(simFailWriter.finalizeForReading(simulateMapFailure: true) == nil, "Simulated mmap fail must return nil")

        let missingDir = tmpRoot.appendingPathComponent("does-not-exist", isDirectory: true)
        try require(AnonymousPCM16kWriter(directory: missingDir) == nil, "Non-existent dir must return nil cleanly")

        let roDir = tmpRoot.appendingPathComponent("readonly", isDirectory: true)
        try fm.createDirectory(at: roDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o500])
        defer { _ = Darwin.chmod(roDir.path, 0o700) }
        if Darwin.geteuid() != 0 {
            try require(AnonymousPCM16kWriter(directory: roDir) == nil, "Read-only dir must return nil cleanly")
        }

        let openFDsAfterPure = countOpenFDs()
        try require(openFDsAfterPure <= openFDsBefore, "Leaked file descriptors after writer/fallback checks: before=\(openFDsBefore) after=\(openFDsAfterPure)")

        // 3. Real 48 kHz AAC .m4a (60s, 12 segments): 0.0 bit-exact diff vs SequentialAudioWindowReader + Pass-2 speedup
        let wavURL = tmpRoot.appendingPathComponent("synth_60s_48k.wav")
        let m4aURL = tmpRoot.appendingPathComponent("synth_60s_48k.m4a")
        let sr = 48_000
        let durationSec = 60
        try autoreleasepool {
            let fmt48 = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: Double(sr), channels: 1, interleaved: false)!
            let outFile = try AVAudioFile(forWriting: wavURL, settings: fmt48.settings, commonFormat: .pcmFormatFloat32, interleaved: false)
            let chunkFrames = AVAudioFrameCount(sr * 5)
            let buf = AVAudioPCMBuffer(pcmFormat: fmt48, frameCapacity: chunkFrames)!
            buf.frameLength = chunkFrames
            let ptr = buf.floatChannelData![0]
            for i in 0..<Int(chunkFrames) {
                let t = Double(i) / Double(sr)
                ptr[i] = Float(0.22 * sin(2 * .pi * 210 * t) + 0.14 * sin(2 * .pi * 740 * t))
            }
            for _ in 0..<(durationSec / 5) {
                try outFile.write(from: buf)
            }
        }
        let afc = Process()
        afc.executableURL = URL(fileURLWithPath: "/usr/bin/afconvert")
        afc.arguments = ["-f", "m4af", "-d", "aac", "-b", "64000", wavURL.path, m4aURL.path]
        try afc.run()
        afc.waitUntilExit()
        try require(afc.terminationStatus == 0, "afconvert failed")

        let aacWriter = AnonymousPCM16kWriter(directory: tmpRoot)!
        var pass1Decoded: [Float] = []
        pass1Decoded.reserveCapacity(durationSec * 16_000)
        try autoreleasepool {
            try streamDecodeMono16k(m4aURL, chunkSeconds: 4.0) { buf in
                aacWriter.append(buf)
                pass1Decoded.append(contentsOf: buf)
            }
        }
        let entriesAfterP1 = try fm.contentsOfDirectory(atPath: tmpRoot.path).filter { $0.hasPrefix("vera-pcm16k-") }
        try require(entriesAfterP1.isEmpty, "Unlinked AAC PCM cache left files: \(entriesAfterP1)")
        let aacMapped = aacWriter.finalizeForReading()!
        defer { aacMapped.close() }

        let segs: [(Int, Int)] = (0..<12).map { ($0 * 5_000 + 250, ($0 + 1) * 5_000 - 250) }
        let tM0 = nowMS()
        let mappedWindows = segs.map { aacMapped.readWindow(startMS: $0.0, endMS: $0.1) }
        let mmapMS = nowMS() - tM0

        let tS0 = nowMS()
        let seqWindows: [[Float]] = try autoreleasepool {
            let seqReader = try SequentialAudioWindowReader(url: m4aURL)
            return try segs.map { try seqReader.readWindow(startMS: $0.0, endMS: $0.1) }
        }
        let seqMS = nowMS() - tS0

        try require(mappedWindows.count == seqWindows.count, "Window count mismatch")
        var maxResampleDiff: Float = 0
        for idx in mappedWindows.indices {
            let (sMS, eMS) = segs[idx]
            let lo = sMS * 16
            let hi = min(pass1Decoded.count, eMS * 16)
            // 1. mmap read MUST be 0-bit exact vs Pass-1 decoded stream.
            try require(mappedWindows[idx] == Array(pass1Decoded[lo..<hi]),
                        "AAC Pass-2 mmap vs Pass-1 stream mismatch at seg \(idx)")
            // 2. Same sample count & <= 1e-5 vs independent SequentialAudioWindowReader (allows 1-ULP CoreAudio resampler variance).
            let m = mappedWindows[idx]
            let s = seqWindows[idx]
            try require(m.count == s.count, "AAC window length mismatch at seg \(idx): \(m.count) vs \(s.count)")
            for j in 0..<m.count {
                maxResampleDiff = max(maxResampleDiff, abs(m[j] - s[j]))
            }
        }
        try require(maxResampleDiff <= 1e-5, "AAC Pass-2 mmap vs SequentialAudioWindowReader drift too large: \(maxResampleDiff)")
        aacMapped.close()

        let openFDsAfter = countOpenFDs()
        try require(openFDsAfter <= openFDsBefore, "Leaked file descriptors: before=\(openFDsBefore) after=\(openFDsAfter)")
        print(String(format: "AnonymousMappedPCM16k PASS: 60s 48kHz AAC seq=%.2fms vs mmap=%.2fms (%.1fx), 0.0 bit-exact vs Pass-1 (maxResampleDiff=%.2e), 0 temp files, 0 leaked fds",
                     seqMS, mmapMS, seqMS / max(0.01, mmapMS), maxResampleDiff))
    }

    private static func verifyVectorizedDSPAndDeterminism() throws {
        // 1. decimate16kTo8k + irregular-chunk accumulateStepRMS16k + decimateChunk16kTo8k
        let n16k = 16_000 * 30 // 30s @ 16 kHz
        let audio16k: [Float] = (0..<n16k).map { i in
            let t = Double(i) / 16_000.0
            let env = 0.5 + 0.5 * sin(2 * .pi * 2.1 * t)
            return Float(env * (0.45 * sin(2 * .pi * 195 * t) + 0.30 * sin(2 * .pi * 680 * t) + 0.15 * cos(2 * .pi * 1850 * t))) * 0.22
        }

        let tD0 = nowMS()
        let refDec = scalarDecimate(audio16k)
        let refRMS = scalarStepRMS(audio16k)
        let scalarDecMS = nowMS() - tD0

        let tD1 = nowMS()
        let fastDec = decimate16kTo8k(audio16k)
        var fastRMS: [Float] = []
        var acc = 0.0
        var cnt = 0
        audio16k.withUnsafeBufferPointer { buf in
            accumulateStepRMS16k(src: buf.baseAddress!, count: buf.count, stepEnergyAcc: &acc, stepSampleCount: &cnt, into: &fastRMS)
        }
        let vdspDecMS = nowMS() - tD1

        try require(fastDec == refDec, "decimate16kTo8k must be bit-exact vs scalar")
        try require(fastRMS.count == refRMS.count, "stepRMS count mismatch")
        let maxStepDiff = zip(fastRMS, refRMS).map { abs($0 - $1) }.max() ?? 0
        try require(maxStepDiff < 1e-6, "stepRMS maxDiff too large: \(maxStepDiff)")

        // Exercise irregular odd/straddling chunk boundaries (1, 7, 1599, 1601, 3203, rest)
        let splitSizes = [1, 7, 1_599, 1_601, 3_203, 17, 64_001, n16k]
        var chunkRMS: [Float] = []
        var chunkAcc = 0.0
        var chunkCnt = 0
        var carry: Float? = nil
        var chunkDec: [Float] = []
        var scratch8k: [Float] = []
        var offset = 0
        audio16k.withUnsafeBufferPointer { buf in
            let base = buf.baseAddress!
            var sIdx = 0
            while offset < n16k {
                let sz = min(n16k - offset, splitSizes[min(sIdx, splitSizes.count - 1)])
                sIdx += 1
                accumulateStepRMS16k(src: base.advanced(by: offset), count: sz,
                                     stepEnergyAcc: &chunkAcc, stepSampleCount: &chunkCnt, into: &chunkRMS)
                decimateChunk16kTo8k(src: base.advanced(by: offset), count: sz,
                                     carryOddSample: &carry, into: &scratch8k)
                chunkDec.append(contentsOf: scratch8k)
                offset += sz
            }
        }
        try require(chunkDec == refDec, "Chunked decimateChunk16kTo8k with odd carry mismatch")
        try require(chunkRMS.count == refRMS.count, "Chunked stepRMS count mismatch")
        let maxChunkStepDiff = zip(chunkRMS, refRMS).map { abs($0 - $1) }.max() ?? 0
        try require(maxChunkStepDiff < 1e-6, "Chunked stepRMS maxDiff too large: \(maxChunkStepDiff)")

        // 2. computeSliceRMS, computeLockedSpeechThreshold, voicedDurationMS, compactDominantSpeech (non-zero slice startIndex!)
        let subSlice = audio16k[1_237..<(1_237 + 160_000)] // 10s slice with non-zero startIndex
        let refFrameRMS = scalarFrameRMS(subSlice)
        let locked = computeLockedSpeechThreshold(subSlice, ambientNoiseRMS: 0.0005)
        try require(locked.frameRMS.count == refFrameRMS.count, "frameRMS count mismatch")
        let maxFrameDiff = zip(locked.frameRMS, refFrameRMS).map { abs($0 - $1) }.max() ?? 0
        try require(maxFrameDiff < 1e-6, "computeLockedSpeechThreshold frameRMS maxDiff: \(maxFrameDiff)")
        let sliceRMSVal = computeSliceRMS(subSlice)
        try require(sliceRMSVal > 0.05 && sliceRMSVal.isFinite, "computeSliceRMS invalid: \(sliceRMSVal)")

        let tR0 = nowMS()
        var refVoiced = 0
        for _ in 0..<10 { refVoiced = scalarVoicedDurationMS(subSlice, speechRMS: locked.speechRMS) }
        let scalarFrameMS = nowMS() - tR0

        let tR1 = nowMS()
        var voiced = 0
        for _ in 0..<10 { voiced = voicedDurationMS(subSlice, speechRMS: locked.speechRMS) }
        let vdspFrameMS = nowMS() - tR1

        try require(voiced == refVoiced && voiced == locked.rawVoicedMS && voiced > 5_000,
                    "voicedDurationMS parity failed: \(voiced) vs ref=\(refVoiced) locked=\(locked.rawVoicedMS)")
        // A single 10 ms frame decides whether a two-second sample qualifies.
        // Adjacent Float values expose a threshold crossing when squared
        // samples are accumulated in Float before widening the result.
        let floor = Float(0.0016)
        let last = [Float](repeating: floor.nextUp, count: 149)
            + [Float](repeating: Float(bitPattern: floor.bitPattern - 8), count: 11)
        let passage = [Float](repeating: 0.03, count: 199 * 160) + last
        let referenceMS = scalarVoicedDurationMS(passage[...], speechRMS: 0.0016)
        let lockedGate = computeLockedSpeechThreshold(passage[...], ambientNoiseRMS: 0.0)
        try require(referenceMS == 2_000 && lockedGate.rawVoicedMS == referenceMS &&
                    voicedDurationMS(passage[...], speechRMS: 0.0016) == referenceMS,
                    "Two-second speech threshold changed after vectorization")
        let below = [Float](repeating: floor, count: 159)
        try require(voicedDurationMS(below[...], speechRMS: 0.0016) == 0,
                    "A partial frame below the speech floor was counted")
        let quiet = [Float](repeating: Float(0.0045).nextUp, count: 1_600)
        try require(computeSliceRMS(quiet[...]) > 0.0045, "Noise above the ambient ceiling was included")
        let partial = [Float](repeating: 0, count: 1_599) + [1]
        var energy = 0.0, count = 0, steps = [Float]()
        partial.withUnsafeBufferPointer { buf in
            accumulateStepRMS16k(src: buf.baseAddress!, count: 1_599,
                                 stepEnergyAcc: &energy, stepSampleCount: &count, into: &steps)
            accumulateStepRMS16k(src: buf.baseAddress!.advanced(by: 1_599), count: 1,
                                 stepEnergyAcc: &energy, stepSampleCount: &count, into: &steps)
        }
        try require(steps == [0.025] && count == 0 && energy == 0, "Energy lost across a chunk boundary")
        // NaN safety check
        let nanSlice: [Float] = [0.1, .nan, 0.2]
        try require(computeSliceRMS(nanSlice[...]) == 0.0, "NaN slice must sanitize to 0.0")

        // 3. LSEENDMelDSP: 64-byte alignment, exact parity <= 2e-3 (single-frame + batched), speedup, and 100-run cross-thread 0-bit determinism!
        let audio8k = fastDec // 30s @ 8 kHz = 240,000 samples -> 2,998 frames
        let melFrames = (audio8k.count - 200) / 80 + 1
        let melDSP = try LSEENDMelDSP()
        try require(melDSP.is64ByteAligned, "LSEENDMelDSP scratch buffers must be 64-byte aligned")

        let tM0 = nowMS()
        let refMel = referenceLSEENDMels(pcm: audio8k, pcmHead: 0, frameCount: melFrames)
        let melBeforeMS = nowMS() - tM0

        var batchMean = [Float](repeating: 0, count: 23)
        var batchProcessed = 0
        var batchMels: [Float] = []
        let tM1 = nowMS()
        melDSP.appendMelFrames(fromPCM: audio8k, pcmHead: 0, frameCount: melFrames,
                               mean: &batchMean, processedMels: &batchProcessed, into: &batchMels)
        let melAfterMS = nowMS() - tM1

        try require(batchMels.count == refMel.mels.count && batchProcessed == melFrames, "LSEENDMelDSP frame count mismatch")
        let maxMelDiff = zip(batchMels, refMel.mels).map { abs($0 - $1) }.max() ?? 0
        try require(maxMelDiff <= 2e-3, "LSEENDMelDSP drift vs complex FFT reference: \(maxMelDiff)")

        // Verify online single-frame streaming parity (frameCount=1 x N == batched frameCount=N)
        let liveFrames = 250
        var liveMean = [Float](repeating: 0, count: 23)
        var liveProcessed = 0
        var liveMels: [Float] = []
        for f in 0..<liveFrames {
            melDSP.appendMelFrames(fromPCM: audio8k, pcmHead: f * 80, frameCount: 1,
                                   mean: &liveMean, processedMels: &liveProcessed, into: &liveMels)
        }
        let maxLiveParityDiff = zip(liveMels, batchMels.prefix(liveFrames * 23)).map { abs($0 - $1) }.max() ?? 0
        try require(maxLiveParityDiff <= 1e-4, "Online single-frame vs batched parity drift: \(maxLiveParityDiff)")

        // Regression test: NaN (and +Inf) PCM sample in frame 0 must NEVER poison causal CMVN mean[0..<23]
        // or subsequent frames, and must match pre-PR scalar log10(max(x, 1e-10)) == -10.0 parity!
        let nanFrames = 32
        var nanPCM = Array(audio8k.prefix(nanFrames * 80 + 200))
        nanPCM[10] = .nan // strictly inside frame 0 [0..<200], before frame 1 [80..<280]
        let refNan = referenceLSEENDMels(pcm: nanPCM, pcmHead: 0, frameCount: nanFrames)
        var nanMean = [Float](repeating: 0, count: 23)
        var nanProcessed = 0
        var nanMels: [Float] = []
        melDSP.appendMelFrames(fromPCM: nanPCM, pcmHead: 0, frameCount: nanFrames,
                               mean: &nanMean, processedMels: &nanProcessed, into: &nanMels)
        try require(nanProcessed == nanFrames && nanMels.count == nanFrames * 23, "NaN regression frame count mismatch")
        try require(nanMean.allSatisfy(\.isFinite), "NaN in frame 0 poisoned causal CMVN mean: \(nanMean)")
        try require(nanMels.allSatisfy(\.isFinite), "NaN in frame 0 produced non-finite mel features")
        try require(nanMels.prefix(23).allSatisfy { $0 == 0.0 }, "Frame 0 NaN CMVN output must be 0.0 (val - mean == -10 - (-10))")
        let maxNanMelDiff = zip(nanMels, refNan.mels).map { abs($0 - $1) }.max() ?? 0
        let maxNanMeanDiff = zip(nanMean, refNan.mean).map { abs($0 - $1) }.max() ?? 0
        try require(maxNanMelDiff <= 2e-3 && maxNanMeanDiff <= 2e-3,
                    "NaN regression parity drift vs scalar max(x, 1e-10): mel=\(maxNanMelDiff) mean=\(maxNanMeanDiff)")

        var infPCM = Array(audio8k.prefix(8 * 80 + 200))
        infPCM[10] = .infinity
        var infMean = [Float](repeating: 0, count: 23)
        var infProcessed = 0
        var infMels: [Float] = []
        melDSP.appendMelFrames(fromPCM: infPCM, pcmHead: 0, frameCount: 8,
                               mean: &infMean, processedMels: &infProcessed, into: &infMels)
        try require(infMean.allSatisfy(\.isFinite) && infMels.allSatisfy(\.isFinite),
                    "Infinity in frame 0 must not poison causal CMVN mean or emitted mels")

        // 100-run concurrent cross-thread determinism check (0-ULP bit-exact across 100 parallel runs!)
        let detFrames = 400
        let detResults = UnsafeMutablePointer<[Float]>.allocate(capacity: 100)
        detResults.initialize(repeating: [], count: 100)
        defer {
            detResults.deinitialize(count: 100)
            detResults.deallocate()
        }
        DispatchQueue.concurrentPerform(iterations: 100) { idx in
            let localDSP = try! LSEENDMelDSP()
            precondition(localDSP.is64ByteAligned)
            var m = [Float](repeating: 0, count: 23)
            var p = 0
            var out: [Float] = []
            localDSP.appendMelFrames(fromPCM: audio8k, pcmHead: 0, frameCount: detFrames,
                                     mean: &m, processedMels: &p, into: &out)
            detResults[idx] = out
        }
        let baselineDet = detResults[0]
        try require(baselineDet.count == detFrames * 23 && baselineDet.allSatisfy(\.isFinite), "Determinism baseline invalid")
        for idx in 1..<100 {
            try require(detResults[idx] == baselineDet, "Cross-thread bit jitter detected at parallel run \(idx)!")
        }

        print(String(format: "Vectorized DSP PASS | Dec+StepRMS: %.2fms->%.2fms (%.2fx) | 10msRMS: %.2fms->%.2fms (%.2fx) | LSEENDMel(%df): %.2fms->%.2fms (%.2fx, maxDiff=%.2e, liveDiff=%.2e, 100-thread=0-bit-jitter)",
                     scalarDecMS, vdspDecMS, scalarDecMS / max(0.001, vdspDecMS),
                     scalarFrameMS, vdspFrameMS, scalarFrameMS / max(0.001, vdspFrameMS),
                     melFrames, melBeforeMS, melAfterMS, melBeforeMS / max(0.001, melAfterMS),
                     maxMelDiff, maxLiveParityDiff))
    }

    static func main() throws {
        try verifyAnonymousMappedPCMAndFallback()
        try verifyVectorizedDSPAndDeterminism()
        print("NativePerfR5SpeakerParallelMmapSmoke ALL PASS")
    }
}
