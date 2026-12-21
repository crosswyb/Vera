#if VERA_SPEAKER_VAULT_LAB
import AVFoundation
import CryptoKit
import Darwin
import Foundation

private struct TestFailure: Error { let reason: String }
private func require(_ value:@autoclosure () throws -> Bool, _ reason:String) throws {
    if try !value() { throw TestFailure(reason:reason) }
}
private func reject(_ reason:String,_ check:() throws -> Void) throws {
    do { try check() } catch { return }
    throw TestFailure(reason:reason)
}

private struct Run: Decodable {
    let command: String
    let leaf: String?
    let track: String?
    let directory: String
    let endMS: UInt64?
    let raw: String?
    let archive: String?
    let merged: String?
    let receipt: SpeakerTrackArchiveReceipt?
    let models: String?
    let vault: String?
}
private struct Keys: SpeakerMasterKeyProvider {
    private var value: SymmetricKey { SymmetricKey(data:Data(repeating:0x43,count:32)) }
    func create(domain:UUID) throws -> SymmetricKey { value }
    func read(domain:UUID) throws -> SymmetricKey { value }
    func delete(domain:UUID) throws {}
}

@main enum SpeakerA32ArchiveSmoke {
    static func main() throws {
        guard CommandLine.arguments.count == 1 else { throw TestFailure(reason:"unexpected flags") }
        let config = try JSONDecoder().decode(Run.self,from:FileHandle.standardInput.readDataToEndOfFile())
        let directory = URL(fileURLWithPath:config.directory,isDirectory:true)
        switch config.command {
        case "write":
            guard let leaf = config.leaf, let sound = config.track else { throw TestFailure(reason:"fixture source") }
            try write(to:directory,leaf:leaf,sound:sound,duration:config.endMS ?? 8_000)
        case "compare":
            try evaluate(config,directory)
        default:
            throw TestFailure(reason:"unrecognized command")
        }
    }

    static func write(to directory:URL,leaf:String,sound:String,duration:UInt64) throws {
        try require(!leaf.contains("/") && leaf.hasSuffix(".caf") && (1...8_000).contains(duration),"bounded CAF destination")
        let url = directory.appendingPathComponent(leaf)
        var prior = stat()
        try require(lstat(url.path,&prior) < 0 && errno == ENOENT,"fresh output file")
        let total = Int(duration)*48
        let format = AVAudioFormat(standardFormatWithSampleRate:48_000,channels:1)!
        let pcm = AVAudioPCMBuffer(pcmFormat:format,frameCapacity:AVAudioFrameCount(total))!
        pcm.frameLength = AVAudioFrameCount(total)
        let body = pcm.floatChannelData![0]
        let start: Double = sound == "microphone" ? 241 : 367
        for i in 0..<total { body[i] = tone(Double(i)/48_000,start:start) }
        let file = try AVAudioFile(forWriting:url,settings:format.settings)
        try file.write(from:pcm)
        file.close()
        try FileManager.default.setAttributes([.posixPermissions:0o600],ofItemAtPath:url.path)
    }

    private static func tone(_ t:Double, start:Double) -> Float {
        let envelope = 0.1+0.06*sin(2*Double.pi*t*2.71)+0.02*cos(2*Double.pi*t*7.33)
        let phase = start*t+7*t*t
        return Float(envelope*sin(2*Double.pi*phase)+0.031*sin(2*Double.pi*phase*1.8))
    }

    static func selected(_ leaf:String, directory:URL, scope:UUID, generation:UUID,
                         range:Range<UInt64>,receipt:SpeakerTrackArchiveReceipt?) throws -> SpeakerSelectedEmbeddingLab.ApprovedSource {
        var st = stat()
        try require(lstat(directory.appendingPathComponent(leaf).path,&st) == 0,"fixture lstat")
        return .init(directory:directory,leaf:leaf,sealedIdentity:SpeakerFileIdentity(st),sealedSize:st.st_size,
            sealedModifiedSeconds:st.st_mtimespec.tv_sec,sealedModifiedNanoseconds:st.st_mtimespec.tv_nsec,
            sourceToken:String(repeating:"e",count:64),meetingID:"a32-synthetic",segmentID:"one-authorized-segment",
            revision:1,project:scope,modelGeneration:generation,selected:range,consentVersion:3,archive:receipt)
    }
    static func samples(_ result:SpeakerSealedTrackAudio.VerifiedCut) throws -> [Float] {
        guard let samples = result.pcm.floatChannelData?[0] else { throw TestFailure(reason:"no PCM") }
        return Array(UnsafeBufferPointer(start:samples,count:Int(result.pcm.frameLength)))
    }
    static func score(_ left:[Float],_ right:[Float],lag:Int) -> Double {
        // Correlate interior samples independently of the converter's edge filter.
        let pad = 128
        let high = min(left.count,right.count)-pad
        var xy = 0.0, x2 = 0.0, y2 = 0.0
        for i in pad..<high {
            let x = Double(left[i])
            let y = Double(right[i+lag])
            xy += x*y; x2 += x*x; y2 += y*y
        }
        return xy/sqrt(x2*y2)
    }

    private static func evaluate(_ run:Run,_ directory:URL) throws {
        guard let raw = run.raw, let archived = run.archive, let merged = run.merged, let receipt = run.receipt
            else { throw TestFailure(reason:"archive authority receipt missing") }
        let project = UUID()
        let short = SpeakerSelectedEmbeddingLab.repeatedGeneration
        let aac = SpeakerSelectedEmbeddingLab.archiveRepeatedGeneration
        let range:Range<UInt64> = 1250..<5250
        let rawSelection = try selected(raw,directory:directory,scope:project,generation:short,range:range,receipt:nil)
        let aacSelection = try selected(archived,directory:directory,scope:project,generation:aac,range:range,receipt:receipt)
        let first = try SpeakerSelectedEmbeddingLab.selectedAudio(rawSelection,current:{ true })
        let second = try SpeakerSelectedEmbeddingLab.selectedAudio(aacSelection,current:{ true })
        try require(first.inputRate == 48_000 && second.inputRate == 48_000 &&
                    first.inputFrames == 60_000..<252_000 && second.inputFrames == first.inputFrames &&
                    first.validFrames == 384_000 && second.validFrames == first.validFrames &&
                    first.pcm.frameLength == 64_000 && second.pcm.frameLength == first.pcm.frameLength,
                    "authorized frame bounds and exact effective resampled count")
        let rawSamples = try samples(first), archivedSamples = try samples(second)
        let measured = (-24...24).map { lag in (lag,score(rawSamples,archivedSamples,lag:lag)) }
        guard let nearest = measured.max(by:{ $0.1 < $1.1 }) else { throw TestFailure(reason:"empty alignment") }
        try require(abs(nearest.0) <= 1 && nearest.1 > 0.95,"codec introduced sample alignment shift or lost source")
        let analytic = (0..<64_000).map { index in tone(1.25+Double(index)/16_000,start:241) }
        let clock = (-24...24).map { lag in (lag,score(analytic,rawSamples,lag:lag)) }
        guard let clockPeak = clock.max(by:{ $0.1 < $1.1 }) else { throw TestFailure(reason:"unchecked clock") }
        try require(abs(clockPeak.0) <= 1 && clockPeak.1 > 0.95,"absolute selected clock does not align")

        try reject("M4A without a persisted receipt was read") {
            let unknown = try selected(archived,directory:directory,scope:project,generation:short,range:range,receipt:nil)
            _ = try SpeakerSelectedEmbeddingLab.selectedAudio(unknown,current:{ true })
        }
        try reject("complete mixed meeting audio was accessed") {
            let mix = try selected(merged,directory:directory,scope:project,generation:aac,range:range,receipt:receipt)
            _ = try SpeakerSelectedEmbeddingLab.selectedAudio(mix,current:{ true })
        }
        try reject("older front-end template generation was accepted after archive conversion") {
            let old = try selected(archived,directory:directory,scope:project,generation:short,range:range,receipt:receipt)
            _ = try SpeakerSelectedEmbeddingLab.selectedAudio(old,current:{ true })
        }
        try reject("revoked grant was accepted") {
            _ = try SpeakerSelectedEmbeddingLab.selectedAudio(aacSelection,current:{ false })
        }
        var active = true
        var checks = 0
        try reject("mid-decode revocation was accepted") {
            _ = try SpeakerSelectedEmbeddingLab.selectedAudio(aacSelection,current:{
                checks += 1
                if checks > 3 { active = false }
                return active
            })
        }
        try require(!active,"withdrawal during actual read was exercised")

        var archivedCiphertext = false
        if let models = run.models, let vaultRoot = run.vault {
            let profile = UUID()
            let scope = SpeakerVaultScope(project:project,owner:UUID(),domain:UUID())
            let sample = SpeakerSampleVersion(scope:scope,profile:profile,source:UUID(),modelGeneration:aac,version:7)
            var pending = true
            let vault = try SpeakerVault(parent:URL(fileURLWithPath:vaultRoot,isDirectory:true),scope:scope,
                mode:.create,keys:Keys(),ownerSessionActive:{ true }) { ref,mode in
                    ref == sample && mode == .stage && pending
                }
            try SpeakerSelectedEmbeddingLab.withSealedTemplate(for:aacSelection,
                graphs:URL(fileURLWithPath:models,isDirectory:true),current:{ pending }) {
                try require($0.count == 1024,"native window encoder dimensions")
                try vault.stage($0,as:sample)
            }
            try vault.verifyPublishedStage(sample)
            pending = false
            try reject("revoked model output could be read back") { _ = try vault.read(sample) }
            archivedCiphertext = true
        }
        let original = directory.appendingPathComponent(archived)
        let retained = directory.appendingPathComponent("test-only-retained-archive")
        try FileManager.default.moveItem(at:original,to:retained)
        defer {
            try? FileManager.default.removeItem(at:original)
            try? FileManager.default.moveItem(at:retained,to:original)
        }
        try reject("missing selected AAC silently used the retained CAF or mixed recording") {
            _ = try SpeakerSelectedEmbeddingLab.selectedAudio(aacSelection,current:{ true })
        }
        try Data([1,2,3]).write(to:original)
        try reject("replacement corrupt AAC was consumed with an old receipt") {
            _ = try SpeakerSelectedEmbeddingLab.selectedAudio(aacSelection,current:{ true })
        }
        let metrics: [String:Any] = [
            "input_sample_rate":first.inputRate,"input_start_frame":first.inputFrames.lowerBound,
            "input_end_frame_exclusive":first.inputFrames.upperBound,"valid_track_frames":first.validFrames,
            "selected_output_frames":first.pcm.frameLength,"output_sample_rate":first.pcm.format.sampleRate,
            "best_16k_lag_samples":nearest.0,"interior_pcm_cosine":nearest.1,
            "absolute_16k_clock_lag_samples":clockPeak.0,"absolute_16k_clock_cosine":clockPeak.1,
            "native_aac_template_sealed":archivedCiphertext,
            "rejected":["unknown_receipt","mixed_master","old_model_generation","revoked","revoked_mid_decode","missing","corrupt_replacement"]
        ]
        print(String(decoding:try JSONSerialization.data(withJSONObject:metrics,options:[.sortedKeys]),as:UTF8.self))
    }
}
#endif
