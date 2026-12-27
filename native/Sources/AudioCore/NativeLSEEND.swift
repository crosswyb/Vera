import Accelerate
import CoreML
import CryptoKit
import Darwin
import Foundation
import Metal
import MetalPerformanceShaders
import simd

// MARK: - Constants, Errors & Backend Selection

public enum LSEENDConstants {
    public static let inputDim: Int = 345
    public static let paddedInputDim: Int = 352 // 64-byte aligned for Metal FP32 & FP16 MPS
    public static let hiddenDim: Int = 256
    public static let encLayers: Int = 4
    public static let decLayers: Int = 2
    public static let numHeads: Int = 4
    public static let headDim: Int = 64
    public static let encFFNDim: Int = 1024
    public static let decFFNDim: Int = 2048
    public static let convCacheLen: Int = 15
    public static let convKernel: Int = 16
    public static let topWindow: Int = 19
    public static let topFlatDim: Int = topWindow * hiddenDim // 4864
    public static let numSlots: Int = 12
    public static let lnEps: Float = 1e-5
    public static let retLnEps: Float = 1e-6
    public static let l2Floor: Float = 1e-4
    public static let keyScale: Float = 0.125
    public static let expectedTensorCount: Int = 201
}

public enum LSEENDNativeError: Error, LocalizedError, Equatable, Sendable {
    case invalidBundle(String)
    case checksumMismatch(String)
    case missingTensor(String)
    case invalidBlobHeader(String)
    case outOfBounds(String)
    case invalidInput(String)
    case metalUnavailable(String)
    case nonFiniteOutput(String)

    public var errorDescription: String? {
        switch self {
        case let .invalidBundle(msg): return "Invalid LS-EEND bundle: \(msg)"
        case let .checksumMismatch(msg): return "LS-EEND checksum mismatch: \(msg)"
        case let .missingTensor(msg): return "Missing LS-EEND tensor: \(msg)"
        case let .invalidBlobHeader(msg): return "Invalid LS-EEND weight blob header: \(msg)"
        case let .outOfBounds(msg): return "LS-EEND weight offset out of bounds: \(msg)"
        case let .invalidInput(msg): return "Invalid LS-EEND input: \(msg)"
        case let .metalUnavailable(msg): return "Metal LS-EEND unavailable: \(msg)"
        case let .nonFiniteOutput(msg): return "Non-finite LS-EEND output: \(msg)"
        }
    }
}

public enum LSEENDBackendPreference: String, Sendable {
    case auto
    case accelerate
    case metal
    case metalFP16 = "metal_fp16"
    case coreml

    public static func fromEnvironment(
        _ environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> LSEENDBackendPreference {
        if let raw = environment["VERA_LSEEND_BACKEND"]?.trimmingCharacters(in: .whitespacesAndNewlines),
           let backend = LSEENDBackendPreference(rawValue: raw.lowercased()) {
            return backend
        }
        // Preserve the pre-native ANE opt-in unless a new backend was explicitly selected.
        return environment["VERA_LSEEND_COMPUTE_UNITS"] == "ane" ? .coreml : .auto
    }
}

public enum LSEENDMetalPrecision: String, Sendable {
    case fp32
    case fp16WithFP32State
}

// MARK: - Full-FP32 Recurrent State

/// Exact FP32 recurrent state for LS-EEND.
///
/// Retention states (`encRetKV`, `decRetKV`, `encRetScale`, `decRetScale`) MUST ALWAYS remain FP32:
/// because LS-EEND uses unit retention decay (`gamma = 1.0`), `decRetKV` grows as `O(sqrt(T))`
/// and exceeds FP16 max (`65,504`) after ~8 minutes of audio.
public struct LSEENDState: Equatable, Sendable {
    public var encRetKV: [Float]      // [4 * 4 * 64 * 64] = 65,536
    public var encRetScale: [Float]   // [4 * 4] = 16
    public var encConvCache: [Float]  // [4 * 15 * 256] = 15,360
    public var topBuffer: [Float]     // [19 * 256] = 4,864
    public var decRetKV: [Float]      // [2 * 12 * 4 * 64 * 64] = 393,216
    public var decRetScale: [Float]   // [2 * 12 * 4] = 96

    public static let encRetKVCount = LSEENDConstants.encLayers * LSEENDConstants.numHeads * LSEENDConstants.headDim * LSEENDConstants.headDim
    public static let encRetScaleCount = LSEENDConstants.encLayers * LSEENDConstants.numHeads
    public static let encConvCacheCount = LSEENDConstants.encLayers * LSEENDConstants.convCacheLen * LSEENDConstants.hiddenDim
    public static let topBufferCount = LSEENDConstants.topWindow * LSEENDConstants.hiddenDim
    public static let decRetKVCount = LSEENDConstants.decLayers * LSEENDConstants.numSlots * LSEENDConstants.numHeads * LSEENDConstants.headDim * LSEENDConstants.headDim
    public static let decRetScaleCount = LSEENDConstants.decLayers * LSEENDConstants.numSlots * LSEENDConstants.numHeads

    public init() {
        self.encRetKV = [Float](repeating: 0, count: Self.encRetKVCount)
        self.encRetScale = [Float](repeating: 0, count: Self.encRetScaleCount)
        self.encConvCache = [Float](repeating: 0, count: Self.encConvCacheCount)
        self.topBuffer = [Float](repeating: 0, count: Self.topBufferCount)
        self.decRetKV = [Float](repeating: 0, count: Self.decRetKVCount)
        self.decRetScale = [Float](repeating: 0, count: Self.decRetScaleCount)
    }

    public mutating func zero() {
        Self.zeroArray(&encRetKV)
        Self.zeroArray(&encRetScale)
        Self.zeroArray(&encConvCache)
        Self.zeroArray(&topBuffer)
        Self.zeroArray(&decRetKV)
        Self.zeroArray(&decRetScale)
    }

    @inline(__always)
    private static func zeroArray(_ arr: inout [Float]) {
        arr.withUnsafeMutableBytes { raw in
            if let base = raw.baseAddress, raw.count > 0 {
                memset(base, 0, raw.count)
            }
        }
    }

    internal func validateCounts() {
        precondition(encRetKV.count == Self.encRetKVCount, "LSEENDState.encRetKV count \(encRetKV.count) != \(Self.encRetKVCount)")
        precondition(encRetScale.count == Self.encRetScaleCount, "LSEENDState.encRetScale count \(encRetScale.count) != \(Self.encRetScaleCount)")
        precondition(encConvCache.count == Self.encConvCacheCount, "LSEENDState.encConvCache count \(encConvCache.count) != \(Self.encConvCacheCount)")
        precondition(topBuffer.count == Self.topBufferCount, "LSEENDState.topBuffer count \(topBuffer.count) != \(Self.topBufferCount)")
        precondition(decRetKV.count == Self.decRetKVCount, "LSEENDState.decRetKV count \(decRetKV.count) != \(Self.decRetKVCount)")
        precondition(decRetScale.count == Self.decRetScaleCount, "LSEENDState.decRetScale count \(decRetScale.count) != \(Self.decRetScaleCount)")
    }
}

// MARK: - Runner Protocol

public protocol LSEENDRunner: AnyObject {
    var maxBatchSize: Int { get }
    func reset()
    func snapshotState() -> LSEENDState
    func restoreState(_ state: LSEENDState)
    /// Runs `steps` sequential frames (`features.count >= steps * 345`, row-major `[steps, 345]`).
    /// Returns `[steps * 12]` row-major `full_logits` (zeros for steps where `decodeFlags[t] == false`).
    func stepBatch(features: [Float], steps: Int, decodeFlags: [Bool]) throws -> [Float]
}

// MARK: - Weight Pack & Verified MIL/BLOBFILE Loader

public struct LSEENDWeightPack: Sendable {
    public struct EncoderLayer: Sendable {
        public let ffn1LnW: [Float]         // [256]
        public let ffn1LnB: [Float]         // [256]
        public let ffn1W1: [Float]          // [1024, 256]
        public let ffn1B1: [Float]          // [1024]
        public let ffn1W2: [Float]          // [256, 1024]
        public let ffn1B2: [Float]          // [256]

        public let retLnW: [Float]          // [256]
        public let retLnB: [Float]          // [256]
        public let retQKVGWeight: [Float]   // [1024, 256] (Q, 0.125*K, V, G)
        public let retQKVGBias: [Float]     // [1024]
        public let retOutW: [Float]         // [256, 256]
        public let retOutB: [Float]         // [256]

        public let convLnW: [Float]         // [256]
        public let convLnB: [Float]         // [256]
        public let convPW1W: [Float]        // [512, 256]
        public let convPW1B: [Float]        // [512]
        public let convDWW: [Float]         // [16, 256] (tap-major transposed from [256, 1, 16])
        public let convDWB: [Float]         // [256]
        public let convPW2W: [Float]        // [256, 256]
        public let convPW2B: [Float]        // [256]

        public let ffn2LnW: [Float]         // [256]
        public let ffn2LnB: [Float]         // [256]
        public let ffn2W1: [Float]          // [1024, 256]
        public let ffn2B1: [Float]          // [1024]
        public let ffn2W2: [Float]          // [256, 1024]
        public let ffn2B2: [Float]          // [256]

        public let finalLnW: [Float]        // [256]
        public let finalLnB: [Float]        // [256]
    }

    public struct DecoderLayer: Sendable {
        public let retQKVGWeight: [Float]   // [1024, 256] (Q, 0.125*K, V, G)
        public let retQKVGBias: [Float]     // [1024]
        public let retOutW: [Float]         // [256, 256]
        public let retOutB: [Float]         // [256]
        public let norm11W: [Float]         // [256]
        public let norm11B: [Float]         // [256]

        public let attn2QKVWeight: [Float]  // [768, 256] (Q, 0.125*K, V)
        public let attn2QKVBias: [Float]    // [768]
        public let attn2OutW: [Float]       // [256, 256]
        public let attn2OutB: [Float]       // [256]
        public let norm21W: [Float]         // [256]
        public let norm21B: [Float]         // [256]

        public let ffnW1: [Float]           // [2048, 256]
        public let ffnB1: [Float]           // [2048]
        public let ffnW2: [Float]           // [256, 2048]
        public let ffnB2: [Float]           // [256]
        public let norm22W: [Float]         // [256]
        public let norm22B: [Float]         // [256]
    }

    public let encInWeight: [Float]         // [256, 345]
    public let encInBias: [Float]           // [256]
    public let encInLnW: [Float]            // [256]
    public let encInLnB: [Float]            // [256]
    public let encLayers: [EncoderLayer]    // count == 4

    public let topCnnWFlat: [Float]         // [256, 19 * 256] ([c_out, k, c_in])
    public let topCnnB: [Float]             // [256]
    public let decConvertWLeft: [Float]     // [256, 256]
    public let decSlotBias: [Float]         // [12, 256] = dec_convert_bias + slot_emb @ W_right^T
    public let decLayers: [DecoderLayer]    // count == 2

    public init(
        encInWeight: [Float],
        encInBias: [Float],
        encInLnW: [Float],
        encInLnB: [Float],
        encLayers: [EncoderLayer],
        topCnnWFlat: [Float],
        topCnnB: [Float],
        decConvertWLeft: [Float],
        decSlotBias: [Float],
        decLayers: [DecoderLayer]
    ) {
        self.encInWeight = encInWeight
        self.encInBias = encInBias
        self.encInLnW = encInLnW
        self.encInLnB = encInLnB
        self.encLayers = encLayers
        self.topCnnWFlat = topCnnWFlat
        self.topCnnB = topCnnB
        self.decConvertWLeft = decConvertWLeft
        self.decSlotBias = decSlotBias
        self.decLayers = decLayers
    }

    internal struct BlobEntry {
        let shape: [Int]
        let offset: UInt64
    }

    /// Securely reads and validates a regular file via an already-verified directory FD without symlink following,
    /// checking owner, permissions, link count, exact expected byte size, and SHA-256 digest when provided.
    private static func readVerifiedFile(
        dirFD: Int32,
        relativePath: String,
        label: String,
        expectedSizeAndSHA: (Int64, String)?
    ) throws -> Data {
        let fd = openat(dirFD, relativePath, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        guard fd >= 0 else {
            throw LSEENDNativeError.invalidBundle("cannot open \(label) (errno=\(errno))")
        }
        defer { close(fd) }
        var st = stat()
        guard fstat(fd, &st) == 0 else {
            throw LSEENDNativeError.invalidBundle("fstat failed for \(label)")
        }
        guard (st.st_mode & S_IFMT) == S_IFREG,
              st.st_uid == geteuid(),
              st.st_nlink == 1,
              (st.st_mode & 0o022) == 0 else {
            throw LSEENDNativeError.invalidBundle("unsafe file metadata for \(label)")
        }
        let fileSize = st.st_size
        guard fileSize > 0, fileSize <= 128_000_000 else {
            throw LSEENDNativeError.invalidBundle("unexpected file size \(fileSize) for \(label)")
        }
        if let expected = expectedSizeAndSHA, fileSize != expected.0 {
            throw LSEENDNativeError.checksumMismatch("\(label) size \(fileSize) != \(expected.0)")
        }

        var data = Data(count: Int(fileSize))
        var offset = 0
        let total = Int(fileSize)
        try data.withUnsafeMutableBytes { raw in
            guard let base = raw.baseAddress else {
                throw LSEENDNativeError.invalidBundle("buffer allocation failed for \(label)")
            }
            while offset < total {
                let n = Darwin.read(fd, base.advanced(by: offset), total - offset)
                if n < 0 {
                    if errno == EINTR { continue }
                    throw LSEENDNativeError.invalidBundle("read failed for \(label) (errno=\(errno))")
                }
                if n == 0 {
                    throw LSEENDNativeError.invalidBundle("unexpected EOF reading \(label)")
                }
                offset += n
            }
        }

        if let expected = expectedSizeAndSHA {
            let actualSHA = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
            guard actualSHA == expected.1.lowercased() else {
                throw LSEENDNativeError.checksumMismatch("\(label) sha256 mismatch")
            }
        }
        return data
    }

    /// Parses all `BLOBFILE(path = string("@model_path/weights/weight.bin"), offset = uint64(...))`
    /// FP32 tensor declarations from CoreML `model.mil` text without backtracking regexes.
    internal static func parseMILBlobEntries(_ milText: String) -> [String: BlobEntry] {
        var entries: [String: BlobEntry] = [:]
        entries.reserveCapacity(224)

        let blobMarker = "BLOBFILE(path = string(\"@model_path/weights/weight.bin\"), offset = uint64("
        for rawLine in milText.split(separator: "\n", omittingEmptySubsequences: true) {
            guard rawLine.contains(blobMarker) else { continue }
            let line = rawLine.trimmingCharacters(in: .whitespaces)
            guard line.hasPrefix("tensor<fp32, [") else { continue }

            let afterPrefix = line.dropFirst("tensor<fp32, [".count)
            guard let closeBracket = afterPrefix.firstIndex(of: "]") else { continue }
            let shapeStr = afterPrefix[..<closeBracket]
            var dims: [Int] = []
            var validShape = true
            for part in shapeStr.split(separator: ",") {
                if let d = Int(part.trimmingCharacters(in: .whitespaces)), d > 0 {
                    dims.append(d)
                } else {
                    validShape = false
                    break
                }
            }
            guard validShape, !dims.isEmpty else { continue }

            let afterShape = afterPrefix[closeBracket...]
            guard let gtIdx = afterShape.firstIndex(of: ">") else { continue }
            let afterGT = afterShape[afterShape.index(after: gtIdx)...]
            guard let eqIdx = afterGT.firstIndex(of: "=") else { continue }
            let varName = afterGT[..<eqIdx].trimmingCharacters(in: .whitespaces)
            guard !varName.isEmpty else { continue }

            guard let markerRange = line.range(of: blobMarker) else { continue }
            let afterMarker = line[markerRange.upperBound...]
            guard let closeParen = afterMarker.firstIndex(of: ")") else { continue }
            let offsetStr = afterMarker[..<closeParen].trimmingCharacters(in: .whitespaces)
            guard let blobOff = UInt64(offsetStr) else { continue }

            entries[varName] = BlobEntry(shape: dims, offset: blobOff)
        }
        return entries
    }

    @inline(__always)
    private static func readLE32(_ base: UnsafeRawPointer, offset: Int) -> UInt32 {
        var v: UInt32 = 0
        memcpy(&v, base.advanced(by: offset), 4)
        return UInt32(littleEndian: v)
    }

    @inline(__always)
    private static func readLE64(_ base: UnsafeRawPointer, offset: Int) -> UInt64 {
        var v: UInt64 = 0
        memcpy(&v, base.advanced(by: offset), 8)
        return UInt64(littleEndian: v)
    }

    /// Securely mmaps a verified regular file read-only via an already-verified directory FD without symlink following,
    /// verifies exact byte size and single-pass SHA-256 directly over clean file-backed pages (0 bytes dirty heap),
    /// invokes `body`, and unmaps immediately.
    private static func withVerifiedMappedFile<R>(
        dirFD: Int32,
        relativePath: String,
        label: String,
        expectedSizeAndSHA: (Int64, String)?,
        _ body: (UnsafeRawBufferPointer) throws -> R
    ) throws -> R {
        let fd = openat(dirFD, relativePath, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        guard fd >= 0 else {
            throw LSEENDNativeError.invalidBundle("cannot open \(label) (errno=\(errno))")
        }
        defer { close(fd) }
        var st = stat()
        guard fstat(fd, &st) == 0 else {
            throw LSEENDNativeError.invalidBundle("fstat failed for \(label)")
        }
        guard (st.st_mode & S_IFMT) == S_IFREG,
              st.st_uid == geteuid(),
              st.st_nlink == 1,
              (st.st_mode & 0o022) == 0 else {
            throw LSEENDNativeError.invalidBundle("unsafe file metadata for \(label)")
        }
        let fileSize = st.st_size
        guard fileSize > 0, fileSize <= 128_000_000 else {
            throw LSEENDNativeError.invalidBundle("unexpected file size \(fileSize) for \(label)")
        }
        if let expected = expectedSizeAndSHA, fileSize != expected.0 {
            throw LSEENDNativeError.checksumMismatch("\(label) size \(fileSize) != \(expected.0)")
        }

        let len = Int(fileSize)
        guard let mapped = mmap(nil, len, PROT_READ, MAP_PRIVATE, fd, 0), mapped != MAP_FAILED else {
            throw LSEENDNativeError.invalidBundle("mmap failed for \(label) (errno=\(errno))")
        }
        defer { _ = munmap(mapped, len) }
        _ = madvise(mapped, len, MADV_SEQUENTIAL)

        let rawBuf = UnsafeRawBufferPointer(start: mapped, count: len)
        if let expected = expectedSizeAndSHA {
            var hasher = SHA256()
            var offset = 0
            while offset < len {
                let take = min(1_048_576, len - offset)
                hasher.update(bufferPointer: UnsafeRawBufferPointer(start: mapped.advanced(by: offset), count: take))
                offset += take
            }
            let actualSHA = hasher.finalize().map { String(format: "%02x", $0) }.joined()
            guard actualSHA == expected.1.lowercased() else {
                throw LSEENDNativeError.checksumMismatch("\(label) sha256 mismatch")
            }
        }
        return try body(rawBuf)
    }

    private static func tensorPayloadPointer(
        named name: String,
        expectedShape: [Int],
        entries: [String: BlobEntry],
        weightBytes: UnsafeRawBufferPointer
    ) throws -> (ptr: UnsafePointer<Float>, count: Int) {
        guard let entry = entries[name] else {
            throw LSEENDNativeError.missingTensor(name)
        }
        guard entry.shape == expectedShape else {
            throw LSEENDNativeError.invalidBlobHeader("\(name) shape \(entry.shape) != expected \(expectedShape)")
        }
        let numel = expectedShape.reduce(1, *)
        let expectedBytes = UInt64(numel) * 4
        let totalLen = UInt64(weightBytes.count)
        guard entry.offset <= totalLen, totalLen - entry.offset >= 64 else {
            throw LSEENDNativeError.outOfBounds("\(name) header offset \(entry.offset) out of bounds")
        }
        guard let base = weightBytes.baseAddress else {
            throw LSEENDNativeError.invalidBundle("empty weight.bin")
        }
        let off = Int(entry.offset)
        let sentinel = readLE32(base, offset: off)
        let dtype = readLE32(base, offset: off + 4)
        let sizeBytes = readLE64(base, offset: off + 8)
        let dataOff = readLE64(base, offset: off + 16)

        guard sentinel == 0xDEADBEEF else {
            throw LSEENDNativeError.invalidBlobHeader(
                "\(name) invalid sentinel 0x\(String(sentinel, radix: 16))"
            )
        }
        guard dtype == 2 else {
            throw LSEENDNativeError.invalidBlobHeader("\(name) invalid dtype \(dtype), expected FP32(2)")
        }
        guard sizeBytes == expectedBytes else {
            throw LSEENDNativeError.invalidBlobHeader(
                "\(name) sizeBytes \(sizeBytes) != expected \(expectedBytes)"
            )
        }
        guard dataOff == entry.offset + 64 else {
            throw LSEENDNativeError.invalidBlobHeader(
                "\(name) dataOff \(dataOff) != blobOff+64 (\(entry.offset + 64))"
            )
        }
        guard dataOff % 4 == 0 else {
            throw LSEENDNativeError.invalidBlobHeader(
                "\(name) dataOff \(dataOff) is not 4-byte aligned for Float32"
            )
        }
        guard dataOff <= totalLen, totalLen - dataOff >= sizeBytes else {
            throw LSEENDNativeError.outOfBounds(
                "\(name) payload [\(dataOff), \(dataOff + sizeBytes)) exceeds weight.bin (\(totalLen))"
            )
        }
        let fPtr = base.advanced(by: Int(dataOff)).assumingMemoryBound(to: Float.self)
        return (fPtr, numel)
    }

    private static func copyTensor(
        named name: String,
        expectedShape: [Int],
        entries: [String: BlobEntry],
        weightBytes: UnsafeRawBufferPointer
    ) throws -> [Float] {
        let (src, count) = try tensorPayloadPointer(named: name, expectedShape: expectedShape, entries: entries, weightBytes: weightBytes)
        return [Float](unsafeUninitializedCapacity: count) { dst, initialized in
            if let dstBase = dst.baseAddress {
                memcpy(dstBase, src, count * 4)
            }
            initialized = count
        }
    }

    private static func fuseQKVGDirect(
        qw: UnsafePointer<Float>, qb: UnsafePointer<Float>,
        kw: UnsafePointer<Float>, kb: UnsafePointer<Float>,
        vw: UnsafePointer<Float>, vb: UnsafePointer<Float>,
        gw: UnsafePointer<Float>, gb: UnsafePointer<Float>
    ) -> (weight: [Float], bias: [Float]) {
        let d = LSEENDConstants.hiddenDim
        let block = d * d
        var scale = LSEENDConstants.keyScale
        let weight = [Float](unsafeUninitializedCapacity: 4 * block) { wDst, initCount in
            if let dst = wDst.baseAddress {
                memcpy(dst, qw, block * 4)
                vDSP_vsmul(kw, 1, &scale, dst.advanced(by: block), 1, vDSP_Length(block))
                memcpy(dst.advanced(by: 2 * block), vw, block * 4)
                memcpy(dst.advanced(by: 3 * block), gw, block * 4)
            }
            initCount = 4 * block
        }
        let bias = [Float](unsafeUninitializedCapacity: 4 * d) { bDst, initCount in
            if let dst = bDst.baseAddress {
                memcpy(dst, qb, d * 4)
                vDSP_vsmul(kb, 1, &scale, dst.advanced(by: d), 1, vDSP_Length(d))
                memcpy(dst.advanced(by: 2 * d), vb, d * 4)
                memcpy(dst.advanced(by: 3 * d), gb, d * 4)
            }
            initCount = 4 * d
        }
        return (weight, bias)
    }

    private static func fuseAttn2QKVDirect(
        qw: UnsafePointer<Float>, qb: UnsafePointer<Float>,
        kw: UnsafePointer<Float>, kb: UnsafePointer<Float>,
        vw: UnsafePointer<Float>, vb: UnsafePointer<Float>
    ) -> (weight: [Float], bias: [Float]) {
        let d = LSEENDConstants.hiddenDim
        let block = d * d
        var scale = LSEENDConstants.keyScale
        let weight = [Float](unsafeUninitializedCapacity: 3 * block) { wDst, initCount in
            if let dst = wDst.baseAddress {
                memcpy(dst, qw, block * 4)
                vDSP_vsmul(kw, 1, &scale, dst.advanced(by: block), 1, vDSP_Length(block))
                memcpy(dst.advanced(by: 2 * block), vw, block * 4)
            }
            initCount = 3 * block
        }
        let bias = [Float](unsafeUninitializedCapacity: 3 * d) { bDst, initCount in
            if let dst = bDst.baseAddress {
                memcpy(dst, qb, d * 4)
                vDSP_vsmul(kb, 1, &scale, dst.advanced(by: d), 1, vDSP_Length(d))
                memcpy(dst.advanced(by: 2 * d), vb, d * 4)
            }
            initCount = 3 * d
        }
        return (weight, bias)
    }

    /// Loads and verifies `ls_eend_dih3_step.mlmodelc` using zero-copy read-only `mmap` + single-pass SHA-256,
    /// parsing all 201 FP32 BLOBFILE tensors directly into packed arrays with minimal peak memory footprint.
    public static func load(fromBundle bundleURL: URL, verifyManifest: Bool = true) throws -> LSEENDWeightPack {
        guard bundleURL.pathExtension == "mlmodelc" else {
            throw LSEENDNativeError.invalidBundle("bundle directory must have .mlmodelc extension")
        }
        let dirFD = open(bundleURL.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard dirFD >= 0 else {
            throw LSEENDNativeError.invalidBundle("cannot open bundle directory (errno=\(errno))")
        }
        defer { close(dirFD) }

        var rootSt = stat()
        guard fstat(dirFD, &rootSt) == 0,
              (rootSt.st_mode & S_IFMT) == S_IFDIR,
              rootSt.st_uid == geteuid(),
              (rootSt.st_mode & 0o022) == 0 else {
            throw LSEENDNativeError.invalidBundle("bundle directory missing or unsafe permissions")
        }

        let weightsDirFD = openat(dirFD, "weights", O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard weightsDirFD >= 0 else {
            throw LSEENDNativeError.invalidBundle("cannot open weights directory (errno=\(errno))")
        }
        defer { close(weightsDirFD) }

        var wDirSt = stat()
        guard fstat(weightsDirFD, &wDirSt) == 0,
              (wDirSt.st_mode & S_IFMT) == S_IFDIR,
              wDirSt.st_uid == geteuid(),
              (wDirSt.st_mode & 0o022) == 0 else {
            throw LSEENDNativeError.invalidBundle("weights directory missing or unsafe permissions")
        }

        let milExpected = verifyManifest ? SpeakerModelManifest.lseendFiles["model.mil"] : nil
        let binExpected = verifyManifest ? SpeakerModelManifest.lseendFiles["weights/weight.bin"] : nil

        let milData = try readVerifiedFile(
            dirFD: dirFD,
            relativePath: "model.mil",
            label: "model.mil",
            expectedSizeAndSHA: milExpected
        )
        guard let milText = String(data: milData, encoding: .utf8) else {
            throw LSEENDNativeError.invalidBundle("model.mil is not valid UTF-8")
        }

        let entries = parseMILBlobEntries(milText)
        guard entries.count >= LSEENDConstants.expectedTensorCount else {
            throw LSEENDNativeError.invalidBundle(
                "parsed \(entries.count) BLOBFILE entries, expected >= \(LSEENDConstants.expectedTensorCount)"
            )
        }

        return try withVerifiedMappedFile(
            dirFD: weightsDirFD,
            relativePath: "weight.bin",
            label: "weights/weight.bin",
            expectedSizeAndSHA: binExpected
        ) { weightBytes in
            guard weightBytes.count >= 64, let base = weightBytes.baseAddress else {
                throw LSEENDNativeError.invalidBlobHeader("weight.bin smaller than 64-byte file header")
            }
            let headerVersion = readLE32(base, offset: 4)
            guard headerVersion == 2 else {
                throw LSEENDNativeError.invalidBlobHeader("weight.bin version \(headerVersion) != 2")
            }

            func ptr(_ name: String, _ shape: [Int]) throws -> UnsafePointer<Float> {
                try tensorPayloadPointer(named: name, expectedShape: shape, entries: entries, weightBytes: weightBytes).ptr
            }
            func get(_ name: String, _ shape: [Int]) throws -> [Float] {
                try copyTensor(named: name, expectedShape: shape, entries: entries, weightBytes: weightBytes)
            }

            let d = LSEENDConstants.hiddenDim
            let encInW = try get("model_enc_encoder_input_projection_linear_weight", [d, LSEENDConstants.inputDim])
            let encInB = try get("model_enc_encoder_input_projection_linear_bias", [d])
            let encInLnW = try get("model_enc_encoder_layer_norm_weight", [d])
            let encInLnB = try get("model_enc_encoder_layer_norm_bias", [d])

            let dwWeightNames = ["const_34", "const_36", "const_38", "const_40"]
            let dwBiasNames = ["const_35", "const_37", "const_39", "const_41"]

            var encLayers: [EncoderLayer] = []
            encLayers.reserveCapacity(LSEENDConstants.encLayers)
            for l in 0..<LSEENDConstants.encLayers {
                let p = "model_enc_encoder_layers_\(l)_sequential_"
                let ffn1LnW = try get("\(p)0_module_sequential_0_weight", [d])
                let ffn1LnB = try get("\(p)0_module_sequential_0_bias", [d])
                let ffn1W1 = try get("\(p)0_module_sequential_1_linear_weight", [LSEENDConstants.encFFNDim, d])
                let ffn1B1 = try get("\(p)0_module_sequential_1_linear_bias", [LSEENDConstants.encFFNDim])
                let ffn1W2 = try get("\(p)0_module_sequential_4_linear_weight", [d, LSEENDConstants.encFFNDim])
                let ffn1B2 = try get("\(p)0_module_sequential_4_linear_bias", [d])

                let retLnW = try get("\(p)1_module_layer_norm_weight", [d])
                let retLnB = try get("\(p)1_module_layer_norm_bias", [d])
                let qkvg = fuseQKVGDirect(
                    qw: try ptr("\(p)1_module_self_attn_q_proj_weight", [d, d]),
                    qb: try ptr("\(p)1_module_self_attn_q_proj_bias", [d]),
                    kw: try ptr("\(p)1_module_self_attn_k_proj_weight", [d, d]),
                    kb: try ptr("\(p)1_module_self_attn_k_proj_bias", [d]),
                    vw: try ptr("\(p)1_module_self_attn_v_proj_weight", [d, d]),
                    vb: try ptr("\(p)1_module_self_attn_v_proj_bias", [d]),
                    gw: try ptr("\(p)1_module_self_attn_g_proj_weight", [d, d]),
                    gb: try ptr("\(p)1_module_self_attn_g_proj_bias", [d])
                )
                let retOutW = try get("\(p)1_module_self_attn_out_proj_weight", [d, d])
                let retOutB = try get("\(p)1_module_self_attn_out_proj_bias", [d])

                let convLnW = try get("\(p)2_module_sequential_0_weight", [d])
                let convLnB = try get("\(p)2_module_sequential_0_bias", [d])
                let convPW1W = try get("\(p)2_module_sequential_2_conv_weight", [2 * d, d, 1])
                let convPW1B = try get("\(p)2_module_sequential_2_conv_bias", [2 * d])
                let convDWRaw = try ptr(dwWeightNames[l], [d, 1, LSEENDConstants.convKernel])
                let convDWB = try get(dwBiasNames[l], [d])
                var convDWW = [Float](repeating: 0, count: LSEENDConstants.convKernel * d)
                for c in 0..<d {
                    for tap in 0..<LSEENDConstants.convKernel {
                        convDWW[tap * d + c] = convDWRaw[c * LSEENDConstants.convKernel + tap]
                    }
                }
                let convPW2W = try get("\(p)2_module_sequential_7_conv_weight", [d, d, 1])
                let convPW2B = try get("\(p)2_module_sequential_7_conv_bias", [d])

                let ffn2LnW = try get("\(p)3_module_sequential_0_weight", [d])
                let ffn2LnB = try get("\(p)3_module_sequential_0_bias", [d])
                let ffn2W1 = try get("\(p)3_module_sequential_1_linear_weight", [LSEENDConstants.encFFNDim, d])
                let ffn2B1 = try get("\(p)3_module_sequential_1_linear_bias", [LSEENDConstants.encFFNDim])
                let ffn2W2 = try get("\(p)3_module_sequential_4_linear_weight", [d, LSEENDConstants.encFFNDim])
                let ffn2B2 = try get("\(p)3_module_sequential_4_linear_bias", [d])

                let finalLnW = try get("\(p)4_weight", [d])
                let finalLnB = try get("\(p)4_bias", [d])

                encLayers.append(EncoderLayer(
                    ffn1LnW: ffn1LnW, ffn1LnB: ffn1LnB, ffn1W1: ffn1W1, ffn1B1: ffn1B1, ffn1W2: ffn1W2, ffn1B2: ffn1B2,
                    retLnW: retLnW, retLnB: retLnB, retQKVGWeight: qkvg.weight, retQKVGBias: qkvg.bias, retOutW: retOutW, retOutB: retOutB,
                    convLnW: convLnW, convLnB: convLnB, convPW1W: convPW1W, convPW1B: convPW1B, convDWW: convDWW, convDWB: convDWB, convPW2W: convPW2W, convPW2B: convPW2B,
                    ffn2LnW: ffn2LnW, ffn2LnB: ffn2LnB, ffn2W1: ffn2W1, ffn2B1: ffn2B1, ffn2W2: ffn2W2, ffn2B2: ffn2B2,
                    finalLnW: finalLnW, finalLnB: finalLnB
                ))
            }

            // Top 19-tap CNN: pack [256 (co), 256 (ci), 19 (k)] -> [256 (co), 19 (k), 256 (ci)] directly from mmap
            let rawTopW = try ptr("model_cnn_weight", [d, d, LSEENDConstants.topWindow])
            let topCnnB = try get("model_cnn_bias", [d])
            var topCnnWFlat = [Float](repeating: 0, count: d * LSEENDConstants.topFlatDim)
            for co in 0..<d {
                for ci in 0..<d {
                    let srcBase = (co * d + ci) * LSEENDConstants.topWindow
                    for k in 0..<LSEENDConstants.topWindow {
                        topCnnWFlat[(co * LSEENDConstants.topWindow + k) * d + ci] = rawTopW[srcBase + k]
                    }
                }
            }

            // Factorized dec_convert directly from mmap
            let slotEmb = try ptr("var_2074", [1, 1, LSEENDConstants.numSlots, d])
            let decConvertW = try ptr("model_dec_convert_weight", [d, 2 * d])
            let decConvertB = try ptr("model_dec_convert_bias", [d])
            var decConvertWLeft = [Float](repeating: 0, count: d * d)
            var decConvertWRight = [Float](repeating: 0, count: d * d)
            for r in 0..<d {
                let srcRow = r * (2 * d)
                let dstRow = r * d
                for c in 0..<d {
                    decConvertWLeft[dstRow + c] = decConvertW[srcRow + c]
                    decConvertWRight[dstRow + c] = decConvertW[srcRow + d + c]
                }
            }
            var decSlotBias = [Float](repeating: 0, count: LSEENDConstants.numSlots * d)
            decConvertWRight.withUnsafeBufferPointer { wrBuf in
                decSlotBias.withUnsafeMutableBufferPointer { dstBuf in
                    cblas_sgemm(
                        CblasRowMajor, CblasNoTrans, CblasTrans,
                        Int32(LSEENDConstants.numSlots), Int32(d), Int32(d),
                        1.0, slotEmb, Int32(d),
                        wrBuf.baseAddress!, Int32(d),
                        0.0, dstBuf.baseAddress!, Int32(d)
                    )
                }
            }
            for s in 0..<LSEENDConstants.numSlots {
                let rowBase = s * d
                for c in 0..<d {
                    decSlotBias[rowBase + c] += decConvertB[c]
                }
            }

            let attn2WNames = [
                ("var_2273_0", "var_2273_1", "var_2273_2"),
                ("var_2529_0", "var_2529_1", "var_2529_2"),
            ]
            let attn2BNames = [
                ("var_2276_0", "var_2276_1", "var_2276_2"),
                ("var_2532_0", "var_2532_1", "var_2532_2"),
            ]

            var decLayers: [DecoderLayer] = []
            decLayers.reserveCapacity(LSEENDConstants.decLayers)
            for l in 0..<LSEENDConstants.decLayers {
                let p = "model_dec_attractor_decoder_layers_\(l)_"
                let qkvg = fuseQKVGDirect(
                    qw: try ptr("\(p)self_attn1_q_proj_weight", [d, d]),
                    qb: try ptr("\(p)self_attn1_q_proj_bias", [d]),
                    kw: try ptr("\(p)self_attn1_k_proj_weight", [d, d]),
                    kb: try ptr("\(p)self_attn1_k_proj_bias", [d]),
                    vw: try ptr("\(p)self_attn1_v_proj_weight", [d, d]),
                    vb: try ptr("\(p)self_attn1_v_proj_bias", [d]),
                    gw: try ptr("\(p)self_attn1_g_proj_weight", [d, d]),
                    gb: try ptr("\(p)self_attn1_g_proj_bias", [d])
                )
                let retOutW = try get("\(p)self_attn1_out_proj_weight", [d, d])
                let retOutB = try get("\(p)self_attn1_out_proj_bias", [d])
                let norm11W = try get("\(p)norm11_weight", [d])
                let norm11B = try get("\(p)norm11_bias", [d])

                let a2 = fuseAttn2QKVDirect(
                    qw: try ptr(attn2WNames[l].0, [d, d]),
                    qb: try ptr(attn2BNames[l].0, [d]),
                    kw: try ptr(attn2WNames[l].1, [d, d]),
                    kb: try ptr(attn2BNames[l].1, [d]),
                    vw: try ptr(attn2WNames[l].2, [d, d]),
                    vb: try ptr(attn2BNames[l].2, [d])
                )
                let attn2OutW = try get("\(p)self_attn2_out_proj_weight", [d, d])
                let attn2OutB = try get("\(p)self_attn2_out_proj_bias", [d])
                let norm21W = try get("\(p)norm21_weight", [d])
                let norm21B = try get("\(p)norm21_bias", [d])

                let ffnW1 = try get("\(p)linear1_weight", [LSEENDConstants.decFFNDim, d])
                let ffnB1 = try get("\(p)linear1_bias", [LSEENDConstants.decFFNDim])
                let ffnW2 = try get("\(p)linear2_weight", [d, LSEENDConstants.decFFNDim])
                let ffnB2 = try get("\(p)linear2_bias", [d])
                let norm22W = try get("\(p)norm22_weight", [d])
                let norm22B = try get("\(p)norm22_bias", [d])

                decLayers.append(DecoderLayer(
                    retQKVGWeight: qkvg.weight, retQKVGBias: qkvg.bias, retOutW: retOutW, retOutB: retOutB,
                    norm11W: norm11W, norm11B: norm11B,
                    attn2QKVWeight: a2.weight, attn2QKVBias: a2.bias, attn2OutW: attn2OutW, attn2OutB: attn2OutB,
                    norm21W: norm21W, norm21B: norm21B,
                    ffnW1: ffnW1, ffnB1: ffnB1, ffnW2: ffnW2, ffnB2: ffnB2,
                    norm22W: norm22W, norm22B: norm22B
                ))
            }

            return LSEENDWeightPack(
                encInWeight: encInW, encInBias: encInB, encInLnW: encInLnW, encInLnB: encInLnB,
                encLayers: encLayers,
                topCnnWFlat: topCnnWFlat, topCnnB: topCnnB,
                decConvertWLeft: decConvertWLeft, decSlotBias: decSlotBias,
                decLayers: decLayers
            )
        }
    }

    /// Generates a deterministic full-size synthetic weight pack for CI testing without external model weights.
    public static func makeSynthetic(seed: UInt64 = 0x5EED_CAFE_1234_5678, scale: Float = 0.08) -> LSEENDWeightPack {
        var state = seed
        @inline(__always)
        func nextFloat() -> Float {
            state = state &* 6364136223846793005 &+ 1442695040888963407
            let bits = UInt32(truncatingIfNeeded: state >> 40) // 24-bit uniform
            return (Float(bits) / Float(1 << 24) - 0.5) * 2.0
        }
        func mat(_ count: Int, _ s: Float) -> [Float] {
            var arr = [Float](repeating: 0, count: count)
            for i in 0..<count { arr[i] = nextFloat() * s }
            return arr
        }
        func ones(_ count: Int) -> [Float] {
            var arr = [Float](repeating: 1.0, count: count)
            for i in 0..<count { arr[i] = 1.0 + nextFloat() * 0.05 }
            return arr
        }

        let d = LSEENDConstants.hiddenDim
        let encLayers: [EncoderLayer] = (0..<LSEENDConstants.encLayers).map { _ in
            EncoderLayer(
                ffn1LnW: ones(d), ffn1LnB: mat(d, 0.02),
                ffn1W1: mat(LSEENDConstants.encFFNDim * d, scale), ffn1B1: mat(LSEENDConstants.encFFNDim, 0.02),
                ffn1W2: mat(d * LSEENDConstants.encFFNDim, scale), ffn1B2: mat(d, 0.02),
                retLnW: ones(d), retLnB: mat(d, 0.02),
                retQKVGWeight: mat(4 * d * d, scale), retQKVGBias: mat(4 * d, 0.02),
                retOutW: mat(d * d, scale), retOutB: mat(d, 0.02),
                convLnW: ones(d), convLnB: mat(d, 0.02),
                convPW1W: mat(2 * d * d, scale), convPW1B: mat(2 * d, 0.02),
                convDWW: mat(LSEENDConstants.convKernel * d, scale), convDWB: mat(d, 0.02),
                convPW2W: mat(d * d, scale), convPW2B: mat(d, 0.02),
                ffn2LnW: ones(d), ffn2LnB: mat(d, 0.02),
                ffn2W1: mat(LSEENDConstants.encFFNDim * d, scale), ffn2B1: mat(LSEENDConstants.encFFNDim, 0.02),
                ffn2W2: mat(d * LSEENDConstants.encFFNDim, scale), ffn2B2: mat(d, 0.02),
                finalLnW: ones(d), finalLnB: mat(d, 0.02)
            )
        }
        let decLayers: [DecoderLayer] = (0..<LSEENDConstants.decLayers).map { _ in
            DecoderLayer(
                retQKVGWeight: mat(4 * d * d, scale), retQKVGBias: mat(4 * d, 0.02),
                retOutW: mat(d * d, scale), retOutB: mat(d, 0.02),
                norm11W: ones(d), norm11B: mat(d, 0.02),
                attn2QKVWeight: mat(3 * d * d, scale), attn2QKVBias: mat(3 * d, 0.02),
                attn2OutW: mat(d * d, scale), attn2OutB: mat(d, 0.02),
                norm21W: ones(d), norm21B: mat(d, 0.02),
                ffnW1: mat(LSEENDConstants.decFFNDim * d, scale), ffnB1: mat(LSEENDConstants.decFFNDim, 0.02),
                ffnW2: mat(d * LSEENDConstants.decFFNDim, scale), ffnB2: mat(d, 0.02),
                norm22W: ones(d), norm22B: mat(d, 0.02)
            )
        }
        return LSEENDWeightPack(
            encInWeight: mat(d * LSEENDConstants.inputDim, scale),
            encInBias: mat(d, 0.02),
            encInLnW: ones(d),
            encInLnB: mat(d, 0.02),
            encLayers: encLayers,
            topCnnWFlat: mat(d * LSEENDConstants.topFlatDim, scale * 0.25),
            topCnnB: mat(d, 0.02),
            decConvertWLeft: mat(d * d, scale),
            decSlotBias: mat(LSEENDConstants.numSlots * d, 0.08),
            decLayers: decLayers
        )
    }

    /// Writes a synthetic `.mlmodelc` bundle (with exact 201 `BLOBFILE` declarations and 64-byte `0xDEADBEEF`
    /// headers) so CI tests can exercise the real MIL/weight parser and corruption/tamper rejection paths.
    public static func writeSyntheticBundle(to bundleURL: URL, seed: UInt64 = 0xCAFE_BEEF) throws {
        let fm = FileManager.default
        let weightsDir = bundleURL.appendingPathComponent("weights", isDirectory: true)
        try fm.createDirectory(at: weightsDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        try fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: bundleURL.path)
        try fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: weightsDir.path)

        var state = seed
        @inline(__always)
        func nextVal() -> Float {
            state = state &* 6364136223846793005 &+ 1442695040888963407
            let bits = UInt32(truncatingIfNeeded: state >> 40)
            return (Float(bits) / Float(1 << 24) - 0.5) * 0.1
        }

        let d = LSEENDConstants.hiddenDim
        var specs: [(String, [Int])] = [
            ("model_enc_encoder_input_projection_linear_weight", [d, LSEENDConstants.inputDim]),
            ("model_enc_encoder_input_projection_linear_bias", [d]),
            ("model_enc_encoder_layer_norm_weight", [d]),
            ("model_enc_encoder_layer_norm_bias", [d]),
            ("model_cnn_weight", [d, d, LSEENDConstants.topWindow]),
            ("model_cnn_bias", [d]),
            ("var_2074", [1, 1, LSEENDConstants.numSlots, d]),
            ("model_dec_convert_weight", [d, 2 * d]),
            ("model_dec_convert_bias", [d]),
        ]
        let dwW = ["const_34", "const_36", "const_38", "const_40"]
        let dwB = ["const_35", "const_37", "const_39", "const_41"]
        for l in 0..<4 {
            let p = "model_enc_encoder_layers_\(l)_sequential_"
            specs.append(contentsOf: [
                ("\(p)0_module_sequential_0_weight", [d]),
                ("\(p)0_module_sequential_0_bias", [d]),
                ("\(p)0_module_sequential_1_linear_weight", [1024, d]),
                ("\(p)0_module_sequential_1_linear_bias", [1024]),
                ("\(p)0_module_sequential_4_linear_weight", [d, 1024]),
                ("\(p)0_module_sequential_4_linear_bias", [d]),
                ("\(p)1_module_layer_norm_weight", [d]),
                ("\(p)1_module_layer_norm_bias", [d]),
                ("\(p)1_module_self_attn_q_proj_weight", [d, d]),
                ("\(p)1_module_self_attn_q_proj_bias", [d]),
                ("\(p)1_module_self_attn_k_proj_weight", [d, d]),
                ("\(p)1_module_self_attn_k_proj_bias", [d]),
                ("\(p)1_module_self_attn_v_proj_weight", [d, d]),
                ("\(p)1_module_self_attn_v_proj_bias", [d]),
                ("\(p)1_module_self_attn_g_proj_weight", [d, d]),
                ("\(p)1_module_self_attn_g_proj_bias", [d]),
                ("\(p)1_module_self_attn_out_proj_weight", [d, d]),
                ("\(p)1_module_self_attn_out_proj_bias", [d]),
                ("\(p)2_module_sequential_0_weight", [d]),
                ("\(p)2_module_sequential_0_bias", [d]),
                ("\(p)2_module_sequential_2_conv_weight", [512, d, 1]),
                ("\(p)2_module_sequential_2_conv_bias", [512]),
                (dwW[l], [d, 1, 16]),
                (dwB[l], [d]),
                ("\(p)2_module_sequential_7_conv_weight", [d, d, 1]),
                ("\(p)2_module_sequential_7_conv_bias", [d]),
                ("\(p)3_module_sequential_0_weight", [d]),
                ("\(p)3_module_sequential_0_bias", [d]),
                ("\(p)3_module_sequential_1_linear_weight", [1024, d]),
                ("\(p)3_module_sequential_1_linear_bias", [1024]),
                ("\(p)3_module_sequential_4_linear_weight", [d, 1024]),
                ("\(p)3_module_sequential_4_linear_bias", [d]),
                ("\(p)4_weight", [d]),
                ("\(p)4_bias", [d]),
            ])
        }
        let a2W = [("var_2273_0", "var_2273_1", "var_2273_2"), ("var_2529_0", "var_2529_1", "var_2529_2")]
        let a2B = [("var_2276_0", "var_2276_1", "var_2276_2"), ("var_2532_0", "var_2532_1", "var_2532_2")]
        for l in 0..<2 {
            let p = "model_dec_attractor_decoder_layers_\(l)_"
            specs.append(contentsOf: [
                ("\(p)self_attn1_q_proj_weight", [d, d]),
                ("\(p)self_attn1_q_proj_bias", [d]),
                ("\(p)self_attn1_k_proj_weight", [d, d]),
                ("\(p)self_attn1_k_proj_bias", [d]),
                ("\(p)self_attn1_v_proj_weight", [d, d]),
                ("\(p)self_attn1_v_proj_bias", [d]),
                ("\(p)self_attn1_g_proj_weight", [d, d]),
                ("\(p)self_attn1_g_proj_bias", [d]),
                ("\(p)self_attn1_out_proj_weight", [d, d]),
                ("\(p)self_attn1_out_proj_bias", [d]),
                ("\(p)norm11_weight", [d]),
                ("\(p)norm11_bias", [d]),
                (a2W[l].0, [d, d]),
                (a2W[l].1, [d, d]),
                (a2W[l].2, [d, d]),
                (a2B[l].0, [d]),
                (a2B[l].1, [d]),
                (a2B[l].2, [d]),
                ("\(p)self_attn2_out_proj_weight", [d, d]),
                ("\(p)self_attn2_out_proj_bias", [d]),
                ("\(p)norm21_weight", [d]),
                ("\(p)norm21_bias", [d]),
                ("\(p)linear1_weight", [2048, d]),
                ("\(p)linear1_bias", [2048]),
                ("\(p)linear2_weight", [d, 2048]),
                ("\(p)linear2_bias", [d]),
                ("\(p)norm22_weight", [d]),
                ("\(p)norm22_bias", [d]),
            ])
        }

        // Compute total bytes so we do a single allocation.
        var totalSize = 64
        for (_, shape) in specs {
            let payloadBytes = shape.reduce(1, *) * 4
            let alignedPayload = (payloadBytes + 63) & ~63
            totalSize += 64 + alignedPayload
        }

        var weightData = Data(count: totalSize)
        var milLines: [String] = ["program(1.3) {", "    func main<ios18>() {"]
        weightData.withUnsafeMutableBytes { raw in
            let base = raw.baseAddress!
            var countLE = UInt32(specs.count).littleEndian
            var verLE = UInt32(2).littleEndian
            memcpy(base, &countLE, 4)
            memcpy(base.advanced(by: 4), &verLE, 4)

            var cursor = 64
            for (name, shape) in specs {
                let numel = shape.reduce(1, *)
                let sizeBytes = UInt64(numel * 4)
                let dataOff = UInt64(cursor + 64)
                var sentinelLE = UInt32(0xDEADBEEF).littleEndian
                var dtypeLE = UInt32(2).littleEndian
                var sizeLE = sizeBytes.littleEndian
                var dataOffLE = dataOff.littleEndian
                memcpy(base.advanced(by: cursor), &sentinelLE, 4)
                memcpy(base.advanced(by: cursor + 4), &dtypeLE, 4)
                memcpy(base.advanced(by: cursor + 8), &sizeLE, 8)
                memcpy(base.advanced(by: cursor + 16), &dataOffLE, 8)

                let payloadPtr = base.advanced(by: cursor + 64).assumingMemoryBound(to: Float.self)
                let isLnW = name.hasSuffix("norm_weight") || name.hasSuffix("norm11_weight")
                    || name.hasSuffix("norm21_weight") || name.hasSuffix("norm22_weight")
                    || name.hasSuffix("sequential_0_weight") || name.hasSuffix("sequential_4_weight")
                for i in 0..<numel {
                    payloadPtr[i] = isLnW ? (1.0 + nextVal() * 0.2) : nextVal()
                }
                let shapeStr = shape.map(String.init).joined(separator: ", ")
                milLines.append(
                    "        tensor<fp32, [\(shapeStr)]> \(name) = const()[name = string(\"\(name)\"), val = tensor<fp32, [\(shapeStr)]>(BLOBFILE(path = string(\"@model_path/weights/weight.bin\"), offset = uint64(\(cursor))))];"
                )
                let alignedPayload = (Int(sizeBytes) + 63) & ~63
                cursor += 64 + alignedPayload
            }
        }
        milLines.append("    }")
        milLines.append("}")

        let milURL = bundleURL.appendingPathComponent("model.mil")
        let binURL = weightsDir.appendingPathComponent("weight.bin")
        try Data(milLines.joined(separator: "\n").utf8).write(to: milURL)
        try weightData.write(to: binURL)
        try fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: milURL.path)
        try fm.setAttributes([.posixPermissions: 0o600], ofItemAtPath: binURL.path)
    }
}

// MARK: - Fast 8 kHz Mel DSP Frontend (vDSP_fft_zrip + AMX cblas_sgemm + vvlog10f)

/// Alternate aligned DSP for the low-latency/CoreML path. The frontend owns all streaming cursors.
public protocol LSEENDMelFrameProcessor: AnyObject {
    func appendMelFrames(
        fromPCM pcm: [Float], pcmHead: Int, frameCount: Int,
        mean: inout [Float], processedMels: inout Int, into mels: inout [Float]
    )
}

/// High-throughput 8 kHz 23-bin Slaney log-Mel frontend with exact causal running CMN.
/// Replaces 1024-pt complex `vDSP_fft_zip` + per-frame `vDSP_mmul` with 1024-pt real `vDSP_fft_zrip`
/// + batched AMX `cblas_sgemm` (`alpha = 0.25`) + vectorized `vvlog10f`.
public final class LSEENDMelFrontend {
    public static let sampleRate: Double = 8_000.0
    public static let fftSize: Int = 1024
    public static let fftLog2N: vDSP_Length = 10
    public static let halfFFTSize: Int = 512
    public static let spectrumBins: Int = 513
    public static let melBins: Int = 23
    public static let frameLength: Int = 200
    public static let frameHop: Int = 80
    public static let centerPadOffset: Int = 412 // (1024 - 200) / 2, even -> 206 split-complex pairs
    public static let batchChunkFrames: Int = 512

    private let fftSetup: FFTSetup
    private let frameProcessor: (any LSEENDMelFrameProcessor)?
    private let window: [Float]      // length 200 (periodic Hann)
    private let flatFilter: [Float]  // [23, 513] row-major Slaney mel filterbank

    // Reusable DSP scratch buffers (zero per-frame heap allocation; ~1.1 MB total).
    private var windowedFrame = [Float](repeating: 0, count: 200)
    private var fftReal = [Float](repeating: 0, count: 512)
    private var fftImag = [Float](repeating: 0, count: 512)
    private lazy var powerMat = [Float](repeating: 0, count: Self.batchChunkFrames * Self.spectrumBins)
    private lazy var bandMat = [Float](repeating: 0, count: Self.batchChunkFrames * Self.melBins)

    // Streaming cursor state matching ProductionLSEEND bit-for-bit.
    public private(set) var pcm: [Float] = [Float](repeating: 0, count: 100)
    public private(set) var pcmHead: Int = 0
    public private(set) var mels: [Float] = [Float](repeating: 0, count: 7 * 23)
    public private(set) var melHeadFrames: Int = 0
    public private(set) var mean: [Float] = [Float](repeating: 0, count: 23)
    public private(set) var processedMels: Int = 0

    public struct PeekCheckpoint {
        let origPCMCount: Int
        let origPCMHead: Int
        let origMelsCount: Int
        let origMelHeadFrames: Int
        let savedMean: [Float]
        let savedProcessedMels: Int
    }

    public init?(frameProcessor: (any LSEENDMelFrameProcessor)? = nil) {
        self.frameProcessor = frameProcessor
        guard let setup = vDSP_create_fftsetup(Self.fftLog2N, FFTRadix(kFFTRadix2)) else {
            return nil
        }
        self.fftSetup = setup
        self.window = (0..<Self.frameLength).map { 0.5 - 0.5 * cos(2 * Float.pi * Float($0) / 200) }
        func hz(_ mel: Double) -> Double {
            mel < 15 ? mel * (200 / 3) : 1000 * exp(log(6.4) / 27 * (mel - 15))
        }
        let maxMel = 15 + log(4) / (log(6.4) / 27)
        let nodes = (0..<25).map { hz(maxMel * Double($0) / 24) }
        var flat = [Float](repeating: 0, count: Self.melBins * Self.spectrumBins)
        for i in 0..<Self.melBins {
            let rowBase = i * Self.spectrumBins
            for bin in 0...512 {
                let f = Double(bin) * 8000 / 1024
                let a = (f - nodes[i]) / (nodes[i + 1] - nodes[i])
                let b = (nodes[i + 2] - f) / (nodes[i + 2] - nodes[i + 1])
                flat[rowBase + bin] = Float(max(0, min(a, b)) * 2 / (nodes[i + 2] - nodes[i]))
            }
        }
        self.flatFilter = flat
    }

    deinit {
        vDSP_destroy_fftsetup(fftSetup)
    }

    public func reset() {
        pcm = [Float](repeating: 0, count: 100)
        pcmHead = 0
        mels = [Float](repeating: 0, count: 7 * 23)
        melHeadFrames = 0
        mean = [Float](repeating: 0, count: 23)
        processedMels = 0
    }

    public var availablePCMCount: Int { pcm.count - pcmHead }
    public var availableMelFrames: Int { (mels.count / Self.melBins) - melHeadFrames }

    public func checkpointForPeek() -> PeekCheckpoint {
        PeekCheckpoint(
            origPCMCount: pcm.count,
            origPCMHead: pcmHead,
            origMelsCount: mels.count,
            origMelHeadFrames: melHeadFrames,
            savedMean: mean,
            savedProcessedMels: processedMels
        )
    }

    public func rollbackPeek(_ cp: PeekCheckpoint) {
        if pcm.count > cp.origPCMCount {
            pcm.removeSubrange(cp.origPCMCount..<pcm.count)
        }
        pcmHead = cp.origPCMHead
        if mels.count > cp.origMelsCount {
            mels.removeSubrange(cp.origMelsCount..<mels.count)
        }
        melHeadFrames = cp.origMelHeadFrames
        mean = cp.savedMean
        processedMels = cp.savedProcessedMels
    }

    public func advanceMelHead(byFrames count: Int, compact: Bool) {
        melHeadFrames += count
        if compact && melHeadFrames >= 1_024 {
            mels.removeFirst(melHeadFrames * Self.melBins)
            melHeadFrames = 0
        }
    }

    /// Appends 8 kHz samples and computes all newly complete 10 ms Mel frames via batched real-FFT + AMX GEMM.
    public func appendPCMAndCompute(_ samples8k: [Float], compactPCM: Bool = true, maxNewFrames: Int = Int.max) {
        if !samples8k.isEmpty {
            pcm.append(contentsOf: samples8k)
        }
        let avail = pcm.count - pcmHead
        guard avail >= Self.frameLength, maxNewFrames > 0 else { return }
        let totalNewFrames = min(maxNewFrames, (avail - Self.frameLength) / Self.frameHop + 1)
        computeBatchedMelFrames(count: totalNewFrames)
        if compactPCM && pcmHead >= 16_384 {
            pcm.removeFirst(pcmHead)
            pcmHead = 0
        }
    }

    public func appendZeroPCMAndCompute(zeroCount: Int, exactNewFrames: Int) {
        precondition(zeroCount >= 0, "appendZeroPCMAndCompute: zeroCount (\(zeroCount)) must be >= 0")
        precondition(exactNewFrames >= 0, "appendZeroPCMAndCompute: exactNewFrames (\(exactNewFrames)) must be >= 0")
        if zeroCount > 0 {
            pcm.append(contentsOf: repeatElement(Float(0), count: zeroCount))
        }
        guard exactNewFrames > 0 else { return }
        let avail = pcm.count - pcmHead
        let maxCompletable = avail >= Self.frameLength ? ((avail - Self.frameLength) / Self.frameHop + 1) : 0
        precondition(
            exactNewFrames <= maxCompletable,
            "appendZeroPCMAndCompute: exactNewFrames (\(exactNewFrames)) exceeds available PCM capacity (\(maxCompletable))"
        )
        computeBatchedMelFrames(count: exactNewFrames)
    }

    private func computeBatchedMelFrames(count totalNewFrames: Int) {
        guard totalNewFrames > 0 else { return }
        if let frameProcessor {
            frameProcessor.appendMelFrames(
                fromPCM: pcm, pcmHead: pcmHead, frameCount: totalNewFrames,
                mean: &mean, processedMels: &processedMels, into: &mels
            )
            pcmHead += totalNewFrames * Self.frameHop
            return
        }
        let oldMelsCount = mels.count
        mels.reserveCapacity(oldMelsCount + totalNewFrames * Self.melBins)
        let splitPadOffset = Self.centerPadOffset / 2 // 206
        let halfWindowComplex = vDSP_Length(Self.frameLength / 2) // 100
        let halfFFT = vDSP_Length(Self.halfFFTSize) // 512
        var floorVal: Float = 1e-10

        var remaining = totalNewFrames
        while remaining > 0 {
            let chunk = min(remaining, Self.batchChunkFrames)

            // 1. Compute `chunk` 1024-pt real FFT power spectra into `powerMat[chunk, 513]`.
            let chunkPCMStart = pcmHead
            pcmHead += chunk * Self.frameHop
            let useParallelFFT = chunk >= 256 && LSEENDHardware.performanceCoreCount > 1
            let fftWorkers = useParallelFFT ? min(4, LSEENDHardware.performanceCoreCount) : 1
            let setupRef = fftSetup

            pcm.withUnsafeBufferPointer { pBuf in
                window.withUnsafeBufferPointer { wBuf in
                    powerMat.withUnsafeMutableBufferPointer { pmBuf in
                        guard let pBase = pBuf.baseAddress,
                              let wBase = wBuf.baseAddress,
                              let pmBase = pmBuf.baseAddress else { return }

                        if fftWorkers == 1 {
                            windowedFrame.withUnsafeMutableBufferPointer { wfBuf in
                                fftReal.withUnsafeMutableBufferPointer { rBuf in
                                    fftImag.withUnsafeMutableBufferPointer { iBuf in
                                        guard let wfBase = wfBuf.baseAddress,
                                              let rBase = rBuf.baseAddress,
                                              let iBase = iBuf.baseAddress else { return }
                                        var fullSplit = DSPSplitComplex(realp: rBase, imagp: iBase)
                                        var padSplit = DSPSplitComplex(
                                            realp: rBase.advanced(by: splitPadOffset),
                                            imagp: iBase.advanced(by: splitPadOffset)
                                        )
                                        for f in 0..<chunk {
                                            vDSP_vmul(
                                                pBase.advanced(by: chunkPCMStart + f * Self.frameHop), 1,
                                                wBase, 1,
                                                wfBase, 1,
                                                vDSP_Length(Self.frameLength)
                                            )
                                            memset(rBase, 0, Self.halfFFTSize * MemoryLayout<Float>.size)
                                            memset(iBase, 0, Self.halfFFTSize * MemoryLayout<Float>.size)
                                            wfBase.withMemoryRebound(to: DSPComplex.self, capacity: 100) { cPtr in
                                                vDSP_ctoz(cPtr, 2, &padSplit, 1, halfWindowComplex)
                                            }
                                            vDSP_fft_zrip(setupRef, &fullSplit, 1, Self.fftLog2N, FFTDirection(FFT_FORWARD))

                                            let rowPtr = pmBase.advanced(by: f * Self.spectrumBins)
                                            let dcVal = rBase[0]
                                            let nyqVal = iBase[0]
                                            vDSP_zvmags(&fullSplit, 1, rowPtr, 1, halfFFT)
                                            rowPtr[0] = dcVal * dcVal
                                            rowPtr[Self.halfFFTSize] = nyqVal * nyqVal
                                        }
                                    }
                                }
                            }
                        } else {
                            let perW = (chunk + fftWorkers - 1) / fftWorkers
                            DispatchQueue.concurrentPerform(iterations: fftWorkers) { wIdx in
                                let fLo = wIdx * perW
                                let fHi = min(chunk, fLo + perW)
                                guard fLo < fHi else { return }
                                var localWin = [Float](repeating: 0, count: Self.frameLength)
                                var localR = [Float](repeating: 0, count: Self.halfFFTSize)
                                var localI = [Float](repeating: 0, count: Self.halfFFTSize)
                                localWin.withUnsafeMutableBufferPointer { wfBuf in
                                    localR.withUnsafeMutableBufferPointer { rBuf in
                                        localI.withUnsafeMutableBufferPointer { iBuf in
                                            guard let wfBase = wfBuf.baseAddress,
                                                  let rBase = rBuf.baseAddress,
                                                  let iBase = iBuf.baseAddress else { return }
                                            var fullSplit = DSPSplitComplex(realp: rBase, imagp: iBase)
                                            var padSplit = DSPSplitComplex(
                                                realp: rBase.advanced(by: splitPadOffset),
                                                imagp: iBase.advanced(by: splitPadOffset)
                                            )
                                            for f in fLo..<fHi {
                                                vDSP_vmul(
                                                    pBase.advanced(by: chunkPCMStart + f * Self.frameHop), 1,
                                                    wBase, 1,
                                                    wfBase, 1,
                                                    vDSP_Length(Self.frameLength)
                                                )
                                                memset(rBase, 0, Self.halfFFTSize * MemoryLayout<Float>.size)
                                                memset(iBase, 0, Self.halfFFTSize * MemoryLayout<Float>.size)
                                                wfBase.withMemoryRebound(to: DSPComplex.self, capacity: 100) { cPtr in
                                                    vDSP_ctoz(cPtr, 2, &padSplit, 1, halfWindowComplex)
                                                }
                                                vDSP_fft_zrip(setupRef, &fullSplit, 1, Self.fftLog2N, FFTDirection(FFT_FORWARD))

                                                let rowPtr = pmBase.advanced(by: f * Self.spectrumBins)
                                                let dcVal = rBase[0]
                                                let nyqVal = iBase[0]
                                                vDSP_zvmags(&fullSplit, 1, rowPtr, 1, halfFFT)
                                                rowPtr[0] = dcVal * dcVal
                                                rowPtr[Self.halfFFTSize] = nyqVal * nyqVal
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }

            // 2. Single AMX cblas_sgemm: [chunk, 513] @ [23, 513]^T -> [chunk, 23] with alpha = 0.25 (zrip 2x^2 scale).
            powerMat.withUnsafeBufferPointer { pmBuf in
                flatFilter.withUnsafeBufferPointer { ffBuf in
                    bandMat.withUnsafeMutableBufferPointer { bmBuf in
                        guard let pmBase = pmBuf.baseAddress,
                              let ffBase = ffBuf.baseAddress,
                              let bmBase = bmBuf.baseAddress else { return }
                        cblas_sgemm(
                            CblasRowMajor, CblasNoTrans, CblasTrans,
                            Int32(chunk), Int32(Self.melBins), Int32(Self.spectrumBins),
                            0.25,
                            pmBase, Int32(Self.spectrumBins),
                            ffBase, Int32(Self.spectrumBins),
                            0.0,
                            bmBase, Int32(Self.melBins)
                        )
                        // 3. Clamp >= 1e-10 and vectorized log10 via vvlog10f.
                        let elemCount = chunk * Self.melBins
                        vDSP_vthr(bmBase, 1, &floorVal, bmBase, 1, vDSP_Length(elemCount))
                        var n32 = Int32(elemCount)
                        vvlog10f(bmBase, bmBase, &n32)
                    }
                }
            }

            // 4. Exact causal running CMN mean update & append to `mels`.
            let appendBase = mels.count
            mels.append(contentsOf: repeatElement(Float(0), count: chunk * Self.melBins))
            bandMat.withUnsafeBufferPointer { bmBuf in
                mean.withUnsafeMutableBufferPointer { meanBuf in
                    mels.withUnsafeMutableBufferPointer { melBuf in
                        guard let bm = bmBuf.baseAddress,
                              let mPtr = meanBuf.baseAddress,
                              let dst = melBuf.baseAddress else { return }
                        for f in 0..<chunk {
                            processedMels += 1
                            let invN = 1.0 / Float(processedMels)
                            let srcRow = bm.advanced(by: f * Self.melBins)
                            let dstRow = dst.advanced(by: appendBase + f * Self.melBins)
                            for b in 0..<Self.melBins {
                                // Match the live DSP floor even if a corrupt sample overflowed the FFT.
                                let raw = srcRow[b]
                                let val: Float = raw.isFinite ? raw : -10
                                let updated = mPtr[b] + (val - mPtr[b]) * invN
                                mPtr[b] = updated
                                dstRow[b] = val - updated
                            }
                        }
                    }
                }
            }

            remaining -= chunk
        }
    }
}

// MARK: - Hardware Topology Helper

internal enum LSEENDHardware {
    static let performanceCoreCount: Int = {
        var val: Int32 = 0
        var size = MemoryLayout<Int32>.size
        if sysctlbyname("hw.perflevel0.physicalcpu", &val, &size, nil, 0) == 0, val > 0 {
            return min(max(Int(val), 1), 8)
        }
        return min(max(ProcessInfo.processInfo.activeProcessorCount, 1), 8)
    }()
}

// MARK: - Pure-CPU Full-FP32 Accelerate AMX/SME Runner

/// Pure-CPU Full-FP32 Accelerate AMX/SME execution engine for LS-EEND.
///
/// Key properties:
/// - **0% GPU contention** (safe alongside live MLX Qwen ASR).
/// - **Full FP32 precision** across all weights, activations, and recurrent states (`maxAbs ~ 2e-6`).
/// - **Exact algebraic chunkwise retention** (`subB = 64`) using `cblas_sgemm` with zero approximation.
/// - **L2-tiled Decoder/Encoder FFN** (`tileM = 192`) bounding scratch RAM (`~118 MB` total at `T = 128`).
public final class AccelerateLSEENDRunner: LSEENDRunner {
    public let weights: LSEENDWeightPack
    public let maxBatchSize: Int
    public let workerCount: Int

    // Separate stored arrays (avoids Swift exclusivity conflicts when borrowing KV & scale simultaneously).
    private var stEncRetKV: [Float]
    private var stEncRetScale: [Float]
    private var stEncConvCache: [Float]
    private var stTopBuffer: [Float]
    private var stDecRetKV: [Float]
    private var stDecRetScale: [Float]

    // Pre-allocated reusable CPU work buffers (zero per-batch heap churn).
    private var encX: [Float]          // [T, 256]
    private var encLN: [Float]         // [T, 256]
    private var encSub: [Float]        // [T, 256]
    private var encQKVG: [Float]       // [T, 1024]
    private var encConvPW1: [Float]    // [T, 512]
    private var encConvDWIn: [Float]   // [15 + T, 256]
    private var encConvAct: [Float]    // [T, 256]
    private var topHist: [Float]       // [19 + T, 256]
    private var topIm2Col: [Float]     // [T, 4864]
    private var x19: [Float]           // [T, 256]
    private var decBase: [Float]       // [T, 256]

    private var decX: [Float]          // [T * 12, 256]
    private var decSub: [Float]        // [T * 12, 256]
    private var decQKVG: [Float]       // [T * 12, 1024] (also reused for attn2 QKV [T * 12, 768])

    // Per-worker L2-resident scratch for tiled FFN & chunkwise retention (avoids 25 MB untiled FFN buffer).
    private static let ffnTileM: Int = 192
    private static let retSubB: Int = 64

    private struct WorkerScratch {
        var ffnHidden: [Float] // [192, 2048] (1.5 MB, fits in L2!)
        var ffnExpTmp: [Float] // [192, 1024]
        var retQ: [Float]      // [64, 64]
        var retK: [Float]      // [64, 64]
        var retV: [Float]      // [64, 64]
        var retA: [Float]      // [64, 64]
        var retY: [Float]      // [64, 64]
        var retG: [Float]      // [64, 64]
        var retExp: [Float]    // [64, 64]
        var attnQ: [Float]     // [12, 64]
        var attnK: [Float]     // [12, 64]
        var attnV: [Float]     // [12, 64]
        var attnS: [Float]     // [12, 12]
        var attnO: [Float]     // [12, 64]

        init() {
            self.ffnHidden = [Float](repeating: 0, count: AccelerateLSEENDRunner.ffnTileM * LSEENDConstants.decFFNDim)
            self.ffnExpTmp = [Float](repeating: 0, count: AccelerateLSEENDRunner.ffnTileM * LSEENDConstants.encFFNDim)
            let b = AccelerateLSEENDRunner.retSubB
            let hd = LSEENDConstants.headDim
            self.retQ = [Float](repeating: 0, count: b * hd)
            self.retK = [Float](repeating: 0, count: b * hd)
            self.retV = [Float](repeating: 0, count: b * hd)
            self.retA = [Float](repeating: 0, count: b * b)
            self.retY = [Float](repeating: 0, count: b * hd)
            self.retG = [Float](repeating: 0, count: b * hd)
            self.retExp = [Float](repeating: 0, count: b * hd)
            self.attnQ = [Float](repeating: 0, count: LSEENDConstants.numSlots * hd)
            self.attnK = [Float](repeating: 0, count: LSEENDConstants.numSlots * hd)
            self.attnV = [Float](repeating: 0, count: LSEENDConstants.numSlots * hd)
            self.attnS = [Float](repeating: 0, count: LSEENDConstants.numSlots * LSEENDConstants.numSlots)
            self.attnO = [Float](repeating: 0, count: LSEENDConstants.numSlots * hd)
        }
    }

    private let workerScratches: UnsafeMutablePointer<WorkerScratch>

    public init(weights: LSEENDWeightPack, maxBatchSize: Int = 128, maxWorkers: Int? = nil) {
        let clampedBatch = max(1, maxBatchSize)
        let workers = max(1, min(maxWorkers ?? LSEENDHardware.performanceCoreCount, 8))
        self.weights = weights
        self.maxBatchSize = clampedBatch
        self.workerCount = workers
        self.stEncRetKV = [Float](repeating: 0, count: LSEENDState.encRetKVCount)
        self.stEncRetScale = [Float](repeating: 0, count: LSEENDState.encRetScaleCount)
        self.stEncConvCache = [Float](repeating: 0, count: LSEENDState.encConvCacheCount)
        self.stTopBuffer = [Float](repeating: 0, count: LSEENDState.topBufferCount)
        self.stDecRetKV = [Float](repeating: 0, count: LSEENDState.decRetKVCount)
        self.stDecRetScale = [Float](repeating: 0, count: LSEENDState.decRetScaleCount)

        let d = LSEENDConstants.hiddenDim
        let maxDecRows = clampedBatch * LSEENDConstants.numSlots
        self.encX = [Float](repeating: 0, count: clampedBatch * d)
        self.encLN = [Float](repeating: 0, count: clampedBatch * d)
        self.encSub = [Float](repeating: 0, count: clampedBatch * d)
        self.encQKVG = [Float](repeating: 0, count: clampedBatch * 4 * d)
        self.encConvPW1 = [Float](repeating: 0, count: clampedBatch * 2 * d)
        self.encConvDWIn = [Float](repeating: 0, count: (LSEENDConstants.convCacheLen + clampedBatch) * d)
        self.encConvAct = [Float](repeating: 0, count: clampedBatch * d)
        self.topHist = [Float](repeating: 0, count: (LSEENDConstants.topWindow + clampedBatch) * d)
        self.topIm2Col = [Float](repeating: 0, count: clampedBatch * LSEENDConstants.topFlatDim)
        self.x19 = [Float](repeating: 0, count: clampedBatch * d)
        self.decBase = [Float](repeating: 0, count: clampedBatch * d)
        self.decX = [Float](repeating: 0, count: maxDecRows * d)
        self.decSub = [Float](repeating: 0, count: maxDecRows * d)
        self.decQKVG = [Float](repeating: 0, count: maxDecRows * 4 * d)

        self.workerScratches = UnsafeMutablePointer<WorkerScratch>.allocate(capacity: workers)
        for i in 0..<workers {
            self.workerScratches.advanced(by: i).initialize(to: WorkerScratch())
        }
    }

    deinit {
        workerScratches.deinitialize(count: workerCount)
        workerScratches.deallocate()
    }

    public func reset() {
        stEncRetKV.withUnsafeMutableBytes { if let b = $0.baseAddress { memset(b, 0, $0.count) } }
        stEncRetScale.withUnsafeMutableBytes { if let b = $0.baseAddress { memset(b, 0, $0.count) } }
        stEncConvCache.withUnsafeMutableBytes { if let b = $0.baseAddress { memset(b, 0, $0.count) } }
        stTopBuffer.withUnsafeMutableBytes { if let b = $0.baseAddress { memset(b, 0, $0.count) } }
        stDecRetKV.withUnsafeMutableBytes { if let b = $0.baseAddress { memset(b, 0, $0.count) } }
        stDecRetScale.withUnsafeMutableBytes { if let b = $0.baseAddress { memset(b, 0, $0.count) } }
    }

    public func snapshotState() -> LSEENDState {
        var s = LSEENDState()
        s.encRetKV = stEncRetKV
        s.encRetScale = stEncRetScale
        s.encConvCache = stEncConvCache
        s.topBuffer = stTopBuffer
        s.decRetKV = stDecRetKV
        s.decRetScale = stDecRetScale
        return s
    }

    public func restoreState(_ snapshot: LSEENDState) {
        snapshot.validateCounts()
        stEncRetKV = snapshot.encRetKV
        stEncRetScale = snapshot.encRetScale
        stEncConvCache = snapshot.encConvCache
        stTopBuffer = snapshot.topBuffer
        stDecRetKV = snapshot.decRetKV
        stDecRetScale = snapshot.decRetScale
    }

    /// Runs arbitrary `steps >= 1` frames by slicing into chunks of `<= maxBatchSize`.
    public func stepBatch(features: [Float], steps: Int, decodeFlags: [Bool]) throws -> [Float] {
        guard steps != 0 else { return [] }
        guard steps > 0, steps <= features.count / LSEENDConstants.inputDim, decodeFlags.count >= steps else {
            throw LSEENDNativeError.invalidInput("features/decodeFlags shorter than steps=\(steps)")
        }
        // Check only active rows, since the worker reuses a larger staging array across pushes.
        guard features.prefix(steps * LSEENDConstants.inputDim).allSatisfy(\.isFinite) else {
            throw LSEENDNativeError.invalidInput("non-finite feature")
        }
        var outLogits = [Float](repeating: 0, count: steps * LSEENDConstants.numSlots)
        var stepOffset = 0
        while stepOffset < steps {
            let chunk = min(maxBatchSize, steps - stepOffset)
            features.withUnsafeBufferPointer { fBuf in
                outLogits.withUnsafeMutableBufferPointer { oBuf in
                    let fPtr = fBuf.baseAddress!.advanced(by: stepOffset * LSEENDConstants.inputDim)
                    let oPtr = oBuf.baseAddress!.advanced(by: stepOffset * LSEENDConstants.numSlots)
                    let flagsSlice = decodeFlags[stepOffset..<(stepOffset + chunk)]
                    runSingleChunk(featuresPtr: fPtr, steps: chunk, decodeFlags: flagsSlice, logitsOut: oPtr)
                }
            }
            stepOffset += chunk
        }
        return outLogits
    }

    // MARK: - Core CPU Kernels

    @inline(__always)
    private static func gemmNT(
        m: Int, n: Int, k: Int,
        a: UnsafePointer<Float>, lda: Int,
        b: UnsafePointer<Float>, ldb: Int,
        c: UnsafeMutablePointer<Float>, ldc: Int,
        alpha: Float = 1.0, beta: Float = 0.0
    ) {
        cblas_sgemm(
            CblasRowMajor, CblasNoTrans, CblasTrans,
            Int32(m), Int32(n), Int32(k),
            alpha, a, Int32(lda), b, Int32(ldb),
            beta, c, Int32(ldc)
        )
    }

    /// Enforces thread-local single-threaded BLAS inside `DispatchQueue.concurrentPerform` worker threads
    /// (per macOS `vecLib/Headers/thread_api.h`, `BLASSetThreading` is thread-local) and restores prior state.
    @inline(__always)
    private static func withSingleThreadedBLAS<R>(_ body: () -> R) -> R {
        let prev = BLASGetThreading()
        _ = BLASSetThreading(BLAS_THREADING_SINGLE_THREADED)
        defer { _ = BLASSetThreading(prev) }
        return body()
    }

    /// Evenly partitions rows `0..<m` across `workerCount` P-cores when problem size justifies fan-out.
    private func parallelGemmNT(
        m: Int, n: Int, k: Int,
        a: UnsafePointer<Float>, lda: Int,
        b: UnsafePointer<Float>, ldb: Int,
        c: UnsafeMutablePointer<Float>, ldc: Int,
        minRowsForParallel: Int = 128
    ) {
        guard workerCount > 1 && m >= minRowsForParallel else {
            Self.gemmNT(m: m, n: n, k: k, a: a, lda: lda, b: b, ldb: ldb, c: c, ldc: ldc)
            return
        }
        let workers = min(workerCount, m)
        DispatchQueue.concurrentPerform(iterations: workers) { wIdx in
            Self.withSingleThreadedBLAS {
                let rLo = (m * wIdx) / workers
                let rHi = (m * (wIdx + 1)) / workers
                let rows = rHi - rLo
                guard rows > 0 else { return }
                Self.gemmNT(
                    m: rows, n: n, k: k,
                    a: a.advanced(by: rLo * lda), lda: lda,
                    b: b, ldb: ldb,
                    c: c.advanced(by: rLo * ldc), ldc: ldc
                )
            }
        }
    }

    /// Fused parallel `outProj` GEMM + residual + bias + Post-LN across evenly partitioned row slices.
    private func parallelProjAndPostLN256(
        rows: Int,
        src: UnsafePointer<Float>,
        weight: UnsafePointer<Float>,
        bias: UnsafePointer<Float>,
        gamma: UnsafePointer<Float>,
        beta: UnsafePointer<Float>,
        tmp: UnsafeMutablePointer<Float>,
        res: UnsafeMutablePointer<Float>
    ) {
        let d = LSEENDConstants.hiddenDim
        guard workerCount > 1 && rows >= 128 else {
            Self.gemmNT(m: rows, n: d, k: d, a: src, lda: d, b: weight, ldb: d, c: tmp, ldc: d)
            Self.fusedResidualBiasPostLN256(res: res, sub: tmp, subBias: bias, gamma: gamma, beta: beta, rows: rows)
            return
        }
        let workers = min(workerCount, rows)
        DispatchQueue.concurrentPerform(iterations: workers) { wIdx in
            Self.withSingleThreadedBLAS {
                let rLo = (rows * wIdx) / workers
                let rHi = (rows * (wIdx + 1)) / workers
                let m = rHi - rLo
                guard m > 0 else { return }
                let off = rLo * d
                Self.gemmNT(m: m, n: d, k: d, a: src.advanced(by: off), lda: d, b: weight, ldb: d, c: tmp.advanced(by: off), ldc: d)
                Self.fusedResidualBiasPostLN256(res: res.advanced(by: off), sub: tmp.advanced(by: off), subBias: bias, gamma: gamma, beta: beta, rows: m)
            }
        }
    }

    /// SIMD4 LayerNorm over `rows` rows of length `256` with optional bias add before norm.
    private static func layerNorm256(
        src: UnsafePointer<Float>,
        preBias: UnsafePointer<Float>?,
        gamma: UnsafePointer<Float>,
        beta: UnsafePointer<Float>,
        dst: UnsafeMutablePointer<Float>,
        rows: Int,
        eps: Float = LSEENDConstants.lnEps
    ) {
        let d = 256
        let invD: Float = 1.0 / 256.0
        for r in 0..<rows {
            let x = src.advanced(by: r * d)
            let y = dst.advanced(by: r * d)
            var s0 = SIMD4<Float>.zero
            var s1 = SIMD4<Float>.zero
            var s2 = SIMD4<Float>.zero
            var s3 = SIMD4<Float>.zero
            if let pb = preBias {
                let x4 = UnsafeRawPointer(x).assumingMemoryBound(to: SIMD4<Float>.self)
                let b4 = UnsafeRawPointer(pb).assumingMemoryBound(to: SIMD4<Float>.self)
                let y4 = UnsafeMutableRawPointer(y).assumingMemoryBound(to: SIMD4<Float>.self)
                var i = 0
                while i < 64 {
                    let v0 = x4[i] + b4[i]
                    let v1 = x4[i + 1] + b4[i + 1]
                    let v2 = x4[i + 2] + b4[i + 2]
                    let v3 = x4[i + 3] + b4[i + 3]
                    y4[i] = v0; y4[i + 1] = v1; y4[i + 2] = v2; y4[i + 3] = v3
                    s0 += v0; s1 += v1; s2 += v2; s3 += v3
                    i += 4
                }
                let mean = ((s0 + s1) + (s2 + s3)).sum() * invD
                let meanV = SIMD4<Float>(repeating: mean)
                var v0 = SIMD4<Float>.zero; var v1 = SIMD4<Float>.zero
                var v2 = SIMD4<Float>.zero; var v3 = SIMD4<Float>.zero
                i = 0
                while i < 64 {
                    let d0 = y4[i] - meanV
                    let d1 = y4[i + 1] - meanV
                    let d2 = y4[i + 2] - meanV
                    let d3 = y4[i + 3] - meanV
                    v0 += d0 * d0; v1 += d1 * d1; v2 += d2 * d2; v3 += d3 * d3
                    i += 4
                }
                let variance = ((v0 + v1) + (v2 + v3)).sum() * invD
                let invStd = SIMD4<Float>(repeating: 1.0 / sqrt(variance + eps))
                let g4 = UnsafeRawPointer(gamma).assumingMemoryBound(to: SIMD4<Float>.self)
                let bt4 = UnsafeRawPointer(beta).assumingMemoryBound(to: SIMD4<Float>.self)
                for j in 0..<64 {
                    y4[j] = (y4[j] - meanV) * invStd * g4[j] + bt4[j]
                }
            } else {
                let x4 = UnsafeRawPointer(x).assumingMemoryBound(to: SIMD4<Float>.self)
                let y4 = UnsafeMutableRawPointer(y).assumingMemoryBound(to: SIMD4<Float>.self)
                var i = 0
                while i < 64 {
                    s0 += x4[i]; s1 += x4[i + 1]; s2 += x4[i + 2]; s3 += x4[i + 3]
                    i += 4
                }
                let mean = ((s0 + s1) + (s2 + s3)).sum() * invD
                let meanV = SIMD4<Float>(repeating: mean)
                var v0 = SIMD4<Float>.zero; var v1 = SIMD4<Float>.zero
                var v2 = SIMD4<Float>.zero; var v3 = SIMD4<Float>.zero
                i = 0
                while i < 64 {
                    let d0 = x4[i] - meanV
                    let d1 = x4[i + 1] - meanV
                    let d2 = x4[i + 2] - meanV
                    let d3 = x4[i + 3] - meanV
                    v0 += d0 * d0; v1 += d1 * d1; v2 += d2 * d2; v3 += d3 * d3
                    i += 4
                }
                let variance = ((v0 + v1) + (v2 + v3)).sum() * invD
                let invStd = SIMD4<Float>(repeating: 1.0 / sqrt(variance + eps))
                let g4 = UnsafeRawPointer(gamma).assumingMemoryBound(to: SIMD4<Float>.self)
                let bt4 = UnsafeRawPointer(beta).assumingMemoryBound(to: SIMD4<Float>.self)
                for j in 0..<64 {
                    y4[j] = (x4[j] - meanV) * invStd * g4[j] + bt4[j]
                }
            }
        }
    }

    /// Fused `res[r, c] = LayerNorm(res[r, c] + sub[r, c] + subBias[c], gamma, beta, eps=1e-5)` in-place on `res`.
    private static func fusedResidualBiasPostLN256(
        res: UnsafeMutablePointer<Float>,
        sub: UnsafePointer<Float>,
        subBias: UnsafePointer<Float>,
        gamma: UnsafePointer<Float>,
        beta: UnsafePointer<Float>,
        rows: Int
    ) {
        let d = 256
        let invD: Float = 1.0 / 256.0
        let sb4 = UnsafeRawPointer(subBias).assumingMemoryBound(to: SIMD4<Float>.self)
        let g4 = UnsafeRawPointer(gamma).assumingMemoryBound(to: SIMD4<Float>.self)
        let bt4 = UnsafeRawPointer(beta).assumingMemoryBound(to: SIMD4<Float>.self)
        for r in 0..<rows {
            let r4 = UnsafeMutableRawPointer(res.advanced(by: r * d)).assumingMemoryBound(to: SIMD4<Float>.self)
            let s4 = UnsafeRawPointer(sub.advanced(by: r * d)).assumingMemoryBound(to: SIMD4<Float>.self)
            var sum0 = SIMD4<Float>.zero; var sum1 = SIMD4<Float>.zero
            var sum2 = SIMD4<Float>.zero; var sum3 = SIMD4<Float>.zero
            var i = 0
            while i < 64 {
                let u0 = r4[i] + s4[i] + sb4[i]
                let u1 = r4[i + 1] + s4[i + 1] + sb4[i + 1]
                let u2 = r4[i + 2] + s4[i + 2] + sb4[i + 2]
                let u3 = r4[i + 3] + s4[i + 3] + sb4[i + 3]
                r4[i] = u0; r4[i + 1] = u1; r4[i + 2] = u2; r4[i + 3] = u3
                sum0 += u0; sum1 += u1; sum2 += u2; sum3 += u3
                i += 4
            }
            let mean = ((sum0 + sum1) + (sum2 + sum3)).sum() * invD
            let meanV = SIMD4<Float>(repeating: mean)
            var v0 = SIMD4<Float>.zero; var v1 = SIMD4<Float>.zero
            var v2 = SIMD4<Float>.zero; var v3 = SIMD4<Float>.zero
            i = 0
            while i < 64 {
                let d0 = r4[i] - meanV
                let d1 = r4[i + 1] - meanV
                let d2 = r4[i + 2] - meanV
                let d3 = r4[i + 3] - meanV
                v0 += d0 * d0; v1 += d1 * d1; v2 += d2 * d2; v3 += d3 * d3
                i += 4
            }
            let variance = ((v0 + v1) + (v2 + v3)).sum() * invD
            let invStd = SIMD4<Float>(repeating: 1.0 / sqrt(variance + LSEENDConstants.lnEps))
            for j in 0..<64 {
                r4[j] = (r4[j] - meanV) * invStd * g4[j] + bt4[j]
            }
        }
    }

    private static func addScaledBiasResidual256(
        res: UnsafeMutablePointer<Float>,
        sub: UnsafePointer<Float>,
        bias: UnsafePointer<Float>,
        scale: Float,
        rows: Int
    ) {
        let b4 = UnsafeRawPointer(bias).assumingMemoryBound(to: SIMD4<Float>.self)
        let sc = SIMD4<Float>(repeating: scale)
        for r in 0..<rows {
            let r4 = UnsafeMutableRawPointer(res.advanced(by: r * 256)).assumingMemoryBound(to: SIMD4<Float>.self)
            let s4 = UnsafeRawPointer(sub.advanced(by: r * 256)).assumingMemoryBound(to: SIMD4<Float>.self)
            for j in 0..<64 {
                r4[j] += sc * (s4[j] + b4[j])
            }
        }
    }

    /// Vectorized `x[i] = (x[i] + bias[i % dim]) / (1 + exp(-(x[i] + bias[i % dim])))` using `vvexpf`.
    private static func biasSiLUInPlace(
        data: UnsafeMutablePointer<Float>,
        expTmp: UnsafeMutablePointer<Float>,
        bias: UnsafePointer<Float>,
        rows: Int,
        dim: Int
    ) {
        let vecCount = dim / 4
        let b4 = UnsafeRawPointer(bias).assumingMemoryBound(to: SIMD4<Float>.self)
        for r in 0..<rows {
            let d4 = UnsafeMutableRawPointer(data.advanced(by: r * dim)).assumingMemoryBound(to: SIMD4<Float>.self)
            let e4 = UnsafeMutableRawPointer(expTmp.advanced(by: r * dim)).assumingMemoryBound(to: SIMD4<Float>.self)
            for j in 0..<vecCount {
                let v = d4[j] + b4[j]
                d4[j] = v
                e4[j] = -v
            }
        }
        var n32 = Int32(rows * dim)
        vvexpf(expTmp, expTmp, &n32)
        let totalVec = (rows * dim) / 4
        let d4 = UnsafeMutableRawPointer(data).assumingMemoryBound(to: SIMD4<Float>.self)
        let e4 = UnsafeRawPointer(expTmp).assumingMemoryBound(to: SIMD4<Float>.self)
        let one = SIMD4<Float>(repeating: 1.0)
        for j in 0..<totalVec {
            d4[j] = d4[j] / (one + e4[j])
        }
    }

    /// Exact algebraic chunkwise retention (`gamma = 1.0`, `subB = 64`) for one `(slot, head)` stream,
    /// fused with per-head `LayerNorm_no_affine(eps = 1e-6)` and `SiLU(G) * lnY`.
    private static func runRetentionStream(
        qkvgBase: UnsafePointer<Float>,
        qkvgBias: UnsafePointer<Float>,
        qkvgRowStride: Int,
        outBase: UnsafeMutablePointer<Float>,
        outRowStride: Int,
        headOffset: Int,
        steps: Int,
        kvState: UnsafeMutablePointer<Float>,
        scaleState: UnsafeMutablePointer<Float>,
        scratch: UnsafeMutablePointer<WorkerScratch>
    ) {
        let hd = LSEENDConstants.headDim // 64
        let subB = AccelerateLSEENDRunner.retSubB // 64
        let qBias = qkvgBias.advanced(by: headOffset)
        let kBias = qkvgBias.advanced(by: 256 + headOffset)
        let vBias = qkvgBias.advanced(by: 512 + headOffset)
        let gBias = qkvgBias.advanced(by: 768 + headOffset)
        let qb4 = UnsafeRawPointer(qBias).assumingMemoryBound(to: SIMD4<Float>.self)
        let kb4 = UnsafeRawPointer(kBias).assumingMemoryBound(to: SIMD4<Float>.self)
        let vb4 = UnsafeRawPointer(vBias).assumingMemoryBound(to: SIMD4<Float>.self)
        let gb4 = UnsafeRawPointer(gBias).assumingMemoryBound(to: SIMD4<Float>.self)

        var curScale = scaleState.pointee
        let inv64: Float = 1.0 / 64.0
        let one4 = SIMD4<Float>(repeating: 1.0)

        scratch.pointee.retQ.withUnsafeMutableBufferPointer { qBuf in
            scratch.pointee.retK.withUnsafeMutableBufferPointer { kBuf in
                scratch.pointee.retV.withUnsafeMutableBufferPointer { vBuf in
                    scratch.pointee.retA.withUnsafeMutableBufferPointer { aBuf in
                        scratch.pointee.retY.withUnsafeMutableBufferPointer { yBuf in
                            scratch.pointee.retG.withUnsafeMutableBufferPointer { gBuf in
                                scratch.pointee.retExp.withUnsafeMutableBufferPointer { eBuf in
                                    let qPtr = qBuf.baseAddress!
                                    let kPtr = kBuf.baseAddress!
                                    let vPtr = vBuf.baseAddress!
                                    let aPtr = aBuf.baseAddress!
                                    let yPtr = yBuf.baseAddress!
                                    let gPtr = gBuf.baseAddress!
                                    let ePtr = eBuf.baseAddress!

                                    var t0 = 0
                                    while t0 < steps {
                                        let c = min(subB, steps - t0)
                                        // 1. Gather Q, K, V, G with bias add into L1-resident [c, 64] tiles.
                                        for r in 0..<c {
                                            let row = qkvgBase.advanced(by: (t0 + r) * qkvgRowStride)
                                            let rq4 = UnsafeRawPointer(row.advanced(by: headOffset)).assumingMemoryBound(to: SIMD4<Float>.self)
                                            let rk4 = UnsafeRawPointer(row.advanced(by: 256 + headOffset)).assumingMemoryBound(to: SIMD4<Float>.self)
                                            let rv4 = UnsafeRawPointer(row.advanced(by: 512 + headOffset)).assumingMemoryBound(to: SIMD4<Float>.self)
                                            let rg4 = UnsafeRawPointer(row.advanced(by: 768 + headOffset)).assumingMemoryBound(to: SIMD4<Float>.self)

                                            let dq4 = UnsafeMutableRawPointer(qPtr.advanced(by: r * hd)).assumingMemoryBound(to: SIMD4<Float>.self)
                                            let dk4 = UnsafeMutableRawPointer(kPtr.advanced(by: r * hd)).assumingMemoryBound(to: SIMD4<Float>.self)
                                            let dv4 = UnsafeMutableRawPointer(vPtr.advanced(by: r * hd)).assumingMemoryBound(to: SIMD4<Float>.self)
                                            let dg4 = UnsafeMutableRawPointer(gPtr.advanced(by: r * hd)).assumingMemoryBound(to: SIMD4<Float>.self)
                                            let de4 = UnsafeMutableRawPointer(ePtr.advanced(by: r * hd)).assumingMemoryBound(to: SIMD4<Float>.self)

                                            for j in 0..<16 {
                                                dq4[j] = rq4[j] + qb4[j]
                                                dk4[j] = rk4[j] + kb4[j]
                                                dv4[j] = rv4[j] + vb4[j]
                                                let gv = rg4[j] + gb4[j]
                                                dg4[j] = gv
                                                de4[j] = -gv
                                            }
                                        }

                                        let s0 = curScale
                                        let sqrtS0 = sqrt(s0)
                                        if c == 1 {
                                            // Fast single-step path (avoids small-matrix GEMM setup for T=1).
                                            let sNew = s0 + 1.0
                                            let invSqrtNew = 1.0 / sqrt(sNew)
                                            var blend = sqrtS0 * invSqrtNew
                                            if s0 > 0 {
                                                vDSP_vsmul(kvState, 1, &blend, kvState, 1, vDSP_Length(hd * hd))
                                            } else {
                                                memset(kvState, 0, hd * hd * MemoryLayout<Float>.size)
                                            }
                                            cblas_sger(CblasRowMajor, Int32(hd), Int32(hd), invSqrtNew, vPtr, 1, kPtr, 1, kvState, Int32(hd))
                                            cblas_sgemv(CblasRowMajor, CblasNoTrans, Int32(hd), Int32(hd), 1.0, kvState, Int32(hd), qPtr, 1, 0.0, yPtr, 1)
                                            curScale = sNew
                                        } else {
                                            // 2. Exact chunkwise output:
                                            //    Y_unscaled = sqrt(s0) * (Q @ S0^T) + tril(Q @ K^T) @ V
                                            if s0 > 0 {
                                                cblas_sgemm(
                                                    CblasRowMajor, CblasNoTrans, CblasTrans,
                                                    Int32(c), Int32(hd), Int32(hd),
                                                    sqrtS0, qPtr, Int32(hd), kvState, Int32(hd),
                                                    0.0, yPtr, Int32(hd)
                                                )
                                            }
                                            cblas_sgemm(
                                                CblasRowMajor, CblasNoTrans, CblasTrans,
                                                Int32(c), Int32(c), Int32(hd),
                                                1.0, qPtr, Int32(hd), kPtr, Int32(hd),
                                                0.0, aPtr, Int32(c)
                                            )
                                            for r in 0..<(c - 1) {
                                                memset(aPtr.advanced(by: r * c + r + 1), 0, (c - r - 1) * MemoryLayout<Float>.size)
                                            }
                                            cblas_sgemm(
                                                CblasRowMajor, CblasNoTrans, CblasNoTrans,
                                                Int32(c), Int32(hd), Int32(c),
                                                1.0, aPtr, Int32(c), vPtr, Int32(hd),
                                                s0 > 0 ? 1.0 : 0.0, yPtr, Int32(hd)
                                            )

                                            // 3. Exact chunkwise state update in one BLAS call:
                                            //    S_new = (sqrt(s0)/sqrt(s0+C)) * S0 + (1/sqrt(s0+C)) * (V^T @ K)
                                            let sNew = s0 + Float(c)
                                            let invSqrtNew = 1.0 / sqrt(sNew)
                                            let blend = (s0 > 0) ? (sqrtS0 * invSqrtNew) : 0.0
                                            cblas_sgemm(
                                                CblasRowMajor, CblasTrans, CblasNoTrans,
                                                Int32(hd), Int32(hd), Int32(c),
                                                invSqrtNew, vPtr, Int32(hd), kPtr, Int32(hd),
                                                blend, kvState, Int32(hd)
                                            )
                                            curScale = sNew
                                        }

                                        // 4. Vectorized exp(-G) for entire sub-block, then fused 1/sqrt(s0+r+1) + LN(1e-6) + SiLU(G)*Y.
                                        var expCount = Int32(c * hd)
                                        vvexpf(ePtr, ePtr, &expCount)

                                        for r in 0..<c {
                                            let y4 = UnsafeMutableRawPointer(yPtr.advanced(by: r * hd)).assumingMemoryBound(to: SIMD4<Float>.self)
                                            if c > 1 {
                                                let invScale = SIMD4<Float>(repeating: 1.0 / sqrt(s0 + Float(r + 1)))
                                                for j in 0..<16 { y4[j] *= invScale }
                                            }
                                            var sum0 = SIMD4<Float>.zero; var sum1 = SIMD4<Float>.zero
                                            var sum2 = SIMD4<Float>.zero; var sum3 = SIMD4<Float>.zero
                                            var j = 0
                                            while j < 16 {
                                                sum0 += y4[j]; sum1 += y4[j + 1]; sum2 += y4[j + 2]; sum3 += y4[j + 3]
                                                j += 4
                                            }
                                            let mean = ((sum0 + sum1) + (sum2 + sum3)).sum() * inv64
                                            let meanV = SIMD4<Float>(repeating: mean)
                                            var v0 = SIMD4<Float>.zero; var v1 = SIMD4<Float>.zero
                                            var v2 = SIMD4<Float>.zero; var v3 = SIMD4<Float>.zero
                                            j = 0
                                            while j < 16 {
                                                let d0 = y4[j] - meanV; let d1 = y4[j + 1] - meanV
                                                let d2 = y4[j + 2] - meanV; let d3 = y4[j + 3] - meanV
                                                v0 += d0 * d0; v1 += d1 * d1; v2 += d2 * d2; v3 += d3 * d3
                                                j += 4
                                            }
                                            let variance = ((v0 + v1) + (v2 + v3)).sum() * inv64
                                            let invStd = SIMD4<Float>(repeating: 1.0 / sqrt(variance + LSEENDConstants.retLnEps))
                                            let g4 = UnsafeRawPointer(gPtr.advanced(by: r * hd)).assumingMemoryBound(to: SIMD4<Float>.self)
                                            let e4 = UnsafeRawPointer(ePtr.advanced(by: r * hd)).assumingMemoryBound(to: SIMD4<Float>.self)
                                            let o4 = UnsafeMutableRawPointer(outBase.advanced(by: (t0 + r) * outRowStride + headOffset))
                                                .assumingMemoryBound(to: SIMD4<Float>.self)
                                            for k in 0..<16 {
                                                let siluG = g4[k] / (one4 + e4[k])
                                                o4[k] = ((y4[k] - meanV) * invStd) * siluG
                                            }
                                        }
                                        t0 += c
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
        scaleState.pointee = curScale
    }

    /// Runs Encoder Macaron FFN (`0.5 * Linear2(SiLU(Linear1(LN(x)))) + x`) with L2 tiling.
    private func runEncoderFFN(
        rows: Int,
        lnW: [Float], lnB: [Float],
        w1: [Float], b1: [Float],
        w2: [Float], b2: [Float]
    ) {
        let d = LSEENDConstants.hiddenDim
        let ffnDim = LSEENDConstants.encFFNDim
        encX.withUnsafeMutableBufferPointer { xBuf in
            encLN.withUnsafeMutableBufferPointer { lnBuf in
                encSub.withUnsafeMutableBufferPointer { subBuf in
                    lnW.withUnsafeBufferPointer { lw in
                        lnB.withUnsafeBufferPointer { lb in
                            Self.layerNorm256(
                                src: xBuf.baseAddress!, preBias: nil,
                                gamma: lw.baseAddress!, beta: lb.baseAddress!,
                                dst: lnBuf.baseAddress!, rows: rows
                            )
                        }
                    }
                    w1.withUnsafeBufferPointer { w1Buf in
                        b1.withUnsafeBufferPointer { b1Buf in
                            w2.withUnsafeBufferPointer { w2Buf in
                                b2.withUnsafeBufferPointer { b2Buf in
                                    let tileM = Self.ffnTileM
                                    var r0 = 0
                                    while r0 < rows {
                                        let m = min(tileM, rows - r0)
                                        let scratch = workerScratches
                                        scratch.pointee.ffnHidden.withUnsafeMutableBufferPointer { hBuf in
                                            scratch.pointee.ffnExpTmp.withUnsafeMutableBufferPointer { eBuf in
                                                Self.gemmNT(
                                                    m: m, n: ffnDim, k: d,
                                                    a: lnBuf.baseAddress!.advanced(by: r0 * d), lda: d,
                                                    b: w1Buf.baseAddress!, ldb: d,
                                                    c: hBuf.baseAddress!, ldc: ffnDim
                                                )
                                                Self.biasSiLUInPlace(
                                                    data: hBuf.baseAddress!, expTmp: eBuf.baseAddress!,
                                                    bias: b1Buf.baseAddress!, rows: m, dim: ffnDim
                                                )
                                                Self.gemmNT(
                                                    m: m, n: d, k: ffnDim,
                                                    a: hBuf.baseAddress!, lda: ffnDim,
                                                    b: w2Buf.baseAddress!, ldb: ffnDim,
                                                    c: subBuf.baseAddress!.advanced(by: r0 * d), ldc: d
                                                )
                                            }
                                        }
                                        r0 += m
                                    }
                                    Self.addScaledBiasResidual256(
                                        res: xBuf.baseAddress!, sub: subBuf.baseAddress!,
                                        bias: b2Buf.baseAddress!, scale: 0.5, rows: rows
                                    )
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    /// Runs Decoder FFN (`PostLN(x + Linear2(ReLU(Linear1(x))))`) evenly partitioned across `workerCount` P-cores
    /// with L2-resident `tileM = 192` sub-tiles per worker (eliminating wave imbalance and DRAM round-trips).
    private func runDecoderFFN(
        rows: Int,
        w1: [Float], b1: [Float],
        w2: [Float], b2: [Float],
        normW: [Float], normB: [Float]
    ) {
        let d = LSEENDConstants.hiddenDim
        let ffnDim = LSEENDConstants.decFFNDim
        let tileM = Self.ffnTileM
        let useWorkers = (rows >= 128 && workerCount > 1) ? min(workerCount, rows) : 1

        decX.withUnsafeMutableBufferPointer { xBuf in
            decSub.withUnsafeMutableBufferPointer { subBuf in
                w1.withUnsafeBufferPointer { w1Buf in
                    b1.withUnsafeBufferPointer { b1Buf in
                        w2.withUnsafeBufferPointer { w2Buf in
                            b2.withUnsafeBufferPointer { b2Buf in
                                normW.withUnsafeBufferPointer { nwBuf in
                                    normB.withUnsafeBufferPointer { nbBuf in
                                        let xPtr = xBuf.baseAddress!
                                        let subPtr = subBuf.baseAddress!
                                        let w1Ptr = w1Buf.baseAddress!
                                        let b1Ptr = b1Buf.baseAddress!
                                        let w2Ptr = w2Buf.baseAddress!
                                        let b2Ptr = b2Buf.baseAddress!
                                        let nwPtr = nwBuf.baseAddress!
                                        let nbPtr = nbBuf.baseAddress!
                                        let b1V = UnsafeRawPointer(b1Ptr).assumingMemoryBound(to: SIMD4<Float>.self)

                                        @inline(__always)
                                        func processRange(_ rLo: Int, _ rHi: Int, workerIdx: Int) {
                                            let sc = self.workerScratches.advanced(by: workerIdx)
                                            sc.pointee.ffnHidden.withUnsafeMutableBufferPointer { hBuf in
                                                let hPtr = hBuf.baseAddress!
                                                let vecN = ffnDim / 4
                                                let zero4 = SIMD4<Float>.zero
                                                var r0 = rLo
                                                while r0 < rHi {
                                                    let m = min(tileM, rHi - r0)
                                                    Self.gemmNT(
                                                        m: m, n: ffnDim, k: d,
                                                        a: xPtr.advanced(by: r0 * d), lda: d,
                                                        b: w1Ptr, ldb: d,
                                                        c: hPtr, ldc: ffnDim
                                                    )
                                                    for r in 0..<m {
                                                        let h4 = UnsafeMutableRawPointer(hPtr.advanced(by: r * ffnDim))
                                                            .assumingMemoryBound(to: SIMD4<Float>.self)
                                                        for j in 0..<vecN {
                                                            h4[j] = simd_max(h4[j] + b1V[j], zero4)
                                                        }
                                                    }
                                                    Self.gemmNT(
                                                        m: m, n: d, k: ffnDim,
                                                        a: hPtr, lda: ffnDim,
                                                        b: w2Ptr, ldb: ffnDim,
                                                        c: subPtr.advanced(by: r0 * d), ldc: d
                                                    )
                                                    Self.fusedResidualBiasPostLN256(
                                                        res: xPtr.advanced(by: r0 * d),
                                                        sub: subPtr.advanced(by: r0 * d),
                                                        subBias: b2Ptr,
                                                        gamma: nwPtr, beta: nbPtr,
                                                        rows: m
                                                    )
                                                    r0 += m
                                                }
                                            }
                                        }

                                        if useWorkers == 1 {
                                            processRange(0, rows, workerIdx: 0)
                                        } else {
                                            DispatchQueue.concurrentPerform(iterations: useWorkers) { wIdx in
                                                Self.withSingleThreadedBLAS {
                                                    let rLo = (rows * wIdx) / useWorkers
                                                    let rHi = (rows * (wIdx + 1)) / useWorkers
                                                    if rLo < rHi { processRange(rLo, rHi, workerIdx: wIdx) }
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    private func runSingleChunk(
        featuresPtr: UnsafePointer<Float>,
        steps T: Int,
        decodeFlags: ArraySlice<Bool>,
        logitsOut: UnsafeMutablePointer<Float>
    ) {
        let d = LSEENDConstants.hiddenDim
        let hd = LSEENDConstants.headDim

        // 1. Input Projection: Linear(345 -> 256) + LayerNorm(eps=1e-5)
        weights.encInWeight.withUnsafeBufferPointer { wBuf in
            weights.encInBias.withUnsafeBufferPointer { bBuf in
                weights.encInLnW.withUnsafeBufferPointer { lnW in
                    weights.encInLnB.withUnsafeBufferPointer { lnB in
                        encSub.withUnsafeMutableBufferPointer { tmpBuf in
                            encX.withUnsafeMutableBufferPointer { xBuf in
                                Self.gemmNT(
                                    m: T, n: d, k: LSEENDConstants.inputDim,
                                    a: featuresPtr, lda: LSEENDConstants.inputDim,
                                    b: wBuf.baseAddress!, ldb: LSEENDConstants.inputDim,
                                    c: tmpBuf.baseAddress!, ldc: d
                                )
                                Self.layerNorm256(
                                    src: tmpBuf.baseAddress!, preBias: bBuf.baseAddress!,
                                    gamma: lnW.baseAddress!, beta: lnB.baseAddress!,
                                    dst: xBuf.baseAddress!, rows: T
                                )
                            }
                        }
                    }
                }
            }
        }

        // 2. 4 x Conformer-Retention Encoder Layers
        for l in 0..<LSEENDConstants.encLayers {
            let layer = weights.encLayers[l]

            // 2a. Macaron FFN1 (0.5 * out)
            runEncoderFFN(
                rows: T,
                lnW: layer.ffn1LnW, lnB: layer.ffn1LnB,
                w1: layer.ffn1W1, b1: layer.ffn1B1,
                w2: layer.ffn1W2, b2: layer.ffn1B2
            )

            // 2b. Multi-Head Linear Retention (gamma = 1.0)
            encX.withUnsafeMutableBufferPointer { xBuf in
                encLN.withUnsafeMutableBufferPointer { lnBuf in
                    encQKVG.withUnsafeMutableBufferPointer { qkvgBuf in
                        encSub.withUnsafeMutableBufferPointer { subBuf in
                            layer.retLnW.withUnsafeBufferPointer { lw in
                                layer.retLnB.withUnsafeBufferPointer { lb in
                                    Self.layerNorm256(
                                        src: xBuf.baseAddress!, preBias: nil,
                                        gamma: lw.baseAddress!, beta: lb.baseAddress!,
                                        dst: lnBuf.baseAddress!, rows: T
                                    )
                                }
                            }
                            layer.retQKVGWeight.withUnsafeBufferPointer { qw in
                                Self.gemmNT(
                                    m: T, n: 4 * d, k: d,
                                    a: lnBuf.baseAddress!, lda: d,
                                    b: qw.baseAddress!, ldb: d,
                                    c: qkvgBuf.baseAddress!, ldc: 4 * d
                                )
                            }
                            layer.retQKVGBias.withUnsafeBufferPointer { qb in
                                stEncRetKV.withUnsafeMutableBufferPointer { kvBuf in
                                    stEncRetScale.withUnsafeMutableBufferPointer { scBuf in
                                        let layerKVOff = l * LSEENDConstants.numHeads * hd * hd
                                        let layerScOff = l * LSEENDConstants.numHeads
                                        let qkvgPtr = qkvgBuf.baseAddress!
                                        let qbPtr = qb.baseAddress!
                                        let subPtr = subBuf.baseAddress!
                                        let kvBase = kvBuf.baseAddress!.advanced(by: layerKVOff)
                                        let scBase = scBuf.baseAddress!.advanced(by: layerScOff)
                                        if T >= 32 && workerCount >= 2 {
                                            let wCnt = min(workerCount, LSEENDConstants.numHeads)
                                            DispatchQueue.concurrentPerform(iterations: wCnt) { wIdx in
                                                Self.withSingleThreadedBLAS {
                                                    var h = wIdx
                                                    while h < LSEENDConstants.numHeads {
                                                        Self.runRetentionStream(
                                                            qkvgBase: qkvgPtr, qkvgBias: qbPtr, qkvgRowStride: 4 * d,
                                                            outBase: subPtr, outRowStride: d, headOffset: h * hd,
                                                            steps: T,
                                                            kvState: kvBase.advanced(by: h * hd * hd),
                                                            scaleState: scBase.advanced(by: h),
                                                            scratch: self.workerScratches.advanced(by: wIdx)
                                                        )
                                                        h += wCnt
                                                    }
                                                }
                                            }
                                        } else {
                                            for h in 0..<LSEENDConstants.numHeads {
                                                Self.runRetentionStream(
                                                    qkvgBase: qkvgPtr, qkvgBias: qbPtr, qkvgRowStride: 4 * d,
                                                    outBase: subPtr, outRowStride: d, headOffset: h * hd,
                                                    steps: T,
                                                    kvState: kvBase.advanced(by: h * hd * hd),
                                                    scaleState: scBase.advanced(by: h),
                                                    scratch: self.workerScratches
                                                )
                                            }
                                        }
                                    }
                                }
                            }
                            layer.retOutW.withUnsafeBufferPointer { ow in
                                layer.retOutB.withUnsafeBufferPointer { ob in
                                    Self.gemmNT(
                                        m: T, n: d, k: d,
                                        a: subBuf.baseAddress!, lda: d,
                                        b: ow.baseAddress!, ldb: d,
                                        c: lnBuf.baseAddress!, ldc: d
                                    )
                                    Self.addScaledBiasResidual256(
                                        res: xBuf.baseAddress!, sub: lnBuf.baseAddress!,
                                        bias: ob.baseAddress!, scale: 1.0, rows: T
                                    )
                                }
                            }
                        }
                    }
                }
            }

            // 2c. Causal Convolution Module: LN -> PWConv1(256->512) -> GLU -> DWConv1d(k=16) -> SiLU -> PWConv2 -> Residual
            encX.withUnsafeMutableBufferPointer { xBuf in
                encLN.withUnsafeMutableBufferPointer { lnBuf in
                    encConvPW1.withUnsafeMutableBufferPointer { pw1Buf in
                        encConvDWIn.withUnsafeMutableBufferPointer { dwInBuf in
                            encConvAct.withUnsafeMutableBufferPointer { actBuf in
                                encSub.withUnsafeMutableBufferPointer { subBuf in
                                    layer.convLnW.withUnsafeBufferPointer { lw in
                                        layer.convLnB.withUnsafeBufferPointer { lb in
                                            Self.layerNorm256(
                                                src: xBuf.baseAddress!, preBias: nil,
                                                gamma: lw.baseAddress!, beta: lb.baseAddress!,
                                                dst: lnBuf.baseAddress!, rows: T
                                            )
                                        }
                                    }
                                    layer.convPW1W.withUnsafeBufferPointer { pw1W in
                                        Self.gemmNT(
                                            m: T, n: 2 * d, k: d,
                                            a: lnBuf.baseAddress!, lda: d,
                                            b: pw1W.baseAddress!, ldb: d,
                                            c: pw1Buf.baseAddress!, ldc: 2 * d
                                        )
                                    }
                                    // Copy 15-frame cache into dwIn[0..<15], compute GLU into dwIn[15..<15+T], update cache.
                                    let cacheOffset = l * LSEENDConstants.convCacheLen * d
                                    let cacheFloats = LSEENDConstants.convCacheLen * d
                                    stEncConvCache.withUnsafeMutableBufferPointer { cacheBuf in
                                        let cachePtr = cacheBuf.baseAddress!.advanced(by: cacheOffset)
                                        let dwInPtr = dwInBuf.baseAddress!
                                        memcpy(dwInPtr, cachePtr, cacheFloats * MemoryLayout<Float>.size)

                                        layer.convPW1B.withUnsafeBufferPointer { pbBuf in
                                            let pb = pbBuf.baseAddress!
                                            let ba4 = UnsafeRawPointer(pb).assumingMemoryBound(to: SIMD4<Float>.self)
                                            let bb4 = UnsafeRawPointer(pb.advanced(by: d)).assumingMemoryBound(to: SIMD4<Float>.self)
                                            // Store -b into actBuf[0..<T*256], run vvexpf, then a / (1 + exp(-b)) into dwIn[15+t].
                                            let expPtr = actBuf.baseAddress!
                                            let pw1Ptr = pw1Buf.baseAddress!
                                            for t in 0..<T {
                                                let srcB4 = UnsafeRawPointer(pw1Ptr.advanced(by: t * 2 * d + d))
                                                    .assumingMemoryBound(to: SIMD4<Float>.self)
                                                let e4 = UnsafeMutableRawPointer(expPtr.advanced(by: t * d))
                                                    .assumingMemoryBound(to: SIMD4<Float>.self)
                                                for j in 0..<64 {
                                                    e4[j] = -(srcB4[j] + bb4[j])
                                                }
                                            }
                                            var n32 = Int32(T * d)
                                            vvexpf(expPtr, expPtr, &n32)
                                            let one4 = SIMD4<Float>(repeating: 1.0)
                                            for t in 0..<T {
                                                let srcA4 = UnsafeRawPointer(pw1Ptr.advanced(by: t * 2 * d))
                                                    .assumingMemoryBound(to: SIMD4<Float>.self)
                                                let e4 = UnsafeRawPointer(expPtr.advanced(by: t * d))
                                                    .assumingMemoryBound(to: SIMD4<Float>.self)
                                                let dst4 = UnsafeMutableRawPointer(dwInPtr.advanced(by: (LSEENDConstants.convCacheLen + t) * d))
                                                    .assumingMemoryBound(to: SIMD4<Float>.self)
                                                for j in 0..<64 {
                                                    dst4[j] = (srcA4[j] + ba4[j]) / (one4 + e4[j])
                                                }
                                            }
                                        }
                                        // Slide cache to last 15 frames.
                                        memcpy(cachePtr, dwInPtr.advanced(by: T * d), cacheFloats * MemoryLayout<Float>.size)

                                        // Depthwise conv1d (k = 16, groups = 256) + SiLU.
                                        layer.convDWW.withUnsafeBufferPointer { dwW in
                                            layer.convDWB.withUnsafeBufferPointer { dwB in
                                                let dwWPtr = dwW.baseAddress!
                                                let dwB4 = UnsafeRawPointer(dwB.baseAddress!).assumingMemoryBound(to: SIMD4<Float>.self)
                                                let actPtr = actBuf.baseAddress!
                                                let negPtr = subBuf.baseAddress! // temporary for -y
                                                for t in 0..<T {
                                                    let o4 = UnsafeMutableRawPointer(actPtr.advanced(by: t * d))
                                                        .assumingMemoryBound(to: SIMD4<Float>.self)
                                                    let n4 = UnsafeMutableRawPointer(negPtr.advanced(by: t * d))
                                                        .assumingMemoryBound(to: SIMD4<Float>.self)
                                                    for j in 0..<64 { o4[j] = dwB4[j] }
                                                    for tap in 0..<LSEENDConstants.convKernel {
                                                        let x4 = UnsafeRawPointer(dwInPtr.advanced(by: (t + tap) * d))
                                                            .assumingMemoryBound(to: SIMD4<Float>.self)
                                                        let w4 = UnsafeRawPointer(dwWPtr.advanced(by: tap * d))
                                                            .assumingMemoryBound(to: SIMD4<Float>.self)
                                                        for j in 0..<64 {
                                                            o4[j] += x4[j] * w4[j]
                                                        }
                                                    }
                                                    for j in 0..<64 { n4[j] = -o4[j] }
                                                }
                                                var n32 = Int32(T * d)
                                                vvexpf(negPtr, negPtr, &n32)
                                                let total4 = (T * d) / 4
                                                let o4 = UnsafeMutableRawPointer(actPtr).assumingMemoryBound(to: SIMD4<Float>.self)
                                                let e4 = UnsafeRawPointer(negPtr).assumingMemoryBound(to: SIMD4<Float>.self)
                                                let one4 = SIMD4<Float>(repeating: 1.0)
                                                for j in 0..<total4 {
                                                    o4[j] = o4[j] / (one4 + e4[j])
                                                }
                                            }
                                        }
                                    }

                                    // PWConv2 + Residual
                                    layer.convPW2W.withUnsafeBufferPointer { pw2W in
                                        layer.convPW2B.withUnsafeBufferPointer { pw2B in
                                            Self.gemmNT(
                                                m: T, n: d, k: d,
                                                a: actBuf.baseAddress!, lda: d,
                                                b: pw2W.baseAddress!, ldb: d,
                                                c: subBuf.baseAddress!, ldc: d
                                            )
                                            Self.addScaledBiasResidual256(
                                                res: xBuf.baseAddress!, sub: subBuf.baseAddress!,
                                                bias: pw2B.baseAddress!, scale: 1.0, rows: T
                                            )
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }

            // 2d. Macaron FFN2 (0.5 * out)
            runEncoderFFN(
                rows: T,
                lnW: layer.ffn2LnW, lnB: layer.ffn2LnB,
                w1: layer.ffn2W1, b1: layer.ffn2B1,
                w2: layer.ffn2W2, b2: layer.ffn2B2
            )

            // 2e. Final LayerNorm
            encX.withUnsafeMutableBufferPointer { xBuf in
                layer.finalLnW.withUnsafeBufferPointer { lw in
                    layer.finalLnB.withUnsafeBufferPointer { lb in
                        Self.layerNorm256(
                            src: xBuf.baseAddress!, preBias: nil,
                            gamma: lw.baseAddress!, beta: lb.baseAddress!,
                            dst: xBuf.baseAddress!, rows: T
                        )
                    }
                }
            }
        }

        // 3. Top Context Buffer FIFO Update (ALWAYS updated even during warmup!)
        let topBufFloats = LSEENDConstants.topWindow * d
        topHist.withUnsafeMutableBufferPointer { thBuf in
            stTopBuffer.withUnsafeMutableBufferPointer { tbBuf in
                encX.withUnsafeBufferPointer { xBuf in
                    let thPtr = thBuf.baseAddress!
                    memcpy(thPtr, tbBuf.baseAddress!, topBufFloats * MemoryLayout<Float>.size)
                    memcpy(thPtr.advanced(by: topBufFloats), xBuf.baseAddress!, T * d * MemoryLayout<Float>.size)
                    memcpy(tbBuf.baseAddress!, thPtr.advanced(by: T * d), topBufFloats * MemoryLayout<Float>.size)
                }
            }
        }

        // Determine decoded steps (warmup skip when decode == false!).
        var decIndices: [Int] = []
        decIndices.reserveCapacity(T)
        var flagIdx = decodeFlags.startIndex
        for t in 0..<T {
            if decodeFlags[flagIdx] {
                decIndices.append(t)
            }
            flagIdx = decodeFlags.index(after: flagIdx)
        }
        let Td = decIndices.count
        guard Td > 0 else {
            memset(logitsOut, 0, T * LSEENDConstants.numSlots * MemoryLayout<Float>.size)
            return
        }

        // 4. Top 19-Tap Valid CNN + L2-Norm (floor = 1e-4) -> x_19[Td, 256]
        let flatDim = LSEENDConstants.topFlatDim // 4864
        topHist.withUnsafeBufferPointer { thBuf in
            topIm2Col.withUnsafeMutableBufferPointer { imBuf in
                weights.topCnnWFlat.withUnsafeBufferPointer { cwBuf in
                    weights.topCnnB.withUnsafeBufferPointer { cbBuf in
                        x19.withUnsafeMutableBufferPointer { x19Buf in
                            let thPtr = thBuf.baseAddress!
                            let x19Ptr = x19Buf.baseAddress!
                            if Td == 1 {
                                // Zero-copy single-step view directly inside topHist!
                                let winPtr = thPtr.advanced(by: (decIndices[0] + 1) * d)
                                Self.gemmNT(
                                    m: 1, n: d, k: flatDim,
                                    a: winPtr, lda: flatDim,
                                    b: cwBuf.baseAddress!, ldb: flatDim,
                                    c: x19Ptr, ldc: d
                                )
                            } else {
                                let imPtr = imBuf.baseAddress!
                                let rowBytes = flatDim * MemoryLayout<Float>.size
                                for i in 0..<Td {
                                    let t = decIndices[i]
                                    memcpy(imPtr.advanced(by: i * flatDim), thPtr.advanced(by: (t + 1) * d), rowBytes)
                                }
                                parallelGemmNT(
                                    m: Td, n: d, k: flatDim,
                                    a: imPtr, lda: flatDim,
                                    b: cwBuf.baseAddress!, ldb: flatDim,
                                    c: x19Ptr, ldc: d,
                                    minRowsForParallel: 32
                                )
                            }
                            let cb4 = UnsafeRawPointer(cbBuf.baseAddress!).assumingMemoryBound(to: SIMD4<Float>.self)
                            for i in 0..<Td {
                                let r4 = UnsafeMutableRawPointer(x19Ptr.advanced(by: i * d)).assumingMemoryBound(to: SIMD4<Float>.self)
                                var sq0 = SIMD4<Float>.zero; var sq1 = SIMD4<Float>.zero
                                var sq2 = SIMD4<Float>.zero; var sq3 = SIMD4<Float>.zero
                                var j = 0
                                while j < 64 {
                                    let v0 = r4[j] + cb4[j]; let v1 = r4[j + 1] + cb4[j + 1]
                                    let v2 = r4[j + 2] + cb4[j + 2]; let v3 = r4[j + 3] + cb4[j + 3]
                                    r4[j] = v0; r4[j + 1] = v1; r4[j + 2] = v2; r4[j + 3] = v3
                                    sq0 += v0 * v0; sq1 += v1 * v1; sq2 += v2 * v2; sq3 += v3 * v3
                                    j += 4
                                }
                                let norm = max(sqrt(((sq0 + sq1) + (sq2 + sq3)).sum()), LSEENDConstants.l2Floor)
                                let inv = SIMD4<Float>(repeating: 1.0 / norm)
                                for k in 0..<64 { r4[k] *= inv }
                            }
                        }
                    }
                }
            }
        }

        // 5. Factorized Slot Convert (24x FLOP reduction): base = x_19 @ W_left^T, decX[t, s] = base[t] + decSlotBias[s]
        let slots = LSEENDConstants.numSlots
        let decRows = Td * slots
        x19.withUnsafeBufferPointer { x19Buf in
            weights.decConvertWLeft.withUnsafeBufferPointer { wlBuf in
                weights.decSlotBias.withUnsafeBufferPointer { sbBuf in
                    decBase.withUnsafeMutableBufferPointer { baseBuf in
                        decX.withUnsafeMutableBufferPointer { dxBuf in
                            Self.gemmNT(
                                m: Td, n: d, k: d,
                                a: x19Buf.baseAddress!, lda: d,
                                b: wlBuf.baseAddress!, ldb: d,
                                c: baseBuf.baseAddress!, ldc: d
                            )
                            let basePtr = baseBuf.baseAddress!
                            let sbPtr = sbBuf.baseAddress!
                            let dxPtr = dxBuf.baseAddress!
                            for t in 0..<Td {
                                let b4 = UnsafeRawPointer(basePtr.advanced(by: t * d)).assumingMemoryBound(to: SIMD4<Float>.self)
                                for s in 0..<slots {
                                    let sb4 = UnsafeRawPointer(sbPtr.advanced(by: s * d)).assumingMemoryBound(to: SIMD4<Float>.self)
                                    let dst4 = UnsafeMutableRawPointer(dxPtr.advanced(by: (t * slots + s) * d))
                                        .assumingMemoryBound(to: SIMD4<Float>.self)
                                    for j in 0..<64 {
                                        dst4[j] = b4[j] + sb4[j]
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }

        // 6. 2 x Attractor Decoder Layers (Post-LN)
        for l in 0..<LSEENDConstants.decLayers {
            let layer = weights.decLayers[l]

            // 6a. Temporal Retention (12 slots x 4 heads = 48 independent streams) -> Wo -> Post-LN norm11
            decX.withUnsafeMutableBufferPointer { xBuf in
                decQKVG.withUnsafeMutableBufferPointer { qkvgBuf in
                    decSub.withUnsafeMutableBufferPointer { subBuf in
                        let xPtr = xBuf.baseAddress!
                        let qkvgPtr = qkvgBuf.baseAddress!
                        let subPtr = subBuf.baseAddress!
                        layer.retQKVGWeight.withUnsafeBufferPointer { qw in
                            parallelGemmNT(
                                m: decRows, n: 4 * d, k: d,
                                a: xPtr, lda: d,
                                b: qw.baseAddress!, ldb: d,
                                c: qkvgPtr, ldc: 4 * d
                            )
                        }
                        layer.retQKVGBias.withUnsafeBufferPointer { qb in
                            stDecRetKV.withUnsafeMutableBufferPointer { kvBuf in
                                stDecRetScale.withUnsafeMutableBufferPointer { scBuf in
                                    let totalStreams = slots * LSEENDConstants.numHeads // 48
                                    let layerKVBase = kvBuf.baseAddress!.advanced(by: l * totalStreams * hd * hd)
                                    let layerScBase = scBuf.baseAddress!.advanced(by: l * totalStreams)
                                    let qbPtr = qb.baseAddress!
                                    let qkvgStride = slots * 4 * d
                                    let outStride = slots * d

                                    if Td >= 4 && workerCount > 1 {
                                        let wCnt = min(workerCount, totalStreams)
                                        DispatchQueue.concurrentPerform(iterations: wCnt) { wIdx in
                                            Self.withSingleThreadedBLAS {
                                                var st = wIdx
                                                while st < totalStreams {
                                                    let s = st / LSEENDConstants.numHeads
                                                    let h = st % LSEENDConstants.numHeads
                                                    Self.runRetentionStream(
                                                        qkvgBase: qkvgPtr.advanced(by: s * 4 * d),
                                                        qkvgBias: qbPtr,
                                                        qkvgRowStride: qkvgStride,
                                                        outBase: subPtr.advanced(by: s * d),
                                                        outRowStride: outStride,
                                                        headOffset: h * hd,
                                                        steps: Td,
                                                        kvState: layerKVBase.advanced(by: st * hd * hd),
                                                        scaleState: layerScBase.advanced(by: st),
                                                        scratch: self.workerScratches.advanced(by: wIdx)
                                                    )
                                                    st += wCnt
                                                }
                                            }
                                        }
                                    } else {
                                        for st in 0..<totalStreams {
                                            let s = st / LSEENDConstants.numHeads
                                            let h = st % LSEENDConstants.numHeads
                                            Self.runRetentionStream(
                                                qkvgBase: qkvgPtr.advanced(by: s * 4 * d),
                                                qkvgBias: qbPtr,
                                                qkvgRowStride: qkvgStride,
                                                outBase: subPtr.advanced(by: s * d),
                                                outRowStride: outStride,
                                                headOffset: h * hd,
                                                steps: Td,
                                                kvState: layerKVBase.advanced(by: st * hd * hd),
                                                scaleState: layerScBase.advanced(by: st),
                                                scratch: self.workerScratches
                                            )
                                        }
                                    }
                                }
                            }
                        }

                        // Wo projection -> Fused Residual + bias + Post-LN norm11 (parallel across P-cores)
                        layer.retOutW.withUnsafeBufferPointer { ow in
                            layer.retOutB.withUnsafeBufferPointer { ob in
                                layer.norm11W.withUnsafeBufferPointer { nw in
                                    layer.norm11B.withUnsafeBufferPointer { nb in
                                        parallelProjAndPostLN256(
                                            rows: decRows,
                                            src: subPtr,
                                            weight: ow.baseAddress!,
                                            bias: ob.baseAddress!,
                                            gamma: nw.baseAddress!,
                                            beta: nb.baseAddress!,
                                            tmp: qkvgPtr,
                                            res: xPtr
                                        )
                                    }
                                }
                            }
                        }

                        // 6b. Cross-Speaker Self-Attention across 12 slots (4 heads, K already scaled by 0.125)
                        layer.attn2QKVWeight.withUnsafeBufferPointer { a2W in
                            parallelGemmNT(
                                m: decRows, n: 3 * d, k: d,
                                a: xPtr, lda: d,
                                b: a2W.baseAddress!, ldb: d,
                                c: qkvgPtr, ldc: 3 * d
                            )
                        }
                        layer.attn2QKVBias.withUnsafeBufferPointer { a2B in
                            let bPtr = a2B.baseAddress!
                            let useWorkers = (Td >= 16 && workerCount > 1) ? min(workerCount, Td) : 1
                            @inline(__always)
                            func runAttn2Range(_ tStart: Int, _ tEnd: Int, workerIdx: Int) {
                                let sc = self.workerScratches.advanced(by: workerIdx)
                                sc.pointee.attnQ.withUnsafeMutableBufferPointer { aqBuf in
                                    sc.pointee.attnK.withUnsafeMutableBufferPointer { akBuf in
                                        sc.pointee.attnV.withUnsafeMutableBufferPointer { avBuf in
                                            sc.pointee.attnS.withUnsafeMutableBufferPointer { asBuf in
                                                sc.pointee.attnO.withUnsafeMutableBufferPointer { aoBuf in
                                                    let aq = aqBuf.baseAddress!
                                                    let ak = akBuf.baseAddress!
                                                    let av = avBuf.baseAddress!
                                                    let aS = asBuf.baseAddress!
                                                    let aO = aoBuf.baseAddress!
                                                    for t in tStart..<tEnd {
                                                        let stepQKV = qkvgPtr.advanced(by: t * slots * 3 * d)
                                                        let stepOut = subPtr.advanced(by: t * slots * d)
                                                        for h in 0..<LSEENDConstants.numHeads {
                                                            let hOff = h * hd
                                                            let qb4 = UnsafeRawPointer(bPtr.advanced(by: hOff)).assumingMemoryBound(to: SIMD4<Float>.self)
                                                            let kb4 = UnsafeRawPointer(bPtr.advanced(by: d + hOff)).assumingMemoryBound(to: SIMD4<Float>.self)
                                                            let vb4 = UnsafeRawPointer(bPtr.advanced(by: 2 * d + hOff)).assumingMemoryBound(to: SIMD4<Float>.self)
                                                            for s in 0..<slots {
                                                                let row = stepQKV.advanced(by: s * 3 * d)
                                                                let rq4 = UnsafeRawPointer(row.advanced(by: hOff)).assumingMemoryBound(to: SIMD4<Float>.self)
                                                                let rk4 = UnsafeRawPointer(row.advanced(by: d + hOff)).assumingMemoryBound(to: SIMD4<Float>.self)
                                                                let rv4 = UnsafeRawPointer(row.advanced(by: 2 * d + hOff)).assumingMemoryBound(to: SIMD4<Float>.self)
                                                                let dq4 = UnsafeMutableRawPointer(aq.advanced(by: s * hd)).assumingMemoryBound(to: SIMD4<Float>.self)
                                                                let dk4 = UnsafeMutableRawPointer(ak.advanced(by: s * hd)).assumingMemoryBound(to: SIMD4<Float>.self)
                                                                let dv4 = UnsafeMutableRawPointer(av.advanced(by: s * hd)).assumingMemoryBound(to: SIMD4<Float>.self)
                                                                for j in 0..<16 {
                                                                    dq4[j] = rq4[j] + qb4[j]
                                                                    dk4[j] = rk4[j] + kb4[j]
                                                                    dv4[j] = rv4[j] + vb4[j]
                                                                }
                                                            }
                                                            // [12, 64] @ [12, 64]^T -> [12, 12]
                                                            cblas_sgemm(
                                                                CblasRowMajor, CblasNoTrans, CblasTrans,
                                                                Int32(slots), Int32(slots), Int32(hd),
                                                                1.0, aq, Int32(hd), ak, Int32(hd),
                                                                0.0, aS, Int32(slots)
                                                            )
                                                            // Row-wise softmax over 12 slots
                                                            for i in 0..<slots {
                                                                let rowPtr = aS.advanced(by: i * slots)
                                                                var maxV = rowPtr[0]
                                                                for j in 1..<slots { if rowPtr[j] > maxV { maxV = rowPtr[j] } }
                                                                var sumExp: Float = 0
                                                                for j in 0..<slots {
                                                                    let e = expf(rowPtr[j] - maxV)
                                                                    rowPtr[j] = e
                                                                    sumExp += e
                                                                }
                                                                let invSum = 1.0 / sumExp
                                                                for j in 0..<slots { rowPtr[j] *= invSum }
                                                            }
                                                            // [12, 12] @ [12, 64] -> [12, 64]
                                                            cblas_sgemm(
                                                                CblasRowMajor, CblasNoTrans, CblasNoTrans,
                                                                Int32(slots), Int32(hd), Int32(slots),
                                                                1.0, aS, Int32(slots), av, Int32(hd),
                                                                0.0, aO, Int32(hd)
                                                            )
                                                            for s in 0..<slots {
                                                                memcpy(
                                                                    stepOut.advanced(by: s * d + hOff),
                                                                    aO.advanced(by: s * hd),
                                                                    hd * MemoryLayout<Float>.size
                                                                )
                                                            }
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                            if useWorkers == 1 {
                                runAttn2Range(0, Td, workerIdx: 0)
                            } else {
                                let perW = (Td + useWorkers - 1) / useWorkers
                                DispatchQueue.concurrentPerform(iterations: useWorkers) { wIdx in
                                    Self.withSingleThreadedBLAS {
                                        let lo = wIdx * perW
                                        let hi = min(Td, lo + perW)
                                        if lo < hi { runAttn2Range(lo, hi, workerIdx: wIdx) }
                                    }
                                }
                            }
                        }

                        // attn2 Wo -> Fused Residual + bias + Post-LN norm21 (parallel across P-cores)
                        layer.attn2OutW.withUnsafeBufferPointer { ow in
                            layer.attn2OutB.withUnsafeBufferPointer { ob in
                                layer.norm21W.withUnsafeBufferPointer { nw in
                                    layer.norm21B.withUnsafeBufferPointer { nb in
                                        parallelProjAndPostLN256(
                                            rows: decRows,
                                            src: subPtr,
                                            weight: ow.baseAddress!,
                                            bias: ob.baseAddress!,
                                            gamma: nw.baseAddress!,
                                            beta: nb.baseAddress!,
                                            tmp: qkvgPtr,
                                            res: xPtr
                                        )
                                    }
                                }
                            }
                        }
                    }
                }
            }

            // 6c. Decoder FFN (256 -> 2048 -> ReLU -> 256) + Post-LN norm22 (L2-tiled across P-cores)
            runDecoderFFN(
                rows: decRows,
                w1: layer.ffnW1, b1: layer.ffnB1,
                w2: layer.ffnW2, b2: layer.ffnB2,
                normW: layer.norm22W, normB: layer.norm22B
            )
        }

        // 7. Output Head: attractors = L2Norm(decX, floor = 1e-4), logits = x_19 @ attractors^T
        if Td < T {
            memset(logitsOut, 0, T * slots * MemoryLayout<Float>.size)
        }
        x19.withUnsafeBufferPointer { x19Buf in
            decX.withUnsafeBufferPointer { dxBuf in
                let x19Ptr = x19Buf.baseAddress!
                let dxPtr = dxBuf.baseAddress!
                for i in 0..<Td {
                    let t = decIndices[i]
                    let q4 = UnsafeRawPointer(x19Ptr.advanced(by: i * d)).assumingMemoryBound(to: SIMD4<Float>.self)
                    let outRow = logitsOut.advanced(by: t * slots)
                    for s in 0..<slots {
                        let a4 = UnsafeRawPointer(dxPtr.advanced(by: (i * slots + s) * d)).assumingMemoryBound(to: SIMD4<Float>.self)
                        var sq0 = SIMD4<Float>.zero; var sq1 = SIMD4<Float>.zero
                        var dt0 = SIMD4<Float>.zero; var dt1 = SIMD4<Float>.zero
                        var j = 0
                        while j < 64 {
                            let v0 = a4[j]; let v1 = a4[j + 1]
                            sq0 += v0 * v0; sq1 += v1 * v1
                            dt0 += q4[j] * v0; dt1 += q4[j + 1] * v1
                            j += 2
                        }
                        let norm = max(sqrt((sq0 + sq1).sum()), LSEENDConstants.l2Floor)
                        outRow[s] = (dt0 + dt1).sum() / norm
                    }
                }
            }
        }
    }
}

// MARK: - Offline-Only Metal GPU Runner (Full-FP32 default + Opt-In FP16/FP32State)

/// Offline-only Apple Silicon Metal + MPSMatrixMultiplication runner for LS-EEND.
///
/// Design invariants:
/// - **Default `.fp32` precision**: Full FP32 weights, GEMMs, activations, and states (`maxAbs ~ 1.5e-6`).
/// - **Opt-in `.fp16WithFP32State`**: FP16 GEMM weights/inputs with FP32 GEMM accumulation/outputs,
///   FP32 LayerNorm/residuals, and strictly FP32 retention state (`enc_ret_kv`, `dec_ret_kv`, scales),
///   plus explicit finite-output verification with state rollback.
/// - **Single command buffer per `stepBatch`**: Zero mid-batch CPU-GPU synchronization.
/// - **Strictly offline**: Only used inside `handleAnalyzeFile` Pass-1 `autoreleasepool` so all Metal
///   buffers deallocate before Pass-2 loads `Community1Embedder` and never contend with live MLX ASR.
public final class MetalLSEENDRunner: LSEENDRunner {
    public let maxBatchSize: Int
    public let precision: LSEENDMetalPrecision

    private let device: MTLDevice
    private let commandQueue: MTLCommandQueue

    // Compiled MSL compute pipelines
    private let pAddBiasLN: MTLComputePipelineState
    private let pBiasSiLU: MTLComputePipelineState
    private let pResScaledBias: MTLComputePipelineState
    private let pFusedRetention: MTLComputePipelineState
    private let pConvGLUAppend: MTLComputePipelineState
    private let pConvDW16SiLU: MTLComputePipelineState
    private let pTopBufIm2Col: MTLComputePipelineState
    private let pTopL2Norm: MTLComputePipelineState
    private let pDecConvertAdd: MTLComputePipelineState
    private let pDecAttn2: MTLComputePipelineState
    private let pResBiasPostLN: MTLComputePipelineState
    private let pBiasReLU: MTLComputePipelineState
    private let pBiasReLUToF16: MTLComputePipelineState
    private let pCastF32ToF16: MTLComputePipelineState
    private let pAttractorLogits: MTLComputePipelineState

    private struct EncLayerBuffers {
        let ffn1LnW: MTLBuffer; let ffn1LnB: MTLBuffer
        let ffn1W1: MTLBuffer; let ffn1B1: MTLBuffer
        let ffn1W2: MTLBuffer; let ffn1B2: MTLBuffer
        let retLnW: MTLBuffer; let retLnB: MTLBuffer
        let retQKVGWeight: MTLBuffer; let retQKVGBias: MTLBuffer
        let retOutW: MTLBuffer; let retOutB: MTLBuffer
        let convLnW: MTLBuffer; let convLnB: MTLBuffer
        let convPW1W: MTLBuffer; let convPW1B: MTLBuffer
        let convDWW: MTLBuffer; let convDWB: MTLBuffer
        let convPW2W: MTLBuffer; let convPW2B: MTLBuffer
        let ffn2LnW: MTLBuffer; let ffn2LnB: MTLBuffer
        let ffn2W1: MTLBuffer; let ffn2B1: MTLBuffer
        let ffn2W2: MTLBuffer; let ffn2B2: MTLBuffer
        let finalLnW: MTLBuffer; let finalLnB: MTLBuffer
    }

    private struct DecLayerBuffers {
        let retQKVGWeight: MTLBuffer; let retQKVGBias: MTLBuffer
        let retOutW: MTLBuffer; let retOutB: MTLBuffer
        let norm11W: MTLBuffer; let norm11B: MTLBuffer
        let attn2QKVWeight: MTLBuffer; let attn2QKVBias: MTLBuffer
        let attn2OutW: MTLBuffer; let attn2OutB: MTLBuffer
        let norm21W: MTLBuffer; let norm21B: MTLBuffer
        let ffnW1: MTLBuffer; let ffnB1: MTLBuffer
        let ffnW2: MTLBuffer; let ffnB2: MTLBuffer
        let norm22W: MTLBuffer; let norm22B: MTLBuffer
    }

    // Weight buffers (GEMM weights are FP32 in .fp32 mode, FP16 in .fp16WithFP32State mode; all biases/LN/DW are FP32)
    private let wEncInWeight: MTLBuffer
    private let wEncInBias: MTLBuffer
    private let wEncInLnW: MTLBuffer
    private let wEncInLnB: MTLBuffer
    private let wEncLayers: [EncLayerBuffers]
    private let wTopCnnWFlat: MTLBuffer
    private let wTopCnnB: MTLBuffer
    private let wDecConvertWLeft: MTLBuffer
    private let wDecSlotBias: MTLBuffer
    private let wDecLayers: [DecLayerBuffers]

    // Persistent FP32 state buffers (storageModeShared for instant CPU snapshot/restore)
    private let stEncRetKV: MTLBuffer
    private let stEncRetScale: MTLBuffer
    private let stEncConvCache: MTLBuffer
    private let stTopBuffer: MTLBuffer
    private let stDecRetKV: MTLBuffer
    private let stDecRetScale: MTLBuffer

    // Pre-allocated shared scratch buffers (bounded to maxBatchSize)
    private let bufFeatures: MTLBuffer      // [T, 352] FP32 (or FP16)
    private let bufDecIndices: MTLBuffer    // [T] UInt32
    private let bufLogits: MTLBuffer        // [T, 12] FP32
    private let bufEncX: MTLBuffer          // [T, 256] FP32
    private let bufEncLN: MTLBuffer         // [T, 256] FP32
    private let bufEncSub: MTLBuffer        // [T, 256] FP32
    private let bufEncDWIn: MTLBuffer       // [15 + T, 256] FP32
    private let bufTopHist: MTLBuffer       // [19 + T, 256] FP32
    private let bufX19: MTLBuffer           // [T, 256] FP32
    private let bufDecX: MTLBuffer          // [T * 12, 256] FP32
    private let bufDecSub: MTLBuffer        // [T * 12, 256] FP32
    private let bufBig1: MTLBuffer          // max([T*12, 2048], [T, 4864]) FP32
    private let bufHalfAct: MTLBuffer?      // [T * 12, 2048] FP16 (only allocated in .fp16WithFP32State mode)

    private struct GEMMKey: Hashable {
        let m: Int
        let n: Int
        let k: Int
    }
    private var gemmCache: [GEMMKey: MPSMatrixMultiplication] = [:]

    private static let mslSource: String = """
    #include <metal_stdlib>
    using namespace metal;

    // 1. Optional bias add + LayerNorm(dim=256, eps=1e-5). 64 threads (2 SIMD groups), 4 floats/thread.
    kernel void add_bias_layernorm(
        device const float* src [[buffer(0)]],
        device const float* preBias [[buffer(1)]],
        device const float* gamma [[buffer(2)]],
        device const float* beta [[buffer(3)]],
        device float* dst [[buffer(4)]],
        constant uint& hasBias [[buffer(5)]],
        uint row [[threadgroup_position_in_grid]],
        uint tid [[thread_index_in_threadgroup]]
    ) {
        threadgroup float redSum[2];
        threadgroup float redVar[2];
        uint base = row * 256 + tid * 4;
        float4 v = float4(src[base], src[base + 1], src[base + 2], src[base + 3]);
        if (hasBias != 0u) {
            uint bOff = tid * 4;
            v += float4(preBias[bOff], preBias[bOff + 1], preBias[bOff + 2], preBias[bOff + 3]);
        }
        float s = v.x + v.y + v.z + v.w;
        float sgSum = simd_sum(s);
        if (tid == 0u) redSum[0] = sgSum;
        if (tid == 32u) redSum[1] = sgSum;
        threadgroup_barrier(mem_flags::mem_threadgroup);
        float mean = (redSum[0] + redSum[1]) * (1.0f / 256.0f);
        float4 diff = v - mean;
        float vs = dot(diff, diff);
        float sgVar = simd_sum(vs);
        if (tid == 0u) redVar[0] = sgVar;
        if (tid == 32u) redVar[1] = sgVar;
        threadgroup_barrier(mem_flags::mem_threadgroup);
        float invStd = 1.0f / sqrt((redVar[0] + redVar[1]) * (1.0f / 256.0f) + 1e-5f);
        uint gOff = tid * 4;
        float4 g = float4(gamma[gOff], gamma[gOff + 1], gamma[gOff + 2], gamma[gOff + 3]);
        float4 bt = float4(beta[gOff], beta[gOff + 1], beta[gOff + 2], beta[gOff + 3]);
        float4 out = diff * invStd * g + bt;
        dst[base] = out.x; dst[base + 1] = out.y; dst[base + 2] = out.z; dst[base + 3] = out.w;
    }

    // 2. In-place bias + SiLU
    kernel void bias_silu(
        device float* data [[buffer(0)]],
        device const float* bias [[buffer(1)]],
        constant uint& count [[buffer(2)]],
        constant uint& dim [[buffer(3)]],
        uint gid [[thread_position_in_grid]]
    ) {
        if (gid >= count) return;
        float v = data[gid] + bias[gid % dim];
        data[gid] = v / (1.0f + exp(-v));
    }

    // 3. res += scale * (sub + bias)
    kernel void residual_scaled_bias(
        device float* res [[buffer(0)]],
        device const float* sub [[buffer(1)]],
        device const float* bias [[buffer(2)]],
        constant uint& count [[buffer(3)]],
        constant float& scale [[buffer(4)]],
        uint gid [[thread_position_in_grid]]
    ) {
        if (gid >= count) return;
        res[gid] += scale * (sub[gid] + bias[gid & 255u]);
    }

    // 4. Register-resident FP32 Fused Retention + LN_no_affine(1e-6) + SiLU(G) * out.
    //    1 threadgroup = 1 (slot, head) stream, 256 threads (dv = tid >> 2, c4 = tid & 3, 16 floats/thread in regs).
    kernel void fused_retention_fp32(
        device const float* qkvg [[buffer(0)]],
        device const float* qkvgBias [[buffer(1)]],
        device float* kvState [[buffer(2)]],
        device float* scaleState [[buffer(3)]],
        device float* out [[buffer(4)]],
        constant uint& T [[buffer(5)]],
        constant uint& numSlots [[buffer(6)]],
        uint streamIdx [[threadgroup_position_in_grid]],
        uint tid [[thread_index_in_threadgroup]]
    ) {
        uint slot = streamIdx >> 2;
        uint head = streamIdx & 3u;
        uint headBase = head * 64u;
        uint dv = tid >> 2;
        uint c4 = tid & 3u;
        uint kBase = c4 * 16u;

        // Load persistent FP32 state S[dv, kBase..kBase+15] ONCE into registers!
        device float* stPtr = kvState + streamIdx * 4096u + dv * 64u + kBase;
        float s[16];
        for (uint j = 0u; j < 16u; ++j) {
            s[j] = stPtr[j];
        }
        float curScale = scaleState[streamIdx];

        threadgroup float sharedQ[64];
        threadgroup float sharedK[64];
        threadgroup float sharedV[64];
        threadgroup float sharedG[64];
        threadgroup float sharedY[64];
        threadgroup float sharedRedSum[2];
        threadgroup float sharedRedVar[2];

        uint qkvgStepStride = numSlots * 1024u;
        uint outStepStride = numSlots * 256u;
        uint slotQkvgOff = slot * 1024u;
        uint slotOutOff = slot * 256u;

        for (uint t = 0u; t < T; ++t) {
            uint rowBase = t * qkvgStepStride + slotQkvgOff;
            if (tid < 64u) {
                uint idx = headBase + tid;
                sharedQ[tid] = qkvg[rowBase + idx] + qkvgBias[idx];
            } else if (tid < 128u) {
                uint c = tid - 64u;
                uint idx = 256u + headBase + c;
                sharedK[c] = qkvg[rowBase + idx] + qkvgBias[idx];
            } else if (tid < 192u) {
                uint c = tid - 128u;
                uint idx = 512u + headBase + c;
                sharedV[c] = qkvg[rowBase + idx] + qkvgBias[idx];
            } else {
                uint c = tid - 192u;
                uint idx = 768u + headBase + c;
                sharedG[c] = qkvg[rowBase + idx] + qkvgBias[idx];
            }
            threadgroup_barrier(mem_flags::mem_threadgroup);

            float nextScale = curScale + 1.0f;
            float invSqrtNext = 1.0f / sqrt(nextScale);
            float blend = (curScale > 0.0f) ? (sqrt(curScale) * invSqrtNext) : 0.0f;
            float vVal = sharedV[dv] * invSqrtNext;
            float acc = 0.0f;
            for (uint j = 0u; j < 16u; ++j) {
                float kj = sharedK[kBase + j];
                float sj = s[j] * blend + vVal * kj;
                s[j] = sj;
                acc += sj * sharedQ[kBase + j];
            }
            // Quad reduction within the same SIMD group (lanes 4*k .. 4*k+3).
            acc += simd_shuffle_xor(acc, 1u);
            acc += simd_shuffle_xor(acc, 2u);
            if (c4 == 0u) {
                sharedY[dv] = acc;
            }
            curScale = nextScale;
            threadgroup_barrier(mem_flags::mem_threadgroup);

            // Uniform SIMD LayerNorm_no_affine(eps=1e-6) across threads 0..<64 (2 full SIMD groups).
            float yVal = (tid < 64u) ? sharedY[tid] : 0.0f;
            float sgSum = simd_sum(yVal);
            if (tid == 0u) sharedRedSum[0] = sgSum;
            if (tid == 32u) sharedRedSum[1] = sgSum;
            threadgroup_barrier(mem_flags::mem_threadgroup);
            float mean = (sharedRedSum[0] + sharedRedSum[1]) * (1.0f / 64.0f);
            float diff = (tid < 64u) ? (yVal - mean) : 0.0f;
            float sgVar = simd_sum(diff * diff);
            if (tid == 0u) sharedRedVar[0] = sgVar;
            if (tid == 32u) sharedRedVar[1] = sgVar;
            threadgroup_barrier(mem_flags::mem_threadgroup);
            if (tid < 64u) {
                float invStd = 1.0f / sqrt((sharedRedVar[0] + sharedRedVar[1]) * (1.0f / 64.0f) + 1e-6f);
                float g = sharedG[tid];
                float siluG = g / (1.0f + exp(-g));
                out[t * outStepStride + slotOutOff + headBase + tid] = (diff * invStd) * siluG;
            }
            threadgroup_barrier(mem_flags::mem_threadgroup);
        }

        // Write back persistent FP32 state ONCE after all T steps!
        for (uint j = 0u; j < 16u; ++j) {
            stPtr[j] = s[j];
        }
        if (tid == 0u) {
            scaleState[streamIdx] = curScale;
        }
    }

    // 5. Encoder Causal Conv: copy 15-frame cache + GLU(pw1 + bias) -> dwIn[15 + T, 256] + slide cache
    kernel void conv_glu_append(
        device const float* pw1 [[buffer(0)]],
        device const float* pw1Bias [[buffer(1)]],
        device float* convCache [[buffer(2)]],
        device float* dwIn [[buffer(3)]],
        constant uint& T [[buffer(4)]],
        uint gid [[thread_position_in_grid]]
    ) {
        uint total = (15u + T) * 256u;
        if (gid >= total) return;
        uint row = gid >> 8;
        uint c = gid & 255u;
        float val;
        if (row < 15u) {
            val = convCache[gid];
        } else {
            uint t = row - 15u;
            float a = pw1[t * 512u + c] + pw1Bias[c];
            float b = pw1[t * 512u + 256u + c] + pw1Bias[256u + c];
            val = a / (1.0f + exp(-b));
        }
        dwIn[gid] = val;
    }

    // 6. Depthwise Conv1d (k=16, groups=256) + SiLU + update 15-frame cache
    kernel void conv_dw16_silu(
        device const float* dwIn [[buffer(0)]],
        device const float* dwW [[buffer(1)]],
        device const float* dwB [[buffer(2)]],
        device float* convCache [[buffer(3)]],
        device float* out [[buffer(4)]],
        constant uint& T [[buffer(5)]],
        uint gid [[thread_position_in_grid]]
    ) {
        if (gid < 15u * 256u) {
            convCache[gid] = dwIn[T * 256u + gid];
        }
        if (gid >= T * 256u) return;
        uint t = gid >> 8;
        uint c = gid & 255u;
        float acc = dwB[c];
        for (uint tap = 0u; tap < 16u; ++tap) {
            acc += dwIn[(t + tap) * 256u + c] * dwW[tap * 256u + c];
        }
        out[gid] = acc / (1.0f + exp(-acc));
    }

    // 7. Top buffer FIFO update + im2col gather for decoded steps
    kernel void top_buf_and_im2col(
        device const float* encOut [[buffer(0)]],
        device float* topBuf [[buffer(1)]],
        device float* topHist [[buffer(2)]],
        constant uint& T [[buffer(3)]],
        uint gid [[thread_position_in_grid]]
    ) {
        uint total = (19u + T) * 256u;
        if (gid >= total) return;
        topHist[gid] = (gid < 19u * 256u) ? topBuf[gid] : encOut[gid - 19u * 256u];
    }

    kernel void top_buf_finalize_im2col(
        device const float* topHist [[buffer(0)]],
        device float* topBuf [[buffer(1)]],
        device const uint* decIndices [[buffer(2)]],
        device float* im2col [[buffer(3)]],
        constant uint& T [[buffer(4)]],
        constant uint& Td [[buffer(5)]],
        uint gid [[thread_position_in_grid]]
    ) {
        if (gid < 19u * 256u) {
            topBuf[gid] = topHist[T * 256u + gid];
        }
        uint total = Td * 4864u;
        if (gid >= total) return;
        uint dIdx = gid / 4864u;
        uint off = gid - dIdx * 4864u;
        uint t = decIndices[dIdx];
        im2col[gid] = topHist[(t + 1u) * 256u + off];
    }

    // 8. Top CNN bias + L2-norm (floor=1e-4) -> x_19[Td, 256]
    kernel void top_l2_norm(
        device float* x [[buffer(0)]],
        device const float* bias [[buffer(1)]],
        uint row [[threadgroup_position_in_grid]],
        uint tid [[thread_index_in_threadgroup]]
    ) {
        threadgroup float red[2];
        uint base = row * 256u + tid * 4u;
        uint bOff = tid * 4u;
        float4 v = float4(x[base], x[base + 1], x[base + 2], x[base + 3])
                 + float4(bias[bOff], bias[bOff + 1], bias[bOff + 2], bias[bOff + 3]);
        float sq = dot(v, v);
        float sgSq = simd_sum(sq);
        if (tid == 0u) red[0] = sgSq;
        if (tid == 32u) red[1] = sgSq;
        threadgroup_barrier(mem_flags::mem_threadgroup);
        float norm = max(sqrt(red[0] + red[1]), 1e-4f);
        float4 out = v * (1.0f / norm);
        x[base] = out.x; x[base + 1] = out.y; x[base + 2] = out.z; x[base + 3] = out.w;
    }

    // 9. Broadcast factorized dec_convert: decX[t, s, c] = base[t, c] + slotBias[s, c]
    kernel void dec_convert_broadcast(
        device const float* base [[buffer(0)]],
        device const float* slotBias [[buffer(1)]],
        device float* decX [[buffer(2)]],
        constant uint& Td [[buffer(3)]],
        uint gid [[thread_position_in_grid]]
    ) {
        uint total = Td * 12u * 256u;
        if (gid >= total) return;
        uint c = gid & 255u;
        uint row = gid >> 8;
        uint t = row / 12u;
        uint s = row - t * 12u;
        decX[gid] = base[t * 256u + c] + slotBias[s * 256u + c];
    }

    // 10. Cross-speaker self-attention across 12 slots (4 heads x 64 dim). 1 TG = (t, h), 64 threads.
    kernel void decoder_attn2_fp32(
        device const float* qkv [[buffer(0)]],
        device const float* qkvBias [[buffer(1)]],
        device float* out [[buffer(2)]],
        uint tgIdx [[threadgroup_position_in_grid]],
        uint tid [[thread_index_in_threadgroup]]
    ) {
        uint t = tgIdx >> 2;
        uint h = tgIdx & 3u;
        uint hOff = h * 64u;
        uint stepBase = t * 12u * 768u;

        threadgroup float sQ[12][64];
        threadgroup float sK[12][64];
        threadgroup float sV[12][64];
        threadgroup float sScore[12][12];

        float qb = qkvBias[hOff + tid];
        float kb = qkvBias[256u + hOff + tid];
        float vb = qkvBias[512u + hOff + tid];
        for (uint s = 0u; s < 12u; ++s) {
            uint row = stepBase + s * 768u;
            sQ[s][tid] = qkv[row + hOff + tid] + qb;
            sK[s][tid] = qkv[row + 256u + hOff + tid] + kb;
            sV[s][tid] = qkv[row + 512u + hOff + tid] + vb;
        }
        threadgroup_barrier(mem_flags::mem_threadgroup);

        // Compute 12x12 scores across 64 threads (144 entries -> 2-3 dot products per thread).
        for (uint idx = tid; idx < 144u; idx += 64u) {
            uint i = idx / 12u;
            uint j = idx - i * 12u;
            float dotVal = 0.0f;
            for (uint d = 0u; d < 64u; ++d) {
                dotVal += sQ[i][d] * sK[j][d];
            }
            sScore[i][j] = dotVal;
        }
        threadgroup_barrier(mem_flags::mem_threadgroup);

        // Softmax across 12 rows (threads 0..<12).
        if (tid < 12u) {
            float mx = sScore[tid][0];
            for (uint j = 1u; j < 12u; ++j) mx = max(mx, sScore[tid][j]);
            float sumE = 0.0f;
            for (uint j = 0u; j < 12u; ++j) {
                float e = exp(sScore[tid][j] - mx);
                sScore[tid][j] = e;
                sumE += e;
            }
            float invS = 1.0f / sumE;
            for (uint j = 0u; j < 12u; ++j) sScore[tid][j] *= invS;
        }
        threadgroup_barrier(mem_flags::mem_threadgroup);

        // Weighted sum P @ V -> out[t, s, h*64 + tid]
        uint outStepBase = t * 12u * 256u + hOff + tid;
        for (uint i = 0u; i < 12u; ++i) {
            float acc = 0.0f;
            for (uint j = 0u; j < 12u; ++j) {
                acc += sScore[i][j] * sV[j][tid];
            }
            out[outStepBase + i * 256u] = acc;
        }
    }

    // 11. Fused Post-LN: res = LayerNorm(res + sub + subBias, gamma, beta, eps=1e-5)
    kernel void residual_bias_post_ln(
        device float* res [[buffer(0)]],
        device const float* sub [[buffer(1)]],
        device const float* subBias [[buffer(2)]],
        device const float* gamma [[buffer(3)]],
        device const float* beta [[buffer(4)]],
        uint row [[threadgroup_position_in_grid]],
        uint tid [[thread_index_in_threadgroup]]
    ) {
        threadgroup float redSum[2];
        threadgroup float redVar[2];
        uint base = row * 256u + tid * 4u;
        uint bOff = tid * 4u;
        float4 v = float4(res[base], res[base + 1], res[base + 2], res[base + 3])
                 + float4(sub[base], sub[base + 1], sub[base + 2], sub[base + 3])
                 + float4(subBias[bOff], subBias[bOff + 1], subBias[bOff + 2], subBias[bOff + 3]);
        float s = v.x + v.y + v.z + v.w;
        float sgSum = simd_sum(s);
        if (tid == 0u) redSum[0] = sgSum;
        if (tid == 32u) redSum[1] = sgSum;
        threadgroup_barrier(mem_flags::mem_threadgroup);
        float mean = (redSum[0] + redSum[1]) * (1.0f / 256.0f);
        float4 diff = v - mean;
        float vs = dot(diff, diff);
        float sgVar = simd_sum(vs);
        if (tid == 0u) redVar[0] = sgVar;
        if (tid == 32u) redVar[1] = sgVar;
        threadgroup_barrier(mem_flags::mem_threadgroup);
        float invStd = 1.0f / sqrt((redVar[0] + redVar[1]) * (1.0f / 256.0f) + 1e-5f);
        float4 g = float4(gamma[bOff], gamma[bOff + 1], gamma[bOff + 2], gamma[bOff + 3]);
        float4 bt = float4(beta[bOff], beta[bOff + 1], beta[bOff + 2], beta[bOff + 3]);
        float4 out = diff * invStd * g + bt;
        res[base] = out.x; res[base + 1] = out.y; res[base + 2] = out.z; res[base + 3] = out.w;
    }

    // 12. Bias + ReLU (FP32 in-place, and fused FP32 -> FP16 for metal_fp16)
    // Preserve NaN/Inf instead of letting IEEE maxNum/clamp silently swallow non-finite values.
    kernel void bias_relu(
        device float* data [[buffer(0)]],
        device const float* bias [[buffer(1)]],
        constant uint& count [[buffer(2)]],
        constant uint& dim [[buffer(3)]],
        uint gid [[thread_position_in_grid]]
    ) {
        if (gid >= count) return;
        float raw = data[gid] + bias[gid % dim];
        data[gid] = isnan(raw) ? raw : max(raw, 0.0f);
    }

    kernel void bias_relu_to_f16(
        device const float* src [[buffer(0)]],
        device const float* bias [[buffer(1)]],
        device half* dst [[buffer(2)]],
        constant uint& count [[buffer(3)]],
        constant uint& dim [[buffer(4)]],
        uint gid [[thread_position_in_grid]]
    ) {
        if (gid >= count) return;
        float raw = src[gid] + bias[gid % dim];
        if (!isfinite(raw)) {
            dst[gid] = half(raw);
        } else {
            float v = max(raw, 0.0f);
            dst[gid] = half(clamp(v, -65504.0f, 65504.0f));
        }
    }

    kernel void cast_f32_to_f16(
        device const float* src [[buffer(0)]],
        device half* dst [[buffer(1)]],
        constant uint& count [[buffer(2)]],
        uint gid [[thread_position_in_grid]]
    ) {
        if (gid >= count) return;
        float v = src[gid];
        dst[gid] = isfinite(v) ? half(clamp(v, -65504.0f, 65504.0f)) : half(v);
    }

    // 13. Attractor L2Norm(floor=1e-4) + dot(x_19, attractor) -> logitsOut[decIdx[d]*12 + s]
    kernel void attractor_logits(
        device const float* decX [[buffer(0)]],
        device const float* x19 [[buffer(1)]],
        device const uint* decIndices [[buffer(2)]],
        device float* logitsOut [[buffer(3)]],
        uint tgIdx [[threadgroup_position_in_grid]],
        uint tid [[thread_index_in_threadgroup]]
    ) {
        threadgroup float redSq[2];
        threadgroup float redDot[2];
        uint dIdx = tgIdx / 12u;
        uint s = tgIdx - dIdx * 12u;
        uint aBase = tgIdx * 256u + tid * 4u;
        uint qBase = dIdx * 256u + tid * 4u;
        float4 a = float4(decX[aBase], decX[aBase + 1], decX[aBase + 2], decX[aBase + 3]);
        float4 q = float4(x19[qBase], x19[qBase + 1], x19[qBase + 2], x19[qBase + 3]);
        float sq = dot(a, a);
        float dp = dot(q, a);
        float sgSq = simd_sum(sq);
        float sgDp = simd_sum(dp);
        if (tid == 0u) { redSq[0] = sgSq; redDot[0] = sgDp; }
        if (tid == 32u) { redSq[1] = sgSq; redDot[1] = sgDp; }
        threadgroup_barrier(mem_flags::mem_threadgroup);
        if (tid == 0u) {
            float norm = max(sqrt(redSq[0] + redSq[1]), 1e-4f);
            uint t = decIndices[dIdx];
            logitsOut[t * 12u + s] = (redDot[0] + redDot[1]) / norm;
        }
    }
    """

    private static func makeFP32Buffer(_ device: MTLDevice, data: [Float]) throws -> MTLBuffer {
        let byteLen = max(4, data.count * MemoryLayout<Float>.size)
        guard let buf = data.withUnsafeBytes({ raw -> MTLBuffer? in
            guard let base = raw.baseAddress, !data.isEmpty else {
                return device.makeBuffer(length: byteLen, options: .storageModeShared)
            }
            return device.makeBuffer(bytes: base, length: byteLen, options: .storageModeShared)
        }) else {
            throw LSEENDNativeError.metalUnavailable("failed to allocate \(byteLen)-byte Metal buffer")
        }
        return buf
    }

    private static func makeGEMMWeightBuffer(
        _ device: MTLDevice,
        data: [Float],
        precision: LSEENDMetalPrecision
    ) throws -> MTLBuffer {
        switch precision {
        case .fp32:
            return try makeFP32Buffer(device, data: data)
        case .fp16WithFP32State:
            var halfs = [Float16](repeating: 0, count: data.count)
            for i in 0..<data.count {
                let clamped = min(max(data[i], -65504.0), 65504.0)
                halfs[i] = Float16(clamped)
            }
            let byteLen = max(4, halfs.count * MemoryLayout<Float16>.size)
            guard let buf = halfs.withUnsafeBytes({ raw -> MTLBuffer? in
                guard let base = raw.baseAddress, !halfs.isEmpty else {
                    return device.makeBuffer(length: byteLen, options: .storageModeShared)
                }
                return device.makeBuffer(bytes: base, length: byteLen, options: .storageModeShared)
            }) else {
                throw LSEENDNativeError.metalUnavailable("failed to allocate \(byteLen)-byte FP16 Metal weight buffer")
            }
            return buf
        }
    }

    private static func makeEmptyBuffer(_ device: MTLDevice, byteLength: Int) throws -> MTLBuffer {
        let len = max(16, byteLength)
        guard let buf = device.makeBuffer(length: len, options: .storageModeShared) else {
            throw LSEENDNativeError.metalUnavailable("failed to allocate \(len)-byte scratch Metal buffer")
        }
        memset(buf.contents(), 0, len)
        return buf
    }

    private static func makePipeline(_ device: MTLDevice, library: MTLLibrary, name: String) throws -> MTLComputePipelineState {
        guard let fn = library.makeFunction(name: name) else {
            throw LSEENDNativeError.metalUnavailable("missing MSL function \(name)")
        }
        do {
            return try device.makeComputePipelineState(function: fn)
        } catch {
            throw LSEENDNativeError.metalUnavailable("failed to build pipeline \(name): \(error)")
        }
    }

    public init(
        weights: LSEENDWeightPack,
        maxBatchSize: Int = 256,
        precision: LSEENDMetalPrecision = .fp32
    ) throws {
        guard let device = MTLCreateSystemDefaultDevice() else {
            throw LSEENDNativeError.metalUnavailable("MTLCreateSystemDefaultDevice returned nil")
        }
        guard let queue = device.makeCommandQueue() else {
            throw LSEENDNativeError.metalUnavailable("makeCommandQueue returned nil")
        }
        self.device = device
        self.commandQueue = queue
        self.maxBatchSize = max(1, maxBatchSize)
        self.precision = precision

        let compileOpts = MTLCompileOptions()
        compileOpts.mathMode = .safe
        let library: MTLLibrary
        do {
            library = try device.makeLibrary(source: Self.mslSource, options: compileOpts)
        } catch {
            throw LSEENDNativeError.metalUnavailable("MSL compilation failed: \(error)")
        }

        self.pAddBiasLN = try Self.makePipeline(device, library: library, name: "add_bias_layernorm")
        self.pBiasSiLU = try Self.makePipeline(device, library: library, name: "bias_silu")
        self.pResScaledBias = try Self.makePipeline(device, library: library, name: "residual_scaled_bias")
        self.pFusedRetention = try Self.makePipeline(device, library: library, name: "fused_retention_fp32")
        self.pConvGLUAppend = try Self.makePipeline(device, library: library, name: "conv_glu_append")
        self.pConvDW16SiLU = try Self.makePipeline(device, library: library, name: "conv_dw16_silu")
        self.pTopBufIm2Col = try Self.makePipeline(device, library: library, name: "top_buf_and_im2col")
        self.pTopL2Norm = try Self.makePipeline(device, library: library, name: "top_l2_norm")
        self.pDecConvertAdd = try Self.makePipeline(device, library: library, name: "dec_convert_broadcast")
        self.pDecAttn2 = try Self.makePipeline(device, library: library, name: "decoder_attn2_fp32")
        self.pResBiasPostLN = try Self.makePipeline(device, library: library, name: "residual_bias_post_ln")
        self.pBiasReLU = try Self.makePipeline(device, library: library, name: "bias_relu")
        self.pBiasReLUToF16 = try Self.makePipeline(device, library: library, name: "bias_relu_to_f16")
        self.pCastF32ToF16 = try Self.makePipeline(device, library: library, name: "cast_f32_to_f16")
        self.pAttractorLogits = try Self.makePipeline(device, library: library, name: "attractor_logits")
        self.pTopFinalizeIm2Col = try Self.makePipeline(device, library: library, name: "top_buf_finalize_im2col")

        // Validate SIMD-group execution width == 32 for all 5 SIMD-reduction kernels and threadgroup capacity >= 256
        // for fused_retention_fp32 so non-compliant GPUs fall back cleanly to Accelerate CPU.
        let simd32Pipelines: [(String, MTLComputePipelineState)] = [
            ("add_bias_layernorm", self.pAddBiasLN),
            ("fused_retention_fp32", self.pFusedRetention),
            ("top_l2_norm", self.pTopL2Norm),
            ("residual_bias_post_ln", self.pResBiasPostLN),
            ("attractor_logits", self.pAttractorLogits),
        ]
        for (name, p) in simd32Pipelines {
            guard p.threadExecutionWidth == 32 else {
                throw LSEENDNativeError.metalUnavailable(
                    "pipeline \(name) threadExecutionWidth=\(p.threadExecutionWidth) != 32"
                )
            }
        }
        guard self.pFusedRetention.maxTotalThreadsPerThreadgroup >= 256 else {
            throw LSEENDNativeError.metalUnavailable(
                "pipeline fused_retention_fp32 maxTotalThreadsPerThreadgroup=\(self.pFusedRetention.maxTotalThreadsPerThreadgroup) < 256"
            )
        }

        // Pad encInWeight from [256, 345] to [256, 352] (64-byte aligned for MPS FP32 & FP16).
        let d = LSEENDConstants.hiddenDim
        let padIn = LSEENDConstants.paddedInputDim
        var paddedEncInW = [Float](repeating: 0, count: d * padIn)
        for r in 0..<d {
            let srcOff = r * LSEENDConstants.inputDim
            let dstOff = r * padIn
            for c in 0..<LSEENDConstants.inputDim {
                paddedEncInW[dstOff + c] = weights.encInWeight[srcOff + c]
            }
        }
        self.wEncInWeight = try Self.makeGEMMWeightBuffer(device, data: paddedEncInW, precision: precision)
        self.wEncInBias = try Self.makeFP32Buffer(device, data: weights.encInBias)
        self.wEncInLnW = try Self.makeFP32Buffer(device, data: weights.encInLnW)
        self.wEncInLnB = try Self.makeFP32Buffer(device, data: weights.encInLnB)

        var encBufs: [EncLayerBuffers] = []
        encBufs.reserveCapacity(weights.encLayers.count)
        for l in weights.encLayers {
            encBufs.append(EncLayerBuffers(
                ffn1LnW: try Self.makeFP32Buffer(device, data: l.ffn1LnW),
                ffn1LnB: try Self.makeFP32Buffer(device, data: l.ffn1LnB),
                ffn1W1: try Self.makeGEMMWeightBuffer(device, data: l.ffn1W1, precision: precision),
                ffn1B1: try Self.makeFP32Buffer(device, data: l.ffn1B1),
                ffn1W2: try Self.makeGEMMWeightBuffer(device, data: l.ffn1W2, precision: precision),
                ffn1B2: try Self.makeFP32Buffer(device, data: l.ffn1B2),
                retLnW: try Self.makeFP32Buffer(device, data: l.retLnW),
                retLnB: try Self.makeFP32Buffer(device, data: l.retLnB),
                retQKVGWeight: try Self.makeGEMMWeightBuffer(device, data: l.retQKVGWeight, precision: precision),
                retQKVGBias: try Self.makeFP32Buffer(device, data: l.retQKVGBias),
                retOutW: try Self.makeGEMMWeightBuffer(device, data: l.retOutW, precision: precision),
                retOutB: try Self.makeFP32Buffer(device, data: l.retOutB),
                convLnW: try Self.makeFP32Buffer(device, data: l.convLnW),
                convLnB: try Self.makeFP32Buffer(device, data: l.convLnB),
                convPW1W: try Self.makeGEMMWeightBuffer(device, data: l.convPW1W, precision: precision),
                convPW1B: try Self.makeFP32Buffer(device, data: l.convPW1B),
                convDWW: try Self.makeFP32Buffer(device, data: l.convDWW),
                convDWB: try Self.makeFP32Buffer(device, data: l.convDWB),
                convPW2W: try Self.makeGEMMWeightBuffer(device, data: l.convPW2W, precision: precision),
                convPW2B: try Self.makeFP32Buffer(device, data: l.convPW2B),
                ffn2LnW: try Self.makeFP32Buffer(device, data: l.ffn2LnW),
                ffn2LnB: try Self.makeFP32Buffer(device, data: l.ffn2LnB),
                ffn2W1: try Self.makeGEMMWeightBuffer(device, data: l.ffn2W1, precision: precision),
                ffn2B1: try Self.makeFP32Buffer(device, data: l.ffn2B1),
                ffn2W2: try Self.makeGEMMWeightBuffer(device, data: l.ffn2W2, precision: precision),
                ffn2B2: try Self.makeFP32Buffer(device, data: l.ffn2B2),
                finalLnW: try Self.makeFP32Buffer(device, data: l.finalLnW),
                finalLnB: try Self.makeFP32Buffer(device, data: l.finalLnB)
            ))
        }
        self.wEncLayers = encBufs

        self.wTopCnnWFlat = try Self.makeGEMMWeightBuffer(device, data: weights.topCnnWFlat, precision: precision)
        self.wTopCnnB = try Self.makeFP32Buffer(device, data: weights.topCnnB)
        self.wDecConvertWLeft = try Self.makeGEMMWeightBuffer(device, data: weights.decConvertWLeft, precision: precision)
        self.wDecSlotBias = try Self.makeFP32Buffer(device, data: weights.decSlotBias)

        var decBufs: [DecLayerBuffers] = []
        decBufs.reserveCapacity(weights.decLayers.count)
        for l in weights.decLayers {
            decBufs.append(DecLayerBuffers(
                retQKVGWeight: try Self.makeGEMMWeightBuffer(device, data: l.retQKVGWeight, precision: precision),
                retQKVGBias: try Self.makeFP32Buffer(device, data: l.retQKVGBias),
                retOutW: try Self.makeGEMMWeightBuffer(device, data: l.retOutW, precision: precision),
                retOutB: try Self.makeFP32Buffer(device, data: l.retOutB),
                norm11W: try Self.makeFP32Buffer(device, data: l.norm11W),
                norm11B: try Self.makeFP32Buffer(device, data: l.norm11B),
                attn2QKVWeight: try Self.makeGEMMWeightBuffer(device, data: l.attn2QKVWeight, precision: precision),
                attn2QKVBias: try Self.makeFP32Buffer(device, data: l.attn2QKVBias),
                attn2OutW: try Self.makeGEMMWeightBuffer(device, data: l.attn2OutW, precision: precision),
                attn2OutB: try Self.makeFP32Buffer(device, data: l.attn2OutB),
                norm21W: try Self.makeFP32Buffer(device, data: l.norm21W),
                norm21B: try Self.makeFP32Buffer(device, data: l.norm21B),
                ffnW1: try Self.makeGEMMWeightBuffer(device, data: l.ffnW1, precision: precision),
                ffnB1: try Self.makeFP32Buffer(device, data: l.ffnB1),
                ffnW2: try Self.makeGEMMWeightBuffer(device, data: l.ffnW2, precision: precision),
                ffnB2: try Self.makeFP32Buffer(device, data: l.ffnB2),
                norm22W: try Self.makeFP32Buffer(device, data: l.norm22W),
                norm22B: try Self.makeFP32Buffer(device, data: l.norm22B)
            ))
        }
        self.wDecLayers = decBufs

        // Persistent FP32 state buffers (1.92 MB total).
        self.stEncRetKV = try Self.makeEmptyBuffer(device, byteLength: LSEENDState.encRetKVCount * 4)
        self.stEncRetScale = try Self.makeEmptyBuffer(device, byteLength: LSEENDState.encRetScaleCount * 4)
        self.stEncConvCache = try Self.makeEmptyBuffer(device, byteLength: LSEENDState.encConvCacheCount * 4)
        self.stTopBuffer = try Self.makeEmptyBuffer(device, byteLength: LSEENDState.topBufferCount * 4)
        self.stDecRetKV = try Self.makeEmptyBuffer(device, byteLength: LSEENDState.decRetKVCount * 4)
        self.stDecRetScale = try Self.makeEmptyBuffer(device, byteLength: LSEENDState.decRetScaleCount * 4)

        // Reusable shared scratch buffers.
        let T = self.maxBatchSize
        let decRows = T * LSEENDConstants.numSlots
        self.bufFeatures = try Self.makeEmptyBuffer(device, byteLength: T * padIn * 4)
        self.bufDecIndices = try Self.makeEmptyBuffer(device, byteLength: T * 4)
        self.bufLogits = try Self.makeEmptyBuffer(device, byteLength: T * LSEENDConstants.numSlots * 4)
        self.bufEncX = try Self.makeEmptyBuffer(device, byteLength: T * d * 4)
        self.bufEncLN = try Self.makeEmptyBuffer(device, byteLength: T * d * 4)
        self.bufEncSub = try Self.makeEmptyBuffer(device, byteLength: T * d * 4)
        self.bufEncDWIn = try Self.makeEmptyBuffer(device, byteLength: (LSEENDConstants.convCacheLen + T) * d * 4)
        self.bufTopHist = try Self.makeEmptyBuffer(device, byteLength: (LSEENDConstants.topWindow + T) * d * 4)
        self.bufX19 = try Self.makeEmptyBuffer(device, byteLength: T * d * 4)
        self.bufDecX = try Self.makeEmptyBuffer(device, byteLength: decRows * d * 4)
        self.bufDecSub = try Self.makeEmptyBuffer(device, byteLength: decRows * d * 4)
        let bigFloats = max(decRows * LSEENDConstants.decFFNDim, T * LSEENDConstants.topFlatDim)
        self.bufBig1 = try Self.makeEmptyBuffer(device, byteLength: bigFloats * 4)
        if precision == .fp16WithFP32State {
            self.bufHalfAct = try Self.makeEmptyBuffer(device, byteLength: bigFloats * 2)
        } else {
            self.bufHalfAct = nil
        }
    }

    private let pTopFinalizeIm2Col: MTLComputePipelineState

    public func reset() {
        memset(stEncRetKV.contents(), 0, LSEENDState.encRetKVCount * 4)
        memset(stEncRetScale.contents(), 0, LSEENDState.encRetScaleCount * 4)
        memset(stEncConvCache.contents(), 0, LSEENDState.encConvCacheCount * 4)
        memset(stTopBuffer.contents(), 0, LSEENDState.topBufferCount * 4)
        memset(stDecRetKV.contents(), 0, LSEENDState.decRetKVCount * 4)
        memset(stDecRetScale.contents(), 0, LSEENDState.decRetScaleCount * 4)
    }

    public func snapshotState() -> LSEENDState {
        var s = LSEENDState()
        s.encRetKV.withUnsafeMutableBytes { _ = memcpy($0.baseAddress!, stEncRetKV.contents(), LSEENDState.encRetKVCount * 4) }
        s.encRetScale.withUnsafeMutableBytes { _ = memcpy($0.baseAddress!, stEncRetScale.contents(), LSEENDState.encRetScaleCount * 4) }
        s.encConvCache.withUnsafeMutableBytes { _ = memcpy($0.baseAddress!, stEncConvCache.contents(), LSEENDState.encConvCacheCount * 4) }
        s.topBuffer.withUnsafeMutableBytes { _ = memcpy($0.baseAddress!, stTopBuffer.contents(), LSEENDState.topBufferCount * 4) }
        s.decRetKV.withUnsafeMutableBytes { _ = memcpy($0.baseAddress!, stDecRetKV.contents(), LSEENDState.decRetKVCount * 4) }
        s.decRetScale.withUnsafeMutableBytes { _ = memcpy($0.baseAddress!, stDecRetScale.contents(), LSEENDState.decRetScaleCount * 4) }
        return s
    }

    public func restoreState(_ snapshot: LSEENDState) {
        snapshot.validateCounts()
        snapshot.encRetKV.withUnsafeBytes { _ = memcpy(stEncRetKV.contents(), $0.baseAddress!, LSEENDState.encRetKVCount * 4) }
        snapshot.encRetScale.withUnsafeBytes { _ = memcpy(stEncRetScale.contents(), $0.baseAddress!, LSEENDState.encRetScaleCount * 4) }
        snapshot.encConvCache.withUnsafeBytes { _ = memcpy(stEncConvCache.contents(), $0.baseAddress!, LSEENDState.encConvCacheCount * 4) }
        snapshot.topBuffer.withUnsafeBytes { _ = memcpy(stTopBuffer.contents(), $0.baseAddress!, LSEENDState.topBufferCount * 4) }
        snapshot.decRetKV.withUnsafeBytes { _ = memcpy(stDecRetKV.contents(), $0.baseAddress!, LSEENDState.decRetKVCount * 4) }
        snapshot.decRetScale.withUnsafeBytes { _ = memcpy(stDecRetScale.contents(), $0.baseAddress!, LSEENDState.decRetScaleCount * 4) }
    }

    private func requireEncoder(_ cmdBuf: MTLCommandBuffer, _ stage: String) throws -> MTLComputeCommandEncoder {
        guard let enc = cmdBuf.makeComputeCommandEncoder() else {
            throw LSEENDNativeError.metalUnavailable("makeComputeCommandEncoder returned nil at stage \(stage)")
        }
        return enc
    }

    private func getGEMM(m: Int, n: Int, k: Int) -> MPSMatrixMultiplication {
        let key = GEMMKey(m: m, n: n, k: k)
        if let existing = gemmCache[key] {
            return existing
        }
        let op = MPSMatrixMultiplication(
            device: device,
            transposeLeft: false,
            transposeRight: true,
            resultRows: m,
            resultColumns: n,
            interiorColumns: k,
            alpha: 1.0,
            beta: 0.0
        )
        gemmCache[key] = op
        return op
    }

    private func encodeGEMM(
        commandBuffer: MTLCommandBuffer,
        m: Int, n: Int, k: Int,
        aFP32: MTLBuffer,
        aAlreadyHalf: Bool = false,
        bWeight: MTLBuffer,
        cFP32: MTLBuffer
    ) throws {
        let op = getGEMM(m: m, n: n, k: k)
        let outDesc = MPSMatrixDescriptor(rows: m, columns: n, rowBytes: n * 4, dataType: .float32)
        let cMat = MPSMatrix(buffer: cFP32, descriptor: outDesc)

        switch precision {
        case .fp32:
            let aDesc = MPSMatrixDescriptor(rows: m, columns: k, rowBytes: k * 4, dataType: .float32)
            let bDesc = MPSMatrixDescriptor(rows: n, columns: k, rowBytes: k * 4, dataType: .float32)
            op.encode(
                commandBuffer: commandBuffer,
                leftMatrix: MPSMatrix(buffer: aFP32, descriptor: aDesc),
                rightMatrix: MPSMatrix(buffer: bWeight, descriptor: bDesc),
                resultMatrix: cMat
            )
        case .fp16WithFP32State:
            let halfBuf = bufHalfAct!
            if !aAlreadyHalf {
                let enc = try requireEncoder(commandBuffer, "cast_f32_to_f16")
                enc.setComputePipelineState(pCastF32ToF16)
                enc.setBuffer(aFP32, offset: 0, index: 0)
                enc.setBuffer(halfBuf, offset: 0, index: 1)
                var count = UInt32(m * k)
                enc.setBytes(&count, length: 4, index: 2)
                let tg = MTLSize(width: 256, height: 1, depth: 1)
                let grid = MTLSize(width: (m * k + 255) / 256, height: 1, depth: 1)
                enc.dispatchThreadgroups(grid, threadsPerThreadgroup: tg)
                enc.endEncoding()
            }
            let aDesc = MPSMatrixDescriptor(rows: m, columns: k, rowBytes: k * 2, dataType: .float16)
            let bDesc = MPSMatrixDescriptor(rows: n, columns: k, rowBytes: k * 2, dataType: .float16)
            op.encode(
                commandBuffer: commandBuffer,
                leftMatrix: MPSMatrix(buffer: halfBuf, descriptor: aDesc),
                rightMatrix: MPSMatrix(buffer: bWeight, descriptor: bDesc),
                resultMatrix: cMat
            )
        }
    }

    private func encodeAddBiasLN(
        commandBuffer: MTLCommandBuffer,
        src: MTLBuffer,
        preBias: MTLBuffer,
        hasBias: Bool,
        gamma: MTLBuffer,
        beta: MTLBuffer,
        dst: MTLBuffer,
        rows: Int
    ) throws {
        let enc = try requireEncoder(commandBuffer, "add_bias_layernorm")
        enc.setComputePipelineState(pAddBiasLN)
        enc.setBuffer(src, offset: 0, index: 0)
        enc.setBuffer(preBias, offset: 0, index: 1)
        enc.setBuffer(gamma, offset: 0, index: 2)
        enc.setBuffer(beta, offset: 0, index: 3)
        enc.setBuffer(dst, offset: 0, index: 4)
        var hb: UInt32 = hasBias ? 1 : 0
        enc.setBytes(&hb, length: 4, index: 5)
        enc.dispatchThreadgroups(MTLSize(width: rows, height: 1, depth: 1), threadsPerThreadgroup: MTLSize(width: 64, height: 1, depth: 1))
        enc.endEncoding()
    }

    private func encodeResScaledBias(
        commandBuffer: MTLCommandBuffer,
        res: MTLBuffer,
        sub: MTLBuffer,
        bias: MTLBuffer,
        rows: Int,
        scale: Float
    ) throws {
        let enc = try requireEncoder(commandBuffer, "residual_scaled_bias")
        let count = rows * LSEENDConstants.hiddenDim
        enc.setComputePipelineState(pResScaledBias)
        enc.setBuffer(res, offset: 0, index: 0)
        enc.setBuffer(sub, offset: 0, index: 1)
        enc.setBuffer(bias, offset: 0, index: 2)
        var c32 = UInt32(count)
        var sc = scale
        enc.setBytes(&c32, length: 4, index: 3)
        enc.setBytes(&sc, length: 4, index: 4)
        enc.dispatchThreadgroups(MTLSize(width: (count + 255) / 256, height: 1, depth: 1), threadsPerThreadgroup: MTLSize(width: 256, height: 1, depth: 1))
        enc.endEncoding()
    }

    private func encodeBiasSiLU(
        commandBuffer: MTLCommandBuffer,
        data: MTLBuffer,
        bias: MTLBuffer,
        rows: Int,
        dim: Int
    ) throws {
        let enc = try requireEncoder(commandBuffer, "bias_silu")
        let count = rows * dim
        enc.setComputePipelineState(pBiasSiLU)
        enc.setBuffer(data, offset: 0, index: 0)
        enc.setBuffer(bias, offset: 0, index: 1)
        var c32 = UInt32(count)
        var d32 = UInt32(dim)
        enc.setBytes(&c32, length: 4, index: 2)
        enc.setBytes(&d32, length: 4, index: 3)
        enc.dispatchThreadgroups(MTLSize(width: (count + 255) / 256, height: 1, depth: 1), threadsPerThreadgroup: MTLSize(width: 256, height: 1, depth: 1))
        enc.endEncoding()
    }

    private func encodeResBiasPostLN(
        commandBuffer: MTLCommandBuffer,
        res: MTLBuffer,
        sub: MTLBuffer,
        subBias: MTLBuffer,
        gamma: MTLBuffer,
        beta: MTLBuffer,
        rows: Int
    ) throws {
        let enc = try requireEncoder(commandBuffer, "residual_bias_post_ln")
        enc.setComputePipelineState(pResBiasPostLN)
        enc.setBuffer(res, offset: 0, index: 0)
        enc.setBuffer(sub, offset: 0, index: 1)
        enc.setBuffer(subBias, offset: 0, index: 2)
        enc.setBuffer(gamma, offset: 0, index: 3)
        enc.setBuffer(beta, offset: 0, index: 4)
        enc.dispatchThreadgroups(MTLSize(width: rows, height: 1, depth: 1), threadsPerThreadgroup: MTLSize(width: 64, height: 1, depth: 1))
        enc.endEncoding()
    }

    public func stepBatch(features: [Float], steps: Int, decodeFlags: [Bool]) throws -> [Float] {
        guard steps != 0 else { return [] }
        guard steps > 0, steps <= features.count / LSEENDConstants.inputDim, decodeFlags.count >= steps else {
            throw LSEENDNativeError.invalidInput("features/decodeFlags shorter than steps=\(steps)")
        }
        // Warm-up rows do update recurrence but have no decoded logit to check after the GPU pass.
        for step in 0..<steps where !decodeFlags[step] {
            let start = step * LSEENDConstants.inputDim
            guard features[start..<(start + LSEENDConstants.inputDim)].allSatisfy(\.isFinite) else {
                throw LSEENDNativeError.invalidInput("non-finite warm-up feature")
            }
        }
        var outLogits = [Float](repeating: 0, count: steps * LSEENDConstants.numSlots)
        let preBatchState = snapshotState()
        do {
            var stepOffset = 0
            while stepOffset < steps {
                let chunk = min(maxBatchSize, steps - stepOffset)
                try autoreleasepool {
                    try features.withUnsafeBufferPointer { fBuf in
                        try outLogits.withUnsafeMutableBufferPointer { oBuf in
                            let fPtr = fBuf.baseAddress!.advanced(by: stepOffset * LSEENDConstants.inputDim)
                            let oPtr = oBuf.baseAddress!.advanced(by: stepOffset * LSEENDConstants.numSlots)
                            let flagsSlice = decodeFlags[stepOffset..<(stepOffset + chunk)]
                            try runSingleChunkGPU(featuresPtr: fPtr, steps: chunk, decodeFlags: flagsSlice, logitsOut: oPtr)
                        }
                    }
                }
                let base = stepOffset * LSEENDConstants.numSlots
                let count = chunk * LSEENDConstants.numSlots
                for i in 0..<count {
                    if !outLogits[base + i].isFinite {
                        throw LSEENDNativeError.nonFiniteOutput(
                            "metal (\(precision.rawValue)) produced non-finite logit at step \(stepOffset + i / LSEENDConstants.numSlots)"
                        )
                    }
                }
                stepOffset += chunk
            }
            return outLogits
        } catch {
            restoreState(preBatchState)
            throw error
        }
    }

    private func runSingleChunkGPU(
        featuresPtr: UnsafePointer<Float>,
        steps T: Int,
        decodeFlags: ArraySlice<Bool>,
        logitsOut: UnsafeMutablePointer<Float>
    ) throws {
        let d = LSEENDConstants.hiddenDim
        let padIn = LSEENDConstants.paddedInputDim
        let slots = LSEENDConstants.numSlots

        // Upload padded input features [T, 352] into shared buffer.
        let featDst = bufFeatures.contents().assumingMemoryBound(to: Float.self)
        for t in 0..<T {
            let dstRow = featDst.advanced(by: t * padIn)
            memcpy(dstRow, featuresPtr.advanced(by: t * LSEENDConstants.inputDim), LSEENDConstants.inputDim * 4)
            memset(dstRow.advanced(by: LSEENDConstants.inputDim), 0, (padIn - LSEENDConstants.inputDim) * 4)
        }

        // Collect decoded step indices.
        var decIndices: [UInt32] = []
        decIndices.reserveCapacity(T)
        var flagIdx = decodeFlags.startIndex
        for t in 0..<T {
            if decodeFlags[flagIdx] {
                decIndices.append(UInt32(t))
            }
            flagIdx = decodeFlags.index(after: flagIdx)
        }
        let Td = decIndices.count
        if Td > 0 {
            decIndices.withUnsafeBytes { raw in
                _ = memcpy(bufDecIndices.contents(), raw.baseAddress!, Td * 4)
            }
        }
        if Td < T {
            memset(bufLogits.contents(), 0, T * slots * 4)
        }

        guard let cmdBuf = commandQueue.makeCommandBuffer() else {
            throw LSEENDNativeError.metalUnavailable("makeCommandBuffer returned nil")
        }

        // 1. Input Projection + Input LayerNorm
        try encodeGEMM(commandBuffer: cmdBuf, m: T, n: d, k: padIn, aFP32: bufFeatures, bWeight: wEncInWeight, cFP32: bufEncSub)
        try encodeAddBiasLN(
            commandBuffer: cmdBuf, src: bufEncSub, preBias: wEncInBias, hasBias: true,
            gamma: wEncInLnW, beta: wEncInLnB, dst: bufEncX, rows: T
        )

        // 2. 4 x Encoder Layers
        for l in 0..<LSEENDConstants.encLayers {
            let layer = wEncLayers[l]

            // 2a. FFN1
            try encodeAddBiasLN(commandBuffer: cmdBuf, src: bufEncX, preBias: layer.ffn1LnB, hasBias: false, gamma: layer.ffn1LnW, beta: layer.ffn1LnB, dst: bufEncLN, rows: T)
            try encodeGEMM(commandBuffer: cmdBuf, m: T, n: LSEENDConstants.encFFNDim, k: d, aFP32: bufEncLN, bWeight: layer.ffn1W1, cFP32: bufBig1)
            try encodeBiasSiLU(commandBuffer: cmdBuf, data: bufBig1, bias: layer.ffn1B1, rows: T, dim: LSEENDConstants.encFFNDim)
            try encodeGEMM(commandBuffer: cmdBuf, m: T, n: d, k: LSEENDConstants.encFFNDim, aFP32: bufBig1, bWeight: layer.ffn1W2, cFP32: bufEncSub)
            try encodeResScaledBias(commandBuffer: cmdBuf, res: bufEncX, sub: bufEncSub, bias: layer.ffn1B2, rows: T, scale: 0.5)

            // 2b. Retention
            try encodeAddBiasLN(commandBuffer: cmdBuf, src: bufEncX, preBias: layer.retLnB, hasBias: false, gamma: layer.retLnW, beta: layer.retLnB, dst: bufEncLN, rows: T)
            try encodeGEMM(commandBuffer: cmdBuf, m: T, n: 4 * d, k: d, aFP32: bufEncLN, bWeight: layer.retQKVGWeight, cFP32: bufBig1)
            do {
                let enc = try requireEncoder(cmdBuf, "enc_fused_retention")
                enc.setComputePipelineState(pFusedRetention)
                enc.setBuffer(bufBig1, offset: 0, index: 0)
                enc.setBuffer(layer.retQKVGBias, offset: 0, index: 1)
                enc.setBuffer(stEncRetKV, offset: l * LSEENDConstants.numHeads * 4096 * 4, index: 2)
                enc.setBuffer(stEncRetScale, offset: l * LSEENDConstants.numHeads * 4, index: 3)
                enc.setBuffer(bufEncSub, offset: 0, index: 4)
                var t32 = UInt32(T)
                var ns32 = UInt32(1)
                enc.setBytes(&t32, length: 4, index: 5)
                enc.setBytes(&ns32, length: 4, index: 6)
                enc.dispatchThreadgroups(MTLSize(width: LSEENDConstants.numHeads, height: 1, depth: 1), threadsPerThreadgroup: MTLSize(width: 256, height: 1, depth: 1))
                enc.endEncoding()
            }
            try encodeGEMM(commandBuffer: cmdBuf, m: T, n: d, k: d, aFP32: bufEncSub, bWeight: layer.retOutW, cFP32: bufEncLN)
            try encodeResScaledBias(commandBuffer: cmdBuf, res: bufEncX, sub: bufEncLN, bias: layer.retOutB, rows: T, scale: 1.0)

            // 2c. Causal Conv
            try encodeAddBiasLN(commandBuffer: cmdBuf, src: bufEncX, preBias: layer.convLnB, hasBias: false, gamma: layer.convLnW, beta: layer.convLnB, dst: bufEncLN, rows: T)
            try encodeGEMM(commandBuffer: cmdBuf, m: T, n: 2 * d, k: d, aFP32: bufEncLN, bWeight: layer.convPW1W, cFP32: bufBig1)
            let cacheByteOff = l * LSEENDConstants.convCacheLen * d * 4
            do {
                let enc = try requireEncoder(cmdBuf, "conv_glu_append")
                let totalIn = (LSEENDConstants.convCacheLen + T) * d
                enc.setComputePipelineState(pConvGLUAppend)
                enc.setBuffer(bufBig1, offset: 0, index: 0)
                enc.setBuffer(layer.convPW1B, offset: 0, index: 1)
                enc.setBuffer(stEncConvCache, offset: cacheByteOff, index: 2)
                enc.setBuffer(bufEncDWIn, offset: 0, index: 3)
                var t32 = UInt32(T)
                enc.setBytes(&t32, length: 4, index: 4)
                enc.dispatchThreadgroups(MTLSize(width: (totalIn + 255) / 256, height: 1, depth: 1), threadsPerThreadgroup: MTLSize(width: 256, height: 1, depth: 1))
                enc.endEncoding()
            }
            do {
                let enc = try requireEncoder(cmdBuf, "conv_dw16_silu")
                let totalOut = max(LSEENDConstants.convCacheLen, T) * d
                enc.setComputePipelineState(pConvDW16SiLU)
                enc.setBuffer(bufEncDWIn, offset: 0, index: 0)
                enc.setBuffer(layer.convDWW, offset: 0, index: 1)
                enc.setBuffer(layer.convDWB, offset: 0, index: 2)
                enc.setBuffer(stEncConvCache, offset: cacheByteOff, index: 3)
                enc.setBuffer(bufEncLN, offset: 0, index: 4)
                var t32 = UInt32(T)
                enc.setBytes(&t32, length: 4, index: 5)
                enc.dispatchThreadgroups(MTLSize(width: (totalOut + 255) / 256, height: 1, depth: 1), threadsPerThreadgroup: MTLSize(width: 256, height: 1, depth: 1))
                enc.endEncoding()
            }
            try encodeGEMM(commandBuffer: cmdBuf, m: T, n: d, k: d, aFP32: bufEncLN, bWeight: layer.convPW2W, cFP32: bufEncSub)
            try encodeResScaledBias(commandBuffer: cmdBuf, res: bufEncX, sub: bufEncSub, bias: layer.convPW2B, rows: T, scale: 1.0)

            // 2d. FFN2
            try encodeAddBiasLN(commandBuffer: cmdBuf, src: bufEncX, preBias: layer.ffn2LnB, hasBias: false, gamma: layer.ffn2LnW, beta: layer.ffn2LnB, dst: bufEncLN, rows: T)
            try encodeGEMM(commandBuffer: cmdBuf, m: T, n: LSEENDConstants.encFFNDim, k: d, aFP32: bufEncLN, bWeight: layer.ffn2W1, cFP32: bufBig1)
            try encodeBiasSiLU(commandBuffer: cmdBuf, data: bufBig1, bias: layer.ffn2B1, rows: T, dim: LSEENDConstants.encFFNDim)
            try encodeGEMM(commandBuffer: cmdBuf, m: T, n: d, k: LSEENDConstants.encFFNDim, aFP32: bufBig1, bWeight: layer.ffn2W2, cFP32: bufEncSub)
            try encodeResScaledBias(commandBuffer: cmdBuf, res: bufEncX, sub: bufEncSub, bias: layer.ffn2B2, rows: T, scale: 0.5)

            // 2e. Final LN
            try encodeAddBiasLN(commandBuffer: cmdBuf, src: bufEncX, preBias: layer.finalLnB, hasBias: false, gamma: layer.finalLnW, beta: layer.finalLnB, dst: bufEncX, rows: T)
        }

        // 3. Top Buffer Update + im2col
        do {
            let enc = try requireEncoder(cmdBuf, "top_buf_and_im2col")
            let total = (LSEENDConstants.topWindow + T) * d
            enc.setComputePipelineState(pTopBufIm2Col)
            enc.setBuffer(bufEncX, offset: 0, index: 0)
            enc.setBuffer(stTopBuffer, offset: 0, index: 1)
            enc.setBuffer(bufTopHist, offset: 0, index: 2)
            var t32 = UInt32(T)
            enc.setBytes(&t32, length: 4, index: 3)
            enc.dispatchThreadgroups(MTLSize(width: (total + 255) / 256, height: 1, depth: 1), threadsPerThreadgroup: MTLSize(width: 256, height: 1, depth: 1))
            enc.endEncoding()
        }
        do {
            let enc = try requireEncoder(cmdBuf, "top_buf_finalize_im2col")
            let total = max(LSEENDConstants.topWindow * d, Td * LSEENDConstants.topFlatDim)
            enc.setComputePipelineState(pTopFinalizeIm2Col)
            enc.setBuffer(bufTopHist, offset: 0, index: 0)
            enc.setBuffer(stTopBuffer, offset: 0, index: 1)
            enc.setBuffer(bufDecIndices, offset: 0, index: 2)
            enc.setBuffer(bufBig1, offset: 0, index: 3)
            var t32 = UInt32(T)
            var td32 = UInt32(Td)
            enc.setBytes(&t32, length: 4, index: 4)
            enc.setBytes(&td32, length: 4, index: 5)
            enc.dispatchThreadgroups(MTLSize(width: (total + 255) / 256, height: 1, depth: 1), threadsPerThreadgroup: MTLSize(width: 256, height: 1, depth: 1))
            enc.endEncoding()
        }

        if Td > 0 {
            let decRows = Td * slots

            // 4. Top CNN + L2Norm -> bufX19[Td, 256]
            try encodeGEMM(commandBuffer: cmdBuf, m: Td, n: d, k: LSEENDConstants.topFlatDim, aFP32: bufBig1, bWeight: wTopCnnWFlat, cFP32: bufX19)
            do {
                let enc = try requireEncoder(cmdBuf, "top_l2_norm")
                enc.setComputePipelineState(pTopL2Norm)
                enc.setBuffer(bufX19, offset: 0, index: 0)
                enc.setBuffer(wTopCnnB, offset: 0, index: 1)
                enc.dispatchThreadgroups(MTLSize(width: Td, height: 1, depth: 1), threadsPerThreadgroup: MTLSize(width: 64, height: 1, depth: 1))
                enc.endEncoding()
            }

            // 5. Factorized Slot Convert -> bufDecX[Td * 12, 256]
            try encodeGEMM(commandBuffer: cmdBuf, m: Td, n: d, k: d, aFP32: bufX19, bWeight: wDecConvertWLeft, cFP32: bufEncSub)
            do {
                let enc = try requireEncoder(cmdBuf, "dec_convert_broadcast")
                let total = decRows * d
                enc.setComputePipelineState(pDecConvertAdd)
                enc.setBuffer(bufEncSub, offset: 0, index: 0)
                enc.setBuffer(wDecSlotBias, offset: 0, index: 1)
                enc.setBuffer(bufDecX, offset: 0, index: 2)
                var td32 = UInt32(Td)
                enc.setBytes(&td32, length: 4, index: 3)
                enc.dispatchThreadgroups(MTLSize(width: (total + 255) / 256, height: 1, depth: 1), threadsPerThreadgroup: MTLSize(width: 256, height: 1, depth: 1))
                enc.endEncoding()
            }

            // 6. 2 x Decoder Layers
            for l in 0..<LSEENDConstants.decLayers {
                let layer = wDecLayers[l]
                let streams = slots * LSEENDConstants.numHeads // 48

                // 6a. Temporal Retention (48 streams in FP32) -> Wo -> Post-LN norm11
                try encodeGEMM(commandBuffer: cmdBuf, m: decRows, n: 4 * d, k: d, aFP32: bufDecX, bWeight: layer.retQKVGWeight, cFP32: bufBig1)
                do {
                    let enc = try requireEncoder(cmdBuf, "dec_fused_retention")
                    enc.setComputePipelineState(pFusedRetention)
                    enc.setBuffer(bufBig1, offset: 0, index: 0)
                    enc.setBuffer(layer.retQKVGBias, offset: 0, index: 1)
                    enc.setBuffer(stDecRetKV, offset: l * streams * 4096 * 4, index: 2)
                    enc.setBuffer(stDecRetScale, offset: l * streams * 4, index: 3)
                    enc.setBuffer(bufDecSub, offset: 0, index: 4)
                    var td32 = UInt32(Td)
                    var ns32 = UInt32(slots)
                    enc.setBytes(&td32, length: 4, index: 5)
                    enc.setBytes(&ns32, length: 4, index: 6)
                    enc.dispatchThreadgroups(MTLSize(width: streams, height: 1, depth: 1), threadsPerThreadgroup: MTLSize(width: 256, height: 1, depth: 1))
                    enc.endEncoding()
                }
                try encodeGEMM(commandBuffer: cmdBuf, m: decRows, n: d, k: d, aFP32: bufDecSub, bWeight: layer.retOutW, cFP32: bufBig1)
                try encodeResBiasPostLN(commandBuffer: cmdBuf, res: bufDecX, sub: bufBig1, subBias: layer.retOutB, gamma: layer.norm11W, beta: layer.norm11B, rows: decRows)

                // 6b. Cross-Speaker Self-Attention across 12 slots -> Wo -> Post-LN norm21
                try encodeGEMM(commandBuffer: cmdBuf, m: decRows, n: 3 * d, k: d, aFP32: bufDecX, bWeight: layer.attn2QKVWeight, cFP32: bufBig1)
                do {
                    let enc = try requireEncoder(cmdBuf, "decoder_attn2_fp32")
                    enc.setComputePipelineState(pDecAttn2)
                    enc.setBuffer(bufBig1, offset: 0, index: 0)
                    enc.setBuffer(layer.attn2QKVBias, offset: 0, index: 1)
                    enc.setBuffer(bufDecSub, offset: 0, index: 2)
                    enc.dispatchThreadgroups(MTLSize(width: Td * LSEENDConstants.numHeads, height: 1, depth: 1), threadsPerThreadgroup: MTLSize(width: 64, height: 1, depth: 1))
                    enc.endEncoding()
                }
                try encodeGEMM(commandBuffer: cmdBuf, m: decRows, n: d, k: d, aFP32: bufDecSub, bWeight: layer.attn2OutW, cFP32: bufBig1)
                try encodeResBiasPostLN(commandBuffer: cmdBuf, res: bufDecX, sub: bufBig1, subBias: layer.attn2OutB, gamma: layer.norm21W, beta: layer.norm21B, rows: decRows)

                // 6c. Decoder FFN (256 -> 2048 -> ReLU -> 256) + Post-LN norm22
                try encodeGEMM(commandBuffer: cmdBuf, m: decRows, n: LSEENDConstants.decFFNDim, k: d, aFP32: bufDecX, bWeight: layer.ffnW1, cFP32: bufBig1)
                let ffnCount = decRows * LSEENDConstants.decFFNDim
                switch precision {
                case .fp32:
                    do {
                        let enc = try requireEncoder(cmdBuf, "bias_relu")
                        enc.setComputePipelineState(pBiasReLU)
                        enc.setBuffer(bufBig1, offset: 0, index: 0)
                        enc.setBuffer(layer.ffnB1, offset: 0, index: 1)
                        var c32 = UInt32(ffnCount)
                        var d32 = UInt32(LSEENDConstants.decFFNDim)
                        enc.setBytes(&c32, length: 4, index: 2)
                        enc.setBytes(&d32, length: 4, index: 3)
                        enc.dispatchThreadgroups(MTLSize(width: (ffnCount + 255) / 256, height: 1, depth: 1), threadsPerThreadgroup: MTLSize(width: 256, height: 1, depth: 1))
                        enc.endEncoding()
                    }
                    try encodeGEMM(commandBuffer: cmdBuf, m: decRows, n: d, k: LSEENDConstants.decFFNDim, aFP32: bufBig1, bWeight: layer.ffnW2, cFP32: bufDecSub)
                case .fp16WithFP32State:
                    do {
                        let enc = try requireEncoder(cmdBuf, "bias_relu_to_f16")
                        enc.setComputePipelineState(pBiasReLUToF16)
                        enc.setBuffer(bufBig1, offset: 0, index: 0)
                        enc.setBuffer(layer.ffnB1, offset: 0, index: 1)
                        enc.setBuffer(bufHalfAct!, offset: 0, index: 2)
                        var c32 = UInt32(ffnCount)
                        var d32 = UInt32(LSEENDConstants.decFFNDim)
                        enc.setBytes(&c32, length: 4, index: 3)
                        enc.setBytes(&d32, length: 4, index: 4)
                        enc.dispatchThreadgroups(MTLSize(width: (ffnCount + 255) / 256, height: 1, depth: 1), threadsPerThreadgroup: MTLSize(width: 256, height: 1, depth: 1))
                        enc.endEncoding()
                    }
                    try encodeGEMM(commandBuffer: cmdBuf, m: decRows, n: d, k: LSEENDConstants.decFFNDim, aFP32: bufBig1, aAlreadyHalf: true, bWeight: layer.ffnW2, cFP32: bufDecSub)
                }
                try encodeResBiasPostLN(commandBuffer: cmdBuf, res: bufDecX, sub: bufDecSub, subBias: layer.ffnB2, gamma: layer.norm22W, beta: layer.norm22B, rows: decRows)
            }

            // 7. Attractor L2Norm + Logits
            do {
                let enc = try requireEncoder(cmdBuf, "attractor_logits")
                enc.setComputePipelineState(pAttractorLogits)
                enc.setBuffer(bufDecX, offset: 0, index: 0)
                enc.setBuffer(bufX19, offset: 0, index: 1)
                enc.setBuffer(bufDecIndices, offset: 0, index: 2)
                enc.setBuffer(bufLogits, offset: 0, index: 3)
                enc.dispatchThreadgroups(MTLSize(width: Td * slots, height: 1, depth: 1), threadsPerThreadgroup: MTLSize(width: 64, height: 1, depth: 1))
                enc.endEncoding()
            }
        }

        cmdBuf.commit()
        cmdBuf.waitUntilCompleted()
        if cmdBuf.status != .completed || cmdBuf.error != nil {
            throw LSEENDNativeError.metalUnavailable(
                "Metal command buffer failed (status=\(cmdBuf.status.rawValue), error=\(String(describing: cmdBuf.error)))"
            )
        }
        memcpy(logitsOut, bufLogits.contents(), T * slots * 4)
    }
}
