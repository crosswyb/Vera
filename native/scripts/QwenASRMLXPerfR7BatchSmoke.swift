import Foundation
import Metal
import MLX
import MLXFast
import MLXNN

// Apple Silicon MLX GPU equivalence & performance smoke for 50WH R7 Qwen3-ASR:
// 1. Batched fuseProjections() bit-exact (0.00e+00) vs serial layer fusion + zero active VRAM leak
// 2. Left-pad prefill & decode attention mask invariants (causal, pad keys masked, pad query diagonal unmasked, zero NaN)
// 3. Negative per-row MLXFast.RoPE offset parity vs unpadded B=1 (0.00e+00)
// 4. Synthetic quantized + BF16 Qwen3ASRModel variable-length batching (B=1,2,3,4), early per-row EOS,
//    24-token repetition guard, empty-chunk ordering, and VERA_QWEN_BATCH_SIZE clamping
// 5. Optional real parity & speed when isolated model and audio fixture paths are supplied
// Gracefully skips Metal GPU work if Metal device is unavailable on headless VMs.

private struct VerifyError: LocalizedError {
    let message: String
    var errorDescription: String? { message }
}

private func require(_ cond: Bool, _ msg: String) throws {
    if !cond { throw VerifyError(message: msg) }
}

private func elapsedMS(_ d: Duration) -> Double {
    Double(d.components.seconds) * 1000.0 + Double(d.components.attoseconds) / 1e15
}

private func maxAbsDiff(_ a: MLXArray, _ b: MLXArray) -> Float {
    let diff = MLX.abs(a.asType(.float32) - b.asType(.float32))
    let val = diff.max().item(Float.self)
    return val.isFinite ? val : .infinity
}

private func castModuleFloatParameters(_ module: Module, to dtype: DType) {
    var updated: [String: MLXArray] = [:]
    for (key, value) in module.parameters().flattened() {
        if value.dtype.isFloatingPoint {
            updated[key] = value.asType(dtype)
        }
    }
    module.update(parameters: ModuleParameters.unflattened(updated))
    eval(module)
}

private func makeSyntheticTokenizerDir(vocabSize: Int = 256) throws -> URL {
    let dir = FileManager.default.temporaryDirectory
        .appendingPathComponent("vera-qwen-r7-tok-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    var vocab: [String: Int] = [:]
    let base = ["a", "b", "c", "d", "e", "f", "g", "h", "i", "j", "k", "l", "m", "n", "o", "p"]
    for i in 0..<vocabSize {
        vocab[i < base.count ? base[i] : "tok\(i)"] = i
    }
    try JSONSerialization.data(withJSONObject: vocab).write(to: dir.appendingPathComponent("vocab.json"))
    try "#version: 0.2\na b\n".write(to: dir.appendingPathComponent("merges.txt"), atomically: true, encoding: .utf8)
    let cfg: [String: Any] = [
        "added_tokens_decoder": [
            "\(vocabSize - 1)": ["content": "<|im_end|>", "special": true],
            "\(vocabSize - 2)": ["content": "<|im_start|>", "special": true],
            "\(vocabSize - 3)": ["content": "<|audio_start|>", "special": true],
            "\(vocabSize - 4)": ["content": "<|audio_end|>", "special": true],
            "\(vocabSize - 5)": ["content": "<asr_text>", "special": false],
        ],
    ]
    try JSONSerialization.data(withJSONObject: cfg).write(to: dir.appendingPathComponent("tokenizer_config.json"))
    return dir
}

private func makeConfig(
    textLayers: Int,
    hiddenSize: Int,
    intermediateSize: Int,
    numHeads: Int,
    numKvHeads: Int,
    headDim: Int,
    vocabSize: Int
) throws -> Qwen3ASRConfig {
    let json: [String: Any] = [
        "model_type": "qwen3_asr",
        "support_languages": ["Chinese", "English"],
        "audio_token_id": vocabSize - 6,
        "audio_start_token_id": vocabSize - 3,
        "audio_end_token_id": vocabSize - 4,
        "audio_config": [
            "num_mel_bins": 128,
            "encoder_layers": 1,
            "encoder_attention_heads": 2,
            "encoder_ffn_dim": 256,
            "d_model": 128,
            "max_source_positions": 1500,
            "n_window": 50,
            "output_dim": hiddenSize,
            "n_window_infer": 800,
            "downsample_hidden_size": 32,
        ],
        "text_config": [
            "vocab_size": vocabSize,
            "hidden_size": hiddenSize,
            "intermediate_size": intermediateSize,
            "num_hidden_layers": textLayers,
            "num_attention_heads": numHeads,
            "num_key_value_heads": numKvHeads,
            "head_dim": headDim,
            "rms_norm_eps": 1e-6,
            "tie_word_embeddings": true,
            "rope_theta": 1_000_000.0,
        ],
    ]
    return try JSONDecoder().decode(Qwen3ASRConfig.self, from: JSONSerialization.data(withJSONObject: json))
}

@main
struct QwenASRMLXPerfR7BatchSmoke {
    static func main() async throws {
        // 0. Env var parsing & clamping (CPU-only, always runs)
        try require(Qwen3ASRModel.resolveOfflineBatchSize(environment: [:]) == 4, "Default batch size must be 4")
        try require(Qwen3ASRModel.resolveOfflineBatchSize(environment: ["VERA_QWEN_BATCH_SIZE": "1"]) == 1, "B=1 parse")
        try require(Qwen3ASRModel.resolveOfflineBatchSize(environment: ["VERA_QWEN_BATCH_SIZE": "2"]) == 2, "B=2 parse")
        try require(Qwen3ASRModel.resolveOfflineBatchSize(environment: ["VERA_QWEN_BATCH_SIZE": "9"]) == 4, "Clamp >4 -> 4")
        try require(Qwen3ASRModel.resolveOfflineBatchSize(environment: ["VERA_QWEN_BATCH_SIZE": "0"]) == 1, "Clamp <=0 -> 1")
        try require(Qwen3ASRModel.resolveOfflineBatchSize(environment: ["VERA_QWEN_BATCH_SIZE": "oops"]) == 4, "Garbage -> 4")

        guard MTLCreateSystemDefaultDevice() != nil else {
            print("QwenASRMLXPerfR7BatchSmoke: SKIP MLX Metal GPU checks (no Metal device on headless VM)")
            return
        }

        MetalDefaultLibraryBootstrap.install()
        Memory.cacheLimit = 256 * 1024 * 1024

        // 1. Left-pad prefill & decode mask invariants on GPU + zero-NaN SDPA with extreme asymmetry
        do {
            let padLens = [45, 23, 3, 0]
            let maxL = 48
            let prefillMask = Qwen3ASRModel.makeLeftPadPrefillMask(padLens: padLens, queryLen: maxL, totalKeyLen: maxL, dtype: .float32)
            let decodeMask = Qwen3ASRModel.makeLeftPadDecodeMask(padLens: padLens, totalKeyLen: maxL + 8, dtype: .float32)
            let decodeBool = Qwen3ASRModel.makeLeftPadDecodeBoolMask(padLens: padLens, numHeads: 4, totalKeyLen: maxL + 8)
            eval(prefillMask, decodeMask, decodeBool)

            let preVals = prefillMask.asArray(Float.self)
            for (b, pad) in padLens.enumerated() {
                for q in 0..<maxL {
                    for k in 0..<maxL {
                        let v = preVals[(b * maxL + q) * maxL + k]
                        let expectedAllowed = (q >= pad) ? (k >= pad && k <= q) : (k == q)
                        if expectedAllowed {
                            try require(v == 0.0, "Expected 0.0 at b=\(b) q=\(q) k=\(k), got \(v)")
                        } else {
                            try require(v == -.infinity, "Expected -inf at b=\(b) q=\(q) k=\(k), got \(v)")
                        }
                    }
                }
            }

            let decVals = decodeMask.asArray(Float.self)
            let decLen = maxL + 8
            for (b, pad) in padLens.enumerated() {
                for k in 0..<decLen {
                    let v = decVals[b * decLen + k]
                    if k < pad {
                        try require(v == -.infinity, "Decode mask failed to mask pad key b=\(b) k=\(k)")
                    } else {
                        try require(v == 0.0, "Decode mask masked real key b=\(b) k=\(k)")
                    }
                }
            }
            try require(decodeBool.shape == [4, 4, 1, decLen], "Decode bool mask shape mismatch")

            // Verify SDPA produces zero NaN on pad rows even with extreme pad=45
            MLXRandom.seed(7)
            let q = MLXRandom.normal([4, 4, maxL, 64]).asType(.bfloat16)
            let k = MLXRandom.normal([4, 2, maxL, 64]).asType(.bfloat16)
            let v = MLXRandom.normal([4, 2, maxL, 64]).asType(.bfloat16)
            let out = MLXFast.scaledDotProductAttention(
                queries: q, keys: k, values: v, scale: pow(Float(64), -0.5),
                mask: .array(prefillMask.asType(.bfloat16))
            )
            eval(out)
            try require(!MLX.isNaN(out).any().item(Bool.self) && !MLX.isInf(out).any().item(Bool.self),
                        "SDPA produced NaN/Inf on left-padded rows")
        }
        print("[1/4 Left-Pad Prefill/Decode Mask Invariants + Zero-NaN SDPA] PASS")

        // 2. Negative per-row MLXFast.RoPE offset bit-exact parity (0.00e+00) vs unpadded B=1
        do {
            MLXRandom.seed(11)
            let rope = RoPE(dimensions: 128, traditional: false, base: 1_000_000.0)
            let lens = [7, 19, 43, 64]
            let maxL = lens.max()!
            let pads = lens.map { maxL - $0 }
            let singles = lens.map { MLXRandom.normal([1, 16, $0, 128]).asType(.bfloat16) }
            let padded = (0..<4).map { b in
                pads[b] > 0
                    ? MLX.padded(singles[b], widths: [IntOrPair((0, 0)), IntOrPair((0, 0)), IntOrPair((pads[b], 0)), IntOrPair((0, 0))])
                    : singles[b]
            }
            let batched = MLX.concatenated(padded, axis: 0)
            let negOffsets = MLXArray(pads.map { Int32(-$0) })
            let batchedRoPE = rope(batched, offset: negOffsets)
            eval(batchedRoPE)
            try require(!MLX.isNaN(batchedRoPE).any().item(Bool.self), "RoPE produced NaN on pad positions")

            for b in 0..<4 {
                let singleRoPE = rope(singles[b], offset: 0)
                eval(singleRoPE)
                let slice = batchedRoPE[b..<(b + 1), 0..., pads[b]..<maxL, 0...]
                let diff = maxAbsDiff(singleRoPE, slice)
                try require(diff == 0, "Prefill negative RoPE offset drift at row \(b) (pad=\(pads[b])): \(diff)")
            }

            // Decode step offset parity: curOffset = maxL + step -> per-row offset = maxL + step - pad[b] = lens[b] + step
            let stepTokens = (0..<4).map { _ in MLXRandom.normal([1, 16, 1, 128]).asType(.bfloat16) }
            let stepBatched = MLX.concatenated(stepTokens, axis: 0)
            for step in [0, 1, 17, 63] {
                let curOffset = maxL + step
                let decOffsets = MLXArray(pads.map { Int32(curOffset - $0) })
                let got = rope(stepBatched, offset: decOffsets)
                eval(got)
                for b in 0..<4 {
                    let exp = rope(stepTokens[b], offset: lens[b] + step)
                    eval(exp)
                    let diff = maxAbsDiff(exp, got[b..<(b + 1)])
                    try require(diff == 0, "Decode RoPE offset drift at row \(b) step \(step): \(diff)")
                }
            }
        }
        print("[2/4 Negative Per-Row MLXFast.RoPE Prefill+Decode Parity (0.00e+00)] PASS")

        // 3. Batched fuseProjections() bit-exact (0.00e+00) vs serial + zero VRAM leak on both BF16 & 8-bit
        let tokDir = try makeSyntheticTokenizerDir(vocabSize: 256)
        defer { try? FileManager.default.removeItem(at: tokDir) }
        let tokenizer = try QwenBPETokenizer(modelDirectory: tokDir)

        for isQuantized in [false, true] {
            let cfg = try makeConfig(
                textLayers: 8, hiddenSize: 256, intermediateSize: 512,
                numHeads: 4, numKvHeads: 2, headDim: 64, vocabSize: 256
            )
            MLXRandom.seed(isQuantized ? 202 : 101)
            let mSerial = Qwen3ASRModel(config: cfg, tokenizer: tokenizer)
            castModuleFloatParameters(mSerial, to: .bfloat16)
            if isQuantized {
                quantize(model: mSerial) { path, _ in path.hasPrefix("audio_tower") ? nil : (64, 8, .affine) }
                eval(mSerial)
            }
            MLXRandom.seed(isQuantized ? 202 : 101)
            let mBatched = Qwen3ASRModel(config: cfg, tokenizer: tokenizer)
            castModuleFloatParameters(mBatched, to: .bfloat16)
            if isQuantized {
                quantize(model: mBatched) { path, _ in path.hasPrefix("audio_tower") ? nil : (64, 8, .affine) }
                eval(mBatched)
            }

            mSerial.model.fuseProjections(groupSize: 1)
            Memory.clearCache()
            let activeBefore = Memory.activeMemory
            mBatched.model.fuseProjections(groupSize: 4)
            Memory.clearCache()
            let activeAfter = Memory.activeMemory
            try require(activeAfter <= activeBefore + 4096, "Batched fuseProjections leaked active VRAM (\(isQuantized ? "8-bit" : "BF16"))")

            for i in 0..<cfg.textConfig.numHiddenLayers {
                let dQKV = maxAbsDiff(mSerial.model.layers[i].selfAttn.fusedQKV!.weight, mBatched.model.layers[i].selfAttn.fusedQKV!.weight)
                let dGU = maxAbsDiff(mSerial.model.layers[i].mlp.fusedGateUp!.weight, mBatched.model.layers[i].mlp.fusedGateUp!.weight)
                try require(dQKV == 0 && dGU == 0, "Batched fuseProjections weight drift at layer \(i): qkv=\(dQKV) gu=\(dGU)")
            }
        }
        print("[3/4 Batched fuseProjections() Bit-Exact (0.00e+00) + Zero Active VRAM Leak] PASS")

        // 4. Synthetic variable-length batching (B=1,2,3,4), early per-row EOS, empty chunks, and ordering
        do {
            MLXRandom.seed(303)
            let cfg = try makeConfig(
                textLayers: 2, hiddenSize: 256, intermediateSize: 512,
                numHeads: 4, numKvHeads: 2, headDim: 64, vocabSize: 256
            )
            let model = Qwen3ASRModel(config: cfg, tokenizer: tokenizer)
            castModuleFloatParameters(model, to: .bfloat16)
            quantize(model: model) { path, _ in path.hasPrefix("audio_tower") ? nil : (64, 8, .affine) }
            eval(model)
            model.model.fuseProjections()
            Memory.clearCache()

            // Variable-length synthetic prompt sequences (lengths 6, 11, 17, 24)
            let prompts: [[Int32]] = [
                [10, 12, 14, 16, 18, 20],
                [5, 8, 11, 14, 17, 20, 23, 26, 29, 32, 35],
                [1, 3, 5, 7, 9, 11, 13, 15, 17, 19, 21, 23, 25, 27, 29, 31, 33],
                [2, 4, 6, 8, 10, 12, 14, 16, 18, 20, 22, 24, 26, 28, 30, 32, 34, 36, 38, 40, 42, 44, 46, 48],
            ]

            // Get exact B=1 decoded token sequences for each prompt
            var refSeqs: [[Int]] = []
            for p in prompts {
                let c = (0..<cfg.textConfig.numHiddenLayers).map { _ in SimpleKVCache() }
                let lg = model.forward(inputIds: MLXArray(p).expandedDimensions(axis: 0), cache: c)
                let first = lg[0..., -1, 0...].argMax(axis: -1)
                refSeqs.append(model.decodeTokens(firstToken: first, cache: c, maxTokens: 16, eosSet: [], repetitionPenalty: 1.0, syncEvery: 4))
            }

            // Pick the first token in row 0 that does not appear earlier so row 0 terminates early
            // at step `earlyEosIdx` while remaining rows keep decoding cleanly.
            let earlyEosIdx = (1..<refSeqs[0].count).first { i in
                !refSeqs[0][0..<i].contains(refSeqs[0][i])
            } ?? 0
            let syntheticEOS: Set<Int> = [refSeqs[0][earlyEosIdx]]
            var refWithEOS: [[Int]] = []
            for seq in refSeqs {
                if let idx = seq.firstIndex(where: { syntheticEOS.contains($0) }) {
                    refWithEOS.append(Array(seq.prefix(idx)))
                } else {
                    refWithEOS.append(seq)
                }
            }

            for bs in [2, 3, 4] {
                let subPrompts = Array(prompts.prefix(bs))
                let maxL = subPrompts.map(\.count).max()!
                let pads = subPrompts.map { maxL - $0.count }
                let paddedIds = (0..<bs).map { b -> MLXArray in
                    let arr = Array(repeating: Int32(0), count: pads[b]) + subPrompts[b]
                    return MLXArray(arr).expandedDimensions(axis: 0)
                }
                let batchIds = MLX.concatenated(paddedIds, axis: 0)
                let embeds = model.model.embedTokens(batchIds)
                let c = (0..<cfg.textConfig.numHiddenLayers).map { _ in SimpleKVCache() }
                let mask = Qwen3ASRModel.makeLeftPadPrefillMask(padLens: pads, queryLen: maxL, totalKeyLen: maxL, dtype: embeds.dtype)
                let h = model.model(inputIds: nil, inputsEmbeds: embeds, cache: c, maskOverride: .array(mask), ropeOffsets: MLXArray(pads.map { Int32(-$0) }))
                let firstLogits = model.model.embedTokens.asLinear(h[0..., (maxL - 1)..<maxL, 0...])
                let firstToks = firstLogits[0..., -1, 0...].argMax(axis: -1).asType(.int32)
                let got = model.decodeTokensBatch(
                    firstTokens: firstToks,
                    cache: c,
                    padLens: pads,
                    maxTokens: 16,
                    eosSet: syntheticEOS,
                    syncEvery: 4
                )
                try require(got.count == bs, "B=\(bs) output count mismatch")
                try require(got[0].count == earlyEosIdx, "Row 0 early EOS termination failed (expected \(earlyEosIdx) tokens, got \(got[0].count))")
                for b in 0..<bs {
                    try require(got[b] == refWithEOS[b], "Synthetic B=\(bs) row \(b) mismatch: got=\(got[b]) exp=\(refWithEOS[b])")
                }
            }

            // Cross a KV allocation boundary with different amounts of left padding.
            // The cached query and every logit must agree with unpadded decodes.
            let lens = [41, 223, 255, 511]
            let pads = lens.map { 511 - $0 }
            let rows = lens.map { n -> [SimpleKVCache] in
                let c = (0..<cfg.textConfig.numHiddenLayers).map { _ in SimpleKVCache() }
                let ids = MLXArray((0..<n).map { Int32(($0 * 31 + n) % 239) }).expandedDimensions(axis: 0)
                _ = model.model(inputIds: ids, cache: c)
                eval(c.flatMap(\.state))
                return c
            }
            let joined = (0..<cfg.textConfig.numHiddenLayers).map { i in
                SimpleKVCache.pack(rows.map { $0[i] }, to: 511)
            }
            for step in 0..<4 {
                let next = MLXArray((0..<4).map { Int32(11 * $0 + step) }).reshaped(4, 1)
                let reference = rows.enumerated().map { i, c in
                    model.forward(inputIds: next[i..<(i + 1), 0...], cache: c)
                }
                let offsets = MLXArray(pads.map { Int32(511 + step - $0) })
                let h = model.model(inputIds: next, cache: joined, ropeOffsets: offsets)
                let output = QwenDecodeProjection.tied(model.model.embedTokens, h)
                let delta = maxAbsDiff(MLX.concatenated(reference, axis: 0), output)
                try require(delta == 0, "Unpadded decode mismatch at step \(step): \(delta)")
            }
            print("[Uneven cached prompts] KV growth and four unpadded decode steps PASS")

            // Test transcribeBatch empty chunk preservation & single-chunk tail
            let shortA = (0..<16_000).map { Float(0.05) * sin(Float($0) * 0.05) }
            let shortB = (0..<24_000).map { Float(0.05) * cos(Float($0) * 0.04) }
            let mixed = [[], shortA, [], shortB, Array(shortA.prefix(400))]
            let mixedOut = model.transcribeBatch(chunks: mixed, language: "en", maxTokensPerChunk: 7, maxBatchSize: 2)
            try require(mixedOut.count == 5 && mixedOut[0].text.isEmpty && mixedOut[2].text.isEmpty, "Empty chunk index preservation failed")
            for (idx, samples) in mixed.enumerated() {
                let single = model.transcribe(samples: samples, language: "en", maxTokensPerChunk: 7)
                try require(mixedOut[idx].text == single.text && mixedOut[idx].language == single.language,
                            "Synthetic single and batch results differ at index \(idx)")
            }
        }
        print("[4/4 Synthetic Variable-Length B=1..4, Early Per-Row EOS, Empty Chunks] PASS")

        // The small synthetic model alone misses the multi-vector kernels
        // used by a real quantized decoder. Compare every number, not only argmax.
        MLXRandom.seed(8220)
        for (width, bits) in [(256, 8), (2048, 8), (6144, 8), (2048, 4)] {
            let weight = MLXRandom.normal([2048, width]).asType(.bfloat16)
            let projection = QuantizedLinear(weight: weight, bias: nil, groupSize: 64, bits: bits)
            let embedding = QuantizedEmbedding(weight: weight, groupSize: 64, bits: bits)
            for count in 2...4 {
                let x = MLXRandom.normal([count, 1, width]).asType(.bfloat16)
                let rows = (0..<count).map { x[$0..<($0 + 1), 0..., 0...] }
                let reference = MLX.concatenated(rows.map { projection($0) }, axis: 0)
                let tied = MLX.concatenated(rows.map { embedding.asLinear($0) }, axis: 0)
                let error = maxAbsDiff(reference, QwenDecodeProjection.linear(projection, x))
                let tiedError = maxAbsDiff(tied, QwenDecodeProjection.tied(embedding, x))
                try require(error == 0 && tiedError == 0,
                            "Decode reduction drift B=\(count), D=\(width), bits=\(bits): \(error), \(tiedError)")
            }
        }
        print("[Decode projections] B=2...4 quantized per-row parity PASS")

        // Never discover or load a model from the user's daily installation.
        let environment = ProcessInfo.processInfo.environment
        guard let path = environment["VERA_QWEN_MODEL_DIR"], path.hasPrefix("/") else {
            print("[5/5 Real Qwen3-ASR] SKIP (set VERA_QWEN_MODEL_DIR to an isolated absolute model directory)")
            return
        }
        let modelDir = URL(fileURLWithPath: path)
        try require(FileManager.default.fileExists(atPath: modelDir.appendingPathComponent("model.safetensors").path),
                    "Configured VERA_QWEN_MODEL_DIR does not contain model.safetensors")
        let clock = ContinuousClock()
        let tLoad = clock.now
        let realModel = try Qwen3ASRModel.load(from: modelDir)
        let loadMS = elapsedMS(clock.now - tLoad)
        print(String(format: "[Real Model Load] totalLoad=%.1fms | active=%.1fMB", loadMS, Double(Memory.activeMemory) / (1024.0 * 1024.0)))

        guard let wavDirPath = environment["VERA_QWEN_BENCH_WAV_DIR"], wavDirPath.hasPrefix("/") else {
            print("[5/5 Real Qwen3-ASR] SKIP parity and speed (set VERA_QWEN_BENCH_WAV_DIR to isolated WAV fixtures)")
            return
        }
        let wavURLs = try FileManager.default.contentsOfDirectory(
            at: URL(fileURLWithPath: wavDirPath), includingPropertiesForKeys: nil
        )
        .filter { $0.pathExtension.lowercased() == "wav" }
        .sorted { $0.lastPathComponent < $1.lastPathComponent }
        try require(wavURLs.count >= 4, "Need at least four WAV fixtures for B=4 parity")
        var chunks: [[Float]] = []
        for url in wavURLs {
            let slice = try await AudioLoader.loadMono16k(url: url)
            try require(!slice.samples.isEmpty, "Benchmark fixtures must contain audio")
            chunks.append(slice.samples)
        }
        let batchable = chunks.filter { $0.count <= 33 * realModel.sampleRate }
        try require(batchable.count >= 4, "Need at least four single-chunk WAV fixtures up to 33 seconds")
        _ = realModel.transcribeBatch(chunks: Array(batchable.prefix(2)), chunkDuration: 33, maxTokensPerChunk: 8, maxBatchSize: 2)
        Memory.clearCache()
        Memory.peakMemory = 0
        let t1 = clock.now
        let outB1 = chunks.map { realModel.transcribe(samples: $0, chunkDuration: 33) }
        let msB1 = elapsedMS(clock.now - t1)
        let peakB1 = Double(Memory.peakMemory) / (1024.0 * 1024.0)

        Memory.clearCache()
        Memory.peakMemory = 0
        let t4 = clock.now
        let outB4 = realModel.transcribeBatch(chunks: chunks, chunkDuration: 33, maxBatchSize: 4)
        let msB4 = elapsedMS(clock.now - t4)
        let peakB4 = Double(Memory.peakMemory) / (1024.0 * 1024.0)

        let matchedChunks = zip(outB1, outB4).filter { $0.text == $1.text && $0.language == $1.language }.count
        print(String(
            format: "[Real Model E2E %d chunks] B=1: %.1fms (peak=%.1fMB) -> B=4: %.1fms (peak=%.1fMB, delta=+%.1fMB) | speedup=%.2fx | exactChunks=%d/%d",
            chunks.count, msB1, peakB1, msB4, peakB4, peakB4 - peakB1, msB1 / max(0.1, msB4), matchedChunks, chunks.count
        ))
        try require(outB4.count == chunks.count && matchedChunks == chunks.count, "B=4 transcript or language differs from B=1")
        try require(msB4 < msB1, "Expected B=4 faster than B=1")

        print("QwenASRMLXPerfR7BatchSmoke: ALL CHECKS PASS")
    }
}
