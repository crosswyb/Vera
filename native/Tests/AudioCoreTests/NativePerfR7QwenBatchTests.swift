import AVFoundation
import Darwin
import Foundation
import Metal
import XCTest
@testable import AudioCore

final class NativePerfR7QwenBatchTests: XCTestCase {
    private static func makeSyntheticToneSamples(durationSeconds: Int, rate: Int = SpeechPCM.rate) -> [Int16] {
        let total = durationSeconds * rate
        var samples = [Int16](repeating: 0, count: total)
        // Modulated non-silent tone with periodic quiet valleys every 25s so LocalQuietValleyChunker cuts cleanly.
        for i in 0..<total {
            let sec = Double(i) / Double(rate)
            let valleyPos = sec.truncatingRemainder(dividingBy: 25.0)
            let amp: Double = (valleyPos > 24.4 && valleyPos < 24.8) ? 0.0005 : 0.25
            let val = amp * sin(2.0 * .pi * 440.0 * sec)
            samples[i] = Int16(max(-32767.0, min(32767.0, val * 32767.0)))
        }
        return samples
    }

    private static func writeMockQwenWorker(
        at url: URL,
        logPath: URL,
        mode: String = "ok",
        delaySeconds: Double = 0.0,
        startedMarker: URL? = nil,
        spawnLogPath: URL? = nil
    ) throws {
        let markerStr = startedMarker?.path ?? ""
        let spawnStr = spawnLogPath?.path ?? ""
        let script = """
        #!/usr/bin/env python3
        import json, os, sys, time, wave

        log_path = \(String(reflecting: logPath.path))
        mode = \(String(reflecting: mode))
        delay_s = \(delaySeconds)
        marker = \(String(reflecting: markerStr))
        spawn_log = \(String(reflecting: spawnStr))

        if spawn_log:
            with open(spawn_log, "a", encoding="utf-8") as sf:
                sf.write(f"{os.getpid()}\\n")
                sf.flush()

        def wav_ms(path):
            try:
                with wave.open(path, "rb") as w:
                    return int(round(w.getnframes() * 1000.0 / max(1, w.getframerate())))
            except Exception:
                return 1000

        def param_tag(req):
            hw = ",".join(req.get("hotwords") or [])
            lang = req.get("language") or ""
            cd = req.get("chunk_duration")
            mt = req.get("max_tokens")
            return f"lang={lang}|hw={hw}|cd={cd}|mt={mt}"

        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            req = json.loads(line)
            op = req.get("op")
            req_id = req.get("id")
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "op": op,
                    "batch_size": req.get("batch_size"),
                    "n_items": len(req.get("items") or []),
                    "language": req.get("language"),
                    "hotwords": req.get("hotwords"),
                    "chunk_duration": req.get("chunk_duration"),
                    "max_tokens": req.get("max_tokens"),
                    "items": req.get("items") or [req],
                }) + "\\n")
                fh.flush()

            if op == "warmup":
                out = {"id": req_id, "ok": True, "status": "warmed", "loaded": True, "elapsed_ms": 1, "peak_memory_mb": 128}
            elif op == "shutdown":
                out = {"id": req_id, "ok": True, "status": "shutdown", "loaded": False}
                sys.stdout.write(json.dumps(out) + "\\n")
                sys.stdout.flush()
                sys.exit(0)
            elif op == "transcribe":
                if marker:
                    with open(marker, "w", encoding="utf-8") as mf:
                        mf.write("started\\n")
                if delay_s > 0:
                    time.sleep(delay_s)
                if mode == "always_fail":
                    out = {"id": req_id, "ok": False, "error_code": "transcribe_failed", "error": "Synthetic single failure"}
                else:
                    path = req.get("audio_path") or ""
                    dur = wav_ms(path)
                    tag = f"|{param_tag(req)}" if mode == "echo_params" else ""
                    out = {
                        "id": req_id,
                        "ok": True,
                        "text": f"single:{os.path.basename(path)}:{dur}{tag}",
                        "language": req.get("language") or "Chinese",
                        "elapsed_ms": 2,
                        "audio_ms": dur,
                        "peak_memory_mb": 128,
                    }
            elif op == "transcribe_batch":
                if marker:
                    with open(marker, "w", encoding="utf-8") as mf:
                        mf.write("started\\n")
                if delay_s > 0:
                    time.sleep(delay_s)
                items = req.get("items") or []
                if len(items) > 4:
                    out = {"id": req_id, "ok": False, "error_code": "batch_too_large", "error": f"Too many items: {len(items)}"}
                elif mode == "unknown_op":
                    out = {"id": req_id, "ok": False, "error_code": "unknown_op", "error": "Unsupported op: transcribe_batch"}
                elif mode in ("batch_error", "always_fail"):
                    out = {"id": req_id, "ok": False, "error_code": "injected_batch_error", "error": "Synthetic batch failure"}
                elif mode == "count_mismatch":
                    out = {
                        "id": req_id,
                        "ok": True,
                        "results": [{"text": "only-one", "language": "Chinese", "audio_ms": 1000}],
                        "elapsed_ms": 3,
                        "audio_ms": 1000,
                        "peak_memory_mb": 160,
                    }
                else:
                    results = []
                    total_ms = 0
                    tag = f"|{param_tag(req)}" if mode == "echo_params" else ""
                    for idx, item in enumerate(items):
                        p = item.get("audio_path") or ""
                        dur = wav_ms(p)
                        total_ms += dur
                        results.append({
                            "text": f"batch[{idx}]:{os.path.basename(p)}:{dur}{tag}",
                            "language": req.get("language") or "Chinese",
                            "audio_ms": dur,
                        })
                    out = {
                        "id": req_id,
                        "ok": True,
                        "results": results,
                        "elapsed_ms": 3,
                        "audio_ms": total_ms,
                        "peak_memory_mb": 160,
                    }
            else:
                out = {"id": req_id, "ok": False, "error_code": "unknown_op", "error": f"Unsupported op: {op}"}
            if mode == "persistent_failure" and op in ("transcribe", "transcribe_batch"):
                out = {"id": req_id, "ok": False, "error_code": "bad_input", "error": "Injected failure"}
            if mode == "missing_single_text":
                if op == "transcribe_batch":
                    out = {"id": req_id, "ok": True, "results": []}
                elif op == "transcribe":
                    out = {"id": req_id, "ok": True}
            sys.stdout.write(json.dumps(out) + "\\n")
            sys.stdout.flush()
        """
        try Data(script.utf8).write(to: url)
        _ = Darwin.chmod(url.path, 0o755)
    }

    private static func readJSONLog(_ url: URL) throws -> [[String: Any]] {
        guard FileManager.default.fileExists(atPath: url.path) else { return [] }
        let raw = try String(contentsOf: url, encoding: .utf8)
        return try raw.split(separator: "\n").compactMap { line in
            guard !line.isEmpty else { return nil }
            return try JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any]
        }
    }

    private static func readSpawnCount(_ url: URL) throws -> Int {
        guard FileManager.default.fileExists(atPath: url.path) else { return 0 }
        return try String(contentsOf: url, encoding: .utf8).split(separator: "\n").filter { !$0.isEmpty }.count
    }

    private static func transcriptionCalls(_ log: URL) throws -> [[String: Any]] {
        try readJSONLog(log).filter { ($0["op"] as? String)?.hasPrefix("transcribe") == true }
    }

    func testBatchSizeEnvParsingClampingAndSanitizedWorkerEnv() {
        XCTAssertEqual(QwenASRClient.resolvedOfflineBatchSize(environment: [:]), 4)
        XCTAssertEqual(QwenASRClient.resolvedOfflineBatchSize(environment: ["VERA_QWEN_BATCH_SIZE": ""]), 4)
        XCTAssertEqual(QwenASRClient.resolvedOfflineBatchSize(environment: ["VERA_QWEN_BATCH_SIZE": "  "]), 4)
        XCTAssertEqual(QwenASRClient.resolvedOfflineBatchSize(environment: ["VERA_QWEN_BATCH_SIZE": "garbage"]), 4)
        XCTAssertEqual(QwenASRClient.resolvedOfflineBatchSize(environment: ["VERA_QWEN_BATCH_SIZE": "2.5"]), 4)
        XCTAssertEqual(QwenASRClient.resolvedOfflineBatchSize(environment: ["VERA_QWEN_BATCH_SIZE": "-5"]), 1)
        XCTAssertEqual(QwenASRClient.resolvedOfflineBatchSize(environment: ["VERA_QWEN_BATCH_SIZE": "0"]), 1)
        XCTAssertEqual(QwenASRClient.resolvedOfflineBatchSize(environment: ["VERA_QWEN_BATCH_SIZE": "1"]), 1)
        XCTAssertEqual(QwenASRClient.resolvedOfflineBatchSize(environment: ["VERA_QWEN_BATCH_SIZE": "2"]), 2)
        XCTAssertEqual(QwenASRClient.resolvedOfflineBatchSize(environment: ["VERA_QWEN_BATCH_SIZE": "3"]), 3)
        XCTAssertEqual(QwenASRClient.resolvedOfflineBatchSize(environment: ["VERA_QWEN_BATCH_SIZE": "4"]), 4)
        XCTAssertEqual(QwenASRClient.resolvedOfflineBatchSize(environment: ["VERA_QWEN_BATCH_SIZE": " 4 "]), 4)
        XCTAssertEqual(QwenASRClient.resolvedOfflineBatchSize(environment: ["VERA_QWEN_BATCH_SIZE": "8"]), 4)
        XCTAssertEqual(QwenASRClient.resolvedOfflineBatchSize(environment: ["VERA_QWEN_BATCH_SIZE": "999"]), 4)

        let env = QwenASRClient.makeSanitizedWorkerEnvironment(hostEnvironment: [
            "HOME": "/tmp/synthetic-home",
            "VERA_QWEN_BATCH_SIZE": "2",
            "SECRET_LEAK": "must-drop",
        ])
        XCTAssertEqual(env["VERA_QWEN_BATCH_SIZE"], "2")
        XCTAssertNil(env["SECRET_LEAK"])
        XCTAssertEqual(env["PATH"], "/usr/bin:/bin:/usr/sbin:/sbin")
    }

    func testLeftPadAttentionMaskInvariantsZeroNaNAndDiagonalUnmask() {
        // Pure-Swift exact reference check for causal + left-pad diagonal-unmasked attention mask
        // covering extreme asymmetry (padLens = [11, 5, 1, 0], maxLen = 12).
        let padLens = [11, 5, 1, 0]
        let maxLen = 12
        for (b, pad) in padLens.enumerated() {
            for q in 0..<maxLen {
                var row = [Float](repeating: -.infinity, count: maxLen)
                var unmaskedCount = 0
                for k in 0..<maxLen {
                    let allowed: Bool
                    if q >= pad {
                        allowed = (k >= pad) && (k <= q)
                    } else {
                        allowed = (k == q)
                    }
                    if allowed {
                        row[k] = 0.0
                        unmaskedCount += 1
                    }
                }
                // Every row MUST have >= 1 unmasked entry so softmax never sees all -inf (NaN).
                XCTAssertGreaterThanOrEqual(unmaskedCount, 1, "All -inf row at b=\(b) q=\(q)")
                if q < pad {
                    XCTAssertEqual(unmaskedCount, 1, "Pad query must unmask ONLY diagonal")
                    XCTAssertEqual(row[q], 0.0)
                } else {
                    XCTAssertEqual(unmaskedCount, q - pad + 1)
                    for k in 0..<pad {
                        XCTAssertTrue(row[k] == -.infinity, "Real query attended to pad key at b=\(b) q=\(q) k=\(k)")
                    }
                    for k in (q + 1)..<maxLen {
                        XCTAssertTrue(row[k] == -.infinity, "Real query attended to future key at b=\(b) q=\(q) k=\(k)")
                    }
                }
                // Verify softmax over finite scores + row mask has zero NaN/Inf and sums to 1.0.
                let scores = (0..<maxLen).map { Float($0 % 5) * 0.1 + row[$0] }
                let maxVal = scores.max()!
                let exps = scores.map { exp($0 - maxVal) }
                let sumExp = exps.reduce(0, +)
                XCTAssertTrue(sumExp.isFinite && sumExp > 0)
                let probs = exps.map { $0 / sumExp }
                for p in probs { XCTAssertTrue(p.isFinite && p >= 0) }
                if q >= pad {
                    for k in 0..<pad { XCTAssertEqual(probs[k], 0.0) }
                }
            }
        }
    }

    func testQwenTempWAVsStrict0600AndCleanupOnNormalAndError() async throws {
        let fm = FileManager.default
        let chunks = (0..<4).map { i in [Int16](repeating: Int16((i + 1) * 100), count: 1600) }
        var captured: [URL] = []
        try await QwenTempWAV.withTempWAVs(chunks) { urls in
            XCTAssertEqual(urls.count, 4)
            captured = urls
            for u in urls {
                let attrs = try fm.attributesOfItem(atPath: u.path)
                let mode = (attrs[.posixPermissions] as? NSNumber)?.intValue ?? 0
                XCTAssertEqual(mode & 0o777, 0o600)
            }
        }
        for u in captured {
            XCTAssertFalse(fm.fileExists(atPath: u.path))
        }

        struct SyntheticBoom: Error {}
        var errCaptured: [URL] = []
        do {
            try await QwenTempWAV.withTempWAVs(chunks) { urls in
                errCaptured = urls
                throw SyntheticBoom()
            }
            XCTFail("Expected SyntheticBoom")
        } catch is SyntheticBoom {}
        XCTAssertEqual(errCaptured.count, 4)
        for u in errCaptured {
            XCTAssertFalse(fm.fileExists(atPath: u.path))
        }
    }

    func testQwenASRClientTranscribeBatchSizesAndFallbackOnErrors() async throws {
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent("vera-r7-client-\(UUID().uuidString)", isDirectory: true)
        try fm.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? fm.removeItem(at: root) }

        var wavURLs: [URL] = []
        for i in 0..<4 {
            let u = root.appendingPathComponent("c\(i).wav")
            try SpeechPCM.wav(Self.makeSyntheticToneSamples(durationSeconds: i + 1)).write(to: u)
            wavURLs.append(u)
        }
        let requests = wavURLs.map { QwenTranscribeRequest(audioURL: $0, priority: .fileChunk, timeoutSeconds: 10.0) }

        // 1. Variable batch sizes B=1, 2, 3, 4 on healthy worker
        let logOK = root.appendingPathComponent("ok.log")
        let workerOK = root.appendingPathComponent("worker-ok.py")
        try Self.writeMockQwenWorker(at: workerOK, logPath: logOK, mode: "ok")
        let clientOK = QwenASRClient(binaryOverride: workerOK, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
        defer { Task { await clientOK.shutdown() } }

        // B=1 stays on single-chunk `transcribe` directly
        let resB1 = try await clientOK.transcribeBatch(Array(requests.prefix(2)), batchSize: 1)
        XCTAssertEqual(resB1.count, 2)
        XCTAssertTrue(resB1[0].text.hasPrefix("single:c0.wav:"))
        XCTAssertTrue(resB1[1].text.hasPrefix("single:c1.wav:"))

        // B=2, 3, 4 invoke `transcribe_batch` and preserve strict deterministic ordering
        for b in [2, 3, 4] {
            let slice = Array(requests.prefix(b))
            let res = try await clientOK.transcribeBatch(slice, batchSize: b)
            XCTAssertEqual(res.count, b)
            for idx in 0..<b {
                XCTAssertTrue(res[idx].text.hasPrefix("batch[\(idx)]:c\(idx).wav:"), "Order mismatch for B=\(b): \(res[idx].text)")
            }
        }
        await clientOK.shutdown()

        // 2. Transparent B=1 fallback on unknown_op, injected batch_error, and count_mismatch
        for mode in ["unknown_op", "batch_error", "count_mismatch"] {
            let logFail = root.appendingPathComponent("fail-\(mode).log")
            let workerFail = root.appendingPathComponent("worker-\(mode).py")
            try Self.writeMockQwenWorker(at: workerFail, logPath: logFail, mode: mode)
            let clientFail = QwenASRClient(binaryOverride: workerFail, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
            let res = try await clientFail.transcribeBatch(requests, batchSize: 4)
            await clientFail.shutdown()
            XCTAssertEqual(res.count, 4, "Fallback lost chunks for mode=\(mode)")
            for idx in 0..<4 {
                XCTAssertTrue(res[idx].text.hasPrefix("single:c\(idx).wav:"), "Expected B=1 fallback text for mode=\(mode), got \(res[idx].text)")
            }
        }
    }

    @MainActor
    func testFileTranscriptionRunQwenLocalBatchingFallbackAndMidFlightCancel() async throws {
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent("vera-r7-ft-\(UUID().uuidString)", isDirectory: true)
        try fm.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? fm.removeItem(at: root) }

        // 120s synthetic tone -> LocalQuietValleyChunker(22..30s) yields 5 chunks:
        // Batch 1 = chunks 0..3 (B=4), Tail = chunk 4 (B=1).
        let wav120 = root.appendingPathComponent("synth-120s.wav")
        try SpeechPCM.wav(Self.makeSyntheticToneSamples(durationSeconds: 120)).write(to: wav120)
        let speechCfg = SpeechSessionConfig.localQwen(hotwords: [], fallbackToApple: false, revision: 1)

        // 1. Normal B=4 offline run: exact ordering, 1 batch call + 1 single tail, monotonic checkpoints
        let logNormal = root.appendingPathComponent("ft-normal.log")
        let workerNormal = root.appendingPathComponent("ft-worker-normal.py")
        try Self.writeMockQwenWorker(at: workerNormal, logPath: logNormal, mode: "ok")
        let clientNormal = QwenASRClient(binaryOverride: workerNormal, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
        let ftNormal = FileTranscription(qwenClient: clientNormal, qwenInstalledOverride: true, qwenBatchSizeOverride: 4)
        var normalEvents: [AudioEvent] = []
        ftNormal.onEvent = { normalEvents.append($0) }
        try await ftNormal.run(url: wav120, meetingID: "r7-synth", epoch: "normal-b4", speech: speechCfg)
        await clientNormal.shutdown()

        let normalFinals = normalEvents.filter { $0.type == "transcript.final" }
        let normalProgress = normalEvents.filter { $0.type == "import.progress" }
        XCTAssertEqual(ftNormal.lastQwenBatchCallCount, 1)
        XCTAssertEqual(ftNormal.lastQwenBatchFallbackCount, 0)
        XCTAssertEqual(normalFinals.count, 5)
        XCTAssertTrue(normalFinals[0].text?.hasPrefix("batch[0]:") == true)
        XCTAssertTrue(normalFinals[1].text?.hasPrefix("batch[1]:") == true)
        XCTAssertTrue(normalFinals[2].text?.hasPrefix("batch[2]:") == true)
        XCTAssertTrue(normalFinals[3].text?.hasPrefix("batch[3]:") == true)
        XCTAssertTrue(normalFinals[4].text?.hasPrefix("single:") == true)
        // Strict monotonic start/end timestamps and progress checkpoints
        var prevEnd = 0
        for f in normalFinals {
            XCTAssertGreaterThanOrEqual(f.audioStartMS ?? -1, prevEnd)
            XCTAssertGreaterThan(f.audioEndMS ?? 0, f.audioStartMS ?? 0)
            prevEnd = f.audioEndMS ?? prevEnd
        }
        XCTAssertEqual(normalProgress.last?.audioEndMS, 120_000)

        // 2. Constrained B=1 and B=2 clamping
        let clientB1 = QwenASRClient(binaryOverride: workerNormal, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
        let ftB1 = FileTranscription(qwenClient: clientB1, qwenInstalledOverride: true, qwenBatchSizeOverride: 1)
        var b1Events: [AudioEvent] = []
        ftB1.onEvent = { b1Events.append($0) }
        try await ftB1.run(url: wav120, meetingID: "r7-synth", epoch: "clamped-b1", speech: speechCfg)
        await clientB1.shutdown()
        XCTAssertEqual(ftB1.lastQwenBatchCallCount, 0)
        XCTAssertEqual(b1Events.filter { $0.type == "transcript.final" }.count, 5)
        XCTAssertTrue(b1Events.filter { $0.type == "transcript.final" }.allSatisfy { $0.text?.hasPrefix("single:") == true })

        let clientB2 = QwenASRClient(binaryOverride: workerNormal, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
        let ftB2 = FileTranscription(qwenClient: clientB2, qwenInstalledOverride: true, qwenBatchSizeOverride: 2)
        var b2Events: [AudioEvent] = []
        ftB2.onEvent = { b2Events.append($0) }
        try await ftB2.run(url: wav120, meetingID: "r7-synth", epoch: "clamped-b2", speech: speechCfg)
        await clientB2.shutdown()
        XCTAssertEqual(ftB2.lastQwenBatchCallCount, 2) // (0,1), (2,3) + single tail (4)
        XCTAssertEqual(b2Events.filter { $0.type == "transcript.final" }.count, 5)

        // 3. Injected batch error inside FileTranscription -> transparent B=1 fallback with 100% completion
        struct InjectedBatchError: Error {}
        let clientFB = QwenASRClient(binaryOverride: workerNormal, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
        let ftFB = FileTranscription(
            qwenClient: clientFB,
            qwenInstalledOverride: true,
            qwenBatchSizeOverride: 4,
            qwenBatchOverride: { _, _ in throw InjectedBatchError() }
        )
        var fbEvents: [AudioEvent] = []
        ftFB.onEvent = { fbEvents.append($0) }
        try await ftFB.run(url: wav120, meetingID: "r7-synth", epoch: "injected-fallback", speech: speechCfg)
        await clientFB.shutdown()
        let fbFinals = fbEvents.filter { $0.type == "transcript.final" }
        XCTAssertEqual(ftFB.lastQwenBatchCallCount, 1)
        XCTAssertEqual(ftFB.lastQwenBatchFallbackCount, 1)
        XCTAssertEqual(fbFinals.count, 5)
        XCTAssertTrue(fbFinals.allSatisfy { $0.text?.hasPrefix("single:") == true })
        XCTAssertEqual(fbEvents.last?.audioEndMS, 120_000)

        // 4. Mid-flight cancellation between batches stops cleanly without running remaining batches
        let wav220 = root.appendingPathComponent("synth-220s.wav")
        try SpeechPCM.wav(Self.makeSyntheticToneSamples(durationSeconds: 220)).write(to: wav220) // ~9 chunks = 2+ batches
        let marker = root.appendingPathComponent("batch-started.marker")
        let logCancel = root.appendingPathComponent("ft-cancel.log")
        let workerSlow = root.appendingPathComponent("ft-worker-slow.py")
        try Self.writeMockQwenWorker(at: workerSlow, logPath: logCancel, mode: "ok", delaySeconds: 1.5, startedMarker: marker)
        let clientCancel = QwenASRClient(binaryOverride: workerSlow, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
        let ftCancel = FileTranscription(qwenClient: clientCancel, qwenInstalledOverride: true, qwenBatchSizeOverride: 4)
        let cancelTask = Task {
            try await ftCancel.run(url: wav220, meetingID: "r7-synth", epoch: "mid-cancel", speech: speechCfg)
        }
        for _ in 0..<300 {
            if fm.fileExists(atPath: marker.path) { break }
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertTrue(fm.fileExists(atPath: marker.path), "First batch did not start")
        await ftCancel.cancel()
        var sawCancel = false
        do {
            try await cancelTask.value
        } catch is CancellationError {
            sawCancel = true
        } catch QwenASRError.cancelled {
            sawCancel = true
        }
        await clientCancel.shutdown()
        XCTAssertTrue(sawCancel, "Mid-flight cancel must throw CancellationError or QwenASRError.cancelled")
        XCTAssertEqual(ftCancel.lastQwenBatchCallCount, 1, "Must not launch remaining batches after cancellation")
        XCTAssertEqual(ftCancel.lastQwenBatchFallbackCount, 0, "Cancellation must never trigger B=1 fallback")
    }

    func testCompatibleBatchRunsKeepPerItemOptionsAndBoundIPC() async throws {
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent("vera-r7-options-\(UUID())")
        try fm.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? fm.removeItem(at: root) }
        let log = root.appendingPathComponent("calls.log")
        let worker = root.appendingPathComponent("worker.py")
        try Self.writeMockQwenWorker(at: worker, logPath: log)
        let client = QwenASRClient(binaryOverride: worker, modelDirectoryOverride: root)
        defer { Task { await client.shutdown() } }
        let requests = (0..<10).map { i in
            QwenTranscribeRequest(
                audioURL: root.appendingPathComponent("tone\(i).wav"), startMS: i * 100, endMS: i * 100 + 99,
                hotwords: [i < 5 ? "Alpha" : "Beta"], language: i < 3 ? "Chinese" : "English",
                chunkDuration: i < 7 ? 33 : 20, maxTokens: i < 6 ? 100 : 50,
                priority: i < 8 ? .fileChunk : .liveRefinement
            )
        }
        let responses = try await client.transcribeBatch(requests, batchSize: 2)
        await client.shutdown()
        XCTAssertEqual(responses.map(\.language), requests.map(\.language))
        let rows = try Self.transcriptionCalls(log)
        XCTAssertEqual(rows.compactMap { $0["n_items"] as? Int }, [2, 0, 2, 0, 0, 0, 0, 0])
        var index = 0
        for row in rows {
            for item in try XCTUnwrap(row["items"] as? [[String: Any]]) {
                let request = try XCTUnwrap(requests.indices.contains(index) ? requests[index] : nil)
                XCTAssertEqual(item["audio_path"] as? String, request.audioURL.path)
                XCTAssertEqual(item["start_ms"] as? Int, request.startMS)
                XCTAssertEqual(item["end_ms"] as? Int, request.endMS)
                XCTAssertEqual(row["hotwords"] as? [String], request.hotwords)
                XCTAssertEqual(row["max_tokens"] as? Int, request.maxTokens)
                XCTAssertEqual(row["chunk_duration"] as? Int, Int(request.chunkDuration))
                index += 1
            }
        }
        XCTAssertEqual(index, requests.count)
    }

    func testMemoryPressureDoesNotRelaunchBatchWorker() async throws {
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent("vera-r7-pressure-\(UUID())")
        try fm.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? fm.removeItem(at: root) }
        let log = root.appendingPathComponent("calls.log")
        let marker = root.appendingPathComponent("started")
        let worker = root.appendingPathComponent("worker.py")
        try Self.writeMockQwenWorker(at: worker, logPath: log, delaySeconds: 1, startedMarker: marker)
        let client = QwenASRClient(binaryOverride: worker, modelDirectoryOverride: root)
        let request = QwenTranscribeRequest(audioURL: root.appendingPathComponent("tone.wav"))
        let task = Task { try await client.transcribeBatch([request, request]) }
        for _ in 0..<300 {
            if fm.fileExists(atPath: marker.path) { break }
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertTrue(fm.fileExists(atPath: marker.path))
        await client.terminateImmediatelyForMemoryPressure()
        do {
            _ = try await task.value
            XCTFail("Pressure must abort the in-flight batch")
        } catch QwenASRError.memoryPressureDegraded {}
        let running = await client.isWorkerRunning
        await client.shutdown()
        XCTAssertFalse(running)
        XCTAssertEqual(try Self.transcriptionCalls(log).count, 1)
    }

    @MainActor
    func testResumedFileWorkerFailureRetriesOnceAndRemovesTemporaryFiles() async throws {
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent("vera-r7-resume-\(UUID())")
        try fm.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? fm.removeItem(at: root) }
        let log = root.appendingPathComponent("calls.log")
        let worker = root.appendingPathComponent("worker.py")
        try Self.writeMockQwenWorker(at: worker, logPath: log, mode: "persistent_failure")
        let client = QwenASRClient(binaryOverride: worker, modelDirectoryOverride: root)
        let wav = root.appendingPathComponent("tone.wav")
        try SpeechPCM.wav([Int16](repeating: 3000, count: SpeechPCM.rate * 90)).write(to: wav)
        let ft = FileTranscription(qwenClient: client, qwenInstalledOverride: true, qwenBatchSizeOverride: 2)
        ft.onEvent = { _ in XCTFail("A failed batch cannot advance import checkpoints") }
        let speech = SpeechSessionConfig.localQwen(hotwords: [], fallbackToApple: false, revision: 1)
        do {
            try await ft.run(url: wav, meetingID: "r7-synth", epoch: "failure", speech: speech, startMS: 10_000)
            XCTFail("Expected persistent worker failure")
        } catch QwenASRError.workerError(let code, _) {
            XCTAssertEqual(code, "bad_input")
        }
        await client.shutdown()
        XCTAssertFalse(ft.lastResumeFellBackToFullDecode)
        XCTAssertEqual(ft.lastQwenBatchFallbackCount, 0, "The importer must not repeat the client's retry")
        let rows = try Self.transcriptionCalls(log)
        XCTAssertEqual(rows.compactMap { $0["op"] as? String }, ["transcribe_batch", "transcribe"])
        let batch = try XCTUnwrap(rows.first?["items"] as? [[String: Any]])
        let retry = try XCTUnwrap(rows.last?["items"] as? [[String: Any]])
        XCTAssertEqual(retry.count, 1)
        XCTAssertEqual(retry.first?["audio_path"] as? String, batch.first?["audio_path"] as? String)
        for row in rows {
            for item in try XCTUnwrap(row["items"] as? [[String: Any]]) {
                let path = try XCTUnwrap(item["audio_path"] as? String)
                XCTAssertFalse(fm.fileExists(atPath: path))
            }
        }
    }

    func testTranscribeBatchHeterogeneousPartitioningAndChunkedIPCSlices() async throws {
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent("vera-r7-partition-\(UUID().uuidString)", isDirectory: true)
        try fm.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? fm.removeItem(at: root) }

        var wavs: [URL] = []
        for i in 0..<4 {
            let u = root.appendingPathComponent("p\(i).wav")
            try SpeechPCM.wav(Self.makeSyntheticToneSamples(durationSeconds: i + 1)).write(to: u)
            wavs.append(u)
        }

        // 1. Heterogeneous runs preserve per-item language, hotwords, chunkDuration, maxTokens
        let heteroLog = root.appendingPathComponent("hetero.log")
        let workerHetero = root.appendingPathComponent("worker-hetero.py")
        try Self.writeMockQwenWorker(at: workerHetero, logPath: heteroLog, mode: "echo_params")
        let clientHetero = QwenASRClient(binaryOverride: workerHetero, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
        let heteroReqs: [QwenTranscribeRequest] = [
            QwenTranscribeRequest(audioURL: wavs[0], hotwords: ["alpha"], language: "Chinese", chunkDuration: 30, maxTokens: 512),
            QwenTranscribeRequest(audioURL: wavs[1], hotwords: ["alpha"], language: " chinese ", chunkDuration: 30, maxTokens: 512),
            QwenTranscribeRequest(audioURL: wavs[2], hotwords: ["alpha"], language: "English", chunkDuration: 30, maxTokens: 512),
            QwenTranscribeRequest(audioURL: wavs[3], hotwords: ["beta"], language: "English", chunkDuration: 30, maxTokens: 512),
            QwenTranscribeRequest(audioURL: wavs[0], hotwords: ["beta"], language: "English", chunkDuration: 20, maxTokens: 256),
            QwenTranscribeRequest(audioURL: wavs[1], hotwords: ["beta"], language: "English", chunkDuration: 20, maxTokens: 256),
        ]
        let res = try await clientHetero.transcribeBatch(heteroReqs, batchSize: 4)
        await clientHetero.shutdown()
        XCTAssertEqual(res.count, 6)
        XCTAssertTrue(res[0].text.contains("batch[0]:p0.wav:") && res[0].text.contains("lang=Chinese|hw=alpha|cd=30|mt=512"))
        XCTAssertTrue(res[1].text.contains("batch[1]:p1.wav:") && res[1].text.contains("lang=Chinese|hw=alpha|cd=30|mt=512"))
        let firstItems = try XCTUnwrap(Self.transcriptionCalls(heteroLog).first?["items"] as? [[String: Any]])
        XCTAssertEqual(firstItems.last?["language"] as? String, " chinese ", "Silent rows need the original language spelling")
        XCTAssertTrue(res[2].text.contains("single:p2.wav:") && res[2].text.contains("lang=English|hw=alpha|cd=30|mt=512"))
        XCTAssertTrue(res[3].text.contains("single:p3.wav:") && res[3].text.contains("lang=English|hw=beta|cd=30|mt=512"))
        XCTAssertTrue(res[4].text.contains("batch[0]:p0.wav:") && res[4].text.contains("lang=English|hw=beta|cd=20|mt=256"))
        XCTAssertTrue(res[5].text.contains("batch[1]:p1.wav:") && res[5].text.contains("lang=English|hw=beta|cd=20|mt=256"))

        // 2. Homogeneous >4 requests are chunked into <=4 IPC slices (10 -> 4+4+2, 5 -> 4+single)
        let chunkLog = root.appendingPathComponent("chunk.log")
        let workerChunk = root.appendingPathComponent("worker-chunk.py")
        try Self.writeMockQwenWorker(at: workerChunk, logPath: chunkLog, mode: "ok")
        let clientChunk = QwenASRClient(binaryOverride: workerChunk, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
        let tenReqs = (0..<10).map { QwenTranscribeRequest(audioURL: wavs[$0 % 4], priority: .fileChunk, timeoutSeconds: 10.0) }
        let tenRes = try await clientChunk.transcribeBatch(tenReqs, batchSize: 4)
        let fiveRes = try await clientChunk.transcribeBatch(Array(tenReqs.prefix(5)), batchSize: 4)
        await clientChunk.shutdown()
        XCTAssertEqual(tenRes.count, 10)
        XCTAssertEqual(fiveRes.count, 5)
        let ops = try Self.readJSONLog(chunkLog)
            .filter { ($0["op"] as? String) != "shutdown" }
            .map { "\($0["op"] as? String ?? ""):\($0["n_items"] as? Int ?? 0)" }
        XCTAssertEqual(ops, ["transcribe_batch:4", "transcribe_batch:4", "transcribe_batch:2", "transcribe_batch:4", "transcribe:0"])

        // Once an old process rejects the batch op, use single requests for
        // later slices and later file flushes until a new worker is started.
        let legacyLog = root.appendingPathComponent("legacy.log")
        let workerLegacy = root.appendingPathComponent("worker-legacy.py")
        try Self.writeMockQwenWorker(at: workerLegacy, logPath: legacyLog, mode: "unknown_op")
        let legacy = QwenASRClient(binaryOverride: workerLegacy, modelDirectoryOverride: root)
        let first = try await legacy.transcribeBatch(tenReqs, batchSize: 4)
        let next = try await legacy.transcribeBatch(Array(tenReqs.prefix(4)), batchSize: 4)
        await legacy.shutdown()
        XCTAssertEqual(first.count + next.count, 14)
        let legacyOps = try Self.transcriptionCalls(legacyLog).compactMap { $0["op"] as? String }
        XCTAssertEqual(legacyOps, ["transcribe_batch"] + Array(repeating: "transcribe", count: 14))
    }

    @MainActor
    func testMemoryPressureNoRespawnFatalPropagationNoDoubleFallbackAndResumeErrorFencing() async throws {
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent("vera-r7-hardening-\(UUID().uuidString)", isDirectory: true)
        try fm.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? fm.removeItem(at: root) }

        var wavs: [URL] = []
        for i in 0..<4 {
            let u = root.appendingPathComponent("m\(i).wav")
            try SpeechPCM.wav(Self.makeSyntheticToneSamples(durationSeconds: i + 1)).write(to: u)
            wavs.append(u)
        }
        let reqs = wavs.map { QwenTranscribeRequest(audioURL: $0, priority: .fileChunk, timeoutSeconds: 10.0) }
        let wav120 = root.appendingPathComponent("synth-120s.wav")
        try SpeechPCM.wav(Self.makeSyntheticToneSamples(durationSeconds: 120)).write(to: wav120)
        let wav150 = root.appendingPathComponent("synth-150s.wav")
        try SpeechPCM.wav(Self.makeSyntheticToneSamples(durationSeconds: 150)).write(to: wav150)
        let speechCfg = SpeechSessionConfig.localQwen(hotwords: [], fallbackToApple: false, revision: 1)

        // 1. Active + queued terminateImmediatelyForMemoryPressure throws .memoryPressureDegraded with zero respawn
        let mpMarker = root.appendingPathComponent("mp.marker")
        let mpLog = root.appendingPathComponent("mp.log")
        let mpSpawns = root.appendingPathComponent("mp.spawns")
        let workerMP = root.appendingPathComponent("worker-mp.py")
        try Self.writeMockQwenWorker(at: workerMP, logPath: mpLog, mode: "ok", delaySeconds: 2.0, startedMarker: mpMarker, spawnLogPath: mpSpawns)
        let clientMP = QwenASRClient(binaryOverride: workerMP, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
        let activeTask = Task { try await clientMP.transcribeBatch(reqs, batchSize: 4) }
        for _ in 0..<300 {
            if fm.fileExists(atPath: mpMarker.path) { break }
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertTrue(fm.fileExists(atPath: mpMarker.path))
        let queuedTask = Task { try await clientMP.transcribeBatch(reqs, batchSize: 4) }
        for _ in 0..<100 {
            if await clientMP.queuedJobCount >= 1 { break }
            try await Task.sleep(for: .milliseconds(10))
        }
        await clientMP.terminateImmediatelyForMemoryPressure()
        do {
            _ = try await activeTask.value
            XCTFail("Expected active batch to throw memoryPressureDegraded")
        } catch QwenASRError.memoryPressureDegraded {}
        do {
            _ = try await queuedTask.value
            XCTFail("Expected queued batch to throw memoryPressureDegraded")
        } catch QwenASRError.memoryPressureDegraded {}
        let mpRunning = await clientMP.isWorkerRunning
        XCTAssertFalse(mpRunning)
        XCTAssertEqual(try Self.readSpawnCount(mpSpawns), 1)
        let mpOps = try Self.readJSONLog(mpLog).map { $0["op"] as? String ?? "" }
        XCTAssertFalse(mpOps.contains("transcribe"))

        // 2. FileTranscription.flushPendingBatch rethrows fatal errors without B=1 fallback or respawn
        for fatalErr in [QwenASRError.memoryPressureDegraded, .binaryNotFound, .modelNotInstalled] {
            let fLog = root.appendingPathComponent("f-\(UUID().uuidString).log")
            let fSpawns = root.appendingPathComponent("f-\(UUID().uuidString).spawns")
            let fWorker = root.appendingPathComponent("worker-f-\(UUID().uuidString).py")
            try Self.writeMockQwenWorker(at: fWorker, logPath: fLog, mode: "ok", spawnLogPath: fSpawns)
            let clientF = QwenASRClient(binaryOverride: fWorker, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
            let ftF = FileTranscription(
                qwenClient: clientF,
                qwenInstalledOverride: true,
                qwenBatchSizeOverride: 4,
                qwenBatchOverride: { _, _ in throw fatalErr }
            )
            do {
                try await ftF.run(url: wav120, meetingID: "r7-hardening", epoch: "fatal", speech: speechCfg)
                XCTFail("Expected \(fatalErr)")
            } catch let err as QwenASRError {
                XCTAssertEqual(err, fatalErr)
            }
            await clientF.shutdown()
            XCTAssertEqual(ftF.lastQwenBatchFallbackCount, 0)
            XCTAssertEqual(try Self.readSpawnCount(fSpawns), 0)
        }

        // 3. Production path (qwenBatchOverride == nil) avoids double B=1 retry amplification
        let failAllLog = root.appendingPathComponent("fail-all.log")
        let workerFailAll = root.appendingPathComponent("worker-fail-all.py")
        try Self.writeMockQwenWorker(at: workerFailAll, logPath: failAllLog, mode: "always_fail")
        let clientFailAll = QwenASRClient(binaryOverride: workerFailAll, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
        let ftNoDouble = FileTranscription(qwenClient: clientFailAll, qwenInstalledOverride: true, qwenBatchSizeOverride: 4)
        do {
            try await ftNoDouble.run(url: wav120, meetingID: "r7-hardening", epoch: "no-double", speech: speechCfg)
            XCTFail("Expected workerError")
        } catch QwenASRError.workerError {}
        await clientFailAll.shutdown()
        XCTAssertEqual(ftNoDouble.lastQwenBatchFallbackCount, 0)
        let failAllOps = try Self.readJSONLog(failAllLog).map { $0["op"] as? String ?? "" }.filter { $0 != "shutdown" }
        XCTAssertEqual(failAllOps, ["transcribe_batch", "transcribe"])

        // A malformed single response after a bad batch count is already a retry.
        let malformedLog = root.appendingPathComponent("malformed.log")
        let malformedWorker = root.appendingPathComponent("worker-malformed.py")
        try Self.writeMockQwenWorker(at: malformedWorker, logPath: malformedLog, mode: "missing_single_text")
        let malformedClient = QwenASRClient(binaryOverride: malformedWorker, modelDirectoryOverride: root)
        let malformed = FileTranscription(qwenClient: malformedClient, qwenInstalledOverride: true, qwenBatchSizeOverride: 4)
        do {
            try await malformed.run(url: wav120, meetingID: "r7-hardening", epoch: "malformed", speech: speechCfg)
            XCTFail("Expected invalidProtocolResponse")
        } catch QwenASRError.invalidProtocolResponse {}
        await malformedClient.shutdown()
        let malformedOps = try Self.transcriptionCalls(malformedLog).compactMap { $0["op"] as? String }
        XCTAssertEqual(malformedOps, ["transcribe_batch", "transcribe"])
        XCTAssertEqual(malformed.lastQwenBatchFallbackCount, 0)

        // 4. Resumed runQwenLocal (startMS >= 5000, usedTimeRange == true) throws immediately on first-batch QwenASRError
        let okLog = root.appendingPathComponent("ok-res.log")
        let workerOK = root.appendingPathComponent("worker-ok-res.py")
        try Self.writeMockQwenWorker(at: workerOK, logPath: okLog, mode: "ok")
        for resumeErr in [QwenASRError.cancelled, .memoryPressureDegraded] {
            var rangedOpens = 0
            var fullOpens = 0
            let clientRes = QwenASRClient(binaryOverride: workerOK, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
            let ftRes = FileTranscription(
                qwenClient: clientRes,
                qwenInstalledOverride: true,
                decoderOpener: { asset, format, range in
                    if range != nil { rangedOpens += 1 } else { fullOpens += 1 }
                    return try await FileAudioDecoder.open(asset, format: format, range: range)
                },
                qwenBatchSizeOverride: 4,
                qwenBatchOverride: { _, _ in throw resumeErr }
            )
            do {
                try await ftRes.run(url: wav150, meetingID: "r7-hardening", epoch: "resume", speech: speechCfg, startMS: 10_000)
                XCTFail("Expected \(resumeErr)")
            } catch let err as QwenASRError {
                XCTAssertEqual(err, resumeErr)
            }
            await clientRes.shutdown()
            XCTAssertTrue(ftRes.lastResumeUsedTimeRange)
            XCTAssertFalse(ftRes.lastResumeFellBackToFullDecode)
            XCTAssertEqual(rangedOpens, 1)
            XCTAssertEqual(fullOpens, 0)
        }
        do {
            var rangedOpens = 0
            var fullOpens = 0
            let clientResW = QwenASRClient(binaryOverride: workerFailAll, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
            let ftResW = FileTranscription(
                qwenClient: clientResW,
                qwenInstalledOverride: true,
                decoderOpener: { asset, format, range in
                    if range != nil { rangedOpens += 1 } else { fullOpens += 1 }
                    return try await FileAudioDecoder.open(asset, format: format, range: range)
                },
                qwenBatchSizeOverride: 4
            )
            do {
                try await ftResW.run(url: wav150, meetingID: "r7-hardening", epoch: "resume-w", speech: speechCfg, startMS: 10_000)
                XCTFail("Expected workerError")
            } catch QwenASRError.workerError {}
            await clientResW.shutdown()
            XCTAssertTrue(ftResW.lastResumeUsedTimeRange)
            XCTAssertFalse(ftResW.lastResumeFellBackToFullDecode)
            XCTAssertEqual(rangedOpens, 1)
            XCTAssertEqual(fullOpens, 0)
        }
    }

    func testRealQwenModelBatchVsSingleParityWhenInstalled() async throws {
        guard let path = ProcessInfo.processInfo.environment["VERA_QWEN_MODEL_DIR"], path.hasPrefix("/") else {
            throw XCTSkip("Set VERA_QWEN_MODEL_DIR to an isolated absolute model directory for real Qwen parity")
        }
        guard MTLCreateSystemDefaultDevice() != nil else {
            throw XCTSkip("Metal GPU unavailable on this host")
        }
        let modelDir = URL(fileURLWithPath: path)
        let safetensors = modelDir.appendingPathComponent("model.safetensors")
        guard FileManager.default.fileExists(atPath: safetensors.path),
              let workerBin = QwenASRClient.locateWorkerBinary() else {
            throw XCTSkip("Real Qwen3-ASR-1.7B-8bit weights or ZSJHQwenASR worker binary not installed on CI")
        }

        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent("vera-r7-real-\(UUID().uuidString)", isDirectory: true)
        try fm.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? fm.removeItem(at: root) }

        // Synthesize 4 short tone/speech WAVs without real user data and compare B=1 vs B=4 via worker IPC.
        var wavs: [URL] = []
        for idx in 0..<4 {
            let u = root.appendingPathComponent("tone-\(idx).wav")
            try SpeechPCM.wav(Self.makeSyntheticToneSamples(durationSeconds: 2 + idx)).write(to: u)
            wavs.append(u)
        }
        let client = QwenASRClient(binaryOverride: workerBin, modelDirectoryOverride: modelDir, idleTimeoutSeconds: 10)
        defer { Task { await client.shutdown() } }
        let reqs = wavs.map { QwenTranscribeRequest(audioURL: $0, priority: .fileChunk, timeoutSeconds: 60.0) }
        let b1 = try await client.transcribeBatch(reqs, modelDirectory: modelDir, batchSize: 1)
        let b4 = try await client.transcribeBatchOnce(reqs, batchSize: 4, modelDirectory: modelDir)
        XCTAssertEqual(b1.count, 4)
        XCTAssertEqual(b4.count, 4)
        for i in 0..<4 {
            XCTAssertEqual(b1[i].text, b4[i].text)
            XCTAssertEqual(b1[i].language, b4[i].language)
            XCTAssertEqual(b1[i].audioMS, b4[i].audioMS)
        }
        let silence = root.appendingPathComponent("silence.wav")
        try SpeechPCM.wav([Int16](repeating: 0, count: SpeechPCM.rate)).write(to: silence)
        for spellings in [["Chinese", " chinese ", "CHINESE"], ["auto", " Auto "], ["", " "]] {
            let rows = spellings.map { QwenTranscribeRequest(audioURL: silence, language: $0) }
            let singles = try await client.transcribeBatch(rows, modelDirectory: modelDir, batchSize: 1)
            let batch = try await client.transcribeBatchOnce(rows, batchSize: 4, modelDirectory: modelDir)
            XCTAssertEqual(singles.map(\.language), spellings.map { Optional($0) })
            XCTAssertEqual(batch.map(\.language), singles.map(\.language))
            XCTAssertEqual(batch.map(\.text), singles.map(\.text))
            XCTAssertEqual(batch.map(\.audioMS), singles.map(\.audioMS))
        }
        await client.shutdown()
    }
}
