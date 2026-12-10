// Adapted from mlx-audio-swift Sources/MLXAudioCore/DSP.swift at
// ea001a1087a813abd1d73d7267fb9f807bddb319. MIT License; see third_party/mlx-audio-swift.
import Foundation
import MLX
import MLXFFT

enum MelScale {
    case htk
    case slaney
}

final class WhisperMelFrontend {
    let sampleRate: Int
    let nFft: Int
    let hopLength: Int
    let nMels: Int
    private let window: MLXArray
    private let filters: MLXArray

    init(sampleRate: Int = 16_000, nFft: Int = 400, hopLength: Int = 160, nMels: Int = 128) {
        self.sampleRate = sampleRate
        self.nFft = nFft
        self.hopLength = hopLength
        self.nMels = nMels
        self.window = Self.hanningWindow(size: nFft, periodic: true)
        self.filters = Self.melFilters(
            sampleRate: sampleRate,
            nFft: nFft,
            nMels: nMels,
            norm: "slaney",
            melScale: .slaney
        )
        eval(self.window, self.filters)
    }

    func compute(_ audio: MLXArray) -> MLXArray {
        guard audio.ndim == 1 else { return audio }
        let freqs = Self.stft(audio: audio, window: window, nFft: nFft, hopLength: hopLength)
        let numFrames = freqs.dim(0)
        let kept = numFrames > 1 ? freqs[0..<(numFrames - 1)] : freqs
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

    private static func hanningWindow(size: Int, periodic: Bool) -> MLXArray {
        let effectiveSize = periodic ? size + 1 : size
        let denom = Float(effectiveSize - 1)
        var values = [Float](repeating: 0, count: size)
        for n in 0..<size {
            values[n] = 0.5 * (1.0 - cos(2.0 * Float.pi * Float(n) / denom))
        }
        return MLXArray(values)
    }

    private static func reverseArray(_ arr: MLXArray) -> MLXArray {
        let len = arr.shape[0]
        var indices = [Int32](repeating: 0, count: len)
        for i in 0..<len {
            indices[i] = Int32(len - 1 - i)
        }
        return arr[MLXArray(indices)]
    }

    private static func stft(
        audio: MLXArray,
        window: MLXArray,
        nFft: Int,
        hopLength: Int
    ) -> MLXArray {
        let padding = nFft / 2
        let audioLen = audio.shape[0]
        let prefixEnd = min(padding + 1, audioLen)
        let prefix = prefixEnd > 1 ? reverseArray(audio[1..<prefixEnd]) : MLXArray.zeros([padding])
        let suffixStart = max(0, audioLen - padding - 1)
        let suffixEnd = max(1, audioLen - 1)
        let suffix = suffixEnd > suffixStart ? reverseArray(audio[suffixStart..<suffixEnd]) : MLXArray.zeros([padding])
        let padded = MLX.concatenated([prefix, audio, suffix])
        let paddedLen = padded.shape[0]
        let numFrames = 1 + max(0, paddedLen - nFft) / hopLength
        let framesStacked = asStrided(padded, [numFrames, nFft], strides: [hopLength, 1], offset: 0)
        let windowed = framesStacked * window
        return MLXFFT.rfft(windowed, axis: 1)
    }

    private static func melFilters(
        sampleRate: Int,
        nFft: Int,
        nMels: Int,
        fMin: Float = 0,
        fMax: Float? = nil,
        norm: String? = "slaney",
        melScale: MelScale = .slaney
    ) -> MLXArray {
        let fMaxVal = fMax ?? Float(sampleRate) / 2.0
        let nFreqs = nFft / 2 + 1
        var allFreqs = [Float](repeating: 0, count: nFreqs)
        for i in 0..<nFreqs {
            allFreqs[i] = Float(i) * Float(sampleRate) / Float(nFft)
        }

        let hzToMel: (Float) -> Float
        let melToHz: (Float) -> Float
        switch melScale {
        case .htk:
            hzToMel = { freq in 2595.0 * log10(1.0 + freq / 700.0) }
            melToHz = { mel in 700.0 * (pow(10.0, mel / 2595.0) - 1.0) }
        case .slaney:
            let fSp: Float = 200.0 / 3.0
            let minLogHz: Float = 1000.0
            let minLogMel = (minLogHz - fMin) / fSp
            let logStep = log(Float(6.4)) / 27.0
            hzToMel = { freq in
                freq < minLogHz ? (freq - fMin) / fSp : minLogMel + log(freq / minLogHz) / logStep
            }
            melToHz = { mel in
                mel < minLogMel ? fMin + fSp * mel : minLogHz * exp(logStep * (mel - minLogMel))
            }
        }

        let mMin = hzToMel(fMin)
        let mMax = hzToMel(fMaxVal)
        var mPts = [Float](repeating: 0, count: nMels + 2)
        for i in 0..<(nMels + 2) {
            mPts[i] = mMin + Float(i) * (mMax - mMin) / Float(nMels + 1)
        }
        let fPts = mPts.map(melToHz)

        var filterbank = [Float](repeating: 0, count: nFreqs * nMels)
        for i in 0..<nFreqs {
            for j in 0..<nMels {
                let low = fPts[j]
                let center = fPts[j + 1]
                let high = fPts[j + 2]
                if allFreqs[i] >= low && allFreqs[i] < center {
                    filterbank[i * nMels + j] = (allFreqs[i] - low) / (center - low)
                } else if allFreqs[i] >= center && allFreqs[i] <= high {
                    filterbank[i * nMels + j] = (high - allFreqs[i]) / (high - center)
                }
            }
        }
        if norm == "slaney" {
            for j in 0..<nMels {
                let enorm = 2.0 / (fPts[j + 2] - fPts[j])
                for i in 0..<nFreqs {
                    filterbank[i * nMels + j] *= enorm
                }
            }
        }
        return MLXArray(filterbank).reshaped([nFreqs, nMels])
    }
}
