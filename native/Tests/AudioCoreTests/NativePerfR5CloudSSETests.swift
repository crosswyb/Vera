import Darwin
import Foundation
import XCTest
@testable import AudioCore

private final class R5LoopbackHTTPServer: @unchecked Sendable {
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
            for _ in 0..<200 where !isStopped() {
                var pfd = pollfd(fd: clientFD, events: Int16(POLLIN | POLLHUP), revents: 0)
                if Darwin.poll(&pfd, 1, 50) > 0 {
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

final class NativePerfR5CloudSSETests: XCTestCase {
    func testStrictUTF8ValidatorMatchesFoundationAcrossEdgeSequences() {
        let probes: [[UInt8]] = [
            [], Array("ascii-0123456789-fastpath".utf8),
            Array("中文测试🎉表情🚀混合ASCII".utf8),
            [0xC2, 0x80], [0xDF, 0xBF], [0xE0, 0xA0, 0x80], [0xED, 0x9F, 0xBF],
            [0xF0, 0x90, 0x80, 0x80], [0xF4, 0x8F, 0xBF, 0xBF],
            [0x80], [0xC0, 0xAF], [0xC1, 0xBF], [0xC3, 0x28], [0xE0, 0x80, 0xAF],
            [0xED, 0xA0, 0x80], [0xED, 0xBF, 0xBF], [0xF0, 0x80, 0x80, 0x80],
            [0xF4, 0x90, 0x80, 0x80], [0xF5, 0x80, 0x80, 0x80], [0xE4, 0xB8], [0xF0, 0x9F, 0x98],
            Array("valid-prefix-12345678".utf8) + [0xED, 0xA0, 0x80] + Array("tail".utf8),
        ]
        for bytes in probes {
            let expected = String(data: Data(bytes), encoding: .utf8) != nil
            let actual = bytes.withUnsafeBufferPointer { buf -> Bool in
                guard let base = buf.baseAddress else { return true }
                return CloudFileResponse.isValidUTF8(base, count: buf.count)
            }
            XCTAssertEqual(actual, expected, "UTF-8 mismatch for \(bytes)")
        }
    }

    func testCrossChunkSplitMultiByteUTF8BOMCRLFAndMultilineSSE() throws {
        let payload = Data("\u{feff}: heartbeat\r\nevent: result\rdata: {\"output\":\r\ndata:{\"text\":\"跨块多字节中文😀测试\"}}\r\n\r\ndata: [DONE]\r\n\r\n".utf8)
        for step in [1, 2, 3, 5, 7, 17, 64] {
            var decoder = CloudFileResponse(provider: "dashscope")
            var offset = 0
            while offset < payload.count {
                let end = min(payload.count, offset + step)
                try decoder.append(Data(payload[offset..<end]))
                offset = end
            }
            XCTAssertEqual(try decoder.finish(), "跨块多字节中文😀测试", "Failed at step=\(step)")
        }

        // BOM split across 1-byte chunks before JSON
        let jsonWithBOM = Data("\u{feff} \t\n{\"text\":\"深搜JSON中文\"}".utf8)
        var jsonDec = CloudFileResponse(provider: "deepseek")
        for byte in jsonWithBOM { try jsonDec.append(byte) }
        XCTAssertEqual(try jsonDec.finish(), "深搜JSON中文")

        // Invalid UTF-8 in a non-data SSE comment line must fail closed
        var badComment = CloudFileResponse(provider: "dashscope")
        XCTAssertThrowsError(try badComment.append(Data(": comment ".utf8) + Data([0xC3, 0x28, 0x0A]))) { error in
            XCTAssertEqual(error as? CloudSpeechError, .invalidResponse)
        }
    }

    func testStrictRFC8259ValidationEscapesIntermediateErrorsAndPostDoneRejection() throws {
        let validEscapes = Data(#"{"output":{"text":"引\"号\\斜\/杠\n换\t行\u4e2d\u6587\uD83D\uDE00"},"error":false,"meta":[0,-12.5e-2,true,false,null]}"#.utf8)
        XCTAssertEqual(try CloudFileRequest.text(from: validEscapes, provider: "dashscope"), "引\"号\\斜/杠\n换\t行中文😀")

        // Escaped key name "\u0063ode" must still trigger provider error
        XCTAssertThrowsError(try CloudFileRequest.text(
            from: Data(#"{"\u0063ode":"InvalidApiKey","\u006dessage":"denied"}"#.utf8),
            provider: "dashscope"
        )) { error in
            XCTAssertEqual(error as? CloudSpeechError, .classifiedProviderFailure(code: "InvalidApiKey", message: "denied"))
        }

        // Malformed intermediate JSON events must NEVER be silently skipped
        let malformedCases: [String] = [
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
        for bad in malformedCases {
            let sse = Data("data: {\"output\":{\"text\":\"prior\"}}\n\ndata: \(bad)\n\ndata: {\"output\":{\"text\":\"later\"}}\n\n".utf8)
            XCTAssertThrowsError(try CloudFileRequest.text(from: sse, provider: "dashscope")) { error in
                XCTAssertEqual(error as? CloudSpeechError, .invalidResponse, "Wrong error for \(bad.prefix(40))")
            }
        }

        // Intermediate provider error must never be masked by subsequent events
        let providerErrors: [(String, CloudSpeechError)] = [
            (#"{"code":"Throttling.RateQuota","message":"too fast"}"#,
             .classifiedProviderFailure(code: "Throttling.RateQuota", message: "too fast")),
            (#"{"error_code":"QuotaExceeded","error_message":"no balance"}"#,
             .providerFailure(code: "QuotaExceeded", message: "no balance")),
            (#"{"error":"invalid_token","error_description":"expired"}"#,
             .providerFailure(code: "invalid_token", message: "expired")),
            (#"{"code":"","message":"empty code with message"}"#,
             .providerFailure(code: "", message: "empty code with message")),
        ]
        for (payload, expected) in providerErrors {
            let sse = Data("data: {\"output\":{\"text\":\"ok\"}}\n\ndata: \(payload)\n\ndata: {\"output\":{\"text\":\"later\"}}\n\n".utf8)
            XCTAssertThrowsError(try CloudFileRequest.text(from: sse, provider: "dashscope")) { error in
                XCTAssertEqual(error as? CloudSpeechError, expected)
            }
        }

        // Post-[DONE] data, duplicate [DONE], and unterminated final events must fail closed
        for badTail in [
            "data: {\"output\":{\"text\":\"ok\"}}\n\ndata: [DONE]\n\ndata: {\"output\":{\"text\":\"after\"}}\n\n",
            "data: {\"output\":{\"text\":\"ok\"}}\n\ndata: [DONE]\n\ndata: [DONE]\n\n",
            "data: {\"output\":{\"text\":\"ok\"}}\n\ndata: [DONE]\n",
            "data: {\"output\":{\"text\":\"ok\"}}\n",
        ] {
            XCTAssertThrowsError(try CloudFileRequest.text(from: Data(badTail.utf8), provider: "dashscope")) { error in
                XCTAssertEqual(error as? CloudSpeechError, .invalidResponse)
            }
        }
    }

    func testExactTwoMegabyteEventAndJSONCaps() throws {
        let prefix = Data("data: {\"output\":{\"text\":\"".utf8)
        let suffix = Data("\"}}".utf8)
        let exactFill = CloudFileResponse.maximumEventBytes - prefix.count - suffix.count
        let exactEvent = prefix + Data(repeating: 0x61, count: exactFill) + suffix + Data("\n\n".utf8)
        XCTAssertEqual(try CloudFileRequest.text(from: exactEvent, provider: "dashscope").utf8.count, exactFill)

        let overEvent = prefix + Data(repeating: 0x61, count: exactFill + 1) + suffix + Data("\n\n".utf8)
        XCTAssertThrowsError(try CloudFileRequest.text(from: overEvent, provider: "dashscope")) { error in
            XCTAssertEqual(error as? CloudSpeechError, .responseTooLarge)
        }

        let jsonPrefix = Data("{\"text\":\"".utf8)
        let jsonSuffix = Data("\"}".utf8)
        let jsonFill = CloudFileResponse.maximumEventBytes - jsonPrefix.count - jsonSuffix.count
        let overJSON = jsonPrefix + Data(repeating: 0x62, count: jsonFill + 1) + jsonSuffix
        XCTAssertThrowsError(try CloudFileRequest.text(from: overJSON, provider: "deepseek")) { error in
            XCTAssertEqual(error as? CloudSpeechError, .responseTooLarge)
        }
    }

    func testLoopbackChunkedSlowDripRedirectRefusalDisconnectAndPerTaskCancel() async throws {
        // 1. Slow 17-byte and 64-byte chunked transfer streaming
        let body = Data("\u{feff}data: {\"output\":{\"text\":\"前半句\"}}\r\n\r\ndata: {\"output\":{\"text\":\"慢网流式中文🎉完成\"}}\r\n\r\ndata: [DONE]\r\n\r\n".utf8)
        for step in [17, 64] {
            let server = try R5LoopbackHTTPServer { _, _ in
                .init(body: body, chunkedTransfer: true, chunkSize: step, chunkDelayUS: 3_000)
            }
            defer { server.stop() }
            let session = SpeechNetworkDelegate.ephemeral(requestSeconds: 15, resourceSeconds: 15)
            defer { session.invalidateAndCancel() }
            let (text, http) = try await CloudFileRecognition.receiveStreaming(
                URLRequest(url: server.url), session: session, provider: "dashscope"
            )
            XCTAssertEqual(http.statusCode, 200)
            XCTAssertEqual(text, "慢网流式中文🎉完成")
        }

        // 2. HTTP 302 redirect refusal (trap server must receive 0 hits)
        let trap = try R5LoopbackHTTPServer { _, _ in .init(body: Data("{\"output\":{\"text\":\"LEAKED\"}}".utf8)) }
        defer { trap.stop() }
        let redirect = try R5LoopbackHTTPServer { _, _ in
            .init(statusLine: "HTTP/1.1 302 Found", headers: [("Location", trap.url.absoluteString)], body: Data())
        }
        defer { redirect.stop() }
        do {
            let session = SpeechNetworkDelegate.ephemeral(requestSeconds: 10, resourceSeconds: 10)
            defer { session.invalidateAndCancel() }
            do {
                _ = try await CloudFileRecognition.receiveStreaming(
                    URLRequest(url: redirect.url), session: session, provider: "dashscope"
                )
                XCTFail("Expected HTTP 302 redirect refusal")
            } catch CloudSpeechError.invalidResponse {
                XCTAssertEqual(trap.requestHits, 0)
            }
        }

        // 3. Mid-flight TCP disconnect after valid SSE event must fail closed
        let partial = Data("data: {\"output\":{\"text\":\"部分文本\"}}\n\n".utf8) + Data(repeating: 0x20, count: 4096)
        let dropServer = try R5LoopbackHTTPServer { _, _ in
            .init(body: partial, chunkedTransfer: true, chunkSize: 32, disconnectAfterBytes: 42)
        }
        defer { dropServer.stop() }
        do {
            let session = SpeechNetworkDelegate.ephemeral(requestSeconds: 10, resourceSeconds: 10)
            defer { session.invalidateAndCancel() }
            do {
                _ = try await CloudFileRecognition.receiveStreaming(
                    URLRequest(url: dropServer.url), session: session, provider: "dashscope"
                )
                XCTFail("Expected failure on mid-flight disconnect")
            } catch {
                XCTAssertTrue(error is URLError || (error as? CloudSpeechError) == .invalidResponse)
            }
        }

        // 4. Instant per-task cancellation without breaking sibling request on same session
        let stallServer = try R5LoopbackHTTPServer { idx, path in
            if path == "/stall" {
                return .init(body: Data("data: {\"output\":{\"text\":\"pending\"}}\n\n".utf8),
                             chunkedTransfer: true, chunkSize: 64, stallAfterBytes: 38)
            }
            return .init(body: Data("data: {\"output\":{\"text\":\"sibling-\(idx)\"}}\n\n".utf8))
        }
        defer { stallServer.stop() }
        do {
            let session = SpeechNetworkDelegate.ephemeral(requestSeconds: 30, resourceSeconds: 30)
            defer { session.invalidateAndCancel() }
            let stalled = Task {
                try await CloudFileRecognition.receiveStreaming(
                    URLRequest(url: URL(string: "http://127.0.0.1:\(stallServer.port)/stall")!),
                    session: session,
                    provider: "dashscope"
                )
            }
            try await Task.sleep(for: .milliseconds(60))
            let start = ContinuousClock.now
            stalled.cancel()
            do {
                _ = try await stalled.value
                XCTFail("Expected CancellationError")
            } catch is CancellationError {
                XCTAssertLessThan(start.duration(to: .now), .milliseconds(500))
            }
            let (siblingText, _) = try await CloudFileRecognition.receiveStreaming(
                URLRequest(url: URL(string: "http://127.0.0.1:\(stallServer.port)/ok")!),
                session: session,
                provider: "dashscope"
            )
            XCTAssertTrue(siblingText.hasPrefix("sibling-"))
        }
    }
}
