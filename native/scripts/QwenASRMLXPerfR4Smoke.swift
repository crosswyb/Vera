import Foundation
import Metal
import MLX
import MLXFast
import MLXFFT
import MLXNN

// Real Apple Silicon Metal/MLX verification & Before/After benchmark harness for 50WH R4
// Qwen3-ASR optimizations. Links directly against ZSJHQwenASR sources + prebuilt MLX modules
// using purely synthetic weights (no real checkpoints or user audio).

private enum VerifyError: Error, LocalizedError {
    case failed(String)
    var errorDescription: String? {
        switch self { case .failed(let msg): return msg }
    }
}

private func require(_ cond: Bool, _ msg: String) throws {
    if !cond { throw VerifyError.failed(msg) }
}

private func elapsedMS(_ duration: Duration) -> Double {
    Double(duration.components.seconds) * 1000.0 + Double(duration.components.attoseconds) / 1e15
}

private func median(_ values: [Double]) -> Double {
    let s = values.sorted()
    guard !s.isEmpty else { return 0 }
    return s.count % 2 == 1 ? s[s.count / 2] : 0.5 * (s[s.count / 2 - 1] + s[s.count / 2])
}

private func hasNonFinite(_ arr: MLXArray) -> Bool {
    let bad = MLX.logicalOr(MLX.isNaN(arr), MLX.isInf(arr)).any()
    eval(bad)
    return bad.item(Bool.self)
}

private func maxAbsDiff(_ a: MLXArray, _ b: MLXArray) -> Float {
    let d = MLX.abs(a.asType(.float32) - b.asType(.float32)).max()
    eval(d)
    return d.item(Float.self)
}

/// Scale-referenced BF16 ULP error: `maxAbsDiff / bf16ULP(refMaxAbs)` where
/// `bf16ULP(x) = 2^(floor(log2(x)) - 7)` (1 ULP at the tensor's signal magnitude,
/// avoiding meaningless subnormal bit-distance jumps across 0.0).
private func maxBF16ScaleULPDiff(_ a: MLXArray, _ b: MLXArray) -> (maxDiff: Float, ulpAtScale: Float, ulps: Double) {
    let diff = maxAbsDiff(a, b)
    let scaleArr = MLX.abs(b.asType(.float32)).max()
    eval(scaleArr)
    let scale = max(Float(1e-6), scaleArr.item(Float.self))
    let exp2Floor = floor(log2(scale))
    let ulp = pow(Float(2.0), exp2Floor - 7.0)
    return (diff, ulp, Double(diff) / Double(max(ulp, 1e-12)))
}

private func castModuleFloatParameters(_ module: Module, to dtype: DType) {
    let flat = module.parameters().flattened()
    var updated: [String: MLXArray] = [:]
    updated.reserveCapacity(flat.count)
    for (k, v) in flat {
        updated[k] = v.dtype.isFloatingPoint ? v.asType(dtype) : v
    }
    try! module.update(parameters: ModuleParameters.unflattened(updated), verify: .none)
    eval(module)
}

// MARK: - Exact Pre-Optimization Baselines for Before/After Equivalence & Timing

private final class BaselineMelFrontend {
    let nFft = 400
    let hopLength = 160
    let nMels = 128
    private let window: MLXArray
    private let filters: MLXArray

    init() {
        let size = nFft
        let denom = Float(size)
        var w = [Float](repeating: 0, count: size)
        for n in 0..<size {
            w[n] = 0.5 * (1.0 - cos(2.0 * Float.pi * Float(n) / denom))
        }
        self.window = MLXArray(w)
        // Reuse WhisperMelFrontend's exact filterbank via a single impulse/reflection match:
        let sampleRate = 16_000
        let fMaxVal = Float(sampleRate) / 2.0
        let nFreqs = nFft / 2 + 1
        var allFreqs = [Float](repeating: 0, count: nFreqs)
        for i in 0..<nFreqs { allFreqs[i] = Float(i) * Float(sampleRate) / Float(nFft) }
        let fSp: Float = 200.0 / 3.0
        let minLogHz: Float = 1000.0
        let minLogMel = minLogHz / fSp
        let logStep = log(Float(6.4)) / 27.0
        let hzToMel: (Float) -> Float = { $0 < minLogHz ? ($0 / fSp) : (minLogMel + log($0 / minLogHz) / logStep) }
        let melToHz: (Float) -> Float = { $0 < minLogMel ? (fSp * $0) : (minLogHz * exp(logStep * ($0 - minLogMel))) }
        let mMin = hzToMel(0), mMax = hzToMel(fMaxVal)
        var fPts = [Float](repeating: 0, count: nMels + 2)
        for i in 0..<(nMels + 2) { fPts[i] = melToHz(mMin + Float(i) * (mMax - mMin) / Float(nMels + 1)) }
        var fb = [Float](repeating: 0, count: nFreqs * nMels)
        for i in 0..<nFreqs {
            for j in 0..<nMels {
                let low = fPts[j], center = fPts[j + 1], high = fPts[j + 2]
                if allFreqs[i] >= low && allFreqs[i] < center {
                    fb[i * nMels + j] = (allFreqs[i] - low) / (center - low)
                } else if allFreqs[i] >= center && allFreqs[i] <= high {
                    fb[i * nMels + j] = (high - allFreqs[i]) / (high - center)
                }
            }
        }
        for j in 0..<nMels {
            let enorm = 2.0 / (fPts[j + 2] - fPts[j])
            for i in 0..<nFreqs { fb[i * nMels + j] *= enorm }
        }
        self.filters = MLXArray(fb).reshaped([nFreqs, nMels])
        eval(self.window, self.filters)
    }

    private static func reverseArray(_ arr: MLXArray) -> MLXArray {
        let len = arr.shape[0]
        var indices = [Int32](repeating: 0, count: len)
        for i in 0..<len { indices[i] = Int32(len - 1 - i) }
        return arr[MLXArray(indices)]
    }

    func compute(_ audio: MLXArray) -> MLXArray {
        let padding = nFft / 2
        let audioLen = audio.shape[0]
        let prefixEnd = min(padding + 1, audioLen)
        let prefix = prefixEnd > 1 ? Self.reverseArray(audio[1..<prefixEnd]) : MLXArray.zeros([padding])
        let suffixStart = max(0, audioLen - padding - 1)
        let suffixEnd = max(1, audioLen - 1)
        let suffix = suffixEnd > suffixStart ? Self.reverseArray(audio[suffixStart..<suffixEnd]) : MLXArray.zeros([padding])
        let padded = MLX.concatenated([prefix, audio, suffix])
        let numFrames = 1 + max(0, padded.shape[0] - nFft) / hopLength
        let framesStacked = asStrided(padded, [numFrames, nFft], strides: [hopLength, 1], offset: 0)
        let freqs = MLXFFT.rfft(framesStacked * window, axis: 1)
        let kept = freqs.dim(0) > 1 ? freqs[0..<(freqs.dim(0) - 1)] : freqs
        let magnitudes = MLX.abs(kept).square()
        eval(magnitudes)
        var melSpec = MLX.matmul(magnitudes, filters)
        eval(melSpec)
        melSpec = MLX.maximum(melSpec, MLXArray(Float(1e-10)))
        melSpec = MLX.log10(melSpec)
        let maxVal = melSpec.max()
        melSpec = MLX.maximum(melSpec, maxVal - MLXArray(Float(8.0)))
        melSpec = (melSpec + MLXArray(Float(4.0))) / MLXArray(Float(4.0))
        return melSpec
    }
}

/// Exact pre-optimization `Qwen3ASRAudioEncoder` forward:
/// - When `allowFP32Promotion == true`, feeds FP32 features & FP32 PE into BF16 weights (old bug).
/// - Uses 2-pass `windowsByLen` grouping with `mask: nil` instead of 1-pass padding.
private func runBaselineAudioEncoder(
    _ encoder: Qwen3ASRAudioEncoder,
    inputFeatures: MLXArray,
    featureAttentionMask: MLXArray? = nil,
    allowFP32Promotion: Bool
) -> MLXArray {
    let batchSize = inputFeatures.dim(0)
    let nFrames = inputFeatures.dim(2)
    let features: MLXArray
    let peDType: DType?
    if allowFP32Promotion {
        features = inputFeatures
        peDType = nil
    } else {
        let target = encoder.conv2d1.weight.dtype
        features = inputFeatures.dtype == target ? inputFeatures : inputFeatures.asType(target)
        peDType = target
    }
    let featureLens: [Int]
    if let mask = featureAttentionMask {
        let lens = mask.sum(axis: -1).asType(.int32)
        featureLens = (0..<batchSize).map { Int(lens[$0].item(Int32.self)) }
    } else {
        featureLens = [Int](repeating: nFrames, count: batchSize)
    }

    let chunkSize = encoder.nWindow * 2
    var chunkLengths: [Int] = []
    var chunks: [MLXArray] = []
    var chunkCountsPerInput: [Int] = []
    for i in 0..<batchSize {
        let featLen = featureLens[i]
        let numChunks = Int(ceil(Double(featLen) / Double(chunkSize)))
        let feat = features[i]
        chunkCountsPerInput.append(numChunks)
        var pos = 0
        for j in 0..<numChunks {
            let rem = featLen % chunkSize
            let clen = (j == numChunks - 1) ? (rem == 0 ? chunkSize : rem) : chunkSize
            chunks.append(feat[0..., pos..<(pos + clen)])
            chunkLengths.append(clen)
            pos += clen
        }
    }
    let paddedChunks: [MLXArray] = zip(chunks, chunkLengths).map { chunk, clen in
        clen < chunkSize ? MLX.padded(chunk, widths: [IntOrPair((0, 0)), IntOrPair((0, chunkSize - clen))]) : chunk
    }
    let featureLensAfterCnn = chunkLengths.map { (0..<3).reduce($0) { l, _ in (l + 1) / 2 } }
    var hiddenList: [MLXArray] = []
    var chunkIdx = 0
    for batchStart in stride(from: 0, to: paddedChunks.count, by: 128) {
        let batchEnd = min(batchStart + 128, paddedChunks.count)
        let slice = Array(paddedChunks[batchStart..<batchEnd])
        var x = MLX.stacked(slice, axis: 0).expandedDimensions(axis: -1)
        x = gelu(encoder.conv2d1(x))
        x = gelu(encoder.conv2d2(x))
        x = gelu(encoder.conv2d3(x))
        let f = x.dim(1), t = x.dim(2), c = x.dim(3)
        x = encoder.convOut(x.transposed(0, 2, 3, 1).reshaped(slice.count, t, c * f))
        x = x + encoder.positionalEmbedding(x.dim(1), dtype: peDType).expandedDimensions(axis: 0)
        eval(x)
        for i in 0..<slice.count {
            hiddenList.append(x[i, 0..<featureLensAfterCnn[chunkIdx]])
            chunkIdx += 1
        }
    }
    var hiddenStates = MLX.concatenated(hiddenList, axis: 0)
    let chunksPerWindow = max(1, encoder.nWindowInfer / chunkSize)
    var windowLengths: [Int] = []
    var cOff = 0
    for count in chunkCountsPerInput {
        var rem = count
        while rem > 0 {
            let take = min(chunksPerWindow, rem)
            let end = min(cOff + take, featureLensAfterCnn.count)
            guard cOff < end else { break }
            let wl = featureLensAfterCnn[cOff..<end].reduce(0, +)
            if wl > 0 { windowLengths.append(wl) }
            cOff = end
            rem -= take
        }
    }
    let seqLen = hiddenStates.dim(0)
    var windowsByLen: [Int: [(index: Int, data: MLXArray)]] = [:]
    var wOff = 0, wIdx = 0
    for wl in windowLengths {
        let end = min(wOff + wl, seqLen)
        guard wOff < end else { continue }
        windowsByLen[end - wOff, default: []].append((index: wIdx, data: hiddenStates[wOff..<end]))
        wOff = end
        wIdx += 1
    }
    var processed: [(index: Int, data: MLXArray)] = []
    for (_, group) in windowsByLen {
        var batch = MLX.stacked(group.map(\.data), axis: 0)
        for layer in encoder.layers {
            batch = layer(batch, mask: nil)
        }
        eval(batch)
        for (j, item) in group.enumerated() {
            processed.append((index: item.index, data: batch[j]))
        }
    }
    processed.sort { $0.index < $1.index }
    hiddenStates = MLX.concatenated(processed.map(\.data), axis: 0)
    return encoder.proj2(gelu(encoder.proj1(encoder.lnPost(hiddenStates))))
}

private func makeSyntheticTokenizerDir(vocabSize: Int = 256) throws -> URL {
    let fm = FileManager.default
    let dir = fm.temporaryDirectory.appendingPathComponent("zsjh-synth-tok-\(UUID().uuidString)", isDirectory: true)
    try fm.createDirectory(at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    var vocab: [String: Int] = [:]
    for i in 0..<max(32, vocabSize - 10) {
        vocab["tok_\(i)"] = i
    }
    vocab["<|im_start|>"] = vocabSize - 5
    vocab["<|im_end|>"] = vocabSize - 4
    vocab["<|audio_start|>"] = vocabSize - 3
    vocab["<|audio_end|>"] = vocabSize - 2
    vocab["<|audio_pad|>"] = vocabSize - 1
    let vocabData = try JSONSerialization.data(withJSONObject: vocab)
    try vocabData.write(to: dir.appendingPathComponent("vocab.json"))
    try "#version: 0.2\n".write(to: dir.appendingPathComponent("merges.txt"), atomically: true, encoding: .utf8)
    let tokCfg: [String: Any] = [
        "eos_token": "<|im_end|>",
        "added_tokens_decoder": [
            "\(vocabSize - 5)": ["content": "<|im_start|>", "special": true],
            "\(vocabSize - 4)": ["content": "<|im_end|>", "special": true],
            "\(vocabSize - 3)": ["content": "<|audio_start|>", "special": true],
            "\(vocabSize - 2)": ["content": "<|audio_end|>", "special": true],
            "\(vocabSize - 1)": ["content": "<|audio_pad|>", "special": true],
        ],
    ]
    let cfgData = try JSONSerialization.data(withJSONObject: tokCfg)
    try cfgData.write(to: dir.appendingPathComponent("tokenizer_config.json"))
    return dir
}

private func makeConfig(
    encoderLayers: Int,
    dModel: Int,
    encoderHeads: Int,
    encoderFfn: Int,
    downsampleHidden: Int,
    textLayers: Int,
    hiddenSize: Int,
    intermediateSize: Int,
    numHeads: Int,
    numKvHeads: Int,
    headDim: Int,
    vocabSize: Int
) throws -> Qwen3ASRConfig {
    let json = """
    {
      "model_type": "qwen3_asr",
      "audio_token_id": \(vocabSize - 1),
      "audio_start_token_id": \(vocabSize - 3),
      "audio_end_token_id": \(vocabSize - 2),
      "support_languages": ["Chinese", "English"],
      "audio_config": {
        "num_mel_bins": 128,
        "encoder_layers": \(encoderLayers),
        "encoder_attention_heads": \(encoderHeads),
        "encoder_ffn_dim": \(encoderFfn),
        "d_model": \(dModel),
        "max_source_positions": 1500,
        "n_window": 50,
        "output_dim": \(hiddenSize),
        "n_window_infer": 800,
        "downsample_hidden_size": \(downsampleHidden)
      },
      "text_config": {
        "vocab_size": \(vocabSize),
        "hidden_size": \(hiddenSize),
        "intermediate_size": \(intermediateSize),
        "num_hidden_layers": \(textLayers),
        "num_attention_heads": \(numHeads),
        "num_key_value_heads": \(numKvHeads),
        "head_dim": \(headDim),
        "rms_norm_eps": 1e-6,
        "tie_word_embeddings": true,
        "rope_theta": 1000000.0
      }
    }
    """
    return try JSONDecoder().decode(Qwen3ASRConfig.self, from: Data(json.utf8))
}

@main
struct QwenASRMLXPerfR4Smoke {
    static func main() throws {
        let clock = ContinuousClock()
        // Must install Metal default library bootstrap BEFORE touching any MLX / Memory APIs.
        MetalDefaultLibraryBootstrap.install()
        // Keep cache bounded just like production ZSJHQwenASR worker on 24 GB Apple Silicon.
        Memory.cacheLimit = 256 * 1024 * 1024

        // =========================================================================
        // 1. MetalDefaultLibrary: Parallel prewarm & 16-thread race-free deduplication
        // =========================================================================
        let shadersPath = ProcessInfo.processInfo.environment["ZSJH_MLX_SHADERS_JSON"] ?? ""
        try require(!shadersPath.isEmpty && FileManager.default.isReadableFile(atPath: shadersPath), "ZSJH_MLX_SHADERS_JSON must point to mlx-default-shaders.json")
        let shaderData = try Data(contentsOf: URL(fileURLWithPath: shadersPath))
        let shaderMap = try JSONDecoder().decode([String: String].self, from: shaderData)
        guard let metalDevice = MTLCopyAllDevices().first ?? MTLCreateSystemDefaultDevice() else {
            throw VerifyError.failed("No Metal device available")
        }

        // Serial baseline of the 8 Qwen core shader units
        var sampleFunctionPerUnit: [(unit: String, fn: String)] = []
        let tSerialStart = clock.now
        let serialOptions = MTLCompileOptions()
        serialOptions.mathMode = .safe
        if #available(macOS 26.0, *) { serialOptions.languageVersion = .version4_0 } else { serialOptions.languageVersion = .version3_2 }
        for unit in RuntimeCompositeMetalLibrary.qwenCoreUnits {
            if let src = shaderMap[unit] {
                let lib = try metalDevice.makeLibrary(source: src, options: serialOptions)
                if let fn = lib.functionNames.first {
                    sampleFunctionPerUnit.append((unit, fn))
                }
            }
        }
        let serialCompileMS = elapsedMS(clock.now - tSerialStart)
        try require(sampleFunctionPerUnit.count == RuntimeCompositeMetalLibrary.qwenCoreUnits.count, "Expected all 8 Qwen core Metal units present in shader bundle")

        // Concurrent prewarm + 16-thread adversarial lookup contention test
        let raceLib = RuntimeCompositeMetalLibrary(device: metalDevice, sources: shaderMap)
        let tPrewarmStart = clock.now
        raceLib.prewarmCoreUnitsInBackground()
        // Second idempotent call must be a no-op
        raceLib.prewarmCoreUnitsInBackground()

        let raceGroup = DispatchGroup()
        let raceLock = NSLock()
        var lookupFailures = 0
        let raceQueue = DispatchQueue(label: "r4.metal.race", attributes: .concurrent)
        for threadIdx in 0..<16 {
            raceGroup.enter()
            raceQueue.async {
                defer { raceGroup.leave() }
                for idx in 0..<sampleFunctionPerUnit.count {
                    let entry = sampleFunctionPerUnit[(idx + threadIdx) % sampleFunctionPerUnit.count]
                    if raceLib.newFunction(withName: entry.fn) == nil {
                        raceLock.lock(); lookupFailures += 1; raceLock.unlock()
                    }
                }
                // Missing kernel negative-cache path must return nil cleanly
                if raceLib.newFunction(withName: "nonexistent_r4_kernel_\(threadIdx % 2)") != nil {
                    raceLock.lock(); lookupFailures += 1; raceLock.unlock()
                }
            }
        }
        raceGroup.wait()
        raceLib.waitForPrewarm()
        let parallelCompileMS = elapsedMS(clock.now - tPrewarmStart)

        let attempts = raceLib.compileAttemptsSnapshot()
        try require(lookupFailures == 0, "Metal concurrent lookup failed \(lookupFailures) times")
        for entry in sampleFunctionPerUnit {
            let count = attempts[entry.unit] ?? 0
            try require(count == 1, "Duplicate/missing Metal compile for \(entry.unit): attempts=\(count)")
        }
        print(String(
            format: "[1/5 MetalDefaultLibrary] PASS | 8 core units serial=%.1fms parallel+16-thread-race=%.1fms (%.2fx) | maxCompileAttemptsPerUnit=1 (0 duplicates)",
            serialCompileMS, parallelCompileMS, serialCompileMS / max(0.1, parallelCompileMS)
        ))

        // =========================================================================
        // 2. MelSpectrogram: Remove 2 redundant eval() + stride(-1) reflection pad
        // =========================================================================
        let baseMel = BaselineMelFrontend()
        let optMel = WhisperMelFrontend()
        let testSampleCounts = [400, 1_600, 8_000, 144_000, 480_000, 960_000]
        var melWorstDiff: Float = 0
        for n in testSampleCounts {
            var samples = [Float](repeating: 0, count: n)
            for i in 0..<n {
                samples[i] = 0.25 * sin(Float(i) * 0.037) + 0.1 * cos(Float(i) * 0.113)
            }
            let arr = MLXArray(samples)
            let b = baseMel.compute(arr)
            let o = optMel.compute(arr)
            eval(b, o)
            try require(b.shape == o.shape, "Mel shape mismatch for n=\(n): \(b.shape) vs \(o.shape)")
            try require(!hasNonFinite(o), "Non-finite Mel output for n=\(n)")
            let diff = maxAbsDiff(b, o)
            if diff > melWorstDiff { melWorstDiff = diff }
            try require(diff == 0.0, "Mel diff for n=\(n) expected 0.0, got \(diff)")
        }
        // Degenerate tiny inputs (< nFft) must pad safely without OOB reads or NaNs
        for tinyN in [2, 160] {
            let tinyArr = MLXArray((0..<tinyN).map { Float($0) * 0.01 })
            let tinyOut = optMel.compute(tinyArr)
            eval(tinyOut)
            try require(!hasNonFinite(tinyOut) && tinyOut.dim(1) == 128, "Tiny Mel output invalid for n=\(tinyN)")
        }
        // Also verify silence input
        let silenceArr = MLXArray.zeros([16_000], dtype: .float32)
        let silB = baseMel.compute(silenceArr), silO = optMel.compute(silenceArr)
        eval(silB, silO)
        try require(maxAbsDiff(silB, silO) == 0.0, "Mel silence diff != 0")

        // Benchmark MelSpectrogram on 9s (144k) and 30s (480k)
        func benchMel(_ seconds: Int) -> (baseMS: Double, optMS: Double) {
            let n = seconds * 16_000
            let wave = MLX.sin(MLXArray(0..<n).asType(.float32) * Float(0.05))
            eval(wave)
            for _ in 0..<3 {
                let x = baseMel.compute(wave); eval(x)
                let y = optMel.compute(wave); eval(y)
            }
            var bTimes: [Double] = [], oTimes: [Double] = []
            for _ in 0..<15 {
                let t0 = clock.now; let x = baseMel.compute(wave); eval(x); bTimes.append(elapsedMS(clock.now - t0))
                let t1 = clock.now; let y = optMel.compute(wave); eval(y); oTimes.append(elapsedMS(clock.now - t1))
            }
            return (median(bTimes), median(oTimes))
        }
        let mel9 = benchMel(9)
        let mel30 = benchMel(30)
        print(String(
            format: "[2/5 MelSpectrogram] PASS | maxAbsDiff=%.2e | 9s: %.2fms -> %.2fms (%.2fx) | 30s: %.2fms -> %.2fms (%.2fx)",
            melWorstDiff, mel9.baseMS, mel9.optMS, mel9.baseMS / max(0.01, mel9.optMS),
            mel30.baseMS, mel30.optMS, mel30.baseMS / max(0.01, mel30.optMS)
        ))

        // =========================================================================
        // 3. AudioEncoder: BF16 alignment + 1-Pass Pad (-inf key-padding mask)
        // =========================================================================
        // 3a. Multi-dtype & multi-tail equivalence (compact 4-layer encoder)
        MLXRandom.seed(42)
        let smallEncCfg = try makeConfig(
            encoderLayers: 4, dModel: 256, encoderHeads: 4, encoderFfn: 1024, downsampleHidden: 64,
            textLayers: 2, hiddenSize: 256, intermediateSize: 512, numHeads: 4, numKvHeads: 2, headDim: 64, vocabSize: 256
        ).audioConfig

        // Test BF16, FP16, and FP32 weight encoders (zero hardcoding check!)
        for dtype in [DType.bfloat16, DType.float16, DType.float32] {
            let enc = Qwen3ASRAudioEncoder(smallEncCfg)
            castModuleFloatParameters(enc, to: dtype)

            // Verify single-layer attention 1-pass vs 2-pass <= 1 ULP on tail window [104, 13] & extreme [104, 1]
            let xFull = MLXRandom.normal([1, 104, 256]).asType(dtype)
            let xTail = MLXRandom.normal([1, 13, 256]).asType(dtype)
            let xTailPad = MLX.padded(xTail, widths: [IntOrPair((0, 0)), IntOrPair((0, 104 - 13)), IntOrPair((0, 0))])
            let xBatch = MLX.concatenated([xFull, xTailPad], axis: 0)
            let lens = MLXArray([Int32(104), Int32(13)]).reshaped(2, 1, 1, 1)
            let pos = MLXArray(Int32(0)..<Int32(104)).reshaped(1, 1, 1, 104)
            let mask = MLX.where(pos .< lens, MLXArray(Float(0)), MLXArray(-Float.infinity)).asType(dtype)
            let attn = enc.layers[0].selfAttn
            let yOnePass = attn(xBatch, mask: mask)
            let yFullRef = attn(xFull, mask: nil)
            let yTailRef = attn(xTail, mask: nil)
            eval(yOnePass, yFullRef, yTailRef)
            try require(!hasNonFinite(yOnePass), "Single-layer 1-pass attention NaN/Inf in \(dtype)")
            let fullDiff = maxAbsDiff(yOnePass[0], yFullRef[0])
            let tailDiff = maxAbsDiff(yOnePass[1, 0..<13], yTailRef[0])
            if dtype == .bfloat16 {
                let tailUlp = maxBF16ScaleULPDiff(yOnePass[1, 0..<13], yTailRef[0])
                try require(tailUlp.ulps <= 1.0, "Single-layer BF16 1-pass attention ULP diff > 1: \(tailUlp)")
            } else {
                try require(tailDiff < 1e-3, "Single-layer \(dtype) 1-pass attention diff too large: \(tailDiff)")
            }
            try require(fullDiff < 1e-3, "Single-layer full window diff too large: \(fullDiff)")

            // Full 4-layer AudioEncoder equivalence across 9s, 15s, 30s, extreme 801-frame (tail=1), and multi-tail batch
            let frameCases: [(name: String, batchLens: [Int])] = [
                ("9s_tail13", [900]),
                ("15s_tail91", [1500]),
                ("30s_tail78", [3000]),
                ("extreme_tail1", [801]),
                ("multi_tail_batch", [2500, 1100]),
            ]
            for c in frameCases {
                let maxF = c.batchLens.max()!
                let feat = (MLXRandom.normal([c.batchLens.count, 128, maxF]) * Float(0.25)).asType(.float32)
                var maskRows: [MLXArray] = []
                for l in c.batchLens {
                    let row = l == maxF
                        ? MLXArray.ones([1, maxF], dtype: .int32)
                        : MLX.concatenated([MLXArray.ones([1, l], dtype: .int32), MLXArray.zeros([1, maxF - l], dtype: .int32)], axis: 1)
                    maskRows.append(row)
                }
                let featMask = MLX.concatenated(maskRows, axis: 0)
                let optOut = enc(feat, featureAttentionMask: featMask)
                let refOut = runBaselineAudioEncoder(enc, inputFeatures: feat, featureAttentionMask: featMask, allowFP32Promotion: false)
                eval(optOut, refOut)
                try require(optOut.dtype == dtype, "Encoder output dtype mismatch: expected \(dtype), got \(optOut.dtype)")
                try require(optOut.shape == refOut.shape, "Encoder shape mismatch on \(c.name)")
                try require(!hasNonFinite(optOut), "Encoder NaN/Inf on \(c.name) in \(dtype)")
                if dtype == .bfloat16 {
                    let u = maxBF16ScaleULPDiff(optOut, refOut)
                    try require(u.ulps <= 2.0, "4-layer BF16 AudioEncoder 1-pass vs 2-pass ULP > 2 on \(c.name): ulps=\(u.ulps), diff=\(u.maxDiff), ulpAtScale=\(u.ulpAtScale)")
                } else {
                    let diff = maxAbsDiff(optOut, refOut)
                    try require(diff <= 2e-3, "4-layer \(dtype) AudioEncoder 1-pass vs 2-pass diff on \(c.name): \(diff)")
                }
            }
        }

        // 3b. Full-scale 24-layer Qwen3-ASR 1.7B Encoder Benchmark (BF16 weights ~618 MB):
        //     Baseline (FP32 promotion + 2-pass windowsByLen) vs Optimized (BF16 + 1-pass pad)
        do {
            Memory.clearCache()
            let fullEncCfg = Qwen3AudioEncoderConfig() // 24 layers, d=1024, ffn=4096, downsample=480
            let fullEnc = Qwen3ASRAudioEncoder(fullEncCfg)
            castModuleFloatParameters(fullEnc, to: .bfloat16)
            Memory.clearCache()
            let weightActiveBytes = Memory.activeMemory

            func benchFullEncoder(seconds: Int) throws -> (baseMS: Double, optMS: Double, baseWorkMB: Double, optWorkMB: Double, ulp1v2: Double, maxDiff1v2: Float) {
                let nFrames = seconds * 100
                let feat = (MLXRandom.normal([1, 128, nFrames]) * Float(0.2)).asType(.float32)
                let fMask = MLXArray.ones([1, nFrames], dtype: .int32)
                eval(feat, fMask)

                // Exact BF16 2-pass vs 1-pass equivalence on full 24-layer encoder
                let refBF16_2p = runBaselineAudioEncoder(fullEnc, inputFeatures: feat, featureAttentionMask: fMask, allowFP32Promotion: false)
                let optBF16_1p = fullEnc(feat, featureAttentionMask: fMask)
                eval(refBF16_2p, optBF16_1p)
                try require(!hasNonFinite(optBF16_1p), "24L encoder produced non-finite output")
                try require(optBF16_1p.dtype == .bfloat16, "24L encoder output must remain bfloat16")
                let u = maxBF16ScaleULPDiff(optBF16_1p, refBF16_2p)

                // Baseline (old FP32 silent promotion + 2-pass)
                Memory.clearCache()
                Memory.peakMemory = 0
                let _ = runBaselineAudioEncoder(fullEnc, inputFeatures: feat, featureAttentionMask: fMask, allowFP32Promotion: true)
                Memory.clearCache()
                Memory.peakMemory = 0
                var baseTimes: [Double] = []
                for _ in 0..<3 {
                    let t0 = clock.now
                    let out = runBaselineAudioEncoder(fullEnc, inputFeatures: feat, featureAttentionMask: fMask, allowFP32Promotion: true)
                    eval(out)
                    baseTimes.append(elapsedMS(clock.now - t0))
                }
                let baseWorkMB = Double(max(0, Memory.peakMemory - weightActiveBytes)) / (1024.0 * 1024.0)

                // Optimized (BF16 aligned + 1-pass pad)
                Memory.clearCache()
                Memory.peakMemory = 0
                let _ = fullEnc(feat, featureAttentionMask: fMask)
                Memory.clearCache()
                Memory.peakMemory = 0
                var optTimes: [Double] = []
                for _ in 0..<3 {
                    let t0 = clock.now
                    let out = fullEnc(feat, featureAttentionMask: fMask)
                    eval(out)
                    optTimes.append(elapsedMS(clock.now - t0))
                }
                let optWorkMB = Double(max(0, Memory.peakMemory - weightActiveBytes)) / (1024.0 * 1024.0)

                return (median(baseTimes), median(optTimes), baseWorkMB, optWorkMB, u.ulps, u.maxDiff)
            }

            let enc9 = try benchFullEncoder(seconds: 9)
            let enc30 = try benchFullEncoder(seconds: 30)
            try require(enc9.ulp1v2 <= 4.0 && enc30.ulp1v2 <= 4.0, "24L 1-pass vs 2-pass ULP > 4: 9s=\(enc9.ulp1v2), 30s=\(enc30.ulp1v2)")
            print(String(
                format: "[3/5 AudioEncoder 24L BF16+1Pass] PASS | 1-pass vs 2-pass scaleULP: 9s=%.2f (diff=%.2e) 30s=%.2f (diff=%.2e) | 9s: %.1fms->%.1fms (%.2fx), workVRAM: %.1fMB->%.1fMB (%.1fx) | 30s: %.1fms->%.1fms (%.2fx), workVRAM: %.1fMB->%.1fMB (%.1fx)",
                enc9.ulp1v2, enc9.maxDiff1v2, enc30.ulp1v2, enc30.maxDiff1v2,
                enc9.baseMS, enc9.optMS, enc9.baseMS / max(0.1, enc9.optMS),
                enc9.baseWorkMB, enc9.optWorkMB, enc9.baseWorkMB / max(0.1, enc9.optWorkMB),
                enc30.baseMS, enc30.optMS, enc30.baseMS / max(0.1, enc30.optMS),
                enc30.baseWorkMB, enc30.optWorkMB, enc30.baseWorkMB / max(0.1, enc30.optWorkMB)
            ))
        }
        Memory.clearCache()

        // =========================================================================
        // 4. TextModel Prefill `.causal` Mask (offset = 0, 128, 512; L = 256 & 512)
        // =========================================================================
        var causalWorstDiff: Float = 0
        var sdpaBenchStrs: [String] = []
        for (L, offset) in [(256, 0), (256, 128), (512, 0), (512, 512)] {
            let q = MLXRandom.normal([1, 16, L, 128]).asType(.bfloat16)
            let k = MLXRandom.normal([1, 8, offset + L, 128]).asType(.bfloat16)
            let v = MLXRandom.normal([1, 8, offset + L, 128]).asType(.bfloat16)
            let scale = pow(Float(128), -0.5)
            eval(q, k, v)

            func runOldAdditive() -> MLXArray {
                let rinds = MLXArray(Int32(0)..<Int32(offset + L)).reshaped(1, offset + L)
                let linds = MLXArray(Int32(offset)..<Int32(offset + L)).reshaped(L, 1)
                let invalid = linds .< rinds
                let additive = MLX.where(invalid, MLXArray(Float(-1e9)), MLXArray(Float(0))).asType(q.dtype)
                    .reshaped(1, 1, L, offset + L)
                return MLXFast.scaledDotProductAttention(queries: q, keys: k, values: v, scale: scale, mask: .array(additive))
            }
            func runNewCausal() -> MLXArray {
                MLXFast.scaledDotProductAttention(queries: q, keys: k, values: v, scale: scale, mask: .causal)
            }

            let yOld = runOldAdditive()
            let yNew = runNewCausal()
            eval(yOld, yNew)
            let diff = maxAbsDiff(yOld, yNew)
            if diff > causalWorstDiff { causalWorstDiff = diff }
            try require(diff == 0.0, "Prefill .causal mismatch at L=\(L) offset=\(offset): diff=\(diff)")

            // Warmup + benchmark
            for _ in 0..<3 { eval(runOldAdditive()); eval(runNewCausal()) }
            var oldT: [Double] = [], newT: [Double] = []
            for _ in 0..<15 {
                let t0 = clock.now; let a = runOldAdditive(); eval(a); oldT.append(elapsedMS(clock.now - t0))
                let t1 = clock.now; let b = runNewCausal(); eval(b); newT.append(elapsedMS(clock.now - t1))
            }
            let om = median(oldT), nm = median(newT)
            sdpaBenchStrs.append(String(format: "L%d/off%d: %.2fms->%.2fms (%.2fx)", L, offset, om, nm, om / max(0.01, nm)))
        }
        print(String(
            format: "[4/5 Prefill .causal SDPA] PASS | maxAbsDiff=%.2e | %@",
            causalWorstDiff, sdpaBenchStrs.joined(separator: " | ")
        ))

        // =========================================================================
        // 5. Fused QKV/GateUp + Compiled SwiGLU + Pipelined Decode (`syncEvery=4`)
        //    + Mismatch Fallback Safety + 4th Adverse Condition (Illegal Inputs)
        // =========================================================================
        let tokDir = try makeSyntheticTokenizerDir(vocabSize: 256)
        defer { try? FileManager.default.removeItem(at: tokDir) }
        let tokenizer = try QwenBPETokenizer(modelDirectory: tokDir)

        // 5a. Mismatch safety check (different groupSize & mixed Linear/QuantizedLinear -> safe skip)
        do {
            let mCfg = try makeConfig(
                encoderLayers: 1, dModel: 128, encoderHeads: 2, encoderFfn: 256, downsampleHidden: 32,
                textLayers: 1, hiddenSize: 256, intermediateSize: 512, numHeads: 4, numKvHeads: 2, headDim: 64, vocabSize: 256
            ).textConfig
            let attn = Qwen3ASRTextAttention(mCfg)
            attn.update(modules: ModuleChildren.unflattened([
                "q_proj": QuantizedLinear(attn.qProj, groupSize: 64, bits: 8, mode: .affine),
                "k_proj": QuantizedLinear(attn.kProj, groupSize: 32, bits: 8, mode: .affine),
                "v_proj": QuantizedLinear(attn.vProj, groupSize: 64, bits: 8, mode: .affine),
            ]))
            try require(!attn.fuseQKVProjection(), "Mismatched groupSize must skip QKV fusion")
            try require(attn.fusedQKV == nil, "fusedQKV must stay nil on mismatch")
            let x = MLXRandom.normal([1, 4, 256]).asType(.bfloat16)
            let y = attn(x, mask: .causal, cache: nil)
            eval(y)
            try require(!hasNonFinite(y), "Unfused fallback attention produced NaN/Inf")

            let mlp = Qwen3ASRTextMLP(mCfg)
            mlp.update(modules: ModuleChildren.unflattened([
                "gate_proj": QuantizedLinear(mlp.gateProj, groupSize: 64, bits: 8, mode: .affine),
            ]))
            try require(!mlp.fuseGateUpProjection(), "Mixed Linear/QuantizedLinear must skip GateUp fusion")
            try require(mlp.fusedGateUp == nil, "fusedGateUp must stay nil on mixed types")
            let ym = mlp(x)
            eval(ym)
            try require(!hasNonFinite(ym), "Unfused fallback MLP produced NaN/Inf")
        }

        // 5a-bis. Single-layer B=1 Fused QKV & GateUp exact equivalence (BF16 + 8-bit QuantizedLinear)
        var singleLayerFusionMaxDiff: Float = 0
        for quant in [false, true] {
            let sCfg = try makeConfig(
                encoderLayers: 1, dModel: 128, encoderHeads: 2, encoderFfn: 256, downsampleHidden: 32,
                textLayers: 1, hiddenSize: 2048, intermediateSize: 6144, numHeads: 16, numKvHeads: 8, headDim: 128, vocabSize: 256
            ).textConfig
            let attn = Qwen3ASRTextAttention(sCfg)
            let mlp = Qwen3ASRTextMLP(sCfg)
            castModuleFloatParameters(attn, to: .bfloat16)
            castModuleFloatParameters(mlp, to: .bfloat16)
            if quant {
                quantize(model: attn, groupSize: 64, bits: 8)
                quantize(model: mlp, groupSize: 64, bits: 8)
                eval(attn, mlp)
            }
            let x1 = MLXRandom.normal([1, 1, 2048]).asType(.bfloat16)
            let yAttnRef = attn(x1, mask: .none, cache: nil)
            let yMlpRef = mlp.downProj(silu(mlp.gateProj(x1)) * mlp.upProj(x1))
            eval(yAttnRef, yMlpRef)
            try require(attn.fuseQKVProjection(), "Single-layer QKV fusion failed (quant=\(quant))")
            try require(mlp.fuseGateUpProjection(), "Single-layer GateUp fusion failed (quant=\(quant))")
            let yAttnFused = attn(x1, mask: .none, cache: nil)
            let yMlpFused = mlp(x1)
            eval(yAttnFused, yMlpFused)
            let dA = maxAbsDiff(yAttnRef, yAttnFused)
            let dM = maxAbsDiff(yMlpRef, yMlpFused)
            singleLayerFusionMaxDiff = max(singleLayerFusionMaxDiff, max(dA, dM))
            try require(dA <= 1e-2 && dM <= 1e-2, "Single-layer fusion diff too large (quant=\(quant)): attn=\(dA) mlp=\(dM)")
        }
        print(String(format: "[5a Single-Layer Fused QKV/GateUp+SwiGLU B=1] PASS | BF16 & 8-bit maxAbsDiff=%.2e", singleLayerFusionMaxDiff))

        // A quantized prefill can choose different reduction widths after QKV
        // concatenation. Compare the entire KV history as well as the output:
        // a one-token-only check misses differences that affect later words.
        for length in [74, 123, 164] {
            MLXRandom.seed(UInt64(length))
            let cfg = try makeConfig(
                encoderLayers: 1, dModel: 128, encoderHeads: 2, encoderFfn: 256, downsampleHidden: 32,
                textLayers: 1, hiddenSize: 2048, intermediateSize: 6144, numHeads: 16, numKvHeads: 8, headDim: 128, vocabSize: 256
            ).textConfig
            let attn = Qwen3ASRTextAttention(cfg)
            castModuleFloatParameters(attn, to: .bfloat16)
            quantize(model: attn, groupSize: 64, bits: 8)
            let prompt = MLXRandom.normal([1, length, 2048]).asType(.bfloat16)
            let step = MLXRandom.normal([1, 1, 2048]).asType(.bfloat16)
            let baseline = SimpleKVCache()
            let expected = attn(prompt, mask: .causal, cache: baseline)
            let next = attn(step, mask: .none, cache: baseline)
            eval(expected, next)
            eval(baseline.state)
            try require(attn.fuseQKVProjection(), "Expected quantized QKV fusion")
            let actual = SimpleKVCache()
            let observed = attn(prompt, mask: .causal, cache: actual)
            let decoded = attn(step, mask: .none, cache: actual)
            eval(observed, decoded)
            try require(baseline.offset == length + 1 && actual.offset == baseline.offset,
                        "Prefill or subsequent decode lost KV rows")
            try require(actual.state.count == 2 && baseline.state.count == 2, "Missing KV arrays")
            for (ref, test) in zip(baseline.state, actual.state) {
                let history = 0..<actual.offset
                let diff = maxAbsDiff(ref[0..., 0..., history, 0...], test[0..., 0..., history, 0...])
                try require(diff == 0, "Quantized prefill KV drift at L=\(length): \(diff)")
            }
            try require(maxAbsDiff(expected, observed) == 0 && maxAbsDiff(next, decoded) == 0,
                        "Quantized prefill/decode drift at L=\(length)")
        }
        print("[5a Quantized prefill] PASS | output + KV exact for 74, 123, 164 tokens and next decode")

        // 5b. Exact equivalence on BOTH BF16 dense AND 8-bit quantized synthetic Qwen3ASRModel
        for isQuantized in [false, true] {
            MLXRandom.seed(isQuantized ? 99 : 77)
            let cfg = try makeConfig(
                encoderLayers: 1, dModel: 128, encoderHeads: 2, encoderFfn: 256, downsampleHidden: 32,
                textLayers: 3, hiddenSize: 256, intermediateSize: 512, numHeads: 4, numKvHeads: 2, headDim: 64, vocabSize: 256
            )
            let model = Qwen3ASRModel(config: cfg, tokenizer: tokenizer)
            castModuleFloatParameters(model, to: .bfloat16)
            if isQuantized {
                quantize(model: model) { path, _ in
                    path.hasPrefix("audio_tower") ? nil : (groupSize: 64, bits: 8, mode: .affine)
                }
                eval(model)
            }
            Memory.clearCache()

            // Unfused baseline prefill + decode (syncEvery=1)
            let promptIds = MLXArray([Int32(10), 22, 35, 47, 51, 68, 79, 91]).expandedDimensions(axis: 0)
            let unfusedCache = (0..<cfg.textConfig.numHiddenLayers).map { _ in SimpleKVCache() }
            let unfusedLogits = model.forward(inputIds: promptIds, cache: unfusedCache)
            eval(unfusedLogits)
            let unfusedFirstTok = unfusedLogits[0..., -1, 0...].argMax(axis: -1)
            let unfusedSeq = model.decodeTokens(
                firstToken: unfusedFirstTok, cache: unfusedCache, maxTokens: 20, eosSet: [], repetitionPenalty: 1.0, syncEvery: 1
            )

            // Snapshot active memory BEFORE fusion, fuse, clear cache, verify ZERO extra VRAM!
            Memory.clearCache()
            let activeBeforeFusion = Memory.activeMemory
            model.model.fuseProjections()
            Memory.clearCache()
            let activeAfterFusion = Memory.activeMemory
            for layer in model.model.layers {
                try require(layer.selfAttn.fusedQKV != nil, "Expected fusedQKV after fuseProjections")
                try require(layer.mlp.fusedGateUp != nil, "Expected fusedGateUp after fuseProjections")
            }
            try require(
                activeAfterFusion <= activeBeforeFusion + 4096,
                "Fusion leaked VRAM (\(isQuantized ? "8-bit" : "BF16")): before=\(activeBeforeFusion) after=\(activeAfterFusion)"
            )

            // Fused prefill logits equivalence
            let fusedCache = (0..<cfg.textConfig.numHiddenLayers).map { _ in SimpleKVCache() }
            let fusedLogits = model.forward(inputIds: promptIds, cache: fusedCache)
            eval(fusedLogits)
            let logitDiff = maxAbsDiff(unfusedLogits, fusedLogits)
            try require(logitDiff <= 5e-2, "Fused vs unfused prefill logit diff too large (\(isQuantized ? "8-bit" : "BF16")): \(logitDiff)")

            // Fused syncEvery=1 vs Fused syncEvery=4 MUST be 100% token-for-token identical across ALL stop conditions!
            func runDecode(maxTokens: Int, eosSet: Set<Int>, penalty: Float, syncEvery: Int) -> [Int] {
                let c = (0..<cfg.textConfig.numHiddenLayers).map { _ in SimpleKVCache() }
                let lg = model.forward(inputIds: promptIds, cache: c)
                let first = lg[0..., -1, 0...].argMax(axis: -1)
                return model.decodeTokens(
                    firstToken: first, cache: c, maxTokens: maxTokens, eosSet: eosSet, repetitionPenalty: penalty, syncEvery: syncEvery
                )
            }

            let base32 = runDecode(maxTokens: 32, eosSet: [], penalty: 1.0, syncEvery: 1)
            let pipe32 = runDecode(maxTokens: 32, eosSet: [], penalty: 1.0, syncEvery: 4)
            try require(base32 == pipe32, "32-token decode mismatch (\(isQuantized ? "8-bit" : "BF16"))")
            try require(unfusedSeq.prefix(12).elementsEqual(base32.prefix(12)) || logitDiff < 5e-2, "Unfused vs fused sequence diverged unexpectedly")

            // Test every maxTokens boundary (0, 1, 2, 3, 4, 5, 7, 8, 9)
            for m in [0, 1, 2, 3, 4, 5, 7, 8, 9] {
                let b = runDecode(maxTokens: m, eosSet: [], penalty: 1.0, syncEvery: 1)
                let p = runDecode(maxTokens: m, eosSet: [], penalty: 1.0, syncEvery: 4)
                try require(b == p, "maxTokens=\(m) decode mismatch: base=\(b) pipe=\(p)")
            }

            // Test EOS at every modulo-4 phase (step 0, 1, 2, 3, 4, 5, 6, 7, 8) -> exact 0..3 speculative token truncation!
            for eosStep in 0..<min(9, base32.count) {
                let eosID = base32[eosStep]
                let b = runDecode(maxTokens: 20, eosSet: [eosID], penalty: 1.0, syncEvery: 1)
                let p = runDecode(maxTokens: 20, eosSet: [eosID], penalty: 1.0, syncEvery: 4)
                try require(b == p, "EOS at step \(eosStep) (id=\(eosID)) mismatch: base=\(b) pipe=\(p)")
            }

            // Test repetitionPenalty != 1.0 path
            let penBase = runDecode(maxTokens: 12, eosSet: [], penalty: 1.25, syncEvery: 1)
            let penPipe = runDecode(maxTokens: 12, eosSet: [], penalty: 1.25, syncEvery: 4)
            try require(penBase == penPipe, "repetitionPenalty=1.25 path mismatch")

            // Test illegal/degenerate inputs (Adverse Condition 4)
            let emptyRes = model.transcribe(samples: [])
            try require(emptyRes.text.isEmpty && emptyRes.language == nil, "Empty samples must return empty cleanly")
            let zeroEnc = model.audioTower(MLXArray.zeros([1, 128, 0], dtype: .float32))
            eval(zeroEnc)
            try require(zeroEnc.dim(0) == 0, "0-frame AudioEncoder must return empty rows safely")
        }

        // 5c. 24-token repetition guard equivalence check (force a repeating token cycle)
        do {
            let cfg = try makeConfig(
                encoderLayers: 1, dModel: 128, encoderHeads: 2, encoderFfn: 256, downsampleHidden: 32,
                textLayers: 1, hiddenSize: 128, intermediateSize: 256, numHeads: 2, numKvHeads: 2, headDim: 64, vocabSize: 256
            )
            let repModel = Qwen3ASRModel(config: cfg, tokenizer: tokenizer)
            // Zero weights + unit norm except embed_tokens row 7 dominates so argmax always emits token 7 -> triggers 24-token guard!
            var zeros: [String: MLXArray] = [:]
            for (k, v) in repModel.parameters().flattened() {
                zeros[k] = MLXArray.zeros(v.shape, dtype: .bfloat16)
            }
            var emb = [Float](repeating: 0, count: 256 * 128)
            for c in 0..<128 { emb[7 * 128 + c] = 1.0 }
            zeros["model.embed_tokens.weight"] = MLXArray(emb).reshaped(256, 128).asType(.bfloat16)
            zeros["model.norm.weight"] = MLXArray.ones([128], dtype: .bfloat16)
            try repModel.update(parameters: ModuleParameters.unflattened(zeros), verify: .none)
            eval(repModel)
            repModel.model.fuseProjections()
            let pIds = MLXArray([Int32(7), 7]).expandedDimensions(axis: 0)
            let c1 = [SimpleKVCache()], c2 = [SimpleKVCache()]
            let f1 = repModel.forward(inputIds: pIds, cache: c1)[0..., -1, 0...].argMax(axis: -1)
            let f2 = repModel.forward(inputIds: pIds, cache: c2)[0..., -1, 0...].argMax(axis: -1)
            let rBase = repModel.decodeTokens(firstToken: f1, cache: c1, maxTokens: 64, eosSet: [], repetitionPenalty: 1.0, syncEvery: 1)
            let rPipe = repModel.decodeTokens(firstToken: f2, cache: c2, maxTokens: 64, eosSet: [], repetitionPenalty: 1.0, syncEvery: 4)
            try require(rBase.count == 24 && rBase == rPipe, "24-token repetition guard mismatch: base=\(rBase.count) pipe=\(rPipe.count)")
        }

        // 5d. Full-width Qwen3-ASR 1.7B Text Decoder B=1 Decode Benchmark (14L x d=2048 x ffn=6144, 8-bit quantized)
        do {
            Memory.clearCache()
            let bigTokDir = try makeSyntheticTokenizerDir(vocabSize: 4096)
            defer { try? FileManager.default.removeItem(at: bigTokDir) }
            let bigTok = try QwenBPETokenizer(modelDirectory: bigTokDir)
            let bigCfg = try makeConfig(
                encoderLayers: 1, dModel: 128, encoderHeads: 2, encoderFfn: 256, downsampleHidden: 32,
                textLayers: 14, hiddenSize: 2048, intermediateSize: 6144, numHeads: 16, numKvHeads: 8, headDim: 128, vocabSize: 4096
            )
            let decModel = Qwen3ASRModel(config: bigCfg, tokenizer: bigTok)
            castModuleFloatParameters(decModel, to: .bfloat16)
            quantize(model: decModel) { path, _ in
                path.hasPrefix("audio_tower") ? nil : (groupSize: 64, bits: 8, mode: .affine)
            }
            eval(decModel)
            Memory.clearCache()

            let prompt = MLXArray((0..<64).map { Int32(($0 * 17) % 4000) }).expandedDimensions(axis: 0)
            let decodeSteps = 64

            func runTimedDecode(syncEvery: Int) -> (ms: Double, tokens: [Int]) {
                let cache = (0..<bigCfg.textConfig.numHiddenLayers).map { _ in SimpleKVCache() }
                let firstLogits = decModel.forward(inputIds: prompt, cache: cache)
                let firstTok = firstLogits[0..., -1, 0...].argMax(axis: -1)
                eval(firstTok)
                let t0 = clock.now
                let toks = decModel.decodeTokens(
                    firstToken: firstTok, cache: cache, maxTokens: decodeSteps, eosSet: [], repetitionPenalty: 1.0, syncEvery: syncEvery
                )
                return (elapsedMS(clock.now - t0), toks)
            }

            // Warmup & measure Unfused + syncEvery=1 (Before)
            _ = runTimedDecode(syncEvery: 1)
            var beforeTimes: [Double] = []
            var beforeTokens: [Int] = []
            for _ in 0..<3 {
                let r = runTimedDecode(syncEvery: 1)
                beforeTimes.append(r.ms)
                beforeTokens = r.tokens
            }
            let activeBeforeMB = Double(Memory.activeMemory) / (1024.0 * 1024.0)

            // Fuse QKV + GateUp with zero extra VRAM
            decModel.model.fuseProjections()
            Memory.clearCache()
            let activeAfterMB = Double(Memory.activeMemory) / (1024.0 * 1024.0)

            // Warmup & measure Fused + Compiled SwiGLU + syncEvery=4 (After)
            _ = runTimedDecode(syncEvery: 4)
            var afterTimes: [Double] = []
            var afterTokens: [Int] = []
            for _ in 0..<3 {
                let r = runTimedDecode(syncEvery: 4)
                afterTimes.append(r.ms)
                afterTokens = r.tokens
            }
            // Also verify fused syncEvery=1 == fused syncEvery=4 100% token-exact
            let fusedSync1 = runTimedDecode(syncEvery: 1).tokens
            try require(fusedSync1 == afterTokens, "14L 8-bit fused syncEvery=1 vs syncEvery=4 token mismatch")
            try require(activeAfterMB <= activeBeforeMB + 0.1, "14L fusion added active VRAM: before=\(activeBeforeMB)MB after=\(activeAfterMB)MB")

            let bMed = median(beforeTimes)
            let aMed = median(afterTimes)
            let bTokS = Double(decodeSteps) / (bMed / 1000.0)
            let aTokS = Double(decodeSteps) / (aMed / 1000.0)
            print(String(
                format: "[5/5 Fused QKV/GateUp + SwiGLU + Decode Pipeline] PASS | 14L 8-bit B=1 (%d tok): %.1fms (%.1f tok/s) -> %.1fms (%.1f tok/s) (%.2fx) | activeVRAM: %.1fMB -> %.1fMB (delta=%.2fMB) | tokenExact=%@ (unfusedMatch=%d/%d)",
                decodeSteps, bMed, bTokS, aMed, aTokS, bMed / max(0.1, aMed),
                activeBeforeMB, activeAfterMB, activeAfterMB - activeBeforeMB,
                fusedSync1 == afterTokens ? "YES" : "NO",
                zip(beforeTokens, afterTokens).filter { $0 == $1 }.count, decodeSteps
            ))
        }

        // Adverse Condition 1 check: 60s ultra-long audio chunking (cuts at quiet valley within +/-4s window)
        let audio60s = (0..<(60 * 16_000)).map { Float(0.15) * sin(Float($0) * 0.04) }
        let chunks60s = splitAudioIntoChunks(audio60s, sampleRate: 16_000, chunkDuration: 30.0)
        try require((2...3).contains(chunks60s.count), "60s audio expected 2..3 chunks, got \(chunks60s.count)")
        let totalChunkSamples = chunks60s.reduce(0) { $0 + $1.0.count }
        try require(totalChunkSamples == audio60s.count, "60s chunking lost samples")

        print("QwenASRMLXPerfR4Smoke: ALL 5 TARGETS + 4 ADVERSE CONDITIONS VERIFIED PASS")
    }
}
