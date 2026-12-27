// Adapted from mlx-audio-swift Sources/MLXAudioSTT/Models/Qwen3ASR/{Qwen3ASRConfig,Qwen3ASR}.swift
// at ea001a1087a813abd1d73d7267fb9f807bddb319. MIT License; see third_party/mlx-audio-swift.
import Foundation
import MLX
import MLXFast
import MLXNN

// MARK: - Configuration

struct Qwen3QuantizationSpec: Codable {
    var groupSize: Int
    var bits: Int
    var mode: String?

    enum CodingKeys: String, CodingKey {
        case groupSize = "group_size"
        case bits
        case mode
    }

    var mlxMode: QuantizationMode {
        switch (mode ?? "affine").lowercased() {
        case "mxfp4": return .mxfp4
        default: return .affine
        }
    }
}

struct Qwen3AudioEncoderConfig: Codable {
    var numMelBins: Int = 128
    var encoderLayers: Int = 24
    var encoderAttentionHeads: Int = 16
    var encoderFfnDim: Int = 4096
    var dModel: Int = 1024
    var scaleEmbedding: Bool = false
    var maxSourcePositions: Int = 1500
    var nWindow: Int = 50
    var outputDim: Int = 2048
    var nWindowInfer: Int = 800
    var convChunksize: Int = 500
    var downsampleHiddenSize: Int = 480

    enum CodingKeys: String, CodingKey {
        case numMelBins = "num_mel_bins"
        case encoderLayers = "encoder_layers"
        case encoderAttentionHeads = "encoder_attention_heads"
        case encoderFfnDim = "encoder_ffn_dim"
        case dModel = "d_model"
        case scaleEmbedding = "scale_embedding"
        case maxSourcePositions = "max_source_positions"
        case nWindow = "n_window"
        case outputDim = "output_dim"
        case nWindowInfer = "n_window_infer"
        case convChunksize = "conv_chunksize"
        case downsampleHiddenSize = "downsample_hidden_size"
    }

    init() {}

    init(from decoder: Swift.Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        numMelBins = try c.decodeIfPresent(Int.self, forKey: .numMelBins) ?? 128
        encoderLayers = try c.decodeIfPresent(Int.self, forKey: .encoderLayers) ?? 24
        encoderAttentionHeads = try c.decodeIfPresent(Int.self, forKey: .encoderAttentionHeads) ?? 16
        encoderFfnDim = try c.decodeIfPresent(Int.self, forKey: .encoderFfnDim) ?? 4096
        dModel = try c.decodeIfPresent(Int.self, forKey: .dModel) ?? 1024
        scaleEmbedding = try c.decodeIfPresent(Bool.self, forKey: .scaleEmbedding) ?? false
        maxSourcePositions = try c.decodeIfPresent(Int.self, forKey: .maxSourcePositions) ?? 1500
        nWindow = try c.decodeIfPresent(Int.self, forKey: .nWindow) ?? 50
        outputDim = try c.decodeIfPresent(Int.self, forKey: .outputDim) ?? 2048
        nWindowInfer = try c.decodeIfPresent(Int.self, forKey: .nWindowInfer) ?? 800
        convChunksize = try c.decodeIfPresent(Int.self, forKey: .convChunksize) ?? 500
        downsampleHiddenSize = try c.decodeIfPresent(Int.self, forKey: .downsampleHiddenSize) ?? 480
    }
}

struct Qwen3TextConfig: Codable {
    var vocabSize: Int = 151936
    var hiddenSize: Int = 2048
    var intermediateSize: Int = 6144
    var numHiddenLayers: Int = 28
    var numAttentionHeads: Int = 16
    var numKeyValueHeads: Int = 8
    var headDim: Int = 128
    var rmsNormEps: Float = 1e-6
    var tieWordEmbeddings: Bool = true
    var ropeTheta: Float = 1_000_000.0

    enum CodingKeys: String, CodingKey {
        case vocabSize = "vocab_size"
        case hiddenSize = "hidden_size"
        case intermediateSize = "intermediate_size"
        case numHiddenLayers = "num_hidden_layers"
        case numAttentionHeads = "num_attention_heads"
        case numKeyValueHeads = "num_key_value_heads"
        case headDim = "head_dim"
        case rmsNormEps = "rms_norm_eps"
        case tieWordEmbeddings = "tie_word_embeddings"
        case ropeTheta = "rope_theta"
    }

    init() {}

    init(from decoder: Swift.Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        vocabSize = try c.decodeIfPresent(Int.self, forKey: .vocabSize) ?? 151936
        hiddenSize = try c.decodeIfPresent(Int.self, forKey: .hiddenSize) ?? 2048
        intermediateSize = try c.decodeIfPresent(Int.self, forKey: .intermediateSize) ?? 6144
        numHiddenLayers = try c.decodeIfPresent(Int.self, forKey: .numHiddenLayers) ?? 28
        numAttentionHeads = try c.decodeIfPresent(Int.self, forKey: .numAttentionHeads) ?? 16
        numKeyValueHeads = try c.decodeIfPresent(Int.self, forKey: .numKeyValueHeads) ?? 8
        headDim = try c.decodeIfPresent(Int.self, forKey: .headDim) ?? 128
        rmsNormEps = try c.decodeIfPresent(Float.self, forKey: .rmsNormEps) ?? 1e-6
        tieWordEmbeddings = try c.decodeIfPresent(Bool.self, forKey: .tieWordEmbeddings) ?? true
        ropeTheta = try c.decodeIfPresent(Float.self, forKey: .ropeTheta) ?? 1_000_000.0
    }
}

struct Qwen3ASRConfig: Decodable {
    var audioConfig: Qwen3AudioEncoderConfig
    var textConfig: Qwen3TextConfig
    var modelType: String
    var audioTokenId: Int
    var audioStartTokenId: Int
    var audioEndTokenId: Int
    var supportLanguages: [String]
    var quantization: Qwen3QuantizationSpec?

    enum CodingKeys: String, CodingKey {
        case audioConfig = "audio_config"
        case textConfig = "text_config"
        case modelType = "model_type"
        case audioTokenId = "audio_token_id"
        case audioStartTokenId = "audio_start_token_id"
        case audioEndTokenId = "audio_end_token_id"
        case supportLanguages = "support_languages"
        case thinkerConfig = "thinker_config"
        case quantization
        case quantizationConfig = "quantization_config"
    }

    init(from decoder: Swift.Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        modelType = try c.decodeIfPresent(String.self, forKey: .modelType) ?? "qwen3_asr"
        supportLanguages = try c.decodeIfPresent([String].self, forKey: .supportLanguages) ?? []
        quantization = try c.decodeIfPresent(Qwen3QuantizationSpec.self, forKey: .quantization)
            ?? (try c.decodeIfPresent(Qwen3QuantizationSpec.self, forKey: .quantizationConfig))

        if let thinker = try? c.nestedContainer(keyedBy: CodingKeys.self, forKey: .thinkerConfig) {
            audioConfig = try thinker.decodeIfPresent(Qwen3AudioEncoderConfig.self, forKey: .audioConfig) ?? Qwen3AudioEncoderConfig()
            textConfig = try thinker.decodeIfPresent(Qwen3TextConfig.self, forKey: .textConfig) ?? Qwen3TextConfig()
            audioTokenId = try thinker.decodeIfPresent(Int.self, forKey: .audioTokenId) ?? 151676
            audioStartTokenId = try thinker.decodeIfPresent(Int.self, forKey: .audioStartTokenId) ?? 151669
            audioEndTokenId = try thinker.decodeIfPresent(Int.self, forKey: .audioEndTokenId) ?? 151670
        } else {
            audioConfig = try c.decodeIfPresent(Qwen3AudioEncoderConfig.self, forKey: .audioConfig) ?? Qwen3AudioEncoderConfig()
            textConfig = try c.decodeIfPresent(Qwen3TextConfig.self, forKey: .textConfig) ?? Qwen3TextConfig()
            audioTokenId = try c.decodeIfPresent(Int.self, forKey: .audioTokenId) ?? 151676
            audioStartTokenId = try c.decodeIfPresent(Int.self, forKey: .audioStartTokenId) ?? 151669
            audioEndTokenId = try c.decodeIfPresent(Int.self, forKey: .audioEndTokenId) ?? 151670
        }
    }
}

// MARK: - KV Cache

final class SimpleKVCache {
    private var keys: MLXArray?
    private var values: MLXArray?
    private(set) var offset: Int = 0
    private(set) var leftPadding: [Int]?
    private let step: Int = 256

    var state: [MLXArray] {
        if let keys, let values {
            return [keys, values]
        }
        return []
    }

    /// Left-pad only the populated KV positions. Packing the backing buffers
    /// would make their unused capacity visible to attention.
    static func pack(_ lanes: [SimpleKVCache], to length: Int) -> SimpleKVCache {
        func combine(_ index: Int) -> MLXArray {
            MLX.concatenated(lanes.map { lane in
                let real = lane.state[index][0..., 0..., 0..<lane.offset, 0...]
                if lane.offset == length { return real }
                return MLX.padded(
                    real, widths: [IntOrPair((0, 0)), IntOrPair((0, 0)),
                                   IntOrPair((length - lane.offset, 0)), IntOrPair((0, 0))]
                )
            }, axis: 0)
        }
        let merged = SimpleKVCache()
        merged.leftPadding = lanes.map { length - $0.offset }
        _ = merged.updateAndFetch(keys: combine(0), values: combine(1))
        return merged
    }

    func updateAndFetch(keys newKeys: MLXArray, values newValues: MLXArray) -> (MLXArray, MLXArray) {
        let prev = offset
        let count = newKeys.dim(2)
        if keys == nil || (prev + count) > keys!.dim(2) {
            let B = newKeys.dim(0)
            let kvHeads = newKeys.dim(1)
            let kDim = newKeys.dim(3)
            let vDim = newValues.dim(3)
            let nSteps = (step + count - 1) / step
            let allocLen = nSteps * step
            let newK = MLXArray.zeros([B, kvHeads, allocLen, kDim], dtype: newKeys.dtype)
            let newV = MLXArray.zeros([B, kvHeads, allocLen, vDim], dtype: newValues.dtype)
            if var existingK = keys, var existingV = values {
                if prev % step != 0 {
                    existingK = existingK[0..., 0..., 0..<prev, 0...]
                    existingV = existingV[0..., 0..., 0..<prev, 0...]
                }
                keys = MLX.concatenated([existingK, newK], axis: 2)
                values = MLX.concatenated([existingV, newV], axis: 2)
            } else {
                keys = newK
                values = newV
            }
        }
        offset += count
        keys![0..., 0..., prev..<offset, 0...] = newKeys
        values![0..., 0..., prev..<offset, 0...] = newValues
        return (
            keys![0..., 0..., 0..<offset, 0...],
            values![0..., 0..., 0..<offset, 0...]
        )
    }
}

// MARK: - Helpers

private func floorDiv(_ a: MLXArray, _ b: Int) -> MLXArray {
    floor(a.asType(.float32) / Float(b)).asType(.int32)
}

private func featureLengthAfterConvStem(_ inputLength: Int) -> Int {
    (0..<3).reduce(inputLength) { length, _ in (length + 1) / 2 }
}

@inline(__always)
private func floorDiv2(_ x: Int) -> Int {
    x >= 0 ? (x / 2) : ((x - 1) / 2)
}

private func featExtractOutputLength(_ inputLength: Int) -> Int {
    let leave = inputLength % 100
    let featLength = floorDiv2(leave - 1) + 1
    let stage2 = floorDiv2(featLength - 1) + 1
    let stage3 = floorDiv2(stage2 - 1) + 1
    return stage3 + (inputLength / 100) * 13
}

private func getFeatExtractOutputLengths(_ inputLengths: MLXArray) -> MLXArray {
    let leave = inputLengths % 100
    let featLengths = floorDiv(leave - 1, 2) + 1
    return floorDiv(floorDiv(featLengths - 1, 2) + 1 - 1, 2) + 1 + floorDiv(inputLengths, 100) * 13
}

private func computeChunkedEncoderWindowLengths(
    chunkFeatureLengthsAfterCnn: [Int],
    chunkCountsPerInput: [Int],
    chunksPerWindow: Int
) -> [Int] {
    let clamped = max(1, chunksPerWindow)
    var windowLengths: [Int] = []
    var chunkOffset = 0
    for chunkCount in chunkCountsPerInput {
        var remaining = chunkCount
        while remaining > 0 {
            let take = min(clamped, remaining)
            let end = min(chunkOffset + take, chunkFeatureLengthsAfterCnn.count)
            guard chunkOffset < end else { break }
            let winLen = chunkFeatureLengthsAfterCnn[chunkOffset..<end].reduce(0, +)
            if winLen > 0 { windowLengths.append(winLen) }
            chunkOffset = end
            remaining -= take
        }
    }
    if chunkOffset < chunkFeatureLengthsAfterCnn.count {
        windowLengths.append(chunkFeatureLengthsAfterCnn[chunkOffset...].reduce(0, +))
    }
    return windowLengths
}

private let languageAliases: [String: String] = [
    "zh": "Chinese", "zh-cn": "Chinese", "zh-hans": "Chinese", "zh-hant": "Chinese",
    "chinese": "Chinese", "mandarin": "Chinese",
    "yue": "Cantonese", "zh-yue": "Cantonese", "cantonese": "Cantonese",
    "en": "English", "english": "English",
    "ja": "Japanese", "japanese": "Japanese",
    "ko": "Korean", "korean": "Korean",
    "de": "German", "fr": "French", "es": "Spanish", "ru": "Russian",
]

private let noSpaceLanguages: Set<String> = ["Chinese", "Cantonese", "Japanese"]

private func isLatinLetter(_ char: Character) -> Bool {
    guard let scalar = char.unicodeScalars.first, char.unicodeScalars.count == 1 else { return false }
    return (scalar.value >= 0x41 && scalar.value <= 0x5A) || (scalar.value >= 0x61 && scalar.value <= 0x7A)
}

private func joinChunkTexts(_ texts: [String], languages: [String?]) -> String {
    var out = ""
    var prevLanguage: String?
    for (rawText, lang) in zip(texts, languages) {
        let text = rawText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { continue }
        if !out.isEmpty {
            let cjkBoundary = (prevLanguage.map { noSpaceLanguages.contains($0) } ?? false)
                || (lang.map { noSpaceLanguages.contains($0) } ?? false)
            if !cjkBoundary || (out.last.map(isLatinLetter) == true && text.first.map(isLatinLetter) == true) {
                out.append(" ")
            }
        }
        out.append(text)
        prevLanguage = lang
    }
    return out
}

func splitAudioIntoChunks(
    _ samples: [Float],
    sampleRate: Int = 16_000,
    chunkDuration: Float = 30.0,
    minChunkDuration: Float = 1.0,
    searchExpandSec: Float = 4.0,
    minWindowMs: Float = 100.0
) -> [([Float], Float)] {
    let totalSamples = samples.count
    let totalSec = Float(totalSamples) / Float(sampleRate)
    let minSamples = Int(minChunkDuration * Float(sampleRate))

    if totalSec <= chunkDuration {
        if totalSamples < minSamples {
            var padded = samples
            padded.append(contentsOf: repeatElement(Float(0), count: minSamples - totalSamples))
            return [(padded, 0.0)]
        }
        return [(samples, 0.0)]
    }

    var chunks: [([Float], Float)] = []
    var startSample = 0
    let maxChunkSamples = Int(chunkDuration * Float(sampleRate))
    let searchSamples = Int(searchExpandSec * Float(sampleRate))
    let minWindowSamples = max(1, Int(minWindowMs * Float(sampleRate) / 1000.0))

    while startSample < totalSamples {
        let endSample = min(startSample + maxChunkSamples, totalSamples)
        if endSample >= totalSamples {
            var chunk = Array(samples[startSample..<totalSamples])
            if chunk.count < minSamples {
                chunk.append(contentsOf: repeatElement(Float(0), count: minSamples - chunk.count))
            }
            chunks.append((chunk, Float(startSample) / Float(sampleRate)))
            break
        }

        let searchStart = max(startSample + sampleRate, endSample - searchSamples)
        let searchEnd = min(totalSamples, endSample + searchSamples)
        var cutSample = endSample
        let searchLen = searchEnd - searchStart
        if searchLen > minWindowSamples {
            let invWindow = 1.0 / Float(minWindowSamples)
            var windowSum: Float = 0
            for i in 0..<minWindowSamples {
                let v = samples[searchStart + i]
                windowSum += v * v
            }
            var minIdx = 0
            var minEnergy = windowSum * invWindow
            let energyLen = searchLen - minWindowSamples + 1
            for i in 1..<energyLen {
                let oldVal = samples[searchStart + i - 1]
                let newVal = samples[searchStart + i + minWindowSamples - 1]
                windowSum += newVal * newVal - oldVal * oldVal
                let e = windowSum * invWindow
                if e < minEnergy {
                    minEnergy = e
                    minIdx = i
                }
            }
            cutSample = searchStart + minIdx + minWindowSamples / 2
        }
        cutSample = max(cutSample, startSample + sampleRate)
        let actualEnd = min(cutSample, totalSamples)
        var chunk = Array(samples[startSample..<actualEnd])
        if chunk.count < minSamples {
            chunk.append(contentsOf: repeatElement(Float(0), count: minSamples - chunk.count))
        }
        chunks.append((chunk, Float(startSample) / Float(sampleRate)))
        startSample = actualEnd
    }
    return chunks
}

// MARK: - Audio Encoder Modules

struct Qwen3ASRSinusoidalPE {
    let positionalEmbedding: MLXArray

    init(length: Int, channels: Int, maxTimescale: Float = 10_000.0) {
        let logIncrement = log(maxTimescale) / Float(channels / 2 - 1)
        let invTimescales = MLX.exp(-logIncrement * MLXArray(0..<(channels / 2)).asType(.float32))
        let positions = MLXArray(0..<length).asType(.float32).reshaped(-1, 1)
        let scaled = positions * invTimescales.reshaped(1, -1)
        self.positionalEmbedding = MLX.concatenated([MLX.sin(scaled), MLX.cos(scaled)], axis: 1)
        eval(self.positionalEmbedding)
    }

    func callAsFunction(_ seqLen: Int, dtype: DType? = nil) -> MLXArray {
        let slice = positionalEmbedding[0..<seqLen]
        if let dtype, slice.dtype != dtype {
            return slice.asType(dtype)
        }
        return slice
    }
}

final class Qwen3ASRAttention: Module {
    let embedDim: Int
    let numHeads: Int
    let headDim: Int
    let scaling: Float

    @ModuleInfo(key: "q_proj") var qProj: Linear
    @ModuleInfo(key: "k_proj") var kProj: Linear
    @ModuleInfo(key: "v_proj") var vProj: Linear
    @ModuleInfo(key: "out_proj") var outProj: Linear

    init(_ config: Qwen3AudioEncoderConfig) {
        self.embedDim = config.dModel
        self.numHeads = config.encoderAttentionHeads
        self.headDim = embedDim / numHeads
        self.scaling = pow(Float(headDim), -0.5)
        self._qProj.wrappedValue = Linear(embedDim, embedDim, bias: true)
        self._kProj.wrappedValue = Linear(embedDim, embedDim, bias: true)
        self._vProj.wrappedValue = Linear(embedDim, embedDim, bias: true)
        self._outProj.wrappedValue = Linear(embedDim, embedDim, bias: true)
    }

    func callAsFunction(_ hiddenStates: MLXArray, mask: MLXArray? = nil) -> MLXArray {
        let B = hiddenStates.dim(0)
        let L = hiddenStates.dim(1)
        let q = qProj(hiddenStates).reshaped(B, L, numHeads, headDim).transposed(0, 2, 1, 3)
        let k = kProj(hiddenStates).reshaped(B, L, numHeads, headDim).transposed(0, 2, 1, 3)
        let v = vProj(hiddenStates).reshaped(B, L, numHeads, headDim).transposed(0, 2, 1, 3)
        let maskMode: MLXFast.ScaledDotProductAttentionMaskMode = mask.map { .array($0) } ?? .none
        let attn = MLXFast.scaledDotProductAttention(queries: q, keys: k, values: v, scale: scaling, mask: maskMode)
        return outProj(attn.transposed(0, 2, 1, 3).reshaped(B, L, embedDim))
    }
}

final class Qwen3ASRAudioEncoderLayer: Module {
    @ModuleInfo(key: "self_attn") var selfAttn: Qwen3ASRAttention
    @ModuleInfo(key: "self_attn_layer_norm") var selfAttnLayerNorm: LayerNorm
    @ModuleInfo(key: "fc1") var fc1: Linear
    @ModuleInfo(key: "fc2") var fc2: Linear
    @ModuleInfo(key: "final_layer_norm") var finalLayerNorm: LayerNorm

    init(_ config: Qwen3AudioEncoderConfig) {
        let d = config.dModel
        self._selfAttn.wrappedValue = Qwen3ASRAttention(config)
        self._selfAttnLayerNorm.wrappedValue = LayerNorm(dimensions: d)
        self._fc1.wrappedValue = Linear(d, config.encoderFfnDim)
        self._fc2.wrappedValue = Linear(config.encoderFfnDim, d)
        self._finalLayerNorm.wrappedValue = LayerNorm(dimensions: d)
    }

    func callAsFunction(_ hiddenStates: MLXArray, mask: MLXArray? = nil) -> MLXArray {
        var h = hiddenStates + selfAttn(selfAttnLayerNorm(hiddenStates), mask: mask)
        h = h + fc2(gelu(fc1(finalLayerNorm(h))))
        return h
    }
}

/// Fast `im2col + Steel GEMM` path for `3x3 stride 2 pad 1 dilation 1 groups 1` Conv2d.
/// Read the current weights on every invocation so reloading a model cannot leave a stale projection.
/// Safely falls back to standard `Conv2d` whenever kernel/stride/padding/dilation/groups or
/// spatial dimensions do not match the fast path.
func conv2d3x3Stride2Pad1Im2Col(
    _ x: MLXArray, conv: Conv2d, preserveReductionOrder: Bool = false
) -> MLXArray {
    let w = conv.weight
    guard x.ndim == 4,
          w.ndim == 4,
          w.dim(1) == 3,
          w.dim(2) == 3,
          conv.stride == (2, 2),
          conv.padding == (1, 1),
          conv.dilation == (1, 1),
          conv.groups == 1 else {
        return conv(x)
    }
    let b = x.dim(0)
    let h = x.dim(1)
    let width = x.dim(2)
    let cIn = x.dim(3)
    let cOut = w.dim(0)
    guard b > 0, h > 0, width > 0, cIn > 0, cOut > 0, w.dim(3) == cIn else {
        return conv(x)
    }

    let outH = (h + 1) / 2
    let outW = (width + 1) / 2
    let xp = MLX.padded(
        x,
        widths: [IntOrPair((0, 0)), IntOrPair((1, 1)), IntOrPair((1, 1)), IntOrPair((0, 0))]
    )

    // For small output matrices MLX can split the reduction across GPU
    // partitions. A different sum in *either* stage can change the decoded
    // words. Keep the implicit convolution's 16-channel order in this case.
    let stable = preserveReductionOrder && w.dtype == .bfloat16 && cIn.isMultiple(of: 16)
    let packed = w.dtype == .bfloat16 && cIn.isMultiple(of: 32)
    let tile = stable ? 16 : (packed ? 32 : cIn)
    let blocks = cIn / tile
    var taps: [MLXArray] = []
    taps.reserveCapacity(9)
    for kh in 0..<3 {
        let hEnd = kh + (outH - 1) * 2 + 1
        let hSlice: MLXArrayIndex = .stride(from: kh, to: hEnd, by: 2)
        for kw in 0..<3 {
            let wEnd = kw + (outW - 1) * 2 + 1
            let wSlice: MLXArrayIndex = .stride(from: kw, to: wEnd, by: 2)
            taps.append(xp[0..., hSlice, wSlice, 0...].reshaped(b, outH, outW, blocks, tile))
        }
    }

    let cols = MLX.concatenated(taps, axis: -1).reshaped(b * outH * outW, 9 * cIn)
    let weightT = w.reshaped(cOut, 9, blocks, tile).transposed(0, 2, 1, 3)
        .reshaped(cOut, 9 * cIn).transposed(1, 0)
    // Match Conv2d's rounding between the convolution and bias addition.
    // A fused addMM can change BF16 logits enough to change the transcript.
    let out: MLXArray
    if stable {
        // A single matrix pair selects the non-split Steel gather kernel.
        let only = MLXArray([UInt32(0)])
        out = MLX.gatherMM(cols, weightT, lhsIndices: only, rhsIndices: only)
            .reshaped(b, outH, outW, cOut)
    } else {
        out = MLX.matmul(cols, weightT).reshaped(b, outH, outW, cOut)
    }
    if let bias = conv.bias {
        return out + bias
    }
    return out
}

/// Use the same accumulation policy for the two acoustic projections.
/// MLX may split the last projection along K when K >= 3 * max(M, N).
/// Choose once for both layers so rounding at the first GELU is consistent.
func qwenDownsampleStem(_ x: MLXArray, second: Conv2d, third: Conv2d) -> MLXArray {
    let finalRows = x.dim(0) * ((x.dim(1) + 3) / 4) * ((x.dim(2) + 3) / 4)
    let reduction = 9 * third.weight.dim(3)
    let preserveOrder = reduction >= 3 * max(finalRows, third.weight.dim(0))
    let hidden = gelu(conv2d3x3Stride2Pad1Im2Col(x, conv: second, preserveReductionOrder: preserveOrder))
    return gelu(conv2d3x3Stride2Pad1Im2Col(hidden, conv: third, preserveReductionOrder: preserveOrder))
}

final class Qwen3ASRAudioEncoder: Module {
    let nWindow: Int
    let nWindowInfer: Int

    @ModuleInfo(key: "conv2d1") var conv2d1: Conv2d
    @ModuleInfo(key: "conv2d2") var conv2d2: Conv2d
    @ModuleInfo(key: "conv2d3") var conv2d3: Conv2d
    @ModuleInfo(key: "conv_out") var convOut: Linear
    @ModuleInfo(key: "layers") var layers: [Qwen3ASRAudioEncoderLayer]
    @ModuleInfo(key: "ln_post") var lnPost: LayerNorm
    @ModuleInfo(key: "proj1") var proj1: Linear
    @ModuleInfo(key: "proj2") var proj2: Linear

    let positionalEmbedding: Qwen3ASRSinusoidalPE

    init(_ config: Qwen3AudioEncoderConfig) {
        let embedDim = config.dModel
        self.nWindow = config.nWindow
        self.nWindowInfer = config.nWindowInfer
        self._conv2d1.wrappedValue = Conv2d(inputChannels: 1, outputChannels: config.downsampleHiddenSize, kernelSize: 3, stride: 2, padding: 1)
        self._conv2d2.wrappedValue = Conv2d(inputChannels: config.downsampleHiddenSize, outputChannels: config.downsampleHiddenSize, kernelSize: 3, stride: 2, padding: 1)
        self._conv2d3.wrappedValue = Conv2d(inputChannels: config.downsampleHiddenSize, outputChannels: config.downsampleHiddenSize, kernelSize: 3, stride: 2, padding: 1)
        let freqAfterConv = ((((config.numMelBins + 1) / 2) + 1) / 2 + 1) / 2
        self._convOut.wrappedValue = Linear(config.downsampleHiddenSize * freqAfterConv, embedDim, bias: false)
        self.positionalEmbedding = Qwen3ASRSinusoidalPE(length: config.maxSourcePositions, channels: embedDim)
        self._layers.wrappedValue = (0..<config.encoderLayers).map { _ in Qwen3ASRAudioEncoderLayer(config) }
        self._lnPost.wrappedValue = LayerNorm(dimensions: embedDim)
        self._proj1.wrappedValue = Linear(embedDim, embedDim)
        self._proj2.wrappedValue = Linear(embedDim, config.outputDim)
    }

    func callAsFunction(_ inputFeatures: MLXArray, featureAttentionMask: MLXArray? = nil) -> MLXArray {
        let batchSize = inputFeatures.dim(0)
        let nFrames = inputFeatures.dim(2)
        // Align input features & sinusoidal PE to the conv weight dtype (BF16 in real checkpoints,
        // or FP16/FP32 in synthetic models) to prevent silent FP32 promotion across all 24 layers.
        let targetDType = conv2d1.weight.dtype
        let typedFeatures = inputFeatures.dtype == targetDType ? inputFeatures : inputFeatures.asType(targetDType)

        let featureLens: [Int]
        if let mask = featureAttentionMask {
            let lens = mask.sum(axis: -1).asType(.int32)
            featureLens = (0..<batchSize).map { Int(lens[$0].item(Int32.self)) }
        } else {
            featureLens = [Int](repeating: nFrames, count: batchSize)
        }

        let chunkSize = nWindow * 2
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
                let clen: Int
                if j == numChunks - 1 {
                    let rem = featLen % chunkSize
                    clen = rem == 0 ? chunkSize : rem
                } else {
                    clen = chunkSize
                }
                chunks.append(feat[0..., pos..<(pos + clen)])
                chunkLengths.append(clen)
                pos += clen
            }
        }

        guard !chunks.isEmpty else {
            return MLXArray.zeros([0, proj2.weight.dim(0)], dtype: targetDType)
        }

        var paddedChunks: [MLXArray] = []
        paddedChunks.reserveCapacity(chunks.count)
        for (idx, chunk) in chunks.enumerated() {
            let clen = chunkLengths[idx]
            if clen < chunkSize {
                paddedChunks.append(MLX.padded(chunk, widths: [IntOrPair((0, 0)), IntOrPair((0, chunkSize - clen))]))
            } else {
                paddedChunks.append(chunk)
            }
        }

        let featureLensAfterCnn = chunkLengths.map(featureLengthAfterConvStem)
        let chunkPeLen = featureLengthAfterConvStem(chunkSize)
        let cachedChunkPE = positionalEmbedding(chunkPeLen, dtype: targetDType).expandedDimensions(axis: 0)
        // Keep conv2d2/conv2d3 im2col working set comfortably inside the 256 MB Metal
        // buffer pool (Memory.cacheLimit) and Apple Silicon SLC; 10 evenly tiles 30s (30 chunks)
        // and 4x30s (120 chunks) while keeping 9s live utterances in a single batch.
        let convBatchSize = 10
        var hiddenList: [MLXArray] = []
        hiddenList.reserveCapacity(paddedChunks.count)
        var chunkIdx = 0

        for batchStart in stride(from: 0, to: paddedChunks.count, by: convBatchSize) {
            let batchEnd = min(batchStart + convBatchSize, paddedChunks.count)
            let slice = Array(paddedChunks[batchStart..<batchEnd])
            let batchLen = slice.count
            var x = MLX.stacked(slice, axis: 0).expandedDimensions(axis: -1)
            x = gelu(conv2d1(x))
            x = qwenDownsampleStem(x, second: conv2d2, third: conv2d3)
            let f = x.dim(1), t = x.dim(2), c = x.dim(3)
            x = convOut(x.transposed(0, 2, 3, 1).reshaped(batchLen, t, c * f))
            let pe = x.dim(1) == chunkPeLen
                ? cachedChunkPE
                : positionalEmbedding(x.dim(1), dtype: targetDType).expandedDimensions(axis: 0)
            x = x + pe
            eval(x)
            for i in 0..<batchLen {
                hiddenList.append(x[i, 0..<featureLensAfterCnn[chunkIdx]])
                chunkIdx += 1
            }
        }

        var hiddenStates = MLX.concatenated(hiddenList, axis: 0)
        let chunksPerWindow = max(1, nWindowInfer / chunkSize)
        let windowLengths = computeChunkedEncoderWindowLengths(
            chunkFeatureLengthsAfterCnn: featureLensAfterCnn,
            chunkCountsPerInput: chunkCountsPerInput,
            chunksPerWindow: chunksPerWindow
        )

        let seqLen = hiddenStates.dim(0)
        var windows: [(len: Int, data: MLXArray)] = []
        windows.reserveCapacity(windowLengths.count + 1)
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
        guard !windows.isEmpty else {
            return proj2(gelu(proj1(lnPost(hiddenStates))))
        }

        // Single-pass batched encoder forward: right-pad shorter tail windows to `maxW` with a
        // [B, 1, 1, maxW] additive -inf key-padding mask so 24 encoder layers stream weights once.
        let maxW = windows.reduce(0) { max($0, $1.len) }
        let needsMask = windows.contains { $0.len < maxW }
        let paddedWindows: [MLXArray]
        let attnMask: MLXArray?
        if needsMask {
            paddedWindows = windows.map { win in
                if win.len < maxW {
                    return MLX.padded(win.data, widths: [IntOrPair((0, maxW - win.len)), IntOrPair((0, 0))])
                }
                return win.data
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
        for layer in layers {
            batch = layer(batch, mask: attnMask)
        }
        eval(batch)

        var processedWindows: [MLXArray] = []
        processedWindows.reserveCapacity(windows.count)
        for (j, win) in windows.enumerated() {
            processedWindows.append(win.len == maxW ? batch[j] : batch[j, 0..<win.len])
        }
        hiddenStates = MLX.concatenated(processedWindows, axis: 0)
        return proj2(gelu(proj1(lnPost(hiddenStates))))
    }
}

// MARK: - Projection Fusion Helpers

private func makeEmptyPlaceholderLinear() -> Linear {
    Linear(weight: MLXArray.zeros([0, 0], dtype: .float16), bias: nil)
}

/// Fuse multiple `Linear` or `QuantizedLinear` projections sharing the same input space along
/// output axis 0. Returns `nil` safely whenever types, dtypes, shapes, biases, or quantization
/// parameters differ.
func fuseLinearProjections(_ projections: [Linear]) -> Linear? {
    guard projections.count >= 2 else { return nil }

    let qLayers = projections.compactMap { $0 as? QuantizedLinear }
    if qLayers.count == projections.count {
        let first = qLayers[0]
        let inPacked = first.weight.dim(1)
        let scaleCols = first.scales.dim(1)
        let hasQBiases = first.biases != nil
        let hasBias = first.bias != nil

        for q in qLayers {
            guard q.groupSize == first.groupSize,
                  q.bits == first.bits,
                  q.mode == first.mode,
                  q.globalScale == nil,
                  q.weight.ndim == 2,
                  q.weight.dim(1) == inPacked,
                  q.weight.dtype == first.weight.dtype,
                  q.scales.ndim == 2,
                  q.scales.dim(0) == q.weight.dim(0),
                  q.scales.dim(1) == scaleCols,
                  q.scales.dtype == first.scales.dtype,
                  (q.biases != nil) == hasQBiases,
                  (q.bias != nil) == hasBias else {
                return nil
            }
            if let qb = q.biases, let fb = first.biases {
                guard qb.ndim == 2,
                      qb.dim(0) == q.weight.dim(0),
                      qb.dim(1) == fb.dim(1),
                      qb.dtype == fb.dtype else {
                    return nil
                }
            }
            if let b = q.bias, let fb = first.bias {
                guard b.ndim == 1,
                      b.dim(0) == q.weight.dim(0),
                      b.dtype == fb.dtype else {
                    return nil
                }
            }
        }

        let fusedWeight = MLX.concatenated(qLayers.map(\.weight), axis: 0)
        let fusedScales = MLX.concatenated(qLayers.map(\.scales), axis: 0)
        let fusedQBiases: MLXArray? = hasQBiases
            ? MLX.concatenated(qLayers.compactMap(\.biases), axis: 0)
            : nil
        let fusedBias: MLXArray? = hasBias
            ? MLX.concatenated(qLayers.compactMap(\.bias), axis: 0)
            : nil
        return QuantizedLinear(
            weight: fusedWeight,
            bias: fusedBias,
            scales: fusedScales,
            biases: fusedQBiases,
            groupSize: first.groupSize,
            bits: first.bits,
            mode: first.mode
        )
    }

    guard qLayers.isEmpty else { return nil }
    let first = projections[0]
    guard type(of: first) == Linear.self, first.weight.ndim == 2 else { return nil }
    let inDim = first.weight.dim(1)
    let hasBias = first.bias != nil
    for p in projections {
        guard type(of: p) == Linear.self,
              p.weight.ndim == 2,
              p.weight.dim(1) == inDim,
              p.weight.dtype == first.weight.dtype,
              (p.bias != nil) == hasBias else {
            return nil
        }
        if let b = p.bias, let fb = first.bias {
            guard b.ndim == 1, b.dim(0) == p.weight.dim(0), b.dtype == fb.dtype else {
                return nil
            }
        }
    }
    let fusedWeight = MLX.concatenated(projections.map(\.weight), axis: 0)
    let fusedBias: MLXArray? = hasBias
        ? MLX.concatenated(projections.compactMap(\.bias), axis: 0)
        : nil
    return Linear(weight: fusedWeight, bias: fusedBias)
}

// MARK: - Text Decoder Modules

/// The multi-vector quantized matmul can sum a row in a different order
/// from a single decode step. Near a tie that changes the next token. Keep
/// eight inputs per SIMD lane and reuse each weight for all active rows.
enum QwenDecodeProjection {
    private static let grouped8 = MLXFast.metalKernel(
        name: "vera_q8_matvec_lanes",
        inputNames: ["vectors", "matrix", "scales", "biases"],
        outputNames: ["scores"],
        source: """
            const uint lane = thread_position_in_grid.x % 32;
            const uint outIndex = thread_position_in_grid.x / 32;
            const device uchar* row = reinterpret_cast<const device uchar*>(matrix) + outIndex * K;
            float scoresByItem[B] = {};
            for (uint from = lane * 8; from < K; from += 256) {
                const uint group = (outIndex * K + from) / 64;
                const float scale = scales[group];
                const float zero = biases[group];
                float packed[8];
                for (uint j = 0; j < 8; ++j) packed[j] = row[from + j];
                for (uint item = 0; item < B; ++item) {
                    float sum = 0.0f, product = 0.0f;
                    for (uint j = 0; j < 8; ++j) {
                        float inputValue = vectors[item * K + from + j];
                        sum += inputValue;
                        product += packed[j] * inputValue;
                    }
                    scoresByItem[item] += product * scale + sum * zero;
                }
            }
            for (uint item = 0; item < B; ++item) {
                const float total = simd_sum(scoresByItem[item]);
                if (lane == 0) scores[item * N + outIndex] = T(total);
            }
        """
    )

    private static func project(
        _ x: MLXArray, weight: MLXArray, scales: MLXArray, biases: MLXArray?,
        groupSize: Int, bits: Int, mode: QuantizationMode
    ) -> MLXArray {
        let batch = x.dim(0), width = x.dim(2), rows = weight.dim(0)
        if bits == 8, groupSize == 64, mode == .affine, let biases,
           x.dtype == .bfloat16, weight.dtype == .uint32,
           scales.dtype == x.dtype, biases.dtype == x.dtype,
           (2...4).contains(batch), width > 0, width % 512 == 0, rows > 0, rows % 8 == 0,
           rows <= Int(UInt32.max) / width, weight.shape == [rows, width / 4],
           scales.shape == [rows, width / 64], biases.shape == scales.shape,
           Device.defaultDevice().deviceType == .gpu {
            return grouped8(
                [x, weight, scales, biases],
                template: [("K", width), ("N", rows), ("B", batch), ("T", x.dtype)],
                grid: (32 * rows, 1, 1), threadGroup: (64, 1, 1),
                outputShapes: [[batch, 1, rows]], outputDTypes: [x.dtype]
            )[0]
        }
        // Broadcast the packed weight over the batch. Each multiply still
        // has exactly one token, including on other quantizations and CPU.
        return quantizedMM(
            x, weight.expandedDimensions(axis: 0), scales: scales.expandedDimensions(axis: 0),
            biases: biases?.expandedDimensions(axis: 0), groupSize: groupSize, bits: bits, mode: mode
        )
    }

    static func linear(_ layer: Linear, _ x: MLXArray) -> MLXArray {
        guard x.ndim == 3, x.dim(0) > 1, x.dim(1) == 1,
              let q = layer as? QuantizedLinear, q.globalScale == nil else { return layer(x) }
        let result = project(x, weight: q.weight, scales: q.scales, biases: q.biases,
                             groupSize: q.groupSize, bits: q.bits, mode: q.mode)
        if let bias = q.bias { return result + bias }
        return result
    }

    static func tied(_ embedding: Embedding, _ x: MLXArray) -> MLXArray {
        guard x.ndim == 3, x.dim(0) > 1, x.dim(1) == 1,
              let q = embedding as? QuantizedEmbedding, q.globalScale == nil else { return embedding.asLinear(x) }
        return project(x, weight: q.weight, scales: q.scales, biases: q.biases,
                       groupSize: q.groupSize, bits: q.bits, mode: q.mode)
    }
}

final class Qwen3ASRTextAttention: Module {
    let numHeads: Int
    let numKvHeads: Int
    let headDim: Int
    let scale: Float

    @ModuleInfo(key: "q_proj") var qProj: Linear
    @ModuleInfo(key: "k_proj") var kProj: Linear
    @ModuleInfo(key: "v_proj") var vProj: Linear
    @ModuleInfo(key: "o_proj") var oProj: Linear
    @ModuleInfo(key: "q_norm") var qNorm: RMSNorm
    @ModuleInfo(key: "k_norm") var kNorm: RMSNorm

    private(set) var fusedQKV: Linear?
    let rope: RoPE

    init(_ config: Qwen3TextConfig) {
        self.numHeads = config.numAttentionHeads
        self.numKvHeads = config.numKeyValueHeads
        self.headDim = config.headDim
        self.scale = pow(Float(config.headDim), -0.5)
        self._qProj.wrappedValue = Linear(config.hiddenSize, numHeads * headDim, bias: false)
        self._kProj.wrappedValue = Linear(config.hiddenSize, numKvHeads * headDim, bias: false)
        self._vProj.wrappedValue = Linear(config.hiddenSize, numKvHeads * headDim, bias: false)
        self._oProj.wrappedValue = Linear(numHeads * headDim, config.hiddenSize, bias: false)
        self._qNorm.wrappedValue = RMSNorm(dimensions: headDim, eps: config.rmsNormEps)
        self._kNorm.wrappedValue = RMSNorm(dimensions: headDim, eps: config.rmsNormEps)
        self.rope = RoPE(dimensions: headDim, traditional: false, base: config.ropeTheta)
    }

    func buildFusedQKVProjection() -> Linear? {
        if fusedQKV != nil { return nil }
        let qDim = numHeads * headDim
        let kvDim = numKvHeads * headDim
        guard qProj.shape.0 == qDim,
              kProj.shape.0 == kvDim,
              vProj.shape.0 == kvDim else {
            return nil
        }
        return fuseLinearProjections([qProj, kProj, vProj])
    }

    func installFusedQKVProjection(_ fused: Linear) {
        let qDim = numHeads * headDim
        let kvDim = numKvHeads * headDim
        self.fusedQKV = fused
        // Quantized matrix multiplication may choose a different reduction order
        // when a prefill changes output width. Preserve Q/K/V widths for prefill
        // using row views of the packed weights. Single-token decode stays fused.
        if let packed = fused as? QuantizedLinear {
            func view(_ rows: Range<Int>) -> QuantizedLinear {
                QuantizedLinear(
                    weight: packed.weight[rows],
                    bias: packed.bias.map { $0[rows] },
                    scales: packed.scales[rows],
                    biases: packed.biases.map { $0[rows] },
                    groupSize: packed.groupSize, bits: packed.bits, mode: packed.mode
                )
            }
            self.update(modules: ModuleChildren.unflattened([
                "q_proj": view(0..<qDim),
                "k_proj": view(qDim..<(qDim + kvDim)),
                "v_proj": view((qDim + kvDim)..<(qDim + 2 * kvDim)),
            ]))
        } else {
            let empty = makeEmptyPlaceholderLinear()
            self.update(modules: ModuleChildren.unflattened([
                "q_proj": empty,
                "k_proj": empty,
                "v_proj": empty,
            ]))
        }
    }

    @discardableResult
    func fuseQKVProjection() -> Bool {
        if fusedQKV != nil { return true }
        guard let fused = buildFusedQKVProjection() else {
            return false
        }
        eval(fused)
        installFusedQKVProjection(fused)
        return true
    }

    func callAsFunction(
        _ hiddenStates: MLXArray,
        mask: MLXFast.ScaledDotProductAttentionMaskMode,
        cache: SimpleKVCache?,
        ropeOffsets: MLXArray? = nil
    ) -> MLXArray {
        let B = hiddenStates.dim(0)
        let L = hiddenStates.dim(1)
        var q: MLXArray
        var k: MLXArray
        var v: MLXArray
        if let fusedQKV, L == 1 || !(fusedQKV is QuantizedLinear) {
            let qDim = numHeads * headDim
            let kvDim = numKvHeads * headDim
            let qkv = QwenDecodeProjection.linear(fusedQKV, hiddenStates)
            let parts = qkv.split(indices: [qDim, qDim + kvDim], axis: -1)
            q = qNorm(parts[0].reshaped(B, L, numHeads, headDim)).transposed(0, 2, 1, 3)
            k = kNorm(parts[1].reshaped(B, L, numKvHeads, headDim)).transposed(0, 2, 1, 3)
            v = parts[2].reshaped(B, L, numKvHeads, headDim).transposed(0, 2, 1, 3)
        } else {
            q = qNorm(QwenDecodeProjection.linear(qProj, hiddenStates).reshaped(B, L, numHeads, headDim)).transposed(0, 2, 1, 3)
            k = kNorm(QwenDecodeProjection.linear(kProj, hiddenStates).reshaped(B, L, numKvHeads, headDim)).transposed(0, 2, 1, 3)
            v = QwenDecodeProjection.linear(vProj, hiddenStates).reshaped(B, L, numKvHeads, headDim).transposed(0, 2, 1, 3)
        }

        if let ropeOffsets {
            q = rope(q, offset: ropeOffsets)
            k = rope(k, offset: ropeOffsets)
            if let cache {
                (k, v) = cache.updateAndFetch(keys: k, values: v)
            }
        } else if let cache {
            q = rope(q, offset: cache.offset)
            k = rope(k, offset: cache.offset)
            (k, v) = cache.updateAndFetch(keys: k, values: v)
        } else {
            q = rope(q)
            k = rope(k)
        }

        if L == 1, let pads = cache?.leftPadding {
            // A masked zero shifts the softmax reduction blocks. Slice off the
            // prefix before attention so every row has its original key count.
            let rows = pads.enumerated().map { b, pad in
                MLXFast.scaledDotProductAttention(
                    queries: q[b..<(b + 1), 0..., 0..., 0...],
                    keys: k[b..<(b + 1), 0..., pad..., 0...],
                    values: v[b..<(b + 1), 0..., pad..., 0...],
                    scale: scale, mask: .none
                )
            }
            let output = MLX.concatenated(rows, axis: 0).transposed(0, 2, 1, 3).reshaped(B, L, -1)
            return QwenDecodeProjection.linear(oProj, output)
        }
        let out = MLXFast.scaledDotProductAttention(queries: q, keys: k, values: v, scale: scale, mask: mask)
            .transposed(0, 2, 1, 3)
            .reshaped(B, L, -1)
        return QwenDecodeProjection.linear(oProj, out)
    }
}

final class Qwen3ASRTextMLP: Module {
    private static let compiledSwiGLU: @Sendable (MLXArray, MLXArray) -> MLXArray = compile(shapeless: true) { gate, up in
        silu(gate) * up
    }

    @ModuleInfo(key: "gate_proj") var gateProj: Linear
    @ModuleInfo(key: "up_proj") var upProj: Linear
    @ModuleInfo(key: "down_proj") var downProj: Linear

    private(set) var fusedGateUp: Linear?
    private var gateDim: Int = 0

    init(_ config: Qwen3TextConfig) {
        self._gateProj.wrappedValue = Linear(config.hiddenSize, config.intermediateSize, bias: false)
        self._upProj.wrappedValue = Linear(config.hiddenSize, config.intermediateSize, bias: false)
        self._downProj.wrappedValue = Linear(config.intermediateSize, config.hiddenSize, bias: false)
    }

    func buildFusedGateUpProjection() -> (fused: Linear, gateDim: Int)? {
        if fusedGateUp != nil { return nil }
        let gDim = gateProj.shape.0
        let uDim = upProj.shape.0
        guard gDim > 0, uDim > 0, let fused = fuseLinearProjections([gateProj, upProj]) else {
            return nil
        }
        return (fused, gDim)
    }

    func installFusedGateUpProjection(_ fused: Linear, gateDim: Int) {
        self.gateDim = gateDim
        self.fusedGateUp = fused
        let empty = makeEmptyPlaceholderLinear()
        self.update(modules: ModuleChildren.unflattened([
            "gate_proj": empty,
            "up_proj": empty,
        ]))
    }

    @discardableResult
    func fuseGateUpProjection() -> Bool {
        if fusedGateUp != nil { return true }
        guard let built = buildFusedGateUpProjection() else {
            return false
        }
        eval(built.fused)
        installFusedGateUpProjection(built.fused, gateDim: built.gateDim)
        return true
    }

    func callAsFunction(_ x: MLXArray) -> MLXArray {
        if let fusedGateUp {
            let gateUp = QwenDecodeProjection.linear(fusedGateUp, x)
            let gate: MLXArray
            let up: MLXArray
            if gateUp.dim(-1) == gateDim * 2 {
                (gate, up) = gateUp.split(axis: -1)
            } else {
                let parts = gateUp.split(indices: [gateDim], axis: -1)
                gate = parts[0]
                up = parts[1]
            }
            return QwenDecodeProjection.linear(downProj, Self.compiledSwiGLU(gate, up))
        }
        let gate = QwenDecodeProjection.linear(gateProj, x)
        let up = QwenDecodeProjection.linear(upProj, x)
        return QwenDecodeProjection.linear(downProj, Self.compiledSwiGLU(gate, up))
    }
}

final class Qwen3ASRTextDecoderLayer: Module {
    @ModuleInfo(key: "self_attn") var selfAttn: Qwen3ASRTextAttention
    @ModuleInfo(key: "mlp") var mlp: Qwen3ASRTextMLP
    @ModuleInfo(key: "input_layernorm") var inputLayernorm: RMSNorm
    @ModuleInfo(key: "post_attention_layernorm") var postAttentionLayernorm: RMSNorm

    init(_ config: Qwen3TextConfig) {
        self._selfAttn.wrappedValue = Qwen3ASRTextAttention(config)
        self._mlp.wrappedValue = Qwen3ASRTextMLP(config)
        self._inputLayernorm.wrappedValue = RMSNorm(dimensions: config.hiddenSize, eps: config.rmsNormEps)
        self._postAttentionLayernorm.wrappedValue = RMSNorm(dimensions: config.hiddenSize, eps: config.rmsNormEps)
    }

    func callAsFunction(
        _ hiddenStates: MLXArray,
        mask: MLXFast.ScaledDotProductAttentionMaskMode,
        cache: SimpleKVCache?,
        ropeOffsets: MLXArray? = nil
    ) -> MLXArray {
        var h = hiddenStates + selfAttn(inputLayernorm(hiddenStates), mask: mask, cache: cache, ropeOffsets: ropeOffsets)
        h = h + mlp(postAttentionLayernorm(h))
        return h
    }
}

final class Qwen3ASRTextModel: Module {
    @ModuleInfo(key: "embed_tokens") var embedTokens: Embedding
    @ModuleInfo(key: "layers") var layers: [Qwen3ASRTextDecoderLayer]
    @ModuleInfo(key: "norm") var norm: RMSNorm

    init(_ config: Qwen3TextConfig) {
        self._embedTokens.wrappedValue = Embedding(embeddingCount: config.vocabSize, dimensions: config.hiddenSize)
        self._layers.wrappedValue = (0..<config.numHiddenLayers).map { _ in Qwen3ASRTextDecoderLayer(config) }
        self._norm.wrappedValue = RMSNorm(dimensions: config.hiddenSize, eps: config.rmsNormEps)
    }

    func callAsFunction(
        inputIds: MLXArray? = nil,
        inputsEmbeds: MLXArray? = nil,
        cache: [SimpleKVCache]? = nil,
        maskOverride: MLXFast.ScaledDotProductAttentionMaskMode? = nil,
        ropeOffsets: MLXArray? = nil
    ) -> MLXArray {
        var h: MLXArray
        if let embeds = inputsEmbeds {
            h = embeds
        } else if let ids = inputIds {
            h = embedTokens(ids)
        } else {
            fatalError("Either inputIds or inputsEmbeds is required.")
        }

        let L = h.dim(1)
        let mask: MLXFast.ScaledDotProductAttentionMaskMode = maskOverride ?? (L <= 1 ? .none : .causal)

        for (i, layer) in layers.enumerated() {
            h = layer(h, mask: mask, cache: cache?[i], ropeOffsets: ropeOffsets)
        }
        return norm(h)
    }

    private static func appendProjectionArrays(_ linear: Linear, to arrays: inout [MLXArray]) {
        arrays.append(linear.weight)
        if let bias = linear.bias {
            arrays.append(bias)
        }
        if let quantized = linear as? QuantizedLinear {
            arrays.append(quantized.scales)
            if let qBiases = quantized.biases {
                arrays.append(qBiases)
            }
        }
    }

    /// Batch `eval` calls across bounded layer groups (default 14 layers = 2 flushes for 28L)
    /// so cold-load weight fusion eliminates 54 of 56 GPU-CPU sync barriers while keeping
    /// temporary fusion peak well below inference peak and producing bit-exact fused weights.
    func fuseProjections(groupSize: Int = 14) {
        let clampedGroup = max(1, groupSize)
        var idx = 0
        while idx < layers.count {
            let end = min(idx + clampedGroup, layers.count)
            var pendingQKV: [(Qwen3ASRTextAttention, Linear)] = []
            var pendingGateUp: [(Qwen3ASRTextMLP, Linear, Int)] = []
            var arraysToEval: [MLXArray] = []
            pendingQKV.reserveCapacity(end - idx)
            pendingGateUp.reserveCapacity(end - idx)
            arraysToEval.reserveCapacity((end - idx) * 6)

            for layerIdx in idx..<end {
                let layer = layers[layerIdx]
                if let qkv = layer.selfAttn.buildFusedQKVProjection() {
                    pendingQKV.append((layer.selfAttn, qkv))
                    Self.appendProjectionArrays(qkv, to: &arraysToEval)
                }
                if let gateUp = layer.mlp.buildFusedGateUpProjection() {
                    pendingGateUp.append((layer.mlp, gateUp.fused, gateUp.gateDim))
                    Self.appendProjectionArrays(gateUp.fused, to: &arraysToEval)
                }
            }

            if !arraysToEval.isEmpty {
                eval(arraysToEval)
                for (attn, qkv) in pendingQKV {
                    attn.installFusedQKVProjection(qkv)
                }
                for (mlp, gateUp, gDim) in pendingGateUp {
                    mlp.installFusedGateUpProjection(gateUp, gateDim: gDim)
                }
                if end < layers.count {
                    Memory.clearCache()
                }
            }
            idx = end
        }
    }
}

// MARK: - Top-Level Qwen3-ASR Model

final class Qwen3ASRModel: Module {
    let config: Qwen3ASRConfig
    let sampleRate: Int = 16_000

    @ModuleInfo(key: "audio_tower") var audioTower: Qwen3ASRAudioEncoder
    @ModuleInfo(key: "model") var model: Qwen3ASRTextModel
    @ModuleInfo(key: "lm_head") var lmHead: Linear?

    private let melFrontend: WhisperMelFrontend
    private let tokenizer: QwenBPETokenizer

    init(config: Qwen3ASRConfig, tokenizer: QwenBPETokenizer) {
        self.config = config
        self.tokenizer = tokenizer
        self.melFrontend = WhisperMelFrontend(sampleRate: 16_000, nFft: 400, hopLength: 160, nMels: config.audioConfig.numMelBins)
        self._audioTower.wrappedValue = Qwen3ASRAudioEncoder(config.audioConfig)
        self._model.wrappedValue = Qwen3ASRTextModel(config.textConfig)
        if config.textConfig.tieWordEmbeddings {
            self._lmHead.wrappedValue = nil
        } else {
            self._lmHead.wrappedValue = Linear(config.textConfig.hiddenSize, config.textConfig.vocabSize, bias: false)
        }
    }

    static func load(from modelDir: URL) throws -> Qwen3ASRModel {
        let configData = try Data(contentsOf: modelDir.appendingPathComponent("config.json"))
        let config = try JSONDecoder().decode(Qwen3ASRConfig.self, from: configData)
        let tokenizer = try QwenBPETokenizer(modelDirectory: modelDir)
        let model = Qwen3ASRModel(config: config, tokenizer: tokenizer)

        let files = try FileManager.default.contentsOfDirectory(at: modelDir, includingPropertiesForKeys: nil)
            .filter { $0.pathExtension == "safetensors" }
            .sorted { $0.lastPathComponent < $1.lastPathComponent }
        guard !files.isEmpty else {
            throw NSError(domain: "ZSJHQwenASR", code: 10, userInfo: [NSLocalizedDescriptionKey: "No .safetensors weight files found."])
        }

        var rawWeights: [String: MLXArray] = [:]
        for file in files {
            let part = try MLX.loadArrays(url: file)
            rawWeights.merge(part) { _, new in new }
        }
        var sanitized = Self.sanitize(weights: rawWeights, skipLmHead: config.textConfig.tieWordEmbeddings)
        rawWeights.removeAll()

        if let q = config.quantization {
            let tuple = (groupSize: q.groupSize, bits: q.bits, mode: q.mlxMode)
            quantize(model: model) { path, _ in
                if path.hasPrefix("audio_tower") { return nil }
                return sanitized["\(path).scales"] != nil ? tuple : nil
            }
        }

        try model.update(parameters: ModuleParameters.unflattened(sanitized), verify: .all)
        sanitized.removeAll()
        eval(model)
        model.model.fuseProjections()
        Memory.clearCache()
        return model
    }

    static func sanitize(weights: [String: MLXArray], skipLmHead: Bool) -> [String: MLXArray] {
        var sanitized: [String: MLXArray] = [:]
        sanitized.reserveCapacity(weights.count)
        let isFormatted = !weights.keys.contains { $0.hasPrefix("thinker.") }
        for (key, var value) in weights {
            var newKey = key
            if newKey.hasPrefix("thinker.") {
                newKey = String(newKey.dropFirst("thinker.".count))
            }
            if skipLmHead && newKey == "lm_head.weight" { continue }
            if !isFormatted && newKey.contains("conv2d") && newKey.contains("weight") && value.ndim == 4 {
                value = value.transposed(0, 2, 3, 1)
            }
            sanitized[newKey] = value
        }
        return sanitized
    }

    static let defaultOfflineBatchSize = 4
    static let maxOfflineBatchSize = 4

    static func resolveOfflineBatchSize(
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> Int {
        guard let raw = environment["VERA_QWEN_BATCH_SIZE"]?.trimmingCharacters(in: .whitespacesAndNewlines),
              !raw.isEmpty,
              let parsed = Int(raw) else {
            return defaultOfflineBatchSize
        }
        return max(1, min(parsed, maxOfflineBatchSize))
    }

    /// Build a `[B, 1, queryLen, totalKeyLen]` additive left-pad causal attention mask.
    /// Real queries (`qPos >= padLen[b]`) attend causally to real keys (`padLen[b] <= kPos <= qPos`).
    /// Pad queries (`qPos < padLen[b]`) unmask only their own diagonal (`kPos == qPos`) so softmax
    /// never sees an all `-inf` row (`NaN`) while remaining fully isolated from real queries.
    static func makeLeftPadPrefillMask(
        padLens: [Int],
        queryStart: Int = 0,
        queryLen: Int,
        totalKeyLen: Int,
        dtype: DType
    ) -> MLXArray {
        let batchSize = padLens.count
        let pad = MLXArray(padLens.map { Int32($0) }).reshaped(batchSize, 1, 1, 1)
        let qPos = MLXArray(Int32(queryStart)..<Int32(queryStart + queryLen)).reshaped(1, 1, queryLen, 1)
        let kPos = MLXArray(Int32(0)..<Int32(totalKeyLen)).reshaped(1, 1, 1, totalKeyLen)
        let isRealQuery = qPos .>= pad
        let causalUnpadded = (kPos .>= pad) .&& (kPos .<= qPos)
        let padDiagonal = kPos .== qPos
        let allowed = MLX.where(isRealQuery, causalUnpadded, padDiagonal)
        return MLX.where(allowed, MLXArray(Float(0)), MLXArray(-Float.infinity)).asType(dtype)
    }

    /// Build a `[B, 1, 1, totalKeyLen]` additive left-pad key mask for single-step batched decode.
    /// Masks out key slots `0 ..< padLen[b]` per row so KV attention matches unpadded `B=1` exactly.
    static func makeLeftPadDecodeMask(
        padLens: [Int],
        totalKeyLen: Int,
        dtype: DType
    ) -> MLXArray {
        let batchSize = padLens.count
        let pad = MLXArray(padLens.map { Int32($0) }).reshaped(batchSize, 1, 1, 1)
        let kPos = MLXArray(Int32(0)..<Int32(totalKeyLen)).reshaped(1, 1, 1, totalKeyLen)
        let allowed = kPos .>= pad
        return MLX.where(allowed, MLXArray(Float(0)), MLXArray(-Float.infinity)).asType(dtype)
    }

    /// Build a contiguous `[B, numHeads, 1, totalKeyLen]` boolean left-pad key mask so slicing
    /// `[0..., 0..., 0..., 0..<stepKeyLen]` satisfies `strides[0] == strides[1] * numHeads` in
    /// MLX `sdpa_vector`, eliminating 28 per-layer GPU mask copies on every decode step.
    static func makeLeftPadDecodeBoolMask(
        padLens: [Int],
        numHeads: Int,
        totalKeyLen: Int
    ) -> MLXArray {
        let batchSize = padLens.count
        let pad = MLXArray(padLens.map { Int32($0) }).reshaped(batchSize, 1, 1, 1)
        let kPos = MLXArray(Int32(0)..<Int32(totalKeyLen)).reshaped(1, 1, 1, totalKeyLen)
        let allowed = kPos .>= pad
        return MLX.repeated(allowed, count: numHeads, axis: 1)
    }

    func transcribeBatch(
        chunks: [[Float]],
        hotwords: [String] = [],
        language: String? = nil,
        chunkDuration: Float = 30.0,
        maxTokensPerChunk: Int = 1024,
        repetitionPenalty: Float = 1.0,
        maxBatchSize: Int = Qwen3ASRModel.defaultOfflineBatchSize
    ) -> [(text: String, language: String?)] {
        guard !chunks.isEmpty else { return [] }
        let cleanedHotwords = hotwords
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        let systemContext = cleanedHotwords.joined(separator: ", ")
        let forcedLanguage = normalizeLanguageName(language)
        let effectiveBatch = max(1, min(maxBatchSize, Self.maxOfflineBatchSize))
        let minSamples = sampleRate

        var results: [(text: String, language: String?)] = Array(repeating: ("", forcedLanguage), count: chunks.count)
        var nonEmptyItems: [(index: Int, samples: [Float])] = []
        nonEmptyItems.reserveCapacity(chunks.count)
        for (idx, raw) in chunks.enumerated() {
            guard !raw.isEmpty else {
                results[idx] = ("", nil)
                continue
            }
            // Direct callers must retain the same quiet-valley split and text join
            // as transcribe(), including the final sub-second tail.
            if Float(raw.count) / Float(sampleRate) > chunkDuration {
                results[idx] = transcribe(
                    samples: raw, hotwords: hotwords, language: language, chunkDuration: chunkDuration,
                    maxTokensPerChunk: maxTokensPerChunk, repetitionPenalty: repetitionPenalty
                )
                continue
            }
            if raw.count < minSamples {
                var padded = raw
                padded.append(contentsOf: repeatElement(Float(0), count: minSamples - raw.count))
                nonEmptyItems.append((idx, padded))
            } else {
                nonEmptyItems.append((idx, raw))
            }
        }
        guard !nonEmptyItems.isEmpty else { return results }

        // Single-item, B=1, or non-default repetitionPenalty stay on exact B=1 single-chunk path.
        if effectiveBatch <= 1 || nonEmptyItems.count == 1 || repetitionPenalty != 1.0 {
            for (pos, item) in nonEmptyItems.enumerated() {
                results[item.index] = generateSingleChunk(
                    audio: MLXArray(item.samples),
                    maxTokens: maxTokensPerChunk,
                    systemContext: systemContext,
                    forcedLanguage: forcedLanguage,
                    repetitionPenalty: repetitionPenalty
                )
                if pos + 1 < nonEmptyItems.count {
                    Memory.clearCache()
                }
            }
            return results
        }

        var cursor = 0
        while cursor < nonEmptyItems.count {
            let end = min(cursor + effectiveBatch, nonEmptyItems.count)
            let subSlice = Array(nonEmptyItems[cursor..<end])
            if subSlice.count == 1 {
                let item = subSlice[0]
                results[item.index] = generateSingleChunk(
                    audio: MLXArray(item.samples),
                    maxTokens: maxTokensPerChunk,
                    systemContext: systemContext,
                    forcedLanguage: forcedLanguage,
                    repetitionPenalty: repetitionPenalty
                )
            } else {
                let tokenBatches = generateBatchedChunkTokens(
                    audios: subSlice.map(\.samples),
                    maxTokens: maxTokensPerChunk,
                    systemContext: systemContext,
                    forcedLanguage: forcedLanguage
                )
                for (pos, item) in subSlice.enumerated() {
                    let decoded = tokenizer.decode(tokenBatches[pos], skipSpecialTokens: true)
                    results[item.index] = parseGeneratedChunk(decoded, forcedLanguage: forcedLanguage)
                }
            }
            Memory.clearCache()
            cursor = end
        }
        return results
    }

    func generateBatchedChunkTokens(
        audios: [[Float]],
        maxTokens: Int,
        systemContext: String,
        forcedLanguage: String?,
        syncEvery: Int = 4
    ) -> [[Int]] {
        let batchSize = audios.count
        guard batchSize > 0, maxTokens > 0 else {
            return Array(repeating: [], count: batchSize)
        }
        let assistantPrefix = forcedLanguage.map { "language \($0)<asr_text>" } ?? ""

        // Step 1: Encode each audio chunk sequentially to preserve exact B=1 audioTower
        // outputs (0.00e+00) and keep peak encoder VRAM strictly bounded.
        var mergedEmbedsList: [MLXArray] = []
        mergedEmbedsList.reserveCapacity(batchSize)
        var promptLens: [Int] = []
        promptLens.reserveCapacity(batchSize)

        for samples in audios {
            let melSpec = melFrontend.compute(MLXArray(samples))
            let inputFeatures = melSpec.transposed(1, 0).expandedDimensions(axis: 0)
            let numFrames = melSpec.dim(0)
            let numAudioTokens = featExtractOutputLength(numFrames)
            let promptTokens = tokenizer.encodePrompt(
                systemContext: systemContext,
                numAudioTokens: numAudioTokens,
                audioTokenID: config.audioTokenId,
                assistantPrefix: assistantPrefix
            )
            guard !promptTokens.isEmpty else {
                return Array(repeating: [], count: batchSize)
            }
            let inputIds = MLXArray(promptTokens).expandedDimensions(axis: 0)
            let audioFeatures = audioTower(inputFeatures, featureAttentionMask: nil)
            eval(audioFeatures)

            let embeds = model.embedTokens(inputIds)
            let merged = mergeAudioFeatures(
                inputsEmbeds: embeds,
                audioFeatures: audioFeatures.asType(embeds.dtype),
                promptTokens: promptTokens
            )
            eval(merged)
            mergedEmbedsList.append(merged)
            promptLens.append(merged.dim(1))
        }

        let maxPromptLen = promptLens.max() ?? 0
        guard maxPromptLen > 0 else {
            return Array(repeating: [], count: batchSize)
        }
        let padLens = promptLens.map { maxPromptLen - $0 }
        let hasPadding = padLens.contains { $0 > 0 }
        let embedsDType = mergedEmbedsList[0].dtype

        // Quantized prefill changes reduction order with the padded token
        // count. Submit the unpadded prompts without waiting between lanes,
        // then pack their KV states before the first batched decode step.
        if model.embedTokens is QuantizedEmbedding || model.layers.first?.selfAttn.qProj is QuantizedLinear {
            let lanes = mergedEmbedsList.map { embeds in
                let lane = prefill(embeds)
                asyncEval([lane.first] + lane.cache.flatMap(\.state))
                return lane
            }
            let cache = (0..<config.textConfig.numHiddenLayers).map { i in
                SimpleKVCache.pack(lanes.map { $0.cache[i] }, to: maxPromptLen)
            }
            return decodeTokensBatch(
                firstTokens: MLX.concatenated(lanes.map(\.first), axis: 0).asType(.int32),
                cache: cache, padLens: padLens, maxTokens: maxTokens,
                eosSet: tokenizer.eosTokenIDs, syncEvery: syncEvery
            )
        }

        // Step 2: Left-pad shorter prompts to `maxPromptLen` and stack into `[B, maxPromptLen, D]`.
        var paddedEmbeds: [MLXArray] = []
        paddedEmbeds.reserveCapacity(batchSize)
        for b in 0..<batchSize {
            if padLens[b] > 0 {
                paddedEmbeds.append(
                    MLX.padded(
                        mergedEmbedsList[b],
                        widths: [IntOrPair((0, 0)), IntOrPair((padLens[b], 0)), IntOrPair((0, 0))]
                    )
                )
            } else {
                paddedEmbeds.append(mergedEmbedsList[b])
            }
        }
        let batchedEmbeds = MLX.concatenated(paddedEmbeds, axis: 0)
        mergedEmbedsList.removeAll()
        paddedEmbeds.removeAll()

        // Step 3: Batched prefill with per-row negative RoPE offsets (`-padLen[b]`)
        // and diagonal-unmasked left-pad causal attention mask.
        let cache = (0..<config.textConfig.numHiddenLayers).map { _ in SimpleKVCache() }
        let prefillStepSize = 2048
        var processed = 0
        while maxPromptLen - processed > prefillStepSize {
            let n = prefillStepSize
            let chunkEmbeds = batchedEmbeds[0..., processed..<(processed + n), 0...]
            let stepOffsets: MLXArray? = hasPadding
                ? MLXArray(padLens.map { Int32(processed - $0) })
                : nil
            let stepMask: MLXFast.ScaledDotProductAttentionMaskMode = hasPadding
                ? .array(Self.makeLeftPadPrefillMask(
                    padLens: padLens,
                    queryStart: processed,
                    queryLen: n,
                    totalKeyLen: processed + n,
                    dtype: embedsDType
                ))
                : .causal
            _ = model(
                inputIds: nil,
                inputsEmbeds: chunkEmbeds,
                cache: cache,
                maskOverride: stepMask,
                ropeOffsets: stepOffsets
            )
            eval(cache.flatMap(\.state))
            Memory.clearCache()
            processed += n
        }

        let lastEmbeds = batchedEmbeds[0..., processed..<maxPromptLen, 0...]
        let lastLen = maxPromptLen - processed
        let lastOffsets: MLXArray? = hasPadding
            ? MLXArray(padLens.map { Int32(processed - $0) })
            : nil
        let lastMask: MLXFast.ScaledDotProductAttentionMaskMode = hasPadding
            ? .array(Self.makeLeftPadPrefillMask(
                padLens: padLens,
                queryStart: processed,
                queryLen: lastLen,
                totalKeyLen: maxPromptLen,
                dtype: embedsDType
            ))
            : .causal
        let lastHidden = model(
            inputIds: nil,
            inputsEmbeds: lastEmbeds,
            cache: cache,
            maskOverride: lastMask,
            ropeOffsets: lastOffsets
        )
        let lastPos = lastHidden.dim(1) - 1
        let finalHidden = lastHidden[0..., lastPos..<(lastPos + 1), 0...]
        let firstLogits = projectLogits(finalHidden)
        let firstTokensArr = firstLogits[0..., -1, 0...].argMax(axis: -1).asType(.int32)

        // Step 4: Batched pipelined decode (`syncEvery = 4`) with per-row EOS termination.
        return decodeTokensBatch(
            firstTokens: firstTokensArr,
            cache: cache,
            padLens: padLens,
            maxTokens: maxTokens,
            eosSet: tokenizer.eosTokenIDs,
            syncEvery: syncEvery
        )
    }

    func decodeTokensBatch(
        firstTokens: MLXArray,
        cache: [SimpleKVCache],
        padLens: [Int],
        maxTokens: Int,
        eosSet: Set<Int>,
        syncEvery: Int = 4
    ) -> [[Int]] {
        let batchSize = padLens.count
        guard batchSize > 0, maxTokens > 0 else {
            return Array(repeating: [], count: batchSize)
        }
        let clampedSync = max(1, syncEvery)
        let hasPadding = padLens.contains { $0 > 0 }
        let basePadArr: MLXArray? = hasPadding ? MLXArray(padLens.map { Int32($0) }) : nil
        let initialKeyLen = cache.first?.offset ?? 0
        let maxKeyCapacity = initialKeyLen + maxTokens + clampedSync + 2
        let fullDecodeMask: MLXArray? = hasPadding && cache.first?.leftPadding == nil
            ? Self.makeLeftPadDecodeBoolMask(
                padLens: padLens,
                numHeads: config.textConfig.numAttentionHeads,
                totalKeyLen: maxKeyCapacity
            )
            : nil

        var generatedPerRow = Array(repeating: [Int](), count: batchSize)
        for b in 0..<batchSize {
            generatedPerRow[b].reserveCapacity(min(maxTokens, 128))
        }
        var finished = Array(repeating: false, count: batchSize)
        var activeCount = batchSize

        var curTokensArr = firstTokens.dtype == .int32 ? firstTokens : firstTokens.asType(.int32)
        var initEval: [MLXArray] = [curTokensArr]
        initEval.append(contentsOf: cache.flatMap(\.state))
        if let basePadArr { initEval.append(basePadArr) }
        if let fullDecodeMask { initEval.append(fullDecodeMask) }
        asyncEval(initEval)

        func stepForward(_ tokensArr: MLXArray) -> MLXArray {
            let curOffset = cache.first?.offset ?? 0
            let stepKeyLen = curOffset + 1
            let stepMask: MLXFast.ScaledDotProductAttentionMaskMode = fullDecodeMask.map {
                .array($0[0..., 0..., 0..., 0..<stepKeyLen])
            } ?? .none
            let stepOffsets: MLXArray? = basePadArr.map {
                MLXArray(Int32(curOffset)) - $0
            }
            let nextInput = tokensArr.reshaped(batchSize, 1)
            let hidden = model(
                inputIds: nextInput,
                inputsEmbeds: nil,
                cache: cache,
                maskOverride: stepMask,
                ropeOffsets: stepOffsets
            )
            return projectLogits(hidden)[0..., -1, 0...].argMax(axis: -1).asType(.int32)
        }

        var totalSteps = 0
        var lastCacheClearStep = 0

        while totalSteps < maxTokens && activeCount > 0 {
            let remaining = maxTokens - totalSteps
            let batchCount = min(clampedSync, remaining)
            var stepTokenArrays: [MLXArray] = []
            stepTokenArrays.reserveCapacity(batchCount)
            stepTokenArrays.append(curTokensArr)

            for _ in 1..<batchCount {
                let nextArr = stepForward(curTokensArr)
                asyncEval(nextArr)
                stepTokenArrays.append(nextArr)
                curTokensArr = nextArr
            }

            var nextPrefetched: MLXArray? = nil
            for (idx, tokArr) in stepTokenArrays.enumerated() {
                if idx == batchCount - 1 && totalSteps + 1 < maxTokens && activeCount > 0 {
                    let prefetched = stepForward(curTokensArr)
                    asyncEval(prefetched)
                    nextPrefetched = prefetched
                }
                let rowIDs = tokArr.asArray(Int32.self)
                for b in 0..<batchSize {
                    if finished[b] { continue }
                    let tokenID = Int(rowIDs[b])
                    if eosSet.contains(tokenID) {
                        finished[b] = true
                        activeCount -= 1
                        continue
                    }
                    generatedPerRow[b].append(tokenID)
                    if generatedPerRow[b].count >= 24 && Set(generatedPerRow[b].suffix(24)).count <= 3 {
                        finished[b] = true
                        activeCount -= 1
                    }
                }
                totalSteps += 1
                if activeCount == 0 || totalSteps >= maxTokens {
                    break
                }
            }

            if activeCount == 0 || totalSteps >= maxTokens {
                break
            }

            if totalSteps - lastCacheClearStep >= 256 {
                Memory.clearCache()
                lastCacheClearStep = totalSteps
            }

            guard let nextPrefetched else { break }
            curTokensArr = nextPrefetched
        }

        return generatedPerRow
    }

    func transcribe(
        samples: [Float],
        hotwords: [String] = [],
        language: String? = nil,
        chunkDuration: Float = 30.0,
        maxTokensPerChunk: Int = 1024,
        repetitionPenalty: Float = 1.0
    ) -> (text: String, language: String?) {
        guard !samples.isEmpty else { return ("", nil) }
        let cleanedHotwords = hotwords
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        let systemContext = cleanedHotwords.joined(separator: ", ")
        let forcedLanguage = normalizeLanguageName(language)

        let chunks = splitAudioIntoChunks(
            samples,
            sampleRate: sampleRate,
            chunkDuration: chunkDuration,
            minChunkDuration: 1.0
        )
        var chunkTexts: [String] = []
        var chunkLanguages: [String?] = []

        for (chunkSamples, _) in chunks {
            let result = generateSingleChunk(
                audio: MLXArray(chunkSamples),
                maxTokens: maxTokensPerChunk,
                systemContext: systemContext,
                forcedLanguage: forcedLanguage,
                repetitionPenalty: repetitionPenalty
            )
            chunkTexts.append(result.text)
            chunkLanguages.append(result.language)
            if chunks.count > 1 {
                Memory.clearCache()
            }
        }

        let joined = joinChunkTexts(chunkTexts, languages: chunkLanguages)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let finalLanguage = chunkLanguages.compactMap { $0 }.first ?? forcedLanguage
        return (joined, finalLanguage)
    }

    private func prefill(_ inputsEmbeds: MLXArray) -> (first: MLXArray, cache: [SimpleKVCache]) {
        let cache = (0..<config.textConfig.numHiddenLayers).map { _ in SimpleKVCache() }
        let prefillStepSize = 2048
        let totalTokens = inputsEmbeds.dim(1)
        var processed = 0
        // Intermediate prefill chunks update KV cache only — skip lm_head completely
        // to avoid hundreds of MB of discarded [1, N, vocabSize] logits allocations.
        while totalTokens - processed > prefillStepSize {
            let n = prefillStepSize
            let chunkEmbeds = inputsEmbeds[0..., processed..<(processed + n), 0...]
            _ = model(inputIds: nil, inputsEmbeds: chunkEmbeds, cache: cache)
            eval(cache.flatMap(\.state))
            Memory.clearCache()
            processed += n
        }

        // Final prefill chunk (typically the entire prompt in a single pass when totalTokens <= prefillStepSize):
        // project ONLY the final token hidden state through lm_head.
        let lastEmbeds = inputsEmbeds[0..., processed..<totalTokens, 0...]
        let lastHidden = model(inputIds: nil, inputsEmbeds: lastEmbeds, cache: cache)
        let lastPos = lastHidden.dim(1) - 1
        let finalHidden = lastHidden[0..., lastPos..<(lastPos + 1), 0...]
        let firstLogits = projectLogits(finalHidden)
        let firstTokenArr = firstLogits[0..., -1, 0...].argMax(axis: -1)
        return (firstTokenArr, cache)
    }

    private func generateSingleChunk(
        audio: MLXArray,
        maxTokens: Int,
        systemContext: String,
        forcedLanguage: String?,
        repetitionPenalty: Float
    ) -> (text: String, language: String?) {
        let melSpec = melFrontend.compute(audio)
        let inputFeatures = melSpec.transposed(1, 0).expandedDimensions(axis: 0)
        let numFrames = melSpec.dim(0)
        let numAudioTokens = featExtractOutputLength(numFrames)

        let assistantPrefix = forcedLanguage.map { "language \($0)<asr_text>" } ?? ""
        let promptTokens = tokenizer.encodePrompt(
            systemContext: systemContext,
            numAudioTokens: numAudioTokens,
            audioTokenID: config.audioTokenId,
            assistantPrefix: assistantPrefix
        )
        let inputIds = MLXArray(promptTokens).expandedDimensions(axis: 0)

        let audioFeatures = audioTower(inputFeatures, featureAttentionMask: nil)
        eval(audioFeatures)

        let embeds = model.embedTokens(inputIds)
        let inputsEmbeds = mergeAudioFeatures(
            inputsEmbeds: embeds,
            audioFeatures: audioFeatures.asType(embeds.dtype),
            promptTokens: promptTokens
        )
        eval(inputsEmbeds)

        guard !promptTokens.isEmpty else { return ("", forcedLanguage) }
        let (firstTokenArr, cache) = prefill(inputsEmbeds)
        let generatedTokens = decodeTokens(
            firstToken: firstTokenArr,
            cache: cache,
            maxTokens: maxTokens,
            eosSet: tokenizer.eosTokenIDs,
            repetitionPenalty: repetitionPenalty
        )

        let decoded = tokenizer.decode(generatedTokens, skipSpecialTokens: true)
        return parseGeneratedChunk(decoded, forcedLanguage: forcedLanguage)
    }

    func decodeTokens(
        firstToken: MLXArray,
        cache: [SimpleKVCache],
        maxTokens: Int,
        eosSet: Set<Int>,
        repetitionPenalty: Float,
        syncEvery: Int = 4
    ) -> [Int] {
        guard maxTokens > 0 else { return [] }
        var generatedTokens: [Int] = []
        generatedTokens.reserveCapacity(min(maxTokens, 128))
        asyncEval([firstToken] + cache.flatMap(\.state))

        if repetitionPenalty != 1.0 || syncEvery <= 1 {
            var prevTokenArr = firstToken
            for step in 0..<maxTokens {
                let tokenID = prevTokenArr.item(Int.self)
                if eosSet.contains(tokenID) { break }
                generatedTokens.append(tokenID)

                if repetitionPenalty == 1.0 && generatedTokens.count >= 24 {
                    if Set(generatedTokens.suffix(24)).count <= 3 { break }
                }
                if step == maxTokens - 1 { break }

                let nextInput = MLXArray([Int32(tokenID)]).expandedDimensions(axis: 0)
                let nextLast = forward(inputIds: nextInput, cache: cache)[0..., -1, 0...]
                if repetitionPenalty != 1.0 && !generatedTokens.isEmpty {
                    let recent = Array(generatedTokens.suffix(32)).map { Int32($0) }
                    let recentArr = MLXArray(recent)
                    let logitsForRecent = nextLast[0..., recentArr]
                    let penalty = MLXArray(repetitionPenalty)
                    nextLast[0..., recentArr] = MLX.where(
                        logitsForRecent .> 0,
                        logitsForRecent / penalty,
                        logitsForRecent * penalty
                    )
                }
                let nextTokenArr = nextLast.argMax(axis: -1)
                asyncEval(nextTokenArr)
                prevTokenArr = nextTokenArr

                if step > 0 && step % 256 == 0 {
                    Memory.clearCache()
                }
            }
            return generatedTokens
        }

        // Pipelined GPU decode for default repetitionPenalty == 1.0:
        // Chain `curTokenArr.reshaped(1, 1)` directly on GPU with `asyncEval` and sync every
        // `syncEvery` tokens (truncating 0..syncEvery-1 speculative tokens on EOS/repeat).
        var curTokenArr = firstToken
        var lastCacheClearCount = 0

        while generatedTokens.count < maxTokens {
            let remaining = maxTokens - generatedTokens.count
            let batchCount = min(syncEvery, remaining)
            var batchTokens: [MLXArray] = []
            batchTokens.reserveCapacity(batchCount)
            batchTokens.append(curTokenArr)

            for _ in 1..<batchCount {
                let nextInput = curTokenArr.reshaped(1, 1)
                let nextTokenArr = forward(inputIds: nextInput, cache: cache)[0..., -1, 0...].argMax(axis: -1)
                asyncEval(nextTokenArr)
                batchTokens.append(nextTokenArr)
                curTokenArr = nextTokenArr
            }

            var shouldStop = false
            var nextPrefetched: MLXArray? = nil
            for (idx, tokenArr) in batchTokens.enumerated() {
                if idx == batchCount - 1 && generatedTokens.count + 1 < maxTokens {
                    // Previous tokens in this batch did not stop; overlap the next batch's first
                    // decode step on GPU before synchronizing on this batch's tail token.
                    let prefetched = forward(inputIds: curTokenArr.reshaped(1, 1), cache: cache)[0..., -1, 0...].argMax(axis: -1)
                    asyncEval(prefetched)
                    nextPrefetched = prefetched
                }
                let tokenID = tokenArr.item(Int.self)
                if eosSet.contains(tokenID) {
                    shouldStop = true
                    break
                }
                generatedTokens.append(tokenID)
                if generatedTokens.count >= 24 && Set(generatedTokens.suffix(24)).count <= 3 {
                    shouldStop = true
                    break
                }
            }
            if shouldStop || generatedTokens.count >= maxTokens {
                break
            }

            if generatedTokens.count - lastCacheClearCount >= 256 {
                Memory.clearCache()
                lastCacheClearCount = generatedTokens.count
            }

            if let nextPrefetched {
                curTokenArr = nextPrefetched
            } else {
                curTokenArr = forward(inputIds: curTokenArr.reshaped(1, 1), cache: cache)[0..., -1, 0...].argMax(axis: -1)
                asyncEval(curTokenArr)
            }
        }

        return generatedTokens
    }

    private func projectLogits(_ hidden: MLXArray) -> MLXArray {
        if let lmHead {
            return QwenDecodeProjection.linear(lmHead, hidden)
        }
        return QwenDecodeProjection.tied(model.embedTokens, hidden)
    }

    func forward(
        inputIds: MLXArray,
        inputEmbeddings: MLXArray? = nil,
        cache: [SimpleKVCache]? = nil
    ) -> MLXArray {
        let hidden = model(inputIds: inputIds, inputsEmbeds: inputEmbeddings, cache: cache)
        return projectLogits(hidden)
    }

    private func mergeAudioFeatures(
        inputsEmbeds: MLXArray,
        audioFeatures: MLXArray,
        promptTokens: [Int32]
    ) -> MLXArray {
        let audioTokenID = Int32(config.audioTokenId)
        guard let firstAudioPos = promptTokens.firstIndex(of: audioTokenID) else { return inputsEmbeds }
        var numAudioTokens = 0
        for id in promptTokens where id == audioTokenID {
            numAudioTokens += 1
        }
        guard numAudioTokens > 0 && audioFeatures.dim(0) > 0 else { return inputsEmbeds }

        let batchSize = inputsEmbeds.dim(0)
        let seqLen = inputsEmbeds.dim(1)
        let hiddenDim = inputsEmbeds.dim(2)
        let numToReplace = min(numAudioTokens, audioFeatures.dim(0))
        let flatEmbeds = inputsEmbeds.reshaped(-1, hiddenDim)
        let totalLen = flatEmbeds.dim(0)

        let endAudioPos = firstAudioPos + numToReplace
        var parts: [MLXArray] = []
        parts.reserveCapacity(3)
        if firstAudioPos > 0 { parts.append(flatEmbeds[0..<firstAudioPos]) }
        parts.append(audioFeatures[0..<numToReplace])
        if endAudioPos < totalLen { parts.append(flatEmbeds[endAudioPos..<totalLen]) }
        return MLX.concatenated(parts, axis: 0).reshaped(batchSize, seqLen, hiddenDim)
    }

    func normalizeLanguageName(_ language: String?) -> String? {
        guard let raw = language?.trimmingCharacters(in: .whitespacesAndNewlines),
              !raw.isEmpty, raw.lowercased() != "auto" else {
            return nil
        }
        let supported = Dictionary(uniqueKeysWithValues: config.supportLanguages.map { ($0.lowercased(), $0) })
        let lower = raw.lowercased().replacingOccurrences(of: "_", with: "-")
        if let match = supported[lower] { return match }
        if let alias = languageAliases[lower] {
            return supported[alias.lowercased()] ?? alias
        }
        let primary = String(lower.split(separator: "-").first ?? Substring(lower))
        if let alias = languageAliases[primary] {
            return supported[alias.lowercased()] ?? alias
        }
        return raw
    }

    private func parseGeneratedChunk(_ decodedText: String, forcedLanguage: String?) -> (text: String, language: String?) {
        let trimmed = decodedText.trimmingCharacters(in: .whitespacesAndNewlines)
        if let forcedLanguage {
            return (trimmed, forcedLanguage)
        }
        let prefix = "language "
        let marker = "<asr_text>"
        if trimmed.hasPrefix(prefix), let markerRange = trimmed.range(of: marker) {
            let langStart = trimmed.index(trimmed.startIndex, offsetBy: prefix.count)
            let rawLang = String(trimmed[langStart..<markerRange.lowerBound]).trimmingCharacters(in: .whitespacesAndNewlines)
            let body = String(trimmed[markerRange.upperBound...]).trimmingCharacters(in: .whitespacesAndNewlines)
            let lang = rawLang.lowercased() == "none" || rawLang.isEmpty ? nil : normalizeLanguageName(rawLang)
            return (body, lang)
        }
        return (trimmed, trimmed.isEmpty ? nil : "Chinese")
    }
}
