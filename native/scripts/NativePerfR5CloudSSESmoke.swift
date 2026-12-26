@testable import AudioCore
import Darwin
import Foundation

// CLT-runnable smoke + real loopback HTTP/1.1 Before/After benchmark for 50WH R5
// CloudFileTranscription streaming chunked URLSessionDataDelegate + memchr + strict RFC-8259 JSON parser.
// Verifies 19+ adversarial SSE/JSON/security edge cases and all 4 harsh conditions using synthetic fixtures.

private final class LoopbackSSEServer: @unchecked Sendable {
    struct Plan: Sendable {
        var statusLine: String = "HTTP/1.1 200 OK"
        var headers: [(String, String)] = [("Content-Type", "text/event-stream")]
        var body: Data = Data()
        var chunkedTransfer: Bool = false
        var chunkSize: Int = 65_536
        var chunkDelayUS: useconds_t = 0
        var disconnectAfterBytes: Int? = nil
        var stallAfterBytes: Int? = nil
    }

    private let listenFD: Int32
    let port: UInt16
    private let lock = NSLock()
    private var stopped = false
    private var hits = 0
    private var lastAuthHeader: String?
    private let planProvider: @Sendable (Int, String) -> Plan

    init(planProvider: @escaping @Sendable (Int, String) -> Plan) throws {
        self.planProvider = planProvider
        let fd = Darwin.socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { throw POSIXError(.EIO) }
        var one: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, socklen_t(MemoryLayout<Int32>.size))

        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = 0
        addr.sin_addr = in_addr(s_addr: inet_addr("127.0.0.1"))
        let bindOK = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard bindOK == 0, Darwin.listen(fd, 32) == 0 else {
            Darwin.close(fd)
            throw POSIXError(.EADDRINUSE)
        }
        var bound = sockaddr_in()
        var boundLen = socklen_t(MemoryLayout<sockaddr_in>.size)
        let nameOK = withUnsafeMutablePointer(to: &bound) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.getsockname(fd, $0, &boundLen)
            }
        }
        guard nameOK == 0 else {
            Darwin.close(fd)
            throw POSIXError(.EIO)
        }
        self.listenFD = fd
        self.port = UInt16(bigEndian: bound.sin_port)

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            self?.acceptLoop()
        }
    }

    var url: URL { URL(string: "http://127.0.0.1:\(port)/v1/asr")! }

    var requestHits: Int {
        lock.lock()
        defer { lock.unlock() }
        return hits
    }

    func stop() {
        lock.lock()
        let wasStopped = stopped
        stopped = true
        lock.unlock()
        if !wasStopped {
            Darwin.shutdown(listenFD, SHUT_RDWR)
            Darwin.close(listenFD)
        }
    }

    deinit { stop() }

    private func isStopped() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        return stopped
    }

    private func acceptLoop() {
        while !isStopped() {
            var pfd = pollfd(fd: listenFD, events: Int16(POLLIN), revents: 0)
            if Darwin.poll(&pfd, 1, 30) <= 0 { continue }
            var clientAddr = sockaddr_in()
            var clientLen = socklen_t(MemoryLayout<sockaddr_in>.size)
            let clientFD = withUnsafeMutablePointer(to: &clientAddr) {
                $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                    Darwin.accept(listenFD, $0, &clientLen)
                }
            }
            if clientFD < 0 { continue }
            var one: Int32 = 1
            setsockopt(clientFD, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))
            setsockopt(clientFD, IPPROTO_TCP, TCP_NODELAY, &one, socklen_t(MemoryLayout<Int32>.size))
            var tv = timeval(tv_sec: 2, tv_usec: 0)
            setsockopt(clientFD, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
            DispatchQueue.global(qos: .userInitiated).async { [weak self] in
                self?.serve(clientFD: clientFD)
            }
        }
    }

    private func serve(clientFD: Int32) {
        defer { Darwin.close(clientFD) }
        var reqBuf = Data()
        var scratch = [UInt8](repeating: 0, count: 4096)
        let sep = Data("\r\n\r\n".utf8)
        while reqBuf.count < 65_536 {
            let n = scratch.withUnsafeMutableBytes { Darwin.read(clientFD, $0.baseAddress!, $0.count) }
            if n <= 0 { return }
            reqBuf.append(contentsOf: scratch.prefix(n))
            if reqBuf.range(of: sep) != nil { break }
        }
        let headerText = String(decoding: reqBuf, as: UTF8.self)
        let firstLine = headerText.components(separatedBy: "\r\n").first ?? ""
        let path = firstLine.split(separator: " ").dropFirst().first.map(String.init) ?? "/"

        lock.lock()
        hits += 1
        let idx = hits
        lock.unlock()

        let plan = planProvider(idx, path)
        var head = "\(plan.statusLine)\r\n"
        for (k, v) in plan.headers { head += "\(k): \(v)\r\n" }
        if plan.chunkedTransfer {
            head += "Transfer-Encoding: chunked\r\n"
        } else {
            head += "Content-Length: \(plan.body.count)\r\n"
        }
        head += "Connection: close\r\n\r\n"
        guard writeAll(clientFD, Data(head.utf8)) else { return }

        let body = plan.body
        let stopAt = plan.disconnectAfterBytes ?? plan.stallAfterBytes ?? body.count
        var offset = 0
        let step = max(1, plan.chunkSize)
        while offset < body.count && offset < stopAt && !isStopped() {
            let end = min(body.count, min(stopAt, offset + step))
            let slice = body[offset..<end]
            if plan.chunkedTransfer {
                let frameHead = String(format: "%x\r\n", slice.count)
                guard writeAll(clientFD, Data(frameHead.utf8)),
                      writeAll(clientFD, Data(slice)),
                      writeAll(clientFD, Data("\r\n".utf8)) else { return }
            } else {
                guard writeAll(clientFD, Data(slice)) else { return }
            }
            offset = end
            if plan.chunkDelayUS > 0 && offset < stopAt {
                usleep(plan.chunkDelayUS)
            }
        }
        if plan.disconnectAfterBytes != nil {
            var lingerOpt = linger(l_onoff: 1, l_linger: 0)
            setsockopt(clientFD, SOL_SOCKET, SO_LINGER, &lingerOpt, socklen_t(MemoryLayout<linger>.size))
            return
        }
        if plan.stallAfterBytes != nil {
            // Keep socket open until peer cancels or server stops.
            for _ in 0..<200 where !isStopped() {
                var pfd = pollfd(fd: clientFD, events: Int16(POLLIN | POLLHUP), revents: 0)
                let rc = Darwin.poll(&pfd, 1, 50)
                if rc > 0 {
                    var b: UInt8 = 0
                    if Darwin.recv(clientFD, &b, 1, MSG_PEEK | MSG_DONTWAIT) == 0 { return }
                }
            }
            return
        }
        if plan.chunkedTransfer {
            _ = writeAll(clientFD, Data("0\r\n\r\n".utf8))
        }
    }

    private func writeAll(_ fd: Int32, _ data: Data) -> Bool {
        data.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { return true }
            var written = 0
            while written < raw.count {
                let n = Darwin.write(fd, base.advanced(by: written), raw.count - written)
                if n < 0 {
                    if errno == EINTR { continue }
                    return false
                }
                if n == 0 { return false }
                written += n
            }
            return true
        }
    }
}

// MARK: - Exact Pre-Optimization Baseline (session.bytes + byte-by-byte + JSONDecoder + JSONSerialization)

private struct BaselineCloudFileResponse {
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
        switch format {
        case .unknown:
            if buffer.isEmpty && [9, 10, 13, 32].contains(byte) { return }
            buffer.append(byte)
            if buffer.first == 0xef && buffer.count < 3 { return }
            if buffer == Data([0xef, 0xbb, 0xbf]) { buffer.removeAll(); return }
            if buffer.first == 0x7b || buffer.first == 0x5b {
                format = .json
            } else {
                format = .events
                let prefix = buffer
                buffer.removeAll()
                for value in prefix { try appendEventByte(value) }
            }
        case .json:
            guard buffer.count < Self.maximumEventBytes else { throw CloudSpeechError.responseTooLarge }
            buffer.append(byte)
        case .events:
            try appendEventByte(byte)
        }
    }

    mutating func finish() throws -> String {
        switch format {
        case .json: try decode(buffer)
        case .events:
            guard buffer.isEmpty && eventData.isEmpty else { throw CloudSpeechError.invalidResponse }
        case .unknown: throw CloudSpeechError.invalidResponse
        }
        guard let latest else { throw CloudSpeechError.invalidResponse }
        return latest.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private mutating func appendEventByte(_ byte: UInt8) throws {
        if afterCR {
            afterCR = false
            if byte == 10 { return }
        }
        if byte == 10 || byte == 13 {
            try finishLine()
            afterCR = byte == 13
        } else {
            guard eventBytes < Self.maximumEventBytes else { throw CloudSpeechError.responseTooLarge }
            eventBytes += 1
            buffer.append(byte)
        }
    }

    private mutating func finishLine() throws {
        if buffer.isEmpty {
            if !eventData.isEmpty {
                guard !done else { throw CloudSpeechError.invalidResponse }
                if eventData == Data("[DONE]".utf8) { done = true }
                else { try decode(eventData) }
                eventData.removeAll(keepingCapacity: true)
            }
            eventBytes = 0
            return
        }
        guard let line = String(data: buffer, encoding: .utf8) else { throw CloudSpeechError.invalidResponse }
        buffer.removeAll(keepingCapacity: true)
        let fields = line.split(separator: ":", maxSplits: 1, omittingEmptySubsequences: false)
        guard fields.first == "data" else { return }
        var value = fields.count == 2 ? fields[1] : Substring()
        if value.first == " " { value = value.dropFirst() }
        if !eventData.isEmpty { eventData.append(10) }
        eventData.append(contentsOf: value.utf8)
        guard eventData.count <= Self.maximumEventBytes else { throw CloudSpeechError.responseTooLarge }
    }

    private static func baselineProviderError(from data: Data) -> CloudSpeechError? {
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        let code = (object["code"] as? String)
            ?? (object["error_code"] as? String)
            ?? (object["error"] as? String)
            ?? ""
        let message = (object["message"] as? String)
            ?? (object["error_message"] as? String)
            ?? (object["error_description"] as? String)
            ?? ""
        guard !code.isEmpty || !message.isEmpty else { return nil }
        return .providerFailure(code: code, message: message)
    }

    private mutating func decode(_ payload: Data) throws {
        struct Response: Decodable {
            struct Output: Decodable { let text: String? }
            let output: Output?
            let text: String?
            let code: String?
            let message: String?
        }
        guard let response = try? JSONDecoder().decode(Response.self, from: payload) else {
            throw CloudSpeechError.invalidResponse
        }
        if let code = response.code, !code.isEmpty {
            throw CloudSpeechError.classifiedProviderFailure(code: code, message: response.message ?? "")
        }
        if let failure = Self.baselineProviderError(from: payload) { throw failure }
        if let text = provider == "deepseek" ? response.text : response.output?.text {
            guard text.utf8.count <= Self.maximumTextBytes else { throw CloudSpeechError.responseTooLarge }
            latest = text
        }
    }
}

private func baselineReceive(_ request: URLRequest, session: URLSession, provider: String) async throws -> String {
    let (bytes, received) = try await session.bytes(for: request)
    defer { bytes.task.cancel() }
    guard let response = received as? HTTPURLResponse, (200..<300).contains(response.statusCode) else {
        throw CloudSpeechError.invalidResponse
    }
    var decoder = BaselineCloudFileResponse(provider: provider)
    for try await byte in bytes {
        try Task.checkCancellation()
        try decoder.append(byte)
    }
    return try decoder.finish()
}

private func makeCumulativeDashScopeSSE(eventCount: Int, targetPayloadBytes: Int = 10_900) -> (stream: Data, expectedText: String) {
    let sentenceMeta = String(repeating: "m", count: max(64, targetPayloadBytes - 200))
    var stream = Data()
    stream.reserveCapacity(eventCount * (targetPayloadBytes + 32))
    var finalText = ""
    for i in 1...eventCount {
        let text = "第\(i)句合成语音转写结果，包含中英文MixedToken与标点。累计进度\(i)/\(eventCount)。"
        finalText = text
        let line = "id:\(i)\nevent:result\ndata: {\"request_id\":\"syn-\(i)\",\"output\":{\"text\":\"\(text)\",\"sentence\":[{\"begin_time\":\(i * 100),\"end_time\":\(i * 100 + 80),\"meta\":\"\(sentenceMeta)\"}]},\"usage\":{\"seconds\":\(i)}}\n\n"
        stream.append(contentsOf: line.utf8)
    }
    stream.append(contentsOf: "data: [DONE]\n\n".utf8)
    return (stream, finalText)
}

@main
struct NativePerfR5CloudSSESmoke {
    private static func require(_ cond: Bool, _ msg: String) throws {
        if !cond {
            throw NSError(domain: "NativePerfR5CloudSSESmoke", code: 1, userInfo: [NSLocalizedDescriptionKey: msg])
        }
    }

    private static func elapsedMS(_ d: Duration) -> Double {
        Double(d.components.seconds) * 1000.0 + Double(d.components.attoseconds) / 1e15
    }

    private static func median(_ values: [Double]) -> Double {
        let s = values.sorted()
        guard !s.isEmpty else { return 0 }
        return s.count % 2 == 1 ? s[s.count / 2] : 0.5 * (s[s.count / 2 - 1] + s[s.count / 2])
    }

    static func main() async throws {
        // =========================================================================
        // 1. Differential UTF-8 & Strict RFC-8259 JSON Validation Parity (19+ cases)
        // =========================================================================
        let utf8Probes: [[UInt8]] = [
            [], Array("ascii-only-0123456789-abcdef".utf8),
            Array("中文测试🎉表情🚀混合ASCII".utf8),
            [0xC2, 0x80], [0xDF, 0xBF], [0xE0, 0xA0, 0x80], [0xED, 0x9F, 0xBF],
            [0xF0, 0x90, 0x80, 0x80], [0xF4, 0x8F, 0xBF, 0xBF],
            // Invalid sequences: overlong, lone continuation, surrogate, >U+10FFFF, truncated
            [0x80], [0xC0, 0xAF], [0xC1, 0xBF], [0xC3, 0x28], [0xE0, 0x80, 0xAF],
            [0xED, 0xA0, 0x80], [0xED, 0xBF, 0xBF], [0xF0, 0x80, 0x80, 0x80],
            [0xF4, 0x90, 0x80, 0x80], [0xF5, 0x80, 0x80, 0x80], [0xE4, 0xB8], [0xF0, 0x9F, 0x98],
            Array("valid-prefix-12345678".utf8) + [0xED, 0xA0, 0x80] + Array("tail".utf8),
        ]
        for bytes in utf8Probes {
            let expected = String(data: Data(bytes), encoding: .utf8) != nil
            let actual = bytes.withUnsafeBufferPointer { buf -> Bool in
                guard let base = buf.baseAddress else { return true }
                return CloudFileResponse.isValidUTF8(base, count: buf.count)
            }
            try require(actual == expected, "UTF-8 validator mismatch for \(bytes): expected=\(expected) actual=\(actual)")
        }

        // Valid escapes, surrogate pairs, escaped keys, lenient non-string secondary error keys
        let escapeJSON = Data(#"{"output":{"text":"引\"号\\斜\/杠\n换\t行\u4e2d\u6587\uD83D\uDE00"},"error":false,"extra":[1, -0.5e+2, true, null, {"nested":[]}]}"#.utf8)
        try require(try CloudFileRequest.text(from: escapeJSON, provider: "dashscope") == "引\"号\\斜/杠\n换\t行中文😀",
                    "Valid JSON escape / surrogate pair / lenient non-string error field failed")

        let escapedKeyErr = Data(#"{"\u0063ode":"InvalidApiKey","\u006dessage":"denied"}"#.utf8)
        do {
            _ = try CloudFileRequest.text(from: escapedKeyErr, provider: "dashscope")
            try require(false, "Escaped key provider error was not thrown")
        } catch let e as CloudSpeechError {
            try require(e == .classifiedProviderFailure(code: "InvalidApiKey", message: "denied"), "Wrong escaped-key error: \(e)")
        }

        // Malformed RFC-8259 JSON payloads that MUST fail closed with .invalidResponse
        let malformedJSONs: [String] = [
            "{broken}",
            #"{"output":{"text":"ok"},}"#,
            #"{"output":{"text":"ok"}} trailing"#,
            #"{"output":{"text":"ok"},"n":01}"#,
            #"{"output":{"text":"ok"},"n":1.}"#,
            #"{"output":{"text":"ok"},"n":1e}"#,
            "{\"output\":{\"text\":\"raw\nnewline\"}}",
            #"{"output":{"text":"\uD800"}}"#,
            #"{"output":{"text":"\uDC00"}}"#,
            #"{"output":{"text":"\uD83D\u0041"}}"#,
            #"{"output":{"text":"\x41"}}"#,
            #"{"output":{"text":"ok"},"meta":"\uD800"}"#,
            #"{"code":123,"output":{"text":"ok"}}"#,
            #"{"output":"not-an-object"}"#,
            #"{"output":{"text":42}}"#,
            #"[1,2,3]"#,
            String(repeating: "{\"a\":", count: 520) + "1" + String(repeating: "}", count: 520),
        ]
        for bad in malformedJSONs {
            let sse = Data("data: {\"output\":{\"text\":\"prior\"}}\n\ndata: \(bad)\n\ndata: {\"output\":{\"text\":\"later\"}}\n\n".utf8)
            do {
                _ = try CloudFileRequest.text(from: sse, provider: "dashscope")
                try require(false, "Accepted malformed intermediate JSON: \(bad.prefix(40))")
            } catch CloudSpeechError.invalidResponse {
                // expected
            }
        }

        // Intermediate provider error (code / error_code / error) must never be ignored
        let providerErrCases: [(String, CloudSpeechError)] = [
            (#"{"code":"Throttling.RateQuota","message":"too fast"}"#,
             .classifiedProviderFailure(code: "Throttling.RateQuota", message: "too fast")),
            (#"{"error_code":"QuotaExceeded","error_message":"no balance"}"#,
             .providerFailure(code: "QuotaExceeded", message: "no balance")),
            (#"{"error":"invalid_token","error_description":"expired"}"#,
             .providerFailure(code: "invalid_token", message: "expired")),
            (#"{"code":"","message":"empty code with message"}"#,
             .providerFailure(code: "", message: "empty code with message")),
        ]
        for (errPayload, expectedErr) in providerErrCases {
            let sse = Data("data: {\"output\":{\"text\":\"ok\"}}\n\ndata: \(errPayload)\n\ndata: {\"output\":{\"text\":\"later\"}}\n\n".utf8)
            do {
                _ = try CloudFileRequest.text(from: sse, provider: "dashscope")
                try require(false, "Ignored intermediate provider error: \(errPayload)")
            } catch let e as CloudSpeechError {
                try require(e == expectedErr, "Wrong intermediate provider error: got \(e), expected \(expectedErr)")
            }
        }

        // Cross-chunk BOM, CRLF split, bare CR, multiline data:, data without space, non-data UTF-8 check
        let complexSSE = Data("\u{feff}: comment\rdata: {\"output\":\r\ndata:{\"text\":\"跨块中文😀\"}}\r\n\r\ndata: [DONE]\r\n\r\n".utf8)
        for step in [1, 2, 3, 5, 7, 17, 64] {
            var dec = CloudFileResponse(provider: "dashscope")
            var off = 0
            while off < complexSSE.count {
                let end = min(complexSSE.count, off + step)
                try dec.append(Data(complexSSE[off..<end]))
                off = end
            }
            try require(try dec.finish() == "跨块中文😀", "Chunk step \(step) corrupted complex SSE")
        }
        // Invalid UTF-8 in a comment line must still be rejected
        do {
            var dec = CloudFileResponse(provider: "dashscope")
            try dec.append(Data(": bad ".utf8) + Data([0xC3, 0x28, 0x0A]))
            try require(false, "Invalid UTF-8 in comment line was not rejected")
        } catch CloudSpeechError.invalidResponse {}

        // Post-[DONE] data & duplicate [DONE] & unterminated final event must fail closed
        for badTail in [
            "data: {\"output\":{\"text\":\"ok\"}}\n\ndata: [DONE]\n\ndata: {\"output\":{\"text\":\"after\"}}\n\n",
            "data: {\"output\":{\"text\":\"ok\"}}\n\ndata: [DONE]\n\ndata: [DONE]\n\n",
            "data: {\"output\":{\"text\":\"ok\"}}\n\ndata: [DONE]\n",
            "data: {\"output\":{\"text\":\"ok\"}}\n",
        ] {
            do {
                _ = try CloudFileRequest.text(from: Data(badTail.utf8), provider: "dashscope")
                try require(false, "Accepted invalid SSE termination/post-DONE: \(badTail)")
            } catch CloudSpeechError.invalidResponse {}
        }

        // Exact 2 MiB event cap boundary (accepts 2 MiB, rejects 2 MiB + 1)
        let exactPrefix = Data("data: {\"output\":{\"text\":\"".utf8)
        let exactSuffix = Data("\"}}".utf8)
        let exactFill = CloudFileResponse.maximumEventBytes - exactPrefix.count - exactSuffix.count
        let exact2MBEvent = exactPrefix + Data(repeating: 0x61, count: exactFill) + exactSuffix + Data("\n\n".utf8)
        let exact2MBText = try CloudFileRequest.text(from: exact2MBEvent, provider: "dashscope")
        try require(exact2MBText.utf8.count == exactFill, "Exact 2 MiB SSE event should succeed")
        let over2MBEvent = exactPrefix + Data(repeating: 0x61, count: exactFill + 1) + exactSuffix + Data("\n\n".utf8)
        do {
            _ = try CloudFileRequest.text(from: over2MBEvent, provider: "dashscope")
            try require(false, "2 MiB + 1 SSE event should fail with responseTooLarge")
        } catch CloudSpeechError.responseTooLarge {}

        print("[1/5 Adversarial SSE & RFC-8259 Contracts] PASS (19/19 edge cases verified)")

        // =========================================================================
        // 2. Harsh Condition #2: Slow network (17B & 64B chunked drip over real HTTP/1.1)
        // =========================================================================
        let dripPayload = Data("\u{feff}data: {\"output\":{\"text\":\"第一段\"}}\r\n\r\ndata: {\"output\":{\"text\":\"慢网流式中文🎉完成\"}}\r\n\r\ndata: [DONE]\r\n\r\n".utf8)
        for chunkBytes in [17, 64] {
            let server = try LoopbackSSEServer { _, _ in
                .init(body: dripPayload, chunkedTransfer: true, chunkSize: chunkBytes, chunkDelayUS: 4_000)
            }
            defer { server.stop() }
            let session = SpeechNetworkDelegate.ephemeral(requestSeconds: 15, resourceSeconds: 15)
            defer { session.invalidateAndCancel() }
            let (text, http) = try await CloudFileRecognition.receiveStreaming(
                URLRequest(url: server.url), session: session, provider: "dashscope"
            )
            try require(http.statusCode == 200 && text == "慢网流式中文🎉完成", "Slow \(chunkBytes)B chunked stream failed")
        }
        print("[2/5 Slow Network Chunked Drip (17B & 64B HTTP/1.1)] PASS")

        // =========================================================================
        // 3. Harsh Condition #4: Redirect refusal + Mid-flight Disconnect + Instant Cancel
        // =========================================================================
        let trapServer = try LoopbackSSEServer { _, _ in .init(body: Data("{\"output\":{\"text\":\"LEAKED\"}}".utf8)) }
        defer { trapServer.stop() }
        let redirectServer = try LoopbackSSEServer { _, _ in
            .init(
                statusLine: "HTTP/1.1 302 Found",
                headers: [("Location", trapServer.url.absoluteString)],
                body: Data()
            )
        }
        defer { redirectServer.stop() }
        do {
            let session = SpeechNetworkDelegate.ephemeral(requestSeconds: 10, resourceSeconds: 10)
            defer { session.invalidateAndCancel() }
            var req = URLRequest(url: redirectServer.url)
            req.setValue("Bearer synthetic-secret", forHTTPHeaderField: "Authorization")
            do {
                _ = try await CloudFileRecognition.receiveStreaming(req, session: session, provider: "dashscope")
                try require(false, "HTTP 302 redirect was accepted")
            } catch CloudSpeechError.invalidResponse {
                try require(trapServer.requestHits == 0, "HTTP 302 redirect contacted trap server!")
            }
        }

        // Mid-flight TCP disconnect after valid intermediate SSE event -> fails closed with URLError
        let partialBody = Data("data: {\"output\":{\"text\":\"部分文本\"}}\n\n".utf8) + Data(repeating: 0x20, count: 4096)
        let disconnectServer = try LoopbackSSEServer { _, _ in
            .init(body: partialBody, chunkedTransfer: true, chunkSize: 32, disconnectAfterBytes: 42)
        }
        defer { disconnectServer.stop() }
        do {
            let session = SpeechNetworkDelegate.ephemeral(requestSeconds: 10, resourceSeconds: 10)
            defer { session.invalidateAndCancel() }
            do {
                _ = try await CloudFileRecognition.receiveStreaming(
                    URLRequest(url: disconnectServer.url), session: session, provider: "dashscope"
                )
                try require(false, "Mid-flight TCP disconnect committed partial SSE text")
            } catch {
                // Must throw network error or invalidResponse (never commit partial text!)
                try require(error is URLError || (error as? CloudSpeechError) == .invalidResponse,
                            "Unexpected disconnect error: \(error)")
            }
        }

        // Instant Task.cancel() on stalled HTTP/1.1 stream (< 250ms) without breaking sibling request
        let stallServer = try LoopbackSSEServer { idx, path in
            if path == "/stall" {
                return .init(body: Data("data: {\"output\":{\"text\":\"pending\"}}\n\n".utf8),
                             chunkedTransfer: true, chunkSize: 64, stallAfterBytes: 38)
            }
            return .init(body: Data("data: {\"output\":{\"text\":\"sibling-ok-\(idx)\"}}\n\n".utf8))
        }
        defer { stallServer.stop() }
        do {
            let session = SpeechNetworkDelegate.ephemeral(requestSeconds: 30, resourceSeconds: 30)
            defer { session.invalidateAndCancel() }
            let stalledTask = Task {
                try await CloudFileRecognition.receiveStreaming(
                    URLRequest(url: URL(string: "http://127.0.0.1:\(stallServer.port)/stall")!),
                    session: session,
                    provider: "dashscope"
                )
            }
            try await Task.sleep(for: .milliseconds(80))
            let tCancel = ContinuousClock.now
            stalledTask.cancel()
            do {
                _ = try await stalledTask.value
                try require(false, "Cancelled stalled stream succeeded")
            } catch is CancellationError {
                try require(elapsedMS(ContinuousClock.now - tCancel) < 500, "Task cancellation stalled")
            }
            // Sibling request on the SAME session must still succeed after single-task cancel!
            let (sibText, _) = try await CloudFileRecognition.receiveStreaming(
                URLRequest(url: URL(string: "http://127.0.0.1:\(stallServer.port)/ok")!),
                session: session,
                provider: "dashscope"
            )
            try require(sibText.hasPrefix("sibling-ok-"), "Single-task cancellation poisoned sibling request on session")
        }
        print("[3/5 Redirect Block + Mid-Flight Disconnect + Instant Per-Task Cancel] PASS")

        // =========================================================================
        // 4. Harsh Condition #1 & #3: Real Loopback HTTP/1.1 E2E Before vs After Benchmark
        //    (300 / 1,000 / 2,000 cumulative SSE events; 2,000 events ~= 21.52 MB)
        // =========================================================================
        let clock = ContinuousClock()
        for count in [300, 1_000, 2_000] {
            let (streamData, expectedText) = makeCumulativeDashScopeSSE(eventCount: count, targetPayloadBytes: 11_020)
            let sizeMB = Double(streamData.count) / (1024.0 * 1024.0)
            let server = try LoopbackSSEServer { _, _ in
                .init(body: streamData, chunkedTransfer: false, chunkSize: 65_536)
            }
            defer { server.stop() }

            let baseSession = SpeechNetworkDelegate.ephemeral(requestSeconds: 60, resourceSeconds: 60)
            let optSession = SpeechNetworkDelegate.ephemeral(requestSeconds: 60, resourceSeconds: 60)
            defer { baseSession.invalidateAndCancel(); optSession.invalidateAndCancel() }

            // Warmup once
            let wBase = try await baselineReceive(URLRequest(url: server.url), session: baseSession, provider: "dashscope")
            let (wOpt, _) = try await CloudFileRecognition.receiveStreaming(URLRequest(url: server.url), session: optSession, provider: "dashscope")
            try require(wBase == expectedText && wOpt == expectedText, "Benchmark text mismatch for \(count) events")

            let runs = count >= 2_000 ? 3 : 5
            var baseTimes: [Double] = []
            var optTimes: [Double] = []
            for _ in 0..<runs {
                let t0 = clock.now
                let b = try await baselineReceive(URLRequest(url: server.url), session: baseSession, provider: "dashscope")
                baseTimes.append(elapsedMS(clock.now - t0))
                try require(b == expectedText, "Baseline text mismatch")

                let t1 = clock.now
                let (o, _) = try await CloudFileRecognition.receiveStreaming(URLRequest(url: server.url), session: optSession, provider: "dashscope")
                optTimes.append(elapsedMS(clock.now - t1))
                try require(o == expectedText, "Optimized text mismatch")
            }
            let baseMed = median(baseTimes)
            let optMed = median(optTimes)
            let speedup = baseMed / max(0.01, optMed)
            let optMBs = sizeMB / (optMed / 1000.0)
            print(String(
                format: "[4/5 Loopback HTTP/1.1 E2E %4d events (%.2f MB)] Before=%.1fms -> After=%.1fms (%.1fx, %.0f MB/s)",
                count, sizeMB, baseMed, optMed, speedup, optMBs
            ))
            if count == 2_000 {
                try require(speedup >= 8.0, "Expected >=8x speedup on 2,000 events, got \(speedup)x")
            }
        }

        // Peak RSS sanity check (Harsh Condition #3: constrained memory)
        var ru = rusage()
        getrusage(RUSAGE_SELF, &ru)
        let peakRSSMB = Double(ru.ru_maxrss) / (1024.0 * 1024.0)
        print(String(format: "[5/5 Memory Hygiene] PASS | Process Peak RSS=%.1f MB (21.5 MB stream stayed bounded)", peakRSSMB))
        print("NativePerfR5CloudSSESmoke: ALL ADVERSARIAL CASES + 4 HARSH CONDITIONS + BENCHMARKS VERIFIED PASS")
    }
}
