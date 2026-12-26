import Accelerate
import CoreML
import Foundation

/// Pure analytical Accelerate (`vDSP` + AMX `cblas_sgemm` + `vvlogf`) implementation of
/// Community-1's Kaldi 80-bin FBank frontend (`FBank.mlmodelc`).
///
/// Exact mathematical parity with `FBank.mlmodelc/model.mil`:
/// 1. Center-crop (if > 10s) or tile (if < 10s) 16 kHz mono audio to 160,000 samples and scale by `32768.0`.
/// 2. Frame into 998 overlapping 400-sample windows (`hop = 160`, `pad = 0`).
/// 3. Per-frame DC offset removal, Kaldi replicate-pad preemphasis (`alpha = 0.97`), symmetric Hamming window.
/// 4. 512-point real FFT (`vDSP_fft_zrip`) -> 257-bin power spectrum (scaled by `0.25` in GEMM).
/// 5. 80-bin HTK Mel filterbank (`20 Hz..8000 Hz`, `1127 * ln(1 + f/700)`) via single AMX `cblas_sgemm`
///    directly into `[80, 998]` row-major output (zero transpose).
/// 6. `log(max(mel + 1e-6, 1e-6))` via `vvlogf` and per-bin CMVN mean subtraction across 998 frames.
///
/// Thread-safe: immutable filterbank/window/FFTSetup can be shared across concurrent threads,
/// each owning its own reusable `Scratch` buffer.
public final class AnalyticalFBank: @unchecked Sendable {
    public static let sampleRate: Double = 16_000.0
    public static let windowSamples: Int = 160_000
    public static let frameLength: Int = 400
    public static let frameShift: Int = 160
    public static let frameCount: Int = 998
    public static let fftSize: Int = 512
    public static let fftLog2N: vDSP_Length = 9
    public static let halfFFTSize: Int = 256
    public static let spectrumBins: Int = 257
    public static let melBins: Int = 80
    public static let featureCount: Int = 80 * 998
    public static let preemphasis: Float = 0.97
    public static let waveformScale: Float = 32_768.0
    public static let logEps: Float = 1e-6
    public static let lowFreqHz: Double = 20.0
    public static let highFreqHz: Double = 8_000.0

    public struct Scratch {
        // vDSP can select different floating-point paths for differently aligned
        // inputs. Reserve room for the worst offset and align all four buffers
        // inside each mutable borrow, after any copy-on-write.
        private static let alignment = 128
        private static let padding = alignment / MemoryLayout<Float>.stride - 1
        fileprivate var audioTiled: [Float]
        fileprivate var frameDC: [Float]
        fileprivate var framePre: [Float]
        fileprivate var fftReal: [Float]
        fileprivate var fftImag: [Float]
        fileprivate var powerMat: [Float] // [998, 257] row-major

        public init() {
            self.audioTiled = [Float](repeating: 0, count: AnalyticalFBank.windowSamples)
            self.frameDC = [Float](repeating: 0, count: AnalyticalFBank.frameLength + Self.padding)
            self.framePre = [Float](repeating: 0, count: AnalyticalFBank.frameLength + Self.padding)
            self.fftReal = [Float](repeating: 0, count: AnalyticalFBank.halfFFTSize + Self.padding)
            self.fftImag = [Float](repeating: 0, count: AnalyticalFBank.halfFFTSize + Self.padding)
            self.powerMat = [Float](repeating: 0, count: AnalyticalFBank.frameCount * AnalyticalFBank.spectrumBins)
        }

        @inline(__always)
        fileprivate static func alignedStart(_ base: UnsafeMutablePointer<Float>) -> UnsafeMutablePointer<Float> {
            UnsafeMutableRawPointer(base).alignedUp(toMultipleOf: alignment).assumingMemoryBound(to: Float.self)
        }
    }

    public static let shared: AnalyticalFBank = {
        guard let instance = AnalyticalFBank() else {
            fatalError("Failed to initialize vDSP FFTSetup for AnalyticalFBank")
        }
        return instance
    }()

    private let fftSetup: FFTSetup
    private let hammingWindow: [Float] // length 400 (symmetric)
    private let melFilterbank: [Float] // [80, 257] row-major

    public init?() {
        guard let setup = vDSP_create_fftsetup(Self.fftLog2N, FFTRadix(kFFTRadix2)) else {
            return nil
        }
        self.fftSetup = setup

        // Symmetric Hamming window matching Kaldi / FBank.mlmodelc (`0.54 - 0.46 * cos(2*pi*n / 399)`).
        var win = [Float](repeating: 0, count: Self.frameLength)
        let denom = Double(Self.frameLength - 1)
        for n in 0..<Self.frameLength {
            win[n] = Float(0.54 - 0.46 * cos(2.0 * Double.pi * Double(n) / denom))
        }
        self.hammingWindow = win

        // Kaldi HTK Mel triangular filterbank (`80 x 257`, 20 Hz .. 8000 Hz, sr = 16 kHz, nfft = 512).
        @inline(__always)
        func hzToMel(_ f: Double) -> Double {
            1127.0 * log(1.0 + f / 700.0)
        }
        let melLow = hzToMel(Self.lowFreqHz)
        let melHigh = hzToMel(Self.highFreqHz)
        let melDelta = (melHigh - melLow) / Double(Self.melBins + 1)
        let binHz = Self.sampleRate / Double(Self.fftSize)
        var fb = [Float](repeating: 0, count: Self.melBins * Self.spectrumBins)
        for b in 0..<Self.melBins {
            let leftMel = melLow + Double(b) * melDelta
            let centerMel = melLow + Double(b + 1) * melDelta
            let rightMel = melLow + Double(b + 2) * melDelta
            let rowBase = b * Self.spectrumBins
            for k in 0..<Self.spectrumBins {
                let fm = hzToMel(Double(k) * binHz)
                let up = (fm - leftMel) / (centerMel - leftMel)
                let dn = (rightMel - fm) / (rightMel - centerMel)
                let w = max(0.0, min(up, dn))
                fb[rowBase + k] = Float(w)
            }
        }
        self.melFilterbank = fb
    }

    deinit {
        vDSP_destroy_fftsetup(fftSetup)
    }

    /// Computes `[80, 998]` row-major CMVN log-Mel FBank features directly into `destination`
    /// (must have capacity >= `80 * 998` Float32 elements).
    public func computeFeatures(
        samples16k: ArraySlice<Float>,
        scratch: inout Scratch,
        into destination: UnsafeMutablePointer<Float>
    ) {
        precondition(!samples16k.isEmpty, "AnalyticalFBank requires non-empty audio")

        // 1. Center-crop (if > 160,000) or tile (if < 160,000), scaled by 32768.0.
        let slice: ArraySlice<Float>
        if samples16k.count > Self.windowSamples {
            let excess = samples16k.count - Self.windowSamples
            let lo = samples16k.startIndex + excess / 2
            slice = samples16k[lo..<(lo + Self.windowSamples)]
        } else {
            slice = samples16k
        }
        let srcLen = slice.count
        scratch.audioTiled.withUnsafeMutableBufferPointer { dstBuf in
            guard let dstPtr = dstBuf.baseAddress else { return }
            slice.withUnsafeBufferPointer { srcBuf in
                guard let srcPtr = srcBuf.baseAddress else { return }
                var scale = Self.waveformScale
                vDSP_vsmul(srcPtr, 1, &scale, dstPtr, 1, vDSP_Length(srcLen))
            }
            var dstOff = srcLen
            while dstOff < Self.windowSamples {
                let take = min(srcLen, Self.windowSamples - dstOff)
                memcpy(dstPtr.advanced(by: dstOff), dstPtr, take * MemoryLayout<Float>.size)
                dstOff += take
            }
        }

        // 2. Per-frame DC removal -> replicate-pad preemphasis (0.97) -> symmetric Hamming -> 512-pt real FFT -> power.
        var negAlpha: Float = -Self.preemphasis
        let firstPreScale: Float = 1.0 - Self.preemphasis
        let zeroTailBytes = (Self.halfFFTSize - Self.frameLength / 2) * MemoryLayout<Float>.size

        scratch.audioTiled.withUnsafeBufferPointer { audioBuf in
            scratch.frameDC.withUnsafeMutableBufferPointer { dcBuf in
                scratch.framePre.withUnsafeMutableBufferPointer { preBuf in
                    scratch.fftReal.withUnsafeMutableBufferPointer { rBuf in
                        scratch.fftImag.withUnsafeMutableBufferPointer { iBuf in
                            scratch.powerMat.withUnsafeMutableBufferPointer { pBuf in
                                hammingWindow.withUnsafeBufferPointer { wBuf in
                                    guard let audioPtr = audioBuf.baseAddress,
                                          let dcRaw = dcBuf.baseAddress,
                                          let preRaw = preBuf.baseAddress,
                                          let rRaw = rBuf.baseAddress,
                                          let iRaw = iBuf.baseAddress,
                                          let powerPtr = pBuf.baseAddress,
                                          let winPtr = wBuf.baseAddress else { return }

                                    let dcPtr = Scratch.alignedStart(dcRaw)
                                    let prePtr = Scratch.alignedStart(preRaw)
                                    let rPtr = Scratch.alignedStart(rRaw)
                                    let iPtr = Scratch.alignedStart(iRaw)

                                    var split = DSPSplitComplex(realp: rPtr, imagp: iPtr)
                                    let frameLen = vDSP_Length(Self.frameLength)
                                    let preTailLen = vDSP_Length(Self.frameLength - 1)
                                    let halfFrameComplex = vDSP_Length(Self.frameLength / 2)
                                    let halfFFT = vDSP_Length(Self.halfFFTSize)

                                    for t in 0..<Self.frameCount {
                                        let srcFrame = audioPtr.advanced(by: t * Self.frameShift)

                                        // Per-frame DC removal
                                        var frameMean: Float = 0
                                        vDSP_meanv(srcFrame, 1, &frameMean, frameLen)
                                        var negMean = -frameMean
                                        vDSP_vsadd(srcFrame, 1, &negMean, dcPtr, 1, frameLen)

                                        // Kaldi replicate-pad preemphasis: pre[0] = (1-alpha)*dc[0], pre[k] = dc[k] - alpha*dc[k-1]
                                        prePtr[0] = dcPtr[0] * firstPreScale
                                        vDSP_vsma(dcPtr, 1, &negAlpha, dcPtr.advanced(by: 1), 1, prePtr.advanced(by: 1), 1, preTailLen)

                                        // Symmetric Hamming window
                                        vDSP_vmul(prePtr, 1, winPtr, 1, prePtr, 1, frameLen)

                                        // Pack 400 samples + 112 trailing zeros into 256-slot split complex
                                        prePtr.withMemoryRebound(to: DSPComplex.self, capacity: Self.frameLength / 2) { cPtr in
                                            vDSP_ctoz(cPtr, 2, &split, 1, halfFrameComplex)
                                        }
                                        memset(rPtr.advanced(by: Self.frameLength / 2), 0, zeroTailBytes)
                                        memset(iPtr.advanced(by: Self.frameLength / 2), 0, zeroTailBytes)

                                        // 512-pt real FFT (output is 2x standard DFT; 0.25 power scaling folded into GEMM alpha)
                                        vDSP_fft_zrip(fftSetup, &split, 1, Self.fftLog2N, FFTDirection(kFFTDirection_Forward))

                                        let rowPtr = powerPtr.advanced(by: t * Self.spectrumBins)
                                        let dcVal = rPtr[0]
                                        let nyqVal = iPtr[0]
                                        vDSP_zvmags(&split, 1, rowPtr, 1, halfFFT)
                                        rowPtr[0] = dcVal * dcVal
                                        rowPtr[Self.halfFFTSize] = nyqVal * nyqVal
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }

        // 3. Mel filterbank projection via AMX BLAS: [80, 257] * [998, 257]^T -> [80, 998] row-major, alpha = 0.25.
        melFilterbank.withUnsafeBufferPointer { melBuf in
            scratch.powerMat.withUnsafeBufferPointer { pBuf in
                guard let melPtr = melBuf.baseAddress, let powerPtr = pBuf.baseAddress else { return }
                cblas_sgemm(
                    CblasRowMajor,
                    CblasNoTrans,
                    CblasTrans,
                    Int32(Self.melBins),
                    Int32(Self.frameCount),
                    Int32(Self.spectrumBins),
                    0.25,
                    melPtr,
                    Int32(Self.spectrumBins),
                    powerPtr,
                    Int32(Self.spectrumBins),
                    0.0,
                    destination,
                    Int32(Self.frameCount)
                )
            }
        }

        // 4. Add eps=1e-6, clamp >= eps, natural log (`vvlogf`), and per-bin CMVN across 998 contiguous frames.
        var eps = Self.logEps
        let total = vDSP_Length(Self.featureCount)
        vDSP_vsadd(destination, 1, &eps, destination, 1, total)
        vDSP_vthr(destination, 1, &eps, destination, 1, total)
        var logCount = Int32(Self.featureCount)
        vvlogf(destination, destination, &logCount)

        let framesLen = vDSP_Length(Self.frameCount)
        for bin in 0..<Self.melBins {
            let rowPtr = destination.advanced(by: bin * Self.frameCount)
            var binMean: Float = 0
            vDSP_meanv(rowPtr, 1, &binMean, framesLen)
            var negBinMean = -binMean
            vDSP_vsadd(rowPtr, 1, &negBinMean, rowPtr, 1, framesLen)
        }
    }

    /// Computes `[80, 998]` FBank features and returns them as a contiguous `[Float]` array.
    public func computeFeatures(samples16k: ArraySlice<Float>, scratch: inout Scratch) -> [Float] {
        [Float](unsafeUninitializedCapacity: Self.featureCount) { dst, initializedCount in
            if let base = dst.baseAddress {
                computeFeatures(samples16k: samples16k, scratch: &scratch, into: base)
            }
            initializedCount = Self.featureCount
        }
    }

    /// Computes `[80, 998]` FBank features directly into a `[1, 1, 80, 998]` (or `[1, 80, 998]`) `MLMultiArray`.
    public func computeFeatures(
        samples16k: ArraySlice<Float>,
        scratch: inout Scratch,
        into multiArray: MLMultiArray
    ) {
        if multiArray.dataType == .float32 && multiArray.count >= Self.featureCount && Self.isContiguous(multiArray) {
            let ptr = multiArray.dataPointer.assumingMemoryBound(to: Float.self)
            computeFeatures(samples16k: samples16k, scratch: &scratch, into: ptr)
            return
        }
        let flat = computeFeatures(samples16k: samples16k, scratch: &scratch)
        let n = min(flat.count, multiArray.count)
        for i in 0..<n {
            multiArray[i] = NSNumber(value: flat[i])
        }
    }

    /// Computes `[80, 998]` FBank features for a batch of audio segments in parallel across available cores.
    /// Returns `[Float]` feature buffers in exact input index order (`results[i]` corresponds to `segments[i]`).
    public func computeFeaturesBatchParallel(
        _ segments: [ArraySlice<Float>],
        maxWorkers: Int = ProcessInfo.processInfo.activeProcessorCount
    ) -> [[Float]] {
        let count = segments.count
        guard count > 0 else { return [] }
        if count == 1 || maxWorkers <= 1 {
            var scratch = Scratch()
            return segments.map { computeFeatures(samples16k: $0, scratch: &scratch) }
        }
        let workerCount = min(count, max(1, maxWorkers))
        let storage = UnsafeMutablePointer<[Float]>.allocate(capacity: count)
        storage.initialize(repeating: [], count: count)
        defer {
            storage.deinitialize(count: count)
            storage.deallocate()
        }
        let chunkSize = (count + workerCount - 1) / workerCount
        DispatchQueue.concurrentPerform(iterations: workerCount) { workerIdx in
            let lo = workerIdx * chunkSize
            let hi = min(count, lo + chunkSize)
            guard lo < hi else { return }
            var scratch = Scratch()
            for idx in lo..<hi {
                storage[idx] = self.computeFeatures(samples16k: segments[idx], scratch: &scratch)
            }
        }
        return Array(UnsafeBufferPointer(start: storage, count: count))
    }

    @inline(__always)
    private static func isContiguous(_ arr: MLMultiArray) -> Bool {
        let shape = arr.shape
        let strides = arr.strides
        let rank = shape.count
        guard rank == strides.count, rank > 0 else { return false }
        var expected = 1
        for i in stride(from: rank - 1, through: 0, by: -1) {
            let dim = shape[i].intValue
            if dim > 1 && strides[i].intValue != expected { return false }
            expected *= max(1, dim)
        }
        return true
    }
}
