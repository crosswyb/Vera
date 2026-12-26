#if VERA_SPEAKER_WORKER_LAB
import Accelerate
import AudioCore
import CoreML
import Darwin
import Foundation

enum SpeakerLabError: Error { case invalid, unavailable, notPinned }

/// Specific, allowlisted offline CoreML conversion. Exact contents are
/// checked before CoreML can inspect any graph, and no download is offered.
enum ApprovedDihardProbe {
    static let modelID = "LS-EEND-DIHARD-III-28ce1b1f"
    private static let allowed: [String:(Int64,String)] = [
        "analytics/coremldata.bin":(243,"86d79d7e9f2bc30200422f9ec4e3e10d341c7cc4683a7a9a57adb1c887154326"),
        "coremldata.bin":(742,"82d59494af55a0183c02bb3e2cd6e16c43c7521a45f26cabf86ce65ef7ce7079"),
        "metadata.json":(6509,"a937f02ffcf0b89fa5d20e209fa98906e08061846dd5419a60d215a641d054d2"),
        "model.mil":(178782,"6c6cd3a0d920100c221284ef78244410e17a07091bc3eb7d22e1f9b2bfed24a3"),
        "weights/weight.bin":(44395136,"565eb30c4d7f5f9fa55451b4fe06ac1e11d64afd9331f833cb56e8cb1edd7519"),
    ]

    static func load(_ url: URL) throws -> MLModel {
        do { return try SpeakerPinnedModelLab.load(url,files:allowed) }
        catch SpeakerPinnedModelLab.Rejection.unapproved { throw SpeakerLabError.notPinned }
        catch { throw SpeakerLabError.unavailable }
    }
}

/// Laboratory candidate, not reference-feature parity. Inputs are precisely
/// 800-sample windows at 8 kHz; the helper owns conversion from original PCM
/// once that route is verified, not this process. See the source-model card.
final class LSEENDLabStream {
    private let model: MLModel
    private let fft: FFTSetup
    private var input: [String:MLMultiArray] = [:]
    private let stateNames = ["enc_ret_kv","enc_ret_scale","enc_conv_cache","dec_ret_kv","dec_ret_scale","top_buffer"]
    private var pcm: [Float] = []
    private var pcmHead = 0
    private var mels: [Float] = [Float](repeating: 0, count: 7 * 23)
    private var melHeadFrames = 0
    private var mean = [Float](repeating:0,count:23)
    private var processedMels = 0
    private var modelSteps = 0
    private var start: UInt64?
    private var nextFrame: UInt64?
    private let window = (0..<200).map { 0.5 - 0.5 * cos(2 * Float.pi * Float($0) / 200) }
    private let flatFilter: [Float]
    private var fftReal = [Float](repeating: 0, count: 1024)
    private var fftImag = [Float](repeating: 0, count: 1024)
    private var fftPowers = [Float](repeating: 0, count: 513)
    private var bandEnergies = [Float](repeating: 0, count: 23)

    init(model: MLModel) throws {
        self.model = model
        // Librosa/Slaney mel triangles, area normalization; independent
        // reference parity and absolute clock alignment remain required.
        func hz(_ mel:Double) -> Double {
            mel < 15 ? mel * (200/3) : 1000 * exp(log(6.4)/27 * (mel-15))
        }
        let maxMel = 15 + log(4) / (log(6.4)/27)
        let nodes = (0..<25).map { hz(maxMel * Double($0)/24) }
        var flat = [Float](repeating: 0, count: 23 * 513)
        for i in 0..<23 {
            let rowBase = i * 513
            for bin in 0...512 {
                let f = Double(bin) * 8000 / 1024
                let a = (f-nodes[i])/(nodes[i+1]-nodes[i])
                let b = (nodes[i+2]-f)/(nodes[i+2]-nodes[i+1])
                flat[rowBase + bin] = Float(max(0,min(a,b))*2/(nodes[i+2]-nodes[i]))
            }
        }
        self.flatFilter = flat
        guard let fft = vDSP_create_fftsetup(10,FFTRadix(kFFTRadix2)) else { throw SpeakerLabError.unavailable }
        self.fft = fft
        try reset()
    }

    deinit { vDSP_destroy_fftsetup(fft) }

    private func reset() throws {
        pcm = Array(repeating:0,count:100)
        pcmHead = 0
        mels = Array(repeating:0,count:7*23)
        melHeadFrames = 0
        mean = Array(repeating:0,count:23)
        processedMels = 0
        modelSteps = 0
        var next: [String:MLMultiArray] = [:]
        let description = model.modelDescription.inputDescriptionsByName
        let names = Set(stateNames + ["frame","ingest","decode"])
        guard Set(description.keys) == names else { throw SpeakerLabError.invalid }
        for name in names {
            guard let config = description[name]?.multiArrayConstraint else { throw SpeakerLabError.invalid }
            let array = try MLMultiArray(shape:config.shape,dataType:config.dataType)
            MultiArrayFastIO.zero(array)
            next[name] = array
        }
        input = next
    }

    /// Independent consent starts and audio discontinuities reset the complete
    /// feature and recurrence state. No inference bridges a missing interval.
    func push(_ samples:[Float], frames:Range<UInt64>) throws -> [(Range<UInt64>,[Int])] {
        guard samples.count == 800, frames.count == 800, samples.allSatisfy({ $0.isFinite && abs($0) <= 1 }) else {
            throw SpeakerLabError.invalid
        }
        if nextFrame != frames.lowerBound {
            try reset()
            start = frames.lowerBound
        }
        nextFrame = frames.upperBound
        pcm.append(contentsOf:samples)
        while pcm.count - pcmHead >= 200 {
            computeNextMelFrame()
            pcmHead += 80
        }
        if pcmHead >= 16_384 {
            pcm.removeFirst(pcmHead)
            pcmHead = 0
        }
        return try predict(cappedAt:frames.upperBound)
    }

    /// Flush only normal sealed input. Zeros supply model lookahead; never
    /// extend the authorized sample clock or manufacture a new source range.
    func finish(authorizedEnd: UInt64) throws -> [(Range<UInt64>,[Int])] {
        guard let nextFrame, nextFrame == authorizedEnd, start != nil else { throw SpeakerLabError.invalid }
        // Nine output steps of model lookahead, plus seven mel frames and the
        // 200-sample STFT window. This does not modify capture or recording.
        pcm.append(contentsOf:repeatElement(Float(0), count:8_000))
        while pcm.count - pcmHead >= 200 {
            computeNextMelFrame()
            pcmHead += 80
        }
        if pcmHead >= 16_384 {
            pcm.removeFirst(pcmHead)
            pcmHead = 0
        }
        return try predict(cappedAt:authorizedEnd)
    }

    private func predict(cappedAt authorizedEnd: UInt64) throws -> [(Range<UInt64>,[Int])] {
        var result: [(Range<UInt64>,[Int])] = []
        guard let flat = input["frame"], flat.count == 345,
              let ingest = input["ingest"], let decode = input["decode"] else { throw SpeakerLabError.invalid }
        let flatIsFloat32Contig = (flat.dataType == .float32 && MultiArrayFastIO.isContiguous(flat))
        let flatPtr = flatIsFloat32Contig ? flat.dataPointer.assumingMemoryBound(to: Float.self) : nil

        while (mels.count / 23) - melHeadFrames >= 15 {
            if modelSteps >= 9, let start, start + UInt64(modelSteps-9)*800 >= authorizedEnd { break }
            let baseOffset = melHeadFrames * 23
            if let flatPtr {
                _ = mels.withUnsafeBufferPointer { buf in
                    memcpy(flatPtr, buf.baseAddress!.advanced(by: baseOffset), 345 * MemoryLayout<Float>.size)
                }
            } else {
                for index in 0..<345 {
                    flat[index] = NSNumber(value: mels[baseOffset + index])
                }
            }
            MultiArrayFastIO.writeScalar(ingest, value: 1.0)
            MultiArrayFastIO.writeScalar(decode, value: modelSteps >= 9 ? 1.0 : 0.0)
            let provider = try MLDictionaryFeatureProvider(dictionary:input.mapValues { MLFeatureValue(multiArray:$0) })
            let prediction = try model.prediction(from:provider)
            for name in stateNames {
                guard let state = prediction.featureValue(for:name+"_out")?.multiArrayValue,
                      state.shape == input[name]?.shape else { throw SpeakerLabError.invalid }
                input[name] = state
            }
            if modelSteps >= 9, let start {
                guard let logits = prediction.featureValue(for:"full_logits")?.multiArrayValue,
                      logits.count == 12 else {
                    throw SpeakerLabError.invalid
                }
                let vals = MultiArrayFastIO.readFloats(logits, count: 12)
                guard vals.allSatisfy(\.isFinite) else {
                    throw SpeakerLabError.invalid
                }
                let sample = start + UInt64(modelSteps-9)*800
                // Lab-only postprocessing: never names, embeddings, logits, or
                // a calibrated operating point. Slot IDs are grant-local.
                let slots = (1...10).filter { vals[$0] > 0 }
                if sample + 800 <= authorizedEnd { result.append((sample..<(sample+800),slots)) }
            }
            melHeadFrames += 10
            modelSteps += 1
        }
        if melHeadFrames >= 1_024 {
            mels.removeFirst(melHeadFrames * 23)
            melHeadFrames = 0
        }
        return result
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
                var split = DSPSplitComplex(realp:r.baseAddress!,imagp:im.baseAddress!)
                vDSP_fft_zip(fft,&split,1,10,FFTDirection(FFT_FORWARD))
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
}
#endif
