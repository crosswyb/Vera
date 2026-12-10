import AVFoundation
import CoreMedia
import Foundation

struct LoadedAudioSlice {
    let samples: [Float]
    let rms: Float
    let peak: Float
    let durationMS: Int
}

enum AudioLoader {
    static let targetSampleRate: Double = 16_000

    /// Direct zero-AVAssetReader parser for 16 kHz mono 16-bit PCM RIFF WAV slices written by QwenTempWAV.
    private static func fastLoadPCM16Mono16kWAV(url: URL, startMS: Int?, endMS: Int?) -> LoadedAudioSlice? {
        guard url.pathExtension.lowercased() == "wav",
              let attrs = try? FileManager.default.attributesOfItem(atPath: url.path),
              let fileSize = (attrs[.size] as? NSNumber)?.intValue,
              fileSize >= 44, fileSize <= 64 * 1024 * 1024,
              let data = try? Data(contentsOf: url, options: .mappedIfSafe),
              data.count >= 44 else {
            return nil
        }
        func readU16LE(_ offset: Int) -> UInt16 {
            UInt16(data[offset]) | (UInt16(data[offset + 1]) << 8)
        }
        func readU32LE(_ offset: Int) -> UInt32 {
            UInt32(data[offset]) | (UInt32(data[offset + 1]) << 8) | (UInt32(data[offset + 2]) << 16) | (UInt32(data[offset + 3]) << 24)
        }
        // RIFF .... WAVE
        guard data[0] == 0x52, data[1] == 0x49, data[2] == 0x46, data[3] == 0x46,
              data[8] == 0x57, data[9] == 0x41, data[10] == 0x56, data[11] == 0x45 else {
            return nil
        }
        var cursor = 12
        var fmtValid = false
        var pcmOffset = 0
        var pcmByteCount = 0
        while cursor + 8 <= data.count {
            let c0 = data[cursor], c1 = data[cursor + 1], c2 = data[cursor + 2], c3 = data[cursor + 3]
            let chunkSize = Int(readU32LE(cursor + 4))
            let payloadStart = cursor + 8
            guard chunkSize >= 0, payloadStart <= data.count else { return nil }
            let clampedEnd = min(data.count, payloadStart + chunkSize)
            if c0 == 0x66 && c1 == 0x6D && c2 == 0x74 && c3 == 0x20 { // "fmt "
                guard clampedEnd - payloadStart >= 16 else { return nil }
                let audioFormat = readU16LE(payloadStart)
                let channels = readU16LE(payloadStart + 2)
                let sampleRate = readU32LE(payloadStart + 4)
                let blockAlign = readU16LE(payloadStart + 12)
                let bitsPerSample = readU16LE(payloadStart + 14)
                guard audioFormat == 1, channels == 1, sampleRate == 16_000, blockAlign == 2, bitsPerSample == 16 else {
                    return nil
                }
                fmtValid = true
            } else if c0 == 0x64 && c1 == 0x61 && c2 == 0x74 && c3 == 0x61 { // "data"
                pcmOffset = payloadStart
                pcmByteCount = clampedEnd - payloadStart
                break
            }
            let paddedSize = chunkSize + (chunkSize & 1)
            if payloadStart > Int.max - paddedSize { break }
            cursor = payloadStart + paddedSize
        }
        guard fmtValid, pcmOffset > 0, pcmByteCount >= 0 else { return nil }
        let totalFrames = pcmByteCount / 2
        let lowerFrame = startMS.map { max(0, min(totalFrames, min($0, Int.max / 16) * 16)) } ?? 0
        let upperFrame = endMS.map { max(lowerFrame, min(totalFrames, min($0, Int.max / 16) * 16)) } ?? totalFrames
        let frameCount = upperFrame - lowerFrame
        guard frameCount > 0 else {
            return LoadedAudioSlice(samples: [], rms: 0, peak: 0, durationMS: 0)
        }
        var samples = [Float](repeating: 0, count: frameCount)
        var sumSquares: Double = 0
        var peak: Float = 0
        let invScale: Float = 1.0 / 32768.0
        data.withUnsafeBytes { rawBuf in
            guard let base = rawBuf.baseAddress?.assumingMemoryBound(to: UInt8.self) else { return }
            var byteIdx = pcmOffset + lowerFrame * 2
            for i in 0..<frameCount {
                let lo = UInt16(base[byteIdx])
                let hi = UInt16(base[byteIdx + 1]) << 8
                let s16 = Int16(bitPattern: lo | hi)
                let val = Float(s16) * invScale
                samples[i] = val
                let absVal = abs(val)
                if absVal > peak { peak = absVal }
                sumSquares += Double(val) * Double(val)
                byteIdx += 2
            }
        }
        let rms = Float(sqrt(sumSquares / Double(frameCount)))
        let durationMS = Int((Double(frameCount) * 1000.0 / targetSampleRate).rounded())
        return LoadedAudioSlice(samples: samples, rms: rms, peak: peak, durationMS: durationMS)
    }

    static func loadMono16k(url: URL, startMS: Int? = nil, endMS: Int? = nil) async throws -> LoadedAudioSlice {
        guard FileManager.default.isReadableFile(atPath: url.path) else {
            throw NSError(domain: "ZSJHQwenASR", code: 2, userInfo: [NSLocalizedDescriptionKey: "Audio file does not exist or is not readable."])
        }
        if let fast = fastLoadPCM16Mono16kWAV(url: url, startMS: startMS, endMS: endMS) {
            return fast
        }
        let asset = AVURLAsset(url: url, options: [AVURLAssetPreferPreciseDurationAndTimingKey: true])
        let tracks = try await asset.loadTracks(withMediaType: .audio)
        guard let track = tracks.first else {
            throw NSError(domain: "ZSJHQwenASR", code: 3, userInfo: [NSLocalizedDescriptionKey: "Audio file contains no audio track."])
        }
        let assetDuration = CMTimeGetSeconds(try await asset.load(.duration))
        let totalMS = assetDuration.isFinite && assetDuration > 0 ? Int((assetDuration * 1000).rounded()) : 0

        let reader = try AVAssetReader(asset: asset)
        if startMS != nil || endMS != nil {
            let lower = max(0, startMS ?? 0)
            let upper = endMS ?? max(lower, totalMS)
            guard upper > lower else {
                return LoadedAudioSlice(samples: [], rms: 0, peak: 0, durationMS: 0)
            }
            reader.timeRange = CMTimeRange(
                start: CMTime(value: Int64(lower), timescale: 1000),
                duration: CMTime(value: Int64(upper - lower), timescale: 1000)
            )
        }

        let settings: [String: Any] = [
            AVFormatIDKey: kAudioFormatLinearPCM,
            AVSampleRateKey: targetSampleRate,
            AVNumberOfChannelsKey: 1,
            AVLinearPCMBitDepthKey: 32,
            AVLinearPCMIsFloatKey: true,
            AVLinearPCMIsBigEndianKey: false,
            AVLinearPCMIsNonInterleaved: false,
        ]
        let output = AVAssetReaderTrackOutput(track: track, outputSettings: settings)
        output.alwaysCopiesSampleData = false
        guard reader.canAdd(output) else {
            throw NSError(domain: "ZSJHQwenASR", code: 4, userInfo: [NSLocalizedDescriptionKey: "Cannot configure PCM audio decoder output."])
        }
        reader.add(output)
        guard reader.startReading() else {
            throw reader.error ?? NSError(domain: "ZSJHQwenASR", code: 5, userInfo: [NSLocalizedDescriptionKey: "Failed to start reading audio file."])
        }
        defer { reader.cancelReading() }

        var samples: [Float] = []
        var sumSquares: Double = 0
        var peak: Float = 0

        while let sampleBuffer = output.copyNextSampleBuffer() {
            let frameCount = CMSampleBufferGetNumSamples(sampleBuffer)
            if frameCount <= 0 { continue }
            guard let blockBuffer = CMSampleBufferGetDataBuffer(sampleBuffer) else { continue }
            let byteLength = CMBlockBufferGetDataLength(blockBuffer)
            let floatCount = byteLength / MemoryLayout<Float>.size
            if floatCount <= 0 { continue }
            var chunk = [Float](repeating: 0, count: floatCount)
            let status = chunk.withUnsafeMutableBytes { rawBuffer -> OSStatus in
                guard let base = rawBuffer.baseAddress else { return -1 }
                return CMBlockBufferCopyDataBytes(blockBuffer, atOffset: 0, dataLength: floatCount * MemoryLayout<Float>.size, destination: base)
            }
            guard status == kCMBlockBufferNoErr else {
                throw NSError(domain: "ZSJHQwenASR", code: 6, userInfo: [NSLocalizedDescriptionKey: "Failed to copy decoded PCM samples."])
            }
            for idx in 0..<chunk.count {
                let value = chunk[idx]
                if value.isFinite {
                    let absVal = abs(value)
                    if absVal > peak { peak = absVal }
                    sumSquares += Double(value) * Double(value)
                } else {
                    chunk[idx] = 0
                }
            }
            samples.append(contentsOf: chunk)
        }

        guard reader.status == .completed else {
            throw reader.error ?? NSError(domain: "ZSJHQwenASR", code: 7, userInfo: [NSLocalizedDescriptionKey: "Audio decoding terminated before completion."])
        }
        let rms: Float = samples.isEmpty ? 0 : Float(sqrt(sumSquares / Double(samples.count)))
        let durationMS = Int((Double(samples.count) * 1000.0 / targetSampleRate).rounded())
        return LoadedAudioSlice(samples: samples, rms: rms, peak: peak, durationMS: durationMS)
    }
}
