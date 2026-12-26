import Darwin
import Foundation

/// Pure Foundation Byte-Level BPE tokenizer for Qwen2 / Qwen3-ASR checkpoints.
/// Eagerly loads vocab.json (into a flat UTF-8 open-addressing table) and tokenizer_config.json
/// read-only without mutating disk; lazily parses merges.txt on first non-static encode.
final class QwenBPETokenizer: @unchecked Sendable {
    private static let unknownSymbolID: UInt32 = UInt32.max
    private static let extraSymbolBase: UInt32 = 0x8000_0000
    private static let emptySpan: UInt64 = UInt64.max
    private static let escapedSpanFlag: UInt64 = 1 << 63

    /// Flat contiguous UTF-8 arena + power-of-2 open-addressing table mapping raw UTF-8 byte spans to UInt32 IDs.
    /// Built lazily inside `buildBPEState()` on first non-static encode; cold init never builds this table.
    private struct FlatUTF8Table {
        static let emptyLength: UInt32 = UInt32.max

        struct Slot {
            var offset: UInt32
            var length: UInt32
            var value: UInt32
        }

        var arena: [UInt8]
        var slots: [Slot]
        var mask: Int
        var count: Int

        init(estimatedEntries: Int, estimatedArenaBytes: Int) {
            var cap = 64
            let target = max(64, estimatedEntries * 2)
            while cap < target { cap <<= 1 }
            self.arena = []
            self.arena.reserveCapacity(max(256, estimatedArenaBytes))
            self.slots = [Slot](repeating: Slot(offset: 0, length: Self.emptyLength, value: 0), count: cap)
            self.mask = cap - 1
            self.count = 0
        }

        @inline(__always)
        static func hashBytes(_ ptr: UnsafePointer<UInt8>?, count: Int) -> Int {
            var h: UInt64 = 0xcbf29ce484222325
            if let ptr, count > 0 {
                for i in 0..<count {
                    h ^= UInt64(ptr[i])
                    h &*= 0x100000001b3
                }
            }
            h ^= h >> 33
            h &*= 0xff51afd7ed558ccd
            h ^= h >> 33
            return Int(truncatingIfNeeded: h)
        }

        private mutating func rehash() {
            let newCap = slots.count << 1
            let newMask = newCap - 1
            var newSlots = [Slot](repeating: Slot(offset: 0, length: Self.emptyLength, value: 0), count: newCap)
            arena.withUnsafeBufferPointer { arenaBuf in
                let arenaBase = arenaBuf.baseAddress
                for slot in slots where slot.length != Self.emptyLength {
                    let len = Int(slot.length)
                    let ptr = (len > 0 && arenaBase != nil) ? arenaBase!.advanced(by: Int(slot.offset)) : nil
                    var idx = Self.hashBytes(ptr, count: len) & newMask
                    while newSlots[idx].length != Self.emptyLength {
                        idx = (idx + 1) & newMask
                    }
                    newSlots[idx] = slot
                }
            }
            slots = newSlots
            mask = newMask
        }

        @inline(__always)
        static func lookupRaw(
            slots: UnsafeBufferPointer<Slot>,
            mask: Int,
            arenaBase: UnsafePointer<UInt8>?,
            ptr: UnsafePointer<UInt8>?,
            count len: Int
        ) -> UInt32? {
            var idx = hashBytes(ptr, count: len) & mask
            while true {
                let slot = slots[idx]
                if slot.length == emptyLength {
                    return nil
                }
                if Int(slot.length) == len {
                    if len == 0 {
                        return slot.value
                    }
                    if let ptr, let arenaBase,
                       memcmp(arenaBase.advanced(by: Int(slot.offset)), ptr, len) == 0 {
                        return slot.value
                    }
                }
                idx = (idx + 1) & mask
            }
        }

        @inline(__always)
        func lookup(_ ptr: UnsafePointer<UInt8>?, count len: Int) -> UInt32? {
            slots.withUnsafeBufferPointer { sBuf in
                arena.withUnsafeBufferPointer { aBuf in
                    Self.lookupRaw(slots: sBuf, mask: mask, arenaBase: aBuf.baseAddress, ptr: ptr, count: len)
                }
            }
        }

        @discardableResult
        mutating func insertOrUpdate(bytes ptr: UnsafePointer<UInt8>?, count len: Int, value: UInt32) -> (offset: UInt32, inserted: Bool) {
            if (count + 1) * 10 >= slots.count * 7 {
                rehash()
            }
            let h = Self.hashBytes(ptr, count: len)
            var idx = h & mask
            let existingOffset: UInt32? = arena.withUnsafeBufferPointer { arenaBuf in
                let arenaBase = arenaBuf.baseAddress
                while true {
                    let slot = slots[idx]
                    if slot.length == Self.emptyLength {
                        return nil
                    }
                    if Int(slot.length) == len {
                        if len == 0 {
                            return slot.offset
                        }
                        if let ptr, let arenaBase,
                           memcmp(arenaBase.advanced(by: Int(slot.offset)), ptr, len) == 0 {
                            return slot.offset
                        }
                    }
                    idx = (idx + 1) & mask
                }
            }
            if let off = existingOffset {
                slots[idx].value = value
                return (off, false)
            }
            let off = UInt32(arena.count)
            if len > 0, let ptr {
                arena.append(contentsOf: UnsafeBufferPointer(start: ptr, count: len))
            }
            slots[idx] = Slot(offset: off, length: UInt32(len), value: value)
            count += 1
            return (off, true)
        }

        /// Fast unique-key insert when the caller guarantees keys are distinct (e.g. from `idToVocabSpan`).
        @inline(__always)
        mutating func insertUnique(bytes ptr: UnsafePointer<UInt8>?, count len: Int, value: UInt32) {
            if (count + 1) * 10 >= slots.count * 7 {
                rehash()
            }
            let off = UInt32(arena.count)
            if len > 0, let ptr {
                arena.append(contentsOf: UnsafeBufferPointer(start: ptr, count: len))
            }
            var idx = Self.hashBytes(ptr, count: len) & mask
            while slots[idx].length != Self.emptyLength {
                idx = (idx + 1) & mask
            }
            slots[idx] = Slot(offset: off, length: UInt32(len), value: value)
            count += 1
        }
    }

    /// Flat power-of-2 open-addressing hash table mapping packed `(firstID, secondID)` UInt64 pairs to `MergeEntry`.
    private struct FlatMergeTable {
        private static let emptyKey: UInt64 = UInt64.max

        private struct Slot {
            var key: UInt64
            var rank: UInt32
            var mergedID: UInt32
        }

        private var slots: [Slot]
        private var mask: Int
        private var count: Int

        init(estimatedCount: Int) {
            var cap = 64
            let target = max(64, estimatedCount * 2)
            while cap < target { cap <<= 1 }
            self.slots = [Slot](repeating: Slot(key: Self.emptyKey, rank: 0, mergedID: 0), count: cap)
            self.mask = cap - 1
            self.count = 0
        }

        @inline(__always)
        private static func hashKey(_ key: UInt64) -> Int {
            var h = key
            h ^= h >> 33
            h &*= 0xff51afd7ed558ccd
            h ^= h >> 33
            return Int(truncatingIfNeeded: h)
        }

        private mutating func rehash() {
            let newCap = slots.count << 1
            let newMask = newCap - 1
            var newSlots = [Slot](repeating: Slot(key: Self.emptyKey, rank: 0, mergedID: 0), count: newCap)
            for slot in slots where slot.key != Self.emptyKey {
                var idx = Self.hashKey(slot.key) & newMask
                while newSlots[idx].key != Self.emptyKey {
                    idx = (idx + 1) & newMask
                }
                newSlots[idx] = slot
            }
            slots = newSlots
            mask = newMask
        }

        mutating func insert(key: UInt64, rank: UInt32, mergedID: UInt32) {
            if (count + 1) * 10 >= slots.count * 7 {
                rehash()
            }
            var idx = Self.hashKey(key) & mask
            while true {
                let existing = slots[idx].key
                if existing == Self.emptyKey {
                    slots[idx] = Slot(key: key, rank: rank, mergedID: mergedID)
                    count += 1
                    return
                }
                if existing == key {
                    slots[idx].rank = rank
                    slots[idx].mergedID = mergedID
                    return
                }
                idx = (idx + 1) & mask
            }
        }

        @inline(__always)
        func lookup(_ key: UInt64) -> MergeEntry? {
            var idx = Self.hashKey(key) & mask
            while true {
                let slot = slots[idx]
                if slot.key == Self.emptyKey {
                    return nil
                }
                if slot.key == key {
                    return MergeEntry(rank: slot.rank, mergedID: slot.mergedID)
                }
                idx = (idx + 1) & mask
            }
        }
    }

    private final class LazyBPEState: @unchecked Sendable {
        let mergeTable: FlatMergeTable
        let byteToSymbolID: [UInt32]
        let extraSymbolToVocabID: [Int?]

        init(mergeTable: FlatMergeTable, byteToSymbolID: [UInt32], extraSymbolToVocabID: [Int?]) {
            self.mergeTable = mergeTable
            self.byteToSymbolID = byteToSymbolID
            self.extraSymbolToVocabID = extraSymbolToVocabID
        }
    }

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

    private let vocabData: Data
    private let escapedVocabArena: [UInt8]
    private let fallbackVocab: [String: Int]?
    private let idToVocabSpan: [UInt64]
    private let idToVocabOverflow: [Int: String]
    private let staticPromptVocabIDs: [String: Int]
    private let newlineVocabID: Int?
    private let useVocabSymbolIDs: Bool
    private let mergesURL: URL
    private let mergesByteSize: Int64
    private let mergesLock = NSLock()
    private var _bpeState: LazyBPEState?
    private let byteToUnicodeUTF8: [[UInt8]]
    private let addedByContent: [String: AddedToken]
    private let addedByID: [Int: AddedToken]
    private let hasAddedTokens: Bool
    private let addedFirstByteMask: ByteBitmap256
    private let addedByFirstByte: [[AddedTokenSpan]]
    private let addedBytesArena: [UInt8]
    private let unicodeToByte: [UnicodeScalar: UInt8]
    let eosTokenIDs: Set<Int>

    private static let qwen2Pattern =
        "(?i:'s|'t|'re|'ve|'m|'ll|'d)|[^\\r\\n\\p{L}\\p{N}]?\\p{L}+|\\p{N}{1,3}| ?[^\\s\\p{L}\\p{N}]+[\\r\\n]*|\\s*[\\r\\n]+|\\s+(?!\\S)|\\s+"
    private static let sharedPreTokenizerRegex: NSRegularExpression = try! NSRegularExpression(pattern: qwen2Pattern, options: [])

    private static let knownStaticLanguages: Set<String> = [
        "Chinese", "English", "Japanese", "Korean", "Cantonese",
        "French", "German", "Spanish", "Russian", "Italian",
        "Portuguese", "Arabic", "Thai", "Vietnamese", "Indonesian",
    ]

    private static let staticPromptVocabKeys: [(key: String, bytes: [UInt8])] = {
        var keys = ["system", "user", "assistant", "language", "\u{010A}"]
        for lang in knownStaticLanguages.sorted() {
            keys.append("\u{0120}" + lang)
        }
        return keys.map { ($0, Array($0.utf8)) }
    }()

    @inline(__always)
    private static func packPair(_ first: UInt32, _ second: UInt32) -> UInt64 {
        (UInt64(first) << 32) | UInt64(second)
    }

    internal var hasLoadedMergesForTesting: Bool {
        mergesLock.withLock { _bpeState != nil }
    }

    internal func forceLoadMergesForTesting() {
        _ = ensureBPEState()
    }

    init(modelDirectory: URL) throws {
        let vocabURL = modelDirectory.appendingPathComponent("vocab.json")
        let mergesURL = modelDirectory.appendingPathComponent("merges.txt")
        let configURL = modelDirectory.appendingPathComponent("tokenizer_config.json")

        // Verify merges.txt exists & is readable without reading/parsing it eagerly.
        let mergesFD = Darwin.open(mergesURL.path, O_RDONLY)
        guard mergesFD >= 0 else {
            throw CocoaError(.fileReadNoSuchFile)
        }
        var mergesStat = stat()
        let statOK = Darwin.fstat(mergesFD, &mergesStat) == 0
        _ = Darwin.close(mergesFD)
        guard statOK, (mergesStat.st_mode & S_IFMT) == S_IFREG else {
            throw CocoaError(.fileReadNoSuchFile)
        }
        self.mergesURL = mergesURL
        self.mergesByteSize = Int64(mergesStat.st_size)

        let vocabData = try Data(contentsOf: vocabURL)
        self.vocabData = vocabData
        if let fastParsed = Self.parseFastVocabIndex(vocabData) {
            self.escapedVocabArena = fastParsed.escapedArena
            self.fallbackVocab = nil
            self.idToVocabSpan = fastParsed.idToSpan
            self.idToVocabOverflow = [:]
            self.staticPromptVocabIDs = fastParsed.staticIDs
            self.newlineVocabID = fastParsed.staticIDs["\u{010A}"]
            self.useVocabSymbolIDs = fastParsed.uniqueIDs
        } else if let fallback = try JSONSerialization.jsonObject(with: vocabData) as? [String: Int] {
            var escaped: [UInt8] = []
            var maxDenseID = -1
            for (_, id) in fallback where id >= 0 && id < 2_000_000 {
                if id > maxDenseID { maxDenseID = id }
            }
            var spans = [UInt64](repeating: Self.emptySpan, count: maxDenseID >= 0 ? (maxDenseID + 1) : 0)
            var overflowByID: [Int: String] = [:]
            var uniqueIDs = true
            for (token, id) in fallback {
                if id >= 0 && id < spans.count {
                    if spans[id] != Self.emptySpan { uniqueIDs = false }
                    let off = UInt32(escaped.count)
                    let utf8 = Array(token.utf8)
                    escaped.append(contentsOf: utf8)
                    spans[id] = Self.escapedSpanFlag | (UInt64(off) << 32) | UInt64(utf8.count)
                } else {
                    if overflowByID.updateValue(token, forKey: id) != nil { uniqueIDs = false }
                }
            }
            var staticIDs: [String: Int] = [:]
            for item in Self.staticPromptVocabKeys {
                if let id = fallback[item.key] { staticIDs[item.key] = id }
            }
            self.escapedVocabArena = escaped
            self.fallbackVocab = fallback
            self.idToVocabSpan = spans
            self.idToVocabOverflow = overflowByID
            self.staticPromptVocabIDs = staticIDs
            self.newlineVocabID = staticIDs["\u{010A}"]
            self.useVocabSymbolIDs = uniqueIDs
        } else {
            throw NSError(domain: "QwenBPETokenizer", code: 1, userInfo: [NSLocalizedDescriptionKey: "Invalid vocab.json"])
        }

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
        self.byteToUnicodeUTF8 = b2u.map { Array($0.utf8) }
    }

    private func ensureBPEState() -> LazyBPEState {
        mergesLock.lock()
        if let existing = _bpeState {
            mergesLock.unlock()
            return existing
        }
        let built = buildBPEState()
        _bpeState = built
        mergesLock.unlock()
        return built
    }

    private func buildLazyVocabTable() -> (table: FlatUTF8Table, overflowByString: [String: Int]) {
        if let fallback = fallbackVocab {
            var table = FlatUTF8Table(estimatedEntries: fallback.count, estimatedArenaBytes: max(256, vocabData.count / 2))
            var overflow: [String: Int] = [:]
            for (token, id) in fallback {
                if id >= 0 && id < Int(Self.extraSymbolBase) {
                    var copy = token
                    copy.withUTF8 { buf in
                        _ = table.insertOrUpdate(bytes: buf.baseAddress, count: buf.count, value: UInt32(id))
                    }
                } else {
                    overflow[token] = id
                }
            }
            return (table, overflow)
        }
        if useVocabSymbolIDs {
            var nonEmptyCount = 0
            for span in idToVocabSpan where span != Self.emptySpan { nonEmptyCount += 1 }
            var table = FlatUTF8Table(estimatedEntries: max(64, nonEmptyCount), estimatedArenaBytes: max(256, vocabData.count / 2))
            vocabData.withUnsafeBytes { rawData in
                let rawBase = rawData.bindMemory(to: UInt8.self).baseAddress
                escapedVocabArena.withUnsafeBufferPointer { escBuf in
                    let escBase = escBuf.baseAddress
                    for id in 0..<idToVocabSpan.count {
                        let packed = idToVocabSpan[id]
                        if packed == Self.emptySpan { continue }
                        let isEscaped = (packed & Self.escapedSpanFlag) != 0
                        let offset = Int((packed & ~Self.escapedSpanFlag) >> 32)
                        let len = Int(packed & 0xFFFF_FFFF)
                        let srcPtr: UnsafePointer<UInt8>?
                        if len == 0 {
                            srcPtr = nil
                        } else if isEscaped {
                            srcPtr = escBase?.advanced(by: offset)
                        } else {
                            srcPtr = rawBase?.advanced(by: offset)
                        }
                        table.insertUnique(bytes: srcPtr, count: len, value: UInt32(id))
                    }
                }
            }
            return (table, [:])
        }
        // Aliased IDs: scan vocabData so every distinct key (including ones sharing an ID) enters the table.
        if let aliased = Self.parseAllVocabEntriesIntoTable(vocabData) {
            return (aliased, [:])
        }
        return (FlatUTF8Table(estimatedEntries: 64, estimatedArenaBytes: 256), [:])
    }

    private func buildBPEState() -> LazyBPEState {
        let (vocabTable, vocabOverflowByString) = buildLazyVocabTable()
        let mergesData = (try? Data(contentsOf: mergesURL)) ?? Data()
        let uniqueIDs = useVocabSymbolIDs
        let estimatedLines = Self.countNewlines(in: mergesData) + 1
        var table = FlatMergeTable(estimatedCount: estimatedLines)
        var extraTable = FlatUTF8Table(
            estimatedEntries: uniqueIDs ? 64 : max(64, estimatedLines),
            estimatedArenaBytes: uniqueIDs ? 512 : max(512, mergesData.count / 2)
        )
        var extraToVocab: [Int?] = []
        var nextExtraID = Self.extraSymbolBase
        let vocabMask = vocabTable.mask

        var mergedScratch: [UInt8] = []
        mergedScratch.reserveCapacity(256)
        var rankIndex: UInt32 = 0

        vocabTable.slots.withUnsafeBufferPointer { vSlots in
            vocabTable.arena.withUnsafeBufferPointer { vArena in
                let vArenaBase = vArena.baseAddress

                @inline(__always)
                func lookupVocab(_ ptr: UnsafePointer<UInt8>?, _ len: Int) -> UInt32? {
                    FlatUTF8Table.lookupRaw(slots: vSlots, mask: vocabMask, arenaBase: vArenaBase, ptr: ptr, count: len)
                }

                @inline(__always)
                func internSymbolID(_ ptr: UnsafePointer<UInt8>, _ len: Int) -> UInt32 {
                    if uniqueIDs, let vid = lookupVocab(ptr, len), vid < Self.extraSymbolBase {
                        return vid
                    }
                    if let existing = extraTable.lookup(ptr, count: len) {
                        return existing
                    }
                    let assigned = nextExtraID
                    _ = extraTable.insertOrUpdate(bytes: ptr, count: len, value: assigned)
                    let mappedVocab: Int?
                    if let vid = lookupVocab(ptr, len) {
                        mappedVocab = Int(vid)
                    } else if !vocabOverflowByString.isEmpty {
                        let s = String(decoding: UnsafeBufferPointer(start: ptr, count: len), as: UTF8.self)
                        mappedVocab = vocabOverflowByString[s]
                    } else {
                        mappedVocab = nil
                    }
                    extraToVocab.append(mappedVocab)
                    nextExtraID &+= 1
                    return assigned
                }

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
                        let firstLen = spacePos - lineStart
                        let secondStart = spacePos + 1
                        let secondLen = lineEnd - secondStart
                        guard firstLen > 0 && secondLen > 0 else { continue }

                        let firstPtr = base.advanced(by: lineStart)
                        let secondPtr = base.advanced(by: secondStart)
                        let firstID = internSymbolID(firstPtr, firstLen)
                        let secondID = internSymbolID(secondPtr, secondLen)

                        let totalLen = firstLen + secondLen
                        mergedScratch.removeAll(keepingCapacity: true)
                        mergedScratch.append(contentsOf: UnsafeBufferPointer(start: firstPtr, count: firstLen))
                        mergedScratch.append(contentsOf: UnsafeBufferPointer(start: secondPtr, count: secondLen))
                        let mergedID: UInt32 = mergedScratch.withUnsafeBufferPointer { buf in
                            guard let ptr = buf.baseAddress else { return Self.unknownSymbolID }
                            return internSymbolID(ptr, totalLen)
                        }
                        let key = Self.packPair(firstID, secondID)
                        table.insert(key: key, rank: rankIndex, mergedID: mergedID)
                        rankIndex &+= 1
                    }
                }
            }
        }

        let b2s: [UInt32] = byteToUnicodeUTF8.map { bytes in
            bytes.withUnsafeBufferPointer { buf -> UInt32 in
                guard let ptr = buf.baseAddress else { return Self.unknownSymbolID }
                if uniqueIDs, let vid = vocabTable.lookup(ptr, count: buf.count), vid < Self.extraSymbolBase {
                    return vid
                }
                if let existing = extraTable.lookup(ptr, count: buf.count) {
                    return existing
                }
                let hasVocab: Bool
                if vocabTable.lookup(ptr, count: buf.count) != nil {
                    hasVocab = true
                } else if !vocabOverflowByString.isEmpty {
                    hasVocab = vocabOverflowByString[String(decoding: buf, as: UTF8.self)] != nil
                } else {
                    hasVocab = false
                }
                if hasVocab {
                    let assigned = nextExtraID
                    _ = extraTable.insertOrUpdate(bytes: ptr, count: buf.count, value: assigned)
                    if let vid = vocabTable.lookup(ptr, count: buf.count) {
                        extraToVocab.append(Int(vid))
                    } else {
                        extraToVocab.append(vocabOverflowByString[String(decoding: buf, as: UTF8.self)])
                    }
                    nextExtraID &+= 1
                    return assigned
                }
                return Self.unknownSymbolID
            }
        }

        return LazyBPEState(mergeTable: table, byteToSymbolID: b2s, extraSymbolToVocabID: extraToVocab)
    }

    @inline(__always)
    private func vocabID(for symbolID: UInt32, state: LazyBPEState) -> Int? {
        if symbolID == Self.unknownSymbolID { return nil }
        if useVocabSymbolIDs && symbolID < Self.extraSymbolBase {
            return Int(symbolID)
        }
        let extraIdx = Int(symbolID &- Self.extraSymbolBase)
        guard extraIdx >= 0 && extraIdx < state.extraSymbolToVocabID.count else { return nil }
        return state.extraSymbolToVocabID[extraIdx]
    }

    @inline(__always)
    private func vocabString(for id: Int) -> String? {
        if id >= 0 && id < idToVocabSpan.count {
            let packed = idToVocabSpan[id]
            if packed != Self.emptySpan {
                let isEscaped = (packed & Self.escapedSpanFlag) != 0
                let offset = Int((packed & ~Self.escapedSpanFlag) >> 32)
                let len = Int(packed & 0xFFFF_FFFF)
                if len == 0 { return "" }
                if isEscaped {
                    return escapedVocabArena.withUnsafeBufferPointer { buf in
                        guard let base = buf.baseAddress, offset >= 0, offset + len <= buf.count else { return "" }
                        return String(decoding: UnsafeBufferPointer(start: base.advanced(by: offset), count: len), as: UTF8.self)
                    }
                }
                return vocabData.withUnsafeBytes { raw in
                    guard let base = raw.bindMemory(to: UInt8.self).baseAddress, offset >= 0, offset + len <= raw.count else { return "" }
                    return String(decoding: UnsafeBufferPointer(start: base.advanced(by: offset), count: len), as: UTF8.self)
                }
            }
        }
        return idToVocabOverflow[id]
    }

    /// Resolves constant chat-template and standard language-prefix spans directly from `vocab.json`
    /// without parsing `merges.txt`, returning `nil` on any non-static, aliased, or missing entry.
    private func resolveStaticPromptSpan(_ span: String) -> [Int]? {
        if span == "\n" {
            guard let nl = newlineVocabID else { return nil }
            return [nl]
        }
        guard useVocabSymbolIDs, mergesByteSize >= 32 else { return nil }
        if span == "system\n" || span == "user\n" || span == "assistant\n" {
            let word = String(span.dropLast())
            guard let wordID = staticPromptVocabIDs[word],
                  let nlID = newlineVocabID else { return nil }
            return [wordID, nlID]
        }
        if span.hasPrefix("language ") {
            let lang = String(span.dropFirst("language ".count))
            guard Self.knownStaticLanguages.contains(lang),
                  let langWordID = staticPromptVocabIDs["language"],
                  let langValID = staticPromptVocabIDs["\u{0120}" + lang] else {
                return nil
            }
            return [langWordID, langValID]
        }
        return nil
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
            if systemContext.isEmpty, let staticSys = resolveStaticPromptSpan("system\n") {
                p.append(contentsOf: staticSys)
            } else {
                p.append(contentsOf: encodePlainSpan("system\n\(systemContext)"))
            }
            p.append(imEnd)
            p.append(contentsOf: resolveStaticPromptSpan("\n") ?? encodePlainSpan("\n"))
            p.append(imStart)
            p.append(contentsOf: resolveStaticPromptSpan("user\n") ?? encodePlainSpan("user\n"))
            p.append(audioStart)
            prefixIDs = p

            var s: [Int] = [audioEnd, imEnd]
            s.append(contentsOf: resolveStaticPromptSpan("\n") ?? encodePlainSpan("\n"))
            s.append(imStart)
            s.append(contentsOf: resolveStaticPromptSpan("assistant\n") ?? encodePlainSpan("assistant\n"))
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
            let body = String(assistantPrefix.dropLast(marker.count))
            if !body.isEmpty {
                suffixIDs.append(contentsOf: resolveStaticPromptSpan(body) ?? encodePlainSpan(body))
            }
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
        let state = ensureBPEState()
        let isASCII = rawSpan.utf8.allSatisfy { $0 < 0x80 }
        let normalized = isASCII ? rawSpan : rawSpan.precomposedStringWithCanonicalMapping
        let nsString = normalized as NSString
        let fullRange = NSRange(location: 0, length: nsString.length)
        let matches = Self.sharedPreTokenizerRegex.matches(in: normalized, options: [], range: fullRange)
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
                symbolIDs.append(state.byteToSymbolID[Int(byte)])
            }
            let n = symbolIDs.count
            if n == 0 { continue }
            if n == 1 {
                if let id = vocabID(for: symbolIDs[0], state: state) { result.append(id) }
                continue
            }
            if n == 2 {
                let firstID = symbolIDs[0]
                let secondID = symbolIDs[1]
                if firstID != Self.unknownSymbolID, secondID != Self.unknownSymbolID,
                   let entry = state.mergeTable.lookup(Self.packPair(firstID, secondID)) {
                    if let id = vocabID(for: entry.mergedID, state: state) { result.append(id) }
                } else {
                    if let id = vocabID(for: firstID, state: state) { result.append(id) }
                    if let id = vocabID(for: secondID, state: state) { result.append(id) }
                }
                continue
            }
            applyBPE(
                state: state,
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
        state: LazyBPEState,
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
                if let id = vocabID(for: sym, state: state) { output.append(id) }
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
            guard let entry = state.mergeTable.lookup(Self.packPair(firstID, secondID)) else { return }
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
            if let id = vocabID(for: symbols[cur], state: state) {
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

    /// Validates RFC-3629 UTF-8 byte sequence without allocating a Swift String.
    @inline(__always)
    private static func isValidUTF8(_ ptr: UnsafePointer<UInt8>, count: Int) -> Bool {
        var i = 0
        while i < count {
            let b0 = ptr[i]
            if b0 < 0x80 {
                i += 1
            } else if b0 >= 0xC2 && b0 <= 0xDF {
                guard i + 1 < count else { return false }
                let b1 = ptr[i + 1]
                guard (b1 & 0xC0) == 0x80 else { return false }
                i += 2
            } else if b0 >= 0xE0 && b0 <= 0xEF {
                guard i + 2 < count else { return false }
                let b1 = ptr[i + 1], b2 = ptr[i + 2]
                guard (b1 & 0xC0) == 0x80, (b2 & 0xC0) == 0x80 else { return false }
                if b0 == 0xE0 && b1 < 0xA0 { return false }
                if b0 == 0xED && b1 >= 0xA0 { return false }
                i += 3
            } else if b0 >= 0xF0 && b0 <= 0xF4 {
                guard i + 3 < count else { return false }
                let b1 = ptr[i + 1], b2 = ptr[i + 2], b3 = ptr[i + 3]
                guard (b1 & 0xC0) == 0x80, (b2 & 0xC0) == 0x80, (b3 & 0xC0) == 0x80 else { return false }
                if b0 == 0xF0 && b1 < 0x90 { return false }
                if b0 == 0xF4 && b1 > 0x8F { return false }
                i += 4
            } else {
                return false
            }
        }
        return true
    }

    /// Single-pass zero-hash RFC-8259 UTF-8 indexer for flat `[String: Int]` vocab.json maps.
    /// Populates dense `id -> span` directly referencing `vocabData` (zero String/hash allocations)
    /// and captures only the ~20 constant static prompt tokens for zero-merges prompt encoding.
    private static func parseFastVocabIndex(
        _ data: Data
    ) -> (idToSpan: [UInt64], escapedArena: [UInt8], staticIDs: [String: Int], uniqueIDs: Bool)? {
        data.withUnsafeBytes { raw -> (idToSpan: [UInt64], escapedArena: [UInt8], staticIDs: [String: Int], uniqueIDs: Bool)? in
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
            var escapedArena: [UInt8] = []
            escapedArena.reserveCapacity(1024)

            func parseKeySpan() -> (ptr: UnsafePointer<UInt8>?, len: Int, packed: UInt64)? {
                guard pos < count && base[pos] == 0x22 else { return nil } // '"'
                pos += 1
                let start = pos
                var hasEscape = false
                var hasNonASCII = false
                while pos < count {
                    let b = base[pos]
                    if b == 0x22 {
                        let end = pos
                        pos += 1
                        if !hasEscape {
                            let len = end - start
                            let ptr = len > 0 ? base.advanced(by: start) : nil
                            if hasNonASCII, let ptr, !Self.isValidUTF8(ptr, count: len) {
                                return nil
                            }
                            let packed = (UInt64(start) << 32) | UInt64(len)
                            return (ptr, len, packed)
                        }
                        if hasNonASCII {
                            let valid = escapeBuf.withUnsafeBufferPointer { buf -> Bool in
                                guard let p = buf.baseAddress else { return true }
                                return Self.isValidUTF8(p, count: buf.count)
                            }
                            if !valid { return nil }
                        }
                        let off = escapedArena.count
                        let len = escapeBuf.count
                        escapedArena.append(contentsOf: escapeBuf)
                        let packed = Self.escapedSpanFlag | (UInt64(off) << 32) | UInt64(len)
                        return (nil, len, packed)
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
                        if b >= 0x80 { hasNonASCII = true }
                        if hasEscape { escapeBuf.append(b) }
                        pos += 1
                    }
                }
                return nil
            }

            func parseNonNegativeDenseInt() -> Int? {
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
                        return nil
                    } else {
                        break
                    }
                }
                guard val >= 0 && val < 2_000_000 else { return nil }
                return Int(val)
            }

            skipWS()
            guard pos < count && base[pos] == 0x7B else { return nil }
            pos += 1
            skipWS()
            if pos < count && base[pos] == 0x7D {
                pos += 1
                skipWS()
                return pos == count ? ([], [], [:], true) : nil
            }

            let initialCap = min(2_000_000, max(256, count / 10))
            var spans = [UInt64](repeating: Self.emptySpan, count: initialCap)
            var maxID = -1
            var uniqueIDs = true
            var staticIDs: [String: Int] = [:]
            let staticTargets = Self.staticPromptVocabKeys

            @inline(__always)
            func maybeRecordStatic(_ ptr: UnsafePointer<UInt8>, _ len: Int, _ id: Int) {
                let first = ptr[0]
                if first != 0xC4 && first != 0x73 && first != 0x75 && first != 0x61 && first != 0x6C {
                    return
                }
                if len < 2 || len > 12 { return }
                for target in staticTargets where target.bytes.count == len && target.bytes[0] == first {
                    let matched = target.bytes.withUnsafeBufferPointer { tBuf -> Bool in
                        guard let tBase = tBuf.baseAddress else { return false }
                        return memcmp(tBase, ptr, len) == 0
                    }
                    if matched {
                        staticIDs[target.key] = id
                        return
                    }
                }
            }

            while pos < count {
                skipWS()
                guard let keyInfo = parseKeySpan() else { return nil }
                skipWS()
                guard pos < count && base[pos] == 0x3A else { return nil }
                pos += 1
                skipWS()
                guard let value = parseNonNegativeDenseInt() else { return nil }
                if value >= spans.count {
                    let newSize = min(2_000_000, max(value + 1, spans.count * 2))
                    spans.append(contentsOf: repeatElement(Self.emptySpan, count: newSize - spans.count))
                }
                if spans[value] != Self.emptySpan {
                    uniqueIDs = false
                }
                spans[value] = keyInfo.packed
                if value > maxID { maxID = value }

                if keyInfo.len >= 2 && keyInfo.len <= 12 {
                    if let ptr = keyInfo.ptr {
                        maybeRecordStatic(ptr, keyInfo.len, value)
                    } else if (keyInfo.packed & Self.escapedSpanFlag) != 0 {
                        let off = Int((keyInfo.packed & ~Self.escapedSpanFlag) >> 32)
                        escapedArena.withUnsafeBufferPointer { eBuf in
                            if let eBase = eBuf.baseAddress {
                                maybeRecordStatic(eBase.advanced(by: off), keyInfo.len, value)
                            }
                        }
                    }
                }

                skipWS()
                guard pos < count else { return nil }
                let sep = base[pos]
                if sep == 0x2C {
                    pos += 1
                    continue
                } else if sep == 0x7D {
                    pos += 1
                    skipWS()
                    guard pos == count else { return nil }
                    if maxID + 1 < spans.count {
                        spans.removeSubrange((maxID + 1)..<spans.count)
                    }
                    return (spans, escapedArena, staticIDs, uniqueIDs)
                } else {
                    return nil
                }
            }
            return nil
        }
    }

    /// Fallback table builder used only lazily when `vocab.json` has aliased IDs (`uniqueIDs == false`).
    private static func parseAllVocabEntriesIntoTable(_ data: Data) -> FlatUTF8Table? {
        guard let fallback = try? JSONSerialization.jsonObject(with: data) as? [String: Int] else {
            return nil
        }
        var table = FlatUTF8Table(estimatedEntries: fallback.count, estimatedArenaBytes: max(256, data.count / 2))
        for (token, id) in fallback where id >= 0 && id < Int(Self.extraSymbolBase) {
            var copy = token
            copy.withUTF8 { buf in
                _ = table.insertOrUpdate(bytes: buf.baseAddress, count: buf.count, value: UInt32(id))
            }
        }
        return table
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
