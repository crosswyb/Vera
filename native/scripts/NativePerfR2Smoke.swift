import AudioCore
import CryptoKit
import Darwin
import Foundation

// Offline CLT-runnable smoke verifying 50WH R2 AudioCore optimizations:
// - AudioEvent.formatISO8601UTC byte-exact equivalence with ISO8601DateFormatter
// - ByteLineSplitter cursor slicing, limits, compaction, multi-chunk framing
// - QwenModelManager & SpeakerModelManager chunked URLSessionDataDelegate download,
//   single-pass on-disk SHA-256, HTTP 206 resume after disconnect/cancel, HTTP 416/200 fallback,
//   size overflow & checksum mismatch gates.

private final class LocalHTTPFixtureServer: @unchecked Sendable {
    struct Plan: Sendable {
        var data: Data
        var statusCode: Int = 200
        var supportRange: Bool = true
        var force200IgnoringRange: Bool = false
        var chunkSize: Int = 32_768
        var chunkDelayUS: useconds_t = 0
        var dropAfterBytes: Int? = nil
        var extraBytes: Int = 0
        var corruptAt: Int? = nil
    }

    private let listenFD: Int32
    let port: UInt16
    private let lock = NSLock()
    private var stopped = false
    private var reqCount = 0
    private var ranges: [String?] = []
    private let handler: @Sendable (String, String?, Int) -> Plan

    init(handler: @escaping @Sendable (String, String?, Int) -> Plan) throws {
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
        let ok = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard ok == 0, Darwin.listen(fd, 16) == 0 else { Darwin.close(fd); throw POSIXError(.EADDRINUSE) }
        var bound = sockaddr_in()
        var len = socklen_t(MemoryLayout<sockaddr_in>.size)
        _ = withUnsafeMutablePointer(to: &bound) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { Darwin.getsockname(fd, $0, &len) }
        }
        self.listenFD = fd
        self.port = UInt16(bigEndian: bound.sin_port)
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in self?.loop() }
    }

    var baseURL: String { "http://127.0.0.1:\(port)" }
    func observedRanges() -> [String?] { lock.lock(); defer { lock.unlock() }; return ranges }

    func stop() {
        lock.lock(); let was = stopped; stopped = true; lock.unlock()
        if !was { Darwin.shutdown(listenFD, SHUT_RDWR); Darwin.close(listenFD) }
    }
    deinit { stop() }

    private func isStopped() -> Bool { lock.lock(); defer { lock.unlock() }; return stopped }

    private func loop() {
        while !isStopped() {
            var pfd = pollfd(fd: listenFD, events: Int16(POLLIN), revents: 0)
            if Darwin.poll(&pfd, 1, 50) <= 0 { continue }
            var ca = sockaddr_in(); var cl = socklen_t(MemoryLayout<sockaddr_in>.size)
            let cfd = withUnsafeMutablePointer(to: &ca) {
                $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { Darwin.accept(listenFD, $0, &cl) }
            }
            if cfd < 0 { continue }
            var one: Int32 = 1
            setsockopt(cfd, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))
            var tv = timeval(tv_sec: 2, tv_usec: 0)
            setsockopt(cfd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
            DispatchQueue.global(qos: .userInitiated).async { [weak self] in self?.serve(cfd) }
        }
    }

    private func serve(_ fd: Int32) {
        defer { Darwin.close(fd) }
        var req = Data()
        var buf = [UInt8](repeating: 0, count: 4096)
        let sep = Data("\r\n\r\n".utf8)
        while req.count < 32_768 {
            let n = buf.withUnsafeMutableBytes { Darwin.read(fd, $0.baseAddress!, $0.count) }
            if n <= 0 { return }
            req.append(contentsOf: buf.prefix(n))
            if req.range(of: sep) != nil { break }
        }
        guard let txt = String(data: req, encoding: .utf8) else { return }
        let lines = txt.components(separatedBy: "\r\n")
        let parts = (lines.first ?? "").split(separator: " ")
        guard parts.count >= 2 else { return }
        let path = String(parts[1])
        var rangeHeader: String? = nil
        var rangeStart: Int64? = nil
        var rangeEnd: Int64? = nil
        for l in lines.dropFirst() where l.lowercased().hasPrefix("range:") {
            let v = l.dropFirst(6).trimmingCharacters(in: .whitespaces)
            rangeHeader = v
            if v.lowercased().hasPrefix("bytes="), let dash = v.dropFirst(6).firstIndex(of: "-") {
                let spec = v.dropFirst(6)
                rangeStart = Int64(spec[..<dash])
                let ep = spec[spec.index(after: dash)...]
                if !ep.isEmpty { rangeEnd = Int64(ep) }
            }
        }
        lock.lock(); reqCount += 1; let idx = reqCount; ranges.append(rangeHeader); lock.unlock()
        let plan = handler(path, rangeHeader, idx)
        if plan.statusCode != 200 && plan.statusCode != 206 {
            _ = writeAll(fd, Data("HTTP/1.1 \(plan.statusCode) Err\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".utf8))
            return
        }
        var body = plan.data
        if let c = plan.corruptAt, c >= 0 && c < body.count { body[c] ^= 0xFF }
        let total = body.count
        let use206 = plan.supportRange && !plan.force200IgnoringRange && rangeStart != nil
        let startOff = use206 ? Int(rangeStart ?? 0) : 0
        if use206 && startOff >= total {
            _ = writeAll(fd, Data("HTTP/1.1 416 Range Not Satisfiable\r\nContent-Range: bytes */\(total)\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".utf8))
            return
        }
        let endInclusive = use206 ? min(total - 1, Int(rangeEnd ?? Int64(total - 1))) : (total - 1)
        var payload = Data(body[startOff...endInclusive])
        if plan.extraBytes > 0 { payload.append(Data(repeating: 0xAA, count: plan.extraBytes)) }
        let hdr = use206
            ? "HTTP/1.1 206 Partial Content\r\nContent-Range: bytes \(startOff)-\(startOff + payload.count - 1)/\(total)\r\nContent-Length: \(payload.count)\r\nConnection: close\r\n\r\n"
            : "HTTP/1.1 200 OK\r\nContent-Length: \(payload.count)\r\nConnection: close\r\n\r\n"
        guard writeAll(fd, Data(hdr.utf8)) else { return }
        var sent = 0
        let limit = plan.dropAfterBytes ?? payload.count
        while sent < payload.count && sent < limit && !isStopped() {
            let end = min(payload.count, min(limit, sent + max(1, plan.chunkSize)))
            guard writeAll(fd, Data(payload[sent..<end])) else { return }
            sent = end
            if plan.chunkDelayUS > 0 && sent < limit { usleep(plan.chunkDelayUS) }
        }
    }

    private func writeAll(_ fd: Int32, _ d: Data) -> Bool {
        d.withUnsafeBytes { raw in
            guard let b = raw.baseAddress else { return true }
            var off = 0
            while off < raw.count {
                let n = Darwin.write(fd, b.advanced(by: off), raw.count - off)
                if n < 0 { if errno == EINTR { continue }; return false }
                if n == 0 { return false }
                off += n
            }
            return true
        }
    }
}

@main
struct NativePerfR2Smoke {
    static func require(_ cond: Bool, _ msg: String) throws {
        if !cond { throw NSError(domain: "NativePerfR2Smoke", code: 1, userInfo: [NSLocalizedDescriptionKey: msg]) }
    }

    static func main() async throws {
        // 1. AudioEvent UTC ISO-8601 byte-exact check
        let ref = ISO8601DateFormatter()
        let edges: [Double] = [
            0.0, 0.001, 0.499, 0.5, 0.9994, 0.9995, 0.999999,
            -0.0001, -0.0005, -0.0006, -0.5, -0.9995, -1.0, -86400.5,
            -2208988800.0, -58406400.0, 951782400.0, 1709164800.0, 4102444799.0
        ]
        for s in edges {
            let d = Date(timeIntervalSince1970: s)
            let got = AudioEvent.formatISO8601UTC(d)
            let exp = ref.string(from: d)
            try require(got == exp, "ISO8601 mismatch for \(s): got=\(got) exp=\(exp)")
        }
        var rng: UInt64 = 0xCAFEBABE1234
        for _ in 0..<2_000 {
            rng = rng &* 6364136223846793005 &+ 1442695040888963407
            let sec = Double(Int64(bitPattern: rng) % 4_000_000_000) + Double(rng & 0xFFFFF) / 1048576.0
            let d = Date(timeIntervalSince1970: sec)
            try require(AudioEvent.formatISO8601UTC(d) == ref.string(from: d), "Random ISO8601 mismatch")
        }

        // 2. ByteLineSplitter boundary + multi-chunk + compaction check
        var splitter = ByteLineSplitter(maxLineBytes: 16, initialCapacity: 32)
        var out: [String] = []
        try require(splitter.append(Data("a\n\nbc".utf8)) { out.append(String(decoding: $0, as: UTF8.self)) }, "basic split")
        try require(splitter.append(Data("def01234567890\n".utf8)) { out.append(String(decoding: $0, as: UTF8.self)) }, "exact 16B limit")
        try require(out == ["a", "", "bcdef01234567890"], "unexpected split lines \(out)")
        try require(!splitter.append(Data(repeating: 65, count: 17)) { _ in }, "17B overflow must fail")

        var bigSplitter = ByteLineSplitter(maxLineBytes: 256, initialCapacity: 64)
        var expected: [String] = []
        var wire = Data()
        for i in 0..<4_000 {
            let s = "{\"seq\":\(i),\"msg\":\"synthetic-\(i)\"}"
            expected.append(s)
            wire.append(Data((s + "\n").utf8))
        }
        var gotLines: [String] = []
        var pos = 0
        while pos < wire.count {
            let end = min(wire.count, pos + 173)
            try require(bigSplitter.append(Data(wire[pos..<end])) { gotLines.append(String(decoding: $0, as: UTF8.self)) }, "big split")
            pos = end
        }
        try require(gotLines == expected, "4000-line burst mismatch")

        // 3. QwenModelManager & SpeakerModelManager chunked download, resume, cancel, 416, 200-fallback, size/hash checks
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent("vera-perf-r2-smoke-\(UUID().uuidString)", isDirectory: true)
        defer { try? fm.removeItem(at: root) }

        let payload: Data = {
            var d = Data(count: 1_200_000)
            d.withUnsafeMutableBytes { raw in
                let p = raw.bindMemory(to: UInt8.self)
                for i in 0..<p.count { p[i] = UInt8((i &* 37 &+ 11) & 0xFF) }
            }
            return d
        }()
        let sha = SHA256.hash(data: payload).map { String(format: "%02x", $0) }.joined()
        let qSpec = QwenModelFileSpec(name: "weights.bin", bytes: Int64(payload.count), sha256: sha)

        if QwenModelManager.isAppleSilicon {
            // 3a. Disconnect at 420KB -> Source 2 HTTP 206 resume -> exact single-pass SHA-256
            let sDrop = try LocalHTTPFixtureServer { _, range, _ in
                if range == "bytes=0-0" { return .init(data: payload, supportRange: true) }
                return .init(data: payload, chunkSize: 32_768, chunkDelayUS: 5_000, dropAfterBytes: 420_000)
            }
            defer { sDrop.stop() }
            let sResume = try LocalHTTPFixtureServer { _, range, _ in
                if range == "bytes=0-0" { usleep(60_000) } // ensure sDrop ranks first
                return .init(data: payload, supportRange: true, chunkSize: 65_536)
            }
            defer { sResume.stop() }

            let dir1 = root.appendingPathComponent("qwen-resume", isDirectory: true)
            let mgr1 = QwenModelManager(
                storageDirectory: dir1, files: [qSpec],
                sources: [
                    QwenDownloadSource(id: "d", label: "Drop", baseURL: sDrop.baseURL),
                    QwenDownloadSource(id: "r", label: "Resume", baseURL: sResume.baseURL),
                ],
                cacheRootsOverride: []
            )
            let snap1 = try await mgr1.downloadAndInstall()
            try require(snap1.status == "installed", "Qwen resume install failed")
            try require(try Data(contentsOf: dir1.appendingPathComponent(qSpec.name)) == payload, "Qwen resume bytes mismatch")
            try require(sResume.observedRanges().contains { ($0 ?? "").hasPrefix("bytes=") && $0 != "bytes=0-0" }, "Qwen must send HTTP Range on resume")

            // 3b. Slow network + mid-flight cancel -> retains .part -> HTTP 200 (ignoring Range) clean recovery
            let sCancel200 = try LocalHTTPFixtureServer { _, _, idx in
                if idx == 1 { return .init(data: payload, supportRange: true, chunkSize: 16_384, chunkDelayUS: 25_000) }
                return .init(data: payload, force200IgnoringRange: true, chunkSize: 65_536)
            }
            defer { sCancel200.stop() }
            let dir2 = root.appendingPathComponent("qwen-cancel", isDirectory: true)
            let mgr2 = QwenModelManager(
                storageDirectory: dir2, files: [qSpec],
                sources: [QwenDownloadSource(id: "c", label: "Cancel", baseURL: sCancel200.baseURL)],
                cacheRootsOverride: []
            )
            let t = Task { try await mgr2.downloadAndInstall() }
            try await Task.sleep(for: .milliseconds(160))
            await mgr2.cancelDownload()
            var cancelled = false
            do { _ = try await t.value } catch QwenModelError.cancelled { cancelled = true }
            try require(cancelled, "Qwen cancelDownload must throw cancelled")
            let partSz = (try? fm.attributesOfItem(atPath: dir2.appendingPathComponent("weights.bin.part").path)[.size] as? NSNumber)?.int64Value ?? 0
            try require(partSz > 0 && partSz < qSpec.bytes, "Qwen cancel must preserve partial .part, got \(partSz)")
            let snap2 = try await mgr2.downloadAndInstall()
            try require(snap2.status == "installed", "Qwen recovery after HTTP 200 full restart failed")
            try require(try Data(contentsOf: dir2.appendingPathComponent(qSpec.name)) == payload, "Qwen 200-restart bytes mismatch")

            // 3c. HTTP 416 -> clears .part -> Source 2 succeeds
            let dir416 = root.appendingPathComponent("qwen-416", isDirectory: true)
            try fm.createDirectory(at: dir416, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            try Data(repeating: 0x11, count: 100_000).write(to: dir416.appendingPathComponent("weights.bin.part"))
            let s416 = try LocalHTTPFixtureServer { _, range, _ in
                if range == "bytes=0-0" { return .init(data: payload, supportRange: true) }
                return .init(data: payload, statusCode: 416)
            }
            defer { s416.stop() }
            let sOk = try LocalHTTPFixtureServer { _, range, _ in
                if range == "bytes=0-0" { usleep(60_000) }
                return .init(data: payload, chunkSize: 65_536)
            }
            defer { sOk.stop() }
            let mgr416 = QwenModelManager(
                storageDirectory: dir416, files: [qSpec],
                sources: [
                    QwenDownloadSource(id: "s416", label: "S416", baseURL: s416.baseURL),
                    QwenDownloadSource(id: "sok", label: "SOk", baseURL: sOk.baseURL),
                ],
                cacheRootsOverride: []
            )
            let snap416 = try await mgr416.downloadAndInstall()
            try require(snap416.status == "installed", "Qwen 416 fallback failed")

            // 3d. Oversized stream -> sizeMismatch; Corrupted stream -> checksumMismatch
            let sOver = try LocalHTTPFixtureServer { _, _, _ in .init(data: payload, supportRange: false, extraBytes: 8_192) }
            defer { sOver.stop() }
            var sawSizeMismatch = false
            do {
                _ = try await QwenModelManager(
                    storageDirectory: root.appendingPathComponent("qwen-over", isDirectory: true),
                    files: [qSpec],
                    sources: [QwenDownloadSource(id: "o", label: "Over", baseURL: sOver.baseURL)],
                    cacheRootsOverride: []
                ).downloadAndInstall()
            } catch QwenModelError.sizeMismatch { sawSizeMismatch = true }
            try require(sawSizeMismatch, "Qwen oversized stream must fail with sizeMismatch")

            let sBad = try LocalHTTPFixtureServer { _, _, _ in .init(data: payload, supportRange: false, corruptAt: 500_000) }
            defer { sBad.stop() }
            var sawHashMismatch = false
            do {
                _ = try await QwenModelManager(
                    storageDirectory: root.appendingPathComponent("qwen-bad", isDirectory: true),
                    files: [qSpec],
                    sources: [QwenDownloadSource(id: "b", label: "Bad", baseURL: sBad.baseURL)],
                    cacheRootsOverride: []
                ).downloadAndInstall()
            } catch QwenModelError.checksumMismatch { sawHashMismatch = true }
            try require(sawHashMismatch, "Qwen corrupted byte must fail with checksumMismatch")
        }

        if SpeakerModelManager.isAppleSilicon {
            let spkSpec = SpeakerModelFileSpec(
                localPath: "Embedding.mlmodelc/weights/weight.bin",
                repoID: "synthetic/spk", revision: "r1",
                remotePath: "Embedding.mlmodelc/weights/weight.bin",
                bytes: Int64(payload.count), sha256: sha
            )
            let sSpk = try LocalHTTPFixtureServer { _, _, idx in
                if idx == 1 { return .init(data: payload, supportRange: true, chunkSize: 16_384, chunkDelayUS: 25_000) }
                return .init(data: payload, supportRange: true, chunkSize: 65_536)
            }
            defer { sSpk.stop() }
            let dirSpk = root.appendingPathComponent("spk-resume", isDirectory: true)
            let mgrSpk = SpeakerModelManager(
                storageDirectory: dirSpk, files: [spkSpec],
                mirrors: [SpeakerDownloadMirror(id: "m1", label: "Local", host: sSpk.baseURL)],
                cacheRootsOverride: []
            )
            let st = Task { try await mgrSpk.downloadAndInstall() }
            try await Task.sleep(for: .milliseconds(150))
            await mgrSpk.cancelDownload()
            var spkCancelled = false
            do { _ = try await st.value } catch SpeakerModelError.cancelled { spkCancelled = true }
            try require(spkCancelled, "Speaker cancelDownload must throw cancelled")
            let spkSnap = try await mgrSpk.downloadAndInstall()
            try require(spkSnap.status == "installed", "Speaker resume install failed")
            try require(try Data(contentsOf: dirSpk.appendingPathComponent(spkSpec.localPath)) == payload, "Speaker bytes mismatch")
            try require(sSpk.observedRanges().contains { ($0 ?? "").hasPrefix("bytes=") && $0 != "bytes=0-0" }, "Speaker must resume via HTTP 206")
        }

        print("NativePerfR2Smoke: ISO8601 (2019 timestamps), ByteLineSplitter (4000-line burst & limits), Qwen+Speaker chunked download/resume/cancel/416/200/size/hash PASS")
    }
}
