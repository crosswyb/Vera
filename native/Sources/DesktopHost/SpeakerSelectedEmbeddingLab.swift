#if VERA_SPEAKER_VAULT_LAB
import AVFoundation
import CoreML
import CryptoKit
import Darwin
import Foundation
#if canImport(AudioCore)
import AudioCore
#endif

/// Only exact, independently selected complete laboratory windows are accepted.
/// A short/padded window is not close enough to silently extend consent.
enum SpeakerSelectedEmbeddingLab {
    enum Failure: Error { case sourceUnavailable, windowNotQualified, encoderUnavailable, sourceIdentityChanged, sourceFormat, sourceRead }
    struct ApprovedSource {
        let directory: URL
        let leaf: String
        let sealedIdentity: SpeakerFileIdentity
        let sealedSize: Int64
        let sealedModifiedSeconds: Int
        let sealedModifiedNanoseconds: Int
        let sourceToken: String
        let meetingID: String
        let segmentID: String
        let revision: UInt64
        let project: UUID
        let modelGeneration: UUID
        let selected: Range<UInt64> // authorized milliseconds only
        let consentVersion: UInt64
        var archive: SpeakerTrackArchiveReceipt? = nil
    }
    static let modelGeneration = UUID(uuidString:"7eab74f3-463c-7364-18d0-eb10296261ae")!
    // Deterministic, distinct generation for isolated repeat-to-ten-seconds
    // experiments: never compare it to a template using another frontend.
    static let repeatedGeneration = UUID(uuidString:"7e73ea30-9970-6a21-cf06-e478c4440d1e")!
    static let archiveFullGeneration = UUID(uuidString:"4A0EC032-5346-4F00-B032-000000004801")!
    static let archiveRepeatedGeneration = UUID(uuidString:"4A0EC032-5346-4F00-B032-000000004802")!
    static let frames = Int64(160_000)

    private static let fbank: [String:(Int64,String)] = [
        "analytics/coremldata.bin":(243,"0e8bd3a8b82ac123580989f490e4d9245127c535857630b543311268accc3f0a"),
        "coremldata.bin":(853,"57ac436bb0671cbb5527a339134d695f752eb77f7a18966b93c6835335595759"),
        "metadata.json":(3409,"2623785f5d186893b82d01e84aa33a7704ef763c3309e02055f22dc9d871ce9a"),
        "model.mil":(15667,"27aaeb21569e81bdbe2eef87789f50a37cfea800039bd134448a9417de2f30ed"),
        "weights/weight.bin":(1776896,"9e83fdd3ea78064b078069e4d9141603c61c47a27fd19e7e3142ff7476f8db36"),
    ]
    private static let embedding: [String:(Int64,String)] = [
        "analytics/coremldata.bin":(243,"8d6706436639b53830b4dbe8aaf9c9a843f7f582d63e16f3cb8bb7c6ccd58682"),
        "coremldata.bin":(704,"4a705bac27d151d9642f37609296042a15602a42253039e0921dc9e75da7e004"),
        "metadata.json":(2818,"1854371eb6b438fb8aeac96afb45c999af7902581c06afdfcd7ff3cb1ce66be5"),
        "model.mil":(78432,"22fa958aef72a561c21f874a07cbdcd30fdf40ee961c0bc2fb67c119273b46d3"),
        "weights/weight.bin":(13412288,"99356b2985b8d43880a657024d941d450b38820451ccff903f76ed4e52d1868b"),
    ]

    static func compatible(_ grant:SpeakerVaultLabBridge.Source, with source:ApprovedSource, for ref:SpeakerSampleVersion) -> Bool {
        grant.valid && source.sourceToken == grant.sealedSource
            && source.meetingID == grant.meetingID && source.segmentID == grant.segmentID
            && source.revision == grant.revision && source.consentVersion == grant.grant
            && source.selected.lowerBound == grant.sourceRange[0] && source.selected.upperBound == grant.sourceRange[1]
            && source.project == ref.scope.project && source.modelGeneration == ref.modelGeneration
            && source.archive == grant.representation
            && (source.archive.map { $0.epoch == grant.scope[0] && $0.source == grant.scope[1] } ?? true)
    }

    /// Detect a swapped/deleted source at both the opened and used cut. The
    /// absolute directory comes from private host bookkeeping, not an HTTP
    /// response or a JavaScript/file picker path.
    static func selectedAudio(_ source:ApprovedSource,current:() -> Bool) throws -> SpeakerSealedTrackAudio.VerifiedCut {
        let duration = source.selected.upperBound-source.selected.lowerBound
        let fullGeneration = source.archive == nil ? modelGeneration : archiveFullGeneration
        let loopGeneration = source.archive == nil ? repeatedGeneration : archiveRepeatedGeneration
        let full = source.modelGeneration == fullGeneration && duration == 10_000
        let loop = source.modelGeneration == loopGeneration && (3_000...8_000).contains(duration)
        guard (full || loop), source.consentVersion > 0, current() else { throw Failure.windowNotQualified }
        let attrs = O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC
        let directory = open(source.directory.path,attrs)
        guard directory >= 0 else { throw Failure.sourceUnavailable }
        defer { close(directory) }
        var st = stat()
        guard fstat(directory,&st) == 0, st.st_uid == geteuid(), st.st_mode & 0o077 == 0,
              !source.leaf.isEmpty, !source.leaf.contains("/"), !source.leaf.utf8.contains(0),
              source.leaf != "." && source.leaf != "..",
              source.archive.map({ $0.valid && $0.leaf == source.leaf }) ??
                (source.leaf.hasSuffix(".wav") || source.leaf.hasSuffix(".caf")) else {
            throw Failure.sourceUnavailable
        }
        let fd = openat(directory,source.leaf,O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        guard fd >= 0 else { throw Failure.sourceUnavailable }
        defer { close(fd) }
        func intact(_ info:stat) -> Bool {
            info.st_uid == geteuid() && info.st_mode & S_IFMT == S_IFREG && info.st_nlink == 1
                && info.st_mode & 0o022 == 0 && info.st_size == source.sealedSize
                && SpeakerFileIdentity(info) == source.sealedIdentity
                && info.st_mtimespec.tv_sec == source.sealedModifiedSeconds
                && info.st_mtimespec.tv_nsec == source.sealedModifiedNanoseconds
                && (source.archive?.matches(info) ?? true)
        }
        guard fstat(fd,&st) == 0, intact(st) else { throw Failure.sourceIdentityChanged }
        let cut = try SpeakerSealedTrackAudio.cut(fd:fd,size:source.sealedSize,leaf:source.leaf,allowedMS:source.selected,
                                                  archive:source.archive,current:current)
        guard current(), fstat(fd,&st) == 0, intact(st),
              fstatat(directory,source.leaf,&st,AT_SYMLINK_NOFOLLOW) == 0,
              intact(st) else { throw Failure.sourceIdentityChanged }
        return cut
    }

    private static func array(_ m:MLModel, _ name:String) throws -> MLMultiArray {
        guard let c = m.modelDescription.inputDescriptionsByName[name]?.multiArrayConstraint else {
            throw Failure.encoderUnavailable
        }
        return try MLMultiArray(shape:c.shape,dataType:c.dataType)
    }
    private static func predict(_ m:MLModel,_ input:[String:MLMultiArray],_ target:String) throws -> MLMultiArray {
        let features = try MLDictionaryFeatureProvider(dictionary:input.mapValues { MLFeatureValue(multiArray:$0) })
        guard let f = try m.prediction(from:features).featureValue(for:target)?.multiArrayValue else {
            throw Failure.encoderUnavailable
        }
        return f
    }

    static func withSealedTemplate(for source:ApprovedSource, graphs:URL, current:() -> Bool,
                                   store: (Data) throws -> Void) throws {
        try withNativeFeatures(for:source,graphs:graphs,current:current) { values,_ in
            try values.withUnsafeBytes { try store(Data($0)) }
        }
    }

    /// Used for native-only enrollment and the synthetic match rehearsal. The
    /// authorized interval and actual decoded clock are kept separate; repeating
    /// an approved short cut to feed CoreML does not create more evidence turns.
    static func withNativeFeatures(for source:ApprovedSource,graphs:URL,current:() -> Bool,
                                   use: ([Float],SpeakerSealedTrackAudio.VerifiedCut) throws -> Void) throws {
        guard current() else { throw Failure.sourceUnavailable }
        let cut = try selectedAudio(source,current:current)
        let pcm = cut.pcm
        guard let body = pcm.floatChannelData?[0] else { throw Failure.sourceRead }
        let samples = UnsafeBufferPointer(start:body,count:Int(pcm.frameLength))
        try use(features(samples: samples,graphs:graphs,current:current),cut)
    }

    #if VERA_SPEAKER_QA && VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
    static func liveFeatures(samples:[Float], graphs:URL,current:() -> Bool) throws -> [Float] {
        guard samples.count == 64_000, current() else { throw Failure.windowNotQualified }
        return try samples.withUnsafeBufferPointer { try features(samples:$0,graphs:graphs,current:current) }
    }
    #endif

    private static func features(samples:UnsafeBufferPointer<Float>,graphs:URL,current:() -> Bool) throws -> [Float] {
        // CoreML can create runtime metadata inside a compiled bundle. Only
        // this fresh disposable private worker copy may see those writes.
        var temp = Array("/private/tmp/vera-speaker-selected-model-XXXXXX".utf8CString)
        guard mkdtemp(&temp) != nil else { throw Failure.encoderUnavailable }
        let privateGraphs = URL(fileURLWithPath:String(cString:temp),isDirectory:true)
        defer { try? FileManager.default.removeItem(at:privateGraphs) }
        for name in ["FBank.mlmodelc","Embedding.mlmodelc"] {
            let path = privateGraphs.appendingPathComponent(name)
            try FileManager.default.copyItem(at:graphs.appendingPathComponent(name),to:path)
            try FileManager.default.setAttributes([.posixPermissions:0o700],ofItemAtPath:path.path)
        }
        let band = try SpeakerPinnedModelLab.load(privateGraphs.appendingPathComponent("FBank.mlmodelc"),files:fbank)
        let enc = try SpeakerPinnedModelLab.load(privateGraphs.appendingPathComponent("Embedding.mlmodelc"),files:embedding)
        let audio = try array(band,"audio")
        guard audio.count == frames, audio.dataType == .float32, !samples.isEmpty, current() else {
            throw Failure.encoderUnavailable
        }
        let count = samples.count
        let output = audio.dataPointer.bindMemory(to:Float.self,capacity:audio.count)
        for i in 0..<audio.count { output[i] = samples[i % count] }
        let features = try predict(band,["audio":audio],"fbank_features")
        let selected = try array(enc,"fbank_features")
        guard selected.shape == [1,1,80,998], current() else { throw Failure.encoderUnavailable }
        if features.shape == selected.shape || features.shape == [1,80,998] {
            for i in 0..<selected.count { selected[i] = features[i] }
        } else if features.shape == [1,998,80] || features.shape == [1,1,998,80] {
            for t in 0..<998 { for k in 0..<80 { selected[k*998+t] = features[t*80+k] } }
        } else { throw Failure.encoderUnavailable }
        let weights = try array(enc,"weights")
        guard weights.count == 589 else { throw Failure.encoderUnavailable }
        // This is either the exact 10-second window or a repeat of only the
        // separately authorized 3–8-second cut, following the pinned upstream
        // laboratory policy. No zero fill or neighbor from outside the grant.
        for i in 0..<weights.count { weights[i] = 1 }
        let feature = try predict(enc,["fbank_features":selected,"weights":weights],"embedding")
        guard feature.count == 256, current() else { throw Failure.encoderUnavailable }
        let values = (0..<256).map { feature[$0].floatValue }
        guard values.allSatisfy(\.isFinite), values.contains(where:{ $0 != 0 }) else { throw Failure.encoderUnavailable }
        return values
    }
}
#endif
