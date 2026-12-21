#if VERA_SPEAKER_VAULT_LAB
import AVFoundation
import Darwin
import Foundation

private struct EvidenceError: Error { let field: String }
private func require(_ ok:@autoclosure () throws -> Bool,_ field:String) throws {
    if try !ok() { throw EvidenceError(field:field) }
}
private func reject(_ label:String,_ f:() throws -> Void) throws {
    do { try f() } catch { return }
    throw EvidenceError(field:label)
}

@main enum SpeakerSelectedSampleSmoke {
    static func main() throws {
        let root = URL(fileURLWithPath:CommandLine.arguments[1],isDirectory:true)
        let fixtureModels = URL(fileURLWithPath:CommandLine.arguments[2],isDirectory:true)
        let modelDir = root.appendingPathComponent("compiled",isDirectory:true)
        try FileManager.default.createDirectory(at:modelDir,withIntermediateDirectories:false,attributes:[.posixPermissions:0o700])
        for name in ["FBank.mlmodelc","Embedding.mlmodelc"] {
            let child = modelDir.appendingPathComponent(name)
            try FileManager.default.copyItem(at:fixtureModels.appendingPathComponent(name),to:child)
            try FileManager.default.setAttributes([.posixPermissions:0o700],ofItemAtPath:child.path)
        }
        let files = root.appendingPathComponent("closed-originals",isDirectory:true)
        try FileManager.default.createDirectory(at:files,withIntermediateDirectories:false,attributes:[.posixPermissions:0o700])
        let project = UUID()
        func tone(_ input:Int) -> Float {
            let x = Double(input)/16_000
            return Float(sin(2*Double.pi*246*x)*(0.15+0.07*cos(2*Double.pi*3*x))
                         + 0.06*sin(2*Double.pi*514*x))
        }
        func wav(_ leaf:String,count:Int,generator:(Int)->Float) throws {
            let format = AVAudioFormat(standardFormatWithSampleRate:16_000,channels:1)!
            let buffer = AVAudioPCMBuffer(pcmFormat:format,frameCapacity:AVAudioFrameCount(count))!
            buffer.frameLength = AVAudioFrameCount(count)
            for i in 0..<count { buffer.floatChannelData![0][i] = generator(i) }
            let out = try AVAudioFile(forWriting:files.appendingPathComponent(leaf),settings:format.settings)
            try out.write(from:buffer)
            out.close()
            try FileManager.default.setAttributes([.posixPermissions:0o600],ofItemAtPath:files.appendingPathComponent(leaf).path)
        }
        // The 4s authorized cut has deliberately different (unselected) neighbors.
        try wav("selected.wav",count:96_000) { i in
            if i < 16_000 || i >= 80_000 { return i.isMultiple(of:2) ? 0.75 : -0.75 }
            return tone(i-16_000)
        }
        try wav("actual-loop.wav",count:160_000) { tone($0 % 64_000) }
        try wav("zero-pad-control.wav",count:160_000) { $0 < 64_000 ? tone($0) : 0 }
        func approved(_ leaf:String,_ span:Range<UInt64>,_ generation:UUID) throws -> SpeakerSelectedEmbeddingLab.ApprovedSource {
            var info = stat()
            try require(lstat(files.appendingPathComponent(leaf).path,&info) == 0,"closed fixture identity")
            return .init(directory:files,leaf:leaf,sealedIdentity:SpeakerFileIdentity(info),sealedSize:info.st_size,
                         sealedModifiedSeconds:info.st_mtimespec.tv_sec,sealedModifiedNanoseconds:info.st_mtimespec.tv_nsec,
                         sourceToken:String(repeating:"a",count:64),meetingID:"synthetic-fixture",
                         segmentID:"approved-segment",revision:1,project:project,modelGeneration:generation,
                         selected:span,consentVersion:1)
        }
        let full = SpeakerSelectedEmbeddingLab.modelGeneration
        let repeatMode = SpeakerSelectedEmbeddingLab.repeatedGeneration
        func numericFixture(_ selection:SpeakerSelectedEmbeddingLab.ApprovedSource) throws -> [Float] {
            var result:[Float] = []
            try SpeakerSelectedEmbeddingLab.withSealedTemplate(for:selection,graphs:modelDir,current:{ true }) { data in
                try require(data.count == 1024,"native-only feature shape")
                result = data.withUnsafeBytes { raw in (0..<256).map { raw.loadUnaligned(fromByteOffset:$0*4,as:Float.self) } }
            }
            return result
        }
        try reject("short clip masquerading as unpadded") {
            _ = try numericFixture(approved("selected.wav",1000..<5000,full))
        }
        let ticket = try approved("selected.wav",1000..<5000,repeatMode)
        try reject("revoked selection cannot open models or return template") {
            try SpeakerSelectedEmbeddingLab.withSealedTemplate(for:ticket,graphs:modelDir,current:{ false }) { _ in }
        }
        let selected = try numericFixture(ticket)
        let repeated = try numericFixture(approved("actual-loop.wav",0..<10_000,full))
        let zeroFilled = try numericFixture(approved("zero-pad-control.wav",0..<10_000,full))
        let loopDelta = zip(selected,repeated).map { abs($0-$1) }.max() ?? .infinity
        let zeroDelta = zip(selected,zeroFilled).map { abs($0-$1) }.max() ?? 0
        try require(loopDelta <= 0.00001 && zeroDelta > 0.001,"selected repeat matches independent repeat, not zero padding")
        try require(full != repeatMode,"preprocessing cannot mix versions")
        print("PASS: exact authorized 4s selection repeated only its own audio, matches separate 10s loop, differs from zero fill. Unqualified and withdrawn inputs rejected.")
    }
}
#endif
