import Accelerate
import AudioCore
import AVFoundation
import CoreML
import Darwin
import Foundation

// Production on-device speaker diarization (LS-EEND) + voiceprint embedding (Community-1).
// Runs strictly in the isolated SpeakerWorker helper process. No audio or embeddings are logged.

private enum WorkerEngineError: Error {
    case invalidRequest(String)
    case audioLoadFailed
    case modelUnavailable
}

private func loadMonoAudio(_ url: URL, targetRate: Double) throws -> [Float] {
    let file = try AVAudioFile(forReading: url)
    let srcFmt = file.processingFormat
    let totalFrames = file.length
    guard totalFrames > 0 else { return [] }
    guard let dstFmt = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: targetRate, channels: 1, interleaved: false),
          let converter = AVAudioConverter(from: srcFmt, to: dstFmt) else {
        throw WorkerEngineError.audioLoadFailed
    }
    let chunkSize: AVAudioFrameCount = 65_536
    var output: [Float] = []
    output.reserveCapacity(Int(Double(totalFrames) * targetRate / srcFmt.sampleRate) + 1024)
    while true {
        guard let dstBuf = AVAudioPCMBuffer(pcmFormat: dstFmt, frameCapacity: chunkSize) else {
            throw WorkerEngineError.audioLoadFailed
        }
        var readFailed = false
        var err: NSError?
        let convStatus = converter.convert(to: dstBuf, error: &err) { _, status in
            if file.framePosition >= totalFrames {
                status.pointee = .endOfStream
                return nil
            }
            let left = totalFrames - file.framePosition
            let toRead = AVAudioFrameCount(min(Int64(chunkSize), left))
            guard let srcBuf = AVAudioPCMBuffer(pcmFormat: srcFmt, frameCapacity: toRead) else {
                readFailed = true
                status.pointee = .endOfStream
                return nil
            }
            do {
                try file.read(into: srcBuf, frameCount: toRead)
            } catch {
                readFailed = true
                status.pointee = .endOfStream
                return nil
            }
            if srcBuf.frameLength == 0 {
                status.pointee = .endOfStream
                return nil
            }
            status.pointee = .haveData
            return srcBuf
        }
        if readFailed || err != nil || convStatus == .error {
            throw WorkerEngineError.audioLoadFailed
        }
        if dstBuf.frameLength > 0, let ptr = dstBuf.floatChannelData?[0] {
            output.append(contentsOf: UnsafeBufferPointer(start: ptr, count: Int(dstBuf.frameLength)))
        }
        if convStatus == .endOfStream || (dstBuf.frameLength == 0 && file.framePosition >= totalFrames) {
            break
        }
    }
    return output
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
            self.fbank = f.model
            self.cleanupFBank = f.cleanup
            self.emb = e.model
            self.cleanupEmb = e.cleanup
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
        guard let cAudio = fbank.modelDescription.inputDescriptionsByName["audio"]?.multiArrayConstraint,
              let cSel = emb.modelDescription.inputDescriptionsByName["fbank_features"]?.multiArrayConstraint,
              let cW = emb.modelDescription.inputDescriptionsByName["weights"]?.multiArrayConstraint else {
            throw WorkerEngineError.modelUnavailable
        }
        // Cap to 10s (160,000 samples) centered on utterance; tile shorter clean segments per FluidAudio Community-1 recipe.
        let maxSamples = cAudio.shape.map(\.intValue).reduce(1, *)
        let slice: ArraySlice<Float>
        if samples16k.count > maxSamples {
            let excess = samples16k.count - maxSamples
            let lo = samples16k.startIndex + excess / 2
            slice = samples16k[lo..<(lo + maxSamples)]
        } else {
            slice = samples16k
        }
        let audio = try MLMultiArray(shape: cAudio.shape, dataType: cAudio.dataType)
        let outPtr = audio.dataPointer.bindMemory(to: Float.self, capacity: audio.count)
        let base = slice.startIndex
        let len = slice.count
        for i in 0..<audio.count {
            outPtr[i] = slice[base + (i % len)]
        }
        let fProvider = try MLDictionaryFeatureProvider(dictionary: ["audio": MLFeatureValue(multiArray: audio)])
        guard let fOut = try fbank.prediction(from: fProvider).featureValue(for: "fbank_features")?.multiArrayValue else {
            throw WorkerEngineError.modelUnavailable
        }
        let selected = try MLMultiArray(shape: cSel.shape, dataType: cSel.dataType)
        if fOut.shape == [1, 1, 80, 998] || fOut.shape == [1, 80, 998] {
            for i in 0..<selected.count { selected[i] = fOut[i] }
        } else if fOut.shape == [1, 998, 80] || fOut.shape == [1, 1, 998, 80] {
            for t in 0..<998 { for k in 0..<80 { selected[k * 998 + t] = fOut[t * 80 + k] } }
        } else {
            throw WorkerEngineError.modelUnavailable
        }
        let weights = try MLMultiArray(shape: cW.shape, dataType: cW.dataType)
        for i in 0..<weights.count { weights[i] = 1 }
        let eProvider = try MLDictionaryFeatureProvider(dictionary: [
            "fbank_features": MLFeatureValue(multiArray: selected),
            "weights": MLFeatureValue(multiArray: weights),
        ])
        guard let eOut = try emb.prediction(from: eProvider).featureValue(for: "embedding")?.multiArrayValue,
              eOut.count == 256 else {
            throw WorkerEngineError.modelUnavailable
        }
        let raw = (0..<256).map { eOut[$0].floatValue }
        guard let norm = normalizeVector(raw) else { throw WorkerEngineError.modelUnavailable }
        return norm
    }
}

private final class ProductionLSEEND {
    private let model: MLModel
    private let cleanup: () -> Void
    private let fft: FFTSetup
    private var input: [String: MLMultiArray] = [:]
    private let stateNames = ["enc_ret_kv", "enc_ret_scale", "enc_conv_cache", "dec_ret_kv", "dec_ret_scale", "top_buffer"]
    private var pcm = [Float](repeating: 0, count: 100)
    private var mels = Array(repeating: [Float](repeating: 0, count: 23), count: 7)
    private var mean = [Float](repeating: 0, count: 23)
    private var processedMels = 0
    private var modelSteps = 0
    private let window = (0..<200).map { 0.5 - 0.5 * cos(2 * Float.pi * Float($0) / 200) }
    private let filter: [[Float]]

    init(modelDir: URL) throws {
        let loaded = try SpeakerPinnedCoreML.loadIsolated(
            modelDir.appendingPathComponent("ls_eend_dih3_step.mlmodelc", isDirectory: true),
            files: SpeakerModelManifest.lseendFiles
        )
        self.model = loaded.model
        self.cleanup = loaded.cleanup
        func hz(_ mel: Double) -> Double { mel < 15 ? mel * (200 / 3) : 1000 * exp(log(6.4) / 27 * (mel - 15)) }
        let maxMel = 15 + log(4) / (log(6.4) / 27)
        let nodes = (0..<25).map { hz(maxMel * Double($0) / 24) }
        self.filter = (0..<23).map { i in
            (0...512).map { bin in
                let f = Double(bin) * 8000 / 1024
                let a = (f - nodes[i]) / (nodes[i + 1] - nodes[i])
                let b = (nodes[i + 2] - f) / (nodes[i + 2] - nodes[i + 1])
                return Float(max(0, min(a, b)) * 2 / (nodes[i + 2] - nodes[i]))
            }
        }
        guard let fft = vDSP_create_fftsetup(10, FFTRadix(kFFTRadix2)) else {
            loaded.cleanup()
            throw WorkerEngineError.modelUnavailable
        }
        self.fft = fft
        try reset()
    }

    deinit {
        vDSP_destroy_fftsetup(fft)
        cleanup()
    }

    func reset() throws {
        pcm = [Float](repeating: 0, count: 100)
        mels = Array(repeating: [Float](repeating: 0, count: 23), count: 7)
        mean = [Float](repeating: 0, count: 23)
        processedMels = 0
        modelSteps = 0
        var next: [String: MLMultiArray] = [:]
        for (name, desc) in model.modelDescription.inputDescriptionsByName {
            guard let c = desc.multiArrayConstraint else { throw WorkerEngineError.modelUnavailable }
            let arr = try MLMultiArray(shape: c.shape, dataType: c.dataType)
            for i in 0..<arr.count { arr[i] = 0 }
            next[name] = arr
        }
        input = next
    }

    private func melFrame() -> [Float] {
        var real = [Float](repeating: 0, count: 1024)
        var imag = real
        for i in window.indices { real[i + 412] = pcm[i] * window[i] }
        real.withUnsafeMutableBufferPointer { r in
            imag.withUnsafeMutableBufferPointer { im in
                var split = DSPSplitComplex(realp: r.baseAddress!, imagp: im.baseAddress!)
                vDSP_fft_zip(fft, &split, 1, 10, FFTDirection(FFT_FORWARD))
            }
        }
        let powers = (0...512).map { real[$0] * real[$0] + imag[$0] * imag[$0] }
        return filter.map { band in
            var e: Float = 0
            vDSP_dotpr(powers, 1, band, 1, &e, 513)
            return log10(max(e, 1e-10))
        }
    }

    /// Push 8 kHz mono samples (arbitrary length) and return 10 Hz slot bitmasks (bit k = speaker slot k+1).
    func push(_ samples8k: [Float]) throws -> [UInt16] {
        pcm.append(contentsOf: samples8k)
        while pcm.count >= 200 {
            let row = melFrame()
            processedMels += 1
            for i in 0..<23 { mean[i] += (row[i] - mean[i]) / Float(processedMels) }
            mels.append(zip(row, mean).map(-))
            pcm.removeFirst(80)
        }
        return try stepAvailable()
    }

    func finish() throws -> [UInt16] {
        pcm.append(contentsOf: [Float](repeating: 0, count: 8000))
        while pcm.count >= 200 {
            let row = melFrame()
            processedMels += 1
            for i in 0..<23 { mean[i] += (row[i] - mean[i]) / Float(processedMels) }
            mels.append(zip(row, mean).map(-))
            pcm.removeFirst(80)
        }
        return try stepAvailable()
    }

    private func stepAvailable() throws -> [UInt16] {
        var masks: [UInt16] = []
        while mels.count >= 15 {
            guard let flat = input["frame"], let ingest = input["ingest"], let decode = input["decode"] else {
                throw WorkerEngineError.modelUnavailable
            }
            for (i, v) in mels.prefix(15).joined().enumerated() { flat[i] = NSNumber(value: v) }
            ingest[0] = 1
            decode[0] = modelSteps >= 9 ? 1 : 0
            let provider = try MLDictionaryFeatureProvider(dictionary: input.mapValues { MLFeatureValue(multiArray: $0) })
            let pred = try model.prediction(from: provider)
            for name in stateNames {
                guard let st = pred.featureValue(for: name + "_out")?.multiArrayValue else {
                    throw WorkerEngineError.modelUnavailable
                }
                input[name] = st
            }
            if modelSteps >= 9 {
                guard let logits = pred.featureValue(for: "full_logits")?.multiArrayValue, logits.count >= 12 else {
                    throw WorkerEngineError.modelUnavailable
                }
                var mask: UInt16 = 0
                for slot in 1...10 where logits[slot].doubleValue > 0.0 {
                    mask |= (1 << UInt16(slot - 1))
                }
                masks.append(mask)
            }
            mels.removeFirst(10)
            modelSteps += 1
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

    init(threshold: Double = 0.68) {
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
    let segment_id: String
    let quality: String // "speech" | "overlap" | "unresolved"
    let group: String?
    let voiced_ms: Int
    let embedding: [Float]?
}

private struct AnalyzeFileResponse: Encodable {
    let ok: Bool
    let model_generation: String
    let segments: [SegmentResultOutput]
}

private struct EmbedCutRequest: Decodable {
    let mode: String
    let model_dir: String
    let audio_path: String
    let start_ms: Int
    let end_ms: Int
}

private struct EmbedCutResponse: Encodable {
    let ok: Bool
    let voiced_ms: Int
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
}

private struct LiveCommand: Decodable {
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
    let dominant = slotCounts.max(by: { $0.value < $1.value })?.key
    return (overlapFrac, dominant)
}

private func handleAnalyzeFile(_ data: Data) throws {
    let req = try JSONDecoder().decode(AnalyzeFileRequest.self, from: data)
    let modelDir = URL(fileURLWithPath: req.model_dir, isDirectory: true)
    let audioURL = URL(fileURLWithPath: req.audio_path)
    let samples16k = try loadMonoAudio(audioURL, targetRate: 16_000)
    let samples8k = decimate16kTo8k(samples16k)

    let lseend = try ProductionLSEEND(modelDir: modelDir)
    let rawMasks = try lseend.push(samples8k) + lseend.finish()
    let smoothed = ProductionLSEEND.medianSmooth(rawMasks)
    let embedder = try Community1Embedder(modelDir: modelDir)
    let clusterer = OnlineCosineClusterer(threshold: req.cluster_threshold ?? 0.68)

    struct PendingSeg {
        let input: AnalyzeFileRequest.SegmentInput
        let quality: String
        let voicedMS: Int
        let embedding: [Float]?
        let dominantSlot: Int?
        var assignedGroup: String?
    }

    var working: [PendingSeg] = []
    var slotToGroupVotes: [Int: [String: Int]] = [:]

    for seg in req.segments {
        let sFrame = max(0, min(samples16k.count, seg.start_ms * 16))
        let eFrame = max(sFrame, min(samples16k.count, seg.end_ms * 16))
        guard eFrame > sFrame else {
            working.append(PendingSeg(input: seg, quality: "unresolved", voicedMS: 0, embedding: nil, dominantSlot: nil, assignedGroup: nil))
            continue
        }
        let slice = samples16k[sFrame..<eFrame]
        let voiced = activeVoicedMS(slice)
        let (overlapFrac, dominantSlot) = inspectOverlapAndSlot(smoothedMasks: smoothed, startMS: seg.start_ms, endMS: seg.end_ms)
        if overlapFrac >= 0.35 {
            working.append(PendingSeg(input: seg, quality: "overlap", voicedMS: voiced, embedding: nil, dominantSlot: dominantSlot, assignedGroup: nil))
            continue
        }
        if voiced >= 1_500 {
            let vec = try embedder.extract(samples16k: slice)
            let gid = clusterer.assign(vec)
            if let slot = dominantSlot {
                slotToGroupVotes[slot, default: [:]][gid, default: 0] += 1
            }
            working.append(PendingSeg(input: seg, quality: "speech", voicedMS: voiced, embedding: vec, dominantSlot: dominantSlot, assignedGroup: gid))
        } else {
            working.append(PendingSeg(input: seg, quality: "short", voicedMS: voiced, embedding: nil, dominantSlot: dominantSlot, assignedGroup: nil))
        }
    }

    // Second pass: re-align clustered embeddings against final centroids & map short segments via dominant LS-EEND slot.
    var slotMajorityGroup: [Int: String] = [:]
    for (slot, votes) in slotToGroupVotes {
        if let top = votes.max(by: { $0.value < $1.value })?.key {
            slotMajorityGroup[slot] = top
        }
    }

    var results: [SegmentResultOutput] = []
    for item in working {
        if item.quality == "speech", let vec = item.embedding {
            let finalGroup = clusterer.bestExistingGroup(vec) ?? item.assignedGroup
            results.append(SegmentResultOutput(
                segment_id: item.input.segment_id,
                quality: "speech",
                group: finalGroup,
                voiced_ms: item.voicedMS,
                embedding: vec
            ))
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

    let response = AnalyzeFileResponse(
        ok: true,
        model_generation: SpeakerModelManifest.productionEmbeddingGeneration.uuidString,
        segments: results
    )
    let encoded = try JSONEncoder().encode(response)
    FileHandle.standardOutput.write(encoded + Data([10]))
}

private func handleEmbedCut(_ data: Data) throws {
    let req = try JSONDecoder().decode(EmbedCutRequest.self, from: data)
    let duration = req.end_ms - req.start_ms
    guard req.start_ms >= 0, duration >= 2_500, duration <= 30_000 else {
        throw WorkerEngineError.invalidRequest("window_duration")
    }
    let modelDir = URL(fileURLWithPath: req.model_dir, isDirectory: true)
    let audioURL = URL(fileURLWithPath: req.audio_path)
    let samples16k = try loadMonoAudio(audioURL, targetRate: 16_000)
    let sFrame = max(0, min(samples16k.count, req.start_ms * 16))
    let eFrame = max(sFrame, min(samples16k.count, req.end_ms * 16))
    guard eFrame > sFrame else { throw WorkerEngineError.audioLoadFailed }
    let slice = samples16k[sFrame..<eFrame]
    let voiced = activeVoicedMS(slice)
    guard voiced >= 2_000 else { throw WorkerEngineError.invalidRequest("insufficient_speech") }
    let embedder = try Community1Embedder(modelDir: modelDir)
    let vec = try embedder.extract(samples16k: slice)
    let response = EmbedCutResponse(
        ok: true,
        voiced_ms: voiced,
        model_generation: SpeakerModelManifest.productionEmbeddingGeneration.uuidString,
        embedding: vec
    )
    let encoded = try JSONEncoder().encode(response)
    FileHandle.standardOutput.write(encoded + Data([10]))
}

/// Bounded ring buffer holding the last 45 seconds of 16 kHz mono PCM + time-aligned 10 Hz LS-EEND masks.
private final class LiveAudioState: @unchecked Sendable {
    private let lock = NSLock()
    private let maxSamples = 45 * 16_000
    private let maxMaskGapFrames: UInt64 = 5 * 16_000 // >5s silence resets LS-EEND cleanly
    private var ring: [Float] = []
    private var ringStartFrame: UInt64 = 0
    private var rawMasks: [UInt16] = []
    private var masksStartStep: Int = 0
    private var masksFeedEndFrame: UInt64 = 0
    private var masksInitialized = false
    private let lseend: ProductionLSEEND
    private var residual16k: [Float] = []

    init(lseend: ProductionLSEEND) {
        self.lseend = lseend
        self.ring.reserveCapacity(maxSamples)
    }

    func ingest(startFrame: UInt64, samples: [Float]) {
        guard !samples.isEmpty else { return }
        lock.lock()
        defer { lock.unlock() }
        // 1. Maintain exact 16 kHz ring buffer timeline (never splice silence into speech after >45s gap).
        if ring.isEmpty {
            ringStartFrame = startFrame
        } else {
            let expected = ringStartFrame + UInt64(ring.count)
            if startFrame > expected {
                let gap = startFrame - expected
                if gap >= UInt64(maxSamples) {
                    ring.removeAll(keepingCapacity: true)
                    ringStartFrame = startFrame
                } else {
                    ring.append(contentsOf: [Float](repeating: 0, count: Int(gap)))
                }
            }
        }
        ring.append(contentsOf: samples)
        if ring.count > maxSamples {
            let trim = ring.count - maxSamples
            ring.removeFirst(trim)
            ringStartFrame += UInt64(trim)
        }

        // 2. Maintain time-aligned 10 Hz LS-EEND masks (1600 samples at 16 kHz = 100 ms = 1 step).
        if !masksInitialized {
            masksInitialized = true
            masksStartStep = Int(startFrame / 1600)
            masksFeedEndFrame = startFrame
        } else if startFrame > masksFeedEndFrame {
            let gap = startFrame - masksFeedEndFrame
            if gap >= maxMaskGapFrames {
                _ = try? lseend.reset()
                residual16k.removeAll(keepingCapacity: true)
                rawMasks.removeAll(keepingCapacity: true)
                masksStartStep = Int(startFrame / 1600)
            } else {
                residual16k.append(contentsOf: [Float](repeating: 0, count: Int(gap)))
            }
        }
        residual16k.append(contentsOf: samples)
        masksFeedEndFrame = max(masksFeedEndFrame, startFrame + UInt64(samples.count))
        let even = (residual16k.count / 2) * 2
        if even >= 1600 {
            let chunk16 = Array(residual16k.prefix(even))
            residual16k.removeFirst(even)
            let chunk8 = decimate16kTo8k(chunk16)
            if let masks = try? lseend.push(chunk8) {
                rawMasks.append(contentsOf: masks)
                if rawMasks.count > 216_000 {
                    let dropCount = rawMasks.count - 216_000
                    rawMasks.removeFirst(dropCount)
                    masksStartStep += dropCount
                }
            }
        }
    }

    func extractWindow(startMS: Int, endMS: Int) -> (samples: [Float]?, overlapFraction: Double, dominantSlot: Int?) {
        lock.lock()
        // Slice only local window + 2-frame median halo (O(window) instead of O(N) inside lock).
        let absLo = max(0, startMS / 100)
        let absHi = max(absLo + 1, (endMS + 99) / 100)
        let relLo = absLo - masksStartStep
        let relHi = absHi - masksStartStep
        var overlap = 0.0
        var slot: Int? = nil
        if !rawMasks.isEmpty && relHi > 0 && relLo < rawMasks.count {
            let padLo = max(0, relLo - 2)
            let padHi = min(rawMasks.count, relHi + 2)
            let localSmoothed = ProductionLSEEND.medianSmooth(Array(rawMasks[padLo..<padHi]))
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
                    slot = slotCounts.max(by: { $0.value < $1.value })?.key
                }
            }
        }
        let wantStart = UInt64(max(0, startMS)) * 16
        let wantEnd = UInt64(max(startMS, endMS)) * 16
        let ringEnd = ringStartFrame + UInt64(ring.count)
        let lo = max(wantStart, ringStartFrame)
        let hi = min(wantEnd, ringEnd)
        let extracted: [Float]?
        if hi > lo && (hi - lo) >= 16_000 {
            let iLo = Int(lo - ringStartFrame)
            let iHi = Int(hi - ringStartFrame)
            extracted = Array(ring[iLo..<iHi])
        } else {
            extracted = nil
        }
        lock.unlock()
        return (extracted, overlap, slot)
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

private func handleLiveSession(_ firstLine: Data) throws {
    let cfg = try JSONDecoder().decode(LiveSessionInit.self, from: firstLine)
    guard getppid() == cfg.host_pid, cfg.host_pid > 1 else {
        throw WorkerEngineError.invalidRequest("parent_mismatch")
    }
    let modelDir = URL(fileURLWithPath: cfg.model_dir, isDirectory: true)
    let lseend = try ProductionLSEEND(modelDir: modelDir)
    let embedder = try Community1Embedder(modelDir: modelDir)
    let state = LiveAudioState(lseend: lseend)
    let clusterer = OnlineCosineClusterer(threshold: cfg.cluster_threshold ?? 0.68)
    var slotToGroupVotes: [Int: [String: Int]] = [:]

    let listenFD = try SpeakerLiveSocket.listen(path: cfg.capture_socket)
    defer {
        Darwin.close(listenFD)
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
    }

    // Background audio ingest thread
    DispatchQueue.global(qos: .utility).async {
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
            break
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
        if cmd.cmd == "classify_segment",
           let segID = cmd.segment_id, let sMS = cmd.start_ms, let eMS = cmd.end_ms {
            let (samples, overlapFrac, dominantSlot) = state.extractWindow(startMS: sMS, endMS: eMS)
            var out: SegmentResultOutput
            if overlapFrac >= 0.35 {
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
                          let gid = slotToGroupVotes[slot]?.max(by: { $0.value < $1.value })?.key {
                    out = SegmentResultOutput(segment_id: segID, quality: "speech", group: gid, voiced_ms: voiced, embedding: nil)
                } else {
                    out = SegmentResultOutput(segment_id: segID, quality: "unresolved", group: nil, voiced_ms: voiced, embedding: nil)
                }
            } else {
                out = SegmentResultOutput(segment_id: segID, quality: "unresolved", group: nil, voiced_ms: 0, embedding: nil)
            }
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
    do {
        if CommandLine.arguments.contains("--live-session") {
            guard let first = readLine(strippingNewline: true),
                  let data = first.data(using: .utf8) else {
                throw WorkerEngineError.invalidRequest("missing_init")
            }
            try handleLiveSession(data)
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
        exit(69)
    }
}
