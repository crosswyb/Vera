import Accelerate
import AVFoundation
import Darwin
import Foundation

struct SpeechPCM {
    static let rate = 16_000
    let format = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: Double(rate), channels: 1, interleaved: false)!
    private let converter = PCMConverter()
    private let scratch = ScratchMonoBuffer()

    /// Single-consumer scratch mono Float32 format + buffer reused across `samples(_:)` calls.
    /// Never escapes `samples(_:)` because `PCMConverter.convert` consumes input synchronously.
    private final class ScratchMonoBuffer {
        private var format: AVAudioFormat?
        private var buffer: AVAudioPCMBuffer?

        func acquire(sampleRate: Double, frameLength: AVAudioFrameCount) -> AVAudioPCMBuffer? {
            let monoFormat: AVAudioFormat
            if let cached = format, cached.sampleRate == sampleRate {
                monoFormat = cached
            } else {
                guard let created = AVAudioFormat(standardFormatWithSampleRate: sampleRate, channels: 1) else {
                    return nil
                }
                format = created
                buffer = nil
                monoFormat = created
            }
            if let existing = buffer, existing.frameCapacity >= frameLength {
                existing.frameLength = frameLength
                return existing
            }
            let capacity = max(frameLength, 4096)
            guard let created = AVAudioPCMBuffer(pcmFormat: monoFormat, frameCapacity: capacity) else {
                return nil
            }
            created.frameLength = frameLength
            buffer = created
            return created
        }
    }

    func samples(_ input: AVAudioPCMBuffer) throws -> [Int16] {
        let mono: AVAudioPCMBuffer
        let channels = Int(input.format.channelCount)
        if channels == 1 {
            mono = input
        } else {
            // Decode file input as Float32. Explicitly include all channels,
            // since some services only read the left side of stereo WAVs.
            guard channels > 0,
                  let floatSamples = input.floatChannelData,
                  let mixed = scratch.acquire(sampleRate: input.format.sampleRate, frameLength: input.frameLength),
                  let output = mixed.floatChannelData?[0] else {
                throw AudioCoreError.conversionFailed
            }
            let frameCount = Int(input.frameLength)
            if frameCount > 0 {
                let n = vDSP_Length(frameCount)
                let isInterleaved = input.format.isInterleaved
                if channels == 2 {
                    var half: Float = 0.5
                    if isInterleaved {
                        let base = floatSamples[0]
                        vDSP_vasm(base, 2, base.advanced(by: 1), 2, &half, output, 1, n)
                    } else {
                        vDSP_vasm(floatSamples[0], 1, floatSamples[1], 1, &half, output, 1, n)
                    }
                } else {
                    var denom = Float(channels)
                    if isInterleaved {
                        let base = floatSamples[0]
                        let stride = vDSP_Stride(channels)
                        vDSP_vadd(base, stride, base.advanced(by: 1), stride, output, 1, n)
                        for channel in 2..<channels {
                            vDSP_vadd(output, 1, base.advanced(by: channel), stride, output, 1, n)
                        }
                    } else {
                        vDSP_vadd(floatSamples[0], 1, floatSamples[1], 1, output, 1, n)
                        for channel in 2..<channels {
                            vDSP_vadd(output, 1, floatSamples[channel], 1, output, 1, n)
                        }
                    }
                    vDSP_vsdiv(output, 1, &denom, output, 1, n)
                }
            }
            mono = mixed
        }
        guard let converted = converter.convert(mono, to: format, allowEmpty: true), let samples = converted.int16ChannelData?[0] else {
            throw AudioCoreError.conversionFailed
        }
        return Array(UnsafeBufferPointer(start: samples, count: Int(converted.frameLength)))
    }

    func drain() throws -> [Int16] {
        var samples: [Int16] = []
        try converter.drain { output in
            if let channel = output.int16ChannelData?[0] {
                samples.append(contentsOf: UnsafeBufferPointer(start: channel, count: Int(output.frameLength)))
            }
        }
        return samples
    }

    static func bytes(_ samples: [Int16]) -> Data {
        // AudioCore is supported on little-endian Apple Silicon.
        samples.withUnsafeBytes { Data($0) }
    }

    static func wav(_ samples: [Int16]) -> Data {
        var data = Data("RIFF".utf8)
        func append<T: FixedWidthInteger>(_ value: T) {
            var littleEndian = value.littleEndian
            withUnsafeBytes(of: &littleEndian) { data.append(contentsOf: $0) }
        }
        let bytes = UInt32(samples.count * 2)
        append(bytes + 36)
        data.append(contentsOf: "WAVEfmt ".utf8)
        append(UInt32(16))
        append(UInt16(1))
        append(UInt16(1))
        append(UInt32(rate))
        append(UInt32(rate * 2))
        append(UInt16(2))
        append(UInt16(16))
        data.append(contentsOf: "data".utf8)
        append(bytes)
        data.append(Self.bytes(samples))
        return data
    }
}

/// Consumes a bounded decoded stream. Boundaries use PCM frames, so adjacent
/// requests cover exactly adjacent ranges without depending on vendor timing.
struct CloudAudioChunker {
    let earliest: Int
    let latest: Int
    let pause: Int
    private let expectedFrames: Int?
    private let tailWindow: Int
    private var samples: [Int16] = []
    private var quietFrames = 0
    private(set) var sentFrames = 0

    init(rate: Int = SpeechPCM.rate, minimumSeconds: Int = 20, maximumSeconds: Int = 60,
         expectedFrames: Int? = nil) {
        earliest = minimumSeconds * rate
        latest = maximumSeconds * rate
        pause = rate * 8 / 10
        self.expectedFrames = expectedFrames
        tailWindow = rate * 2
    }

    mutating func next(_ buffer: [Int16], from offset: inout Int) -> [Int16]? {
        let start = offset
        while offset < buffer.count {
            let quiet = abs(Int(buffer[offset])) < 160
            quietFrames = quiet ? quietFrames + 1 : 0
            offset += 1
            let count = samples.count + offset - start
            if count >= latest || (count >= earliest && quietFrames >= pause) {
                // Keep a short tail with the previous audio. DashScope can
                // reject an isolated tail even though the preceding slice worked.
                if let expectedFrames, abs(expectedFrames - sentFrames - count) <= tailWindow { continue }
                samples.append(contentsOf: buffer[start..<offset])
                return finish()
            }
        }
        samples.append(contentsOf: buffer[start..<offset])
        return nil
    }

    mutating func finish() -> [Int16]? {
        guard !samples.isEmpty else { return nil }
        let chunk = samples
        sentFrames += chunk.count
        samples = []
        quietFrames = 0
        return chunk
    }
}

/// Single-pass strict RFC-8259 JSON object validator and targeted field extractor for
/// cloud ASR responses. Validates the entire payload (including large metadata arrays/objects
/// such as DashScope sentence/word timings) without allocating intermediate dictionaries or
/// strings for ignored fields.
private struct StrictCloudFileJSONParser {
    struct Result {
        var outputText: String?
        var text: String?
        var code: String?
        var message: String?
        var errorCode: String?
        var error: String?
        var errorMessage: String?
        var errorDescription: String?
    }

    private static let maxNestingDepth = 512

    private let base: UnsafePointer<UInt8>
    private let count: Int
    private let alreadyValidatedUTF8: Bool
    private var pos: Int = 0

    static func parse(_ data: Data, strictCoreFields: Bool, alreadyValidatedUTF8: Bool = false) -> Result? {
        data.withUnsafeBytes { raw in
            guard let ptr = raw.bindMemory(to: UInt8.self).baseAddress else { return nil }
            var parser = StrictCloudFileJSONParser(
                base: ptr,
                count: raw.count,
                alreadyValidatedUTF8: alreadyValidatedUTF8
            )
            return parser.parseRoot(strictCoreFields: strictCoreFields)
        }
    }

    private mutating func parseRoot(strictCoreFields: Bool) -> Result? {
        skipWhitespace()
        guard pos < count, base[pos] == 0x7B else { return nil } // '{'
        pos += 1
        var result = Result()
        skipWhitespace()
        if pos < count, base[pos] == 0x7D { // '}'
            pos += 1
            skipWhitespace()
            return pos == count ? result : nil
        }
        while true {
            skipWhitespace()
            guard let key = parseObjectKey() else { return nil }
            skipWhitespace()
            guard pos < count, base[pos] == 0x3A else { return nil } // ':'
            pos += 1
            skipWhitespace()

            switch key {
            case .output:
                if strictCoreFields {
                    if pos < count, base[pos] == 0x6E { // 'n' -> null
                        guard consumeLiteral(0x6E, 0x75, 0x6C, 0x6C) else { return nil }
                        result.outputText = nil
                    } else if pos < count, base[pos] == 0x7B { // '{'
                        guard let extracted = parseOutputObject() else { return nil }
                        result.outputText = extracted
                    } else {
                        return nil
                    }
                } else {
                    guard skipValue(depth: 1) else { return nil }
                }
            case .text:
                if strictCoreFields {
                    guard parseOptionalStrictString(into: &result.text) else { return nil }
                } else {
                    guard skipValue(depth: 1) else { return nil }
                }
            case .code:
                if strictCoreFields {
                    guard parseOptionalStrictString(into: &result.code) else { return nil }
                } else {
                    guard parseOptionalLenientString(into: &result.code, depth: 1) else { return nil }
                }
            case .message:
                if strictCoreFields {
                    guard parseOptionalStrictString(into: &result.message) else { return nil }
                } else {
                    guard parseOptionalLenientString(into: &result.message, depth: 1) else { return nil }
                }
            case .errorCode:
                guard parseOptionalLenientString(into: &result.errorCode, depth: 1) else { return nil }
            case .error:
                guard parseOptionalLenientString(into: &result.error, depth: 1) else { return nil }
            case .errorMessage:
                guard parseOptionalLenientString(into: &result.errorMessage, depth: 1) else { return nil }
            case .errorDescription:
                guard parseOptionalLenientString(into: &result.errorDescription, depth: 1) else { return nil }
            case .other:
                guard skipValue(depth: 1) else { return nil }
            }

            skipWhitespace()
            guard pos < count else { return nil }
            let sep = base[pos]
            pos += 1
            if sep == 0x7D { break } // '}'
            guard sep == 0x2C else { return nil } // ','
        }
        skipWhitespace()
        return pos == count ? result : nil
    }

    private enum RootKey {
        case output, text, code, message, errorCode, error, errorMessage, errorDescription, other
    }

    private mutating func parseOutputObject() -> String?? {
        guard pos < count, base[pos] == 0x7B else { return nil }
        pos += 1
        var extracted: String?
        skipWhitespace()
        if pos < count, base[pos] == 0x7D {
            pos += 1
            return .some(extracted)
        }
        while true {
            skipWhitespace()
            guard let isText = parseOutputKey() else { return nil }
            skipWhitespace()
            guard pos < count, base[pos] == 0x3A else { return nil }
            pos += 1
            skipWhitespace()
            if isText {
                guard parseOptionalStrictString(into: &extracted) else { return nil }
            } else {
                guard skipValue(depth: 2) else { return nil }
            }
            skipWhitespace()
            guard pos < count else { return nil }
            let sep = base[pos]
            pos += 1
            if sep == 0x7D { break }
            guard sep == 0x2C else { return nil }
        }
        return .some(extracted)
    }

    private mutating func parseOptionalStrictString(into destination: inout String?) -> Bool {
        guard pos < count else { return false }
        if base[pos] == 0x6E { // 'n' -> null
            guard consumeLiteral(0x6E, 0x75, 0x6C, 0x6C) else { return false }
            destination = nil
            return true
        }
        guard let decoded = parseString() else { return false }
        destination = decoded
        return true
    }

    private mutating func parseOptionalLenientString(into destination: inout String?, depth: Int) -> Bool {
        guard pos < count else { return false }
        if base[pos] == 0x22 { // '"'
            guard let decoded = parseString() else { return false }
            destination = decoded
            return true
        }
        destination = nil
        return skipValue(depth: depth)
    }

    private mutating func parseObjectKey() -> RootKey? {
        guard pos < count, base[pos] == 0x22 else { return nil }
        let start = pos + 1
        var cur = start
        var hasEscape = false
        while cur < count {
            let b = base[cur]
            if b == 0x22 { break }
            if b == 0x5C { hasEscape = true; break }
            if b < 0x20 { return nil }
            cur += 1
        }
        if !hasEscape {
            guard cur < count else { return nil }
            let len = cur - start
            guard CloudFileResponse.isValidUTF8(base.advanced(by: start), count: len) else { return nil }
            pos = cur + 1
            return Self.matchRootKey(base.advanced(by: start), count: len)
        }
        guard let decoded = parseString() else { return nil }
        switch decoded {
        case "output": return .output
        case "text": return .text
        case "code": return .code
        case "message": return .message
        case "error_code": return .errorCode
        case "error": return .error
        case "error_message": return .errorMessage
        case "error_description": return .errorDescription
        default: return .other
        }
    }

    private mutating func parseOutputKey() -> Bool? {
        guard pos < count, base[pos] == 0x22 else { return nil }
        let start = pos + 1
        var cur = start
        var hasEscape = false
        while cur < count {
            let b = base[cur]
            if b == 0x22 { break }
            if b == 0x5C { hasEscape = true; break }
            if b < 0x20 { return nil }
            cur += 1
        }
        if !hasEscape {
            guard cur < count else { return nil }
            let len = cur - start
            guard CloudFileResponse.isValidUTF8(base.advanced(by: start), count: len) else { return nil }
            pos = cur + 1
            return len == 4
                && base[start] == 0x74 && base[start + 1] == 0x65
                && base[start + 2] == 0x78 && base[start + 3] == 0x74
        }
        guard let decoded = parseString() else { return nil }
        return decoded == "text"
    }

    @inline(__always)
    private static func matchRootKey(_ ptr: UnsafePointer<UInt8>, count len: Int) -> RootKey {
        switch len {
        case 4:
            if ptr[0] == 0x74 && ptr[1] == 0x65 && ptr[2] == 0x78 && ptr[3] == 0x74 { return .text }
            if ptr[0] == 0x63 && ptr[1] == 0x6F && ptr[2] == 0x64 && ptr[3] == 0x65 { return .code }
        case 5:
            if Darwin.memcmp(ptr, "error", 5) == 0 { return .error }
        case 6:
            if Darwin.memcmp(ptr, "output", 6) == 0 { return .output }
        case 7:
            if Darwin.memcmp(ptr, "message", 7) == 0 { return .message }
        case 10:
            if Darwin.memcmp(ptr, "error_code", 10) == 0 { return .errorCode }
        case 13:
            if Darwin.memcmp(ptr, "error_message", 13) == 0 { return .errorMessage }
        case 17:
            if Darwin.memcmp(ptr, "error_description", 17) == 0 { return .errorDescription }
        default:
            break
        }
        return .other
    }

    @inline(__always)
    private mutating func skipWhitespace() {
        while pos < count {
            let b = base[pos]
            if b == 0x20 || b == 0x09 || b == 0x0A || b == 0x0D {
                pos += 1
            } else {
                return
            }
        }
    }

    @inline(__always)
    private mutating func consumeLiteral(_ b0: UInt8, _ b1: UInt8, _ b2: UInt8, _ b3: UInt8) -> Bool {
        guard pos + 4 <= count,
              base[pos] == b0, base[pos + 1] == b1, base[pos + 2] == b2, base[pos + 3] == b3 else {
            return false
        }
        pos += 4
        return true
    }

    @inline(__always)
    private mutating func consumeFalse() -> Bool {
        guard pos + 5 <= count,
              base[pos] == 0x66, base[pos + 1] == 0x61, base[pos + 2] == 0x6C,
              base[pos + 3] == 0x73, base[pos + 4] == 0x65 else {
            return false
        }
        pos += 5
        return true
    }

    private mutating func skipValue(depth: Int) -> Bool {
        guard depth <= Self.maxNestingDepth, pos < count else { return false }
        switch base[pos] {
        case 0x22: // '"'
            return skipString()
        case 0x7B: // '{'
            pos += 1
            skipWhitespace()
            if pos < count, base[pos] == 0x7D {
                pos += 1
                return true
            }
            while true {
                skipWhitespace()
                guard skipString() else { return false }
                skipWhitespace()
                guard pos < count, base[pos] == 0x3A else { return false }
                pos += 1
                skipWhitespace()
                guard skipValue(depth: depth + 1) else { return false }
                skipWhitespace()
                guard pos < count else { return false }
                let sep = base[pos]
                pos += 1
                if sep == 0x7D { return true }
                guard sep == 0x2C else { return false }
            }
        case 0x5B: // '['
            pos += 1
            skipWhitespace()
            if pos < count, base[pos] == 0x5D {
                pos += 1
                return true
            }
            while true {
                skipWhitespace()
                guard skipValue(depth: depth + 1) else { return false }
                skipWhitespace()
                guard pos < count else { return false }
                let sep = base[pos]
                pos += 1
                if sep == 0x5D { return true }
                guard sep == 0x2C else { return false }
            }
        case 0x74: // 't'
            return consumeLiteral(0x74, 0x72, 0x75, 0x65)
        case 0x66: // 'f'
            return consumeFalse()
        case 0x6E: // 'n'
            return consumeLiteral(0x6E, 0x75, 0x6C, 0x6C)
        case 0x2D, 0x30...0x39: // '-' or '0'..'9'
            return skipNumber()
        default:
            return false
        }
    }

    private mutating func skipNumber() -> Bool {
        if pos < count, base[pos] == 0x2D { pos += 1 }
        guard pos < count else { return false }
        if base[pos] == 0x30 {
            pos += 1
        } else if base[pos] >= 0x31 && base[pos] <= 0x39 {
            pos += 1
            while pos < count, base[pos] >= 0x30 && base[pos] <= 0x39 { pos += 1 }
        } else {
            return false
        }
        if pos < count, base[pos] == 0x2E { // '.'
            pos += 1
            guard pos < count, base[pos] >= 0x30 && base[pos] <= 0x39 else { return false }
            pos += 1
            while pos < count, base[pos] >= 0x30 && base[pos] <= 0x39 { pos += 1 }
        }
        if pos < count, base[pos] == 0x65 || base[pos] == 0x45 { // 'e' / 'E'
            pos += 1
            if pos < count, base[pos] == 0x2B || base[pos] == 0x2D { pos += 1 }
            guard pos < count, base[pos] >= 0x30 && base[pos] <= 0x39 else { return false }
            pos += 1
            while pos < count, base[pos] >= 0x30 && base[pos] <= 0x39 { pos += 1 }
        }
        return true
    }

    private static func isValidUnescapedJSONSpan(
        _ ptr: UnsafePointer<UInt8>,
        count len: Int,
        skipUTF8Check: Bool
    ) -> Bool {
        var i = 0
        let raw = UnsafeRawPointer(ptr)
        var sawNonASCII = false
        while i + 8 <= len {
            let word = raw.loadUnaligned(fromByteOffset: i, as: UInt64.self)
            if (word & 0x8080_8080_8080_8080) == 0 {
                // Every byte is < 0x80; subtracting 0x20 sets bit 7 iff any byte is < 0x20.
                if ((word &- 0x2020_2020_2020_2020) & 0x8080_8080_8080_8080) != 0 {
                    return false
                }
            } else {
                sawNonASCII = true
                for j in 0..<8 where ptr[i + j] < 0x20 { return false }
            }
            i += 8
        }
        while i < len {
            let b = ptr[i]
            if b < 0x20 { return false }
            if b >= 0x80 { sawNonASCII = true }
            i += 1
        }
        if sawNonASCII && !skipUTF8Check {
            return CloudFileResponse.isValidUTF8(ptr, count: len)
        }
        return true
    }

    private mutating func skipString() -> Bool {
        guard pos < count, base[pos] == 0x22 else { return false }
        pos += 1
        while pos < count {
            let remaining = count - pos
            let startPtr = base.advanced(by: pos)
            guard let quotePtr = Darwin.memchr(startPtr, 0x22, remaining) else { return false }
            let rawStart = UnsafeRawPointer(startPtr)
            let quoteOffset = UnsafeRawPointer(quotePtr) - rawStart
            let escPtr = quoteOffset > 0 ? Darwin.memchr(startPtr, 0x5C, quoteOffset) : nil
            let spanLen = escPtr.map { UnsafeRawPointer($0) - rawStart } ?? quoteOffset
            if spanLen > 0 {
                guard Self.isValidUnescapedJSONSpan(startPtr, count: spanLen, skipUTF8Check: alreadyValidatedUTF8) else {
                    return false
                }
            }
            if escPtr != nil {
                pos += spanLen
                guard consumeEscapeSequence(appendingTo: nil) else { return false }
                continue
            }
            pos += quoteOffset + 1
            return true
        }
        return false
    }

    private mutating func parseString() -> String? {
        guard pos < count, base[pos] == 0x22 else { return nil }
        pos += 1
        let start = pos
        var hasEscape = false
        var sawNonASCII = false
        while pos < count {
            let b = base[pos]
            if b == 0x22 {
                let len = pos - start
                if sawNonASCII, !CloudFileResponse.isValidUTF8(base.advanced(by: start), count: len) {
                    return nil
                }
                let result = String(decoding: UnsafeBufferPointer(start: base.advanced(by: start), count: len), as: UTF8.self)
                pos += 1
                return result
            }
            if b == 0x5C {
                hasEscape = true
                break
            }
            if b < 0x20 { return nil }
            if b >= 0x80 { sawNonASCII = true }
            pos += 1
        }
        guard hasEscape else { return nil }

        var out: [UInt8] = []
        let initialLen = pos - start
        if sawNonASCII, !CloudFileResponse.isValidUTF8(base.advanced(by: start), count: initialLen) {
            return nil
        }
        out.reserveCapacity(initialLen + 16)
        if initialLen > 0 {
            out.append(contentsOf: UnsafeBufferPointer(start: base.advanced(by: start), count: initialLen))
        }
        var spanStart = pos
        sawNonASCII = false
        while pos < count {
            let b = base[pos]
            if b == 0x22 {
                let tailLen = pos - spanStart
                if tailLen > 0 {
                    if sawNonASCII, !CloudFileResponse.isValidUTF8(base.advanced(by: spanStart), count: tailLen) {
                        return nil
                    }
                    out.append(contentsOf: UnsafeBufferPointer(start: base.advanced(by: spanStart), count: tailLen))
                }
                pos += 1
                return String(decoding: out, as: UTF8.self)
            }
            if b == 0x5C {
                let segLen = pos - spanStart
                if segLen > 0 {
                    if sawNonASCII {
                        guard CloudFileResponse.isValidUTF8(base.advanced(by: spanStart), count: segLen) else {
                            return nil
                        }
                        sawNonASCII = false
                    }
                    out.append(contentsOf: UnsafeBufferPointer(start: base.advanced(by: spanStart), count: segLen))
                }
                guard consumeEscapeSequence(appendingTo: &out) else { return nil }
                spanStart = pos
                continue
            }
            if b < 0x20 { return nil }
            if b >= 0x80 { sawNonASCII = true }
            pos += 1
        }
        return nil
    }

    private mutating func consumeEscapeSequence(appendingTo out: UnsafeMutablePointer<[UInt8]>?) -> Bool {
        // Current byte at `pos` is '\\'
        pos += 1
        guard pos < count else { return false }
        let esc = base[pos]
        pos += 1
        switch esc {
        case 0x22: out?.pointee.append(0x22); return true // \"
        case 0x5C: out?.pointee.append(0x5C); return true // \\
        case 0x2F: out?.pointee.append(0x2F); return true // \/
        case 0x62: out?.pointee.append(0x08); return true // \b
        case 0x66: out?.pointee.append(0x0C); return true // \f
        case 0x6E: out?.pointee.append(0x0A); return true // \n
        case 0x72: out?.pointee.append(0x0D); return true // \r
        case 0x74: out?.pointee.append(0x09); return true // \t
        case 0x75: // \uXXXX
            guard let first = readHex4() else { return false }
            let scalarValue: UInt32
            if first >= 0xD800 && first <= 0xDBFF {
                guard pos + 2 <= count, base[pos] == 0x5C, base[pos + 1] == 0x75 else { return false }
                pos += 2
                guard let second = readHex4(), second >= 0xDC00 && second <= 0xDFFF else { return false }
                scalarValue = 0x10000 + ((UInt32(first) - 0xD800) << 10) + (UInt32(second) - 0xDC00)
            } else if first >= 0xDC00 && first <= 0xDFFF {
                return false
            } else {
                scalarValue = UInt32(first)
            }
            guard let scalar = UnicodeScalar(scalarValue) else { return false }
            if let out {
                for u in scalar.utf8 { out.pointee.append(u) }
            }
            return true
        default:
            return false
        }
    }

    @inline(__always)
    private mutating func readHex4() -> UInt16? {
        guard pos + 4 <= count else { return nil }
        var value: UInt16 = 0
        for i in 0..<4 {
            let b = base[pos + i]
            let digit: UInt16
            if b >= 0x30 && b <= 0x39 { digit = UInt16(b - 0x30) }
            else if b >= 0x41 && b <= 0x46 { digit = UInt16(b - 0x41 + 10) }
            else if b >= 0x61 && b <= 0x66 { digit = UInt16(b - 0x61 + 10) }
            else { return nil }
            value = (value << 4) | digit
        }
        pos += 4
        return value
    }
}

struct CloudFileRequest {
    static func providerError(from data: Data) -> CloudSpeechError? {
        guard let parsed = StrictCloudFileJSONParser.parse(data, strictCoreFields: false) else { return nil }
        let code = parsed.code ?? parsed.errorCode ?? parsed.error ?? ""
        let message = parsed.message ?? parsed.errorMessage ?? parsed.errorDescription ?? ""
        guard !code.isEmpty || !message.isEmpty else { return nil }
        return .providerFailure(code: code, message: message)
    }

    static func build(config: SpeechSessionConfig, pcm: [Int16]) throws -> URLRequest {
        // DashScope Flash permits five minutes. Keep inline WAV/base64 below
        // the stricter 10 MB input limit, including older qwen3-asr variants.
        let maximumSeconds = config.provider == "dashscope" ? 180 : 120
        guard !pcm.isEmpty, pcm.count <= maximumSeconds * SpeechPCM.rate else { throw CloudSpeechError.invalidAudio }
        let wav = SpeechPCM.wav(pcm)
        var request = try config.request(kind: "file")
        request.httpMethod = "POST"
        if config.provider == "deepseek" {
            guard wav.count <= 8 * 1024 * 1024 else {
                throw CloudSpeechError.invalidAudio
            }
            let boundary = "ZSJH-" + UUID().uuidString
            request.setValue("multipart/form-data; boundary=\(boundary)", forHTTPHeaderField: "Content-Type")
            // Use a constant filename so the user’s local path is never transmitted.
            var body = Data("--\(boundary)\r\nContent-Disposition: form-data; name=\"file\"; filename=\"segment.wav\"\r\nContent-Type: audio/wav\r\n\r\n".utf8)
            body.append(wav)
            body.append(contentsOf: "\r\n--\(boundary)--\r\n".utf8)
            request.httpBody = body
        } else {
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.setValue("enable", forHTTPHeaderField: "X-DashScope-SSE")
            let content = ["type": "input_audio", "input_audio": ["data": "data:audio/wav;base64," + wav.base64EncodedString()]] as [String: Any]
            let body = try JSONSerialization.data(withJSONObject: [
                "model": config.model,
                "input": ["messages": [["role": "user", "content": [content]]]],
                "parameters": ["format": "wav", "sample_rate": "16000"],
            ])
            guard body.count <= 10_000_000 else { throw CloudSpeechError.invalidAudio }
            request.httpBody = body
        }
        return request
    }

    static func text(from data: Data, provider: String) throws -> String {
        var decoder = CloudFileResponse(provider: provider)
        try decoder.append(data)
        return try decoder.finish()
    }
}

/// DashScope repeats cumulative text and sentence metadata in each SSE event.
/// Bound one event and the final text, never the sum of the entire stream.
struct CloudFileResponse {
    static let maximumEventBytes = 2 * 1024 * 1024
    static let maximumTextBytes = 2 * 1024 * 1024

    private enum Format { case unknown, json, events }
    private let provider: String
    private var format = Format.unknown
    private var buffer = Data()
    private var eventData = Data()
    private var eventBytes = 0
    private var afterCR = false
    private var done = false
    private var latest: String?

    init(provider: String) { self.provider = provider }

    mutating func append(_ byte: UInt8) throws {
        var single = byte
        try withUnsafePointer(to: &single) { ptr in
            try appendBuffer(base: ptr, count: 1)
        }
    }

    mutating func append(_ chunk: Data) throws {
        guard !chunk.isEmpty else { return }
        try chunk.withUnsafeBytes { raw in
            guard let base = raw.bindMemory(to: UInt8.self).baseAddress else { return }
            try appendBuffer(base: base, count: raw.count)
        }
    }

    private mutating func appendBuffer(base: UnsafePointer<UInt8>, count: Int) throws {
        var pos = 0
        while format == .unknown && pos < count {
            let byte = base[pos]
            pos += 1
            if buffer.isEmpty && (byte == 9 || byte == 10 || byte == 13 || byte == 32) { continue }
            buffer.append(byte)
            // A UTF-8 BOM can itself span network reads.
            if buffer.first == 0xEF && buffer.count < 3 { continue }
            if buffer.count == 3 && buffer[0] == 0xEF && buffer[1] == 0xBB && buffer[2] == 0xBF {
                buffer.removeAll(keepingCapacity: true)
                continue
            }
            if buffer.first == 0x7B || buffer.first == 0x5B {
                format = .json
            } else {
                format = .events
                var prefix = Data()
                swap(&prefix, &buffer)
                try prefix.withUnsafeBytes { raw in
                    guard let pBase = raw.bindMemory(to: UInt8.self).baseAddress else { return }
                    try appendEventBytes(base: pBase, count: raw.count)
                }
            }
        }
        guard pos < count else { return }
        let remaining = count - pos
        let ptr = base.advanced(by: pos)
        switch format {
        case .unknown:
            return
        case .json:
            guard buffer.count + remaining <= Self.maximumEventBytes else { throw CloudSpeechError.responseTooLarge }
            buffer.append(ptr, count: remaining)
        case .events:
            try appendEventBytes(base: ptr, count: remaining)
        }
    }

    mutating func finish() throws -> String {
        switch format {
        case .json: try decode(buffer, validatedUTF8: false)
        case .events:
            // An unfinished event cannot acknowledge an audio chunk, even if
            // earlier cumulative text was valid. Keep its resume point intact.
            guard buffer.isEmpty && eventData.isEmpty else { throw CloudSpeechError.invalidResponse }
        case .unknown: throw CloudSpeechError.invalidResponse
        }
        guard let latest else { throw CloudSpeechError.invalidResponse }
        return latest.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private mutating func appendEventBytes(base: UnsafePointer<UInt8>, count: Int) throws {
        var pos = 0
        while pos < count {
            if afterCR {
                afterCR = false
                if base[pos] == 10 {
                    pos += 1
                    continue
                }
            }
            let remaining = count - pos
            let startPtr = base.advanced(by: pos)
            let rawStart = UnsafeRawPointer(startPtr)
            let lfPtr = Darwin.memchr(startPtr, 10, remaining)
            let scanLen = lfPtr.map { UnsafeRawPointer($0) - rawStart } ?? remaining
            let crPtr = scanLen > 0 ? Darwin.memchr(startPtr, 13, scanLen) : nil

            if let crPtr {
                let crOffset = UnsafeRawPointer(crPtr) - rawStart
                if lfPtr != nil && crOffset == scanLen - 1 {
                    try consumeLineSegment(startPtr, count: crOffset)
                    pos += scanLen + 1
                    afterCR = false
                } else {
                    try consumeLineSegment(startPtr, count: crOffset)
                    pos += crOffset + 1
                    afterCR = true
                }
            } else if lfPtr != nil {
                try consumeLineSegment(startPtr, count: scanLen)
                pos += scanLen + 1
            } else {
                guard eventBytes + remaining <= Self.maximumEventBytes else {
                    throw CloudSpeechError.responseTooLarge
                }
                eventBytes += remaining
                buffer.append(startPtr, count: remaining)
                return
            }
        }
    }

    private mutating func consumeLineSegment(_ ptr: UnsafePointer<UInt8>, count len: Int) throws {
        if len > 0 {
            guard eventBytes + len <= Self.maximumEventBytes else { throw CloudSpeechError.responseTooLarge }
            eventBytes += len
        }
        if buffer.isEmpty {
            try finishLine(base: ptr, count: len)
        } else {
            if len > 0 { buffer.append(ptr, count: len) }
            var line = Data()
            swap(&line, &buffer)
            defer {
                line.removeAll(keepingCapacity: true)
                swap(&buffer, &line)
            }
            try line.withUnsafeBytes { raw in
                guard let lineBase = raw.bindMemory(to: UInt8.self).baseAddress else {
                    try finishLine(base: ptr, count: 0)
                    return
                }
                try finishLine(base: lineBase, count: raw.count)
            }
        }
    }

    private mutating func finishLine(base: UnsafePointer<UInt8>, count len: Int) throws {
        if len == 0 {
            if !eventData.isEmpty {
                guard !done else { throw CloudSpeechError.invalidResponse }
                if Self.isDoneSentinel(eventData) {
                    done = true
                } else {
                    try decode(eventData, validatedUTF8: true)
                }
                eventData.removeAll(keepingCapacity: true)
            }
            eventBytes = 0
            return
        }
        guard Self.isValidUTF8(base, count: len) else { throw CloudSpeechError.invalidResponse }
        guard len >= 4,
              base[0] == 0x64, base[1] == 0x61, base[2] == 0x74, base[3] == 0x61 else { return }
        let valueStart: Int
        if len == 4 {
            valueStart = 4
        } else if base[4] == 0x3A { // ':'
            valueStart = (len > 5 && base[5] == 0x20) ? 6 : 5
        } else {
            return
        }
        let valueLen = len - valueStart
        let separatorBytes = eventData.isEmpty ? 0 : 1
        guard eventData.count + separatorBytes + valueLen <= Self.maximumEventBytes else {
            throw CloudSpeechError.responseTooLarge
        }
        if separatorBytes == 1 { eventData.append(10) }
        if valueLen > 0 { eventData.append(base.advanced(by: valueStart), count: valueLen) }
    }

    @inline(__always)
    private static func isDoneSentinel(_ data: Data) -> Bool {
        guard data.count == 6 else { return false }
        return data.withUnsafeBytes { raw in
            guard let p = raw.bindMemory(to: UInt8.self).baseAddress else { return false }
            return p[0] == 0x5B && p[1] == 0x44 && p[2] == 0x4F && p[3] == 0x4E && p[4] == 0x45 && p[5] == 0x5D
        }
    }

    /// Strict RFC-3629 UTF-8 validator with 8-byte ASCII fast path (zero allocation).
    static func isValidUTF8(_ base: UnsafePointer<UInt8>, count: Int) -> Bool {
        var i = 0
        let raw = UnsafeRawPointer(base)
        while i + 8 <= count {
            let word = raw.loadUnaligned(fromByteOffset: i, as: UInt64.self)
            if (word & 0x8080_8080_8080_8080) == 0 {
                i += 8
                continue
            }
            break
        }
        while i < count {
            let b0 = base[i]
            if b0 < 0x80 {
                i += 1
                if i + 8 <= count {
                    while i + 8 <= count {
                        let word = raw.loadUnaligned(fromByteOffset: i, as: UInt64.self)
                        if (word & 0x8080_8080_8080_8080) == 0 {
                            i += 8
                            continue
                        }
                        break
                    }
                }
            } else if b0 >= 0xC2 && b0 <= 0xDF {
                guard i + 1 < count, (base[i + 1] & 0xC0) == 0x80 else { return false }
                i += 2
            } else if b0 >= 0xE0 && b0 <= 0xEF {
                guard i + 2 < count else { return false }
                let b1 = base[i + 1]
                let b2 = base[i + 2]
                guard (b2 & 0xC0) == 0x80 else { return false }
                if b0 == 0xE0 {
                    guard b1 >= 0xA0 && b1 <= 0xBF else { return false }
                } else if b0 == 0xED {
                    guard b1 >= 0x80 && b1 <= 0x9F else { return false }
                } else {
                    guard (b1 & 0xC0) == 0x80 else { return false }
                }
                i += 3
            } else if b0 >= 0xF0 && b0 <= 0xF4 {
                guard i + 3 < count else { return false }
                let b1 = base[i + 1]
                let b2 = base[i + 2]
                let b3 = base[i + 3]
                guard (b2 & 0xC0) == 0x80, (b3 & 0xC0) == 0x80 else { return false }
                if b0 == 0xF0 {
                    guard b1 >= 0x90 && b1 <= 0xBF else { return false }
                } else if b0 == 0xF4 {
                    guard b1 >= 0x80 && b1 <= 0x8F else { return false }
                } else {
                    guard (b1 & 0xC0) == 0x80 else { return false }
                }
                i += 4
            } else {
                return false
            }
        }
        return true
    }

    private mutating func decode(_ payload: Data, validatedUTF8: Bool) throws {
        guard let parsed = StrictCloudFileJSONParser.parse(
            payload,
            strictCoreFields: true,
            alreadyValidatedUTF8: validatedUTF8
        ) else {
            throw CloudSpeechError.invalidResponse
        }
        if let code = parsed.code, !code.isEmpty {
            throw CloudSpeechError.classifiedProviderFailure(code: code, message: parsed.message ?? "")
        }
        let fallbackCode = parsed.code ?? parsed.errorCode ?? parsed.error ?? ""
        let fallbackMessage = parsed.message ?? parsed.errorMessage ?? parsed.errorDescription ?? ""
        if !fallbackCode.isEmpty || !fallbackMessage.isEmpty {
            throw CloudSpeechError.providerFailure(code: fallbackCode, message: fallbackMessage)
        }
        if let text = provider == "deepseek" ? parsed.text : parsed.outputText {
            guard text.utf8.count <= Self.maximumTextBytes else { throw CloudSpeechError.responseTooLarge }
            latest = text
        }
    }
}

/// Chunked per-task streaming HTTP receiver backed by `URLSessionDataDelegate`.
/// Processes incoming network chunks directly without per-byte `AsyncBytes` hops,
/// blocks all HTTP redirects, and cancels cleanly per task without leaking session delegates.
private final class CloudFileStreamDelegate: NSObject, URLSessionDataDelegate, @unchecked Sendable {
    private let lock = NSLock()
    private var decoder: CloudFileResponse
    private var failureBody = Data()
    private var httpResponse: HTTPURLResponse?
    private var isSuccessStatus = false
    private var terminated = false
    private var terminationError: Error?
    private weak var task: URLSessionDataTask?
    private var continuation: CheckedContinuation<(String, HTTPURLResponse), Error>?

    init(provider: String) {
        self.decoder = CloudFileResponse(provider: provider)
        super.init()
    }

    func makeTask(_ request: URLRequest, session: URLSession) -> URLSessionDataTask {
        let task = session.dataTask(with: request)
        task.delegate = self
        return task
    }

    func attach(
        task: URLSessionDataTask,
        continuation: CheckedContinuation<(String, HTTPURLResponse), Error>
    ) -> Bool {
        lock.lock()
        if terminated {
            let error = terminationError ?? CancellationError()
            lock.unlock()
            continuation.resume(throwing: error)
            return false
        }
        self.task = task
        self.continuation = continuation
        lock.unlock()
        return true
    }

    func cancel(error: Error) {
        lock.lock()
        guard !terminated else {
            lock.unlock()
            return
        }
        terminated = true
        terminationError = error
        let currentTask = task
        let cont = continuation
        task = nil
        continuation = nil
        lock.unlock()
        currentTask?.cancel()
        cont?.resume(throwing: error)
    }

    /// Credentials and audio stay on the approved endpoint. Follow no redirects.
    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }

    func urlSession(
        _ session: URLSession,
        dataTask: URLSessionDataTask,
        didReceive response: URLResponse,
        completionHandler: @escaping (URLSession.ResponseDisposition) -> Void
    ) {
        lock.lock()
        if terminated {
            lock.unlock()
            completionHandler(.cancel)
            return
        }
        guard let http = response as? HTTPURLResponse else {
            terminated = true
            let cont = continuation
            task = nil
            continuation = nil
            lock.unlock()
            completionHandler(.cancel)
            cont?.resume(throwing: CloudSpeechError.invalidResponse)
            return
        }
        if http.statusCode == 429 {
            terminated = true
            let cont = continuation
            task = nil
            continuation = nil
            lock.unlock()
            completionHandler(.cancel)
            cont?.resume(returning: ("", http))
            return
        }
        httpResponse = http
        isSuccessStatus = (200..<300).contains(http.statusCode)
        lock.unlock()
        completionHandler(.allow)
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        guard !data.isEmpty else { return }
        lock.lock()
        guard !terminated else {
            lock.unlock()
            return
        }
        if isSuccessStatus {
            do {
                try decoder.append(data)
                lock.unlock()
                return
            } catch {
                terminated = true
                let cont = continuation
                task = nil
                continuation = nil
                lock.unlock()
                dataTask.cancel()
                cont?.resume(throwing: error)
                return
            }
        } else {
            if failureBody.count + data.count > CloudFileResponse.maximumEventBytes {
                let status = httpResponse?.statusCode ?? 0
                terminated = true
                let cont = continuation
                task = nil
                continuation = nil
                lock.unlock()
                dataTask.cancel()
                cont?.resume(throwing: CloudSpeechError.http(status))
                return
            }
            failureBody.append(data)
            lock.unlock()
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        lock.lock()
        guard !terminated else {
            lock.unlock()
            return
        }
        terminated = true
        let cont = continuation
        let http = httpResponse
        let success = isSuccessStatus
        self.task = nil
        continuation = nil
        if let error {
            lock.unlock()
            cont?.resume(throwing: error)
            return
        }
        guard let http else {
            lock.unlock()
            cont?.resume(throwing: CloudSpeechError.invalidResponse)
            return
        }
        if !success {
            let body = failureBody
            failureBody.removeAll(keepingCapacity: false)
            lock.unlock()
            if let providerError = CloudFileRequest.providerError(from: body) {
                cont?.resume(throwing: providerError)
            } else {
                cont?.resume(throwing: CloudSpeechError.http(http.statusCode))
            }
            return
        }
        let result: Result<(String, HTTPURLResponse), Error>
        do {
            let text = try decoder.finish()
            result = .success((text, http))
        } catch {
            result = .failure(error)
        }
        lock.unlock()
        cont?.resume(with: result)
    }
}

@MainActor
final class CloudFileRecognition {
    typealias Transport = (URLRequest) async throws -> (Data, URLResponse)

    private let config: SpeechSessionConfig
    private let lease: SpeechLease?
    private let session: URLSession
    private let ownsSession: Bool
    private let transport: Transport?
    private let retryDelay: @Sendable (Int) -> Duration
    private var leaseHandler: UUID?
    private var activeStreams: [UUID: CloudFileStreamDelegate] = [:]
    private var cancelled = false

    init(config: SpeechSessionConfig, lease: SpeechLease?, requestSeconds: TimeInterval = 120,
         transport: Transport? = nil, session: URLSession? = nil,
         retryDelay: @escaping @Sendable (Int) -> Duration = { _ in .seconds(1) }) throws {
        _ = try config.request(kind: "file")
        try lease?.check()
        self.config = config
        self.lease = lease
        self.ownsSession = session == nil
        self.session = session ?? SpeechNetworkDelegate.ephemeral(requestSeconds: requestSeconds, resourceSeconds: requestSeconds)
        self.transport = transport
        self.retryDelay = retryDelay
        leaseHandler = lease?.onRevoke { [weak self] in self?.cancel() }
    }

    deinit {
        if ownsSession {
            session.invalidateAndCancel()
        }
    }

    func cancel() {
        cancelled = true
        let streams = activeStreams.values
        activeStreams.removeAll()
        for stream in streams {
            stream.cancel(error: CancellationError())
        }
        session.invalidateAndCancel()
    }

    func close() {
        lease?.removeHandler(leaseHandler)
        leaseHandler = nil
        cancel()
    }

    func transcribe(_ samples: [Int16]) async throws -> String {
        try check()
        let outgoing = try CloudFileRequest.build(config: config, pcm: samples)
        for attempt in 0...1 {
            try check()
            let response: HTTPURLResponse
            let text: String
            do { (text, response) = try await receive(outgoing) }
            catch {
                try check()
                // A file import can replay this chunk without publishing any
                // partial text. Keep the settings probe to a single transfer.
                if attempt == 0, config.provider == "dashscope", lease != nil,
                   let code = (error as? URLError)?.code,
                   code == .timedOut || code == .networkConnectionLost {
                    try await Task.sleep(for: retryDelay(attempt))
                    continue
                }
                throw CloudSpeechError.openNetwork(error)
            }
            try check()
            if response.statusCode == 429 && attempt == 0 {
                let headerDelay = DashScopeRecognition.retryAfter(response)
                let delay = headerDelay ?? 1
                if delay <= 5 {
                    let sleepDuration = headerDelay.map { Duration.seconds($0) } ?? retryDelay(attempt)
                    try await Task.sleep(for: sleepDuration)
                    continue
                }
            }
            guard (200..<300).contains(response.statusCode) else { throw CloudSpeechError.http(response.statusCode) }
            return text
        }
        throw CloudSpeechError.rateLimited
    }

    private func receive(_ outgoing: URLRequest) async throws -> (String, HTTPURLResponse) {
        if let transport {
            let (data, received) = try await transport(outgoing)
            try check()
            guard let response = received as? HTTPURLResponse else { throw CloudSpeechError.invalidResponse }
            if response.statusCode == 429 { return ("", response) }
            guard (200..<300).contains(response.statusCode) else {
                if let error = CloudFileRequest.providerError(from: Data(data.prefix(CloudFileResponse.maximumEventBytes))) { throw error }
                throw CloudSpeechError.http(response.statusCode)
            }
            return (try CloudFileRequest.text(from: data, provider: config.provider), response)
        }
        try check()
        let streamID = UUID()
        let delegate = CloudFileStreamDelegate(provider: config.provider)
        activeStreams[streamID] = delegate
        defer { activeStreams.removeValue(forKey: streamID) }
        // Create the suspended task on the same actor as lease revocation.
        // Foundation rejects new tasks once cancel() has invalidated the session.
        let task = delegate.makeTask(outgoing, session: session)
        return try await Self.stream(task, delegate: delegate)
    }

    internal nonisolated static func receiveStreaming(
        _ outgoing: URLRequest,
        session: URLSession,
        provider: String
    ) async throws -> (String, HTTPURLResponse) {
        let delegate = CloudFileStreamDelegate(provider: provider)
        return try await stream(delegate.makeTask(outgoing, session: session), delegate: delegate)
    }

    private nonisolated static func stream(
        _ task: URLSessionDataTask,
        delegate: CloudFileStreamDelegate
    ) async throws -> (String, HTTPURLResponse) {
        try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { continuation in
                guard delegate.attach(task: task, continuation: continuation) else {
                    task.cancel()
                    return
                }
                task.resume()
            }
        } onCancel: {
            delegate.cancel(error: CancellationError())
        }
    }

    private func check() throws {
        try lease?.check()
        try Task.checkCancellation()
        guard !cancelled else { throw CancellationError() }
    }
}
