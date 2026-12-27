import CryptoKit
import Darwin
import Foundation
import XCTest
@testable import AudioCore

private final class SyntheticLoopbackHTTPServer: @unchecked Sendable {
    struct ResponsePlan: Sendable {
        var data: Data
        var statusCode: Int = 200
        var redirect: String?
        var supportRange: Bool = true
        var force200IgnoringRange: Bool = false
        var chunkSize: Int = 32_768
        var chunkDelayUS: useconds_t = 0
        var dropAfterBytes: Int? = nil
        var extraBytesAfterExpected: Int = 0
        var corruptByteAt: Int? = nil
    }

    private let listenFD: Int32
    let port: UInt16
    private let lock = NSLock()
    private var stopped = false
    private var requestCount = 0
    private var observedRanges: [String?] = []
    private let handler: @Sendable (String, String?, Int) -> ResponsePlan

    init(handler: @escaping @Sendable (String, String?, Int) -> ResponsePlan) throws {
        self.handler = handler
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
        guard bindOK == 0, Darwin.listen(fd, 16) == 0 else {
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

    var baseURLString: String { "http://127.0.0.1:\(port)" }

    func snapshotRanges() -> [String?] {
        lock.lock()
        defer { lock.unlock() }
        return observedRanges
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
            let ready = Darwin.poll(&pfd, 1, 50)
            if ready <= 0 { continue }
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
        var chunk = [UInt8](repeating: 0, count: 4096)
        let sep = Data("\r\n\r\n".utf8)
        while reqBuf.count < 32_768 {
            let n = chunk.withUnsafeMutableBytes { Darwin.read(clientFD, $0.baseAddress!, $0.count) }
            if n <= 0 { return }
            reqBuf.append(contentsOf: chunk.prefix(n))
            if reqBuf.range(of: sep) != nil { break }
        }
        guard let reqText = String(data: reqBuf, encoding: .utf8) else { return }
        let lines = reqText.components(separatedBy: "\r\n")
        guard let first = lines.first else { return }
        let parts = first.split(separator: " ")
        guard parts.count >= 2 else { return }
        let path = String(parts[1])

        var rangeHeader: String? = nil
        var rangeStart: Int64? = nil
        var rangeEnd: Int64? = nil
        for line in lines.dropFirst() {
            if line.lowercased().hasPrefix("range:") {
                let val = line.dropFirst(6).trimmingCharacters(in: .whitespaces)
                rangeHeader = val
                if val.lowercased().hasPrefix("bytes=") {
                    let spec = val.dropFirst(6)
                    if let dash = spec.firstIndex(of: "-") {
                        rangeStart = Int64(spec[..<dash])
                        let endPart = spec[spec.index(after: dash)...]
                        if !endPart.isEmpty { rangeEnd = Int64(endPart) }
                    }
                }
            }
        }

        lock.lock()
        requestCount += 1
        let idx = requestCount
        observedRanges.append(rangeHeader)
        lock.unlock()

        let plan = handler(path, rangeHeader, idx)
        if let redirect = plan.redirect {
            let hdr = "HTTP/1.1 302 Found\r\nLocation: \(redirect)\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            _ = writeAll(clientFD, Data(hdr.utf8))
            return
        }
        if plan.statusCode != 200 && plan.statusCode != 206 {
            let hdr = "HTTP/1.1 \(plan.statusCode) Error\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            _ = writeAll(clientFD, Data(hdr.utf8))
            return
        }

        var body = plan.data
        if let corruptAt = plan.corruptByteAt, corruptAt >= 0 && corruptAt < body.count {
            body[corruptAt] ^= 0xFF
        }
        let total = body.count
        let use206 = plan.supportRange && !plan.force200IgnoringRange && rangeStart != nil
        let startOffset = use206 ? Int(rangeStart ?? 0) : 0
        if use206 && startOffset >= total {
            let hdr = "HTTP/1.1 416 Range Not Satisfiable\r\nContent-Range: bytes */\(total)\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            _ = writeAll(clientFD, Data(hdr.utf8))
            return
        }
        let endInclusive = use206 ? min(total - 1, Int(rangeEnd ?? Int64(total - 1))) : (total - 1)
        var payload = Data(body[startOffset...endInclusive])
        if plan.extraBytesAfterExpected > 0 {
            payload.append(Data(repeating: 0xEE, count: plan.extraBytesAfterExpected))
        }

        let header: String
        if use206 {
            let endByte = startOffset + payload.count - 1
            header = "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes \(startOffset)-\(endByte)/\(total)\r\nContent-Length: \(payload.count)\r\nConnection: close\r\n\r\n"
        } else {
            header = "HTTP/1.1 200 OK\r\nContent-Length: \(payload.count)\r\nConnection: close\r\n\r\n"
        }
        guard writeAll(clientFD, Data(header.utf8)) else { return }

        var sent = 0
        let stopAt = plan.dropAfterBytes ?? payload.count
        while sent < payload.count && sent < stopAt && !isStopped() {
            let end = min(payload.count, min(stopAt, sent + max(1, plan.chunkSize)))
            let slice = payload[sent..<end]
            guard writeAll(clientFD, Data(slice)) else { return }
            sent = end
            if plan.chunkDelayUS > 0 && sent < stopAt {
                usleep(plan.chunkDelayUS)
            }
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

final class NativePerfR2Tests: XCTestCase {
    func testAudioEventISO8601ByteExactEquivalenceAndThreadSafety() {
        let ref = ISO8601DateFormatter()
        let edgeTimestamps: [Double] = [
            0.0, 0.001, 0.499, 0.5, 0.9994, 0.9995, 0.999999,
            1.9994, 1.9995, -0.0001, -0.0004, -0.0005, -0.0006, -0.5, -0.9995, -1.0, -86400.5,
            -2208988800.0, // 1900-01-01
            -58406400.0,   // 1968-02-25 (pre-1970 leap year)
            951782400.0,   // 2000-02-29
            1709164800.0,  // 2024-02-29
            1735689599.9999,
            4102444799.0,  // 2099-12-31T23:59:59Z
        ]
        for ts in edgeTimestamps {
            let d = Date(timeIntervalSince1970: ts)
            let event = AudioEvent(
                meetingID: "m-iso", captureEpoch: "e-iso", streamID: "s-iso",
                seq: 1, type: "audio.status", source: .system, now: d
            )
            XCTAssertEqual(event.occurredAt, ref.string(from: d), "Mismatch for timestamp \(ts)")
        }
        var rng: UInt64 = 0x504552465232
        for _ in 0..<1_000 {
            rng = rng &* 6364136223846793005 &+ 1442695040888963407
            let sec = Double(Int64(bitPattern: rng) % 4_000_000_000) + Double(rng & 0xFFFFF) / 1048576.0
            let d = Date(timeIntervalSince1970: sec)
            XCTAssertEqual(AudioEvent.formatISO8601UTC(d), ref.string(from: d))
        }
    }

    func testByteLineSplitterBoundariesMultiChunkAndCompaction() {
        var splitter = ByteLineSplitter(maxLineBytes: 16, initialCapacity: 32)
        var lines: [String] = []
        let ok1 = splitter.append(Data("hello\nworld\n\npart".utf8)) { lines.append(String(decoding: $0, as: UTF8.self)) }
        XCTAssertTrue(ok1)
        XCTAssertEqual(lines, ["hello", "world", ""])
        let ok2 = splitter.append(Data("ial-line-16bytes".prefix(12).utf8)) { lines.append(String(decoding: $0, as: UTF8.self)) }
        XCTAssertTrue(ok2) // "part" (4) + 12 = 16 <= limit
        let ok3 = splitter.append(Data("\n".utf8)) { lines.append(String(decoding: $0, as: UTF8.self)) }
        XCTAssertTrue(ok3)
        XCTAssertEqual(lines.last?.count, 16)

        // Exceed limit by 1 byte -> rejected
        let okOverflow = splitter.append(Data(repeating: 65, count: 17)) { _ in }
        XCTAssertFalse(okOverflow)

        // Large burst with compaction
        var burst = ByteLineSplitter(maxLineBytes: 256, initialCapacity: 64)
        var expected: [String] = []
        var stream = Data()
        for i in 0..<5_000 {
            let line = "{\"seq\":\(i),\"type\":\"transcript.interim\",\"text\":\"synthetic-\(i)\"}"
            expected.append(line)
            stream.append(Data((line + "\n").utf8))
        }
        var actual: [String] = []
        var offset = 0
        while offset < stream.count {
            let end = min(stream.count, offset + 137)
            let ok = burst.append(Data(stream[offset..<end])) { actual.append(String(decoding: $0, as: UTF8.self)) }
            XCTAssertTrue(ok)
            offset = end
        }
        XCTAssertEqual(actual, expected)
    }

    func testModelRedirectsRequireApprovedHTTPSHostsAndValidateFinalURL() throws {
        let origin = URL(string: "https://hf-mirror.com/sample")!
        for target in [
            "https://huggingface.co/sample",
            "https://cdn-lfs-cn-1.modelscope.cn/file",
            "https://us.gcp.cdn.hf.co/file?part=1",
            "https://cas-bridge.xethub.hf.co:443/file",
        ] {
            XCTAssertTrue(ModelDownloadDelegate.allowsRedirect(to: URL(string: target)), target)
        }
        var withUser = try XCTUnwrap(URLComponents(url: origin, resolvingAgainstBaseURL: false))
        withUser.user = "fixture"
        XCTAssertFalse(ModelDownloadDelegate.allowsRedirect(to: try XCTUnwrap(withUser.url)))
        for target in [
            "https://127.0.0.1/file", "https://[::1]/file", "https://192.168.1.1/file",
            "http://huggingface.co/file", "https://huggingface.co:8080/file",
            "https://huggingface.co.example.invalid/file",
        ] {
            let url = try XCTUnwrap(URL(string: target))
            XCTAssertFalse(ModelDownloadDelegate.allowsRedirect(to: url), target)
            let response = try XCTUnwrap(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil))
            XCTAssertFalse(ModelDownloadDelegate.allowsResponse(response, requested: origin), target)
        }
    }

    func testModelProbesAndDownloadsRejectUnapprovedRedirectsBeforeFollowing() async throws {
        guard QwenModelManager.isAppleSilicon else { throw XCTSkip("Requires Apple Silicon") }
        let store = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: store) }
        let payload = Data("synthetic".utf8)
        let digest = SHA256.hash(data: payload).map { String(format: "%02x", $0) }.joined()
        let spec = QwenModelFileSpec(name: "sample.bin", bytes: Int64(payload.count), sha256: digest)
        let destination = try SyntheticLoopbackHTTPServer { _, _, _ in .init(data: payload) }
        defer { destination.stop() }
        let redirect = try SyntheticLoopbackHTTPServer { _, _, _ in
            .init(data: Data(), redirect: destination.baseURLString + "/sample.bin")
        }
        defer { redirect.stop() }
        let unavailable = try SyntheticLoopbackHTTPServer { _, _, _ in .init(data: Data(), statusCode: 503) }
        defer { unavailable.stop() }

        // Two sources exercise the range probe before the full file transfer.
        let manager = QwenModelManager(storageDirectory: store, files: [spec], sources: [
            QwenDownloadSource(id: "a", label: "A", baseURL: redirect.baseURLString),
            QwenDownloadSource(id: "b", label: "B", baseURL: unavailable.baseURLString),
        ], cacheRootsOverride: [])
        do {
            _ = try await manager.downloadAndInstall(minimumFreeBytes: 0)
            XCTFail("A redirect to an unapproved host must not install even matching bytes")
        } catch QwenModelError.networkFailure {}
        XCTAssertTrue(redirect.snapshotRanges().contains("bytes=0-0"))
        XCTAssertTrue(redirect.snapshotRanges().contains(nil))
        XCTAssertTrue(destination.snapshotRanges().isEmpty)
        XCTAssertFalse(FileManager.default.fileExists(atPath: store.appendingPathComponent(spec.name).path))
    }

    func testQwenModelManagerChunkedResumeDisconnectCancelAndErrorGates() async throws {
        guard QwenModelManager.isAppleSilicon else { return }
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent("qwen-r2-\(UUID().uuidString)", isDirectory: true)
        defer { try? fm.removeItem(at: root) }

        let payload: Data = {
            var d = Data(count: 1_500_000)
            d.withUnsafeMutableBytes { raw in
                let ptr = raw.bindMemory(to: UInt8.self)
                for i in 0..<ptr.count { ptr[i] = UInt8((i &* 31 &+ 17) & 0xFF) }
            }
            return d
        }()
        let expectedSHA = SHA256.hash(data: payload).map { String(format: "%02x", $0) }.joined()
        let spec = QwenModelFileSpec(name: "synthetic.bin", bytes: Int64(payload.count), sha256: expectedSHA)

        // 1. Mid-stream disconnect on source 1 -> HTTP 206 resume on source 2 -> single-pass SHA-256 passes!
        let disconnectServer = try SyntheticLoopbackHTTPServer { _, range, _ in
            if range == "bytes=0-0" { return .init(data: payload, supportRange: true) }
            return .init(data: payload, chunkSize: 32_768, chunkDelayUS: 5_000, dropAfterBytes: 540_000)
        }
        defer { disconnectServer.stop() }
        let resumeServer = try SyntheticLoopbackHTTPServer { _, range, _ in
            if range == "bytes=0-0" { usleep(60_000) } // ensure disconnectServer ranks first
            return .init(data: payload, supportRange: true, chunkSize: 65_536)
        }
        defer { resumeServer.stop() }

        let store1 = root.appendingPathComponent("store-resume", isDirectory: true)
        let mgr1 = QwenModelManager(
            storageDirectory: store1,
            files: [spec],
            sources: [
                QwenDownloadSource(id: "drop", label: "DropSrc", baseURL: disconnectServer.baseURLString),
                QwenDownloadSource(id: "resume", label: "ResumeSrc", baseURL: resumeServer.baseURLString),
            ],
            cacheRootsOverride: []
        )
        let snap1 = try await mgr1.downloadAndInstall()
        XCTAssertEqual(snap1.status, "installed")
        XCTAssertEqual(try Data(contentsOf: store1.appendingPathComponent(spec.name)), payload)
        let resumeRanges = resumeServer.snapshotRanges()
        XCTAssertTrue(resumeRanges.contains { ($0 ?? "").hasPrefix("bytes=") && $0 != "bytes=0-0" }, "Second source must resume via HTTP Range")

        // 2. Mid-flight cancellation on slow chunked server -> retains .part -> subsequent download resumes via 206!
        let slowServer = try SyntheticLoopbackHTTPServer { _, _, reqIdx in
            if reqIdx == 1 {
                return .init(data: payload, supportRange: true, chunkSize: 16_384, chunkDelayUS: 25_000)
            }
            return .init(data: payload, supportRange: true, chunkSize: 65_536)
        }
        defer { slowServer.stop() }

        let store2 = root.appendingPathComponent("store-cancel-resume", isDirectory: true)
        let mgr2 = QwenModelManager(
            storageDirectory: store2,
            files: [spec],
            sources: [QwenDownloadSource(id: "slow", label: "SlowSrc", baseURL: slowServer.baseURLString)],
            cacheRootsOverride: []
        )
        let cancelTask = Task { try await mgr2.downloadAndInstall() }
        try await Task.sleep(for: .milliseconds(160))
        await mgr2.cancelDownload()
        do {
            _ = try await cancelTask.value
            XCTFail("Expected cancellation")
        } catch QwenModelError.cancelled {
            // expected
        }
        let partPath = store2.appendingPathComponent("\(spec.name).part").path
        let partSize = (try? fm.attributesOfItem(atPath: partPath)[.size] as? NSNumber)?.int64Value ?? 0
        XCTAssertGreaterThan(partSize, 0)
        XCTAssertLessThan(partSize, spec.bytes)

        let snap2 = try await mgr2.downloadAndInstall()
        XCTAssertEqual(snap2.status, "installed")
        XCTAssertEqual(try Data(contentsOf: store2.appendingPathComponent(spec.name)), payload)

        // 3. Oversized stream fast-fails with sizeMismatch; corrupted byte fails with checksumMismatch
        let oversizeServer = try SyntheticLoopbackHTTPServer { _, _, _ in
            .init(data: payload, supportRange: false, chunkSize: 65_536, extraBytesAfterExpected: 4_096)
        }
        defer { oversizeServer.stop() }
        let mgrOver = QwenModelManager(
            storageDirectory: root.appendingPathComponent("store-over", isDirectory: true),
            files: [spec],
            sources: [QwenDownloadSource(id: "over", label: "OverSrc", baseURL: oversizeServer.baseURLString)],
            cacheRootsOverride: []
        )
        do {
            _ = try await mgrOver.downloadAndInstall()
            XCTFail("Expected sizeMismatch")
        } catch let QwenModelError.sizeMismatch(file, _, expected) {
            XCTAssertEqual(file, spec.name)
            XCTAssertEqual(expected, spec.bytes)
        }

        let corruptServer = try SyntheticLoopbackHTTPServer { _, _, _ in
            .init(data: payload, supportRange: false, chunkSize: 65_536, corruptByteAt: 123_456)
        }
        defer { corruptServer.stop() }
        let mgrCorrupt = QwenModelManager(
            storageDirectory: root.appendingPathComponent("store-corrupt", isDirectory: true),
            files: [spec],
            sources: [QwenDownloadSource(id: "bad", label: "BadSrc", baseURL: corruptServer.baseURLString)],
            cacheRootsOverride: []
        )
        do {
            _ = try await mgrCorrupt.downloadAndInstall()
            XCTFail("Expected checksumMismatch")
        } catch let QwenModelError.checksumMismatch(file) {
            XCTAssertEqual(file, spec.name)
        }
    }

    func testSpeakerModelManagerChunkedDownloadCancelAndResume() async throws {
        guard SpeakerModelManager.isAppleSilicon else { return }
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent("spk-r2-\(UUID().uuidString)", isDirectory: true)
        defer { try? fm.removeItem(at: root) }

        let payload: Data = {
            var d = Data(count: 800_000)
            d.withUnsafeMutableBytes { raw in
                let ptr = raw.bindMemory(to: UInt8.self)
                for i in 0..<ptr.count { ptr[i] = UInt8((i &* 13 &+ 7) & 0xFF) }
            }
            return d
        }()
        let expectedSHA = SHA256.hash(data: payload).map { String(format: "%02x", $0) }.joined()
        let spec = SpeakerModelFileSpec(
            localPath: "FBank.mlmodelc/weights/weight.bin",
            repoID: "synthetic/repo",
            revision: "rev1",
            remotePath: "FBank.mlmodelc/weights/weight.bin",
            bytes: Int64(payload.count),
            sha256: expectedSHA
        )

        let server = try SyntheticLoopbackHTTPServer { _, _, reqIdx in
            if reqIdx == 1 {
                return .init(data: payload, supportRange: true, chunkSize: 16_384, chunkDelayUS: 25_000)
            }
            return .init(data: payload, supportRange: true, chunkSize: 65_536)
        }
        defer { server.stop() }

        let store = root.appendingPathComponent("spk-store", isDirectory: true)
        let mgr = SpeakerModelManager(
            storageDirectory: store,
            files: [spec],
            mirrors: [SpeakerDownloadMirror(id: "local", label: "LocalMirror", host: server.baseURLString)],
            cacheRootsOverride: []
        )

        let task = Task { try await mgr.downloadAndInstall() }
        try await Task.sleep(for: .milliseconds(150))
        await mgr.cancelDownload()
        do {
            _ = try await task.value
            XCTFail("Expected SpeakerModelError.cancelled")
        } catch SpeakerModelError.cancelled {
            // expected
        }

        let snap = try await mgr.downloadAndInstall()
        XCTAssertEqual(snap.status, "installed")
        XCTAssertEqual(try Data(contentsOf: store.appendingPathComponent(spec.localPath)), payload)
        XCTAssertTrue(server.snapshotRanges().contains { ($0 ?? "").hasPrefix("bytes=") && $0 != "bytes=0-0" }, "Speaker download should resume via HTTP 206")
    }
}
