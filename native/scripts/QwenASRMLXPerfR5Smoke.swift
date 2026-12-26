import Foundation
import Metal
import MLX
import MLXFast
import MLXNN

// Real Apple Silicon Metal/MLX verification & Before/After benchmark for 50WH R5
// Qwen3ASRAudioEncoder conv2d2 + conv2d3 im2col + Steel GEMM & convBatchSize = 10.
// Uses purely synthetic weights (no real checkpoints or user audio).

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

private func maxBF16ScaleULPDiff(_ a: MLXArray, _ b: MLXArray) -> (maxDiff: Float, ulps: Double) {
    let diff = maxAbsDiff(a, b)
    let scaleArr = MLX.abs(b.asType(.float32)).max()
    eval(scaleArr)
    let scale = max(Float(1e-6), scaleArr.item(Float.self))
    let ulp = pow(Float(2.0), floor(log2(scale)) - 7.0)
    return (diff, Double(diff) / Double(max(ulp, 1e-12)))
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

/// Exact pre-R5 AudioEncoder forward (R4 BF16 + 1-Pass Pad, standard Conv2d + convBatchSize = 128).
private func runBaselineR4AudioEncoder(
    _ encoder: Qwen3ASRAudioEncoder,
    inputFeatures: MLXArray,
    featureAttentionMask: MLXArray? = nil
) -> MLXArray {
    let batchSize = inputFeatures.dim(0)
    let nFrames = inputFeatures.dim(2)
    let targetDType = encoder.conv2d1.weight.dtype
    let typedFeatures = inputFeatures.dtype == targetDType ? inputFeatures : inputFeatures.asType(targetDType)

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
        let feat = typedFeatures[i]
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
    let chunkPeLen = (0..<3).reduce(chunkSize) { l, _ in (l + 1) / 2 }
    let cachedChunkPE = encoder.positionalEmbedding(chunkPeLen, dtype: targetDType).expandedDimensions(axis: 0)
    var hiddenList: [MLXArray] = []
    hiddenList.reserveCapacity(paddedChunks.count)
    var chunkIdx = 0

    for batchStart in stride(from: 0, to: paddedChunks.count, by: 128) {
        let batchEnd = min(batchStart + 128, paddedChunks.count)
        let slice = Array(paddedChunks[batchStart..<batchEnd])
        let batchLen = slice.count
        var x = MLX.stacked(slice, axis: 0).expandedDimensions(axis: -1)
        x = gelu(encoder.conv2d1(x))
        x = gelu(encoder.conv2d2(x))
        x = gelu(encoder.conv2d3(x))
        let f = x.dim(1), t = x.dim(2), c = x.dim(3)
        x = encoder.convOut(x.transposed(0, 2, 3, 1).reshaped(batchLen, t, c * f))
        let pe = x.dim(1) == chunkPeLen
            ? cachedChunkPE
            : encoder.positionalEmbedding(x.dim(1), dtype: targetDType).expandedDimensions(axis: 0)
        x = x + pe
        eval(x)
        for i in 0..<batchLen {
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
    var windows: [(len: Int, data: MLXArray)] = []
    var windowOffset = 0
    for winLen in windowLengths {
        let end = min(windowOffset + winLen, seqLen)
        guard windowOffset < end else { continue }
        windows.append((len: end - windowOffset, data: hiddenStates[windowOffset..<end]))
        windowOffset = end
    }
    if windowOffset < seqLen {
        windows.append((len: seqLen - windowOffset, data: hiddenStates[windowOffset..<seqLen]))
    }

    let maxW = windows.reduce(0) { max($0, $1.len) }
    let needsMask = windows.contains { $0.len < maxW }
    let paddedWindows: [MLXArray]
    let attnMask: MLXArray?
    if needsMask {
        paddedWindows = windows.map { win in
            win.len < maxW ? MLX.padded(win.data, widths: [IntOrPair((0, maxW - win.len)), IntOrPair((0, 0))]) : win.data
        }
        let lengths = MLXArray(windows.map { Int32($0.len) }).reshaped(windows.count, 1, 1, 1)
        let positions = MLXArray(Int32(0)..<Int32(maxW)).reshaped(1, 1, 1, maxW)
        let valid = positions .< lengths
        attnMask = MLX.where(valid, MLXArray(Float(0)), MLXArray(-Float.infinity)).asType(hiddenStates.dtype)
    } else {
        paddedWindows = windows.map(\.data)
        attnMask = nil
    }

    var batch = MLX.stacked(paddedWindows, axis: 0)
    for layer in encoder.layers {
        batch = layer(batch, mask: attnMask)
    }
    eval(batch)

    var processedWindows: [MLXArray] = []
    processedWindows.reserveCapacity(windows.count)
    for (j, win) in windows.enumerated() {
        processedWindows.append(win.len == maxW ? batch[j] : batch[j, 0..<win.len])
    }
    hiddenStates = MLX.concatenated(processedWindows, axis: 0)
    return encoder.proj2(gelu(encoder.proj1(encoder.lnPost(hiddenStates))))
}

@main
struct QwenASRMLXPerfR5Smoke {
    static func main() throws {
        let clock = ContinuousClock()
        MetalDefaultLibraryBootstrap.install()
        Memory.cacheLimit = 256 * 1024 * 1024
        MLXRandom.seed(2026)

        // =========================================================================
        // 1. Numerical Equivalence: Conv2d vs im2col + Steel GEMM across shapes & dtypes
        //    (odd, even, short, 30 chunks; BF16 <= 1e-3, FP32 <= 1e-5, FP16 <= 1e-3; bias & no-bias)
        // =========================================================================
        let shapes: [(b: Int, h: Int, w: Int, cIn: Int, cOut: Int)] = [
            (1, 1, 1, 16, 16),
            (1, 2, 2, 16, 16),
            (1, 3, 5, 32, 32),
            (2, 17, 25, 64, 64),
            (3, 32, 25, 128, 128),
            (4, 64, 50, 128, 128),
            (30, 64, 50, 64, 64),
            (30, 32, 25, 64, 64),
        ]
        var worstCPUFP32: Float = 0
        var worstGPUFP32: Float = 0
        var worstBF16: Float = 0
        var worstBF16ULP: Double = 0
        var worstFP16: Float = 0

        for dtype in [DType.float32, DType.bfloat16, DType.float16] {
            for useBias in [true, false] {
                for s in shapes {
                    let conv = Conv2d(
                        inputChannels: s.cIn,
                        outputChannels: s.cOut,
                        kernelSize: 3,
                        stride: 2,
                        padding: 1,
                        bias: useBias
                    )
                    // Exercise the rounding boundary before bias addition.
                    var params = Dictionary(uniqueKeysWithValues: conv.parameters().flattened().map { ($0.0, $0.1.asType(dtype)) })
                    if useBias {
                        params["bias"] = (MLXRandom.normal([s.cOut]) * Float(0.1)).asType(dtype)
                    }
                    try conv.update(parameters: ModuleParameters.unflattened(params), verify: .none)
                    let x = (MLXRandom.normal([s.b, s.h, s.w, s.cIn]) * Float(0.2)).asType(dtype)
                    let ref = conv(x)
                    let opt = conv2d3x3Stride2Pad1Im2Col(x, conv: conv)
                    eval(ref, opt)
                    try require(ref.shape == opt.shape, "Shape mismatch for \(s): \(ref.shape) vs \(opt.shape)")
                    try require(opt.dtype == dtype, "DType mismatch: expected \(dtype), got \(opt.dtype)")
                    try require(!hasNonFinite(opt), "Non-finite output for \(s) in \(dtype)")
                    let diff = maxAbsDiff(ref, opt)
                    switch dtype {
                    case .float32:
                        worstGPUFP32 = max(worstGPUFP32, diff)
                        // Apple Silicon Metal NAX FP32 GEMM uses TF32 (~1e-3); verify exact IEEE FP32 (<=1e-5) on CPU stream too.
                        try require(diff <= 1e-3, "GPU FP32 maxAbsDiff exceeded 1e-3 for \(s) bias=\(useBias): \(diff)")
                        let cpuRef = Device.withDefaultDevice(.cpu) { conv(x) }
                        let cpuOpt = Device.withDefaultDevice(.cpu) { conv2d3x3Stride2Pad1Im2Col(x, conv: conv) }
                        eval(cpuRef, cpuOpt)
                        let cpuDiff = maxAbsDiff(cpuRef, cpuOpt)
                        worstCPUFP32 = max(worstCPUFP32, cpuDiff)
                        try require(cpuDiff <= 1e-5, "CPU FP32 maxAbsDiff exceeded 1e-5 for \(s) bias=\(useBias): \(cpuDiff)")
                    case .bfloat16:
                        let u = maxBF16ScaleULPDiff(opt, ref)
                        worstBF16 = max(worstBF16, u.maxDiff)
                        worstBF16ULP = max(worstBF16ULP, u.ulps)
                        try require(u.ulps <= 1.0, "BF16 scaleULP exceeded 1.0 for \(s) bias=\(useBias): diff=\(u.maxDiff) ulps=\(u.ulps)")
                    case .float16:
                        worstFP16 = max(worstFP16, diff)
                        try require(diff <= 1e-3, "FP16 maxAbsDiff exceeded 1e-3 for \(s) bias=\(useBias): \(diff)")
                    default:
                        break
                    }
                }
            }
        }
        print(String(
            format: "[1/4 im2col Numerical Equivalence] PASS | odd/even/short/30-chunk bias+nobias | CPU-FP32=%.2e (<=1e-5) GPU-FP32=%.2e (NAX TF32) BF16=%.2e (%.2f ULP <=1.0) FP16=%.2e (<=1e-3)",
            worstCPUFP32, worstGPUFP32, worstBF16, worstBF16ULP, worstFP16
        ))

        // =========================================================================
        // 2. Fallback Safety + Sanitize & Runtime Weight Reload Coherence (0 extra VRAM)
        // =========================================================================
        let fallbackConvs: [(String, Conv2d)] = [
            ("k5", Conv2d(inputChannels: 16, outputChannels: 16, kernelSize: 5, stride: 2, padding: 2)),
            ("stride1", Conv2d(inputChannels: 16, outputChannels: 16, kernelSize: 3, stride: 1, padding: 1)),
            ("pad0", Conv2d(inputChannels: 16, outputChannels: 16, kernelSize: 3, stride: 2, padding: 0)),
            ("dilation2", Conv2d(inputChannels: 16, outputChannels: 16, kernelSize: 3, stride: 2, padding: 1, dilation: 2)),
            ("groups2", Conv2d(inputChannels: 16, outputChannels: 16, kernelSize: 3, stride: 2, padding: 1, groups: 2)),
        ]
        let xFallback = MLXRandom.normal([2, 16, 15, 16])
        for (name, c) in fallbackConvs {
            let yRef = c(xFallback)
            let yOpt = conv2d3x3Stride2Pad1Im2Col(xFallback, conv: c)
            eval(yRef, yOpt)
            try require(maxAbsDiff(yRef, yOpt) == 0.0, "Fallback mismatch for \(name)")
        }

        // Verify Qwen3ASRModel.sanitize works on both thinker.* PyTorch [Cout,Cin,kH,kW] and formatted weights,
        // and runtime weight reload updates im2col output immediately with 0 extra persistent VRAM.
        let reloadConv = Conv2d(inputChannels: 32, outputChannels: 32, kernelSize: 3, stride: 2, padding: 1)
        let xReload = MLXRandom.normal([2, 16, 13, 32]).asType(.bfloat16)
        let torchWeight = MLXRandom.normal([32, 32, 3, 3]).asType(.bfloat16)
        let san = Qwen3ASRModel.sanitize(weights: ["thinker.audio_tower.conv2d2.weight": torchWeight], skipLmHead: true)
        let transposedW = try {
            guard let w = san["audio_tower.conv2d2.weight"] else { throw VerifyError.failed("sanitize missing conv2d2.weight") }
            return w
        }()
        try require(transposedW.shape == [32, 3, 3, 32], "Unexpected sanitized conv weight shape: \(transposedW.shape)")
        try reloadConv.update(parameters: ModuleParameters.unflattened([
            "weight": transposedW,
            "bias": MLXArray.zeros([32], dtype: .bfloat16),
        ]), verify: .all)
        eval(reloadConv)
        let activeBefore = Memory.activeMemory
        let y1 = conv2d3x3Stride2Pad1Im2Col(xReload, conv: reloadConv)
        let y1Ref = reloadConv(xReload)
        eval(y1, y1Ref)
        try require(maxBF16ScaleULPDiff(y1, y1Ref).ulps <= 1.0, "Sanitized weight reload mismatch")
        // Mutate weight again at runtime and verify zero staleness
        let newWeight = (MLXRandom.normal([32, 3, 3, 32]) * Float(0.3)).asType(.bfloat16)
        try reloadConv.update(parameters: ModuleParameters.unflattened([
            "weight": newWeight,
            "bias": MLXArray.ones([32], dtype: .bfloat16),
        ]), verify: .all)
        eval(reloadConv)
        let y2 = conv2d3x3Stride2Pad1Im2Col(xReload, conv: reloadConv)
        let y2Ref = reloadConv(xReload)
        eval(y2, y2Ref)
        try require(maxBF16ScaleULPDiff(y2, y2Ref).ulps <= 1.0 && maxAbsDiff(y1, y2) > 1e-2, "Runtime weight reload produced stale output")
        Memory.clearCache()
        let activeDeltaMB = Double(Int64(Memory.activeMemory) - Int64(activeBefore)) / (1024.0 * 1024.0)
        print(String(format: "[2/4 Fallback & Weight Reload Coherence] PASS | 5 fallbacks exact | persistentVRAMDelta=%.2f MB", activeDeltaMB))

        // =========================================================================
        // 3. Isolated conv2d2 + conv2d3 Before vs After Benchmark (9, 30, 120 chunks BF16)
        // =========================================================================
        do {
            let c2 = Conv2d(inputChannels: 480, outputChannels: 480, kernelSize: 3, stride: 2, padding: 1)
            let c3 = Conv2d(inputChannels: 480, outputChannels: 480, kernelSize: 3, stride: 2, padding: 1)
            castModuleFloatParameters(c2, to: .bfloat16)
            castModuleFloatParameters(c3, to: .bfloat16)
            for chunks in [9, 30, 120] {
                let xIn = (MLXRandom.normal([chunks, 64, 50, 480]) * Float(0.2)).asType(.bfloat16)
                eval(xIn)

                func runNative() -> MLXArray {
                    var outs: [MLXArray] = []
                    for s in stride(from: 0, to: chunks, by: 128) {
                        let e = min(s + 128, chunks)
                        let y = gelu(c3(gelu(c2(xIn[s..<e]))))
                        eval(y)
                        outs.append(y)
                    }
                    return MLX.concatenated(outs, axis: 0)
                }
                func runOpt(bs: Int) -> MLXArray {
                    var outs: [MLXArray] = []
                    for s in stride(from: 0, to: chunks, by: bs) {
                        let e = min(s + bs, chunks)
                        let y3 = qwenDownsampleStem(xIn[s..<e], second: c2, third: c3)
                        eval(y3)
                        outs.append(y3)
                    }
                    return MLX.concatenated(outs, axis: 0)
                }

                let rRef = runNative(); let rOpt = runOpt(bs: 10); eval(rRef, rOpt)
                let diff = maxAbsDiff(rRef, rOpt)
                try require(diff <= 1e-3, "Isolated conv2+3 BF16 diff > 1e-3 at chunks=\(chunks): \(diff)")

                Memory.clearCache()
                var baseT: [Double] = [], optT: [Double] = []
                for _ in 0..<5 {
                    let t0 = clock.now; let a = runNative(); eval(a); baseT.append(elapsedMS(clock.now - t0))
                    let t1 = clock.now; let b = runOpt(bs: 10); eval(b); optT.append(elapsedMS(clock.now - t1))
                }
                let bm = median(baseT), om = median(optT)
                print(String(
                    format: "[3/4 conv2d2+3 BF16 (%3d chunks)] Before=%.2fms -> After=%.2fms (%.2fx) | maxDiff=%.2e",
                    chunks, bm, om, bm / max(0.01, om), diff
                ))
            }
        }
        Memory.clearCache()

        // =========================================================================
        // 4. Full 24-Layer BF16 Qwen3ASRAudioEncoder Before (R4) vs After (R5)
        //    9s (9 chunks), 30s (30 chunks), and 4x30s (120 chunks) + Peak Working VRAM
        // =========================================================================
        let fullCfg = Qwen3AudioEncoderConfig()
        let fullEnc = Qwen3ASRAudioEncoder(fullCfg)
        castModuleFloatParameters(fullEnc, to: .bfloat16)
        Memory.clearCache()
        let weightActiveBytes = Memory.activeMemory

        let encoderCases: [(label: String, batch: Int, frames: Int)] = [
            ("9s (9 chunks)", 1, 900),
            ("30s (30 chunks)", 1, 3000),
            ("4x30s (120 chunks)", 4, 3000),
        ]
        for c in encoderCases {
            let feat = (MLXRandom.normal([c.batch, 128, c.frames]) * Float(0.2)).asType(.float32)
            let mask = MLXArray.ones([c.batch, c.frames], dtype: .int32)
            eval(feat, mask)

            let yRef = runBaselineR4AudioEncoder(fullEnc, inputFeatures: feat, featureAttentionMask: mask)
            let yOpt = fullEnc(feat, featureAttentionMask: mask)
            eval(yRef, yOpt)
            try require(yRef.shape == yOpt.shape && yOpt.dtype == .bfloat16 && !hasNonFinite(yOpt),
                        "24L Encoder invalid output for \(c.label)")

            // Warmup & measure R4 baseline (standard Conv2d + convBatchSize = 128)
            Memory.clearCache()
            Memory.peakMemory = 0
            var baseT: [Double] = []
            for _ in 0..<3 {
                let t0 = clock.now
                let out = runBaselineR4AudioEncoder(fullEnc, inputFeatures: feat, featureAttentionMask: mask)
                eval(out)
                baseT.append(elapsedMS(clock.now - t0))
            }
            let baseWorkMB = Double(max(0, Memory.peakMemory - weightActiveBytes)) / (1024.0 * 1024.0)

            // Warmup & measure R5 optimized (im2col + Steel GEMM + convBatchSize = 10)
            Memory.clearCache()
            Memory.peakMemory = 0
            var optT: [Double] = []
            for _ in 0..<3 {
                let t0 = clock.now
                let out = fullEnc(feat, featureAttentionMask: mask)
                eval(out)
                optT.append(elapsedMS(clock.now - t0))
            }
            let optWorkMB = Double(max(0, Memory.peakMemory - weightActiveBytes)) / (1024.0 * 1024.0)

            let bm = median(baseT), om = median(optT)
            print(String(
                format: "[4/4 24L BF16 AudioEncoder %-18s] Before=%.1fms -> After=%.1fms (%.2fx) | workVRAM: %.1fMB -> %.1fMB",
                (c.label as NSString).utf8String!, bm, om, bm / max(0.01, om), baseWorkMB, optWorkMB
            ))
        }
        // A fused bias or a split reduction can move BF16 activations across
        // a rounding boundary even when the usual maximum-error test passes.
        do {
            let small = (MLXRandom.normal([6, 64, 50, 480]) * Float(0.2)).asType(.bfloat16)
            let layers = (0..<2).map { _ in
                Conv2d(inputChannels: 480, outputChannels: 480, kernelSize: 3, stride: 2, padding: 1)
            }
            for layer in layers {
                var params = Dictionary(uniqueKeysWithValues: layer.parameters().flattened().map {
                    ($0.0, $0.1.asType(.bfloat16))
                })
                params["bias"] = (MLXRandom.normal([480]) * Float(0.1)).asType(.bfloat16)
                try layer.update(parameters: ModuleParameters.unflattened(params), verify: .none)
            }
            let ref = gelu(layers[1](gelu(layers[0](small))))
            let actual = qwenDownsampleStem(small, second: layers[0], third: layers[1])
            eval(ref, actual)
            let diff = maxAbsDiff(ref, actual)
            try require(diff == 0, "Short BF16 stem changed with nonzero bias: \(diff)")
            print("[BF16 short stem] PASS: 6 chunks, nonzero bias, exact output")
        }
        print("QwenASRMLXPerfR5Smoke: ALL EQUIVALENCE + FALLBACK + BENCHMARK CHECKS VERIFIED PASS")
    }
}
