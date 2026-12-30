import Accelerate
import CryptoKit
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
enum MultiArrayFastIO {
    @inline(__always)
    static func zero(_ arr: MLMultiArray) {
        let count = arr.count
        guard count > 0 else { return }
        if isContiguous(arr) {
            let elemSize: Int
            switch arr.dataType {
            case .float16: elemSize = 2
            case .float32, .int32: elemSize = 4
            case .double: elemSize = 8
            default: elemSize = 0
            }
            if elemSize > 0 {
                memset(arr.dataPointer, 0, count * elemSize)
                return
            }
        }
        for i in 0..<count { arr[i] = 0 }
    }

    @inline(__always)
    static func isContiguous(_ arr: MLMultiArray) -> Bool {
        let shape = arr.shape
        let strides = arr.strides
        let rank = shape.count
        guard rank == strides.count, rank > 0 else { return false }
        var expected = 1
        for i in stride(from: rank - 1, through: 0, by: -1) {
            let dim = shape[i].intValue
            if dim > 1 && strides[i].intValue != expected { return false }
            expected *= max(1, dim)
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

    /// Reads `count` contiguous floats with a single contiguity check + `memcpy`,
    /// eliminating per-element `shape`/`strides` heap allocations.
    static func readFloats(_ arr: MLMultiArray, count: Int) -> [Float] {
        let n = min(count, arr.count)
        guard n > 0 else { return [] }
        if arr.dataType == .float32, isContiguous(arr) {
            let src = arr.dataPointer.assumingMemoryBound(to: Float.self)
            return [Float](unsafeUninitializedCapacity: n) { dst, initializedCount in
                memcpy(dst.baseAddress!, src, n * MemoryLayout<Float>.size)
                initializedCount = n
            }
        }
        var out = [Float](repeating: 0, count: n)
        for i in 0..<n { out[i] = arr[i].floatValue }
        return out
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
func streamDecodeMono16k(_ url: URL, chunkSeconds: Double = 4.0, onChunk: (UnsafeBufferPointer<Float>) throws -> Void) throws {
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
        let previousPosition = file.framePosition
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
        if dstBuf.frameLength == 0 && file.framePosition == previousPosition {
            throw WorkerEngineError.audioLoadFailed
        }
    }
}

/// Single-handle sequential 16 kHz mono window reader for Pass 2 & handleEmbedCut.
/// Reuses one AVAudioFile + AVAudioConverter; seeks forward with 100 ms source-rate AAC preroll when gap > 2s.
final class SequentialAudioWindowReader {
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
        let previousPosition = file.framePosition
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
        } else if dstBuf.frameLength == 0 && file.framePosition == previousPosition {
            throw WorkerEngineError.audioLoadFailed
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

/// Anonymous unlinked 0600 temp-file writer + read-only mmap reader for Pass-1 -> Pass-2 16 kHz PCM handoff.
/// Immediately `unlink()`s the `mkstemp` path while keeping the open fd so ZERO disk files exist during or
/// after execution — even on crash or SIGKILL. Any I/O, ENOSPC, size-cap, or mmap error fails cleanly to `nil`,
/// letting Pass 2 fall back seamlessly to `SequentialAudioWindowReader`.
final class AnonymousMappedPCM16k {
    private var mappedBase: UnsafeMutableRawPointer?
    private var mappedByteLength: Int = 0
    let sampleCount: Int64

    init?(fd: Int32, sampleCount: Int64) {
        guard fd >= 0, sampleCount > 0 else {
            if fd >= 0 { Darwin.close(fd) }
            return nil
        }
        let maxInt = Int64(Int.max / MemoryLayout<Float>.size)
        guard sampleCount <= maxInt else {
            Darwin.close(fd)
            return nil
        }
        let byteLength = Int(sampleCount) * MemoryLayout<Float>.size
        let ptr = Darwin.mmap(nil, byteLength, PROT_READ, MAP_PRIVATE, fd, 0)
        // POSIX mmap retains the unlinked vnode reference; close the fd immediately.
        Darwin.close(fd)
        guard let ptr, ptr != MAP_FAILED else {
            return nil
        }
        _ = Darwin.madvise(ptr, byteLength, MADV_SEQUENTIAL)
        self.mappedBase = ptr
        self.mappedByteLength = byteLength
        self.sampleCount = sampleCount
    }

    func close() {
        if let base = mappedBase {
            _ = Darwin.munmap(base, mappedByteLength)
            mappedBase = nil
            mappedByteLength = 0
        }
    }

    deinit {
        close()
    }

    func readWindow(startMS: Int, endMS: Int) -> [Float] {
        guard let raw = mappedBase, endMS > startMS, startMS >= 0 else { return [] }
        let start64 = Int64(startMS)
        guard start64 <= sampleCount / 16 else { return [] }
        let wantStart = start64 * 16
        let (rawEnd, endOverflow) = Int64(endMS).multipliedReportingOverflow(by: 16)
        let wantEnd = endOverflow ? sampleCount : rawEnd
        let availStart = max(Int64(0), wantStart)
        let availEnd = min(sampleCount, wantEnd)
        guard availEnd > availStart else { return [] }
        let count = Int(availEnd - availStart)
        let floatBase = raw.assumingMemoryBound(to: Float.self).advanced(by: Int(availStart))
        return [Float](unsafeUninitializedCapacity: count) { dst, initializedCount in
            memcpy(dst.baseAddress!, floatBase, count * MemoryLayout<Float>.size)
            initializedCount = count
        }
    }
}

final class AnonymousPCM16kWriter {
    // Cap anonymous PCM scratch at 1 GiB (~4.66 hours @ 16 kHz Float32) to protect constrained disks.
    static let defaultMaxBytes: Int64 = 1024 * 1024 * 1024

    private var fd: Int32 = -1
    private(set) var sampleCount: Int64 = 0
    private var writtenBytes: Int64 = 0
    private let maxBytes: Int64
    private var failed = false

    var isActive: Bool { fd >= 0 && !failed }

    init?(directory: URL = URL(fileURLWithPath: NSTemporaryDirectory(), isDirectory: true),
          maxBytes: Int64 = AnonymousPCM16kWriter.defaultMaxBytes) {
        guard maxBytes >= Int64(MemoryLayout<Float>.size) else { return nil }
        let templatePath = directory.appendingPathComponent("vera-pcm16k-XXXXXX").path
        var tmpl = Array(templatePath.utf8CString)
        let opened = Darwin.mkstemp(&tmpl)
        guard opened >= 0 else { return nil }
        // Enforce 0600 permissions + FD_CLOEXEC and IMMEDIATELY unlink so zero files ever remain on disk.
        let createdPath = String(decoding: tmpl.prefix(while: { $0 != 0 }).map(UInt8.init(bitPattern:)), as: UTF8.self)
        let chmodRC = Darwin.fchmod(opened, 0o600)
        _ = Darwin.fcntl(opened, F_SETFD, FD_CLOEXEC)
        let unlinkRC = Darwin.unlink(createdPath)
        guard chmodRC == 0, unlinkRC == 0 else {
            Darwin.close(opened)
            return nil
        }
        self.fd = opened
        self.maxBytes = maxBytes
    }

    func append(_ samples: UnsafeBufferPointer<Float>) {
        guard isActive, !samples.isEmpty, let base = samples.baseAddress else { return }
        let (byteCount, byteOverflow) = Int64(samples.count).multipliedReportingOverflow(by: Int64(MemoryLayout<Float>.size))
        if byteOverflow || byteCount > maxBytes - writtenBytes {
            abort()
            return
        }
        var remaining = Int(byteCount)
        var cursor = UnsafeRawPointer(base)
        while remaining > 0 {
            let n = Darwin.write(fd, cursor, remaining)
            if n > 0 {
                remaining -= n
                cursor = cursor.advanced(by: n)
            } else if n < 0 && errno == EINTR {
                continue
            } else {
                abort()
                return
            }
        }
        writtenBytes += byteCount
        sampleCount += Int64(samples.count)
    }

    func finalizeForReading(simulateMapFailure: Bool = false) -> AnonymousMappedPCM16k? {
        guard isActive, sampleCount > 0 else {
            abort()
            return nil
        }
        let handoffFD = fd
        fd = -1
        if simulateMapFailure {
            Darwin.close(handoffFD)
            return nil
        }
        return AnonymousMappedPCM16k(fd: handoffFD, sampleCount: sampleCount)
    }

    func abort() {
        failed = true
        if fd >= 0 {
            Darwin.close(fd)
            fd = -1
        }
    }

    deinit {
        if fd >= 0 {
            Darwin.close(fd)
            fd = -1
        }
    }
}

private func loadMonoAudioWindow(_ url: URL, startMS: Int, endMS: Int) throws -> [Float] {
    let reader = try SequentialAudioWindowReader(url: url)
    return try reader.readWindow(startMS: startMS, endMS: endMS)
}

func decimate16kTo8k(_ samples16k: [Float]) -> [Float] {
    guard samples16k.count >= 2 else { return [] }
    let count = samples16k.count / 2
    var half: Float = 0.5
    return [Float](unsafeUninitializedCapacity: count) { dst, initializedCount in
        samples16k.withUnsafeBufferPointer { src in
            guard let s = src.baseAddress, let d = dst.baseAddress else { return }
            vDSP_vasm(s, 2, s.advanced(by: 1), 2, &half, d, 1, vDSP_Length(count))
        }
        initializedCount = count
    }
}

// Float rounding can move even one 10 ms frame across the two-second
// acceptance boundary. Widen before the vector reduction, not after it.
// A fixed-size scratch buffer also bounds memory for long audio slices.
private func sampleEnergy(_ samples: UnsafePointer<Float>, count: Int) -> Double {
    withUnsafeTemporaryAllocation(of: Double.self, capacity: 256) { scratch in
        var total = 0.0
        var offset = 0
        while offset < count {
            let n = min(scratch.count, count - offset)
            let workspace = scratch.baseAddress!
            vDSP_vspdp(samples.advanced(by: offset), 1, workspace, 1, vDSP_Length(n))
            var energy = 0.0
            vDSP_svesqD(workspace, 1, &energy, vDSP_Length(n))
            total += energy
            offset += n
        }
        return total
    }
}

/// Vectorized 100 ms (1,600-sample) step RMS accumulation across arbitrary streaming chunk boundaries.
func accumulateStepRMS16k(
    src: UnsafePointer<Float>,
    count: Int,
    stepEnergyAcc: inout Double,
    stepSampleCount: inout Int,
    into rmsSteps: inout [Float]
) {
    guard count > 0 else { return }
    var pos = 0
    if stepSampleCount > 0 {
        let take = min(1_600 - stepSampleCount, count)
        stepEnergyAcc += sampleEnergy(src, count: take)
        stepSampleCount += take
        pos += take
        if stepSampleCount == 1_600 {
            let rms = sqrt(stepEnergyAcc / 1_600.0)
            rmsSteps.append(rms.isFinite ? Float(rms) : 0)
            stepEnergyAcc = 0.0
            stepSampleCount = 0
        }
    }
    while pos + 1_600 <= count {
        let energy = sampleEnergy(src.advanced(by: pos), count: 1_600)
        let rms = Float(sqrt(energy / 1_600.0))
        rmsSteps.append(rms.isFinite ? rms : 0)
        pos += 1_600
    }
    let tail = count - pos
    if tail > 0 {
        stepEnergyAcc += sampleEnergy(src.advanced(by: pos), count: tail)
        stepSampleCount += tail
    }
}

/// Vectorized 2:1 boxcar decimation (`vDSP_vasm`) preserving exact odd-sample carry across streaming chunks.
func decimateChunk16kTo8k(
    src: UnsafePointer<Float>,
    count: Int,
    carryOddSample: inout Float?,
    into chunk8k: inout [Float],
    append: Bool = false
) {
    if !append { chunk8k.removeAll(keepingCapacity: true) }
    let outputStart = chunk8k.count
    guard count > 0 else { return }
    let firstOut: Float?
    let pairStart: Int
    if let carry = carryOddSample {
        firstOut = 0.5 * (carry + src[0])
        carryOddSample = nil
        pairStart = 1
    } else {
        firstOut = nil
        pairStart = 0
    }
    let pairCount = (count - pairStart) / 2
    let totalOut = (firstOut != nil ? 1 : 0) + pairCount
    if totalOut > 0 {
        chunk8k.append(contentsOf: repeatElement(Float(0), count: totalOut))
        chunk8k.withUnsafeMutableBufferPointer { dstBuf in
            guard let dst = dstBuf.baseAddress else { return }
            var outIdx = outputStart
            if let first = firstOut {
                dst[outIdx] = first
                outIdx += 1
            }
            if pairCount > 0 {
                var half: Float = 0.5
                let s = src.advanced(by: pairStart)
                vDSP_vasm(s, 2, s.advanced(by: 1), 2, &half, dst.advanced(by: outIdx), 1, vDSP_Length(pairCount))
            }
        }
    }
    let consumed = pairStart + pairCount * 2
    if consumed < count {
        carryOddSample = src[consumed]
    }
}

struct MaskWindowSummary {
    let activeSteps: Int
    let overlapSteps: Int
    let singleSpeakerSteps: Int
    let overlapFraction: Double
    let dominantSlot: Int? // 0..<10
    let dominantSlotSteps: Int
    let dominantSlotShare: Double
    let windowMasks: [UInt16]

    // A majority voice can be extracted from an alternating conversation, but
    // assigning the whole transcript to that voice would misattribute replies.
    // Use the same 10 smoothed 100ms solo steps required as evidence for
    // enrollment. A reply can be too short to embed but still disprove a single speaker.
    var hasSecondaryTurn: Bool {
        let minimumSteps = 10
        guard singleSpeakerSteps - dominantSlotSteps >= minimumSteps, let dominantSlot else { return false }
        var previous: UInt16 = 0
        var soloSteps = 0
        var quietSteps = 0
        for mask in windowMasks {
            // Bridge at most 500ms of silence within a reply, without counting it as speech.
            if mask == 0 {
                quietSteps += 1
                continue
            }
            if mask.nonzeroBitCount == 1 && mask.trailingZeroBitCount != dominantSlot {
                soloSteps = mask == previous && quietSteps <= 5 ? soloSteps + 1 : 1
                if soloSteps >= minimumSteps { return true }
            } else {
                soloSteps = 0
            }
            previous = mask
            quietSteps = 0
        }
        return false
    }

    static let empty = MaskWindowSummary(
        activeSteps: 0,
        overlapSteps: 0,
        singleSpeakerSteps: 0,
        overlapFraction: 0.0,
        dominantSlot: nil,
        dominantSlotSteps: 0,
        dominantSlotShare: 1.0,
        windowMasks: []
    )
}

func summarizeMaskWindow(smoothedMasks: [UInt16], loStep: Int, hiStep: Int) -> MaskWindowSummary {
    guard hiStep > loStep else { return .empty }
    var windowMasks: [UInt16] = []
    windowMasks.reserveCapacity(hiStep - loStep)
    var activeSteps = 0
    var overlapSteps = 0
    var slotCounts: [Int: Int] = [:]
    for step in loStep..<hiStep {
        let mask: UInt16 = (step >= 0 && step < smoothedMasks.count) ? smoothedMasks[step] : 0
        windowMasks.append(mask)
        let pop = mask.nonzeroBitCount
        if pop == 0 { continue }
        activeSteps += 1
        if pop >= 2 {
            overlapSteps += 1
        } else {
            let slot = mask.trailingZeroBitCount // 0-based (0..<10)
            slotCounts[slot, default: 0] += 1
        }
    }
    let singleSteps = activeSteps - overlapSteps
    let overlapFrac = activeSteps > 0 ? Double(overlapSteps) / Double(activeSteps) : 0.0
    let best = slotCounts.max { a, b in
        a.value != b.value ? a.value < b.value : a.key > b.key
    }
    let domSlot = best?.key
    let domSteps = best?.value ?? 0
    let domShare = singleSteps > 0 ? Double(domSteps) / Double(singleSteps) : 1.0
    return MaskWindowSummary(
        activeSteps: activeSteps,
        overlapSteps: overlapSteps,
        singleSpeakerSteps: singleSteps,
        overlapFraction: overlapFrac,
        dominantSlot: domSlot,
        dominantSlotSteps: domSteps,
        dominantSlotShare: domShare,
        windowMasks: windowMasks
    )
}

func computeSliceRMS(_ samples: ArraySlice<Float>) -> Double {
    guard !samples.isEmpty else { return 0.0 }
    let rms = samples.withUnsafeBufferPointer { buf -> Double in
        guard let ptr = buf.baseAddress else { return 0 }
        return sqrt(sampleEnergy(ptr, count: buf.count) / Double(buf.count))
    }
    return rms.isFinite ? rms : 0.0
}

func computeLockedSpeechThreshold(
    _ samples16k: ArraySlice<Float>,
    ambientNoiseRMS: Double?
) -> (speechRMS: Double, rawVoicedMS: Int, frameRMS: [Double], isFlatEnvelope: Bool) {
    guard !samples16k.isEmpty else { return (0.0090, 0, [], true) }
    let count = samples16k.count
    let frameCount = (count + 159) / 160
    var frameRMS = [Double](repeating: 0.0, count: frameCount)
    var frameLengths = [Int](repeating: 0, count: frameCount)
    var nonZeroRMS: [Double] = []
    nonZeroRMS.reserveCapacity(frameCount)

    samples16k.withUnsafeBufferPointer { buf in
        guard let ptr = buf.baseAddress else { return }
        var pos = 0
        var fIdx = 0
        while pos < count {
            let len = min(160, count - pos)
            let rms = sqrt(sampleEnergy(ptr.advanced(by: pos), count: len) / Double(len))
            let safeRMS = rms.isFinite ? rms : 0.0
            frameRMS[fIdx] = safeRMS
            frameLengths[fIdx] = len
            if safeRMS > 0.0 {
                nonZeroRMS.append(safeRMS)
            }
            pos += len
            fIdx += 1
        }
    }

    let windowP15: Double
    let windowP85: Double
    if nonZeroRMS.isEmpty {
        windowP15 = 0.0
        windowP85 = 0.0
    } else {
        let sorted = nonZeroRMS.sorted()
        let p15Idx = Int(Double(sorted.count - 1) * 0.15)
        let p85Idx = Int(Double(sorted.count - 1) * 0.85)
        windowP15 = sorted[p15Idx]
        windowP85 = sorted[p85Idx]
    }
    let isFlatEnvelope = nonZeroRMS.isEmpty || windowP85 < max(windowP15, 0.00001) * 1.45
    let effective = ambientNoiseRMS.map { min(windowP15, $0) } ?? windowP15
    let noiseRMS = min(0.0040, max(0.00015, effective))
    let speechRMS = max(0.0016, min(0.0090, noiseRMS * 3.0))

    var voicedSamples = 0
    for i in 0..<frameCount where frameRMS[i] >= speechRMS {
        voicedSamples += frameLengths[i]
    }
    return (speechRMS, voicedSamples * 1000 / 16_000, frameRMS, isFlatEnvelope)
}

func voicedDurationMS(_ samples16k: ArraySlice<Float>, speechRMS: Double) -> Int {
    guard !samples16k.isEmpty else { return 0 }
    let count = samples16k.count
    let thresholdSquared = speechRMS * speechRMS
    var voicedFrames = 0
    samples16k.withUnsafeBufferPointer { buf in
        guard let ptr = buf.baseAddress else { return }
        var pos = 0
        while pos < count {
            let len = min(160, count - pos)
            let meanSquare = sampleEnergy(ptr.advanced(by: pos), count: len) / Double(len)
            if meanSquare.isFinite && meanSquare >= thresholdSquared {
                voicedFrames += len
            }
            pos += len
        }
    }
    return voicedFrames * 1000 / 16_000
}

private func selectAndTaperDominantSteps(
    samples16k: ArraySlice<Float>,
    summary: MaskWindowSummary,
    speechRMS: Double,
    frameRMS: [Double],
    firstStepOffsetSamples: Int = 0
) -> [Float] {
    let totalSamples = samples16k.count
    guard totalSamples > 0 else { return [] }
    let base = samples16k.startIndex
    // Offline PCM starts at the exact segment timestamp. Masks start at the preceding 100 ms boundary.
    let stepCount = min(summary.windowMasks.count, (firstStepOffsetSamples + totalSamples + 1599) / 1600)
    guard stepCount > 0 else { return [] }

    let domMask: UInt16 = summary.dominantSlot.map { UInt16(1) << UInt16($0) } ?? 0
    let strictDomMode = summary.dominantSlotSteps >= 12 && domMask != 0

    var selectedSteps: [Int] = []
    selectedSteps.reserveCapacity(stepCount)
    for s in 0..<stepCount {
        let mask = summary.windowMasks[s]
        let maskAllowed: Bool
        let minVoicedSubframes: Int
        if strictDomMode {
            maskAllowed = (mask == domMask)
            minVoicedSubframes = 2
        } else {
            guard summary.overlapFraction < 0.35 else { continue }
            maskAllowed = (mask == 0 || (domMask != 0 && mask == domMask))
            minVoicedSubframes = 3
        }
        guard maskAllowed else { continue }
        let fLo = max(0, s * 1600 - firstStepOffsetSamples) / 160
        let fHi = min(frameRMS.count, ((s + 1) * 1600 - firstStepOffsetSamples + 159) / 160)
        guard fHi > fLo else { continue }
        var voicedSub = 0
        for f in fLo..<fHi where frameRMS[f] >= speechRMS {
            voicedSub += 1
        }
        if voicedSub >= minVoicedSubframes {
            selectedSteps.append(s)
        }
    }
    guard !selectedSteps.isEmpty else { return [] }

    let taperLen = 40 // 2.5 ms @ 16 kHz, zero samples dropped
    var out: [Float] = []
    out.reserveCapacity(selectedSteps.count * 1600)
    var runIdx = 0
    var hasPriorRun = false
    while runIdx < selectedSteps.count {
        let runStartStep = selectedSteps[runIdx]
        var runEndStep = runStartStep
        while runIdx + 1 < selectedSteps.count && selectedSteps[runIdx + 1] == runEndStep + 1 {
            runIdx += 1
            runEndStep = selectedSteps[runIdx]
        }
        let sampleLo = max(0, runStartStep * 1600 - firstStepOffsetSamples)
        let sampleHi = min(totalSamples, (runEndStep + 1) * 1600 - firstStepOffsetSamples)
        if sampleHi > sampleLo {
            var runSamples = Array(samples16k[(base + sampleLo)..<(base + sampleHi)])
            if hasPriorRun && out.count >= taperLen && runSamples.count >= taperLen {
                let leftBase = out.count - taperLen
                for i in 0..<taperLen {
                    let phase = Double.pi * Double(i + 1) / Double(taperLen + 1)
                    let fadeOut = Float(0.5 * (1.0 + cos(phase)))
                    let fadeIn = Float(0.5 * (1.0 - cos(phase)))
                    out[leftBase + i] *= fadeOut
                    runSamples[i] *= fadeIn
                }
            }
            out.append(contentsOf: runSamples)
            hasPriorRun = true
        }
        runIdx += 1
    }
    return out
}

// LS-EEND can reuse a slot after a pause. Before treating a row as one
// speaker, find stretches containing at least 1.5 s of voiced audio each,
// separated by at least 1 s below the same 10 ms RMS gate as compaction.
func separatedSpeechRanges(frameRMS: [Double], threshold: Double, samples: Int) -> [Range<Int>] {
    let frameSize = 160
    let minimumSpeech = 24_000
    let minimumPause = 16_000
    guard samples >= 2 * minimumSpeech + minimumPause else { return [] }
    var spans: [Range<Int>] = []
    var start = 0
    var end = 0
    var voiced = 0
    for i in frameRMS.indices where frameRMS[i] >= threshold {
        let lower = i * frameSize
        if lower - end >= minimumPause {
            if voiced >= minimumSpeech { spans.append(start..<end) }
            voiced = 0
        }
        if voiced == 0 { start = lower }
        end = min(samples, lower + frameSize)
        voiced += end - lower
    }
    if voiced >= minimumSpeech { spans.append(start..<end) }
    return spans.count > 1 ? spans : []
}

func compactDominantSpeech(
    samples16k: ArraySlice<Float>,
    summary: MaskWindowSummary,
    ambientNoiseRMS: Double?,
    firstStepOffsetSamples: Int = 0
) -> (samples: [Float], voicedMS: Int, enrollEligible: Bool, rejectedMultiSpeaker: Bool, separated: [Range<Int>]) {
    if (summary.singleSpeakerSteps >= 12 && summary.dominantSlotShare < 0.60) ||
       (summary.singleSpeakerSteps >= 6 && summary.dominantSlotSteps < 12 && summary.dominantSlotShare < 0.60) {
        return ([], 0, false, true, [])
    }
    let (lockedSpeechRMS, rawVoicedMS, frameRMS, isFlatEnvelope) = computeLockedSpeechThreshold(samples16k, ambientNoiseRMS: ambientNoiseRMS)
    if summary.activeSteps == 0 && isFlatEnvelope {
        return ([], 0, false, false, [])
    }
    var out = selectAndTaperDominantSteps(
        samples16k: samples16k,
        summary: summary,
        speechRMS: lockedSpeechRMS,
        frameRMS: frameRMS,
        firstStepOffsetSamples: firstStepOffsetSamples
    )
    var compactedVoiced = voicedDurationMS(out[...], speechRMS: lockedSpeechRMS)

    // Short (< 2.5 s) clean non-overlap raw fallback when step selection leaves < 1.5 s.
    if samples16k.count < 40_000 &&
       summary.overlapSteps == 0 &&
       (summary.singleSpeakerSteps == 0 || summary.dominantSlotShare >= 0.75) &&
       out.count < 24_000 &&
       rawVoicedMS >= 1_500 {
        out = Array(samples16k)
        compactedVoiced = rawVoicedMS
    }

    // Permanent .vsc enrollment eligibility requires positive LS-EEND single-speaker proof
    // across BOTH the full window and its first 10 seconds (matching enroll_profile's 10s cap).
    var enrollEligible = false
    if !summary.hasSecondaryTurn &&
       summary.overlapFraction < 0.25 &&
       summary.singleSpeakerSteps >= 10 &&
       summary.dominantSlotShare >= 0.75,
       let fullDomSlot = summary.dominantSlot {
        let prefixSteps = min(summary.windowMasks.count, firstStepOffsetSamples == 0 ? 100 : 101)
        let prefixSummary = summarizeMaskWindow(smoothedMasks: summary.windowMasks, loStep: 0, hiStep: prefixSteps)
        if prefixSummary.overlapFraction < 0.25 &&
           prefixSummary.singleSpeakerSteps >= 10 &&
           prefixSummary.dominantSlot == fullDomSlot &&
           prefixSummary.dominantSlotShare >= 0.75 {
            let prefixCount: Int
            let prefixVoiced: Int
            if samples16k.count <= 160_000 {
                prefixCount = out.count
                prefixVoiced = compactedVoiced
            } else {
                let prefixSlice = samples16k.prefix(160_000)
                let (pSpeechRMS, _, pFrameRMS, _) = computeLockedSpeechThreshold(prefixSlice, ambientNoiseRMS: ambientNoiseRMS)
                let pOut = selectAndTaperDominantSteps(
                    samples16k: prefixSlice,
                    summary: prefixSummary,
                    speechRMS: pSpeechRMS,
                    frameRMS: pFrameRMS,
                    firstStepOffsetSamples: firstStepOffsetSamples
                )
                prefixCount = pOut.count
                prefixVoiced = voicedDurationMS(pOut[...], speechRMS: pSpeechRMS)
            }
            if prefixCount >= 32_000 && prefixVoiced >= 2_000 {
                enrollEligible = true
            }
        }
    }

    let ranges = separatedSpeechRanges(
        frameRMS: frameRMS, threshold: lockedSpeechRMS, samples: samples16k.count
    )
    return (out, compactedVoiced, enrollEligible, false, ranges)
}

private func normalizeVector(_ v: [Float]) -> [Float]? {
    guard !v.isEmpty, v.allSatisfy(\.isFinite) else { return nil }
    var sq: Float = 0
    vDSP_svesq(v, 1, &sq, vDSP_Length(v.count))
    let norm = sqrt(Double(sq))
    guard norm.isFinite && norm > 1e-8 else { return nil }
    var inv = Float(1.0 / norm)
    var out = [Float](repeating: 0, count: v.count)
    vDSP_vsmul(v, 1, &inv, &out, 1, vDSP_Length(v.count))
    return out
}

private func cosineSimilarity(_ a: [Float], _ b: [Float]) -> Double {
    guard a.count == b.count else { return -1.0 }
    if a.isEmpty { return 0.0 }
    var dot: Float = 0
    vDSP_dotpr(a, 1, b, 1, &dot, vDSP_Length(a.count))
    return Double(dot)
}

// A high similarity with a middle voice does not imply that the first and
// last voices match. Compare every pair in the row, embedding each span once.
private func separatedVoicesConflict(
    _ ranges: [Range<Int>], embedding: (Range<Int>) throws -> [Float]
) rethrows -> Bool {
    guard ranges.count > 1 else { return false }
    var prior: [[Float]] = []
    for range in ranges {
        let vector = try embedding(range)
        if prior.contains(where: { cosineSimilarity($0, vector) < OfflineSpeakerClusterer.defaultThreshold }) {
            return true
        }
        prior.append(vector)
    }
    return false
}

private final class Community1Embedder {
    private let fbank: MLModel?
    private let emb: MLModel
    private let cleanupFBank: () -> Void
    private let cleanupEmb: () -> Void
    private let audioArr: MLMultiArray?
    private let selectedArr: MLMultiArray
    private let weightsArr: MLMultiArray
    private let maxSamples: Int
    private let fProvider: MLDictionaryFeatureProvider?
    private let eProvider: MLDictionaryFeatureProvider
    private let analyticalFBank: AnalyticalFBank?
    private var fbankScratch: AnalyticalFBank.Scratch

    var usesAnalyticalFBank: Bool { analyticalFBank != nil }

    init(modelDir: URL) throws {
        let useCoreMLFBank = ProcessInfo.processInfo.environment["VERA_SPEAKER_COREML_FBANK"] == "1"
        var loadedFBank: (model: MLModel, cleanup: () -> Void)? = nil
        if useCoreMLFBank {
            loadedFBank = try SpeakerPinnedCoreML.loadIsolated(
                modelDir.appendingPathComponent("FBank.mlmodelc", isDirectory: true),
                files: SpeakerModelManifest.fbankFiles
            )
        }
        do {
            let e = try SpeakerPinnedCoreML.loadIsolated(
                modelDir.appendingPathComponent("Embedding.mlmodelc", isDirectory: true),
                files: SpeakerModelManifest.embeddingFiles
            )
            guard let cSel = e.model.modelDescription.inputDescriptionsByName["fbank_features"]?.multiArrayConstraint,
                  let cW = e.model.modelDescription.inputDescriptionsByName["weights"]?.multiArrayConstraint else {
                e.cleanup()
                throw WorkerEngineError.modelUnavailable
            }
            let sArr = try MLMultiArray(shape: cSel.shape, dataType: cSel.dataType)
            let wArr = try MLMultiArray(shape: cW.shape, dataType: cW.dataType)
            if wArr.dataType == .float32 && MultiArrayFastIO.isContiguous(wArr) {
                let wPtr = wArr.dataPointer.assumingMemoryBound(to: Float.self)
                for i in 0..<wArr.count { wPtr[i] = 1.0 }
            } else {
                for i in 0..<wArr.count { wArr[i] = 1 }
            }

            if let f = loadedFBank {
                guard let cAudio = f.model.modelDescription.inputDescriptionsByName["audio"]?.multiArrayConstraint else {
                    e.cleanup()
                    throw WorkerEngineError.modelUnavailable
                }
                let aArr = try MLMultiArray(shape: cAudio.shape, dataType: cAudio.dataType)
                self.fbank = f.model
                self.cleanupFBank = f.cleanup
                self.audioArr = aArr
                self.maxSamples = cAudio.shape.map(\.intValue).reduce(1, *)
                self.fProvider = try MLDictionaryFeatureProvider(dictionary: [
                    "audio": MLFeatureValue(multiArray: aArr),
                ])
                self.analyticalFBank = nil
            } else {
                self.fbank = nil
                self.cleanupFBank = {}
                self.audioArr = nil
                self.maxSamples = AnalyticalFBank.windowSamples
                self.fProvider = nil
                self.analyticalFBank = AnalyticalFBank.shared
            }

            self.emb = e.model
            self.cleanupEmb = e.cleanup
            self.selectedArr = sArr
            self.weightsArr = wArr
            self.eProvider = try MLDictionaryFeatureProvider(dictionary: [
                "fbank_features": MLFeatureValue(multiArray: sArr),
                "weights": MLFeatureValue(multiArray: wArr),
            ])
            self.fbankScratch = AnalyticalFBank.Scratch()
        } catch {
            loadedFBank?.cleanup()
            throw error
        }
    }

    deinit {
        cleanupFBank()
        cleanupEmb()
    }

    // These vectors never enter a cluster or profile.
    func differentSpeakers(in samples: ArraySlice<Float>, ranges: [Range<Int>]) throws -> Bool {
        try separatedVoicesConflict(ranges) { range in
            let lower = samples.startIndex + range.lowerBound
            return try extract(samples16k: samples[lower..<(lower + range.count)])
        }
    }

    func extract(samples16k: ArraySlice<Float>) throws -> [Float] {
        guard !samples16k.isEmpty else { throw WorkerEngineError.audioLoadFailed }
        if let analyticalFBank {
            analyticalFBank.computeFeatures(samples16k: samples16k, scratch: &fbankScratch, into: selectedArr)
            return try runEmbeddingPrediction()
        }
        guard let fbank, let audioArr, let fProvider else {
            throw WorkerEngineError.modelUnavailable
        }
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
            return MultiArrayFastIO.readFloats(eOut, count: 256)
        }
        guard let norm = normalizeVector(raw) else { throw WorkerEngineError.modelUnavailable }
        return norm
    }

    /// Runs strictly `batch=1` ANE `Embedding.mlmodelc` inference on precomputed `[80, 998]` FBank features.
    func extract(precomputedFBank features: [Float]) throws -> [Float] {
        guard features.count == AnalyticalFBank.featureCount else {
            throw WorkerEngineError.modelUnavailable
        }
        if selectedArr.dataType == .float32 && selectedArr.count >= features.count && MultiArrayFastIO.isContiguous(selectedArr) {
            let dst = selectedArr.dataPointer.assumingMemoryBound(to: Float.self)
            features.withUnsafeBufferPointer { src in
                if let base = src.baseAddress {
                    memcpy(dst, base, features.count * MemoryLayout<Float>.size)
                }
            }
        } else {
            for i in 0..<min(features.count, selectedArr.count) {
                selectedArr[i] = NSNumber(value: features[i])
            }
        }
        return try runEmbeddingPrediction()
    }

    private func runEmbeddingPrediction() throws -> [Float] {
        let raw: [Float] = try autoreleasepool {
            guard let eOut = try emb.prediction(from: eProvider).featureValue(for: "embedding")?.multiArrayValue,
                  eOut.count == 256 else {
                throw WorkerEngineError.modelUnavailable
            }
            return MultiArrayFastIO.readFloats(eOut, count: 256)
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

/// 128-byte (multiple of 64-byte) aligned Float32 scratch buffer via `posix_memalign`.
/// Guarantees Apple Silicon `vDSP_fft_zrip` and AMX `cblas_sgemm` take identical SIMD paths across threads.
private final class AlignedFloatBuffer {
    let pointer: UnsafeMutablePointer<Float>
    let count: Int

    init(count: Int, alignment: Int = 128) throws {
        precondition(count > 0 && alignment >= 64 && (alignment & (alignment - 1)) == 0)
        var raw: UnsafeMutableRawPointer? = nil
        let bytes = count * MemoryLayout<Float>.stride
        let rc = posix_memalign(&raw, alignment, bytes)
        guard rc == 0, let base = raw else {
            throw WorkerEngineError.modelUnavailable
        }
        memset(base, 0, bytes)
        self.pointer = base.assumingMemoryBound(to: Float.self)
        self.count = count
    }

    deinit {
        free(pointer)
    }
}

/// Vectorized LS-EEND 23-band log10 Mel frontend using 1024-pt real FFT (`vDSP_fft_zrip` on 128-byte aligned
/// scratch buffers) + batched 64-byte row-aligned AMX `cblas_sgemm` + `vvlog10f`, preserving exact causal `mean`.
final class LSEENDMelDSP: LSEENDMelFrameProcessor {
    static let melBatchCap = 512
    // Pad 513 spectrum bins to 528 floats (2,112 bytes = 33 * 64B) so every row in powerMat & flatFilter is 64B aligned.
    private static let spectrumRowStride = 528
    private let fft: FFTSetup
    private let windowBuf: AlignedFloatBuffer     // 200 floats
    private let flatFilterBuf: AlignedFloatBuffer // 23 x 528 row-major (bins 513..<528 zeroed)
    private let windowedBuf: AlignedFloatBuffer   // 200 floats
    private let fftRealBuf: AlignedFloatBuffer    // 512 floats (N/2 for 1024-pt real FFT)
    private let fftImagBuf: AlignedFloatBuffer    // 512 floats
    private let powerMatBuf: AlignedFloatBuffer   // [melBatchCap, 528] row-major
    private let melMatBuf: AlignedFloatBuffer     // [melBatchCap, 23] row-major

    init() throws {
        guard let fft = vDSP_create_fftsetup(10, FFTRadix(kFFTRadix2)) else {
            throw WorkerEngineError.modelUnavailable
        }
        do {
            let win = try AlignedFloatBuffer(count: 200)
            for n in 0..<200 {
                win.pointer[n] = 0.5 - 0.5 * cos(2 * Float.pi * Float(n) / 200)
            }
            func hz(_ mel: Double) -> Double { mel < 15 ? mel * (200 / 3) : 1000 * exp(log(6.4) / 27 * (mel - 15)) }
            let maxMel = 15 + log(4) / (log(6.4) / 27)
            let nodes = (0..<25).map { hz(maxMel * Double($0) / 24) }
            let filt = try AlignedFloatBuffer(count: 23 * Self.spectrumRowStride)
            for i in 0..<23 {
                let rowBase = i * Self.spectrumRowStride
                for bin in 0...512 {
                    let f = Double(bin) * 8000 / 1024
                    let a = (f - nodes[i]) / (nodes[i + 1] - nodes[i])
                    let b = (nodes[i + 2] - f) / (nodes[i + 2] - nodes[i + 1])
                    filt.pointer[rowBase + bin] = Float(max(0, min(a, b)) * 2 / (nodes[i + 2] - nodes[i]))
                }
            }
            self.windowBuf = win
            self.flatFilterBuf = filt
            self.windowedBuf = try AlignedFloatBuffer(count: 200)
            self.fftRealBuf = try AlignedFloatBuffer(count: 512)
            self.fftImagBuf = try AlignedFloatBuffer(count: 512)
            self.powerMatBuf = try AlignedFloatBuffer(count: Self.melBatchCap * Self.spectrumRowStride)
            self.melMatBuf = try AlignedFloatBuffer(count: Self.melBatchCap * 23)
            self.fft = fft
        } catch {
            vDSP_destroy_fftsetup(fft)
            throw error
        }
    }

    deinit {
        vDSP_destroy_fftsetup(fft)
    }

    var is64ByteAligned: Bool {
        (UInt(bitPattern: windowedBuf.pointer) % 64 == 0) &&
        (UInt(bitPattern: fftRealBuf.pointer) % 64 == 0) &&
        (UInt(bitPattern: fftImagBuf.pointer) % 64 == 0) &&
        (UInt(bitPattern: powerMatBuf.pointer) % 64 == 0) &&
        (UInt(bitPattern: melMatBuf.pointer) % 64 == 0)
    }

    /// Computes `frameCount` consecutive 23-band causal CMVN log10-mel frames starting at `pcm[pcmHead...]`
    /// (hop = 80, frame = 200), updating `mean` & `processedMels` with exact causal parity and appending to `mels`.
    func appendMelFrames(
        fromPCM pcm: [Float],
        pcmHead: Int,
        frameCount: Int,
        mean: inout [Float],
        processedMels: inout Int,
        into mels: inout [Float]
    ) {
        guard frameCount > 0 else { return }
        precondition(pcmHead >= 0, "LSEENDMelDSP.appendMelFrames: negative pcmHead \(pcmHead)")
        precondition(mean.count >= 23, "LSEENDMelDSP.appendMelFrames: mean.count (\(mean.count)) < 23")
        let (hopSpan, hopOverflow) = (frameCount - 1).multipliedReportingOverflow(by: 80)
        let (neededFromHead, frameOverflow) = hopSpan.addingReportingOverflow(200)
        let (requiredEnd, endOverflow) = pcmHead.addingReportingOverflow(neededFromHead)
        precondition(
            !hopOverflow && !frameOverflow && !endOverflow && requiredEnd <= pcm.count,
            "LSEENDMelDSP.appendMelFrames: pcm bounds exceeded (pcmHead=\(pcmHead), frameCount=\(frameCount), pcm.count=\(pcm.count))"
        )
        let oldCount = mels.count
        mels.append(contentsOf: repeatElement(Float(0), count: frameCount * 23))

        let winPtr = windowBuf.pointer
        let filtPtr = flatFilterBuf.pointer
        let windowedPtr = windowedBuf.pointer
        let rPtr = fftRealBuf.pointer
        let iPtr = fftImagBuf.pointer
        let powerPtr = powerMatBuf.pointer
        let melPtr = melMatBuf.pointer
        let zeroTailBytes = 412 * MemoryLayout<Float>.size
        let rowStride = Self.spectrumRowStride

        pcm.withUnsafeBufferPointer { pcmBuf in
            mels.withUnsafeMutableBufferPointer { melsBuf in
                mean.withUnsafeMutableBufferPointer { meanBuf in
                    guard let pcmBase = pcmBuf.baseAddress,
                          let mOutBase = melsBuf.baseAddress?.advanced(by: oldCount),
                          let meanPtr = meanBuf.baseAddress else { return }

                    var split = DSPSplitComplex(realp: rPtr, imagp: iPtr)
                    var done = 0
                    while done < frameCount {
                        let batch = min(frameCount - done, Self.melBatchCap)
                        for t in 0..<batch {
                            let frameStart = pcmBase.advanced(by: pcmHead + (done + t) * 80)
                            vDSP_vmul(frameStart, 1, winPtr, 1, windowedPtr, 1, 200)
                            // Power spectrum |X[k]|^2 is invariant to circular time shift (412 -> 0).
                            windowedPtr.withMemoryRebound(to: DSPComplex.self, capacity: 100) { cPtr in
                                vDSP_ctoz(cPtr, 2, &split, 1, 100)
                            }
                            memset(rPtr.advanced(by: 100), 0, zeroTailBytes)
                            memset(iPtr.advanced(by: 100), 0, zeroTailBytes)
                            vDSP_fft_zrip(fft, &split, 1, 10, FFTDirection(kFFTDirection_Forward))
                            let rowPtr = powerPtr.advanced(by: t * rowStride)
                            let dcVal = rPtr[0]
                            let nyqVal = iPtr[0]
                            vDSP_zvmags(&split, 1, rowPtr, 1, 512)
                            rowPtr[0] = dcVal * dcVal
                            rowPtr[512] = nyqVal * nyqVal
                        }

                        // Batched AMX GEMM: [batch, 528] * [23, 528]^T -> [batch, 23] with 0.25 real-FFT scale.
                        cblas_sgemm(
                            CblasRowMajor,
                            CblasNoTrans,
                            CblasTrans,
                            Int32(batch),
                            23,
                            Int32(rowStride),
                            0.25,
                            powerPtr,
                            Int32(rowStride),
                            filtPtr,
                            Int32(rowStride),
                            0.0,
                            melPtr,
                            23
                        )

                        var floorVal: Float = 1e-10
                        let totalElems = batch * 23
                        vDSP_vthr(melPtr, 1, &floorVal, melPtr, 1, vDSP_Length(totalElems))
                        var logCount = Int32(totalElems)
                        vvlog10f(melPtr, melPtr, &logCount)

                        for t in 0..<batch {
                            processedMels += 1
                            let invN = 1.0 / Float(processedMels)
                            let rowIn = melPtr.advanced(by: t * 23)
                            let rowOut = mOutBase.advanced(by: (done + t) * 23)
                            for bandIdx in 0..<23 {
                                let rawVal = rowIn[bandIdx]
                                let val: Float = rawVal.isFinite ? rawVal : -10.0
                                let updated = meanPtr[bandIdx] + (val - meanPtr[bandIdx]) * invN
                                meanPtr[bandIdx] = updated
                                rowOut[bandIdx] = val - updated
                            }
                        }
                        done += batch
                    }
                }
            }
        }
    }
}

final class ProductionLSEEND {
    enum ExecutionMode {
        case liveStreaming
        case offlineBatch
    }

    private var makeCPUFallback: (() throws -> any LSEENDRunner)?
    private var nativeRunner: (any LSEENDRunner)?
    private var model: MLModel?
    private var cleanup: () -> Void = {}
    private let melFrontend: LSEENDMelFrontend
    private let stateNames = ["enc_ret_kv", "enc_ret_scale", "enc_conv_cache", "dec_ret_kv", "dec_ret_scale", "top_buffer"]

    // Ping-pong pre-allocated state banks + zero-copy MLPredictionOptions.outputBackings (CoreML fallback only).
    private var frameArr: MLMultiArray?
    private var ingestArr: MLMultiArray?
    private var decodeArr: MLMultiArray?
    private var logitsOut: MLMultiArray?
    private var bankA: [String: MLMultiArray] = [:]
    private var bankB: [String: MLMultiArray] = [:]
    private var providerA: StaticFeatureProvider?
    private var providerB: StaticFeatureProvider?
    private var optionsAB: MLPredictionOptions?
    private var optionsBA: MLPredictionOptions?
    private var parity = 0
    private var modelSteps = 0

    // Reusable batch feature staging buffer for native runners (zero per-push heap churn).
    private var batchFeaturesScratch: [Float] = []
    private var batchDecodeScratch: [Bool] = []

    init(nativeRunner: any LSEENDRunner, makeCPUFallback: (() throws -> any LSEENDRunner)? = nil) throws {
        guard let frontend = LSEENDMelFrontend() else { throw WorkerEngineError.modelUnavailable }
        self.melFrontend = frontend
        self.nativeRunner = nativeRunner
        self.makeCPUFallback = makeCPUFallback
        try reset()
    }

    init(
        modelDir: URL,
        executionMode: ExecutionMode = .liveStreaming,
        computeUnits: MLComputeUnits = .cpuOnly
    ) throws {
        let bundleURL = modelDir.appendingPathComponent("ls_eend_dih3_step.mlmodelc", isDirectory: true)
        let pref = LSEENDBackendPreference.fromEnvironment()
        var loadedNative: (any LSEENDRunner)? = nil

        if pref != .coreml {
            let constructed: (any LSEENDRunner)? = autoreleasepool {
                guard let weightPack = try? LSEENDWeightPack.load(fromBundle: bundleURL, verifyManifest: true) else {
                    return nil
                }
                switch pref {
                case .auto:
                    switch executionMode {
                    case .offlineBatch:
                        return (try? MetalLSEENDRunner(weights: weightPack, maxBatchSize: 256, precision: .fp32))
                            ?? AccelerateLSEENDRunner(weights: weightPack, maxBatchSize: 128)
                    case .liveStreaming:
                        return AccelerateLSEENDRunner(weights: weightPack, maxBatchSize: 128)
                    }
                case .accelerate:
                    return AccelerateLSEENDRunner(weights: weightPack, maxBatchSize: 128)
                case .metal:
                    return (try? MetalLSEENDRunner(weights: weightPack, maxBatchSize: 256, precision: .fp32))
                        ?? AccelerateLSEENDRunner(weights: weightPack, maxBatchSize: 128)
                case .metalFP16:
                    return (try? MetalLSEENDRunner(weights: weightPack, maxBatchSize: 256, precision: .fp16WithFP32State))
                        ?? AccelerateLSEENDRunner(weights: weightPack, maxBatchSize: 128)
                case .coreml:
                    return nil
                }
            }
            loadedNative = constructed
            malloc_zone_pressure_relief(nil, 0)
        }

        // Live packets use the aligned single-worker DSP. Offline native batches can parallelize FFTs.
        let alignedDSP = executionMode == .liveStreaming || loadedNative == nil
        guard let frontend = LSEENDMelFrontend(frameProcessor: alignedDSP ? try LSEENDMelDSP() : nil) else {
            throw WorkerEngineError.modelUnavailable
        }
        self.melFrontend = frontend
        if let loadedNative {
            self.nativeRunner = loadedNative
            if loadedNative is MetalLSEENDRunner {
                self.makeCPUFallback = {
                    let verified = try LSEENDWeightPack.load(fromBundle: bundleURL, verifyManifest: true)
                    return AccelerateLSEENDRunner(weights: verified, maxBatchSize: 128)
                }
            }
            try reset()
            return
        }

        // CoreML fallback path (.cpuOnly + ping-pong outputBackings).
        let envCU = ProcessInfo.processInfo.environment["VERA_LSEEND_COMPUTE_UNITS"]
        let resolvedUnits: MLComputeUnits = (envCU == "ane") ? .cpuAndNeuralEngine : computeUnits
        let loaded = try SpeakerPinnedCoreML.loadIsolated(
            bundleURL,
            files: SpeakerModelManifest.lseendFiles,
            computeUnits: resolvedUnits
        )
        self.model = loaded.model
        self.cleanup = loaded.cleanup
        try allocateBuffers()
        try reset()
    }

    deinit {
        cleanup()
    }

    private func allocateBuffers() throws {
        guard let model else { throw WorkerEngineError.modelUnavailable }
        let inDescs = model.modelDescription.inputDescriptionsByName
        let outDescs = model.modelDescription.outputDescriptionsByName
        guard let cFrame = inDescs["frame"]?.multiArrayConstraint,
              let cIngest = inDescs["ingest"]?.multiArrayConstraint,
              let cDecode = inDescs["decode"]?.multiArrayConstraint,
              let cLogits = outDescs["full_logits"]?.multiArrayConstraint else {
            throw WorkerEngineError.modelUnavailable
        }
        let fArr = try MLMultiArray(shape: cFrame.shape, dataType: cFrame.dataType)
        let iArr = try MLMultiArray(shape: cIngest.shape, dataType: cIngest.dataType)
        let dArr = try MLMultiArray(shape: cDecode.shape, dataType: cDecode.dataType)
        let lOut = try MLMultiArray(shape: cLogits.shape, dataType: cLogits.dataType)
        frameArr = fArr
        ingestArr = iArr
        decodeArr = dArr
        logitsOut = lOut

        var aBank: [String: MLMultiArray] = [:]
        var bBank: [String: MLMultiArray] = [:]
        var aFeat: [String: MLFeatureValue] = [
            "frame": MLFeatureValue(multiArray: fArr),
            "ingest": MLFeatureValue(multiArray: iArr),
            "decode": MLFeatureValue(multiArray: dArr),
        ]
        var bFeat = aFeat
        var backAB: [String: Any] = ["full_logits": lOut]
        var backBA: [String: Any] = ["full_logits": lOut]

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
        melFrontend.reset()
        modelSteps = 0
        parity = 0
        if let nativeRunner {
            nativeRunner.reset()
            return
        }
        if let f = frameArr { MultiArrayFastIO.zero(f) }
        if let i = ingestArr { MultiArrayFastIO.zero(i) }
        if let d = decodeArr { MultiArrayFastIO.zero(d) }
        if let l = logitsOut { MultiArrayFastIO.zero(l) }
        for name in stateNames {
            if let a = bankA[name] { MultiArrayFastIO.zero(a) }
            if let b = bankB[name] { MultiArrayFastIO.zero(b) }
        }
    }

    /// Push 8 kHz mono samples (arbitrary length) and return 10 Hz slot bitmasks (bit k = speaker slot k+1).
    func push(_ samples8k: [Float]) throws -> [UInt16] {
        melFrontend.appendPCMAndCompute(samples8k, compactPCM: true)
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
        let availPCM = melFrontend.availablePCMCount
        let maxMelFrames = (availPCM + 8_000 >= 200) ? ((availPCM + 8_000 - 200) / 80 + 1) : 0
        let availMels = melFrontend.availableMelFrames
        let totalMels = availMels + maxMelFrames
        let maxPossibleSteps = (totalMels >= 15) ? ((totalMels - 15) / 10 + 1) : 0
        guard maxPossibleSteps > 0 else { return [] }

        let warmupNeeded = max(0, 9 - modelSteps)
        let stepsToRun = min(warmupNeeded + min(maxSteps, maxPossibleSteps), maxPossibleSteps)
        let expectedEmitted = stepsToRun - warmupNeeded
        guard expectedEmitted > 0 else { return [] }

        let neededTotalMels = 15 + (stepsToRun - 1) * 10
        let neededNewMels = max(0, neededTotalMels - availMels)
        let neededZeros: Int
        if neededNewMels > 0 {
            let requiredPCM = (neededNewMels - 1) * 80 + 200
            neededZeros = max(0, requiredPCM - availPCM)
        } else {
            neededZeros = 0
        }

        let melCheckpoint = melFrontend.checkpointForPeek()
        let savedModelSteps = modelSteps
        let savedParity = parity
        let savedRunner = nativeRunner
        let savedNativeState = savedRunner?.snapshotState()

        var savedActiveBank: [String: SavedTensor]? = nil
        if nativeRunner == nil && stepsToRun >= 2 {
            let activeBank = (savedParity == 0) ? bankA : bankB
            var snap: [String: SavedTensor] = [:]
            snap.reserveCapacity(stateNames.count)
            for name in stateNames {
                if let t = activeBank[name] { snap[name] = Self.snapshotTensor(t) }
            }
            savedActiveBank = snap
        }

        defer {
            melFrontend.rollbackPeek(melCheckpoint)
            modelSteps = savedModelSteps
            parity = savedParity
            if let savedNativeState, let savedRunner {
                nativeRunner = savedRunner
                savedRunner.restoreState(savedNativeState)
            }
            if let savedActiveBank {
                let activeBank = (savedParity == 0) ? bankA : bankB
                for name in stateNames {
                    if let s = savedActiveBank[name], let t = activeBank[name] {
                        Self.restoreTensor(s, into: t)
                    }
                }
            }
        }

        melFrontend.appendZeroPCMAndCompute(zeroCount: neededZeros, exactNewFrames: neededNewMels)
        let masks = (try? stepAvailable(maxSteps: stepsToRun, compactMels: false)) ?? []
        return Array(masks.prefix(maxSteps))
    }

    private func runNativeWithFallback(
        runner: any LSEENDRunner,
        features: [Float],
        steps: Int,
        decodeFlags: [Bool]
    ) throws -> [Float] {
        do {
            return try runner.stepBatch(features: features, steps: steps, decodeFlags: decodeFlags)
        } catch let failure as LSEENDNativeError {
            switch failure {
            case .nonFiniteOutput, .metalUnavailable: break
            default: throw failure
            }
            guard let makeCPUFallback, !(runner is AccelerateLSEENDRunner) else { throw failure }
            // Metal rolls back the failing batch. Only switch runners once the exact same batch succeeds.
            let cpuFallback = try makeCPUFallback()
            cpuFallback.restoreState(runner.snapshotState())
            let output = try cpuFallback.stepBatch(features: features, steps: steps, decodeFlags: decodeFlags)
            self.nativeRunner = cpuFallback
            return output
        }
    }

    private func stepAvailable(maxSteps: Int = Int.max, compactMels: Bool = true) throws -> [UInt16] {
        let availMels = melFrontend.availableMelFrames
        guard availMels >= 15, maxSteps > 0 else { return [] }
        let totalSteps = min(maxSteps, (availMels - 15) / 10 + 1)

        if let runner = nativeRunner {
            var masks: [UInt16] = []
            masks.reserveCapacity(totalSteps)
            var done = 0
            while done < totalSteps {
                let activeRunner = self.nativeRunner ?? runner
                let chunk = min(activeRunner.maxBatchSize, totalSteps - done)
                let featCount = chunk * LSEENDConstants.inputDim
                if batchFeaturesScratch.count < featCount {
                    batchFeaturesScratch = [Float](repeating: 0, count: featCount)
                }
                batchDecodeScratch.removeAll(keepingCapacity: true)
                batchDecodeScratch.reserveCapacity(chunk)

                melFrontend.mels.withUnsafeBufferPointer { mBuf in
                    batchFeaturesScratch.withUnsafeMutableBufferPointer { fBuf in
                        guard let mPtr = mBuf.baseAddress, let fPtr = fBuf.baseAddress else { return }
                        for s in 0..<chunk {
                            let srcOff = (melFrontend.melHeadFrames + s * 10) * 23
                            memcpy(
                                fPtr.advanced(by: s * LSEENDConstants.inputDim),
                                mPtr.advanced(by: srcOff),
                                LSEENDConstants.inputDim * MemoryLayout<Float>.size
                            )
                            batchDecodeScratch.append((modelSteps + s) >= 9)
                        }
                    }
                }

                let logits = try runNativeWithFallback(
                    runner: activeRunner,
                    features: batchFeaturesScratch,
                    steps: chunk,
                    decodeFlags: batchDecodeScratch
                )
                for s in 0..<chunk where batchDecodeScratch[s] {
                    let rowBase = s * LSEENDConstants.numSlots
                    var mask: UInt16 = 0
                    for slot in 1...10 {
                        if logits[rowBase + slot] > 0.0 {
                            mask |= (1 << UInt16(slot - 1))
                        }
                    }
                    masks.append(mask)
                }
                melFrontend.advanceMelHead(byFrames: chunk * 10, compact: compactMels)
                modelSteps += chunk
                done += chunk
            }
            return masks
        }

        // Legacy CoreML .cpuOnly fallback path
        var masks: [UInt16] = []
        guard let model, let flat = frameArr, let ingest = ingestArr, let decode = decodeArr, let logits = logitsOut,
              let providerA, let providerB, let optionsAB, let optionsBA else {
            throw WorkerEngineError.modelUnavailable
        }
        let flatIsFloat32Contig = (flat.dataType == .float32 && MultiArrayFastIO.isContiguous(flat) && flat.count >= 345)
        let flatPtr = flatIsFloat32Contig ? flat.dataPointer.assumingMemoryBound(to: Float.self) : nil
        let logitsIsFloat32Contig = (logits.dataType == .float32 && MultiArrayFastIO.isContiguous(logits) && logits.count >= 12)
        let logitsPtr = logitsIsFloat32Contig ? logits.dataPointer.assumingMemoryBound(to: Float.self) : nil

        var executedSteps = 0
        while executedSteps < totalSteps {
            try autoreleasepool {
                let baseFloatOffset = melFrontend.melHeadFrames * 23
                if let flatPtr {
                    _ = melFrontend.mels.withUnsafeBufferPointer { buf in
                        memcpy(flatPtr, buf.baseAddress!.advanced(by: baseFloatOffset), 345 * MemoryLayout<Float>.size)
                    }
                } else {
                    for i in 0..<345 {
                        flat[i] = NSNumber(value: melFrontend.mels[baseFloatOffset + i])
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
                melFrontend.advanceMelHead(byFrames: 10, compact: false)
                modelSteps += 1
                executedSteps += 1
            }
        }
        if compactMels {
            melFrontend.advanceMelHead(byFrames: 0, compact: true)
        }
        return masks
    }

    /// Bit-parallel 3-input majority across 10 speaker slots (true iff >= 2 of 3 bits set).
    @inline(__always)
    static func maj3(_ a: UInt16, _ b: UInt16, _ c: UInt16) -> UInt16 {
        ((a & b) | (c & (a | b))) & 0x03FF
    }

    /// Bit-parallel 5-input majority across 10 speaker slots (true iff >= 3 of 5 bits set).
    /// Also computes exact >= 3 of 4 when `e == 0`.
    @inline(__always)
    static func maj5(_ a: UInt16, _ b: UInt16, _ c: UInt16, _ d: UInt16, _ e: UInt16) -> UInt16 {
        let ab = a & b
        let aOrb = a | b
        let abc1 = aOrb | c
        let abc2 = ab | (c & aOrb)
        let abc3 = ab & c
        let de1 = d | e
        let de2 = d & e
        return (abc3 | (abc2 & de1) | (abc1 & de2)) & 0x03FF
    }

    /// 5-frame (500ms) per-slot median filter eliminates single-frame glitches while preserving real overlap.
    static func medianSmooth(_ masks: [UInt16], radius: Int = 2) -> [UInt16] {
        let n = masks.count
        guard n > 2 else { return masks }
        if radius == 2 {
            var out = [UInt16](repeating: 0, count: n)
            masks.withUnsafeBufferPointer { src in
                out.withUnsafeMutableBufferPointer { dst in
                    guard let s = src.baseAddress, let d = dst.baseAddress else { return }
                    if n == 3 {
                        let m = maj3(s[0], s[1], s[2])
                        d[0] = m; d[1] = m; d[2] = m
                        return
                    }
                    if n == 4 {
                        let m0 = maj3(s[0], s[1], s[2])
                        let m1 = maj5(s[0], s[1], s[2], s[3], 0)
                        let m3 = maj3(s[1], s[2], s[3])
                        d[0] = m0; d[1] = m1; d[2] = m1; d[3] = m3
                        return
                    }
                    d[0] = maj3(s[0], s[1], s[2])
                    d[1] = maj5(s[0], s[1], s[2], s[3], 0)
                    let lastMid = n - 2
                    for i in 2..<lastMid {
                        d[i] = maj5(s[i - 2], s[i - 1], s[i], s[i + 1], s[i + 2])
                    }
                    d[n - 2] = maj5(s[n - 4], s[n - 3], s[n - 2], s[n - 1], 0)
                    d[n - 1] = maj3(s[n - 3], s[n - 2], s[n - 1])
                }
            }
            return out
        }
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
    struct Subcluster {
        let groupID: String
        var ownSum: [Double]
        var ownCount: Int
        let createdStep: Int
        var parentID: String?
    }

    private struct CachedRoot {
        var rootIndex: Int
        let groupID: String
        var totalSum: [Double]
        var count: Int
    }

    private let threshold: Double
    private let mergeThreshold: Double = 0.61
    private let singletonAbsorbThreshold: Double = 0.54
    private let singletonAbsorbMargin: Double = 0.06
    private let maxClusters: Int = 64
    private var nextGroupNumber: Int = 1
    private var currentStep: Int = 0
    private(set) var subclusters: [Subcluster] = []
    private(set) var anchoredGroups: Set<String> = []
    private var pendingAnchoredMerges: [String: Set<String>] = [:]

    // Incrementally maintained root centroid matrix (K x D row-major Float32) for vDSP_mmul scoring.
    private var cachedDim: Int = 0
    private var cachedRoots: [CachedRoot] = []
    private var centroidMat: [Float] = []
    private var scoreBuf: [Float] = []
    private var cacheValid: Bool = false

    init(threshold: Double = 0.55) {
        self.threshold = threshold
    }

    private static func unitVector(_ embedding: [Float]) -> [Double]? {
        guard !embedding.isEmpty, embedding.allSatisfy(\.isFinite) else { return nil }
        let sq = embedding.reduce(0.0) { $0 + Double($1) * Double($1) }
        let norm = sqrt(sq)
        guard norm.isFinite && norm > 1e-8 else { return nil }
        return embedding.map { Double($0) / norm }
    }

    private func ensureCache(dimension: Int) {
        if cacheValid && cachedDim == dimension { return }
        cachedRoots.removeAll(keepingCapacity: true)
        centroidMat.removeAll(keepingCapacity: true)
        cachedDim = dimension

        var rootPosByID: [String: Int] = [:]
        rootPosByID.reserveCapacity(subclusters.count)
        for (idx, sub) in subclusters.enumerated() where sub.parentID == nil {
            rootPosByID[sub.groupID] = cachedRoots.count
            cachedRoots.append(CachedRoot(
                rootIndex: idx,
                groupID: sub.groupID,
                totalSum: sub.ownSum,
                count: sub.ownCount
            ))
        }
        for child in subclusters {
            guard let pid = child.parentID, let pos = rootPosByID[pid] else { continue }
            let n = min(cachedRoots[pos].totalSum.count, child.ownSum.count)
            for d in 0..<n {
                cachedRoots[pos].totalSum[d] += child.ownSum[d]
            }
            cachedRoots[pos].count += child.ownCount
        }

        var validRoots: [CachedRoot] = []
        validRoots.reserveCapacity(cachedRoots.count)
        centroidMat.reserveCapacity(cachedRoots.count * dimension)
        for r in cachedRoots {
            guard r.totalSum.count == dimension else { continue }
            var sq = 0.0
            for d in 0..<dimension {
                let v = r.totalSum[d]
                sq += v * v
            }
            let norm = sqrt(sq)
            guard norm.isFinite && norm > 1e-8 else { continue }
            for d in 0..<dimension {
                centroidMat.append(Float(r.totalSum[d] / norm))
            }
            validRoots.append(r)
        }
        cachedRoots = validRoots
        cacheValid = true
    }

    private func updateCentroidRow(at pos: Int) {
        let dim = cachedDim
        var sq = 0.0
        let sum = cachedRoots[pos].totalSum
        for d in 0..<dim {
            let v = sum[d]
            sq += v * v
        }
        let norm = sqrt(sq)
        guard norm.isFinite && norm > 1e-8 else {
            cacheValid = false
            return
        }
        let rowBase = pos * dim
        for d in 0..<dim {
            centroidMat[rowBase + d] = Float(sum[d] / norm)
        }
    }

    private func removeCachedRoot(at pos: Int) {
        let dim = cachedDim
        let rowStart = pos * dim
        centroidMat.removeSubrange(rowStart..<(rowStart + dim))
        cachedRoots.remove(at: pos)
    }

    private func scoreAllRoots(against query: [Float], dim: Int) {
        let k = cachedRoots.count
        guard k > 0 else { return }
        if scoreBuf.count < k {
            scoreBuf = [Float](repeating: 0, count: max(k, 64))
        }
        centroidMat.withUnsafeBufferPointer { matPtr in
            query.withUnsafeBufferPointer { qPtr in
                scoreBuf.withUnsafeMutableBufferPointer { outPtr in
                    vDSP_mmul(
                        matPtr.baseAddress!, 1,
                        qPtr.baseAddress!, 1,
                        outPtr.baseAddress!, 1,
                        vDSP_Length(k),
                        vDSP_Length(1),
                        vDSP_Length(dim)
                    )
                }
            }
        }
    }

    private func scoreAllRoots(againstRow rowIndex: Int, dim: Int) {
        let k = cachedRoots.count
        guard k > 0 else { return }
        if scoreBuf.count < k {
            scoreBuf = [Float](repeating: 0, count: max(k, 64))
        }
        centroidMat.withUnsafeBufferPointer { matPtr in
            scoreBuf.withUnsafeMutableBufferPointer { outPtr in
                let base = matPtr.baseAddress!
                vDSP_mmul(
                    base, 1,
                    base.advanced(by: rowIndex * dim), 1,
                    outPtr.baseAddress!, 1,
                    vDSP_Length(k),
                    vDSP_Length(1),
                    vDSP_Length(dim)
                )
            }
        }
    }

    // Matrix multiplication and vDSP_dotpr can reduce Float products in
    // different orders. Allow for both sums when comparing two unit vectors.
    private var scoreTolerance: Double {
        2 * Double(cachedDim) * Double(Float.ulpOfOne)
    }

    private func centroid(at pos: Int) -> [Float] {
        let start = pos * cachedDim
        return Array(centroidMat[start..<(start + cachedDim)])
    }

    /// Resolve close decisions with the previous dot product and root order.
    /// Materialize the query row only when the matrix scores are ambiguous.
    private func matchingRoot(
        comparedWith query: @autoclosure () -> [Float],
        minimum: Double,
        margin: Double = 0,
        eligible: (Int) -> Bool = { _ in true }
    ) -> Int? {
        func rank(_ score: (Int) -> Double) -> (position: Int, best: Double, second: Double) {
            var position = -1
            var best = -2.0
            var second = -2.0
            for pos in cachedRoots.indices where eligible(pos) {
                let value = score(pos)
                if value > best {
                    position = pos
                    second = best
                    best = value
                } else if value > second {
                    second = value
                }
            }
            return (position, best, second)
        }
        var top = rank { Double(scoreBuf[$0]) }
        let tolerance = scoreTolerance
        guard top.position >= 0, top.best >= minimum - tolerance else { return nil }
        let gap = top.best - top.second
        if top.best <= minimum + tolerance || gap <= tolerance || abs(gap - margin) <= tolerance {
            let vector = query()
            top = rank { cosineSimilarity(centroid(at: $0), vector) }
        }
        guard top.best >= minimum, top.best - top.second >= margin else { return nil }
        return top.position
    }

    private func hasChildren(_ rootID: String) -> Bool {
        subclusters.contains { $0.parentID == rootID }
    }

    private func isPendingInAnchoredMerges(_ gid: String) -> Bool {
        pendingAnchoredMerges.values.contains { $0.contains(gid) }
    }

    func drainPendingMerges(for rootID: String) -> [String] {
        guard let pending = pendingAnchoredMerges.removeValue(forKey: rootID), !pending.isEmpty else {
            return []
        }
        return pending.subtracting([rootID]).sorted()
    }

    @discardableResult
    func updateAnchoredGroups(_ anchors: Set<String>) -> [(from: String, into: String)] {
        anchoredGroups = anchors
        var anchoredChildrenByParent: [String: [Int]] = [:]
        for idx in subclusters.indices {
            let sub = subclusters[idx]
            if let p = sub.parentID, anchors.contains(sub.groupID) {
                anchoredChildrenByParent[p, default: []].append(idx)
            }
        }
        guard !anchoredChildrenByParent.isEmpty else { return [] }

        var flips: [(from: String, into: String)] = []
        for parentID in anchoredChildrenByParent.keys.sorted() {
            guard let childIndices = anchoredChildrenByParent[parentID] else { continue }
            let pIdxOpt = subclusters.firstIndex { $0.groupID == parentID }
            let parentIsUnanchoredRoot: Bool
            if let pIdx = pIdxOpt {
                parentIsUnanchoredRoot = (subclusters[pIdx].parentID == nil && !anchors.contains(parentID))
            } else {
                parentIsUnanchoredRoot = false
            }

            if !parentIsUnanchoredRoot || childIndices.count >= 2 {
                // Either parent itself is anchored/non-root or >= 2 distinct anchored children
                // were previously absorbed into the same unanchored root: detach all anchored children.
                for cIdx in childIndices {
                    subclusters[cIdx].parentID = nil
                }
            } else if let pIdx = pIdxOpt, let cIdx = childIndices.first {
                // Exactly 1 anchored child under an unanchored root: flip root ownership p -> c (depth-1).
                let cID = subclusters[cIdx].groupID
                subclusters[cIdx].parentID = nil
                subclusters[pIdx].parentID = cID
                for idx in subclusters.indices where idx != cIdx && idx != pIdx && subclusters[idx].parentID == parentID {
                    subclusters[idx].parentID = cID
                }
                if let prior = pendingAnchoredMerges.removeValue(forKey: parentID) {
                    pendingAnchoredMerges[cID, default: []].formUnion(prior)
                }
                pendingAnchoredMerges[cID, default: []].insert(parentID)
                flips.append((from: parentID, into: cID))
            }
        }
        cacheValid = false
        return flips
    }

    func assign(_ embedding: [Float]) -> (groupID: String?, mergedFrom: [String]) {
        guard let unit = Self.unitVector(embedding) else { return (nil, []) }
        currentStep += 1
        let dim = unit.count
        let normFloat = unit.map(Float.init)

        ensureCache(dimension: dim)
        scoreAllRoots(against: normFloat, dim: dim)

        var assignedGID: String
        if let bestPos = matchingRoot(comparedWith: normFloat, minimum: threshold) {
            let rootIndex = cachedRoots[bestPos].rootIndex
            for d in 0..<dim {
                subclusters[rootIndex].ownSum[d] += unit[d]
                cachedRoots[bestPos].totalSum[d] += unit[d]
            }
            subclusters[rootIndex].ownCount += 1
            cachedRoots[bestPos].count += 1
            updateCentroidRow(at: bestPos)
            assignedGID = cachedRoots[bestPos].groupID
        } else {
            var didRemoveSubcluster = false
            if subclusters.count >= maxClusters {
                // Tier 1: Losslessly fold oldest unanchored absorbed child into its parent root (zero centroid drift).
                if let foldIdx = subclusters.indices
                    .filter({ idx in
                        guard let p = subclusters[idx].parentID else { return false }
                        let gid = subclusters[idx].groupID
                        return !anchoredGroups.contains(gid) && !isPendingInAnchoredMerges(gid) &&
                               subclusters.contains(where: { $0.groupID == p && $0.parentID == nil })
                    })
                    .min(by: { subclusters[$0].createdStep < subclusters[$1].createdStep }),
                   let parentID = subclusters[foldIdx].parentID,
                   let pIdx = subclusters.firstIndex(where: { $0.groupID == parentID && $0.parentID == nil }) {
                    let child = subclusters[foldIdx]
                    for d in 0..<min(dim, child.ownSum.count) {
                        subclusters[pIdx].ownSum[d] += child.ownSum[d]
                    }
                    subclusters[pIdx].ownCount += child.ownCount
                    subclusters.remove(at: foldIdx)
                    didRemoveSubcluster = true
                } else if let evictIdx = subclusters.indices
                    // Tier 2: Evict oldest aged unanchored childless root singleton.
                    .filter({ idx in
                        let s = subclusters[idx]
                        return s.parentID == nil &&
                               s.ownCount == 1 &&
                               !anchoredGroups.contains(s.groupID) &&
                               !isPendingInAnchoredMerges(s.groupID) &&
                               (currentStep - s.createdStep) >= 3 &&
                               !hasChildren(s.groupID)
                    })
                    .min(by: { subclusters[$0].createdStep < subclusters[$1].createdStep }) {
                    subclusters.remove(at: evictIdx)
                    didRemoveSubcluster = true
                } else {
                    return (nil, [])
                }
            }
            let gid = "g\(nextGroupNumber)"
            nextGroupNumber += 1
            let newIdx = subclusters.count
            subclusters.append(Subcluster(
                groupID: gid,
                ownSum: unit,
                ownCount: 1,
                createdStep: currentStep,
                parentID: nil
            ))
            if didRemoveSubcluster {
                cacheValid = false
            } else if cacheValid && cachedDim == dim {
                cachedRoots.append(CachedRoot(
                    rootIndex: newIdx,
                    groupID: gid,
                    totalSum: unit,
                    count: 1
                ))
                centroidMat.append(contentsOf: normFloat)
            }
            assignedGID = gid
        }

        var mergedSet: Set<String> = []

        // Target-bound consolidation Step 1: repeatedly merge mature (count >= 2) root pairs involving assignedGID.
        while true {
            ensureCache(dimension: dim)
            guard let targetPos = cachedRoots.firstIndex(where: { $0.groupID == assignedGID }),
                  cachedRoots[targetPos].count >= 2 else { break }
            let target = cachedRoots[targetPos]
            let targetAnchored = anchoredGroups.contains(target.groupID)
            scoreAllRoots(againstRow: targetPos, dim: dim)

            guard let bestOtherPos = matchingRoot(
                comparedWith: centroid(at: targetPos), minimum: mergeThreshold,
                eligible: { pos in
                    let other = cachedRoots[pos]
                    return pos != targetPos && other.count >= 2
                        && !(targetAnchored && anchoredGroups.contains(other.groupID))
                }
            ) else { break }
            let partner = cachedRoots[bestOtherPos]
            let partnerAnchored = anchoredGroups.contains(partner.groupID)
            let dstPos: Int
            let srcPos: Int
            if partnerAnchored && !targetAnchored {
                dstPos = bestOtherPos
                srcPos = targetPos
            } else if targetAnchored && !partnerAnchored {
                dstPos = targetPos
                srcPos = bestOtherPos
            } else if partner.count > target.count || (partner.count == target.count && partner.rootIndex < target.rootIndex) {
                dstPos = bestOtherPos
                srcPos = targetPos
            } else {
                dstPos = targetPos
                srcPos = bestOtherPos
            }
            let dst = cachedRoots[dstPos]
            let src = cachedRoots[srcPos]
            // Depth-1 path compression: re-parent both src and src's children to dst.groupID.
            subclusters[src.rootIndex].parentID = dst.groupID
            for idx in subclusters.indices where subclusters[idx].parentID == src.groupID {
                subclusters[idx].parentID = dst.groupID
            }
            if let prior = pendingAnchoredMerges.removeValue(forKey: src.groupID) {
                mergedSet.formUnion(prior)
            }
            mergedSet.insert(src.groupID)
            assignedGID = dst.groupID

            // Incrementally merge src's totalSum & count into dst and remove src from centroidMat.
            for d in 0..<dim {
                cachedRoots[dstPos].totalSum[d] += src.totalSum[d]
            }
            cachedRoots[dstPos].count += src.count
            updateCentroidRow(at: dstPos)
            removeCachedRoot(at: srcPos)
        }

        // Target-bound consolidation Step 2: when assignedGID's root has count >= 3, absorb aged unanchored singletons
        // whose top match across ALL active count >= 2 roots is assignedGID (>= 0.54, >= 0.06 margin).
        ensureCache(dimension: dim)
        if let finalTargetPos = cachedRoots.firstIndex(where: { $0.groupID == assignedGID }),
           cachedRoots[finalTargetPos].count >= 3 {
            let finalTargetGID = cachedRoots[finalTargetPos].groupID
            let hasCompetitor = cachedRoots.indices.contains {
                $0 != finalTargetPos && cachedRoots[$0].count >= 2
            }
            // A single mature root must clear the stronger open-set threshold.
            let minimum = hasCompetitor ? singletonAbsorbThreshold
                : max(singletonAbsorbThreshold, threshold + singletonAbsorbMargin)
            // Only skip singletons that are clearly below the acceptance threshold.
            scoreAllRoots(againstRow: finalTargetPos, dim: dim)
            let targetSims = Array(scoreBuf.prefix(cachedRoots.count))
            var absorbedPositions: [Int] = []
            for pos in 0..<cachedRoots.count {
                let r = cachedRoots[pos]
                guard r.groupID != finalTargetGID, r.count == 1 else { continue }
                guard Double(targetSims[pos]) >= minimum - scoreTolerance else { continue }
                let s = subclusters[r.rootIndex]
                guard s.parentID == nil,
                      s.ownCount == 1,
                      !anchoredGroups.contains(s.groupID),
                      (currentStep - s.createdStep) >= 3,
                      !hasChildren(s.groupID) else { continue }

                scoreAllRoots(againstRow: pos, dim: dim)
                let topPos = matchingRoot(
                    comparedWith: centroid(at: pos), minimum: minimum,
                    margin: hasCompetitor ? singletonAbsorbMargin : 0,
                    eligible: { cachedRoots[$0].count >= 2 }
                )
                guard topPos == finalTargetPos else { continue }
                absorbedPositions.append(pos)
            }
            if !absorbedPositions.isEmpty {
                for pos in absorbedPositions {
                    let r = cachedRoots[pos]
                    subclusters[r.rootIndex].parentID = finalTargetGID
                    if let prior = pendingAnchoredMerges.removeValue(forKey: r.groupID) {
                        mergedSet.formUnion(prior)
                    }
                    mergedSet.insert(r.groupID)
                }
                cacheValid = false
            }
        }

        let anchoredDrained = drainPendingMerges(for: assignedGID)
        mergedSet.formUnion(anchoredDrained)
        mergedSet.remove(assignedGID)
        return (assignedGID, mergedSet.sorted())
    }
}

/// Offline exact average-linkage AHC speaker clusterer for full-meeting analysis (build 84).
/// - Uses exact mean pairwise cosine similarity `dot(sum_A, sum_B) / (|A| * |B|)` to avoid
///   centroid-linkage snowball collapse while handling real conference-room acoustic variance.
/// - For large meetings (`N >= 12`), absorbs high-confidence singletons into nearest multi-segment
///   clusters (with margin check) and prunes ambiguous/mixed-speaker singletons to `unresolved`
///   instead of exploding into dozens of 1-utterance noise groups.
private final class OfflineSpeakerClusterer {
    static let defaultThreshold = 0.42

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
        threshold: Double = OfflineSpeakerClusterer.defaultThreshold,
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
        guard !v.isEmpty else { return [] }
        var dVec = [Double](repeating: 0.0, count: v.count)
        vDSP_vspdp(v, 1, &dVec, 1, vDSP_Length(v.count))
        var sq = 0.0
        vDSP_svesqD(dVec, 1, &sq, vDSP_Length(dVec.count))
        let norm = sqrt(sq)
        if norm <= 1e-12 {
            return [Double](repeating: 0.0, count: v.count)
        }
        var inv = 1.0 / norm
        var out = [Double](repeating: 0.0, count: v.count)
        vDSP_vsmulD(dVec, 1, &inv, &out, 1, vDSP_Length(v.count))
        return out
    }

    private static func dotProduct(_ a: [Double], _ b: [Double]) -> Double {
        let n = min(a.count, b.count)
        if n == 0 { return 0.0 }
        var s = 0.0
        vDSP_dotprD(a, 1, b, 1, &s, vDSP_Length(n))
        return s
    }

    private static func l2Normalize(_ v: [Double]) -> [Double] {
        guard !v.isEmpty else { return v }
        var sq = 0.0
        vDSP_svesqD(v, 1, &sq, vDSP_Length(v.count))
        let norm = sqrt(sq)
        if norm <= 1e-12 { return v }
        var inv = 1.0 / norm
        var out = [Double](repeating: 0.0, count: v.count)
        vDSP_vsmulD(v, 1, &inv, &out, 1, vDSP_Length(v.count))
        return out
    }

    /// Returns `[origIndex: groupID]` sorted descending by cluster size (`g1` = primary speaker).
    /// Items pruned as noisy/mixed singletons are omitted (caller marks them `unresolved`).
    func cluster(_ inputs: [InputItem]) -> [Int: String] {
        // A shorter row must never be copied with another row's length or
        // attributed to a speaker. Malformed rows stay unresolved.
        guard let dim = inputs.first(where: { !$0.embedding.isEmpty })?.embedding.count else { return [:] }
        let items = inputs.filter { $0.embedding.count == dim && $0.embedding.allSatisfy(\.isFinite) }
        guard !items.isEmpty else { return [:] }
        if items.count == 1 {
            return [items[0].origIndex: "g1"]
        }

        let unitVecs = items.map { Self.unitNormalized($0.embedding) }

        // Initialize base clusters; for very large meetings (> 1,500 embedded segments),
        // pre-compress tight pairs (>= 0.78) so exact average-linkage AHC stays < 300 ms.
        var members: [[Int]] = []
        var sums: [[Double]] = []
        var sizes: [Int] = []

        if items.count > 1_500 {
            let maxMicro = 1_500
            members.reserveCapacity(maxMicro)
            sums.reserveCapacity(maxMicro)
            sizes.reserveCapacity(maxMicro)
            var microCentroidsD = [Double](repeating: 0.0, count: maxMicro * dim)
            var microCentroidsF32 = [Float](repeating: 0.0, count: maxMicro * dim)
            var microCount = 0
            var uF32 = [Float](repeating: 0.0, count: dim)
            var scoresF32 = [Float](repeating: 0.0, count: maxMicro)
            let boundaryMarginF32: Float = 1e-4

            func writeMicroCentroidRow(_ m: Int, fromSum sumVec: [Double]) {
                guard dim > 0 else { return }
                var sq = 0.0
                vDSP_svesqD(sumVec, 1, &sq, vDSP_Length(dim))
                let norm = sqrt(sq)
                let rowOffset = m * dim
                microCentroidsD.withUnsafeMutableBufferPointer { dstD in
                    guard let baseD = dstD.baseAddress else { return }
                    let rowPtrD = baseD.advanced(by: rowOffset)
                    if norm > 1e-12 {
                        var inv = 1.0 / norm
                        vDSP_vsmulD(sumVec, 1, &inv, rowPtrD, 1, vDSP_Length(dim))
                    } else {
                        sumVec.withUnsafeBufferPointer { src in
                            if let s = src.baseAddress { rowPtrD.update(from: s, count: dim) }
                        }
                    }
                    microCentroidsF32.withUnsafeMutableBufferPointer { dstF in
                        if let baseF = dstF.baseAddress {
                            vDSP_vdpsp(rowPtrD, 1, baseF.advanced(by: rowOffset), 1, vDSP_Length(dim))
                        }
                    }
                }
            }

            for idx in 0..<items.count {
                let u = unitVecs[idx]
                var bestM: Int?
                var bestOverallM: Int?

                if microCount > 0 && dim > 0 {
                    vDSP_vdpsp(u, 1, &uF32, 1, vDSP_Length(dim))
                    microCentroidsF32.withUnsafeBufferPointer { matBuf in
                        uF32.withUnsafeBufferPointer { vecBuf in
                            scoresF32.withUnsafeMutableBufferPointer { outBuf in
                                vDSP_mmul(
                                    matBuf.baseAddress!, 1,
                                    vecBuf.baseAddress!, 1,
                                    outBuf.baseAddress!, 1,
                                    vDSP_Length(microCount), 1, vDSP_Length(dim)
                                )
                            }
                        }
                    }

                    var top1Score: Float = -Float.greatestFiniteMagnitude
                    var top1Idx = 0
                    var top2Score: Float = -Float.greatestFiniteMagnitude
                    scoresF32.withUnsafeBufferPointer { sBuf in
                        let ptr = sBuf.baseAddress!
                        for m in 0..<microCount {
                            let s = ptr[m]
                            if s > top1Score {
                                top2Score = top1Score
                                top1Score = s
                                top1Idx = m
                            } else if s > top2Score {
                                top2Score = s
                            }
                        }
                    }

                    let nearThreshold = abs(top1Score - 0.78) < boundaryMarginF32
                    let nearTie = microCount > 1 && (top1Score - top2Score) < boundaryMarginF32
                    if !nearThreshold && !nearTie {
                        bestOverallM = top1Idx
                        if top1Score >= 0.78 {
                            bestM = top1Idx
                        }
                    } else {
                        // Exact Double verification for any candidate within margin of top1Score or 0.78,
                        // preserving exact deterministic tie-breaking (> for bestOverallS, >= for bestS).
                        var bestS = 0.78
                        var bestOverallS = -2.0
                        let cutoff = min(top1Score - boundaryMarginF32, 0.78 - boundaryMarginF32)
                        microCentroidsD.withUnsafeBufferPointer { matD in
                            u.withUnsafeBufferPointer { uBuf in
                                guard let baseD = matD.baseAddress, let uPtr = uBuf.baseAddress else { return }
                                for m in 0..<microCount where scoresF32[m] >= cutoff {
                                    var s = 0.0
                                    vDSP_dotprD(baseD.advanced(by: m * dim), 1, uPtr, 1, &s, vDSP_Length(dim))
                                    if s > bestOverallS {
                                        bestOverallS = s
                                        bestOverallM = m
                                    }
                                    if s >= bestS {
                                        bestS = s
                                        bestM = m
                                    }
                                }
                            }
                        }
                    }
                }

                if let m = bestM {
                    members[m].append(idx)
                    sizes[m] += 1
                    if dim > 0 {
                        vDSP_vaddD(sums[m], 1, u, 1, &sums[m], 1, vDSP_Length(dim))
                        writeMicroCentroidRow(m, fromSum: sums[m])
                    }
                } else if microCount < maxMicro {
                    let m = microCount
                    microCount += 1
                    members.append([idx])
                    sums.append(u)
                    sizes.append(1)
                    if dim > 0 {
                        let rowOffset = m * dim
                        microCentroidsD.withUnsafeMutableBufferPointer { dstD in
                            u.withUnsafeBufferPointer { src in
                                if let d = dstD.baseAddress, let s = src.baseAddress {
                                    d.advanced(by: rowOffset).update(from: s, count: dim)
                                }
                            }
                        }
                        microCentroidsF32.withUnsafeMutableBufferPointer { dstF in
                            if let f = dstF.baseAddress {
                                vDSP_vdpsp(u, 1, f.advanced(by: rowOffset), 1, vDSP_Length(dim))
                            }
                        }
                    }
                } else if let m = bestOverallM {
                    // Hard-cap micro-clusters at 1,500 so sumDot never exceeds ~18 MB even on noisy 8k-seg inputs.
                    members[m].append(idx)
                    sizes[m] += 1
                    if dim > 0 {
                        vDSP_vaddD(sums[m], 1, u, 1, &sums[m], 1, vDSP_Length(dim))
                        writeMicroCentroidRow(m, fromSum: sums[m])
                    }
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
        if dim > 0 {
            var flatSums = [Double](repeating: 0.0, count: mCount * dim)
            for i in 0..<mCount {
                let rowOffset = i * dim
                sums[i].withUnsafeBufferPointer { src in
                    if let base = src.baseAddress {
                        flatSums.withUnsafeMutableBufferPointer { dst in
                            dst.baseAddress!.advanced(by: rowOffset).update(from: base, count: dim)
                        }
                    }
                }
            }
            var flatSumsT = [Double](repeating: 0.0, count: dim * mCount)
            vDSP_mtransD(flatSums, 1, &flatSumsT, 1, vDSP_Length(dim), vDSP_Length(mCount))
            vDSP_mmulD(
                flatSums, 1,
                flatSumsT, 1,
                &sumDot, 1,
                vDSP_Length(mCount), vDSP_Length(mCount), vDSP_Length(dim)
            )
        }

        // Average-linkage AHC with a per-row right-neighbor cache. A merge
        // invalidates only rows whose preferred partner was consumed or changed.
        // Preserves exact deterministic tie-breaking (smallest `a`, then smallest `b > a`).
        var active = Array(0..<mCount)
        var bestPartner = [Int](repeating: -1, count: mCount)
        var bestPartnerSim = [Double](repeating: -2.0, count: mCount)

        func recomputeRowBest(_ rowCluster: Int, startPos: Int) {
            let rowBase = rowCluster * mCount
            let sizeA = Double(sizes[rowCluster])
            var bestB = -1
            var bestS = -2.0
            let count = active.count
            var bi = startPos
            while bi < count {
                let b = active[bi]
                let avgSim = sumDot[rowBase + b] / (sizeA * Double(sizes[b]))
                if avgSim > bestS {
                    bestS = avgSim
                    bestB = b
                }
                bi += 1
            }
            bestPartner[rowCluster] = bestB
            bestPartnerSim[rowCluster] = bestS
        }

        for ai in 0..<(mCount - 1) {
            recomputeRowBest(ai, startPos: ai + 1)
        }

        while active.count > 1 {
            var bestSim = -2.0
            var bestAI = 0
            var bestBCluster = -1
            let activeCount = active.count
            for ai in 0..<(activeCount - 1) {
                let a = active[ai]
                let rowBest = bestPartnerSim[a]
                if rowBest > bestSim {
                    bestSim = rowBest
                    bestAI = ai
                    bestBCluster = bestPartner[a]
                }
            }
            if bestSim < threshold || bestBCluster < 0 {
                break
            }
            // active is strictly sorted ascending; binary search locates bestBCluster in O(log M).
            var lo = bestAI + 1
            var hi = activeCount - 1
            var bestBI = lo
            while lo <= hi {
                let mid = (lo + hi) >> 1
                let val = active[mid]
                if val == bestBCluster {
                    bestBI = mid
                    break
                } else if val < bestBCluster {
                    lo = mid + 1
                } else {
                    hi = mid - 1
                }
            }
            let a = active[bestAI]
            let b = active[bestBI]
            sizes[a] += sizes[b]
            members[a].append(contentsOf: members[b])
            if dim > 0 {
                vDSP_vaddD(sums[a], 1, sums[b], 1, &sums[a], 1, vDSP_Length(dim))
            }
            let rowA = a * mCount
            let rowB = b * mCount
            for c in active where c != a && c != b {
                let updated = sumDot[rowA + c] + sumDot[rowB + c]
                sumDot[rowA + c] = updated
                sumDot[c * mCount + a] = updated
            }
            active.remove(at: bestBI)
            bestPartner[b] = -1
            bestPartnerSim[b] = -2.0

            // Refresh row `a` and only those rows `c < b` affected by merging `b` into `a`.
            recomputeRowBest(a, startPos: bestAI + 1)
            let sizeA = Double(sizes[a])
            for ci in 0..<bestAI {
                let c = active[ci]
                let prevPartner = bestPartner[c]
                if prevPartner == a || prevPartner == b {
                    recomputeRowBest(c, startPos: ci + 1)
                } else {
                    let simCA = sumDot[c * mCount + a] / (Double(sizes[c]) * sizeA)
                    if simCA > bestPartnerSim[c] || (simCA == bestPartnerSim[c] && a < prevPartner) {
                        bestPartner[c] = a
                        bestPartnerSim[c] = simCA
                    }
                }
            }
            // After removing bestBI, elements originally between a and b sit at (bestAI + 1)..<bestBI.
            if bestAI + 1 < bestBI {
                for ci in (bestAI + 1)..<bestBI {
                    let c = active[ci]
                    if bestPartner[c] == b {
                        recomputeRowBest(c, startPos: ci + 1)
                    }
                }
            }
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
    let omit_segment_embeddings: Bool?
}

private struct SegmentResultOutput: Encodable {
    var request_id: String? = nil
    var start_ms: Int? = nil
    var end_ms: Int? = nil
    var revision: Int? = nil
    var retryable: Bool? = nil
    var retry_reason: String? = nil
    let segment_id: String
    let quality: String // "speech" | "overlap" | "unresolved"
    let group: String?
    let voiced_ms: Int
    let embedding: [Float]?
    var enroll_eligible: Bool? = nil
    var merged_from: [String]? = nil
}

private struct AnalyzeFileResponse: Encodable {
    let ok: Bool
    let model_generation: String
    let pass1_ms: Int
    let pass2_ms: Int
    let segments: [SegmentResultOutput]
    let group_queries: [String: [Float]]?
}

private struct EmbedCutRequest: Decodable {
    let mode: String
    let request_id: String?
    let model_dir: String
    let audio_path: String
    let start_ms: Int
    let end_ms: Int
    let full_decode_reference: Bool?
    let bounded: Bool?
}

private struct EmbedCutResponse: Encodable {
    let ok: Bool
    let request_id: String?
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
    let groups: [String]?
}

private func inspectOverlapAndSlot(smoothedMasks: [UInt16], startMS: Int, endMS: Int) -> MaskWindowSummary {
    guard startMS >= 0, endMS > startMS else { return .empty }
    let lo = startMS / 100
    let hi = min(smoothedMasks.count, (endMS - 1) / 100 + 1)
    return summarizeMaskWindow(smoothedMasks: smoothedMasks, loStep: lo, hiStep: hi)
}

private struct Pass1Island: Equatable {
    let startStep: Int // inclusive 100ms step
    let endStep: Int   // exclusive 100ms step
}

/// Plans step-aligned (100ms) Pass-1 LS-EEND decode islands for sparse tracks.
/// Returns `nil` when full-file streaming must be used (short audio or coverage >= maxCoverageRatio).
private func planPass1Islands(
    segments: [(startMS: Int, endMS: Int)],
    totalDurationMS: Int,
    leadPadMS: Int = 1_500,
    tailPadMS: Int = 1_000,
    mergeGapMS: Int = 6_000,
    maxCoverageRatio: Double = 0.45
) -> [Pass1Island]? {
    guard totalDurationMS >= 10_000 else { return nil }
    let totalSteps = (totalDurationMS - 1) / 100 + 1
    var rawIslands: [Pass1Island] = []
    rawIslands.reserveCapacity(segments.count)
    for seg in segments {
        guard seg.endMS > seg.startMS, seg.startMS >= 0, seg.startMS < totalDurationMS else { continue }
        let sMS = max(0, seg.startMS - max(0, leadPadMS))
        let end = min(totalDurationMS, seg.endMS)
        let eMS = end + min(max(0, tailPadMS), totalDurationMS - end)
        let sStep = sMS / 100
        let eStep = (eMS - 1) / 100 + 1
        rawIslands.append(Pass1Island(startStep: sStep, endStep: eStep))
    }
    if rawIslands.isEmpty { return [] }
    rawIslands.sort { a, b in
        a.startStep != b.startStep ? a.startStep < b.startStep : a.endStep < b.endStep
    }
    let gapSteps = max(0, mergeGapMS / 100)
    var merged: [Pass1Island] = []
    merged.reserveCapacity(rawIslands.count)
    for item in rawIslands {
        if let last = merged.last, item.startStep <= last.endStep + gapSteps {
            merged[merged.count - 1] = Pass1Island(
                startStep: last.startStep,
                endStep: max(last.endStep, item.endStep)
            )
        } else {
            merged.append(item)
        }
    }
    let coveredSteps = merged.reduce(0) { $0 + ($1.endStep - $1.startStep) }
    guard Double(coveredSteps) / Double(totalSteps) < maxCoverageRatio else {
        return nil
    }
    return merged
}

private enum Pass1IslandSeekError: Error {
    case unsupportedFormat
    case seekDrift
    case truncatedDecode
}

/// Validate the decoded interval against the real EOF, including an incomplete last 100 ms step.
/// finish() adds right context. Smooth it with the observed masks, then publish only real steps.
private func checkedPass1Masks(
    _ rawMasks: [UInt16], island: Pass1Island, decodedSamples: Int64, fileEnd16k: Int64
) -> ArraySlice<UInt16>? {
    let expected = min(Int64(island.endStep) * 1_600, fileEnd16k) - Int64(island.startStep) * 1_600
    let steps = island.endStep - island.startStep
    guard expected > 0, decodedSamples >= expected, rawMasks.count >= steps else { return nil }
    return ProductionLSEEND.medianSmooth(rawMasks).prefix(steps)
}

// Context boundaries must not depend on whether a file can be randomly accessed.
// The continuous decoder still reads and analyzes every sample, including gaps.
private struct SparseTrackPlan {
    let islands: [Pass1Island]
    let totalSteps: Int
    let fileEnd16k: Int64

    init?(file: AVAudioFile, segments: [AnalyzeFileRequest.SegmentInput]) {
        let rate = file.processingFormat.sampleRate
        guard rate > 0, file.length > 0,
              let durationMS = Int(exactly: (Double(file.length) * 1000.0 / rate).rounded(.up)),
              let frames = Int64(exactly: (Double(file.length) * 16_000.0 / rate).rounded(.down)),
              durationMS > 0, frames > 0 else { return nil }
        let bounds = segments.map { (startMS: $0.start_ms, endMS: $0.end_ms) }
        guard let islands = planPass1Islands(segments: bounds, totalDurationMS: durationMS) else { return nil }
        self.islands = islands
        self.totalSteps = (durationMS - 1) / 100 + 1
        self.fileEnd16k = frames
    }
}

/// Seek only on supported formats. Fall back to full decoding if a seek or length cannot be verified.
private func runPass1SparseIslands(
    file: AVAudioFile,
    plan: SparseTrackPlan,
    lseend: ProductionLSEEND
) throws -> (smoothed: [UInt16], stepRMS: [Float])? {
    let environment = ProcessInfo.processInfo.environment
    if environment["VERA_PASS1_FORCE_FULL_STREAM"] == "1" || environment["VERA_PASS1_SIMULATE_SEEK_FAIL"] == "1" {
        return nil
    }
    let srcFmt = file.processingFormat
    let totalFrames = file.length
    let formatID = file.fileFormat.settings[AVFormatIDKey] as? UInt32
    let safeFormats: Set<UInt32> = [
        kAudioFormatLinearPCM,
        kAudioFormatMPEG4AAC,
        kAudioFormatAppleLossless,
        kAudioFormatFLAC,
    ]
    guard let formatID, safeFormats.contains(formatID) else { return nil }
    let islands = plan.islands
    if islands.isEmpty { return ([], []) }
    let totalSteps = plan.totalSteps
    let fileEnd16k = plan.fileEnd16k

    guard let dstFmt = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 16_000, channels: 1, interleaved: false),
          let converter = AVAudioConverter(from: srcFmt, to: dstFmt) else {
        return nil
    }

    let chunkSeconds = 4.0
    let srcChunkFrames = AVAudioFrameCount(max(4_096, min(262_144, Int((srcFmt.sampleRate * chunkSeconds).rounded()))))
    let dstChunkFrames = AVAudioFrameCount(max(4_096, Int((16_000.0 * chunkSeconds).rounded()) + 2_048))
    guard let srcBuf = AVAudioPCMBuffer(pcmFormat: srcFmt, frameCapacity: srcChunkFrames),
          let dstBuf = AVAudioPCMBuffer(pcmFormat: dstFmt, frameCapacity: dstChunkFrames) else {
        return nil
    }

    var globalSmoothed = [UInt16](repeating: 0, count: totalSteps)
    var globalRMS = [Float](repeating: 0.0, count: totalSteps)
    let pass1BatchSamples8k = 256 * 800 // 25.6s (256 LS-EEND steps for Metal; chunked to 128 inside Accelerate)
    var chunk8k: [Float] = []
    chunk8k.reserveCapacity(pass1BatchSamples8k + 36_000)

    let maxSeekDriftSrc = max(16, Int64(srcFmt.sampleRate * 0.02)) // 20 ms tolerance
    let ratio = srcFmt.sampleRate / 16_000.0

    do {
        for (islandIdx, island) in islands.enumerated() {
            if islandIdx > 0 {
                try lseend.reset()
            }
            chunk8k.removeAll(keepingCapacity: true)
            let islandStart16k = Int64(island.startStep) * 1_600
            let islandEnd16k = Int64(island.endStep) * 1_600
            let islandSteps = island.endStep - island.startStep
            let preroll16k: Int64 = islandStart16k > 0 ? 1_600 : 0
            let seek16k = max(0, islandStart16k - preroll16k)
            let seekSrc = max(0, min(totalFrames, Int64((Double(seek16k) * ratio).rounded(.down))))
            file.framePosition = seekSrc
            let actualPos = file.framePosition
            if abs(actualPos - seekSrc) > maxSeekDriftSrc {
                throw Pass1IslandSeekError.seekDrift
            }
            converter.reset()

            var decoded16kCursor = Int64((Double(actualPos) * 16_000.0 / srcFmt.sampleRate).rounded())
            guard decoded16kCursor <= islandStart16k else { throw Pass1IslandSeekError.seekDrift }
            var islandSamplesConsumed: Int64 = 0
            var rawMasks: [UInt16] = []
            rawMasks.reserveCapacity(islandSteps + 12)
            var rmsSteps: [Float] = []
            rmsSteps.reserveCapacity(islandSteps + 1)
            var stepEnergyAcc = 0.0
            var stepSampleCount = 0
            var carryOddSample: Float? = nil

            while decoded16kCursor < islandEnd16k {
                dstBuf.frameLength = 0
                let previousPosition = file.framePosition
                var readFailed = false
                var convErr: NSError?
                let status = converter.convert(to: dstBuf, error: &convErr) { _, outStatus in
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
                if readFailed || convErr != nil || status == .error {
                    throw Pass1IslandSeekError.truncatedDecode
                }
                let nFrames = Int(dstBuf.frameLength)
                if nFrames > 0, let ptr = dstBuf.floatChannelData?[0] {
                    let chunkStart = decoded16kCursor
                    let chunkEnd = chunkStart + Int64(nFrames)
                    decoded16kCursor = chunkEnd
                    if chunkEnd > islandStart16k && chunkStart < islandEnd16k {
                        let lo = Int(max(0, islandStart16k - chunkStart))
                        let hi = Int(min(Int64(nFrames), islandEnd16k - chunkStart))
                        if hi > lo {
                            let count = hi - lo
                            let subPtr = ptr.advanced(by: lo)
                            islandSamplesConsumed += Int64(count)
                            accumulateStepRMS16k(
                                src: subPtr, count: count,
                                stepEnergyAcc: &stepEnergyAcc, stepSampleCount: &stepSampleCount,
                                into: &rmsSteps
                            )
                            decimateChunk16kTo8k(
                                src: subPtr, count: count,
                                carryOddSample: &carryOddSample, into: &chunk8k, append: true
                            )
                            if chunk8k.count >= pass1BatchSamples8k {
                                rawMasks.append(contentsOf: try lseend.push(chunk8k))
                                chunk8k.removeAll(keepingCapacity: true)
                            }
                        }
                    }
                }
                if status == .endOfStream || (nFrames == 0 && file.framePosition >= totalFrames) {
                    break
                }
                if nFrames == 0 && file.framePosition == previousPosition {
                    throw Pass1IslandSeekError.truncatedDecode
                }
            }

            if !chunk8k.isEmpty {
                rawMasks.append(contentsOf: try lseend.push(chunk8k))
                chunk8k.removeAll(keepingCapacity: true)
            }
            rawMasks.append(contentsOf: try lseend.finish())
            guard let islandSmoothed = checkedPass1Masks(
                rawMasks, island: island, decodedSamples: islandSamplesConsumed, fileEnd16k: fileEnd16k
            ) else {
                throw Pass1IslandSeekError.truncatedDecode
            }
            globalSmoothed.replaceSubrange(island.startStep..<island.endStep, with: islandSmoothed)
            let writeRMSCount = min(rmsSteps.count, totalSteps - island.startStep)
            for k in 0..<writeRMSCount {
                globalRMS[island.startStep + k] = rmsSteps[k]
            }
        }
        return (globalSmoothed, globalRMS)
    } catch is Pass1IslandSeekError {
        return nil
    }
}

/// Quiet evidence is causal and valid only within a continuous decoded interval.
private func pass1AmbientByStep(smoothed: [UInt16], stepRMS: [Float], islands: [Pass1Island]?) -> [Double?] {
    let count = min(smoothed.count, stepRMS.count)
    var ambient = [Double?](repeating: nil, count: count + 1)
    for island in islands ?? [Pass1Island(startStep: 0, endStep: count)] {
        var running = 0.0
        var quietSteps = 0
        // The final partial step may have a mask without a complete RMS block.
        let end = min(island.endStep, count)
        guard island.startStep < end else { continue }
        for step in island.startStep..<end {
            if quietSteps >= 5 { ambient[step] = running }
            let rms = Double(stepRMS[step])
            if smoothed[step] == 0 && rms >= 0.0001 && rms <= 0.0045 {
                running = quietSteps == 0 ? rms : 0.90 * running + 0.10 * rms
                quietSteps += 1
            }
        }
        if end == count && quietSteps >= 5 { ambient[count] = running }
    }
    return ambient
}

private func handleAnalyzeFile(_ data: Data) throws {
    let req = try JSONDecoder().decode(AnalyzeFileRequest.self, from: data)
    let modelDir = URL(fileURLWithPath: req.model_dir, isDirectory: true)
    let audioURL = URL(fileURLWithPath: req.audio_path)

    // Pass 1: On-demand sparse-track islands (<45% coverage) or bounded 4s full streaming decode ->
    // exact 2:1 decimation + 100ms stepRMS -> 25.6s inference batches.
    // On dense tracks, stream-writes decoded 16 kHz Float32 into an anonymous unlinked 0600 temp file
    // so Pass 2 reads segment windows directly via mmap with zero redundant AAC decode and zero disk residue.
    // Scoped inside autoreleasepool so LS-EEND Metal/CoreML buffers and temporary files deallocate BEFORE Pass 2 loads Community-1.
    let disableMmapCache = ProcessInfo.processInfo.environment["VERA_PASS2_DISABLE_MMAP_CACHE"] == "1"
    let simulateMmapFail = ProcessInfo.processInfo.environment["VERA_PASS2_SIMULATE_MMAP_FAIL"] == "1"
    let (smoothed, stepRMS, pass1MS, pass1Islands, mappedPCM): ([UInt16], [Float], Int, [Pass1Island]?, AnonymousMappedPCM16k?) = try autoreleasepool {
        let p1Start = DispatchTime.now().uptimeNanoseconds
        let lseend = try ProductionLSEEND(modelDir: modelDir, executionMode: .offlineBatch)
        let file = try AVAudioFile(forReading: audioURL)
        let plan = SparseTrackPlan(file: file, segments: req.segments)
        if let plan, let sparse = try runPass1SparseIslands(file: file, plan: plan, lseend: lseend) {
            let elapsed = Int((DispatchTime.now().uptimeNanoseconds - p1Start) / 1_000_000)
            return (sparse.smoothed, sparse.stepRMS, elapsed, plan.islands, nil)
        }
        try lseend.reset()
        let pcmWriter = disableMmapCache ? nil : AnonymousPCM16kWriter()
        defer { pcmWriter?.abort() }
        var rawMasks: [UInt16] = []
        var rmsSteps: [Float] = []
        var stepEnergyAcc: Double = 0.0
        var stepSampleCount: Int = 0
        var carryOddSample: Float? = nil
        let pass1BatchSamples8k = 256 * 800 // 25.6s (256 LS-EEND steps for Metal; chunked to 128 inside Accelerate)
        var chunk8k: [Float] = []
        chunk8k.reserveCapacity(pass1BatchSamples8k + 36_000)

        // Split model input at exact frame offsets. Keep the PCM cache and
        // RMS clock continuous, even if one decoder buffer spans several cuts.
        var boundaries = (plan?.islands ?? []).flatMap { [$0.startStep, $0.endStep] }.drop(while: { $0 == 0 })
        var decodedFrames = 0
        var completedMasks: [UInt16] = []
        func flushInterval() throws -> [UInt16] {
            if !chunk8k.isEmpty {
                rawMasks.append(contentsOf: try lseend.push(chunk8k))
                chunk8k.removeAll(keepingCapacity: true)
            }
            rawMasks.append(contentsOf: try lseend.finish())
            let masks = ProductionLSEEND.medianSmooth(rawMasks)
            rawMasks.removeAll(keepingCapacity: true)
            return masks
        }

        try streamDecodeMono16k(audioURL, chunkSeconds: 4.0) { buf in
            guard !buf.isEmpty, let base = buf.baseAddress else { return }
            pcmWriter?.append(buf)
            accumulateStepRMS16k(
                src: base, count: buf.count,
                stepEnergyAcc: &stepEnergyAcc, stepSampleCount: &stepSampleCount,
                into: &rmsSteps
            )
            var offset = 0
            while let step = boundaries.first, step <= (decodedFrames + buf.count) / 1_600 {
                let end = step * 1_600 - decodedFrames
                decimateChunk16kTo8k(
                    src: base.advanced(by: offset), count: end - offset,
                    carryOddSample: &carryOddSample, into: &chunk8k, append: true
                )
                // Smooth the model's right context, then discard synthetic padding.
                let interval = try flushInterval()
                let count = step - completedMasks.count
                guard carryOddSample == nil, interval.count >= count else { throw WorkerEngineError.audioLoadFailed }
                completedMasks.append(contentsOf: interval.prefix(count))
                try lseend.reset()
                boundaries.removeFirst()
                offset = end
            }
            decimateChunk16kTo8k(
                src: base.advanced(by: offset), count: buf.count - offset,
                carryOddSample: &carryOddSample, into: &chunk8k, append: true
            )
            decodedFrames += buf.count
            if chunk8k.count >= pass1BatchSamples8k {
                rawMasks.append(contentsOf: try lseend.push(chunk8k))
                chunk8k.removeAll(keepingCapacity: true)
            }
        }
        if completedMasks.isEmpty {
            completedMasks = try flushInterval()
        } else if decodedFrames > completedMasks.count * 1_600 {
            let realSteps = (decodedFrames + 1_599) / 1_600 - completedMasks.count
            completedMasks.append(contentsOf: try flushInterval().prefix(realSteps))
        }
        let mapped = pcmWriter?.finalizeForReading(simulateMapFailure: simulateMmapFail)
        let elapsed = Int((DispatchTime.now().uptimeNanoseconds - p1Start) / 1_000_000)
        return (completedMasks, rmsSteps, elapsed, plan?.islands, mapped)
    }
    defer { mappedPCM?.close() }
    malloc_zone_pressure_relief(nil, 0)

    let ambientByStep = pass1AmbientByStep(smoothed: smoothed, stepRMS: stepRMS, islands: pass1Islands)

    // Pass 2: Read windows directly from Pass-1 anonymous unlinked mmap (zero redundant AAC decode),
    // falling back seamlessly to SequentialAudioWindowReader on sparse tracks or any mmap/write failure.
    let p2Start = DispatchTime.now().uptimeNanoseconds
    let embedder = try Community1Embedder(modelDir: modelDir)
    let sequentialReader: SequentialAudioWindowReader? = (mappedPCM == nil)
        ? try SequentialAudioWindowReader(url: audioURL)
        : nil

    struct PendingSeg {
        let origIndex: Int
        let input: AnalyzeFileRequest.SegmentInput
        let quality: String
        let voicedMS: Int
        let embedding: [Float]?
        let dominantSlot: Int?
        let enrollEligible: Bool?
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

    struct PendingFBankItem {
        let origIndex: Int
        let input: AnalyzeFileRequest.SegmentInput
        let compactedSamples: [Float]
        let voicedMS: Int
        let dominantSlot: Int?
        let enrollEligible: Bool
    }
    let fbankMicroBatchSize = 8
    var fbankBatch: [PendingFBankItem] = []
    fbankBatch.reserveCapacity(fbankMicroBatchSize)

    func flushFBankBatch() throws {
        guard !fbankBatch.isEmpty else { return }
        let slices = fbankBatch.map { $0.compactedSamples[$0.compactedSamples.startIndex..<$0.compactedSamples.endIndex] }
        let featuresBatch = AnalyticalFBank.shared.computeFeaturesBatchParallel(slices)
        for (idx, pending) in fbankBatch.enumerated() {
            let vec = try embedder.extract(precomputedFBank: featuresBatch[idx])
            clusterInputs.append(OfflineSpeakerClusterer.InputItem(origIndex: pending.origIndex, embedding: vec, voicedMS: pending.voicedMS))
            working[pending.origIndex] = PendingSeg(
                origIndex: pending.origIndex,
                input: pending.input,
                quality: "speech",
                voicedMS: pending.voicedMS,
                embedding: vec,
                dominantSlot: pending.dominantSlot,
                enrollEligible: pending.enrollEligible
            )
        }
        fbankBatch.removeAll(keepingCapacity: true)
    }

    for origIdx in sortedIndices {
        try autoreleasepool {
            let seg = req.segments[origIdx]
            guard seg.end_ms > seg.start_ms, seg.start_ms >= 0, seg.end_ms <= Int.max / 16,
                  seg.start_ms / 100 < smoothed.count else {
                working[origIdx] = PendingSeg(origIndex: origIdx, input: seg, quality: "unresolved", voicedMS: 0, embedding: nil, dominantSlot: nil, enrollEligible: false)
                return
            }
            let summary = inspectOverlapAndSlot(smoothedMasks: smoothed, startMS: seg.start_ms, endMS: seg.end_ms)
            let overlaps = summary.overlapFraction >= 0.35
            if overlaps || summary.hasSecondaryTurn {
                working[origIdx] = PendingSeg(origIndex: origIdx, input: seg, quality: overlaps ? "overlap" : "unresolved", voicedMS: 0, embedding: nil, dominantSlot: summary.dominantSlot, enrollEligible: false)
                return
            }
            let samples: [Float]
            if let mappedPCM {
                samples = mappedPCM.readWindow(startMS: seg.start_ms, endMS: seg.end_ms)
            } else if let sequentialReader {
                samples = try sequentialReader.readWindow(startMS: seg.start_ms, endMS: seg.end_ms)
            } else {
                samples = []
            }
            guard !samples.isEmpty else {
                working[origIdx] = PendingSeg(origIndex: origIdx, input: seg, quality: "unresolved", voicedMS: 0, embedding: nil, dominantSlot: nil, enrollEligible: false)
                return
            }
            let ambIdx = min(max(0, seg.start_ms / 100), ambientByStep.count - 1)
            let ambient = ambientByStep[ambIdx]
            let slice = samples[samples.startIndex..<samples.endIndex]
            let compacted = compactDominantSpeech(
                samples16k: slice, summary: summary, ambientNoiseRMS: ambient,
                firstStepOffsetSamples: (seg.start_ms % 100) * 16
            )
            if try compacted.rejectedMultiSpeaker || embedder.differentSpeakers(in: slice, ranges: compacted.separated) {
                working[origIdx] = PendingSeg(origIndex: origIdx, input: seg, quality: "unresolved", voicedMS: 0, embedding: nil, dominantSlot: summary.dominantSlot, enrollEligible: false)
            } else if compacted.samples.count >= 24_000 && compacted.voicedMS >= 1_500 {
                if embedder.usesAnalyticalFBank {
                    fbankBatch.append(PendingFBankItem(
                        origIndex: origIdx,
                        input: seg,
                        compactedSamples: compacted.samples,
                        voicedMS: compacted.voicedMS,
                        dominantSlot: summary.dominantSlot,
                        enrollEligible: compacted.enrollEligible
                    ))
                    if fbankBatch.count >= fbankMicroBatchSize {
                        try flushFBankBatch()
                    }
                } else {
                    let compSlice = compacted.samples[compacted.samples.startIndex..<compacted.samples.endIndex]
                    let vec = try embedder.extract(samples16k: compSlice)
                    clusterInputs.append(OfflineSpeakerClusterer.InputItem(origIndex: origIdx, embedding: vec, voicedMS: compacted.voicedMS))
                    working[origIdx] = PendingSeg(origIndex: origIdx, input: seg, quality: "speech", voicedMS: compacted.voicedMS, embedding: vec, dominantSlot: summary.dominantSlot, enrollEligible: compacted.enrollEligible)
                }
            } else {
                working[origIdx] = PendingSeg(origIndex: origIdx, input: seg, quality: "short", voicedMS: compacted.voicedMS, embedding: nil, dominantSlot: summary.dominantSlot, enrollEligible: false)
            }
        }
    }
    try flushFBankBatch()

    let clusterer = OfflineSpeakerClusterer(threshold: req.cluster_threshold ?? OfflineSpeakerClusterer.defaultThreshold)
    let assignedByOrigIndex = clusterer.cluster(clusterInputs)

    // Causally evaluate recency-matched LS-EEND slot fallback in time order (sortedIndices),
    // then emit results in original request order.
    var slotToGroupVotes: [Int: [String: Int]] = [:]
    var lastSlotEndMS: [Int: Int] = [:]
    var lastSlotGroup: [Int: String] = [:]
    var outputsByOrigIndex = [SegmentResultOutput?](repeating: nil, count: req.segments.count)
    var activeIslandCursor = 0
    var lastIslandID: Int? = nil

    for origIdx in sortedIndices {
        guard let item = working[origIdx] else { continue }
        let sMS = item.input.start_ms
        let eMS = item.input.end_ms
        if let islands = pass1Islands, !islands.isEmpty {
            let segStep = max(0, sMS / 100)
            while activeIslandCursor < islands.count && islands[activeIslandCursor].endStep <= segStep {
                activeIslandCursor += 1
            }
            let curIslandID: Int? = (activeIslandCursor < islands.count && segStep >= islands[activeIslandCursor].startStep)
                ? activeIslandCursor
                : nil
            if curIslandID != lastIslandID {
                slotToGroupVotes.removeAll(keepingCapacity: true)
                lastSlotEndMS.removeAll(keepingCapacity: true)
                lastSlotGroup.removeAll(keepingCapacity: true)
                lastIslandID = curIslandID
            }
        }
        if item.quality == "speech", let vec = item.embedding {
            if let finalGroup = assignedByOrigIndex[item.origIndex] {
                if let slot = item.dominantSlot {
                    slotToGroupVotes[slot, default: [:]][finalGroup, default: 0] += 1
                    lastSlotEndMS[slot] = eMS
                    lastSlotGroup[slot] = finalGroup
                }
                outputsByOrigIndex[origIdx] = SegmentResultOutput(
                    segment_id: item.input.segment_id,
                    quality: "speech",
                    group: finalGroup,
                    voiced_ms: item.voicedMS,
                    embedding: vec,
                    enroll_eligible: item.enrollEligible
                )
            } else {
                if let slot = item.dominantSlot {
                    lastSlotGroup[slot] = nil
                }
                outputsByOrigIndex[origIdx] = SegmentResultOutput(
                    segment_id: item.input.segment_id,
                    quality: "unresolved",
                    group: nil,
                    voiced_ms: item.voicedMS,
                    embedding: nil,
                    enroll_eligible: item.enrollEligible
                )
            }
        } else if item.quality == "short" {
            let durMS = eMS - sMS
            var resolvedGID: String? = nil
            if durMS < 2_200,
               item.voicedMS >= 400,
               let slot = item.dominantSlot,
               let lastEnd = lastSlotEndMS[slot],
               sMS >= lastEnd,
               (sMS - lastEnd) <= 4_000,
               let votes = slotToGroupVotes[slot],
               let top = votes.max(by: { $0.value != $1.value ? $0.value < $1.value : $0.key > $1.key }) {
                let totalVotes = votes.values.reduce(0, +)
                if totalVotes > 0 && top.value * 4 >= totalVotes * 3 && lastSlotGroup[slot] == top.key {
                    resolvedGID = top.key
                }
            }
            if let gid = resolvedGID {
                outputsByOrigIndex[origIdx] = SegmentResultOutput(
                    segment_id: item.input.segment_id,
                    quality: "speech",
                    group: gid,
                    voiced_ms: item.voicedMS,
                    embedding: nil,
                    enroll_eligible: false
                )
            } else {
                outputsByOrigIndex[origIdx] = SegmentResultOutput(
                    segment_id: item.input.segment_id,
                    quality: "unresolved",
                    group: nil,
                    voiced_ms: item.voicedMS,
                    embedding: nil,
                    enroll_eligible: false
                )
            }
        } else {
            if let slot = item.dominantSlot {
                lastSlotGroup[slot] = nil
            }
            outputsByOrigIndex[origIdx] = SegmentResultOutput(
                segment_id: item.input.segment_id,
                quality: item.quality,
                group: nil,
                voiced_ms: item.voicedMS,
                embedding: nil,
                enroll_eligible: item.enrollEligible
            )
        }
    }

    let fullResults = outputsByOrigIndex.compactMap { $0 }

    // Accumulate per-group embeddings in exact original request order so medoid tie-breaking
    // matches legacy coordinator-side accumulation bit-for-bit.
    var embeddingsByGroup: [String: [[Float]]] = [:]
    for row in fullResults {
        if let gid = row.group, let vec = row.embedding, vec.count == SpeakerGroupMedoid.defaultDimension {
            embeddingsByGroup[gid, default: []].append(vec)
        }
    }
    let groupQueries = SpeakerGroupMedoid.computeGroupQueries(embeddingsByGroup: embeddingsByGroup)
    let omitSegEmbeddings = (req.omit_segment_embeddings == true)
    let results: [SegmentResultOutput]
    if omitSegEmbeddings {
        results = fullResults.map { row in
            SegmentResultOutput(
                request_id: row.request_id,
                start_ms: row.start_ms,
                end_ms: row.end_ms,
                revision: row.revision,
                retryable: row.retryable,
                retry_reason: row.retry_reason,
                segment_id: row.segment_id,
                quality: row.quality,
                group: row.group,
                voiced_ms: row.voiced_ms,
                embedding: nil,
                enroll_eligible: row.enroll_eligible,
                merged_from: row.merged_from
            )
        }
    } else {
        results = fullResults
    }

    let pass2MS = Int((DispatchTime.now().uptimeNanoseconds - p2Start) / 1_000_000)
    let response = AnalyzeFileResponse(
        ok: true,
        model_generation: SpeakerModelManifest.productionEmbeddingGeneration.uuidString,
        pass1_ms: pass1MS,
        pass2_ms: pass2MS,
        segments: results,
        group_queries: groupQueries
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

private final class UtilityModelCache {
    private var cachedModelDir: String?
    private var lseend: ProductionLSEEND?
    private var embedder: Community1Embedder?

    func getLSEEND(modelDir: URL) throws -> ProductionLSEEND {
        if cachedModelDir != modelDir.path {
            invalidate()
            cachedModelDir = modelDir.path
        }
        if let existing = lseend {
            try existing.reset()
            return existing
        }
        let loaded = try ProductionLSEEND(modelDir: modelDir)
        lseend = loaded
        return loaded
    }

    func getEmbedder(modelDir: URL) throws -> Community1Embedder {
        if cachedModelDir != modelDir.path {
            invalidate()
            cachedModelDir = modelDir.path
        }
        if let existing = embedder {
            return existing
        }
        let loaded = try Community1Embedder(modelDir: modelDir)
        embedder = loaded
        return loaded
    }

    func invalidate() {
        lseend = nil
        embedder = nil
        cachedModelDir = nil
    }
}

// Read only the approved interval. The general purpose sequential reader prefetches
// outside the cut and must not be used for a bounded enrollment.
private func readEnrollmentCut(_ url: URL, start: Int, end: Int) throws -> [Float] {
    let file = try AVAudioFile(forReading: url)
    let format = file.processingFormat
    let first = Int64(ceil(Double(start) * format.sampleRate / 1000))
    let last = Int64(floor(Double(end) * format.sampleRate / 1000))
    guard first >= 0, last > first, last <= file.length, last - first <= 3_840_000,
          let input = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(last - first)),
          let mono = AVAudioFormat(standardFormatWithSampleRate: 16000, channels: 1),
          let converter = AVAudioConverter(from: format, to: mono),
          let output = AVAudioPCMBuffer(pcmFormat: mono, frameCapacity: AVAudioFrameCount((end - start) * 16))
    else { throw WorkerEngineError.audioLoadFailed }
    file.framePosition = first
    guard file.framePosition == first else { throw WorkerEngineError.audioLoadFailed }
    try file.read(into: input, frameCount: input.frameCapacity)
    guard input.frameLength == input.frameCapacity else { throw WorkerEngineError.audioLoadFailed }
    var supplied = false
    var error: NSError?
    let status = converter.convert(to: output, error: &error) { _, state in
        if supplied { state.pointee = .endOfStream; return nil }
        supplied = true
        state.pointee = .haveData
        return input
    }
    // Both source edges round inward. Never extend the source to fill a fractional frame.
    guard status != .error, output.frameLength + 2 >= output.frameCapacity,
          let samples = output.floatChannelData?[0] else { throw WorkerEngineError.audioLoadFailed }
    return Array(UnsafeBufferPointer(start: samples, count: Int(output.frameLength)))
}

private func executeEmbedCut(_ req: EmbedCutRequest, cache: UtilityModelCache?,
                             snapshot: [Float]? = nil) throws -> EmbedCutResponse {
    let duration = req.end_ms - req.start_ms
    guard req.start_ms >= 0, duration >= 2_500, duration <= 30_000 else {
        throw WorkerEngineError.invalidRequest("window_duration")
    }
    let modelDir = URL(fileURLWithPath: req.model_dir, isDirectory: true)
    let audioURL = URL(fileURLWithPath: req.audio_path)

    // Pre-model audio decode & exact lower-bound voiced pre-filter:
    // Reject truncated, missing, or silent cuts (<2s above hard 0.0016 speechRMS floor) in ~1-2ms
    // BEFORE loading LS-EEND, FBank, or Embedding CoreML models.
    let decodeStart = DispatchTime.now().uptimeNanoseconds
    let prerollStartMS = req.bounded == true ? req.start_ms : max(0, req.start_ms - 500)
    let decoded16k: [Float]
    if let snapshot {
        guard req.bounded == true, snapshot.count == duration * 16 else { throw WorkerEngineError.audioLoadFailed }
        decoded16k = snapshot
    } else if req.bounded == true {
        decoded16k = try readEnrollmentCut(audioURL, start: req.start_ms, end: req.end_ms)
    } else if req.full_decode_reference == true {
        decoded16k = try loadMonoAudioFullStreamSlice(audioURL, startMS: prerollStartMS, endMS: req.end_ms)
    } else {
        decoded16k = try loadMonoAudioWindow(audioURL, startMS: prerollStartMS, endMS: req.end_ms)
    }
    guard !decoded16k.isEmpty else { throw WorkerEngineError.audioLoadFailed }

    let cutSampleOffset = min(decoded16k.count, max(0, req.start_ms - prerollStartMS) * 16)
    let cutSamples = decoded16k[cutSampleOffset..<decoded16k.count]
    guard !cutSamples.isEmpty else { throw WorkerEngineError.audioLoadFailed }
    guard cutSamples.count >= 32_000 else {
        throw WorkerEngineError.invalidRequest("insufficient_speech")
    }
    // computeLockedSpeechThreshold clamps speechRMS >= 0.0016 unconditionally, and selectAndTaperDominantSteps
    // selects a tapered subset of cutSamples on exact 100ms (10x10ms) boundaries, so compacted.voicedMS can
    // never exceed voicedDurationMS(cutSamples, speechRMS: 0.0016).
    let maxPossibleVoicedMS = voicedDurationMS(cutSamples, speechRMS: 0.0016)
    guard maxPossibleVoicedMS >= 2_000 else {
        throw WorkerEngineError.invalidRequest("insufficient_speech")
    }
    let decodeElapsedNS = DispatchTime.now().uptimeNanoseconds - decodeStart

    // Lazy-load LS-EEND first; preserve full Tier-A single-speaker purity validation.
    let lseend: ProductionLSEEND
    if let cache {
        lseend = try cache.getLSEEND(modelDir: modelDir)
    } else {
        lseend = try ProductionLSEEND(modelDir: modelDir)
    }
    let lseendStart = DispatchTime.now().uptimeNanoseconds

    var rawMasks = try lseend.push(decimate16kTo8k(decoded16k))
    rawMasks.append(contentsOf: try lseend.finish())
    let maxSteps = (decoded16k.count + 1599) / 1600
    if rawMasks.count > maxSteps {
        rawMasks.removeSubrange(maxSteps..<rawMasks.count)
    }
    let smoothed = ProductionLSEEND.medianSmooth(rawMasks)

    var quietStepRMS: [Double] = []
    for stepIdx in 0..<smoothed.count where smoothed[stepIdx] == 0 {
        let sLo = stepIdx * 1600
        let sHi = min(decoded16k.count, sLo + 1600)
        guard sHi > sLo else { continue }
        let rms = computeSliceRMS(decoded16k[sLo..<sHi])
        if rms >= 0.0001 && rms <= 0.0045 {
            quietStepRMS.append(rms)
        }
    }
    let ambientNoise: Double?
    if quietStepRMS.count >= 5 {
        let sortedQ = quietStepRMS.sorted()
        ambientNoise = sortedQ[sortedQ.count / 2]
    } else {
        ambientNoise = nil
    }

    let cutStepOffset = max(0, req.start_ms - prerollStartMS) / 100
    let cutStepCount = max(1, (cutSamples.count + 1599) / 1600)
    let cutSummary = summarizeMaskWindow(
        smoothedMasks: smoothed,
        loStep: cutStepOffset,
        hiStep: cutStepOffset + cutStepCount
    )

    if cutSummary.hasSecondaryTurn || cutSummary.overlapFraction >= 0.25 ||
       (cutSummary.singleSpeakerSteps >= 4 && cutSummary.dominantSlotShare < 0.75) {
        throw WorkerEngineError.invalidRequest("multi_speaker_segment")
    }
    let compacted = compactDominantSpeech(samples16k: cutSamples, summary: cutSummary, ambientNoiseRMS: ambientNoise)
    if compacted.rejectedMultiSpeaker {
        throw WorkerEngineError.invalidRequest("multi_speaker_segment")
    }
    guard cutSummary.singleSpeakerSteps >= 10,
          cutSummary.dominantSlotShare >= 0.75,
          compacted.samples.count >= 32_000,
          compacted.voicedMS >= 2_000 else {
        throw WorkerEngineError.invalidRequest("insufficient_speech")
    }
    let lseendElapsedNS = DispatchTime.now().uptimeNanoseconds - lseendStart

    // Lazy-load Community-1 FBank + Embedding ONLY after LS-EEND single-speaker purity passes.
    let embedder: Community1Embedder
    if let cache {
        embedder = try cache.getEmbedder(modelDir: modelDir)
    } else {
        embedder = try Community1Embedder(modelDir: modelDir)
    }
    let embedStart = DispatchTime.now().uptimeNanoseconds
    if try embedder.differentSpeakers(in: cutSamples, ranges: compacted.separated) {
        throw WorkerEngineError.invalidRequest("multi_speaker_segment")
    }
    let vec = try embedder.extract(samples16k: compacted.samples[...])
    let embedElapsedNS = DispatchTime.now().uptimeNanoseconds - embedStart

    let engineMS = Int((decodeElapsedNS + lseendElapsedNS + embedElapsedNS) / 1_000_000)
    return EmbedCutResponse(
        ok: true,
        request_id: req.request_id,
        voiced_ms: compacted.voicedMS,
        engine_ms: engineMS,
        model_generation: SpeakerModelManifest.productionEmbeddingGeneration.uuidString,
        embedding: vec
    )
}

private func handleEmbedCut(_ data: Data) throws {
    let req = try JSONDecoder().decode(EmbedCutRequest.self, from: data)
    let response = try executeEmbedCut(req, cache: nil)
    let encoded = try JSONEncoder().encode(response)
    try FileHandle.standardOutput.write(contentsOf: encoded + Data([10]))
}

private func workerErrorCode(for error: Error) -> String {
    switch error {
    case WorkerEngineError.invalidRequest(let r): return r
    case WorkerEngineError.audioLoadFailed: return "audio_load_failed"
    case WorkerEngineError.modelUnavailable, SpeakerPinnedCoreML.Rejection.unavailable: return "model_unavailable"
    case SpeakerPinnedCoreML.Rejection.unapproved: return "model_unapproved"
    default: return "worker_error"
    }
}

private func writeUtilityError(requestID: String?, code: String) {
    var obj: [String: Any] = ["ok": false, "error": code]
    if let requestID { obj["request_id"] = requestID }
    if let data = try? JSONSerialization.data(withJSONObject: obj) {
        try? FileHandle.standardOutput.write(contentsOf: data + Data([10]))
    }
}

/// Persistent single-instance NDJSON utility session for repeated `embed_cut` calls.
/// Keeps verified LS-EEND + Community-1 models resident in memory across cuts and exits cleanly on
/// idle timeout (default 60s), parent exit (`host_pid`), stdin EOF, `shutdown` command, or SIGTERM.
private func handleUtilitySession() throws {
    let args = CommandLine.arguments
    var idleTimeoutMS: UInt64 = 60_000
    var hostPID: Int32 = 0
    if let idx = args.firstIndex(of: "--idle-timeout-ms"), idx + 1 < args.count,
       let parsed = UInt64(args[idx + 1]) {
        idleTimeoutMS = max(500, min(600_000, parsed))
    }
    if let idx = args.firstIndex(of: "--host-pid"), idx + 1 < args.count,
       let parsed = Int32(args[idx + 1]), parsed > 1 {
        hostPID = parsed
    }

    let readyBytes = Data("{\"type\":\"ready\",\"protocol\":1}\n".utf8)
    try FileHandle.standardOutput.write(contentsOf: readyBytes)

    let cache = UtilityModelCache()
    defer { cache.invalidate() }

    var splitter = ByteLineSplitter(maxLineBytes: 1_048_576, initialCapacity: 4_096)
    var readBuf = [UInt8](repeating: 0, count: 16_384)
    var lastActivityNS = DispatchTime.now().uptimeNanoseconds
    var shouldExit = false

    while !shouldExit {
        var pfd = pollfd(fd: STDIN_FILENO, events: Int16(POLLIN), revents: 0)
        let rc = Darwin.poll(&pfd, 1, 250)
        if rc < 0 {
            if errno == EINTR { continue }
            break
        }
        if rc == 0 {
            let ppid = getppid()
            if ppid <= 1 || (hostPID > 1 && ppid != hostPID) {
                break
            }
            let idleMS = (DispatchTime.now().uptimeNanoseconds - lastActivityNS) / 1_000_000
            if idleMS >= idleTimeoutMS {
                break
            }
            continue
        }
        let n = readBuf.withUnsafeMutableBytes { raw in
            Darwin.read(STDIN_FILENO, raw.baseAddress!, raw.count)
        }
        if n <= 0 {
            if n < 0 && errno == EINTR { continue }
            break
        }
        let chunk = Data(readBuf[0..<n])
        let ok = splitter.append(chunk) { line in
            guard !shouldExit else { return }
            lastActivityNS = DispatchTime.now().uptimeNanoseconds
            if line.isEmpty { return }
            guard let meta = try? JSONSerialization.jsonObject(with: line) as? [String: Any] else {
                writeUtilityError(requestID: nil, code: "invalid_json")
                return
            }
            let reqID = meta["request_id"] as? String
            let cmd = meta["cmd"] as? String
            let mode = meta["mode"] as? String
            if cmd == "shutdown" || mode == "shutdown" {
                let ack = Data("{\"ok\":true,\"status\":\"shutdown\"}\n".utf8)
                try? FileHandle.standardOutput.write(contentsOf: ack)
                shouldExit = true
                return
            }
            guard mode == "embed_cut" else {
                writeUtilityError(requestID: reqID, code: "unknown_mode")
                return
            }
            autoreleasepool {
                do {
                    let req = try JSONDecoder().decode(EmbedCutRequest.self, from: line)
                    let response = try executeEmbedCut(req, cache: cache)
                    let encoded = try JSONEncoder().encode(response)
                    try FileHandle.standardOutput.write(contentsOf: encoded + Data([10]))
                } catch {
                    let code = workerErrorCode(for: error)
                    if code == "model_unavailable" || code == "model_unapproved" {
                        cache.invalidate()
                    }
                    writeUtilityError(requestID: reqID, code: code)
                }
            }
            lastActivityNS = DispatchTime.now().uptimeNanoseconds
        }
        if !ok {
            writeUtilityError(requestID: nil, code: "line_too_long")
            break
        }
    }
}

/// Fixed-capacity circular ring buffer for 16 kHz mono Float32 PCM (O(1) append, zero memmove shifts).
private struct FloatCircularRingBuffer {
    let capacity: Int
    private var storage: [Float]
    private var writeCursor = 0
    private(set) var count = 0

    init(capacity: Int) {
        self.capacity = capacity
        self.storage = [Float](repeating: 0, count: capacity)
    }

    var isEmpty: Bool { count == 0 }

    mutating func clear() {
        writeCursor = 0
        count = 0
    }

    mutating func replace(with samples: [Float]) {
        clear()
        _ = append(samples[...])
    }

    /// Appends `samples` and returns the number of oldest buffered samples overwritten (evicted).
    @discardableResult
    mutating func append(_ samples: ArraySlice<Float>) -> Int {
        let n = samples.count
        guard n > 0 else { return 0 }
        let evicted = max(0, count + n - capacity)
        if n >= capacity {
            let tailStart = samples.index(samples.endIndex, offsetBy: -capacity)
            let tail = samples[tailStart...]
            tail.withUnsafeBufferPointer { src in
                storage.withUnsafeMutableBufferPointer { dst in
                    guard let s = src.baseAddress, let d = dst.baseAddress else { return }
                    d.update(from: s, count: capacity)
                }
            }
            writeCursor = 0
            count = capacity
            return evicted
        }
        let firstPart = min(n, capacity - writeCursor)
        let secondPart = n - firstPart
        samples.withUnsafeBufferPointer { src in
            storage.withUnsafeMutableBufferPointer { dst in
                guard let s = src.baseAddress, let d = dst.baseAddress else { return }
                d.advanced(by: writeCursor).update(from: s, count: firstPart)
                if secondPart > 0 {
                    d.update(from: s.advanced(by: firstPart), count: secondPart)
                }
            }
        }
        writeCursor = (writeCursor + n) % capacity
        count = min(capacity, count + n)
        return evicted
    }

    /// Appends `zeroCount` zeros in-place without temporary allocation, returning evicted sample count.
    @discardableResult
    mutating func appendZeros(_ zeroCount: Int) -> Int {
        guard zeroCount > 0 else { return 0 }
        let evicted = max(0, count + zeroCount - capacity)
        if zeroCount >= capacity {
            storage.withUnsafeMutableBufferPointer { dst in
                guard let d = dst.baseAddress else { return }
                d.update(repeating: 0, count: capacity)
            }
            writeCursor = 0
            count = capacity
            return evicted
        }
        let firstPart = min(zeroCount, capacity - writeCursor)
        let secondPart = zeroCount - firstPart
        storage.withUnsafeMutableBufferPointer { dst in
            guard let d = dst.baseAddress else { return }
            d.advanced(by: writeCursor).update(repeating: 0, count: firstPart)
            if secondPart > 0 {
                d.update(repeating: 0, count: secondPart)
            }
        }
        writeCursor = (writeCursor + zeroCount) % capacity
        count = min(capacity, count + zeroCount)
        return evicted
    }

    func readSlice(_ lo: Int, _ hi: Int) -> [Float] {
        let len = hi - lo
        guard len > 0, lo >= 0, hi <= count else { return [] }
        let oldest = (count == capacity) ? writeCursor : 0
        let start = (oldest + lo) % capacity
        let firstPart = min(len, capacity - start)
        let secondPart = len - firstPart
        var out = [Float](repeating: 0, count: len)
        storage.withUnsafeBufferPointer { src in
            out.withUnsafeMutableBufferPointer { dst in
                guard let s = src.baseAddress, let d = dst.baseAddress else { return }
                d.update(from: s.advanced(by: start), count: firstPart)
                if secondPart > 0 {
                    d.advanced(by: firstPart).update(from: s, count: secondPart)
                }
            }
        }
        return out
    }

    func computeRMS(_ lo: Int, _ hi: Int) -> Double {
        let len = hi - lo
        guard len > 0, lo >= 0, hi <= count else { return 0.0 }
        let oldest = (count == capacity) ? writeCursor : 0
        let start = (oldest + lo) % capacity
        let firstPart = min(len, capacity - start)
        let secondPart = len - firstPart
        var energy = 0.0
        storage.withUnsafeBufferPointer { src in
            guard let s = src.baseAddress else { return }
            for i in 0..<firstPart {
                let d = Double(s[start + i])
                energy += d * d
            }
            for i in 0..<secondPart {
                let d = Double(s[i])
                energy += d * d
            }
        }
        let rms = sqrt(energy / Double(len))
        return rms.isFinite ? rms : 0.0
    }
}

/// Cursor-indexed Float FIFO buffer eliminating O(N) `removeFirst(take)` memmove storms
/// while preserving `.count` for bounded-cap invariants.
private struct FloatCursorBuffer {
    private var storage: [Float] = []
    private var head: Int = 0

    var count: Int { storage.count - head }
    var isEmpty: Bool { head >= storage.count }

    mutating func append(_ samples: ArraySlice<Float>) {
        guard !samples.isEmpty else { return }
        maybeCompact(incoming: samples.count)
        storage.append(contentsOf: samples)
    }

    mutating func appendZeros(_ zeroCount: Int) {
        guard zeroCount > 0 else { return }
        maybeCompact(incoming: zeroCount)
        storage.reserveCapacity(storage.count + zeroCount)
        storage.append(contentsOf: repeatElement(Float(0), count: zeroCount))
    }

    mutating func popPrefix(_ take: Int) -> [Float] {
        let n = min(take, count)
        guard n > 0 else { return [] }
        let out = Array(storage[head..<(head + n)])
        head += n
        trimIfNeeded()
        return out
    }

    mutating func dropFirst(_ dropCount: Int) {
        let n = min(dropCount, count)
        guard n > 0 else { return }
        head += n
        trimIfNeeded()
    }

    mutating func drainAll() -> [Float] {
        guard count > 0 else {
            removeAll(keepingCapacity: true)
            return []
        }
        let out: [Float]
        if head == 0 {
            out = storage
            storage = []
        } else {
            out = Array(storage[head..<storage.count])
            removeAll(keepingCapacity: true)
        }
        return out
    }

    mutating func removeAll(keepingCapacity: Bool = true) {
        let keep = keepingCapacity && storage.capacity <= 1_048_576
        storage.removeAll(keepingCapacity: keep)
        head = 0
    }

    private mutating func maybeCompact(incoming: Int) {
        if head == storage.count {
            removeAll(keepingCapacity: true)
        } else if head > 0 && storage.count + incoming > storage.capacity && head >= 16_384 {
            compact()
        }
    }

    private mutating func trimIfNeeded() {
        if head == storage.count {
            removeAll(keepingCapacity: true)
        } else if head >= 65_536 && head * 2 >= storage.count {
            compact()
        }
    }

    private mutating func compact() {
        let remaining = storage.count - head
        if remaining > 0 {
            storage.withUnsafeMutableBufferPointer { buf in
                guard let base = buf.baseAddress else { return }
                memmove(base, base.advanced(by: head), remaining * MemoryLayout<Float>.size)
            }
            storage.removeLast(head)
        } else {
            removeAll(keepingCapacity: true)
        }
        head = 0
    }
}

/// Bounded ring buffer holding the last 45 seconds of 16 kHz mono PCM + time-aligned 10 Hz LS-EEND masks,
/// with authorized-start floor, explicit dropped-frame gap subtraction, and condition-based watermark waiting.
private final class LiveAudioState: @unchecked Sendable {
    private let cond = NSCondition()
    private let maxSamples = 45 * 16_000
    private var ringBuffer: FloatCircularRingBuffer
    // Compatibility accessor used by concatenated white-box unit smoke tests.
    private var ring: [Float] {
        get { ringBuffer.readSlice(0, ringBuffer.count) }
        set { ringBuffer.replace(with: newValue) }
    }
    private var ringStartFrame: UInt64 = 0
    private var authorizedStartFrame: UInt64
    private var authorizedPinned: Bool
    private var maxIngestedFrame: UInt64 = 0
    private var gapRanges: [(start: UInt64, end: UInt64)] = []
    private var rawMasks: [UInt16] = []
    private var masksStartStep: Int = 0
    private var masksFeedEndFrame: UInt64 = 0
    private var masksInitialized = false
    private let lseend: ProductionLSEEND?
    private let testPeekMasks: ((Int) -> [UInt16])?
    private let testFlushMasks: (() -> [UInt16])?
    private let lseendLock = NSLock()
    private var residual16k = FloatCursorBuffer()
    private var stopped = false
    private var inputFlushed = false
    private var maskWorkerStarted = false
    private var maskWorkerBusy = false
    private var maskWorkerGeneration: UInt64 = 0
    private var maskEpoch: UInt64 = 0
    private var pendingLSEENDReset = false
    private var ambientAlignedStep: Int = 0
    private var ambientNoiseRMS: Double = 0.0
    private var ambientStepCount: Int = 0
    private var ambientEpoch: UInt64 = 0

    init(
        lseend: ProductionLSEEND?,
        authorizedStartFrame: UInt64? = nil,
        testPeekMasks: ((Int) -> [UInt16])? = nil,
        testFlushMasks: (() -> [UInt16])? = nil
    ) {
        self.lseend = lseend
        self.testPeekMasks = testPeekMasks
        self.testFlushMasks = testFlushMasks
        if let floor = authorizedStartFrame {
            self.authorizedStartFrame = floor
            self.authorizedPinned = true
        } else {
            self.authorizedStartFrame = 0
            self.authorizedPinned = false
        }
        self.ringBuffer = FloatCircularRingBuffer(capacity: maxSamples)
    }

    func signalStop() {
        cond.lock()
        stopped = true
        cond.broadcast()
        cond.unlock()
    }

    func waitForWatermark(
        targetEndFrame16k: UInt64,
        startMS: Int? = nil,
        endMS: Int? = nil,
        timeoutSeconds: TimeInterval = 0.40
    ) {
        let deadline = Date(timeIntervalSinceNow: timeoutSeconds)
        let maskRange: (lo: Int, hi: Int, needed: Int)? = {
            guard let s = startMS, let e = endMS, e > s else { return nil }
            let lo = max(0, s / 100)
            let hi = max(lo + 1, (e + 99) / 100)
            return (lo, hi, max(1, hi - lo))
        }()
        cond.lock()
        while !stopped {
            let audioReady = maxIngestedFrame >= targetEndFrame16k || inputFlushed
            let workerIdle = !maskWorkerBusy && residual16k.count < 1600
            var masksReady = true
            if let mr = maskRange {
                let rawCovered = max(0, min(mr.hi, masksStartStep + rawMasks.count) - max(mr.lo, masksStartStep))
                if Double(rawCovered) / Double(mr.needed) < 0.80 {
                    let peekableEnd = (masksInitialized && !pendingLSEENDReset)
                        ? Int(masksFeedEndFrame / 1600)
                        : (masksStartStep + rawMasks.count)
                    let peekableCovered = max(0, min(mr.hi, peekableEnd) - max(mr.lo, masksStartStep))
                    let canWaitForMore = maskWorkerBusy
                        || residual16k.count >= 1600
                        || (!inputFlushed && Double(peekableCovered) / Double(mr.needed) < 0.80)
                    if canWaitForMore {
                        masksReady = false
                    }
                }
            }
            if audioReady && workerIdle && masksReady {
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
        cond.broadcast()
        let waitDeadline = Date(timeIntervalSinceNow: 1.0)
        while !stopped && maskWorkerBusy {
            if !cond.wait(until: waitDeadline) { break }
        }
        guard !stopped, !maskWorkerBusy, masksInitialized, lseend != nil || testFlushMasks != nil else {
            cond.broadcast()
            cond.unlock()
            return
        }
        let tail16 = residual16k.drainAll()
        let epochSnap = maskEpoch
        let shouldReset = pendingLSEENDReset
        pendingLSEENDReset = false
        let maxAllowedSteps = Int((masksFeedEndFrame + 1599) / 1600)
        maskWorkerBusy = true
        maskWorkerGeneration &+= 1
        cond.unlock()

        var flushedMasks: [UInt16] = []
        lseendLock.lock()
        if let lseend {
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
        } else if let testFlushMasks {
            flushedMasks.append(contentsOf: testFlushMasks())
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
            let chunk16 = residual16k.popPrefix(take)
            let epochSnap = maskEpoch
            let shouldReset = pendingLSEENDReset
            pendingLSEENDReset = false
            maskWorkerBusy = true
            maskWorkerGeneration &+= 1
            cond.unlock()

            lseendLock.lock()
            let masks: [UInt16]?
            if let lseend {
                if shouldReset {
                    try? lseend.reset()
                }
                let chunk8 = decimate16kTo8k(chunk16)
                masks = try? lseend.push(chunk8)
            } else {
                masks = nil
            }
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
        var effSamples = samples[...]
        if authorizedPinned {
            let pktEnd = startFrame + UInt64(samples.count)
            if pktEnd <= authorizedStartFrame {
                return
            }
            if startFrame < authorizedStartFrame {
                let skip = Int(authorizedStartFrame - startFrame)
                effStart = authorizedStartFrame
                effSamples = samples.dropFirst(skip)
            }
        } else {
            authorizedStartFrame = startFrame
            authorizedPinned = true
        }

        // 1. Maintain exact 16 kHz circular ring buffer timeline & record explicit gap ranges (dropped packets != speech).
        if ringBuffer.isEmpty {
            ringStartFrame = effStart
        } else {
            let expected = ringStartFrame + UInt64(ringBuffer.count)
            if effStart > expected {
                let gap = effStart - expected
                gapRanges.append((start: expected, end: effStart))
                if gap >= UInt64(maxSamples) {
                    ringBuffer.clear()
                    ringStartFrame = effStart
                } else {
                    let gapEvicted = ringBuffer.appendZeros(Int(gap))
                    ringStartFrame += UInt64(gapEvicted)
                }
            } else if effStart < expected {
                // Overlapping/duplicate packet: trim already-ingested prefix.
                let overlap = Int(expected - effStart)
                if overlap >= effSamples.count { return }
                effStart = expected
                effSamples = effSamples.dropFirst(overlap)
            }
        }
        let evicted = ringBuffer.append(effSamples)
        if evicted > 0 {
            ringStartFrame += UInt64(evicted)
        }
        if !gapRanges.isEmpty {
            gapRanges.removeAll { $0.end <= ringStartFrame }
        }
        maxIngestedFrame = max(maxIngestedFrame, ringStartFrame + UInt64(ringBuffer.count))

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
                residual16k.appendZeros(Int(gap))
            }
        } else if maskStart < masksFeedEndFrame {
            let overlap = Int(masksFeedEndFrame - maskStart)
            if overlap >= maskSamples.count {
                maskSamples = samples[samples.endIndex...]
            } else {
                maskStart = masksFeedEndFrame
                maskSamples = maskSamples.dropFirst(overlap)
            }
        }
        if !maskSamples.isEmpty {
            residual16k.append(maskSamples)
            masksFeedEndFrame = max(masksFeedEndFrame, maskStart + UInt64(maskSamples.count))
            if residual16k.count > maxSamples {
                let dropSteps = (residual16k.count - maxSamples + 1599) / 1600
                let dropSamples = min(residual16k.count, dropSteps * 1600)
                residual16k.dropFirst(dropSamples)
                rawMasks.removeAll(keepingCapacity: true)
                masksStartStep = Int((masksFeedEndFrame - UInt64(residual16k.count)) / 1600)
                maskEpoch &+= 1
                pendingLSEENDReset = true
            }
        }
        if !maskWorkerStarted && residual16k.count >= 1600 && lseend != nil {
            maskWorkerStarted = true
            startMaskWorkerLocked()
        }
    }

    func extractWindow(startMS: Int, endMS: Int) -> (samples: [Float]?, overlapFraction: Double, dominantSlot: Int?, maskEpoch: UInt64) {
        let res = extractWindowWithStatus(startMS: startMS, endMS: endMS)
        return (res.samples, res.summary.overlapFraction, res.summary.dominantSlot, res.maskEpoch)
    }

    func extractWindowWithStatus(
        startMS: Int,
        endMS: Int,
        exact: Bool = false
    ) -> (samples: [Float]?, summary: MaskWindowSummary, maskEpoch: UInt64, audioIncomplete: Bool, masksIncomplete: Bool, ambientNoise: Double?) {
        cond.lock()
        var holdingCond = true
        defer {
            if holdingCond { cond.unlock() }
        }
        var currentEpoch = maskEpoch
        if ambientEpoch != currentEpoch {
            ambientEpoch = currentEpoch
            ambientAlignedStep = 0
            ambientNoiseRMS = 0.0
            ambientStepCount = 0
        }

        // Advance O(1) 1:1 time-aligned ambient noise floor bounded strictly to the 45 s PCM ring (<= 454 steps).
        let initialFloorFrame = max(ringStartFrame, authorizedStartFrame)
        let initialRingEnd = ringStartFrame + UInt64(ringBuffer.count)
        let minRingStep = Int((initialFloorFrame + 1599) / 1600)
        ambientAlignedStep = max(ambientAlignedStep, masksStartStep + 2, minRingStep)
        let maxAlignedMaskStep = masksStartStep + rawMasks.count - 2
        while ambientAlignedStep < maxAlignedMaskStep {
            let stepStartFrame = UInt64(ambientAlignedStep) * 1600
            let stepEndFrame = stepStartFrame + 1600
            guard stepEndFrame <= initialRingEnd else { break }
            let rel = ambientAlignedStep - masksStartStep
            let smMask = ProductionLSEEND.maj5(
                rawMasks[rel - 2],
                rawMasks[rel - 1],
                rawMasks[rel],
                rawMasks[rel + 1],
                rawMasks[rel + 2]
            )
            if smMask == 0 && !gapRanges.contains(where: { $0.start < stepEndFrame && $0.end > stepStartFrame }) {
                let rLo = Int(stepStartFrame - ringStartFrame)
                let rHi = Int(stepEndFrame - ringStartFrame)
                let stepRMS = ringBuffer.computeRMS(rLo, rHi)
                if stepRMS >= 0.0001 && stepRMS <= 0.0045 {
                    if ambientStepCount == 0 {
                        ambientNoiseRMS = stepRMS
                    } else {
                        ambientNoiseRMS = 0.90 * ambientNoiseRMS + 0.10 * stepRMS
                    }
                    ambientStepCount += 1
                }
            }
            ambientAlignedStep += 1
        }
        let currentAmbient: Double? = (ambientStepCount >= 5) ? ambientNoiseRMS : nil

        let wantStart = UInt64(max(0, startMS)) * 16
        let wantEnd = UInt64(max(0, endMS)) * 16
        let wantCount = wantEnd > wantStart ? (wantEnd - wantStart) : 0
        guard wantCount > 0 else {
            let audioIncomplete = !stopped && !inputFlushed && maxIngestedFrame < wantEnd
            return (nil, .empty, currentEpoch, audioIncomplete, false, currentAmbient)
        }

        let absLo = max(0, startMS / 100)
        let absHi = max(absLo + 1, (endMS + 99) / 100)
        let neededSteps = max(1, absHi - absLo)
        var peekedTail: [UInt16] = []
        var effectiveMasksStartStep = masksStartStep
        var lockContended = false
        let coveredRaw = max(0, min(absHi, effectiveMasksStartStep + rawMasks.count) - max(absLo, effectiveMasksStartStep))
        if (rawMasks.isEmpty || Double(coveredRaw) / Double(neededSteps) < 0.80),
           !stopped, !maskWorkerBusy, masksInitialized, !pendingLSEENDReset,
           (lseend != nil || testPeekMasks != nil) {
            let feedSteps = Int(masksFeedEndFrame / 1600)
            let savedRawEndStep = effectiveMasksStartStep + rawMasks.count
            let buffered = feedSteps - savedRawEndStep
            if buffered > 0 {
                let savedEpoch = currentEpoch
                let savedWorkerGen = maskWorkerGeneration
                // With a missing prefix, even the entire right tail may leave coverage
                // below 80%. Keep the original bounded peek in that case so unrequested
                // smoothing context cannot be mistaken for pending, retryable masks.
                let maxCovered = max(0, absHi - max(absLo, effectiveMasksStartStep))
                let peekLimit = min(buffered, 12)
                let stepsToPeek = Double(maxCovered) / Double(neededSteps) < 0.80
                    ? peekLimit
                    : min(peekLimit, max(1, absHi + 2 - savedRawEndStep))
                holdingCond = false
                cond.unlock()

                var peeked: [UInt16] = []
                if lseendLock.try() {
                    if let lseend {
                        peeked = lseend.peekBufferedMasks(maxSteps: stepsToPeek)
                    } else if let testPeekMasks {
                        peeked = testPeekMasks(stepsToPeek)
                    }
                    lseendLock.unlock()
                } else {
                    lockContended = true
                }

                cond.lock()
                holdingCond = true
                currentEpoch = maskEpoch
                effectiveMasksStartStep = masksStartStep
                if stopped {
                    return (nil, .empty, currentEpoch, false, false, currentAmbient)
                }
                if currentEpoch == savedEpoch {
                    let currentRawEndStep = effectiveMasksStartStep + rawMasks.count
                    if !maskWorkerBusy && maskWorkerGeneration == savedWorkerGen && currentRawEndStep == savedRawEndStep {
                        if !peeked.isEmpty {
                            peekedTail = peeked
                        }
                    } else {
                        let newCovered = max(0, min(absHi, currentRawEndStep) - max(absLo, effectiveMasksStartStep))
                        if Double(newCovered) / Double(neededSteps) < 0.80 {
                            lockContended = true
                        }
                    }
                }
            }
        }

        let rawCount = rawMasks.count
        let effectiveCount = rawCount + peekedTail.count
        let audioIncomplete = !stopped && !inputFlushed && maxIngestedFrame < wantEnd
        let coveredSteps = max(0, min(absHi, effectiveMasksStartStep + effectiveCount) - max(absLo, effectiveMasksStartStep))
        guard effectiveCount > 0, Double(coveredSteps) / Double(neededSteps) >= 0.80 else {
            let potentialSteps = Int((masksFeedEndFrame + 1599) / 1600)
            let masksIncomplete = !stopped && (
                maskWorkerBusy
                || lockContended
                || residual16k.count >= 1600
                || (!inputFlushed && potentialSteps > (effectiveMasksStartStep + effectiveCount))
            )
            return (nil, .empty, currentEpoch, audioIncomplete, masksIncomplete, currentAmbient)
        }

        let floorFrame = max(ringStartFrame, authorizedStartFrame)
        let ringEnd = ringStartFrame + UInt64(ringBuffer.count)
        let lo = max(wantStart, floorFrame)
        let hi = min(wantEnd, ringEnd)
        guard hi > lo else { return (nil, .empty, currentEpoch, audioIncomplete, false, currentAmbient) }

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
        if exact && (validFrames != wantCount || coveredSteps != neededSteps || audioIncomplete) {
            return (nil, .empty, currentEpoch, true, false, currentAmbient)
        }
        guard coverageRatio >= 0.80 && validFrames >= 24_000 else {
            return (nil, .empty, currentEpoch, audioIncomplete, false, currentAmbient)
        }

        // Align localMasks 1:1 with the returned [lo, hi) PCM slice so localMasks[k] matches samples[k * 1600].
        // Slice directly across `rawMasks` + `peekedTail` without CoW-copying the full 216k `rawMasks` buffer.
        let actualLoStep = Int(lo / 1600)
        let actualHiStep = max(actualLoStep + 1, Int((hi + 1599) / 1600))
        let actualRelLo = actualLoStep - effectiveMasksStartStep
        let actualRelHi = actualHiStep - effectiveMasksStartStep
        var alignedMasks = [UInt16](repeating: 0, count: actualHiStep - actualLoStep)
        if effectiveCount > 0 && actualRelHi > 0 && actualRelLo < effectiveCount {
            let padLo = max(0, actualRelLo - 2)
            let padHi = min(effectiveCount, max(padLo, actualRelHi + 2))
            if padHi > padLo {
                var padded: [UInt16] = []
                padded.reserveCapacity(padHi - padLo)
                if padLo < rawCount {
                    padded.append(contentsOf: rawMasks[padLo..<min(padHi, rawCount)])
                }
                if padHi > rawCount {
                    let peekLo = max(0, padLo - rawCount)
                    let peekHi = padHi - rawCount
                    padded.append(contentsOf: peekedTail[peekLo..<peekHi])
                }
                let localSmoothed = ProductionLSEEND.medianSmooth(padded)
                for k in 0..<(actualHiStep - actualLoStep) {
                    let rel = actualRelLo + k
                    if rel >= padLo && rel < padHi {
                        alignedMasks[k] = localSmoothed[rel - padLo]
                    }
                }
            }
        }
        let summary = summarizeMaskWindow(smoothedMasks: alignedMasks, loStep: 0, hiStep: alignedMasks.count)

        let iLo = Int(lo - ringStartFrame)
        let iHi = Int(hi - ringStartFrame)
        return (ringBuffer.readSlice(iLo, iHi), summary, currentEpoch, false, false, currentAmbient)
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
    let clusterer = OnlineCosineClusterer(threshold: cfg.cluster_threshold ?? 0.55)
    var slotToGroupVotes: [Int: [String: Int]] = [:]
    var lastSlotEndMS: [Int: Int] = [:]
    var lastSlotGroup: [Int: String] = [:]
    var activeVoteEpoch: UInt64 = 0

    func foldSlotState(mergedFrom: [String], into targetGID: String) {
        guard !mergedFrom.isEmpty else { return }
        let mergedSet = Set(mergedFrom)
        for slot in Array(slotToGroupVotes.keys) {
            guard var votes = slotToGroupVotes[slot] else { continue }
            var added = 0
            for old in mergedSet where old != targetGID {
                if let c = votes.removeValue(forKey: old) {
                    added += c
                }
            }
            if added > 0 {
                votes[targetGID, default: 0] += added
                slotToGroupVotes[slot] = votes
            }
        }
        for (slot, prev) in lastSlotGroup where mergedSet.contains(prev) {
            lastSlotGroup[slot] = targetGID
        }
    }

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

    // Snapshot on the ring owner, run inference separately from live diarization.
    let cuts = DispatchQueue(label: "speaker.enrollment")
    let slot = DispatchSemaphore(value: 1)
    let outputLock = NSLock()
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
        if cmd.cmd == "update_anchored_groups" {
            let rawGroups = Set((cmd.groups ?? []).filter { !$0.isEmpty })
            let flips = clusterer.updateAnchoredGroups(rawGroups)
            for flip in flips {
                foldSlotState(mergedFrom: [flip.from], into: flip.into)
            }
            continue
        }
        if cmd.cmd == "enroll_window", let id = cmd.request_id,
           let start = cmd.start_ms, let end = cmd.end_ms, start >= 0, end > start,
           end <= Int.max / 16, (2500...10000).contains(end - start) {
            do {
                let cut = state.extractWindowWithStatus(startMS: start, endMS: end, exact: true)
                guard let pcm = cut.samples, !cut.audioIncomplete, !cut.masksIncomplete,
                      pcm.count == (end - start) * 16 else {
                    throw WorkerEngineError.invalidRequest("window_missing")
                }
                // Seal a private snapshot before inference. Neither PCM nor the
                // ephemeral key leaves this process or depends on the live ring.
                let key = SymmetricKey(size: .bits256)
                let context = Data(id.utf8)
                let sealed = try AES.GCM.seal(pcm.withUnsafeBytes { Data($0) }, using: key, authenticating: context)
                let bytes = try AES.GCM.open(sealed, using: key, authenticating: context)
                let samples = bytes.withUnsafeBytes { Array($0.bindMemory(to: Float.self)) }
                let req = EmbedCutRequest(mode: "embed_cut", request_id: id, model_dir: cfg.model_dir,
                                          audio_path: "", start_ms: start, end_ms: end,
                                          full_decode_reference: false, bounded: true)
                guard slot.wait(timeout: .now()) == .success else {
                    throw WorkerEngineError.invalidRequest("window_missing")
                }
                cuts.async {
                    defer { slot.signal() }
                    do {
                        let response = try executeEmbedCut(req, cache: nil, snapshot: samples)
                        let encoded = try JSONEncoder().encode(response)
                        outputLock.withLock { FileHandle.standardOutput.write(encoded + Data([10])) }
                    } catch {
                        outputLock.withLock { writeUtilityError(requestID: id, code: workerErrorCode(for: error)) }
                    }
                }
            } catch {
                outputLock.withLock { writeUtilityError(requestID: id, code: workerErrorCode(for: error)) }
            }
            continue
        }
        if cmd.cmd == "classify_segment",
           let requestID = cmd.request_id, !requestID.isEmpty,
           let segID = cmd.segment_id, let sMS = cmd.start_ms, let eMS = cmd.end_ms,
           sMS >= 0, eMS > sMS, eMS <= Int.max / 16 {
            // Wait up to 400 ms for in-flight AF_UNIX audio frames and background LS-EEND masks up to end_ms before slicing (G3).
            if eMS > sMS {
                state.waitForWatermark(targetEndFrame16k: UInt64(eMS) * 16, startMS: sMS, endMS: eMS, timeoutSeconds: 0.40)
            }
            let (samples, summary, winEpoch, audioIncomplete, masksIncomplete, ambientNoise) = state.extractWindowWithStatus(startMS: sMS, endMS: eMS)
            if winEpoch != activeVoteEpoch {
                slotToGroupVotes.removeAll()
                lastSlotEndMS.removeAll()
                lastSlotGroup.removeAll()
                activeVoteEpoch = winEpoch
            }
            let dominantSlot = summary.dominantSlot
            var out: SegmentResultOutput
            if samples == nil {
                let isRetryable = audioIncomplete || masksIncomplete
                let reason: String? = audioIncomplete ? "audio_incomplete" : (masksIncomplete ? "masks_incomplete" : nil)
                out = SegmentResultOutput(
                    retryable: isRetryable ? true : nil,
                    retry_reason: reason,
                    segment_id: segID,
                    quality: "unresolved",
                    group: nil,
                    voiced_ms: 0,
                    embedding: nil,
                    enroll_eligible: nil
                )
            } else if summary.overlapFraction >= 0.35 {
                if let slot = dominantSlot {
                    lastSlotGroup[slot] = nil
                }
                out = SegmentResultOutput(
                    segment_id: segID,
                    quality: "overlap",
                    group: nil,
                    voiced_ms: 0,
                    embedding: nil,
                    enroll_eligible: false
                )
            } else if let samples, !samples.isEmpty {
                let slice = samples[samples.startIndex..<samples.endIndex]
                let compacted = compactDominantSpeech(samples16k: slice, summary: summary, ambientNoiseRMS: ambientNoise)
                if compacted.rejectedMultiSpeaker || summary.hasSecondaryTurn ||
                    (try? embedder.differentSpeakers(in: slice, ranges: compacted.separated)) != false {
                    if let slot = dominantSlot {
                        lastSlotGroup[slot] = nil
                    }
                    out = SegmentResultOutput(
                        segment_id: segID,
                        quality: "unresolved",
                        group: nil,
                        voiced_ms: 0,
                        embedding: nil,
                        enroll_eligible: false
                    )
                } else if compacted.samples.count >= 24_000,
                          compacted.voicedMS >= 1_500,
                          let vec = try? embedder.extract(samples16k: compacted.samples[...]) {
                    let (gidOpt, mergedFrom) = clusterer.assign(vec)
                    if let gid = gidOpt {
                        foldSlotState(mergedFrom: mergedFrom, into: gid)
                        if let slot = dominantSlot {
                            slotToGroupVotes[slot, default: [:]][gid, default: 0] += 1
                            lastSlotEndMS[slot] = eMS
                            lastSlotGroup[slot] = gid
                        }
                        out = SegmentResultOutput(
                            segment_id: segID,
                            quality: "speech",
                            group: gid,
                            voiced_ms: compacted.voicedMS,
                            embedding: vec,
                            enroll_eligible: compacted.enrollEligible,
                            merged_from: mergedFrom.isEmpty ? nil : mergedFrom
                        )
                    } else {
                        if let slot = dominantSlot {
                            lastSlotGroup[slot] = nil
                        }
                        out = SegmentResultOutput(
                            segment_id: segID,
                            quality: "unresolved",
                            group: nil,
                            voiced_ms: compacted.voicedMS,
                            embedding: nil,
                            enroll_eligible: compacted.enrollEligible
                        )
                    }
                } else {
                    let durMS = eMS - sMS
                    var fallbackGID: String? = nil
                    if durMS < 2_200,
                       compacted.voicedMS >= 400,
                       let slot = dominantSlot,
                       let lastEnd = lastSlotEndMS[slot],
                       sMS >= lastEnd,
                       (sMS - lastEnd) <= 4_000,
                       let votes = slotToGroupVotes[slot],
                       let top = votes.max(by: { $0.value != $1.value ? $0.value < $1.value : $0.key > $1.key }) {
                        let totalVotes = votes.values.reduce(0, +)
                        if totalVotes > 0 && top.value * 4 >= totalVotes * 3 && lastSlotGroup[slot] == top.key {
                            fallbackGID = top.key
                        }
                    }
                    if let gid = fallbackGID {
                        let drained = clusterer.drainPendingMerges(for: gid)
                        foldSlotState(mergedFrom: drained, into: gid)
                        out = SegmentResultOutput(
                            segment_id: segID,
                            quality: "speech",
                            group: gid,
                            voiced_ms: compacted.voicedMS,
                            embedding: nil,
                            enroll_eligible: false,
                            merged_from: drained.isEmpty ? nil : drained
                        )
                    } else {
                        out = SegmentResultOutput(
                            segment_id: segID,
                            quality: "unresolved",
                            group: nil,
                            voiced_ms: compacted.voicedMS,
                            embedding: nil,
                            enroll_eligible: false
                        )
                    }
                }
            } else {
                out = SegmentResultOutput(
                    segment_id: segID,
                    quality: "unresolved",
                    group: nil,
                    voiced_ms: 0,
                    embedding: nil,
                    enroll_eligible: false
                )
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
                outputLock.withLock { FileHandle.standardOutput.write(encoded + Data([10])) }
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
        if CommandLine.arguments.contains("--utility-session") {
            try handleUtilitySession()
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
        let code = workerErrorCode(for: error)
        let payload = "{\"ok\":false,\"error\":\"\(code)\"}\n"
        FileHandle.standardOutput.write(Data(payload.utf8))
        cleanupLiveSocketIfPresent()
        SpeakerPinnedCoreML.cleanupAllIsolatedScratchDirectories()
        exit(69)
    }
}
