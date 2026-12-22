#if VERA_SPEAKER_VAULT_LAB
import AudioToolbox
import AVFoundation
import Darwin
import Foundation

/// Receipt persisted by the normal archive transaction after CAF-to-AAC
/// verification. It is not synthesized from an arbitrary .m4a pathname.
struct SpeakerTrackArchiveReceipt: Codable, Equatable {
    let kind: String
    let recordingID: String
    let source: String
    let epoch: String
    /// [device, inode, file bytes, modification nanoseconds].
    let identity: [Int64]
    let sampleRate: UInt64
    let channels: UInt64
    let frames: UInt64
    enum CodingKeys: String, CodingKey {
        case recordingID = "recording_id", sampleRate = "sample_rate"
        case kind, source, epoch, identity, channels, frames
    }

    var valid: Bool {
        kind == "verified_track_aac_v1" && !recordingID.isEmpty && recordingID.utf8.count <= 200
            && ["system","microphone"].contains(source) && !epoch.isEmpty && epoch.utf8.count <= 96
            && epoch.utf8.allSatisfy { byte in
                (48...57).contains(byte) || (65...90).contains(byte) || (97...122).contains(byte)
                    || byte == 45 || byte == 95
            } && identity.count == 4 && identity[0] >= 0 && identity[1] > 0 && identity[2] > 0 && identity[3] > 0
            && (8_000...96_000).contains(sampleRate) && channels == 1 && frames > 0 && frames <= UInt64(Int64.max)
    }

    var leaf: String { "01-原始音频-\(source)-\(epoch).m4a" }

    func matches(_ info: stat) -> Bool {
        guard valid, let inode = Int64(exactly:info.st_ino),
              info.st_mtimespec.tv_sec >= 0 else { return false }
        let (secondsNS,overflow) = Int64(info.st_mtimespec.tv_sec).multipliedReportingOverflow(by:1_000_000_000)
        let (modified, overflow2) = secondsNS.addingReportingOverflow(Int64(info.st_mtimespec.tv_nsec))
        return !overflow && !overflow2 && identity == [Int64(info.st_dev),inode,info.st_size,modified]
    }
}

enum SpeakerSealedTrackAudio {
    enum Failure: Error { case invalidFormat, outsideAuthorizedClock, changedTrack, converter, conversionCount(Int,Int,Int,Int,Int) }
    struct VerifiedCut {
        let pcm: AVAudioPCMBuffer
        let inputFrames: Range<UInt64>
        let inputRate: UInt64
        let validFrames: UInt64
    }
    private struct FileDescriptor {
        let fd: Int32
        let size: Int64
    }

    /// Read through the already validated open file descriptor, never by
    /// reopening the filename after the physical identity check.
    static func cut(fd: Int32, size: Int64, leaf: String, allowedMS: Range<UInt64>,
                    archive: SpeakerTrackArchiveReceipt?, current: () -> Bool) throws -> VerifiedCut {
        guard !allowedMS.isEmpty, allowedMS.upperBound - allowedMS.lowerBound <= 10_000, current() else {
            throw Failure.outsideAuthorizedClock
        }
        var descriptor = FileDescriptor(fd:fd,size:size)
        let container: AudioFileTypeID
        let codec: AudioFormatID
        if let archive {
            guard archive.valid, leaf == archive.leaf else { throw Failure.invalidFormat }
            container = kAudioFileM4AType
            codec = kAudioFormatMPEG4AAC
        } else if leaf.hasSuffix(".wav") {
            container = kAudioFileWAVEType
            codec = kAudioFormatLinearPCM
        } else if leaf.hasSuffix(".caf") {
            container = kAudioFileCAFType
            codec = kAudioFormatLinearPCM
        } else {
            throw Failure.invalidFormat
        }
        return try withUnsafeMutablePointer(to:&descriptor) { pinned in
            var audio: AudioFileID?
            let opened = AudioFileOpenWithCallbacks(pinned,{ context,position,want,buffer,actual in
                let file = context.assumingMemoryBound(to:FileDescriptor.self).pointee
                guard position >= 0, position <= file.size else { return -50 }
                let count = Int(min(Int64(want),file.size-position))
                let read = Darwin.pread(file.fd,buffer,count,position)
                guard read >= 0 else { return -1 }
                actual.pointee = UInt32(read)
                return noErr
            },nil,{ context in
                context.assumingMemoryBound(to:FileDescriptor.self).pointee.size
            },nil,container,&audio)
            guard opened == noErr, let audio else { throw Failure.invalidFormat }
            defer { AudioFileClose(audio) }

            var actualContainer: AudioFileTypeID = 0
            var containerSize = UInt32(MemoryLayout<AudioFileTypeID>.size)
            var format = AudioStreamBasicDescription()
            var formatSize = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
            guard AudioFileGetProperty(audio,kAudioFilePropertyFileFormat,&containerSize,&actualContainer) == noErr,
                  actualContainer == container,
                  AudioFileGetProperty(audio,kAudioFilePropertyDataFormat,&formatSize,&format) == noErr,
                  format.mFormatID == codec, format.mChannelsPerFrame == 1,
                  format.mSampleRate.isFinite, (8_000...96_000).contains(format.mSampleRate),
                  format.mSampleRate.rounded(.down) == format.mSampleRate else { throw Failure.invalidFormat }
            let rate = UInt64(format.mSampleRate)
            var extended: ExtAudioFileRef?
            guard ExtAudioFileWrapAudioFileID(audio,false,&extended) == noErr,
                  let extended else { throw Failure.invalidFormat }
            defer { ExtAudioFileDispose(extended) }
            var validLength: Int64 = 0
            var lengthSize = UInt32(MemoryLayout<Int64>.size)
            guard ExtAudioFileGetProperty(extended,kExtAudioFileProperty_FileLengthFrames,&lengthSize,&validLength) == noErr,
                  validLength > 0 else { throw Failure.invalidFormat }
            if let archive {
                var packets = AudioFilePacketTableInfo()
                var bytes = UInt32(MemoryLayout<AudioFilePacketTableInfo>.size)
                guard AudioFileGetProperty(audio,kAudioFilePropertyPacketTableInfo,&bytes,&packets) == noErr,
                      packets.mNumberValidFrames == validLength, UInt64(validLength) == archive.frames,
                      archive.sampleRate == rate else { throw Failure.invalidFormat }
            }
            let (lower,overflow1) = allowedMS.lowerBound.multipliedReportingOverflow(by:rate)
            let (upper,overflow2) = allowedMS.upperBound.multipliedReportingOverflow(by:rate)
            // v1 intentionally rejects an off-sample cut on fractional rates
            // rather than rounding into unconsented neighboring time.
            guard !overflow1, !overflow2, lower % 1_000 == 0, upper % 1_000 == 0,
                  lower < upper, upper/1_000 <= UInt64(validLength) else { throw Failure.outsideAuthorizedClock }
            let range = lower/1_000..<upper/1_000
            let expected = Int(range.upperBound-range.lowerBound)
            guard let pcmFormat = AVAudioFormat(standardFormatWithSampleRate:Double(rate),channels:1),
                  let input = AVAudioPCMBuffer(pcmFormat:pcmFormat,frameCapacity:AVAudioFrameCount(expected)),
                  let source = input.floatChannelData?[0] else { throw Failure.invalidFormat }
            var client = pcmFormat.streamDescription.pointee
            guard ExtAudioFileSetProperty(extended,kExtAudioFileProperty_ClientDataFormat,
                                           UInt32(MemoryLayout<AudioStreamBasicDescription>.size),&client) == noErr,
                  ExtAudioFileSeek(extended,Int64(range.lowerBound)) == noErr else { throw Failure.invalidFormat }
            var advanced = 0
            while advanced < expected {
                let desired = min(8192,expected-advanced)
                var count = UInt32(desired)
                var buffers = AudioBufferList(mNumberBuffers:1,
                    mBuffers:AudioBuffer(mNumberChannels:1,mDataByteSize:UInt32(desired*4),
                                         mData:source.advanced(by:advanced)))
                guard current(), ExtAudioFileRead(extended,&count,&buffers) == noErr,
                      count > 0, count <= desired, buffers.mBuffers.mDataByteSize == count*4 else {
                    throw Failure.changedTrack
                }
                advanced += Int(count)
            }
            input.frameLength = AVAudioFrameCount(expected)
            let normalized = try normalize(input,expected:Int(allowedMS.upperBound-allowedMS.lowerBound)*16,current:current)
            guard current() else { throw Failure.changedTrack }
            return VerifiedCut(pcm:normalized,inputFrames:range,inputRate:rate,validFrames:UInt64(validLength))
        }
    }

    private static func normalize(_ input:AVAudioPCMBuffer, expected:Int,
                                  current:() -> Bool) throws -> AVAudioPCMBuffer {
        if input.format.sampleRate == 16_000 {
            guard input.frameLength == expected else { throw Failure.converter }
            return input
        }
        guard current(), let outputFormat = AVAudioFormat(standardFormatWithSampleRate:16_000,channels:1),
              let converter = AVAudioConverter(from:input.format,to:outputFormat),
              let output = AVAudioPCMBuffer(pcmFormat:outputFormat,frameCapacity:AVAudioFrameCount(expected+64)),
              let source = input.floatChannelData?[0] else { throw Failure.converter }
        converter.sampleRateConverterQuality = AVAudioQuality.max.rawValue
        // Let the filter work on only this cut. No adjacent real PCM is used
        // for priming or cross-boundary continuation.
        converter.primeMethod = .normal
        var supplied = 0
        var problem: NSError?
        let status = withoutActuallyEscaping(current) { current in
            converter.convert(to:output,error:&problem) { count,ready in
                let requested = min(Int(count),Int(input.frameLength)-supplied)
                guard requested > 0, current(),
                      let piece = AVAudioPCMBuffer(pcmFormat:input.format,frameCapacity:AVAudioFrameCount(requested)),
                      let target = piece.floatChannelData?[0] else {
                    ready.pointee = .endOfStream
                    return nil
                }
                piece.frameLength = AVAudioFrameCount(requested)
                target.update(from:source.advanced(by:supplied),count:requested)
                supplied += requested
                ready.pointee = .haveData
                return piece
            }
        }
        guard current(), problem == nil, status != .error, supplied == Int(input.frameLength),
              output.frameLength == expected else {
            throw Failure.conversionCount(Int(status.rawValue),problem?.code ?? 0,supplied,Int(output.frameLength),expected)
        }
        return output
    }
}
#endif
