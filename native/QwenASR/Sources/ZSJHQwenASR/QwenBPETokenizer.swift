import Foundation

/// Pure Foundation Byte-Level BPE tokenizer for Qwen2 / Qwen3-ASR checkpoints.
/// Loads vocab.json, merges.txt, and tokenizer_config.json read-only without mutating disk.
final class QwenBPETokenizer {
    private struct Pair: Hashable {
        let first: String
        let second: String
    }

    private struct AddedToken {
        let id: Int
        let content: String
        let special: Bool
    }

    private let vocab: [String: Int]
    private let idToVocab: [Int: String]
    private let mergeRanks: [Pair: Int]
    private let addedByContent: [String: AddedToken]
    private let addedByID: [Int: AddedToken]
    private let sortedAddedContents: [String]
    private let byteToUnicode: [String]
    private let unicodeToByte: [UnicodeScalar: UInt8]
    private let preTokenizerRegex: NSRegularExpression
    let eosTokenIDs: Set<Int>

    private static let qwen2Pattern =
        "(?i:'s|'t|'re|'ve|'m|'ll|'d)|[^\\r\\n\\p{L}\\p{N}]?\\p{L}+|\\p{N}{1,3}| ?[^\\s\\p{L}\\p{N}]+[\\r\\n]*|\\s*[\\r\\n]+|\\s+(?!\\S)|\\s+"

    init(modelDirectory: URL) throws {
        let vocabURL = modelDirectory.appendingPathComponent("vocab.json")
        let mergesURL = modelDirectory.appendingPathComponent("merges.txt")
        let configURL = modelDirectory.appendingPathComponent("tokenizer_config.json")

        let vocabData = try Data(contentsOf: vocabURL)
        guard let rawVocab = try JSONSerialization.jsonObject(with: vocabData) as? [String: Int] else {
            throw NSError(domain: "QwenBPETokenizer", code: 1, userInfo: [NSLocalizedDescriptionKey: "Invalid vocab.json"])
        }
        self.vocab = rawVocab
        var reverseVocab: [Int: String] = [:]
        reverseVocab.reserveCapacity(rawVocab.count)
        for (token, id) in rawVocab {
            reverseVocab[id] = token
        }
        self.idToVocab = reverseVocab

        let mergesText = try String(contentsOf: mergesURL, encoding: .utf8)
        var ranks: [Pair: Int] = [:]
        var rankIndex = 0
        mergesText.enumerateLines { line, _ in
            if line.isEmpty || line.hasPrefix("#") { return }
            guard let space = line.firstIndex(of: " ") else { return }
            let first = String(line[..<space])
            let second = String(line[line.index(after: space)...])
            if !first.isEmpty && !second.isEmpty {
                ranks[Pair(first: first, second: second)] = rankIndex
                rankIndex += 1
            }
        }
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
        self.preTokenizerRegex = try NSRegularExpression(pattern: Self.qwen2Pattern, options: [])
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
            guard let symbol = idToVocab[id] else { continue }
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
            var symbols: [String] = []
            symbols.reserveCapacity(piece.utf8.count)
            for byte in piece.utf8 {
                symbols.append(byteToUnicode[Int(byte)])
            }
            for merged in applyBPE(symbols) {
                if let id = vocab[merged] {
                    result.append(id)
                }
            }
        }
        return result
    }

    private func applyBPE(_ initial: [String]) -> [String] {
        guard initial.count > 1 else { return initial }
        var word = initial
        while word.count > 1 {
            var bestRank = Int.max
            var bestPair: Pair?
            for i in 0..<(word.count - 1) {
                let candidate = Pair(first: word[i], second: word[i + 1])
                if let rank = mergeRanks[candidate], rank < bestRank {
                    bestRank = rank
                    bestPair = candidate
                }
            }
            guard let pair = bestPair else { break }
            var nextWord: [String] = []
            nextWord.reserveCapacity(word.count)
            var index = 0
            while index < word.count {
                if index < word.count - 1 && word[index] == pair.first && word[index + 1] == pair.second {
                    nextWord.append(pair.first + pair.second)
                    index += 2
                } else {
                    nextWord.append(word[index])
                    index += 1
                }
            }
            word = nextWord
        }
        return word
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
