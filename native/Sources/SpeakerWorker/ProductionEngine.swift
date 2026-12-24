import Accelerate
import AudioCore
import AVFoundation
import CoreML
import Darwin
import Foundation

// Production on-device speaker diarization (LS-EEND) + voiceprint embedding (Community-1).
// Runs strictly in the isolated SpeakerWorker helper process. No audio or embeddings are logged.
//
// Performance & memory invariants (build 83):
// - Pass 1 (LS-EEND): 4s streaming read buffers -> 16 kHz -> exact 2:1 decimation to 8 kHz ->
//   cursor-indexed ProductionLSEEND (O(N), zero removeFirst memmove storms, <15 MB audio+mel RAM).
// - Pass 2 (WeSpeaker): single opened AVAudioFile + AVAudioConverter advancing sequentially across
//   time-sorted segments (forward seek with 100 ms source-rate preroll only when gap > 2s).
// - Embed cut: single windowed read via source-rate framePosition + 100 ms AAC preroll trim.
// - Live session: authorizedStartFrame floor, explicit gap-range subtraction (dropped packets never
//   count as covered speech), and 400 ms watermark wait eliminating stdin/socket channel races.

private enum WorkerEngineError: Error {
    case invalidRequest(String)
    case audioLoadFailed
    case modelUnavailable
}

/// Safe stride-aware MLMultiArray helpers preserving both Float32 fast-path and Float16/generic fallback.
private enum MultiArrayFastIO {
    @inline(__always)
    static func zero(_ arr: MLMultiArray) {
        let count = arr.count
        if arr.dataType == .float32, isContiguous(arr) {
            memset(arr.dataPointer, 0, count * MemoryLayout<Float>.size)
            return
        }
        for i in 0..<count { arr[i] = 0 }
    }

    @inline(__always)
    static func isContiguous(_ arr: MLMultiArray) -> Bool {
        let shape = arr.shape.map(\.intValue)
        let strides = arr.strides.map(\.intValue)
        guard shape.count == strides.count, !shape.isEmpty else { return false }
        var expected = 1
        for i in stride(from: shape.count - 1, through: 0, by: -1) {
            if shape[i] > 1 && strides[i] != expected { return false }
            expected *= max(1, shape[i])
        }
        return true
    }

    @inline(__always)
    static func writeScalar(_ arr: MLMultiArray, value: Float) {
        if arr.dataType == .float32 {
            arr.dataPointer.assumingMemoryBound(to: Float.self)[0] = value
        } else {
            arr[0] = NSNumber(value: value)
        }
    }

    @inline(__always)
    static func readFloat(_ arr: MLMultiArray, flatIndex: Int) -> Float {
        if arr.dataType == .float32, isContiguous(arr) {
            return arr.dataPointer.assumingMemoryBound(to: Float.self)[flatIndex]
        }
        return arr[flatIndex].floatValue
    }

    static func copyFlat(_ src: MLMultiArray, to dst: MLMultiArray) {
        let n = min(src.count, dst.count)
        if src.dataType == .float32 && dst.dataType == .float32 && isContiguous(src) && isContiguous(dst) {
            memcpy(dst.dataPointer, src.dataPointer, n * MemoryLayout<Float>.size)
            return
        }
        if src.dataType == .float32 && dst.dataType == .float32 && src.shape == dst.shape && src.shape.count >= 2 {
            let sStrides = src.strides.map(\.intValue)
            let dStrides = dst.strides.map(\.intValue)
            let dims = src.shape.map(\.intValue)
            let sPtr = src.dataPointer.assumingMemoryBound(to: Float.self)
            let dPtr = dst.dataPointer.assumingMemoryBound(to: Float.self)
            let lastDim = dims[dims.count - 1]
            let prevDim = dims[dims.count - 2]
            if dims.dropLast(2).allSatisfy({ $0 == 1 }) {
                let sRow = sStrides[dims.count - 2]
                let sCol = sStrides[dims.count - 1]
                let dRow = dStrides[dims.count - 2]
                let dCol = dStrides[dims.count - 1]
                for r in 0..<prevDim {
                    let sr = r * sRow
                    let dr = r * dRow
                    for c in 0..<lastDim {
                        dPtr[dr + c * dCol] = sPtr[sr + c * sCol]
                    }
                }
                return
            }
        }
        for i in 0..<n { dst[i] = src[i] }
    }

    static func copyTransposed2D(_ src: MLMultiArray, rows: Int, cols: Int, to dst: MLMultiArray) {
        // Maps src[t, k] (rows=998, cols=80) -> dst[k, t] (80 x 998), respecting exact strides.
        if src.dataType == .float32 && dst.dataType == .float32 && src.shape.count >= 2 && dst.shape.count >= 2 {
            let sStrides = src.strides.map(\.intValue)
            let dStrides = dst.strides.map(\.intValue)
            let sRow = sStrides[sStrides.count - 2]
            let sCol = sStrides[sStrides.count - 1]
            let dRow = dStrides[dStrides.count - 2]
            let dCol = dStrides[dStrides.count - 1]
            let sPtr = src.dataPointer.assumingMemoryBound(to: Float.self)
            let dPtr = dst.dataPointer.assumingMemoryBound(to: Float.self)
            for t in 0..<rows {
                let srcBase = t * sRow
                for k in 0..<cols {
                    dPtr[k * dRow + t * dCol] = sPtr[srcBase + k * sCol]
                }
            }
            return
        }
        for t in 0..<rows {
            for k in 0..<cols {
                dst[k * rows + t] = src[t * cols + k]
            }
        }
    }
}

/// Bounded streaming 16 kHz mono decoder feeding 4s source blocks into a callback (zero full-file RAM buffer).
private func streamDecodeMono16k(_ url: URL, chunkSeconds: Double = 4.0, onChunk: (UnsafeBufferPointer<Float>) throws -> Void) throws {
    let file = try AVAudioFile(forReading: url)
    let srcFmt = file.processingFormat
    let totalFrames = file.length
    guard totalFrames > 0, srcFmt.sampleRate > 0 else { return }
    guard let dstFmt = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 16_000, channels: 1, interleaved: false),
          let converter = AVAudioConverter(from: srcFmt, to: dstFmt) else {
        throw WorkerEngineError.audioLoadFailed
    }

    let srcChunkFrames = AVAudioFrameCount(max(4_096, min(262_144, Int((srcFmt.sampleRate * chunkSeconds).rounded()))))
    let dstChunkFrames = AVAudioFrameCount(max(4_096, Int((16_000.0 * chunkSeconds).rounded()) + 2_048))
    guard let srcBuf = AVAudioPCMBuffer(pcmFormat: srcFmt, frameCapacity: srcChunkFrames),
          let dstBuf = AVAudioPCMBuffer(pcmFormat: dstFmt, frameCapacity: dstChunkFrames) else {
        throw WorkerEngineError.audioLoadFailed
    }

    while true {
        dstBuf.frameLength = 0
        var readFailed = false
        var err: NSError?
        let status = converter.convert(to: dstBuf, error: &err) { _, outStatus in
            if file.framePosition >= totalFrames {
                outStatus.pointee = .endOfStream
                return nil
            }
            let left = totalFrames - file.framePosition
            let toRead = AVAudioFrameCount(min(Int64(srcChunkFrames), left))
            srcBuf.frameLength = 0
            do {
                try file.read(into: srcBuf, frameCount: toRead)
            } catch {
                readFailed = true
                outStatus.pointee = .endOfStream
                return nil
            }
            if srcBuf.frameLength == 0 {
                outStatus.pointee = .endOfStream
                return nil
            }
            outStatus.pointee = .haveData
            return srcBuf
        }
        if readFailed || err != nil || status == .error {
            throw WorkerEngineError.audioLoadFailed
        }
        if dstBuf.frameLength > 0, let ptr = dstBuf.floatChannelData?[0] {
            try onChunk(UnsafeBufferPointer(start: ptr, count: Int(dstBuf.frameLength)))
        }
        if status == .endOfStream || (dstBuf.frameLength == 0 && file.framePosition >= totalFrames) {
            break
        }
    }
}

/// Single-handle sequential 16 kHz mono window reader for Pass 2 & handleEmbedCut.
/// Reuses one AVAudioFile + AVAudioConverter; seeks forward with 100 ms source-rate AAC preroll when gap > 2s.
private final class SequentialAudioWindowReader {
    private let file: AVAudioFile
    private let srcFmt: AVAudioFormat
    private let dstFmt: AVAudioFormat
    private let converter: AVAudioConverter
    private let totalFrames: Int64
    private let srcChunkFrames: AVAudioFrameCount
    private let dstChunkFrames: AVAudioFrameCount
    private let srcBuf: AVAudioPCMBuffer
    private let dstBuf: AVAudioPCMBuffer

    private var ring: [Float] = []
    private var ringHead = 0
    private var ringStartFrame16k: Int64 = 0
    private var eofReached = false

    init(url: URL) throws {
        let f = try AVAudioFile(forReading: url)
        let sFmt = f.processingFormat
        guard f.length > 0, sFmt.sampleRate > 0,
              let dFmt = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 16_000, channels: 1, interleaved: false),
              let conv = AVAudioConverter(from: sFmt, to: dFmt) else {
            throw WorkerEngineError.audioLoadFailed
        }
        let sChunk = AVAudioFrameCount(max(4_096, min(131_072, Int((sFmt.sampleRate * 2.0).rounded()))))
        let dChunk = AVAudioFrameCount(36_000)
        guard let sb = AVAudioPCMBuffer(pcmFormat: sFmt, frameCapacity: sChunk),
              let db = AVAudioPCMBuffer(pcmFormat: dFmt, frameCapacity: dChunk) else {
            throw WorkerEngineError.audioLoadFailed
        }
        self.file = f
        self.srcFmt = sFmt
        self.dstFmt = dFmt
        self.converter = conv
        self.totalFrames = f.length
        self.srcChunkFrames = sChunk
        self.dstChunkFrames = dChunk
        self.srcBuf = sb
        self.dstBuf = db
    }

    private var bufferedCount: Int { ring.count - ringHead }
    private var bufferedEndFrame16k: Int64 { ringStartFrame16k + Int64(bufferedCount) }

    private func resetAndSeek(toTargetFrame16k target16k: Int64) {
        // 100 ms AAC preroll in source file sample rate to eliminate MDCT transient distortion on seek.
        let preroll16k: Int64 = 1_600
        let seek16k = max(0, target16k - preroll16k)
        let ratio = srcFmt.sampleRate / 16_000.0
        let seekSrc = max(0, min(totalFrames, Int64((Double(seek16k) * ratio).rounded(.down))))
        file.framePosition = seekSrc
        converter.reset()
        ring.removeAll(keepingCapacity: true)
        ringHead = 0
        ringStartFrame16k = Int64((Double(seekSrc) * 16_000.0 / srcFmt.sampleRate).rounded())
        eofReached = seekSrc >= totalFrames
    }

    private func decodeMore() throws {
        guard !eofReached else { return }
        dstBuf.frameLength = 0
        var readFailed = false
        var err: NSError?
        let status = converter.convert(to: dstBuf, error: &err) { _, outStatus in
            if self.file.framePosition >= self.totalFrames {
                outStatus.pointee = .endOfStream
                return nil
            }
            let left = self.totalFrames - self.file.framePosition
            let toRead = AVAudioFrameCount(min(Int64(self.srcChunkFrames), left))
            self.srcBuf.frameLength = 0
            do {
                try self.file.read(into: self.srcBuf, frameCount: toRead)
            } catch {
                readFailed = true
                outStatus.pointee = .endOfStream
                return nil
            }
            if self.srcBuf.frameLength == 0 {
                outStatus.pointee = .endOfStream
                return nil
            }
            outStatus.pointee = .haveData
            return self.srcBuf
        }
        if readFailed || err != nil || status == .error {
            throw WorkerEngineError.audioLoadFailed
        }
        if dstBuf.frameLength > 0, let ptr = dstBuf.floatChannelData?[0] {
            ring.append(contentsOf: UnsafeBufferPointer(start: ptr, count: Int(dstBuf.frameLength)))
        }
        if status == .endOfStream || (dstBuf.frameLength == 0 && file.framePosition >= totalFrames) {
            eofReached = true
        }
    }

    private func discardBefore(_ frame16k: Int64) {
        guard frame16k > ringStartFrame16k else { return }
        let advance = min(bufferedCount, Int(frame16k - ringStartFrame16k))
        ringHead += advance
        ringStartFrame16k += Int64(advance)
        if ringHead >= 32_768 {
            ring.removeFirst(ringHead)
            ringHead = 0
        }
    }

    /// Read exact 16 kHz mono slice for [startMS, endMS). Supports sequential ascending calls or arbitrary seek.
    func readWindow(startMS: Int, endMS: Int) throws -> [Float] {
        guard endMS > startMS, startMS >= 0 else { return [] }
        let wantStart = Int64(startMS) * 16
        let wantEnd = Int64(endMS) * 16

        if wantStart < ringStartFrame16k || wantStart > bufferedEndFrame16k + 32_000 {
            resetAndSeek(toTargetFrame16k: wantStart)
        }
        while !eofReached && bufferedEndFrame16k < wantEnd {
            try decodeMore()
            if ringStartFrame16k + 32_768 < wantStart {
                discardBefore(wantStart)
            }
        }
        let availStart = max(wantStart, ringStartFrame16k)
        let availEnd = min(wantEnd, bufferedEndFrame16k)
        guard availEnd > availStart else { return [] }
        let lo = ringHead + Int(availStart - ringStartFrame16k)
        let hi = ringHead + Int(availEnd - ringStartFrame16k)
        let out = Array(ring[lo..<hi])
        // Trim past frames while keeping a small 1s overlap margin for slightly overlapping timestamps.
        if wantStart > 16_000 {
            discardBefore(wantStart - 16_000)
        }
        return out
    }
}

private func loadMonoAudioWindow(_ url: URL, startMS: Int, endMS: Int) throws -> [Float] {
    let reader = try SequentialAudioWindowReader(url: url)
    return try reader.readWindow(startMS: startMS, endMS: endMS)
}

private func decimate16kTo8k(_ samples16k: [Float]) -> [Float] {
    guard samples16k.count >= 2 else { return [] }
    let count = samples16k.count / 2
    var out = [Float](repeating: 0, count: count)
    for i in 0..<count {
        out[i] = 0.5 * (samples16k[2 * i] + samples16k[2 * i + 1])
    }
    return out
}

private func activeVoicedMS(_ samples16k: ArraySlice<Float>) -> Int {
    guard !samples16k.isEmpty else { return 0 }
    let base = samples16k.startIndex
    let count = samples16k.count
    var voicedFrames = 0
    var pos = 0
    while pos < count {
        let end = min(pos + 160, count)
        var energy = 0.0
        for idx in (base + pos)..<(base + end) {
            let v = Double(samples16k[idx])
            energy += v * v
        }
        let rms2 = energy / Double(end - pos)
        if rms2.isFinite && rms2 >= 0.000081 { // rms >= 0.009
            voicedFrames += (end - pos)
        }
        pos = end
    }
    return voicedFrames * 1000 / 16_000
}

private func normalizeVector(_ v: [Float]) -> [Float]? {
    guard !v.isEmpty, v.allSatisfy(\.isFinite) else { return nil }
    let norm = sqrt(v.reduce(0.0) { $0 + Double($1) * Double($1) })
    guard norm.isFinite && norm > 1e-8 else { return nil }
    return v.map { Float(Double($0) / norm) }
}

private func cosineSimilarity(_ a: [Float], _ b: [Float]) -> Double {
    guard a.count == b.count else { return -1.0 }
    var dot = 0.0
    for i in 0..<a.count { dot += Double(a[i]) * Double(b[i]) }
    return dot
}

private final class Community1Embedder {
    private let fbank: MLModel
    private let emb: MLModel
    private let cleanupFBank: () -> Void
    private let cleanupEmb: () -> Void
    private let audioArr: MLMultiArray
    private let selectedArr: MLMultiArray
    private let weightsArr: MLMultiArray
    private let maxSamples: Int
    private let fProvider: MLDictionaryFeatureProvider
    private let eProvider: MLDictionaryFeatureProvider

    init(modelDir: URL) throws {
        let f = try SpeakerPinnedCoreML.loadIsolated(
            modelDir.appendingPathComponent("FBank.mlmodelc", isDirectory: true),
            files: SpeakerModelManifest.fbankFiles
        )
        do {
            let e = try SpeakerPinnedCoreML.loadIsolated(
                modelDir.appendingPathComponent("Embedding.mlmodelc", isDirectory: true),
                files: SpeakerModelManifest.embeddingFiles
            )
            guard let cAudio = f.model.modelDescription.inputDescriptionsByName["audio"]?.multiArrayConstraint,
                  let cSel = e.model.modelDescription.inputDescriptionsByName["fbank_features"]?.multiArrayConstraint,
                  let cW = e.model.modelDescription.inputDescriptionsByName["weights"]?.multiArrayConstraint else {
                e.cleanup()
                throw WorkerEngineError.modelUnavailable
            }
            let aArr = try MLMultiArray(shape: cAudio.shape, dataType: cAudio.dataType)
            let sArr = try MLMultiArray(shape: cSel.shape, dataType: cSel.dataType)
            let wArr = try MLMultiArray(shape: cW.shape, dataType: cW.dataType)
            if wArr.dataType == .float32 && MultiArrayFastIO.isContiguous(wArr) {
                let wPtr = wArr.dataPointer.assumingMemoryBound(to: Float.self)
                for i in 0..<wArr.count { wPtr[i] = 1.0 }
            } else {
                for i in 0..<wArr.count { wArr[i] = 1 }
            }
            self.fbank = f.model
            self.cleanupFBank = f.cleanup
            self.emb = e.model
            self.cleanupEmb = e.cleanup
            self.audioArr = aArr
            self.selectedArr = sArr
            self.weightsArr = wArr
            self.maxSamples = cAudio.shape.map(\.intValue).reduce(1, *)
            self.fProvider = try MLDictionaryFeatureProvider(dictionary: [
                "audio": MLFeatureValue(multiArray: aArr),
            ])
            self.eProvider = try MLDictionaryFeatureProvider(dictionary: [
                "fbank_features": MLFeatureValue(multiArray: sArr),
                "weights": MLFeatureValue(multiArray: wArr),
            ])
        } catch {
            f.cleanup()
            throw error
        }
    }

    deinit {
        cleanupFBank()
        cleanupEmb()
    }

    func extract(samples16k: ArraySlice<Float>) throws -> [Float] {
        guard !samples16k.isEmpty else { throw WorkerEngineError.audioLoadFailed }
        // Cap to 10s (160,000 samples) centered on utterance; tile shorter clean segments per FluidAudio Community-1 recipe.
        let slice: ArraySlice<Float>
        if samples16k.count > maxSamples {
            let excess = samples16k.count - maxSamples
            let lo = samples16k.startIndex + excess / 2
            slice = samples16k[lo..<(lo + maxSamples)]
        } else {
            slice = samples16k
        }
        let base = slice.startIndex
        let len = slice.count
        if audioArr.dataType == .float32 && MultiArrayFastIO.isContiguous(audioArr) {
            let outPtr = audioArr.dataPointer.assumingMemoryBound(to: Float.self)
            var dstOff = 0
            let total = audioArr.count
            slice.withUnsafeBufferPointer { srcBuf in
                guard let srcBase = srcBuf.baseAddress else { return }
                while dstOff < total {
                    let take = min(len, total - dstOff)
                    memcpy(outPtr.advanced(by: dstOff), srcBase, take * MemoryLayout<Float>.size)
                    dstOff += take
                }
            }
        } else {
            for i in 0..<audioArr.count {
                audioArr[i] = NSNumber(value: slice[base + (i % len)])
            }
        }
        let raw: [Float] = try autoreleasepool {
            guard let fOut = try fbank.prediction(from: fProvider).featureValue(for: "fbank_features")?.multiArrayValue else {
                throw WorkerEngineError.modelUnavailable
            }
            if fOut.shape == [1, 1, 80, 998] || fOut.shape == [1, 80, 998] {
                MultiArrayFastIO.copyFlat(fOut, to: selectedArr)
            } else if fOut.shape == [1, 998, 80] || fOut.shape == [1, 1, 998, 80] {
                MultiArrayFastIO.copyTransposed2D(fOut, rows: 998, cols: 80, to: selectedArr)
            } else {
                throw WorkerEngineError.modelUnavailable
            }
            guard let eOut = try emb.prediction(from: eProvider).featureValue(for: "embedding")?.multiArrayValue,
                  eOut.count == 256 else {
                throw WorkerEngineError.modelUnavailable
            }
            return (0..<256).map { MultiArrayFastIO.readFloat(eOut, flatIndex: $0) }
        }
        guard let norm = normalizeVector(raw) else { throw WorkerEngineError.modelUnavailable }
        return norm
    }
}

private final class StaticFeatureProvider: NSObject, MLFeatureProvider {
    private let values: [String: MLFeatureValue]
    let featureNames: Set<String>

    init(values: [String: MLFeatureValue]) {
        self.values = values
        self.featureNames = Set(values.keys)
        super.init()
    }

    func featureValue(for featureName: String) -> MLFeatureValue? {
        values[featureName]
    }
}

private final class ProductionLSEEND {
    private let model: MLModel
    private let cleanup: () -> Void
    private let fft: FFTSetup
    private let stateNames = ["enc_ret_kv", "enc_ret_scale", "enc_conv_cache", "dec_ret_kv", "dec_ret_scale", "top_buffer"]

    // Ping-pong pre-allocated state banks + zero-copy MLPredictionOptions.outputBackings (eliminates 260k IOSurface allocs/hr).
    private var frameArr: MLMultiArray!
    private var ingestArr: MLMultiArray!
    private var decodeArr: MLMultiArray!
    private var logitsOut: MLMultiArray!
    private var bankA: [String: MLMultiArray] = [:]
    private var bankB: [String: MLMultiArray] = [:]
    private var providerA: StaticFeatureProvider!
    private var providerB: StaticFeatureProvider!
    private var optionsAB: MLPredictionOptions!
    private var optionsBA: MLPredictionOptions!
    private var parity = 0

    // O(1) cursor-indexed buffers (never O(N^2) removeFirst per frame).
    private var pcm = [Float](repeating: 0, count: 100)
    private var pcmHead = 0
    private var mels = [Float](repeating: 0, count: 7 * 23) // flat row-major (frames * 23)
    private var melHeadFrames = 0
    private var mean = [Float](repeating: 0, count: 23)
    private var processedMels = 0
    private var modelSteps = 0

    // Pre-allocated DSP work buffers (zero per-10ms heap allocation).
    private let window = (0..<200).map { 0.5 - 0.5 * cos(2 * Float.pi * Float($0) / 200) }
    private let flatFilter: [Float] // contiguous 23 x 513 row-major matrix
    private var fftReal = [Float](repeating: 0, count: 1024)
    private var fftImag = [Float](repeating: 0, count: 1024)
    private var fftPowers = [Float](repeating: 0, count: 513)
    private var bandEnergies = [Float](repeating: 0, count: 23)

    init(modelDir: URL, computeUnits: MLComputeUnits = .cpuOnly) throws {
        // LS-EEND step is a tiny stateful recurrent model (15x23 inputs, ~37k steps/hour);
        // .cpuOnly + ping-pong outputBackings avoids ANE IPC & per-step IOSurface allocation while staying bit-exact.
        let envCU = ProcessInfo.processInfo.environment["VERA_LSEEND_COMPUTE_UNITS"]
        let resolvedUnits: MLComputeUnits = (envCU == "ane") ? .cpuAndNeuralEngine : computeUnits
        let loaded = try SpeakerPinnedCoreML.loadIsolated(
            modelDir.appendingPathComponent("ls_eend_dih3_step.mlmodelc", isDirectory: true),
            files: SpeakerModelManifest.lseendFiles,
            computeUnits: resolvedUnits
        )
        self.model = loaded.model
        self.cleanup = loaded.cleanup
        func hz(_ mel: Double) -> Double { mel < 15 ? mel * (200 / 3) : 1000 * exp(log(6.4) / 27 * (mel - 15)) }
        let maxMel = 15 + log(4) / (log(6.4) / 27)
        let nodes = (0..<25).map { hz(maxMel * Double($0) / 24) }
        var flat = [Float](repeating: 0, count: 23 * 513)
        for i in 0..<23 {
            let rowBase = i * 513
            for bin in 0...512 {
                let f = Double(bin) * 8000 / 1024
                let a = (f - nodes[i]) / (nodes[i + 1] - nodes[i])
                let b = (nodes[i + 2] - f) / (nodes[i + 2] - nodes[i + 1])
                flat[rowBase + bin] = Float(max(0, min(a, b)) * 2 / (nodes[i + 2] - nodes[i]))
            }
        }
        self.flatFilter = flat
        guard let fft = vDSP_create_fftsetup(10, FFTRadix(kFFTRadix2)) else {
            loaded.cleanup()
            throw WorkerEngineError.modelUnavailable
        }
        self.fft = fft
        try allocateBuffers()
        try reset()
    }

    deinit {
        vDSP_destroy_fftsetup(fft)
        cleanup()
    }

    private func allocateBuffers() throws {
        let inDescs = model.modelDescription.inputDescriptionsByName
        let outDescs = model.modelDescription.outputDescriptionsByName
        guard let cFrame = inDescs["frame"]?.multiArrayConstraint,
              let cIngest = inDescs["ingest"]?.multiArrayConstraint,
              let cDecode = inDescs["decode"]?.multiArrayConstraint,
              let cLogits = outDescs["full_logits"]?.multiArrayConstraint else {
            throw WorkerEngineError.modelUnavailable
        }
        frameArr = try MLMultiArray(shape: cFrame.shape, dataType: cFrame.dataType)
        ingestArr = try MLMultiArray(shape: cIngest.shape, dataType: cIngest.dataType)
        decodeArr = try MLMultiArray(shape: cDecode.shape, dataType: cDecode.dataType)
        logitsOut = try MLMultiArray(shape: cLogits.shape, dataType: cLogits.dataType)

        var aBank: [String: MLMultiArray] = [:]
        var bBank: [String: MLMultiArray] = [:]
        var aFeat: [String: MLFeatureValue] = [
            "frame": MLFeatureValue(multiArray: frameArr),
            "ingest": MLFeatureValue(multiArray: ingestArr),
            "decode": MLFeatureValue(multiArray: decodeArr),
        ]
        var bFeat = aFeat
        var backAB: [String: Any] = ["full_logits": logitsOut!]
        var backBA: [String: Any] = ["full_logits": logitsOut!]

        for name in stateNames {
            guard let c = inDescs[name]?.multiArrayConstraint else { throw WorkerEngineError.modelUnavailable }
            let arrA = try MLMultiArray(shape: c.shape, dataType: c.dataType)
            let arrB = try MLMultiArray(shape: c.shape, dataType: c.dataType)
            aBank[name] = arrA
            bBank[name] = arrB
            aFeat[name] = MLFeatureValue(multiArray: arrA)
            bFeat[name] = MLFeatureValue(multiArray: arrB)
            backAB[name + "_out"] = arrB
            backBA[name + "_out"] = arrA
        }

        bankA = aBank
        bankB = bBank
        providerA = StaticFeatureProvider(values: aFeat)
        providerB = StaticFeatureProvider(values: bFeat)
        let optAB = MLPredictionOptions()
        optAB.outputBackings = backAB
        optionsAB = optAB
        let optBA = MLPredictionOptions()
        optBA.outputBackings = backBA
        optionsBA = optBA
    }

    func reset() throws {
        pcm = [Float](repeating: 0, count: 100)
        pcmHead = 0
        mels = [Float](repeating: 0, count: 7 * 23)
        melHeadFrames = 0
        mean = [Float](repeating: 0, count: 23)
        processedMels = 0
        modelSteps = 0
        parity = 0
        MultiArrayFastIO.zero(frameArr)
        MultiArrayFastIO.zero(ingestArr)
        MultiArrayFastIO.zero(decodeArr)
        MultiArrayFastIO.zero(logitsOut)
        for name in stateNames {
            if let a = bankA[name] { MultiArrayFastIO.zero(a) }
            if let b = bankB[name] { MultiArrayFastIO.zero(b) }
        }
    }

    private func computeNextMelFrame() {
        _ = fftReal.withUnsafeMutableBytes { memset($0.baseAddress!, 0, $0.count) }
        _ = fftImag.withUnsafeMutableBytes { memset($0.baseAddress!, 0, $0.count) }
        pcm.withUnsafeBufferPointer { pBuf in
            window.withUnsafeBufferPointer { wBuf in
                fftReal.withUnsafeMutableBufferPointer { rBuf in
                    vDSP_vmul(pBuf.baseAddress!.advanced(by: pcmHead), 1,
                              wBuf.baseAddress!, 1,
                              rBuf.baseAddress!.advanced(by: 412), 1,
                              200)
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
        for bandIdx in 0..<23 {
            let val = log10(max(bandEnergies[bandIdx], 1e-10))
            mean[bandIdx] += (val - mean[bandIdx]) * invN
            mels.append(val - mean[bandIdx])
        }
    }

    /// Push 8 kHz mono samples (arbitrary length) and return 10 Hz slot bitmasks (bit k = speaker slot k+1).
    func push(_ samples8k: [Float]) throws -> [UInt16] {
        pcm.append(contentsOf: samples8k)
        while pcm.count - pcmHead >= 200 {
            computeNextMelFrame()
            pcmHead += 80
        }
        if pcmHead >= 16_384 {
            pcm.removeFirst(pcmHead)
            pcmHead = 0
        }
        return try stepAvailable()
    }

    func finish() throws -> [UInt16] {
        return try push([Float](repeating: 0, count: 8000))
    }

    private enum SavedTensor {
        case bytes(Data)
        case numbers([NSNumber])
    }

    private static func snapshotTensor(_ arr: MLMultiArray) -> SavedTensor {
        if MultiArrayFastIO.isContiguous(arr) {
            let elemSize: Int
            switch arr.dataType {
            case .float16: elemSize = 2
            case .double: elemSize = 8
            default: elemSize = 4
            }
            return .bytes(Data(bytes: arr.dataPointer, count: arr.count * elemSize))
        }
        return .numbers((0..<arr.count).map { arr[$0] })
    }

    private static func restoreTensor(_ saved: SavedTensor, into arr: MLMultiArray) {
        switch saved {
        case let .bytes(data):
            data.withUnsafeBytes { raw in
                if let base = raw.baseAddress {
                    memcpy(arr.dataPointer, base, data.count)
                }
            }
        case let .numbers(nums):
            for (idx, num) in nums.enumerated() where idx < arr.count {
                arr[idx] = num
            }
        }
    }

    /// Non-destructively flushes up to `maxSteps` right-context masks already buffered inside
    /// LS-EEND's 9-step causal delay line, then restores exact recurrent & DSP state for live streaming.
    func peekBufferedMasks(maxSteps: Int) -> [UInt16] {
        guard maxSteps > 0 else { return [] }
        let savedPCM = Array(pcm[pcmHead..<pcm.count])
        let savedMels = Array(mels[(melHeadFrames * 23)..<mels.count])
        let savedMean = mean
        let savedProcessedMels = processedMels
        let savedModelSteps = modelSteps
        let savedParity = parity
        var savedA: [String: SavedTensor] = [:]
        var savedB: [String: SavedTensor] = [:]
        for name in stateNames {
            if let a = bankA[name] { savedA[name] = Self.snapshotTensor(a) }
            if let b = bankB[name] { savedB[name] = Self.snapshotTensor(b) }
        }
        defer {
            pcm = savedPCM
            pcmHead = 0
            mels = savedMels
            melHeadFrames = 0
            mean = savedMean
            processedMels = savedProcessedMels
            modelSteps = savedModelSteps
            parity = savedParity
            for name in stateNames {
                if let s = savedA[name], let a = bankA[name] { Self.restoreTensor(s, into: a) }
                if let s = savedB[name], let b = bankB[name] { Self.restoreTensor(s, into: b) }
            }
        }
        let flushed = (try? push([Float](repeating: 0, count: 8000))) ?? []
        return Array(flushed.prefix(maxSteps))
    }

    private func stepAvailable() throws -> [UInt16] {
        var masks: [UInt16] = []
        guard let flat = frameArr, let ingest = ingestArr, let decode = decodeArr, let logits = logitsOut else {
            throw WorkerEngineError.modelUnavailable
        }
        let flatIsFloat32Contig = (flat.dataType == .float32 && MultiArrayFastIO.isContiguous(flat) && flat.count >= 345)
        let flatPtr = flatIsFloat32Contig ? flat.dataPointer.assumingMemoryBound(to: Float.self) : nil
        let logitsIsFloat32Contig = (logits.dataType == .float32 && MultiArrayFastIO.isContiguous(logits) && logits.count >= 12)
        let logitsPtr = logitsIsFloat32Contig ? logits.dataPointer.assumingMemoryBound(to: Float.self) : nil

        while (mels.count / 23) - melHeadFrames >= 15 {
            try autoreleasepool {
                let baseFloatOffset = melHeadFrames * 23
                if let flatPtr {
                    _ = mels.withUnsafeBufferPointer { buf in
                        memcpy(flatPtr, buf.baseAddress!.advanced(by: baseFloatOffset), 345 * MemoryLayout<Float>.size)
                    }
                } else {
                    for i in 0..<345 {
                        flat[i] = NSNumber(value: mels[baseFloatOffset + i])
                    }
                }
                MultiArrayFastIO.writeScalar(ingest, value: 1.0)
                MultiArrayFastIO.writeScalar(decode, value: modelSteps >= 9 ? 1.0 : 0.0)

                if parity == 0 {
                    _ = try model.prediction(from: providerA, options: optionsAB)
                } else {
                    _ = try model.prediction(from: providerB, options: optionsBA)
                }
                parity ^= 1

                if modelSteps >= 9 {
                    var mask: UInt16 = 0
                    if let logitsPtr {
                        for slot in 1...10 {
                            if logitsPtr[slot] > 0.0 {
                                mask |= (1 << UInt16(slot - 1))
                            }
                        }
                    } else {
                        for slot in 1...10 {
                            if MultiArrayFastIO.readFloat(logits, flatIndex: slot) > 0.0 {
                                mask |= (1 << UInt16(slot - 1))
                            }
                        }
                    }
                    masks.append(mask)
                }
                melHeadFrames += 10
                modelSteps += 1
            }
        }
        if melHeadFrames >= 1_024 {
            mels.removeFirst(melHeadFrames * 23)
            melHeadFrames = 0
        }
        return masks
    }

    /// 5-frame (500ms) per-slot median filter eliminates single-frame glitches while preserving real overlap.
    static func medianSmooth(_ masks: [UInt16], radius: Int = 2) -> [UInt16] {
        guard masks.count > 2 else { return masks }
        let n = masks.count
        var out = [UInt16](repeating: 0, count: n)
        for i in 0..<n {
            let lo = max(0, i - radius)
            let hi = min(n - 1, i + radius)
            let win = hi - lo + 1
            let half = win / 2
            var smoothed: UInt16 = 0
            for bit in 0..<10 {
                let flag: UInt16 = 1 << UInt16(bit)
                var on = 0
                for j in lo...hi where (masks[j] & flag) != 0 { on += 1 }
                if on > half { smoothed |= flag }
            }
            out[i] = smoothed
        }
        return out
    }
}

private final class OnlineCosineClusterer {
    struct Cluster {
        let groupID: String
        var sum: [Double]
        var count: Int
        var centroid: [Float]
    }
    private let threshold: Double
    private(set) var clusters: [Cluster] = []

    init(threshold: Double = 0.56) {
        self.threshold = threshold
    }

    func assign(_ embedding: [Float]) -> String {
        var bestIdx: Int?
        var bestScore = -1.0
        for (idx, c) in clusters.enumerated() {
            let s = cosineSimilarity(c.centroid, embedding)
            if s > bestScore {
                bestScore = s
                bestIdx = idx
            }
        }
        if let idx = bestIdx, bestScore >= threshold {
            for i in 0..<embedding.count { clusters[idx].sum[i] += Double(embedding[i]) }
            clusters[idx].count += 1
            let norm = sqrt(clusters[idx].sum.reduce(0.0) { $0 + $1 * $1 })
            if norm > 1e-8 {
                clusters[idx].centroid = clusters[idx].sum.map { Float($0 / norm) }
            }
            return clusters[idx].groupID
        }
        let gid = "g\(clusters.count + 1)"
        clusters.append(Cluster(groupID: gid, sum: embedding.map(Double.init), count: 1, centroid: embedding))
        return gid
    }

    func bestExistingGroup(_ embedding: [Float]) -> String? {
        var bestGID: String?
        var bestScore = -1.0
        for c in clusters {
            let s = cosineSimilarity(c.centroid, embedding)
            if s > bestScore {
                bestScore = s
                bestGID = c.groupID
            }
        }
        return bestScore >= threshold ? bestGID : nil
    }
}

/// Offline exact average-linkage AHC speaker clusterer for full-meeting analysis (build 84).
/// - Uses exact mean pairwise cosine similarity `dot(sum_A, sum_B) / (|A| * |B|)` to avoid
///   centroid-linkage snowball collapse while handling real conference-room acoustic variance.
/// - For large meetings (`N >= 12`), absorbs high-confidence singletons into nearest multi-segment
///   clusters (with margin check) and prunes ambiguous/mixed-speaker singletons to `unresolved`
///   instead of exploding into dozens of 1-utterance noise groups.
private final class OfflineSpeakerClusterer {
    struct InputItem {
        let origIndex: Int
        let embedding: [Float]
        let voicedMS: Int
    }

    private let threshold: Double
    private let absorbThreshold: Double
    private let absorbMargin: Double
    private let distinctGuestMaxSim: Double
    private let distinctGuestMinVoicedMS: Int
    private let maxDistinctSingletonGuests: Int

    init(
        threshold: Double = 0.42,
        absorbThreshold: Double = 0.48,
        absorbMargin: Double = 0.04,
        distinctGuestMaxSim: Double = 0.30,
        distinctGuestMinVoicedMS: Int = 3_000,
        maxDistinctSingletonGuests: Int = 5
    ) {
        self.threshold = threshold
        self.absorbThreshold = absorbThreshold
        self.absorbMargin = absorbMargin
        self.distinctGuestMaxSim = distinctGuestMaxSim
        self.distinctGuestMinVoicedMS = distinctGuestMinVoicedMS
        self.maxDistinctSingletonGuests = maxDistinctSingletonGuests
    }

    private static func unitNormalized(_ v: [Float]) -> [Double] {
        var sq = 0.0
        for x in v {
            let d = Double(x)
            sq += d * d
        }
        let norm = sqrt(sq)
        if norm <= 1e-12 {
            return [Double](repeating: 0.0, count: v.count)
        }
        let inv = 1.0 / norm
        return v.map { Double($0) * inv }
    }

    private static func dotProduct(_ a: [Double], _ b: [Double]) -> Double {
        let n = min(a.count, b.count)
        var s = 0.0
        for i in 0..<n { s += a[i] * b[i] }
        return s
    }

    private static func l2Normalize(_ v: [Double]) -> [Double] {
        var sq = 0.0
        for x in v { sq += x * x }
        let norm = sqrt(sq)
        if norm <= 1e-12 { return v }
        let inv = 1.0 / norm
        return v.map { $0 * inv }
    }

    /// Returns `[origIndex: groupID]` sorted descending by cluster size (`g1` = primary speaker).
    /// Items pruned as noisy/mixed singletons are omitted (caller marks them `unresolved`).
    func cluster(_ items: [InputItem]) -> [Int: String] {
        guard !items.isEmpty else { return [:] }
        if items.count == 1 {
            return [items[0].origIndex: "g1"]
        }

        let unitVecs = items.map { Self.unitNormalized($0.embedding) }
        let dim = unitVecs[0].count

        // Initialize base clusters; for very large meetings (> 1,500 embedded segments),
        // pre-compress tight pairs (>= 0.78) so exact average-linkage AHC stays < 300 ms.
        var members: [[Int]] = []
        var sums: [[Double]] = []
        var sizes: [Int] = []

        if items.count > 1_500 {
            let maxMicro = 1_500
            var microCentroids: [[Double]] = []
            microCentroids.reserveCapacity(maxMicro)
            for idx in 0..<items.count {
                let u = unitVecs[idx]
                var bestM: Int?
                var bestS = 0.78
                var bestOverallM: Int?
                var bestOverallS = -2.0
                for m in 0..<microCentroids.count {
                    let s = Self.dotProduct(microCentroids[m], u)
                    if s > bestOverallS {
                        bestOverallS = s
                        bestOverallM = m
                    }
                    if s >= bestS {
                        bestS = s
                        bestM = m
                    }
                }
                if let m = bestM {
                    members[m].append(idx)
                    sizes[m] += 1
                    for d in 0..<dim { sums[m][d] += u[d] }
                    microCentroids[m] = Self.l2Normalize(sums[m])
                } else if microCentroids.count < maxMicro {
                    members.append([idx])
                    sums.append(u)
                    sizes.append(1)
                    microCentroids.append(u)
                } else if let m = bestOverallM {
                    // Hard-cap micro-clusters at 1,500 so sumDot never exceeds ~18 MB even on noisy 8k-seg inputs.
                    members[m].append(idx)
                    sizes[m] += 1
                    for d in 0..<dim { sums[m][d] += u[d] }
                    microCentroids[m] = Self.l2Normalize(sums[m])
                }
            }
        } else {
            members.reserveCapacity(items.count)
            sums.reserveCapacity(items.count)
            sizes.reserveCapacity(items.count)
            for idx in 0..<items.count {
                members.append([idx])
                sums.append(unitVecs[idx])
                sizes.append(1)
            }
        }

        let mCount = members.count
        var sumDot = [Double](repeating: 0.0, count: mCount * mCount)
        for i in 0..<mCount {
            let si = sums[i]
            sumDot[i * mCount + i] = Self.dotProduct(si, si)
            if i + 1 < mCount {
                for j in (i + 1)..<mCount {
                    let val = Self.dotProduct(si, sums[j])
                    sumDot[i * mCount + j] = val
                    sumDot[j * mCount + i] = val
                }
            }
        }

        var active = Array(0..<mCount)
        while active.count > 1 {
            var bestSim = -2.0
            var bestAI = 0
            var bestBI = 1
            let activeCount = active.count
            for ai in 0..<(activeCount - 1) {
                let a = active[ai]
                let rowBase = a * mCount
                let sa = Double(sizes[a])
                for bi in (ai + 1)..<activeCount {
                    let b = active[bi]
                    let avgSim = sumDot[rowBase + b] / (sa * Double(sizes[b]))
                    if avgSim > bestSim {
                        bestSim = avgSim
                        bestAI = ai
                        bestBI = bi
                    }
                }
            }
            if bestSim < threshold {
                break
            }
            let a = active[bestAI]
            let b = active[bestBI]
            sizes[a] += sizes[b]
            members[a].append(contentsOf: members[b])
            for d in 0..<dim { sums[a][d] += sums[b][d] }
            let rowA = a * mCount
            let rowB = b * mCount
            for c in active where c != a && c != b {
                let updated = sumDot[rowA + c] + sumDot[rowB + c]
                sumDot[rowA + c] = updated
                sumDot[c * mCount + a] = updated
            }
            active.remove(at: bestBI)
        }

        // Smart singleton handling for non-trivial meetings (N >= 12).
        // Short meetings (N < 12) keep all clusters verbatim so single-utterance speakers stay intact.
        var finalClusters: [[Int]] = []
        if items.count >= 12 {
            let multi = active.filter { sizes[$0] >= 2 }
            let singles = active.filter { sizes[$0] == 1 }
            if !multi.isEmpty && !singles.isEmpty {
                let multiCentroids = multi.map { Self.l2Normalize(sums[$0]) }
                var absorbed: [Int: [Int]] = [:]
                var distinctGuests: [(clusterIdx: Int, voicedMS: Int)] = []

                for s in singles {
                    let itemIdx = members[s][0]
                    let sVec = unitVecs[itemIdx]
                    var bestPos = 0
                    var bestSim = -2.0
                    var secondSim = -2.0
                    for pos in 0..<multiCentroids.count {
                        let sim = Self.dotProduct(sVec, multiCentroids[pos])
                        if sim > bestSim {
                            secondSim = bestSim
                            bestSim = sim
                            bestPos = pos
                        } else if sim > secondSim {
                            secondSim = sim
                        }
                    }
                    let marginOK = (multiCentroids.count == 1) || ((bestSim - secondSim) >= absorbMargin)
                    if bestSim >= absorbThreshold && marginOK {
                        let targetCluster = multi[bestPos]
                        absorbed[targetCluster, default: []].append(itemIdx)
                    } else if bestSim < distinctGuestMaxSim && items[itemIdx].voicedMS >= distinctGuestMinVoicedMS {
                        distinctGuests.append((s, items[itemIdx].voicedMS))
                    }
                    // Otherwise ambiguous/noisy/mixed singleton -> omitted (marked unresolved).
                }

                for m in multi {
                    var combined = members[m]
                    if let extra = absorbed[m] {
                        combined.append(contentsOf: extra)
                    }
                    finalClusters.append(combined)
                }
                distinctGuests.sort {
                    if $0.voicedMS != $1.voicedMS { return $0.voicedMS > $1.voicedMS }
                    return members[$0.clusterIdx][0] < members[$1.clusterIdx][0]
                }
                for guest in distinctGuests.prefix(maxDistinctSingletonGuests) {
                    finalClusters.append(members[guest.clusterIdx])
                }
            } else if multi.isEmpty && !singles.isEmpty {
                // Extreme all-singleton meeting (N >= 12 with zero pairs >= threshold): keep only
                // up to maxDistinctSingletonGuests clean long utterances, pruning noisy fragments.
                var distinctGuests: [(clusterIdx: Int, voicedMS: Int)] = []
                for s in singles {
                    let itemIdx = members[s][0]
                    if items[itemIdx].voicedMS >= distinctGuestMinVoicedMS {
                        distinctGuests.append((s, items[itemIdx].voicedMS))
                    }
                }
                distinctGuests.sort {
                    if $0.voicedMS != $1.voicedMS { return $0.voicedMS > $1.voicedMS }
                    return members[$0.clusterIdx][0] < members[$1.clusterIdx][0]
                }
                for guest in distinctGuests.prefix(maxDistinctSingletonGuests) {
                    finalClusters.append(members[guest.clusterIdx])
                }
            } else {
                finalClusters = active.map { members[$0] }
            }
        } else {
            finalClusters = active.map { members[$0] }
        }

        // Sort deterministically: largest speaker count first, tie-break by earliest segment index.
        finalClusters.sort { a, b in
            if a.count != b.count { return a.count > b.count }
            let minA = a.map { items[$0].origIndex }.min() ?? Int.max
            let minB = b.map { items[$0].origIndex }.min() ?? Int.max
            return minA < minB
        }

        var assignments: [Int: String] = [:]
        assignments.reserveCapacity(items.count)
        for (idx, clusterMembers) in finalClusters.enumerated() {
            let gid = "g\(idx + 1)"
            for itemIdx in clusterMembers {
                assignments[items[itemIdx].origIndex] = gid
            }
        }
        return assignments
    }
}

// MARK: - Production Wire Contracts

private struct AnalyzeFileRequest: Decodable {
    struct SegmentInput: Decodable {
        let segment_id: String
        let start_ms: Int
        let end_ms: Int
    }
    let mode: String
    let model_dir: String
    let audio_path: String
    let segments: [SegmentInput]
    let cluster_threshold: Double?
}

private struct SegmentResultOutput: Encodable {
    var request_id: String? = nil
    var start_ms: Int? = nil
    var end_ms: Int? = nil
    var revision: Int? = nil
    var retryable: Bool? = nil
    let segment_id: String
    let quality: String // "speech" | "overlap" | "unresolved"
    let group: String?
    let voiced_ms: Int
    let embedding: [Float]?
}

private struct AnalyzeFileResponse: Encodable {
    let ok: Bool
    let model_generation: String
    let pass1_ms: Int
    let pass2_ms: Int
    let segments: [SegmentResultOutput]
}

private struct EmbedCutRequest: Decodable {
    let mode: String
    let model_dir: String
    let audio_path: String
    let start_ms: Int
    let end_ms: Int
    let full_decode_reference: Bool?
}

private struct EmbedCutResponse: Encodable {
    let ok: Bool
    let voiced_ms: Int
    let engine_ms: Int
    let model_generation: String
    let embedding: [Float]
}

private struct LiveSessionInit: Decodable {
    let mode: String
    let model_dir: String
    let capture_socket: String
    let host_pid: Int32
    let source_pid: Int32
    let cluster_threshold: Double?
    let authorized_start_frame: UInt64?
}

private struct LiveCommand: Decodable {
    let request_id: String?
    let revision: Int?
    let cmd: String
    let segment_id: String?
    let start_ms: Int?
    let end_ms: Int?
}

private func inspectOverlapAndSlot(smoothedMasks: [UInt16], startMS: Int, endMS: Int) -> (overlapFraction: Double, dominantSlot: Int?) {
    guard !smoothedMasks.isEmpty, endMS > startMS else { return (0, nil) }
    let lo = max(0, startMS / 100)
    let hi = min(smoothedMasks.count, max(lo + 1, (endMS + 99) / 100))
    guard lo < hi else { return (0, nil) }
    var activeFrames = 0
    var overlapFrames = 0
    var slotCounts: [Int: Int] = [:]
    for i in lo..<hi {
        let mask = smoothedMasks[i]
        let pop = mask.nonzeroBitCount
        if pop == 0 { continue }
        activeFrames += 1
        if pop >= 2 {
            overlapFrames += 1
        } else {
            let slot = mask.trailingZeroBitCount + 1
            slotCounts[slot, default: 0] += 1
        }
    }
    let overlapFrac = activeFrames > 0 ? Double(overlapFrames) / Double(activeFrames) : 0.0
    let dominant = slotCounts.max(by: { $0.value != $1.value ? $0.value < $1.value : $0.key > $1.key })?.key
    return (overlapFrac, dominant)
}

private func handleAnalyzeFile(_ data: Data) throws {
    let req = try JSONDecoder().decode(AnalyzeFileRequest.self, from: data)
    let modelDir = URL(fileURLWithPath: req.model_dir, isDirectory: true)
    let audioURL = URL(fileURLWithPath: req.audio_path)

    // Pass 1: Bounded 4s streaming decode -> exact 2:1 decimation -> O(N) cursor ProductionLSEEND.
    // Scoped inside autoreleasepool so LS-EEND CoreML model & temp dir deallocate BEFORE Pass 2 loads Community-1.
    let (smoothed, pass1MS): ([UInt16], Int) = try autoreleasepool {
        let p1Start = DispatchTime.now().uptimeNanoseconds
        let lseend = try ProductionLSEEND(modelDir: modelDir)
        var rawMasks: [UInt16] = []
        var carryOddSample: Float? = nil
        var chunk8k: [Float] = []
        chunk8k.reserveCapacity(36_000)

        try streamDecodeMono16k(audioURL, chunkSeconds: 4.0) { buf in
            guard !buf.isEmpty else { return }
            chunk8k.removeAll(keepingCapacity: true)
            var i = 0
            if let carry = carryOddSample {
                chunk8k.append(0.5 * (carry + buf[0]))
                carryOddSample = nil
                i = 1
            }
            while i + 1 < buf.count {
                chunk8k.append(0.5 * (buf[i] + buf[i + 1]))
                i += 2
            }
            if i < buf.count {
                carryOddSample = buf[i]
            }
            if !chunk8k.isEmpty {
                rawMasks.append(contentsOf: try lseend.push(chunk8k))
            }
        }
        rawMasks.append(contentsOf: try lseend.finish())
        let sm = ProductionLSEEND.medianSmooth(rawMasks)
        let elapsed = Int((DispatchTime.now().uptimeNanoseconds - p1Start) / 1_000_000)
        return (sm, elapsed)
    }

    // Pass 2: Single-handle sequential AVAudioFile reader over time-sorted segments + offline AHC clustering.
    let p2Start = DispatchTime.now().uptimeNanoseconds
    let embedder = try Community1Embedder(modelDir: modelDir)
    let reader = try SequentialAudioWindowReader(url: audioURL)

    struct PendingSeg {
        let origIndex: Int
        let input: AnalyzeFileRequest.SegmentInput
        let quality: String
        let voicedMS: Int
        let embedding: [Float]?
        let dominantSlot: Int?
    }

    let sortedIndices = req.segments.indices.sorted {
        if req.segments[$0].start_ms != req.segments[$1].start_ms {
            return req.segments[$0].start_ms < req.segments[$1].start_ms
        }
        return $0 < $1
    }

    var working = [PendingSeg?](repeating: nil, count: req.segments.count)
    var clusterInputs: [OfflineSpeakerClusterer.InputItem] = []
    clusterInputs.reserveCapacity(req.segments.count)

    for origIdx in sortedIndices {
        let seg = req.segments[origIdx]
        guard seg.end_ms > seg.start_ms, seg.start_ms >= 0 else {
            working[origIdx] = PendingSeg(origIndex: origIdx, input: seg, quality: "unresolved", voicedMS: 0, embedding: nil, dominantSlot: nil)
            continue
        }
        let (overlapFrac, dominantSlot) = inspectOverlapAndSlot(smoothedMasks: smoothed, startMS: seg.start_ms, endMS: seg.end_ms)
        if overlapFrac >= 0.35 {
            working[origIdx] = PendingSeg(origIndex: origIdx, input: seg, quality: "overlap", voicedMS: 0, embedding: nil, dominantSlot: dominantSlot)
            continue
        }
        let samples = try reader.readWindow(startMS: seg.start_ms, endMS: seg.end_ms)
        guard !samples.isEmpty else {
            working[origIdx] = PendingSeg(origIndex: origIdx, input: seg, quality: "unresolved", voicedMS: 0, embedding: nil, dominantSlot: nil)
            continue
        }
        let slice = samples[samples.startIndex..<samples.endIndex]
        let voiced = activeVoicedMS(slice)
        if voiced >= 1_500 {
            let vec = try embedder.extract(samples16k: slice)
            clusterInputs.append(OfflineSpeakerClusterer.InputItem(origIndex: origIdx, embedding: vec, voicedMS: voiced))
            working[origIdx] = PendingSeg(origIndex: origIdx, input: seg, quality: "speech", voicedMS: voiced, embedding: vec, dominantSlot: dominantSlot)
        } else {
            working[origIdx] = PendingSeg(origIndex: origIdx, input: seg, quality: "short", voicedMS: voiced, embedding: nil, dominantSlot: dominantSlot)
        }
    }

    let clusterer = OfflineSpeakerClusterer(threshold: req.cluster_threshold ?? 0.42)
    let assignedByOrigIndex = clusterer.cluster(clusterInputs)

    // Vote LS-EEND slot -> final AHC group ID so short (< 1.5s) utterances align cleanly.
    var slotToGroupVotes: [Int: [String: Int]] = [:]
    for itemOpt in working {
        guard let item = itemOpt,
              item.quality == "speech",
              let gid = assignedByOrigIndex[item.origIndex],
              let slot = item.dominantSlot else { continue }
        slotToGroupVotes[slot, default: [:]][gid, default: 0] += 1
    }
    var slotMajorityGroup: [Int: String] = [:]
    for (slot, votes) in slotToGroupVotes {
        if let top = votes.max(by: { $0.value != $1.value ? $0.value < $1.value : $0.key > $1.key })?.key {
            slotMajorityGroup[slot] = top
        }
    }

    var results: [SegmentResultOutput] = []
    results.reserveCapacity(req.segments.count)
    for itemOpt in working {
        guard let item = itemOpt else { continue }
        if item.quality == "speech", let vec = item.embedding {
            if let finalGroup = assignedByOrigIndex[item.origIndex] {
                results.append(SegmentResultOutput(
                    segment_id: item.input.segment_id,
                    quality: "speech",
                    group: finalGroup,
                    voiced_ms: item.voicedMS,
                    embedding: vec
                ))
            } else {
                // Ambiguous/mixed-speaker singleton pruned to unresolved rather than creating a noise group.
                results.append(SegmentResultOutput(
                    segment_id: item.input.segment_id,
                    quality: "unresolved",
                    group: nil,
                    voiced_ms: item.voicedMS,
                    embedding: nil
                ))
            }
        } else if item.quality == "short" {
            if let slot = item.dominantSlot, let gid = slotMajorityGroup[slot] {
                results.append(SegmentResultOutput(
                    segment_id: item.input.segment_id,
                    quality: "speech",
                    group: gid,
                    voiced_ms: item.voicedMS,
                    embedding: nil
                ))
            } else {
                results.append(SegmentResultOutput(
                    segment_id: item.input.segment_id,
                    quality: "unresolved",
                    group: nil,
                    voiced_ms: item.voicedMS,
                    embedding: nil
                ))
            }
        } else {
            results.append(SegmentResultOutput(
                segment_id: item.input.segment_id,
                quality: item.quality,
                group: nil,
                voiced_ms: item.voicedMS,
                embedding: nil
            ))
        }
    }

    let pass2MS = Int((DispatchTime.now().uptimeNanoseconds - p2Start) / 1_000_000)
    let response = AnalyzeFileResponse(
        ok: true,
        model_generation: SpeakerModelManifest.productionEmbeddingGeneration.uuidString,
        pass1_ms: pass1MS,
        pass2_ms: pass2MS,
        segments: results
    )
    let encoded = try JSONEncoder().encode(response)
    try FileHandle.standardOutput.write(contentsOf: encoded + Data([10]))
}

private func loadMonoAudioFullStreamSlice(_ url: URL, startMS: Int, endMS: Int) throws -> [Float] {
    let wantStart = Int64(startMS) * 16
    let wantEnd = Int64(endMS) * 16
    guard wantEnd > wantStart else { return [] }
    var out: [Float] = []
    out.reserveCapacity(Int(wantEnd - wantStart))
    var cursor: Int64 = 0
    try streamDecodeMono16k(url, chunkSeconds: 4.0) { buf in
        let next = cursor + Int64(buf.count)
        if next > wantStart && cursor < wantEnd {
            let lo = Int(max(0, wantStart - cursor))
            let hi = Int(min(Int64(buf.count), wantEnd - cursor))
            if hi > lo {
                out.append(contentsOf: buf[lo..<hi])
            }
        }
        cursor = next
    }
    return out
}

private func handleEmbedCut(_ data: Data) throws {
    let req = try JSONDecoder().decode(EmbedCutRequest.self, from: data)
    let duration = req.end_ms - req.start_ms
    guard req.start_ms >= 0, duration >= 2_500, duration <= 30_000 else {
        throw WorkerEngineError.invalidRequest("window_duration")
    }
    let modelDir = URL(fileURLWithPath: req.model_dir, isDirectory: true)
    let audioURL = URL(fileURLWithPath: req.audio_path)
    let embedder = try Community1Embedder(modelDir: modelDir)
    let t0 = DispatchTime.now().uptimeNanoseconds
    // Windowed decode using source-rate framePosition + 100 ms AAC preroll (<0.5s on 2-hour M4A).
    let samples16k: [Float]
    if req.full_decode_reference == true {
        samples16k = try loadMonoAudioFullStreamSlice(audioURL, startMS: req.start_ms, endMS: req.end_ms)
    } else {
        samples16k = try loadMonoAudioWindow(audioURL, startMS: req.start_ms, endMS: req.end_ms)
    }
    guard !samples16k.isEmpty else { throw WorkerEngineError.audioLoadFailed }
    let slice = samples16k[samples16k.startIndex..<samples16k.endIndex]
    let voiced = activeVoicedMS(slice)
    guard voiced >= 2_000 else { throw WorkerEngineError.invalidRequest("insufficient_speech") }
    let vec = try embedder.extract(samples16k: slice)
    let engineMS = Int((DispatchTime.now().uptimeNanoseconds - t0) / 1_000_000)
    let response = EmbedCutResponse(
        ok: true,
        voiced_ms: voiced,
        engine_ms: engineMS,
        model_generation: SpeakerModelManifest.productionEmbeddingGeneration.uuidString,
        embedding: vec
    )
    let encoded = try JSONEncoder().encode(response)
    try FileHandle.standardOutput.write(contentsOf: encoded + Data([10]))
}

/// Bounded ring buffer holding the last 45 seconds of 16 kHz mono PCM + time-aligned 10 Hz LS-EEND masks,
/// with authorized-start floor, explicit dropped-frame gap subtraction, and condition-based watermark waiting.
private final class LiveAudioState: @unchecked Sendable {
    private let cond = NSCondition()
    private let maxSamples = 45 * 16_000
    private var ring: [Float] = []
    private var ringStartFrame: UInt64 = 0
    private var authorizedStartFrame: UInt64
    private var authorizedPinned: Bool
    private var maxIngestedFrame: UInt64 = 0
    private var gapRanges: [(start: UInt64, end: UInt64)] = []
    private var rawMasks: [UInt16] = []
    private var masksStartStep: Int = 0
    private var masksFeedEndFrame: UInt64 = 0
    private var masksInitialized = false
    private let lseend: ProductionLSEEND
    private let lseendLock = NSLock()
    private var residual16k: [Float] = []
    private var stopped = false
    private var inputFlushed = false
    private var maskWorkerStarted = false
    private var maskWorkerBusy = false
    private var maskEpoch: UInt64 = 0
    private var pendingLSEENDReset = false

    init(lseend: ProductionLSEEND, authorizedStartFrame: UInt64? = nil) {
        self.lseend = lseend
        if let floor = authorizedStartFrame {
            self.authorizedStartFrame = floor
            self.authorizedPinned = true
        } else {
            self.authorizedStartFrame = 0
            self.authorizedPinned = false
        }
        self.ring.reserveCapacity(maxSamples)
    }

    func signalStop() {
        cond.lock()
        stopped = true
        cond.broadcast()
        cond.unlock()
    }

    func waitForWatermark(targetEndFrame16k: UInt64, timeoutSeconds: TimeInterval = 0.40) {
        let deadline = Date(timeIntervalSinceNow: timeoutSeconds)
        cond.lock()
        while !stopped {
            let audioReady = maxIngestedFrame >= targetEndFrame16k || inputFlushed
            let workerIdle = !maskWorkerBusy && residual16k.count < 1600
            if audioReady && workerIdle {
                break
            }
            if !cond.wait(until: deadline) {
                break
            }
        }
        cond.unlock()
    }

    /// Normal-close tail flush: pushes remaining buffered samples and 1.0 s of right-context zeros
    /// strictly into LS-EEND (never into `ring` or saved audio) so final utterances keep full masks.
    func flushTail() {
        cond.lock()
        inputFlushed = true
        let waitDeadline = Date(timeIntervalSinceNow: 1.0)
        while !stopped && maskWorkerBusy {
            if !cond.wait(until: waitDeadline) { break }
        }
        guard !stopped, masksInitialized else {
            cond.broadcast()
            cond.unlock()
            return
        }
        let tail16 = residual16k
        residual16k.removeAll(keepingCapacity: true)
        let epochSnap = maskEpoch
        let shouldReset = pendingLSEENDReset
        pendingLSEENDReset = false
        let maxAllowedSteps = Int((masksFeedEndFrame + 1599) / 1600)
        maskWorkerBusy = true
        cond.unlock()

        var flushedMasks: [UInt16] = []
        lseendLock.lock()
        if shouldReset {
            try? lseend.reset()
        }
        if !tail16.isEmpty {
            let chunk8 = decimate16kTo8k(tail16)
            if let m = try? lseend.push(chunk8) {
                flushedMasks.append(contentsOf: m)
            }
        }
        if let fin = try? lseend.finish() {
            flushedMasks.append(contentsOf: fin)
        }
        lseendLock.unlock()

        cond.lock()
        if maskEpoch == epochSnap {
            let room = max(0, maxAllowedSteps - (masksStartStep + rawMasks.count))
            if room > 0 && !flushedMasks.isEmpty {
                rawMasks.append(contentsOf: flushedMasks.prefix(room))
            }
        }
        maskWorkerBusy = false
        cond.broadcast()
        cond.unlock()
    }

    private func startMaskWorkerLocked() {
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            self?.runMaskWorkerLoop()
        }
    }

    private func runMaskWorkerLoop() {
        while true {
            cond.lock()
            while !stopped && residual16k.count < 1600 {
                cond.wait()
            }
            if stopped {
                maskWorkerBusy = false
                cond.broadcast()
                cond.unlock()
                return
            }
            // Drain aligned 100 ms steps (up to 1.0 s per batch) off the socket reader thread.
            let take = min((residual16k.count / 1600) * 1600, 16_000)
            let chunk16 = Array(residual16k.prefix(take))
            residual16k.removeFirst(take)
            let epochSnap = maskEpoch
            let shouldReset = pendingLSEENDReset
            pendingLSEENDReset = false
            maskWorkerBusy = true
            cond.unlock()

            lseendLock.lock()
            if shouldReset {
                try? lseend.reset()
            }
            let chunk8 = decimate16kTo8k(chunk16)
            let masks = try? lseend.push(chunk8)
            lseendLock.unlock()

            cond.lock()
            if maskEpoch == epochSnap, let masks {
                rawMasks.append(contentsOf: masks)
                if rawMasks.count > 216_000 {
                    let dropCount = rawMasks.count - 216_000
                    rawMasks.removeFirst(dropCount)
                    masksStartStep += dropCount
                }
            }
            maskWorkerBusy = false
            cond.broadcast()
            cond.unlock()
        }
    }

    func ingest(startFrame: UInt64, samples: [Float]) {
        guard !samples.isEmpty else { return }
        cond.lock()
        defer {
            cond.broadcast()
            cond.unlock()
        }

        // Enforce authorizedStartFrame floor: drop any pre-authorization frames (No Look-Behind G3).
        var effStart = startFrame
        var effSamples = samples
        if authorizedPinned {
            let pktEnd = startFrame + UInt64(samples.count)
            if pktEnd <= authorizedStartFrame {
                return
            }
            if startFrame < authorizedStartFrame {
                let skip = Int(authorizedStartFrame - startFrame)
                effStart = authorizedStartFrame
                effSamples = Array(samples.dropFirst(skip))
            }
        } else {
            authorizedStartFrame = startFrame
            authorizedPinned = true
        }

        // 1. Maintain exact 16 kHz ring buffer timeline & record explicit gap ranges (dropped packets != speech).
        if ring.isEmpty {
            ringStartFrame = effStart
        } else {
            let expected = ringStartFrame + UInt64(ring.count)
            if effStart > expected {
                let gap = effStart - expected
                gapRanges.append((start: expected, end: effStart))
                if gap >= UInt64(maxSamples) {
                    ring.removeAll(keepingCapacity: true)
                    ringStartFrame = effStart
                } else {
                    ring.append(contentsOf: [Float](repeating: 0, count: Int(gap)))
                }
            } else if effStart < expected {
                // Overlapping/duplicate packet: trim already-ingested prefix.
                let overlap = Int(expected - effStart)
                if overlap >= effSamples.count { return }
                effStart = expected
                effSamples = Array(effSamples.dropFirst(overlap))
            }
        }
        ring.append(contentsOf: effSamples)
        if ring.count > maxSamples {
            let trim = ring.count - maxSamples
            ring.removeFirst(trim)
            ringStartFrame += UInt64(trim)
        }
        gapRanges.removeAll { $0.end <= ringStartFrame }
        maxIngestedFrame = max(maxIngestedFrame, ringStartFrame + UInt64(ring.count))

        // 2. Maintain time-aligned 10 Hz LS-EEND masks asynchronously off the socket read loop.
        var maskStart = effStart
        var maskSamples = effSamples
        if !masksInitialized {
            masksInitialized = true
            masksStartStep = Int(maskStart / 1600)
            masksFeedEndFrame = maskStart
        } else if maskStart > masksFeedEndFrame {
            let gap = maskStart - masksFeedEndFrame
            if gap >= UInt64(maxSamples) {
                residual16k.removeAll(keepingCapacity: true)
                rawMasks.removeAll(keepingCapacity: true)
                masksStartStep = Int(maskStart / 1600)
                maskEpoch &+= 1
                pendingLSEENDReset = true
            } else {
                residual16k.append(contentsOf: [Float](repeating: 0, count: Int(gap)))
            }
        } else if maskStart < masksFeedEndFrame {
            let overlap = Int(masksFeedEndFrame - maskStart)
            if overlap >= maskSamples.count {
                maskSamples = []
            } else {
                maskStart = masksFeedEndFrame
                maskSamples = Array(maskSamples.dropFirst(overlap))
            }
        }
        if !maskSamples.isEmpty {
            residual16k.append(contentsOf: maskSamples)
            masksFeedEndFrame = max(masksFeedEndFrame, maskStart + UInt64(maskSamples.count))
            if residual16k.count > maxSamples {
                let dropSteps = (residual16k.count - maxSamples + 1599) / 1600
                let dropSamples = min(residual16k.count, dropSteps * 1600)
                residual16k.removeFirst(dropSamples)
                rawMasks.removeAll(keepingCapacity: true)
                masksStartStep = Int((masksFeedEndFrame - UInt64(residual16k.count)) / 1600)
                maskEpoch &+= 1
                pendingLSEENDReset = true
            }
        }
        if !maskWorkerStarted && residual16k.count >= 1600 {
            maskWorkerStarted = true
            startMaskWorkerLocked()
        }
    }

    func extractWindow(startMS: Int, endMS: Int) -> (samples: [Float]?, overlapFraction: Double, dominantSlot: Int?, maskEpoch: UInt64) {
        let res = extractWindowWithStatus(startMS: startMS, endMS: endMS)
        return (res.samples, res.overlapFraction, res.dominantSlot, res.maskEpoch)
    }

    func extractWindowWithStatus(startMS: Int, endMS: Int) -> (samples: [Float]?, overlapFraction: Double, dominantSlot: Int?, maskEpoch: UInt64, audioIncomplete: Bool) {
        cond.lock()
        defer { cond.unlock() }
        let currentEpoch = maskEpoch
        let wantStart = UInt64(max(0, startMS)) * 16
        let wantEnd = UInt64(max(0, endMS)) * 16
        let wantCount = wantEnd > wantStart ? (wantEnd - wantStart) : 0
        let audioIncomplete = !inputFlushed && maxIngestedFrame < wantEnd
        guard wantCount > 0 else { return (nil, 0, nil, currentEpoch, audioIncomplete) }

        let absLo = max(0, startMS / 100)
        let absHi = max(absLo + 1, (endMS + 99) / 100)
        let relLo = absLo - masksStartStep
        let relHi = absHi - masksStartStep
        let neededSteps = max(1, absHi - absLo)
        var effectiveMasks = rawMasks
        let coveredRaw = max(0, min(absHi, masksStartStep + effectiveMasks.count) - max(absLo, masksStartStep))
        if (effectiveMasks.isEmpty || Double(coveredRaw) / Double(neededSteps) < 0.80),
           masksInitialized, !pendingLSEENDReset, !maskWorkerBusy, residual16k.count < 1600 {
            let feedSteps = Int(masksFeedEndFrame / 1600)
            let buffered = feedSteps - (masksStartStep + effectiveMasks.count)
            if buffered > 0 {
                lseendLock.lock()
                let peeked = lseend.peekBufferedMasks(maxSteps: min(buffered, 12))
                lseendLock.unlock()
                effectiveMasks.append(contentsOf: peeked)
            }
        }
        let coveredSteps = max(0, min(absHi, masksStartStep + effectiveMasks.count) - max(absLo, masksStartStep))
        guard !effectiveMasks.isEmpty, Double(coveredSteps) / Double(neededSteps) >= 0.80 else {
            return (nil, 0, nil, currentEpoch, audioIncomplete)
        }
        var overlap = 0.0
        var slot: Int? = nil
        if !effectiveMasks.isEmpty && relHi > 0 && relLo < effectiveMasks.count {
            let padLo = max(0, relLo - 2)
            let padHi = min(effectiveMasks.count, relHi + 2)
            let localSmoothed = ProductionLSEEND.medianSmooth(Array(effectiveMasks[padLo..<padHi]))
            let winLo = max(0, relLo - padLo)
            let winHi = min(localSmoothed.count, relHi - padLo)
            if winHi > winLo {
                var total = 0
                var overlapCount = 0
                var slotCounts: [Int: Int] = [:]
                for idx in winLo..<winHi {
                    let mask = localSmoothed[idx]
                    if mask == 0 { continue }
                    total += 1
                    if mask.nonzeroBitCount >= 2 {
                        overlapCount += 1
                    } else {
                        slotCounts[mask.trailingZeroBitCount, default: 0] += 1
                    }
                }
                if total > 0 {
                    overlap = Double(overlapCount) / Double(total)
                    slot = slotCounts.max(by: { $0.value != $1.value ? $0.value < $1.value : $0.key > $1.key })?.key
                }
            }
        }

        let floorFrame = max(ringStartFrame, authorizedStartFrame)
        let ringEnd = ringStartFrame + UInt64(ring.count)
        let lo = max(wantStart, floorFrame)
        let hi = min(wantEnd, ringEnd)
        guard hi > lo else { return (nil, 0, nil, currentEpoch, audioIncomplete) }

        // Subtract all dropped-frame gap ranges inside [lo, hi) so dropped packets never inflate coverage (G3).
        var droppedFrames: UInt64 = 0
        for g in gapRanges {
            let gLo = max(lo, g.start)
            let gHi = min(hi, g.end)
            if gHi > gLo {
                droppedFrames += (gHi - gLo)
            }
        }
        let coveredFrames = hi - lo
        let validFrames = coveredFrames > droppedFrames ? (coveredFrames - droppedFrames) : 0
        let coverageRatio = Double(validFrames) / Double(wantCount)

        // Require >= 80% true non-gap authorized coverage AND >= 1,500 ms (24,000 samples @ 16 kHz) valid audio!
        guard coverageRatio >= 0.80 && validFrames >= 24_000 else {
            return (nil, 0, nil, currentEpoch, audioIncomplete)
        }
        let iLo = Int(lo - ringStartFrame)
        let iHi = Int(hi - ringStartFrame)
        return (Array(ring[iLo..<iHi]), overlap, slot, currentEpoch, false)
    }
}

private func readExact(fd: Int32, count: Int) -> Data? {
    var buf = [UInt8](repeating: 0, count: count)
    var got = 0
    while got < count {
        let n = buf.withUnsafeMutableBytes { raw in
            Darwin.read(fd, raw.baseAddress!.advanced(by: got), count - got)
        }
        if n <= 0 { return nil }
        got += n
    }
    return Data(buf)
}

private let liveSocketPathLock = NSLock()
private var activeLiveCaptureSocketPath: String?
private var workerSigtermSource: DispatchSourceSignal?

private func setActiveLiveCaptureSocketPath(_ path: String?) {
    liveSocketPathLock.withLock {
        activeLiveCaptureSocketPath = path
    }
}

private func cleanupLiveSocketIfPresent() {
    let path: String? = liveSocketPathLock.withLock {
        let p = activeLiveCaptureSocketPath
        activeLiveCaptureSocketPath = nil
        return p
    }
    if let path {
        unlink(path)
    }
}

private func handleLiveSession(_ firstLine: Data) throws {
    let cfg = try JSONDecoder().decode(LiveSessionInit.self, from: firstLine)
    guard getppid() == cfg.host_pid, cfg.host_pid > 1 else {
        throw WorkerEngineError.invalidRequest("parent_mismatch")
    }
    let modelDir = URL(fileURLWithPath: cfg.model_dir, isDirectory: true)
    let lseend = try ProductionLSEEND(modelDir: modelDir)
    let embedder = try Community1Embedder(modelDir: modelDir)
    let state = LiveAudioState(lseend: lseend, authorizedStartFrame: cfg.authorized_start_frame)
    let clusterer = OnlineCosineClusterer(threshold: cfg.cluster_threshold ?? 0.56)
    var slotToGroupVotes: [Int: [String: Int]] = [:]
    var activeVoteEpoch: UInt64 = 0

    let listenFD = try SpeakerLiveSocket.listen(path: cfg.capture_socket)
    setActiveLiveCaptureSocketPath(cfg.capture_socket)
    defer {
        Darwin.close(listenFD)
        setActiveLiveCaptureSocketPath(nil)
        unlink(cfg.capture_socket)
    }

    let stopLock = NSLock()
    var shouldStop = false
    func isStopped() -> Bool {
        stopLock.lock()
        let v = shouldStop
        stopLock.unlock()
        return v || getppid() != cfg.host_pid
    }
    func markStop() {
        stopLock.lock()
        shouldStop = true
        stopLock.unlock()
        state.signalStop()
    }

    // Background audio ingest thread: stays alive for reconnects from the same verified source_pid.
    DispatchQueue.global(qos: .userInitiated).async {
        var pfd = pollfd(fd: listenFD, events: Int16(POLLIN), revents: 0)
        while !isStopped() {
            let pr = poll(&pfd, 1, 250)
            if pr <= 0 { continue }
            let clientFD = Darwin.accept(listenFD, nil, nil)
            guard clientFD >= 0 else { continue }
            if !SpeakerLiveSocket.verifyPeer(fd: clientFD, expectedPID: cfg.source_pid) {
                Darwin.close(clientFD)
                continue
            }
            SpeakerLiveSocket.configureBuffers(fd: clientFD)
            while !isStopped() {
                guard let header = readExact(fd: clientFD, count: 16) else { break }
                let magic = header.withUnsafeBytes { $0.loadUnaligned(fromByteOffset: 0, as: UInt32.self).littleEndian }
                let startFrame = header.withUnsafeBytes { $0.loadUnaligned(fromByteOffset: 4, as: UInt64.self).littleEndian }
                let count = Int(header.withUnsafeBytes { $0.loadUnaligned(fromByteOffset: 12, as: UInt32.self).littleEndian })
                guard magic == SpeakerLiveSocket.magic, count > 0, count <= SpeakerLiveSocket.maxPacketSamples else { break }
                guard let payload = readExact(fd: clientFD, count: count * 4) else { break }
                let floats = payload.withUnsafeBytes { raw -> [Float] in
                    (0..<count).map { Float(bitPattern: raw.loadUnaligned(fromByteOffset: $0 * 4, as: UInt32.self).littleEndian) }
                }
                state.ingest(startFrame: startFrame, samples: floats)
            }
            Darwin.close(clientFD)
        }
    }

    // Signal readiness to DesktopHost
    FileHandle.standardOutput.write(Data("{\"type\":\"ready\"}\n".utf8))

    // Read JSONL commands from DesktopHost on stdin
    while !isStopped(), let line = readLine(strippingNewline: true) {
        if line.isEmpty { continue }
        guard let lineData = line.data(using: .utf8),
              let cmd = try? JSONDecoder().decode(LiveCommand.self, from: lineData) else { continue }
        if cmd.cmd == "stop" {
            markStop()
            break
        }
        if cmd.cmd == "flush" {
            state.flushTail()
            continue
        }
        if cmd.cmd == "classify_segment",
           let requestID = cmd.request_id, !requestID.isEmpty,
           let segID = cmd.segment_id, let sMS = cmd.start_ms, let eMS = cmd.end_ms,
           sMS >= 0, eMS > sMS, eMS <= Int.max / 16 {
            // Wait up to 400 ms for in-flight AF_UNIX audio frames up to end_ms before slicing (G3).
            if eMS > sMS {
                state.waitForWatermark(targetEndFrame16k: UInt64(eMS) * 16, timeoutSeconds: 0.40)
            }
            let (samples, overlapFrac, dominantSlot, winEpoch, audioIncomplete) = state.extractWindowWithStatus(startMS: sMS, endMS: eMS)
            if winEpoch != activeVoteEpoch {
                slotToGroupVotes.removeAll()
                activeVoteEpoch = winEpoch
            }
            var out: SegmentResultOutput
            if samples == nil {
                out = SegmentResultOutput(retryable: audioIncomplete ? true : nil, segment_id: segID, quality: "unresolved", group: nil, voiced_ms: 0, embedding: nil)
            } else if overlapFrac >= 0.35 {
                out = SegmentResultOutput(segment_id: segID, quality: "overlap", group: nil, voiced_ms: 0, embedding: nil)
            } else if let samples, !samples.isEmpty {
                let slice = samples[samples.startIndex..<samples.endIndex]
                let voiced = activeVoicedMS(slice)
                if voiced >= 1_500, let vec = try? embedder.extract(samples16k: slice) {
                    let gid = clusterer.assign(vec)
                    if let slot = dominantSlot {
                        slotToGroupVotes[slot, default: [:]][gid, default: 0] += 1
                    }
                    out = SegmentResultOutput(segment_id: segID, quality: "speech", group: gid, voiced_ms: voiced, embedding: vec)
                } else if let slot = dominantSlot,
                          let gid = slotToGroupVotes[slot]?.max(by: { $0.value != $1.value ? $0.value < $1.value : $0.key > $1.key })?.key {
                    out = SegmentResultOutput(segment_id: segID, quality: "speech", group: gid, voiced_ms: voiced, embedding: nil)
                } else {
                    out = SegmentResultOutput(segment_id: segID, quality: "unresolved", group: nil, voiced_ms: voiced, embedding: nil)
                }
            } else {
                out = SegmentResultOutput(segment_id: segID, quality: "unresolved", group: nil, voiced_ms: 0, embedding: nil)
            }
            out.request_id = requestID
            out.start_ms = sMS
            out.end_ms = eMS
            out.revision = cmd.revision
            struct Envelope: Encodable {
                let type: String
                let result: SegmentResultOutput
            }
            if let encoded = try? JSONEncoder().encode(Envelope(type: "segment_result", result: out)) {
                FileHandle.standardOutput.write(encoded + Data([10]))
            }
        }
    }
    markStop()
}

func runProductionSpeakerWorker() -> Never {
    signal(SIGPIPE, SIG_IGN)
    signal(SIGTERM, SIG_IGN)
    let termSource = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .global(qos: .userInitiated))
    termSource.setEventHandler {
        cleanupLiveSocketIfPresent()
        SpeakerPinnedCoreML.cleanupAllIsolatedScratchDirectories()
        Darwin._exit(0)
    }
    workerSigtermSource = termSource
    termSource.resume()
    do {
        if CommandLine.arguments.contains("--live-session") {
            guard let first = readLine(strippingNewline: true),
                  let data = first.data(using: .utf8) else {
                throw WorkerEngineError.invalidRequest("missing_init")
            }
            try handleLiveSession(data)
            SpeakerPinnedCoreML.cleanupAllIsolatedScratchDirectories()
            exit(0)
        }
        let raw = FileHandle.standardInput.readDataToEndOfFile()
        guard !raw.isEmpty,
              let meta = try JSONSerialization.jsonObject(with: raw) as? [String: Any],
              let mode = meta["mode"] as? String else {
            throw WorkerEngineError.invalidRequest("missing_mode")
        }
        switch mode {
        case "analyze_file":
            try handleAnalyzeFile(raw)
        case "embed_cut":
            try handleEmbedCut(raw)
        default:
            throw WorkerEngineError.invalidRequest("unknown_mode")
        }
        SpeakerPinnedCoreML.cleanupAllIsolatedScratchDirectories()
        exit(0)
    } catch {
        let code: String
        switch error {
        case WorkerEngineError.invalidRequest(let r): code = r
        case WorkerEngineError.audioLoadFailed: code = "audio_load_failed"
        case WorkerEngineError.modelUnavailable, SpeakerPinnedCoreML.Rejection.unavailable: code = "model_unavailable"
        case SpeakerPinnedCoreML.Rejection.unapproved: code = "model_unapproved"
        default: code = "worker_error"
        }
        let payload = "{\"ok\":false,\"error\":\"\(code)\"}\n"
        FileHandle.standardOutput.write(Data(payload.utf8))
        cleanupLiveSocketIfPresent()
        SpeakerPinnedCoreML.cleanupAllIsolatedScratchDirectories()
        exit(69)
    }
}
