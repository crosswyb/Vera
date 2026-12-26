import Foundation

/// Pure Foundation Byte-Level BPE tokenizer for Qwen2 / Qwen3-ASR checkpoints.
/// Loads vocab.json, merges.txt, and tokenizer_config.json read-only without mutating disk.
final class QwenBPETokenizer {
    private static let unknownSymbolID: UInt32 = UInt32.max
    private static let extraSymbolBase: UInt32 = 0x8000_0000

    private struct AddedToken {
        let id: Int
        let content: String
        let special: Bool
    }

    private let vocab: [String: Int]
    private let idToVocabDense: [String?]
    private let idToVocabOverflow: [Int: String]
    private let useVocabSymbolIDs: Bool
    private let extraSymbolIDs: [String: UInt32]
    private let mergeRanks: [UInt64: Int]
    private let addedByContent: [String: AddedToken]
    private let addedByID: [Int: AddedToken]
    private let sortedAddedContents: [String]
    private let byteToUnicode: [String]
    private let byteToSymbolID: [UInt32]
    private let unicodeToByte: [UnicodeScalar: UInt8]
    private let preTokenizerRegex: NSRegularExpression
    let eosTokenIDs: Set<Int>

    private static let qwen2Pattern =
        "(?i:'s|'t|'re|'ve|'m|'ll|'d)|[^\\r\\n\\p{L}\\p{N}]?\\p{L}+|\\p{N}{1,3}| ?[^\\s\\p{L}\\p{N}]+[\\r\\n]*|\\s*[\\r\\n]+|\\s+(?!\\S)|\\s+"

    @inline(__always)
    private static func packPair(_ first: UInt32, _ second: UInt32) -> UInt64 {
        (UInt64(first) << 32) | UInt64(second)
    }

    init(modelDirectory: URL) throws {
        let vocabURL = modelDirectory.appendingPathComponent("vocab.json")
        let mergesURL = modelDirectory.appendingPathComponent("merges.txt")
        let configURL = modelDirectory.appendingPathComponent("tokenizer_config.json")

        let vocabData = try Data(contentsOf: vocabURL)
        let rawVocab: [String: Int]
        if let fastParsed = Self.parseFlatStringIntJSON(vocabData) {
            rawVocab = fastParsed
        } else if let fallback = try JSONSerialization.jsonObject(with: vocabData) as? [String: Int] {
            rawVocab = fallback
        } else {
            throw NSError(domain: "QwenBPETokenizer", code: 1, userInfo: [NSLocalizedDescriptionKey: "Invalid vocab.json"])
        }
        self.vocab = rawVocab

        var maxDenseID = -1
        for (_, id) in rawVocab where id >= 0 && id < 2_000_000 {
            if id > maxDenseID { maxDenseID = id }
        }
        var dense = [String?](repeating: nil, count: maxDenseID >= 0 ? (maxDenseID + 1) : 0)
        var overflow: [Int: String] = [:]
        var uniqueIDs = true
        for (token, id) in rawVocab {
            if id >= 0 && id < dense.count {
                if dense[id] != nil { uniqueIDs = false }
                dense[id] = token
            } else {
                if overflow.updateValue(token, forKey: id) != nil { uniqueIDs = false }
            }
        }
        self.idToVocabDense = dense
        self.idToVocabOverflow = overflow
        // Aliased output IDs must not make distinct BPE pairs equal. In that
        // case intern every participating symbol by its spelling instead.
        self.useVocabSymbolIDs = uniqueIDs

        let mergesData = try Data(contentsOf: mergesURL)
        guard String(validating: mergesData, as: UTF8.self) != nil else {
            throw CocoaError(.fileReadInapplicableStringEncoding)
        }
        var extraIDs: [String: UInt32] = [:]
        var nextExtraID = Self.extraSymbolBase
        @inline(__always)
        func internSymbolID(_ token: String) -> UInt32 {
            if uniqueIDs, let id = rawVocab[token], id >= 0 && id < Int(Self.extraSymbolBase) {
                return UInt32(id)
            }
            if let existing = extraIDs[token] {
                return existing
            }
            let assigned = nextExtraID
            extraIDs[token] = assigned
            nextExtraID &+= 1
            return assigned
        }

        let estimatedLines = Self.countNewlines(in: mergesData) + 1
        var ranks: [UInt64: Int] = [:]
        ranks.reserveCapacity(estimatedLines)
        var rankIndex = 0
        mergesData.withUnsafeBytes { raw in
            guard let base = raw.bindMemory(to: UInt8.self).baseAddress else { return }
            let count = raw.count
            // Match String(contentsOf:encoding:) and enumerateLines, including
            // a UTF-8 BOM and the Unicode NEL, line and paragraph separators.
            var pos = raw.starts(with: [0xEF, 0xBB, 0xBF]) ? 3 : 0
            while pos < count {
                let lineStart = pos
                var lineEnd = pos
                var separatorLength = 0
                scanLine: while lineEnd < count {
                    switch base[lineEnd] {
                    case 0x0A:
                        separatorLength = 1
                    case 0x0D:
                        separatorLength = lineEnd + 1 < count && base[lineEnd + 1] == 0x0A ? 2 : 1
                    case 0xC2 where lineEnd + 1 < count && base[lineEnd + 1] == 0x85:
                        separatorLength = 2
                    case 0xE2 where lineEnd + 2 < count && base[lineEnd + 1] == 0x80
                        && (base[lineEnd + 2] == 0xA8 || base[lineEnd + 2] == 0xA9):
                        separatorLength = 3
                    default:
                        lineEnd += 1
                        continue
                    }
                    break scanLine
                }
                pos = lineEnd + separatorLength

                let lineLen = lineEnd - lineStart
                if lineLen == 0 || base[lineStart] == 0x23 { continue } // empty or '#'
                var spacePos = lineStart
                while spacePos < lineEnd && base[spacePos] != 0x20 {
                    spacePos += 1
                }
                if spacePos <= lineStart || spacePos + 1 >= lineEnd { continue }
                let first = String(decoding: UnsafeBufferPointer(start: base.advanced(by: lineStart), count: spacePos - lineStart), as: UTF8.self)
                let second = String(decoding: UnsafeBufferPointer(start: base.advanced(by: spacePos + 1), count: lineEnd - (spacePos + 1)), as: UTF8.self)
                if !first.isEmpty && !second.isEmpty {
                    let key = Self.packPair(internSymbolID(first), internSymbolID(second))
                    ranks[key] = rankIndex
                    rankIndex += 1
                }
            }
        }
        self.extraSymbolIDs = extraIDs
        self.mergeRanks = ranks

        var byContent: [String: AddedToken] = [:]
        var byID: [Int: AddedToken] = [:]
        if FileManager.default.fileExists(atPath: configURL.path) {
            let configData = try Data(contentsOf: configURL)
            if let obj = try JSONSerialization.jsonObject(with: configData) as? [String: Any],
               let decoder = obj["added_tokens_decoder"] as? [String: Any] {
                for (idString, entryAny) in decoder {
                    guard let id = Int(idString),
                          let dict = entryAny as? [String: Any],
                          let content = dict["content"] as? String,
                          !content.isEmpty else { continue }
                    let special = (dict["special"] as? Bool) ?? false
                    let token = AddedToken(id: id, content: content, special: special)
                    byContent[content] = token
                    byID[id] = token
                }
            }
        }
        self.addedByContent = byContent
        self.addedByID = byID
        self.sortedAddedContents = byContent.keys.sorted { $0.utf8.count > $1.utf8.count }

        var eos: Set<Int> = [151645, 151643]
        if let imEnd = byContent["<|im_end|>"]?.id { eos.insert(imEnd) }
        if let eot = byContent["<|endoftext|>"]?.id { eos.insert(eot) }
        self.eosTokenIDs = eos

        let (b2u, u2b) = Self.buildByteTables()
        self.byteToUnicode = b2u
        self.unicodeToByte = u2b
        self.byteToSymbolID = b2u.map { sym in
            if uniqueIDs, let id = rawVocab[sym], id >= 0 && id < Int(Self.extraSymbolBase) {
                return UInt32(id)
            }
            return extraIDs[sym] ?? Self.unknownSymbolID
        }
        self.preTokenizerRegex = try NSRegularExpression(pattern: Self.qwen2Pattern, options: [])
    }

    @inline(__always)
    private func lookupSymbolID(_ symbol: String) -> UInt32 {
        if useVocabSymbolIDs, let id = vocab[symbol], id >= 0 && id < Int(Self.extraSymbolBase) {
            return UInt32(id)
        }
        return extraSymbolIDs[symbol] ?? Self.unknownSymbolID
    }

    @inline(__always)
    private func vocabString(for id: Int) -> String? {
        if id >= 0 && id < idToVocabDense.count {
            return idToVocabDense[id]
        }
        return idToVocabOverflow[id]
    }

    func encodePrompt(
        systemContext: String,
        numAudioTokens: Int,
        audioTokenID: Int,
        assistantPrefix: String
    ) -> [Int32] {
        let prefixIDs: [Int]
        let suffixIDs: [Int]
        if let imStart = addedByContent["<|im_start|>"]?.id,
           let imEnd = addedByContent["<|im_end|>"]?.id,
           let audioStart = addedByContent["<|audio_start|>"]?.id,
           let audioEnd = addedByContent["<|audio_end|>"]?.id {
            var p: [Int] = [imStart]
            p.append(contentsOf: encodePlainSpan("system\n\(systemContext)"))
            p.append(imEnd)
            p.append(contentsOf: encodePlainSpan("\n"))
            p.append(imStart)
            p.append(contentsOf: encodePlainSpan("user\n"))
            p.append(audioStart)
            prefixIDs = p

            var s: [Int] = [audioEnd, imEnd]
            s.append(contentsOf: encodePlainSpan("\n"))
            s.append(imStart)
            s.append(contentsOf: encodePlainSpan("assistant\n\(assistantPrefix)"))
            suffixIDs = s
        } else {
            let prefix = "<|im_start|>system\n\(systemContext)<|im_end|>\n<|im_start|>user\n<|audio_start|>"
            let suffix = "<|audio_end|><|im_end|>\n<|im_start|>assistant\n\(assistantPrefix)"
            prefixIDs = encode(prefix)
            suffixIDs = encode(suffix)
        }
        var result: [Int32] = []
        result.reserveCapacity(prefixIDs.count + max(0, numAudioTokens) + suffixIDs.count)
        for id in prefixIDs { result.append(Int32(id)) }
        if numAudioTokens > 0 {
            result.append(contentsOf: repeatElement(Int32(audioTokenID), count: numAudioTokens))
        }
        for id in suffixIDs { result.append(Int32(id)) }
        return result
    }

    func encode(_ text: String) -> [Int] {
        guard !text.isEmpty else { return [] }
        var ids: [Int] = []
        var cursor = text.startIndex
        while cursor < text.endIndex {
            var earliestRange: Range<String.Index>?
            var earliestToken: AddedToken?
            let remaining = text[cursor...]
            for content in sortedAddedContents {
                if let range = remaining.range(of: content) {
                    if earliestRange == nil || range.lowerBound < earliestRange!.lowerBound {
                        earliestRange = range
                        earliestToken = addedByContent[content]
                        if range.lowerBound == cursor { break }
                    }
                }
            }
            if let range = earliestRange, let token = earliestToken {
                if cursor < range.lowerBound {
                    ids.append(contentsOf: encodePlainSpan(String(text[cursor..<range.lowerBound])))
                }
                ids.append(token.id)
                cursor = range.upperBound
            } else {
                ids.append(contentsOf: encodePlainSpan(String(text[cursor...])))
                break
            }
        }
        return ids
    }

    func decode(_ tokens: [Int], skipSpecialTokens: Bool = true) -> String {
        guard !tokens.isEmpty else { return "" }
        var byteBuffer = Data()
        var output = ""
        func flushBytes() {
            if !byteBuffer.isEmpty {
                output += String(decoding: byteBuffer, as: UTF8.self)
                byteBuffer.removeAll(keepingCapacity: true)
            }
        }
        for id in tokens {
            if let added = addedByID[id] {
                flushBytes()
                if !skipSpecialTokens || !added.special {
                    output += added.content
                }
                continue
            }
            guard let symbol = vocabString(for: id) else { continue }
            for scalar in symbol.unicodeScalars {
                if let byte = unicodeToByte[scalar] {
                    byteBuffer.append(byte)
                } else {
                    flushBytes()
                    output.unicodeScalars.append(scalar)
                }
            }
        }
        flushBytes()
        return output
    }

    private func encodePlainSpan(_ rawSpan: String) -> [Int] {
        guard !rawSpan.isEmpty else { return [] }
        let normalized = rawSpan.precomposedStringWithCanonicalMapping
        let nsString = normalized as NSString
        let fullRange = NSRange(location: 0, length: nsString.length)
        let matches = preTokenizerRegex.matches(in: normalized, options: [], range: fullRange)
        var result: [Int] = []
        for match in matches where match.range.length > 0 {
            let piece = nsString.substring(with: match.range)
            let utf8Count = piece.utf8.count
            var symbols: [String] = []
            var symbolIDs: [UInt32] = []
            symbols.reserveCapacity(utf8Count)
            symbolIDs.reserveCapacity(utf8Count)
            for byte in piece.utf8 {
                let idx = Int(byte)
                symbols.append(byteToUnicode[idx])
                symbolIDs.append(byteToSymbolID[idx])
            }
            for merged in applyBPE(symbols, ids: symbolIDs) {
                if let id = vocab[merged] {
                    result.append(id)
                }
            }
        }
        return result
    }

    private func applyBPE(_ initial: [String], ids initialIDs: [UInt32]) -> [String] {
        guard initial.count > 1 else { return initial }
        var word = initial
        var wordIDs = initialIDs
        var nextWord: [String] = []
        var nextIDs: [UInt32] = []
        nextWord.reserveCapacity(word.count)
        nextIDs.reserveCapacity(word.count)
        while word.count > 1 {
            var bestRank = Int.max
            var bestFirstID: UInt32 = Self.unknownSymbolID
            var bestSecondID: UInt32 = Self.unknownSymbolID
            var bestAt = -1
            let limit = wordIDs.count - 1
            for i in 0..<limit {
                let firstID = wordIDs[i]
                let secondID = wordIDs[i + 1]
                if firstID == Self.unknownSymbolID || secondID == Self.unknownSymbolID { continue }
                let key = Self.packPair(firstID, secondID)
                if let rank = mergeRanks[key], rank < bestRank {
                    bestRank = rank
                    bestFirstID = firstID
                    bestSecondID = secondID
                    bestAt = i
                }
            }
            guard bestAt >= 0 else { break }
            let mergedString = word[bestAt] + word[bestAt + 1]
            let mergedID = lookupSymbolID(mergedString)

            nextWord.removeAll(keepingCapacity: true)
            nextIDs.removeAll(keepingCapacity: true)
            var index = 0
            while index < word.count {
                if index < word.count - 1 && wordIDs[index] == bestFirstID && wordIDs[index + 1] == bestSecondID {
                    nextWord.append(mergedString)
                    nextIDs.append(mergedID)
                    index += 2
                } else {
                    nextWord.append(word[index])
                    nextIDs.append(wordIDs[index])
                    index += 1
                }
            }
            swap(&word, &nextWord)
            swap(&wordIDs, &nextIDs)
        }
        return word
    }

    private static func countNewlines(in data: Data) -> Int {
        data.withUnsafeBytes { raw in
            guard let base = raw.bindMemory(to: UInt8.self).baseAddress else { return 0 }
            let n = raw.count
            var c = 0
            for i in 0..<n where base[i] == 0x0A { c += 1 }
            return c
        }
    }

    /// Fast RFC-8259 UTF-8 parser for flat `[String: Int]` vocab.json maps,
    /// avoiding `JSONSerialization` NSDictionary/NSString bridging overhead.
    /// Returns `nil` on any unexpected syntax so callers fall back to `JSONSerialization`.
    private static func parseFlatStringIntJSON(_ data: Data) -> [String: Int]? {
        data.withUnsafeBytes { raw -> [String: Int]? in
            guard let base = raw.bindMemory(to: UInt8.self).baseAddress else { return nil }
            let count = raw.count
            var pos = 0

            @inline(__always)
            func skipWS() {
                while pos < count {
                    let b = base[pos]
                    if b == 0x20 || b == 0x09 || b == 0x0A || b == 0x0D {
                        pos += 1
                    } else {
                        break
                    }
                }
            }

            @inline(__always)
            func hexNibble(_ b: UInt8) -> UInt32? {
                if b >= 0x30 && b <= 0x39 { return UInt32(b - 0x30) }
                if b >= 0x41 && b <= 0x46 { return UInt32(b - 0x37) }
                if b >= 0x61 && b <= 0x66 { return UInt32(b - 0x57) }
                return nil
            }

            func parseHex4() -> UInt32? {
                guard pos + 4 <= count,
                      let h0 = hexNibble(base[pos]),
                      let h1 = hexNibble(base[pos + 1]),
                      let h2 = hexNibble(base[pos + 2]),
                      let h3 = hexNibble(base[pos + 3]) else { return nil }
                pos += 4
                return (h0 << 12) | (h1 << 8) | (h2 << 4) | h3
            }

            var escapeBuf: [UInt8] = []
            escapeBuf.reserveCapacity(64)

            func parseString() -> String? {
                guard pos < count && base[pos] == 0x22 else { return nil } // '"'
                pos += 1
                let start = pos
                var hasEscape = false
                while pos < count {
                    let b = base[pos]
                    if b == 0x22 {
                        let end = pos
                        pos += 1
                        if !hasEscape {
                            return String(validating: UnsafeBufferPointer(start: base.advanced(by: start), count: end - start), as: UTF8.self)
                        }
                        return String(validating: escapeBuf, as: UTF8.self)
                    } else if b == 0x5C { // '\'
                        if !hasEscape {
                            hasEscape = true
                            escapeBuf.removeAll(keepingCapacity: true)
                            if pos > start {
                                escapeBuf.append(contentsOf: UnsafeBufferPointer(start: base.advanced(by: start), count: pos - start))
                            }
                        }
                        pos += 1
                        guard pos < count else { return nil }
                        let esc = base[pos]
                        pos += 1
                        switch esc {
                        case 0x22: escapeBuf.append(0x22)
                        case 0x5C: escapeBuf.append(0x5C)
                        case 0x2F: escapeBuf.append(0x2F)
                        case 0x62: escapeBuf.append(0x08)
                        case 0x66: escapeBuf.append(0x0C)
                        case 0x6E: escapeBuf.append(0x0A)
                        case 0x72: escapeBuf.append(0x0D)
                        case 0x74: escapeBuf.append(0x09)
                        case 0x75: // \uXXXX
                            guard let u1 = parseHex4() else { return nil }
                            let scalarVal: UInt32
                            if u1 >= 0xD800 && u1 <= 0xDBFF {
                                guard pos + 2 <= count && base[pos] == 0x5C && base[pos + 1] == 0x75 else { return nil }
                                pos += 2
                                guard let u2 = parseHex4(), u2 >= 0xDC00 && u2 <= 0xDFFF else { return nil }
                                scalarVal = 0x10000 + (((u1 - 0xD800) << 10) | (u2 - 0xDC00))
                            } else if u1 >= 0xDC00 && u1 <= 0xDFFF {
                                return nil
                            } else {
                                scalarVal = u1
                            }
                            guard let scalar = UnicodeScalar(scalarVal) else { return nil }
                            for byte in scalar.utf8 { escapeBuf.append(byte) }
                        default:
                            return nil
                        }
                    } else if b < 0x20 {
                        return nil
                    } else {
                        if hasEscape { escapeBuf.append(b) }
                        pos += 1
                    }
                }
                return nil
            }

            func parseInt() -> Int? {
                guard pos < count else { return nil }
                var neg = false
                if base[pos] == 0x2D { // '-'
                    neg = true
                    pos += 1
                }
                guard pos < count else { return nil }
                let first = base[pos]
                guard first >= 0x30 && first <= 0x39 else { return nil }
                if first == 0x30, pos + 1 < count, (0x30...0x39).contains(base[pos + 1]) {
                    return nil
                }
                var val: Int64 = 0
                while pos < count {
                    let b = base[pos]
                    if b >= 0x30 && b <= 0x39 {
                        let digit = Int64(b - 0x30)
                        let (mul, ov1) = val.multipliedReportingOverflow(by: 10)
                        let (sum, ov2) = mul.addingReportingOverflow(digit)
                        if ov1 || ov2 { return nil }
                        val = sum
                        pos += 1
                    } else if b == 0x2E || b == 0x65 || b == 0x45 {
                        return nil // float/exponent -> fall back
                    } else {
                        break
                    }
                }
                if neg {
                    guard val <= Int64(Int.max) else { return nil }
                    return -Int(val)
                }
                guard val <= Int64(Int.max) else { return nil }
                return Int(val)
            }

            skipWS()
            guard pos < count && base[pos] == 0x7B else { return nil } // '{'
            pos += 1
            skipWS()

            var result: [String: Int] = [:]
            result.reserveCapacity(max(64, count / 16))
            if pos < count && base[pos] == 0x7D { // empty {}
                pos += 1
                skipWS()
                return pos == count ? result : nil
            }

            while pos < count {
                skipWS()
                guard let key = parseString() else { return nil }
                skipWS()
                guard pos < count && base[pos] == 0x3A else { return nil } // ':'
                pos += 1
                skipWS()
                guard let value = parseInt() else { return nil }
                result[key] = value
                skipWS()
                guard pos < count else { return nil }
                let sep = base[pos]
                if sep == 0x2C { // ','
                    pos += 1
                    continue
                } else if sep == 0x7D { // '}'
                    pos += 1
                    skipWS()
                    return pos == count ? result : nil
                } else {
                    return nil
                }
            }
            return nil
        }
    }

    private static func buildByteTables() -> ([String], [UnicodeScalar: UInt8]) {
        var bs: [Int] = Array(33...126) + Array(161...172) + Array(174...255)
        var cs = bs
        let initial = Set(bs)
        var extra = 0
        for byte in 0..<256 where !initial.contains(byte) {
            bs.append(byte)
            cs.append(256 + extra)
            extra += 1
        }
        var b2u = [String](repeating: "", count: 256)
        var u2b: [UnicodeScalar: UInt8] = [:]
        for (b, codepoint) in zip(bs, cs) {
            let scalar = UnicodeScalar(codepoint)!
            b2u[b] = String(scalar)
            u2b[scalar] = UInt8(b)
        }
        return (b2u, u2b)
    }
}
