import Accelerate
import AVFoundation
import CoreMedia
import Darwin
import Foundation

struct LoadedAudioSlice {
    let samples: [Float]
    let rms: Float
    let peak: Float
    let durationMS: Int
}

enum AudioLoader {
    static let targetSampleRate: Double = 16_000

    private static func preadExact(fd: Int32, buffer: UnsafeMutableRawPointer, count: Int, offset: Int64) -> Bool {
        var total = 0
        while total < count {
            let n = Darwin.pread(fd, buffer.advanced(by: total), count - total, off_t(offset + Int64(total)))
            if n < 0 {
                if errno == EINTR { continue }
                return false
            }
            if n == 0 { return false }
            total += n
        }
        return true
    }

    /// Direct zero-AVAssetReader parser for 16 kHz mono 16-bit PCM RIFF WAV slices of arbitrary size.
    /// Uses `pread` to skip arbitrary metadata chunks (LIST/INFO/JUNK/etc.) and read only the requested slice,
    /// then converts Int16 -> Float and computes RMS/peak via Accelerate vDSP.
    private static func fastLoadPCM16Mono16kWAV(url: URL, startMS: Int?, endMS: Int?) -> LoadedAudioSlice? {
        guard url.pathExtension.lowercased() == "wav" else {
            return nil
        }
        let fd = Darwin.open(url.path, O_RDONLY)
        guard fd >= 0 else { return nil }
        defer { Darwin.close(fd) }

        var st = stat()
        guard Darwin.fstat(fd, &st) == 0,
              (st.st_mode & S_IFMT) == S_IFREG else {
            return nil
        }
        let fileSize = Int64(st.st_size)
        guard fileSize >= 44 else { return nil }

        var riffHeader = [UInt8](repeating: 0, count: 12)
        let headerOK = riffHeader.withUnsafeMutableBytes { raw -> Bool in
            guard let base = raw.baseAddress else { return false }
            return preadExact(fd: fd, buffer: base, count: 12, offset: 0)
        }
        guard headerOK else { return nil }
        // RIFF .... WAVE
        guard riffHeader[0] == 0x52, riffHeader[1] == 0x49, riffHeader[2] == 0x46, riffHeader[3] == 0x46,
              riffHeader[8] == 0x57, riffHeader[9] == 0x41, riffHeader[10] == 0x56, riffHeader[11] == 0x45 else {
            return nil
        }

        @inline(__always)
        func readU16LE(_ bytes: [UInt8], _ offset: Int) -> UInt16 {
            UInt16(bytes[offset]) | (UInt16(bytes[offset + 1]) << 8)
        }
        @inline(__always)
        func readU32LE(_ bytes: [UInt8], _ offset: Int) -> UInt32 {
            UInt32(bytes[offset])
                | (UInt32(bytes[offset + 1]) << 8)
                | (UInt32(bytes[offset + 2]) << 16)
                | (UInt32(bytes[offset + 3]) << 24)
        }

        var cursor: Int64 = 12
        var fmtValid = false
        var foundData = false
        var pcmOffset: Int64 = 0
        var pcmByteCount: Int64 = 0
        var chunkHeader = [UInt8](repeating: 0, count: 8)
        var fmtBytes = [UInt8](repeating: 0, count: 16)
        var scannedChunks = 0
        let maxChunks = 1024

        while cursor + 8 <= fileSize {
            scannedChunks += 1
            if scannedChunks > maxChunks { return nil }
            let hdrOK = chunkHeader.withUnsafeMutableBytes { raw -> Bool in
                guard let base = raw.baseAddress else { return false }
                return preadExact(fd: fd, buffer: base, count: 8, offset: cursor)
            }
            guard hdrOK else { return nil }
            let c0 = chunkHeader[0], c1 = chunkHeader[1], c2 = chunkHeader[2], c3 = chunkHeader[3]
            let chunkSize = Int64(readU32LE(chunkHeader, 4))
            let payloadStart = cursor + 8
            guard payloadStart <= fileSize else { return nil }
            let clampedSize = min(fileSize - payloadStart, chunkSize)

            if c0 == 0x66 && c1 == 0x6D && c2 == 0x74 && c3 == 0x20 { // "fmt "
                guard clampedSize >= 16 else { return nil }
                let fmtOK = fmtBytes.withUnsafeMutableBytes { raw -> Bool in
                    guard let base = raw.baseAddress else { return false }
                    return preadExact(fd: fd, buffer: base, count: 16, offset: payloadStart)
                }
                guard fmtOK else { return nil }
                let audioFormat = readU16LE(fmtBytes, 0)
                let channels = readU16LE(fmtBytes, 2)
                let sampleRate = readU32LE(fmtBytes, 4)
                let blockAlign = readU16LE(fmtBytes, 12)
                let bitsPerSample = readU16LE(fmtBytes, 14)
                guard audioFormat == 1, channels == 1, sampleRate == 16_000, blockAlign == 2, bitsPerSample == 16 else {
                    return nil
                }
                fmtValid = true
                if foundData { break }
            } else if c0 == 0x64 && c1 == 0x61 && c2 == 0x74 && c3 == 0x61 { // "data"
                pcmOffset = payloadStart
                pcmByteCount = clampedSize
                foundData = true
                if fmtValid { break }
            }

            let paddedSize = chunkSize + (chunkSize & 1)
            if paddedSize > Int64.max - payloadStart { break }
            cursor = payloadStart + paddedSize
        }

        guard fmtValid, foundData, pcmOffset > 0, pcmByteCount >= 0 else { return nil }
        let totalFrames = pcmByteCount / 2
        let lowerFrame: Int64 = startMS.map { ms in
            guard ms > 0 else { return 0 }
            let frames = Int64(ms) > Int64.max / 16 ? totalFrames : Int64(ms) * 16
            return min(totalFrames, frames)
        } ?? 0
        let upperFrame: Int64 = endMS.map { ms in
            guard ms > 0 else { return lowerFrame }
            let frames = Int64(ms) > Int64.max / 16 ? totalFrames : Int64(ms) * 16
            return max(lowerFrame, min(totalFrames, frames))
        } ?? totalFrames
        let frameCount64 = upperFrame - lowerFrame
        guard frameCount64 > 0 else {
            return LoadedAudioSlice(samples: [], rms: 0, peak: 0, durationMS: 0)
        }
        guard frameCount64 <= Int64(Int.max / MemoryLayout<Float>.size) else { return nil }
        let frameCount = Int(frameCount64)
        let byteCount = frameCount * MemoryLayout<Int16>.size
        let sliceOffset = pcmOffset + lowerFrame * 2

        var readSucceeded = false
        let pcm16 = [Int16](unsafeUninitializedCapacity: frameCount) { buffer, initializedCount in
            guard let base = buffer.baseAddress else {
                initializedCount = 0
                return
            }
            if preadExact(fd: fd, buffer: UnsafeMutableRawPointer(base), count: byteCount, offset: sliceOffset) {
                #if _endian(big)
                for i in 0..<frameCount {
                    buffer[i] = Int16(littleEndian: buffer[i])
                }
                #endif
                initializedCount = frameCount
                readSucceeded = true
            } else {
                initializedCount = 0
            }
        }
        guard readSucceeded else { return nil }

        var rms: Float = 0
        var peak: Float = 0
        var invScale: Float = 1.0 / 32768.0
        let length = vDSP_Length(frameCount)
        let samples = [Float](unsafeUninitializedCapacity: frameCount) { dstBuf, initializedCount in
            guard let dst = dstBuf.baseAddress else {
                initializedCount = 0
                return
            }
            pcm16.withUnsafeBufferPointer { srcBuf in
                guard let src = srcBuf.baseAddress else {
                    initializedCount = 0
                    return
                }
                vDSP_vflt16(src, 1, dst, 1, length)
                vDSP_vsmul(dst, 1, &invScale, dst, 1, length)
                vDSP_rmsqv(dst, 1, &rms, length)
                vDSP_maxmgv(dst, 1, &peak, length)
                initializedCount = frameCount
            }
        }
        guard samples.count == frameCount else { return nil }
        let durationMS = Int((Double(frameCount) * 1000.0 / targetSampleRate).rounded())
        return LoadedAudioSlice(samples: samples, rms: rms, peak: peak, durationMS: durationMS)
    }

    /// 15-tap linear-phase Kaiser-windowed sinc low-pass FIR filter (fc=0.148 @ 48 kHz,
    /// beta=5.0, unity DC gain) for anti-aliased 3:1 decimation from 48 kHz to 16 kHz.
    private static let decimate3xFilter15: [Float] = [
        0.00037340, -0.00438175, -0.01715374, -0.01967491, 0.02376997,
        0.12636819, 0.24308774, 0.29522218, 0.24308774, 0.12636819,
        0.02376997, -0.01967491, -0.01715374, -0.00438175, 0.00037340,
    ]

    /// Direct zero-AVAssetReader loader for Vera's native 48 kHz mono 32-bit float PCM CAF recordings.
    /// Validates `'caff'` header + `'desc'` (`lpcm`, 48 kHz, 1 ch, 32-bit float, LE or BE) + `'data'`
    /// via `pread`, reads only the requested frame window + 7-sample FIR margin, and runs anti-aliased
    /// 15-tap `vDSP_desamp` (3:1 to 16 kHz) + `vDSP_rmsqv` / `vDSP_maxmgv`.
    /// Returns `nil` on any non-matching, truncated, packet-table, or compressed CAF for seamless fallback.
    internal static func fastLoadPCMFloatMono48kCAF(url: URL, startMS: Int?, endMS: Int?) -> LoadedAudioSlice? {
        guard url.pathExtension.lowercased() == "caf" else {
            return nil
        }
        let fd = Darwin.open(url.path, O_RDONLY)
        guard fd >= 0 else { return nil }
        defer { Darwin.close(fd) }

        var st = stat()
        guard Darwin.fstat(fd, &st) == 0,
              (st.st_mode & S_IFMT) == S_IFREG else {
            return nil
        }
        let fileSize = Int64(st.st_size)
        guard fileSize >= 56 else { return nil }

        var cafHeader = [UInt8](repeating: 0, count: 8)
        let headerOK = cafHeader.withUnsafeMutableBytes { raw -> Bool in
            guard let base = raw.baseAddress else { return false }
            return preadExact(fd: fd, buffer: base, count: 8, offset: 0)
        }
        guard headerOK else { return nil }
        // 'caff', mFileVersion == 1 (BE), mFileFlags == 0 (BE)
        guard cafHeader[0] == 0x63, cafHeader[1] == 0x61, cafHeader[2] == 0x66, cafHeader[3] == 0x66,
              cafHeader[4] == 0x00, cafHeader[5] == 0x01, cafHeader[6] == 0x00, cafHeader[7] == 0x00 else {
            return nil
        }

        @inline(__always)
        func readU32BE(_ bytes: [UInt8], _ offset: Int) -> UInt32 {
            (UInt32(bytes[offset]) << 24)
                | (UInt32(bytes[offset + 1]) << 16)
                | (UInt32(bytes[offset + 2]) << 8)
                | UInt32(bytes[offset + 3])
        }
        @inline(__always)
        func readU64BE(_ bytes: [UInt8], _ offset: Int) -> UInt64 {
            (UInt64(readU32BE(bytes, offset)) << 32) | UInt64(readU32BE(bytes, offset + 4))
        }

        var cursor: Int64 = 8
        var descValid = false
        var isLittleEndian = true
        var foundData = false
        var pcmOffset: Int64 = 0
        var pcmByteCount: Int64 = 0
        var chunkHeader = [UInt8](repeating: 0, count: 12)
        var descBytes = [UInt8](repeating: 0, count: 32)
        var scannedChunks = 0
        let maxChunks = 1024

        while cursor + 12 <= fileSize {
            scannedChunks += 1
            if scannedChunks > maxChunks { return nil }
            let hdrOK = chunkHeader.withUnsafeMutableBytes { raw -> Bool in
                guard let base = raw.baseAddress else { return false }
                return preadExact(fd: fd, buffer: base, count: 12, offset: cursor)
            }
            guard hdrOK else { return nil }
            let c0 = chunkHeader[0], c1 = chunkHeader[1], c2 = chunkHeader[2], c3 = chunkHeader[3]
            let chunkSize = Int64(bitPattern: readU64BE(chunkHeader, 4))
            let payloadStart = cursor + 12

            if c0 == 0x64 && c1 == 0x65 && c2 == 0x73 && c3 == 0x63 { // "desc"
                guard chunkSize >= 32, chunkSize <= fileSize - payloadStart else { return nil }
                let descOK = descBytes.withUnsafeMutableBytes { raw -> Bool in
                    guard let base = raw.baseAddress else { return false }
                    return preadExact(fd: fd, buffer: base, count: 32, offset: payloadStart)
                }
                guard descOK else { return nil }
                let sampleRate = Double(bitPattern: readU64BE(descBytes, 0))
                let isLPCM = descBytes[8] == 0x6C && descBytes[9] == 0x70 && descBytes[10] == 0x63 && descBytes[11] == 0x6D
                let formatFlags = readU32BE(descBytes, 12)
                let bytesPerPacket = readU32BE(descBytes, 16)
                let framesPerPacket = readU32BE(descBytes, 20)
                let channelsPerFrame = readU32BE(descBytes, 24)
                let bitsPerChannel = readU32BE(descBytes, 28)
                // CAF LPCM flags: bit 0 = isFloat (0x1), bit 1 = isLittleEndian (0x2).
                guard sampleRate == 48_000.0,
                      isLPCM,
                      (formatFlags & ~UInt32(0x3)) == 0,
                      (formatFlags & 0x1) != 0,
                      bytesPerPacket == 4,
                      framesPerPacket == 1,
                      channelsPerFrame == 1,
                      bitsPerChannel == 32 else {
                    return nil
                }
                isLittleEndian = (formatFlags & 0x2) != 0
                descValid = true
            } else if c0 == 0x70 && c1 == 0x61 && c2 == 0x6B && c3 == 0x74 { // "pakt"
                // Fall back to AVAssetReader when packet-table priming/remainder metadata exists.
                return nil
            } else if c0 == 0x64 && c1 == 0x61 && c2 == 0x74 && c3 == 0x61 { // "data"
                guard payloadStart + 4 <= fileSize else { return nil }
                pcmOffset = payloadStart + 4
                if chunkSize == -1 {
                    pcmByteCount = fileSize - pcmOffset
                    foundData = true
                    break
                }
                guard chunkSize >= 4, chunkSize <= fileSize - payloadStart else {
                    // Truncated or malformed CAF data chunk -> fall back cleanly to AVAssetReader.
                    return nil
                }
                pcmByteCount = chunkSize - 4
                foundData = true
            } else {
                guard chunkSize >= 0, chunkSize <= fileSize - payloadStart else { return nil }
            }

            if chunkSize < 0 { break }
            if chunkSize > Int64.max - payloadStart { return nil }
            cursor = payloadStart + chunkSize
        }

        guard descValid, foundData, pcmOffset > 0, pcmByteCount >= 0 else { return nil }
        let totalFrames48k = pcmByteCount / 4
        let lowerFrame48k: Int64 = startMS.map { ms in
            guard ms > 0 else { return 0 }
            let frames = Int64(ms) > Int64.max / 48 ? totalFrames48k : Int64(ms) * 48
            return min(totalFrames48k, frames)
        } ?? 0
        let upperFrame48k: Int64 = endMS.map { ms in
            guard ms > 0 else { return lowerFrame48k }
            let frames = Int64(ms) > Int64.max / 48 ? totalFrames48k : Int64(ms) * 48
            return max(lowerFrame48k, min(totalFrames48k, frames))
        } ?? totalFrames48k

        let inputSpan48k = upperFrame48k - lowerFrame48k
        guard inputSpan48k > 0 else {
            return LoadedAudioSlice(samples: [], rms: 0, peak: 0, durationMS: 0)
        }
        let outCount64 = inputSpan48k / 3
        guard outCount64 > 0 else { return nil }
        guard outCount64 <= Int64(Int.max / 16) else { return nil }
        let outCount = Int(outCount64)

        let filterLen = decimate3xFilter15.count
        let halfTap: Int64 = Int64(filterLen / 2)
        let neededStart = lowerFrame48k - halfTap
        let neededCount = (outCount - 1) * 3 + filterLen
        let neededEnd = neededStart + Int64(neededCount)
        let readStart = max(0, neededStart)
        let readEnd = min(totalFrames48k, neededEnd)
        let padLeft = Int(readStart - neededStart)
        let readFrames = max(0, Int(readEnd - readStart))
        guard padLeft >= 0, padLeft + readFrames <= neededCount else { return nil }

        var readSucceeded = false
        var input48k = [Float](unsafeUninitializedCapacity: neededCount) { buffer, initializedCount in
            guard let base = buffer.baseAddress else {
                initializedCount = 0
                return
            }
            for i in 0..<padLeft { base[i] = 0 }
            let tailStart = padLeft + readFrames
            for i in tailStart..<neededCount { base[i] = 0 }
            if readFrames > 0 {
                let byteCount = readFrames * MemoryLayout<Float>.size
                let fileOffset = pcmOffset + readStart * 4
                guard preadExact(fd: fd, buffer: UnsafeMutableRawPointer(base.advanced(by: padLeft)), count: byteCount, offset: fileOffset) else {
                    initializedCount = 0
                    return
                }
                #if _endian(little)
                let needsSwap = !isLittleEndian
                #else
                let needsSwap = isLittleEndian
                #endif
                if needsSwap {
                    let rawPtr = UnsafeMutableRawPointer(base.advanced(by: padLeft)).assumingMemoryBound(to: UInt32.self)
                    for i in 0..<readFrames {
                        rawPtr[i] = rawPtr[i].byteSwapped
                    }
                }
            }
            initializedCount = neededCount
            readSucceeded = true
        }
        guard readSucceeded else { return nil }

        var rms: Float = 0
        var peak: Float = 0
        let length = vDSP_Length(outCount)
        let filterLength = vDSP_Length(filterLen)
        var samples = [Float](unsafeUninitializedCapacity: outCount) { dstBuf, initializedCount in
            guard let dst = dstBuf.baseAddress else {
                initializedCount = 0
                return
            }
            input48k.withUnsafeBufferPointer { srcBuf in
                decimate3xFilter15.withUnsafeBufferPointer { fBuf in
                    guard let src = srcBuf.baseAddress, let flt = fBuf.baseAddress else {
                        initializedCount = 0
                        return
                    }
                    vDSP_desamp(src, 3, flt, dst, length, filterLength)
                    vDSP_rmsqv(dst, 1, &rms, length)
                    vDSP_maxmgv(dst, 1, &peak, length)
                    initializedCount = outCount
                }
            }
        }
        guard samples.count == outCount else { return nil }

        // Sanitize rare NaN/Inf input samples cleanly without penalizing normal finite audio.
        if !rms.isFinite || !peak.isFinite {
            for i in 0..<input48k.count where !input48k[i].isFinite {
                input48k[i] = 0
            }
            input48k.withUnsafeBufferPointer { srcBuf in
                decimate3xFilter15.withUnsafeBufferPointer { fBuf in
                    samples.withUnsafeMutableBufferPointer { dstBuf in
                        guard let src = srcBuf.baseAddress, let flt = fBuf.baseAddress, let dst = dstBuf.baseAddress else { return }
                        vDSP_desamp(src, 3, flt, dst, length, filterLength)
                        vDSP_rmsqv(dst, 1, &rms, length)
                        vDSP_maxmgv(dst, 1, &peak, length)
                    }
                }
            }
            if !rms.isFinite { rms = 0 }
            if !peak.isFinite { peak = 0 }
        }

        let durationMS = Int((Double(outCount) * 1000.0 / targetSampleRate).rounded())
        return LoadedAudioSlice(samples: samples, rms: rms, peak: peak, durationMS: durationMS)
    }

    static func loadMono16k(url: URL, startMS: Int? = nil, endMS: Int? = nil) async throws -> LoadedAudioSlice {
        guard FileManager.default.isReadableFile(atPath: url.path) else {
            throw NSError(domain: "ZSJHQwenASR", code: 2, userInfo: [NSLocalizedDescriptionKey: "Audio file does not exist or is not readable."])
        }
        if let fast = fastLoadPCM16Mono16kWAV(url: url, startMS: startMS, endMS: endMS) {
            return fast
        }
        if let fastCAF = fastLoadPCMFloatMono48kCAF(url: url, startMS: startMS, endMS: endMS) {
            return fastCAF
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
