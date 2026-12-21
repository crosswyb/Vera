#if VERA_SPEAKER_WORKER_LAB
import Accelerate
import CoreML
import CryptoKit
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
        var root = stat()
        guard url.pathExtension == "mlmodelc", lstat(url.path,&root) == 0,
              root.st_mode & S_IFMT == S_IFDIR, root.st_mode & 0o077 == 0, root.st_uid == geteuid(),
              let files = FileManager.default.enumerator(at:url, includingPropertiesForKeys:nil) else {
            throw SpeakerLabError.unavailable
        }
        var seen: Set<String> = []
        for case let item as URL in files {
            let local = String(item.path.dropFirst(url.path.count+1))
            var info = stat()
            guard lstat(item.path,&info) == 0, info.st_uid == geteuid(), info.st_mode & 0o022 == 0 else {
                throw SpeakerLabError.notPinned
            }
            if info.st_mode & S_IFMT == S_IFDIR && ["analytics","weights"].contains(local) { continue }
            guard info.st_mode & S_IFMT == S_IFREG, info.st_nlink == 1,
                  let (size,expected) = allowed[local], info.st_size == size else { throw SpeakerLabError.notPinned }
            let fd = open(item.path,O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
            guard fd >= 0 else { throw SpeakerLabError.notPinned }
            let handle = FileHandle(fileDescriptor:fd,closeOnDealloc:true)
            defer { try? handle.close() }
            var digest = SHA256()
            var read: Int64 = 0
            while let slice = try handle.read(upToCount:1_048_576), !slice.isEmpty {
                read += Int64(slice.count)
                guard read <= size else { throw SpeakerLabError.notPinned }
                digest.update(data:slice)
            }
            guard read == size, digest.finalize().map({ String(format:"%02x",$0) }).joined() == expected else {
                throw SpeakerLabError.notPinned
            }
            seen.insert(local)
        }
        guard seen == Set(allowed.keys) else { throw SpeakerLabError.notPinned }
        let config = MLModelConfiguration()
        config.computeUnits = .cpuOnly
        return try MLModel(contentsOf:url,configuration:config)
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
    private var mels: [[Float]] = Array(repeating:Array(repeating:0,count:23),count:7)
    private var mean = [Float](repeating:0,count:23)
    private var processedMels = 0
    private var modelSteps = 0
    private var start: UInt64?
    private var nextFrame: UInt64?
    private let window = (0..<200).map { 0.5 - 0.5 * cos(2 * Float.pi * Float($0) / 200) }
    private let filter: [[Float]]

    init(model: MLModel) throws {
        self.model = model
        // Librosa/Slaney mel triangles, area normalization; independent
        // reference parity and absolute clock alignment remain required.
        func hz(_ mel:Double) -> Double {
            mel < 15 ? mel * (200/3) : 1000 * exp(log(6.4)/27 * (mel-15))
        }
        let maxMel = 15 + log(4) / (log(6.4)/27)
        let nodes = (0..<25).map { hz(maxMel * Double($0)/24) }
        self.filter = (0..<23).map { i in
            (0...512).map { bin in
                let f = Double(bin) * 8000 / 1024
                let a = (f-nodes[i])/(nodes[i+1]-nodes[i])
                let b = (nodes[i+2]-f)/(nodes[i+2]-nodes[i+1])
                return Float(max(0,min(a,b))*2/(nodes[i+2]-nodes[i]))
            }
        }
        guard let fft = vDSP_create_fftsetup(10,FFTRadix(kFFTRadix2)) else { throw SpeakerLabError.unavailable }
        self.fft = fft
        try reset()
    }

    deinit { vDSP_destroy_fftsetup(fft) }

    private func reset() throws {
        pcm = Array(repeating:0,count:100)
        mels = Array(repeating:Array(repeating:0,count:23),count:7)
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
            for index in 0..<array.count { array[index] = 0 }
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
        while pcm.count >= 200 {
            let row = melFrame()
            processedMels += 1
            for i in mean.indices { mean[i] += (row[i]-mean[i]) / Float(processedMels) }
            mels.append(zip(row,mean).map(-))
            pcm.removeFirst(80)
        }
        return try predict(cappedAt:frames.upperBound)
    }

    /// Flush only normal sealed input. Zeros supply model lookahead; never
    /// extend the authorized sample clock or manufacture a new source range.
    func finish(authorizedEnd: UInt64) throws -> [(Range<UInt64>,[Int])] {
        guard let nextFrame, nextFrame == authorizedEnd, start != nil else { throw SpeakerLabError.invalid }
        // Nine output steps of model lookahead, plus seven mel frames and the
        // 200-sample STFT window. This does not modify capture or recording.
        pcm.append(contentsOf:Array(repeating:0,count:8_000))
        while pcm.count >= 200 {
            let row = melFrame()
            processedMels += 1
            for i in mean.indices { mean[i] += (row[i]-mean[i]) / Float(processedMels) }
            mels.append(zip(row,mean).map(-))
            pcm.removeFirst(80)
        }
        return try predict(cappedAt:authorizedEnd)
    }

    private func predict(cappedAt authorizedEnd: UInt64) throws -> [(Range<UInt64>,[Int])] {
        var result: [(Range<UInt64>,[Int])] = []
        while mels.count >= 15 {
            if modelSteps >= 9, let start, start + UInt64(modelSteps-9)*800 >= authorizedEnd { break }
            guard let flat = input["frame"], flat.count == 345,
                  let ingest = input["ingest"], let decode = input["decode"] else { throw SpeakerLabError.invalid }
            for (index,value) in mels.prefix(15).joined().enumerated() { flat[index] = NSNumber(value:value) }
            ingest[0] = 1
            decode[0] = modelSteps >= 9 ? 1 : 0
            let provider = try MLDictionaryFeatureProvider(dictionary:input.mapValues { MLFeatureValue(multiArray:$0) })
            let prediction = try model.prediction(from:provider)
            for name in stateNames {
                guard let state = prediction.featureValue(for:name+"_out")?.multiArrayValue,
                      state.shape == input[name]?.shape else { throw SpeakerLabError.invalid }
                input[name] = state
            }
            if modelSteps >= 9, let start {
                guard let logits = prediction.featureValue(for:"full_logits")?.multiArrayValue,
                      logits.count == 12, (0..<12).allSatisfy({ logits[$0].doubleValue.isFinite }) else {
                    throw SpeakerLabError.invalid
                }
                let sample = start + UInt64(modelSteps-9)*800
                // Lab-only postprocessing: never names, embeddings, logits, or
                // a calibrated operating point. Slot IDs are grant-local.
                let slots = (1...10).filter { logits[$0].doubleValue > 0 }
                if sample + 800 <= authorizedEnd { result.append((sample..<(sample+800),slots)) }
            }
            mels.removeFirst(10)
            modelSteps += 1
        }
        return result
    }

    private func melFrame() -> [Float] {
        var real = [Float](repeating:0,count:1024)
        var imag = real
        for i in window.indices { real[i+412] = pcm[i]*window[i] }
        real.withUnsafeMutableBufferPointer { r in
            imag.withUnsafeMutableBufferPointer { im in
                var split = DSPSplitComplex(realp:r.baseAddress!,imagp:im.baseAddress!)
                vDSP_fft_zip(fft,&split,1,10,FFTDirection(FFT_FORWARD))
            }
        }
        let powers = (0...512).map { i in real[i]*real[i] + imag[i]*imag[i] }
        return filter.map { band in
            var energy: Float = 0
            vDSP_dotpr(powers,1,band,1,&energy,513)
            return log10(max(energy,1e-10))
        }
    }
}
#endif
