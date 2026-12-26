import Darwin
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

    private struct AddedTokenSpan {
        let id: Int
        let offset: Int
        let length: Int
        let lastByte: UInt8
    }

    private struct ByteBitmap256 {
        var w0: UInt64 = 0
        var w1: UInt64 = 0
        var w2: UInt64 = 0
        var w3: UInt64 = 0

        mutating func insert(_ byte: UInt8) {
            let bit: UInt64 = 1 &<< UInt64(byte & 63)
            switch byte >> 6 {
            case 0: w0 |= bit
            case 1: w1 |= bit
            case 2: w2 |= bit
            default: w3 |= bit
            }
        }

        @inline(__always)
        func contains(_ byte: UInt8) -> Bool {
            let bit: UInt64 = 1 &<< UInt64(byte & 63)
            switch byte >> 6 {
            case 0: return (w0 & bit) != 0
            case 1: return (w1 & bit) != 0
            case 2: return (w2 & bit) != 0
            default: return (w3 & bit) != 0
            }
        }
    }

    private struct MergeEntry {
        let rank: UInt32
        let mergedID: UInt32
    }

    private struct BPEHeapItem {
        /// `(UInt64(rank) << 32) | UInt64(leftNodeIndex)` enforces exact left-to-right tie-breaking.
        let key: UInt64
        let right: Int32
        let mergedID: UInt32
        let leftVer: UInt32
        let rightVer: UInt32
    }

    private let idToVocabDense: [String?]
    private let idToVocabOverflow: [Int: String]
    private let useVocabSymbolIDs: Bool
    private let extraSymbolToVocabID: [Int?]
    private let mergeTable: [UInt64: MergeEntry]
    private let addedByContent: [String: AddedToken]
    private let addedByID: [Int: AddedToken]
    private let hasAddedTokens: Bool
    private let addedFirstByteMask: ByteBitmap256
    private let addedByFirstByte: [[AddedTokenSpan]]
    private let addedBytesArena: [UInt8]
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
        var extraToVocab: [Int?] = []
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
            extraToVocab.append(rawVocab[token])
            nextExtraID &+= 1
            return assigned
        }

        let estimatedLines = Self.countNewlines(in: mergesData) + 1
        var table: [UInt64: MergeEntry] = [:]
        table.reserveCapacity(estimatedLines)
        var rankIndex: UInt32 = 0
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
                    let firstID = internSymbolID(first)
                    let secondID = internSymbolID(second)
                    let mergedID = internSymbolID(first + second)
                    let key = Self.packPair(firstID, secondID)
                    table[key] = MergeEntry(rank: rankIndex, mergedID: mergedID)
                    rankIndex &+= 1
                }
            }
        }
        self.mergeTable = table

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
        self.hasAddedTokens = !byContent.isEmpty

        var firstMask = ByteBitmap256()
        var buckets = [[AddedTokenSpan]](repeating: [], count: 256)
        var arena: [UInt8] = []
        let sortedAdded = byContent.values.sorted { $0.content.utf8.count > $1.content.utf8.count }
        for token in sortedAdded {
            // Match the canonical equivalence of String.range(of:) while keeping
            // byte buckets and memcmp for both custom and built-in vocabularies.
            let bytes = Array(token.content.precomposedStringWithCanonicalMapping.utf8)
            guard let first = bytes.first, let last = bytes.last else { continue }
            firstMask.insert(first)
            let span = AddedTokenSpan(id: token.id, offset: arena.count, length: bytes.count, lastByte: last)
            arena.append(contentsOf: bytes)
            buckets[Int(first)].append(span)
        }
        self.addedFirstByteMask = firstMask
        self.addedByFirstByte = buckets
        self.addedBytesArena = arena

        var eos: Set<Int> = [151645, 151643]
        if let imEnd = byContent["<|im_end|>"]?.id { eos.insert(imEnd) }
        if let eot = byContent["<|endoftext|>"]?.id { eos.insert(eot) }
        self.eosTokenIDs = eos

        let (b2u, u2b) = Self.buildByteTables()
        self.unicodeToByte = u2b
        self.byteToSymbolID = b2u.map { sym in
            if uniqueIDs, let id = rawVocab[sym], id >= 0 && id < Int(Self.extraSymbolBase) {
                return UInt32(id)
            }
            if let existing = extraIDs[sym] {
                return existing
            }
            if rawVocab[sym] != nil {
                return internSymbolID(sym)
            }
            return Self.unknownSymbolID
        }
        self.extraSymbolToVocabID = extraToVocab
        self.preTokenizerRegex = try NSRegularExpression(pattern: Self.qwen2Pattern, options: [])
    }

    @inline(__always)
    private func vocabID(for symbolID: UInt32) -> Int? {
        if symbolID == Self.unknownSymbolID { return nil }
        if useVocabSymbolIDs && symbolID < Self.extraSymbolBase {
            return Int(symbolID)
        }
        let extraIdx = Int(symbolID &- Self.extraSymbolBase)
        guard extraIdx >= 0 && extraIdx < extraSymbolToVocabID.count else { return nil }
        return extraSymbolToVocabID[extraIdx]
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
        var suffixIDs: [Int]
        if let imStart = addedByContent["<|im_start|>"]?.id,
           let imEnd = addedByContent["<|im_end|>"]?.id,
           let audioStart = addedByContent["<|audio_start|>"]?.id,
           let audioEnd = addedByContent["<|audio_end|>"]?.id {
            var p: [Int] = [imStart]
            // Untrusted user hotwords must stay on encodePlainSpan so they cannot inject control tokens.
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
            s.append(contentsOf: encodePlainSpan("assistant\n"))
            suffixIDs = s
        } else {
            var p = encode("<|im_start|>system\n")
            if !systemContext.isEmpty {
                p.append(contentsOf: encodePlainSpan(systemContext))
            }
            p.append(contentsOf: encode("<|im_end|>\n<|im_start|>user\n<|audio_start|>"))
            prefixIDs = p

            suffixIDs = encode("<|audio_end|><|im_end|>\n<|im_start|>assistant\n")
        }
        // Only the final marker is supplied by the template. Unknown language
        // names pass through the worker verbatim and must remain ordinary text.
        let marker = "<asr_text>"
        if assistantPrefix.hasSuffix(marker), let id = addedByContent[marker]?.id {
            suffixIDs.append(contentsOf: encodePlainSpan(String(assistantPrefix.dropLast(marker.count))))
            suffixIDs.append(id)
        } else if !assistantPrefix.isEmpty {
            suffixIDs.append(contentsOf: encodePlainSpan(assistantPrefix))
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
        if !hasAddedTokens {
            return encodePlainSpan(text)
        }
        var copy = text.utf8.allSatisfy { $0 < 0x80 } ? text : text.precomposedStringWithCanonicalMapping
        return copy.withUTF8 { utf8 -> [Int] in
            let count = utf8.count
            guard count > 0, let base = utf8.baseAddress else { return [] }
            return addedBytesArena.withUnsafeBufferPointer { arenaBuf -> [Int] in
                guard let arenaBase = arenaBuf.baseAddress else { return encodePlainSpan(text) }
                var ids: [Int] = []
                var plainStart = 0
                var pos = 0
                let mask = addedFirstByteMask
                while pos < count {
                    let b = base[pos]
                    if mask.contains(b) {
                        let candidates = addedByFirstByte[Int(b)]
                        let remaining = count - pos
                        var matchedID: Int?
                        var matchedLen = 0
                        for candidate in candidates {
                            let len = candidate.length
                            if len > remaining { continue }
                            if len == 1 {
                                matchedID = candidate.id
                                matchedLen = 1
                                break
                            }
                            if base[pos + len - 1] != candidate.lastByte { continue }
                            if len == 2 || memcmp(base.advanced(by: pos + 1), arenaBase.advanced(by: candidate.offset + 1), len - 2) == 0 {
                                matchedID = candidate.id
                                matchedLen = len
                                break
                            }
                        }
                        if let tokenID = matchedID {
                            if plainStart < pos {
                                let span = String(decoding: UnsafeBufferPointer(start: base.advanced(by: plainStart), count: pos - plainStart), as: UTF8.self)
                                ids.append(contentsOf: encodePlainSpan(span))
                            }
                            ids.append(tokenID)
                            pos += matchedLen
                            plainStart = pos
                            continue
                        }
                    }
                    pos += 1
                }
                if plainStart == 0 {
                    return encodePlainSpan(text)
                }
                if plainStart < count {
                    let span = String(decoding: UnsafeBufferPointer(start: base.advanced(by: plainStart), count: count - plainStart), as: UTF8.self)
                    ids.append(contentsOf: encodePlainSpan(span))
                }
                return ids
            }
        }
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
        let isASCII = rawSpan.utf8.allSatisfy { $0 < 0x80 }
        let normalized = isASCII ? rawSpan : rawSpan.precomposedStringWithCanonicalMapping
        let nsString = normalized as NSString
        let fullRange = NSRange(location: 0, length: nsString.length)
        let matches = preTokenizerRegex.matches(in: normalized, options: [], range: fullRange)
        var result: [Int] = []
        result.reserveCapacity(matches.count)

        // Reusable local scratch buffers across regex matches within this call (thread-safe).
        var symbolIDs: [UInt32] = []
        var prevNode: [Int32] = []
        var nextNode: [Int32] = []
        var nodeVer: [UInt32] = []
        var heap: [BPEHeapItem] = []
        var mergedNodes: [Int32] = []

        for match in matches where match.range.length > 0 {
            let piece = nsString.substring(with: match.range)
            symbolIDs.removeAll(keepingCapacity: true)
            for byte in piece.utf8 {
                symbolIDs.append(byteToSymbolID[Int(byte)])
            }
            let n = symbolIDs.count
            if n == 0 { continue }
            if n == 1 {
                if let id = vocabID(for: symbolIDs[0]) { result.append(id) }
                continue
            }
            if n == 2 {
                let firstID = symbolIDs[0]
                let secondID = symbolIDs[1]
                if firstID != Self.unknownSymbolID, secondID != Self.unknownSymbolID,
                   let entry = mergeTable[Self.packPair(firstID, secondID)] {
                    if let id = vocabID(for: entry.mergedID) { result.append(id) }
                } else {
                    if let id = vocabID(for: firstID) { result.append(id) }
                    if let id = vocabID(for: secondID) { result.append(id) }
                }
                continue
            }
            applyBPE(
                symbols: &symbolIDs,
                prev: &prevNode,
                next: &nextNode,
                version: &nodeVer,
                heap: &heap,
                mergedNodes: &mergedNodes,
                output: &result
            )
        }
        return result
    }

    @inline(__always)
    private static func heapPush(_ heap: inout [BPEHeapItem], _ item: BPEHeapItem) {
        heap.append(item)
        var idx = heap.count - 1
        while idx > 0 {
            let parent = (idx - 1) >> 1
            if heap[idx].key < heap[parent].key {
                heap.swapAt(idx, parent)
                idx = parent
            } else {
                break
            }
        }
    }

    @inline(__always)
    private static func heapPop(_ heap: inout [BPEHeapItem]) -> BPEHeapItem {
        let top = heap[0]
        let last = heap.removeLast()
        if !heap.isEmpty {
            heap[0] = last
            let count = heap.count
            var idx = 0
            while true {
                let left = (idx << 1) + 1
                if left >= count { break }
                let right = left + 1
                let smallest = (right < count && heap[right].key < heap[left].key) ? right : left
                if heap[smallest].key < heap[idx].key {
                    heap.swapAt(idx, smallest)
                    idx = smallest
                } else {
                    break
                }
            }
        }
        return top
    }

    /// O(L log L) BPE using a UInt32 doubly-linked list + binary min-heap keyed by `(rank, leftIndex)`.
    /// Preserves exact left-to-right tie-breaking and `useVocabSymbolIDs == false` aliased-ID semantics.
    private func applyBPE(
        symbols: inout [UInt32],
        prev: inout [Int32],
        next: inout [Int32],
        version: inout [UInt32],
        heap: inout [BPEHeapItem],
        mergedNodes: inout [Int32],
        output: inout [Int]
    ) {
        let n = symbols.count
        guard n > 1, n <= Int(Int32.max) else {
            for sym in symbols {
                if let id = vocabID(for: sym) { output.append(id) }
            }
            return
        }

        prev.removeAll(keepingCapacity: true)
        next.removeAll(keepingCapacity: true)
        version.removeAll(keepingCapacity: true)
        heap.removeAll(keepingCapacity: true)
        prev.reserveCapacity(n)
        next.reserveCapacity(n)
        version.reserveCapacity(n)
        heap.reserveCapacity(n)

        for i in 0..<n {
            prev.append(Int32(i - 1))
            next.append(i + 1 < n ? Int32(i + 1) : -1)
            version.append(0)
        }

        @inline(__always)
        func pushPairIfMergeable(_ l: Int, _ r: Int) {
            let firstID = symbols[l]
            let secondID = symbols[r]
            if firstID == Self.unknownSymbolID || secondID == Self.unknownSymbolID { return }
            guard let entry = mergeTable[Self.packPair(firstID, secondID)] else { return }
            let key = (UInt64(entry.rank) << 32) | UInt64(UInt32(l))
            Self.heapPush(&heap, BPEHeapItem(
                key: key,
                right: Int32(r),
                mergedID: entry.mergedID,
                leftVer: version[l],
                rightVer: version[r]
            ))
        }

        for i in 0..<(n - 1) {
            pushPairIfMergeable(i, i + 1)
        }

        while let first = heap.first {
            // Apply this pair throughout the current word, left to right.
            // Reconsider neighbors only after the whole rank, even for merge
            // files that put a dependent pair before the pair producing it.
            let rank = first.key >> 32
            mergedNodes.removeAll(keepingCapacity: true)
            while let top = heap.first, top.key >> 32 == rank {
                let item = Self.heapPop(&heap)
                let l = Int(item.key & 0xFFFF_FFFF)
                let r = Int(item.right)
                if version[l] != item.leftVer || next[l] != item.right || version[r] != item.rightVer {
                    continue
                }
                symbols[l] = item.mergedID
                version[l] &+= 1
                version[r] = UInt32.max
                next[l] = next[r]
                if next[l] != -1 {
                    prev[Int(next[l])] = Int32(l)
                }
                mergedNodes.append(Int32(l))
            }

            var previousMerged: Int32 = -1
            for node in mergedNodes {
                let l = Int(node)
                // Consecutive merged nodes share a single new edge.
                if prev[l] != -1 && prev[l] != previousMerged {
                    pushPairIfMergeable(Int(prev[l]), l)
                }
                if next[l] != -1 {
                    pushPairIfMergeable(l, Int(next[l]))
                }
                previousMerged = node
            }
        }

        var cur = 0
        while cur != -1 {
            if let id = vocabID(for: symbols[cur]) {
                output.append(id)
            }
            cur = Int(next[cur])
        }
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
