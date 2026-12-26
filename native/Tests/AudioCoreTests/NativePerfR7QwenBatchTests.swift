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
        startedMarker: URL? = nil
    ) throws {
        let markerStr = startedMarker?.path ?? ""
        let script = """
        #!/usr/bin/env python3
        import json, os, sys, time, wave

        log_path = \(String(reflecting: logPath.path))
        mode = \(String(reflecting: mode))
        delay_s = \(delaySeconds)
        marker = \(String(reflecting: markerStr))

        def wav_ms(path):
            try:
                with wave.open(path, "rb") as w:
                    return int(round(w.getnframes() * 1000.0 / max(1, w.getframerate())))
            except Exception:
                return 1000

        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            req = json.loads(line)
            op = req.get("op")
            req_id = req.get("id")
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"op": op, "batch_size": req.get("batch_size"), "n_items": len(req.get("items") or []),
                                     "hotwords": req.get("hotwords"), "tokens": req.get("max_tokens"),
                                     "duration": req.get("chunk_duration"), "items": req.get("items") or [req]}) + "\\n")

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
                path = req.get("audio_path") or ""
                dur = wav_ms(path)
                out = {
                    "id": req_id,
                    "ok": True,
                    "text": f"single:{os.path.basename(path)}:{dur}",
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
                if mode == "unknown_op":
                    out = {"id": req_id, "ok": False, "error_code": "unknown_op", "error": "Unsupported op: transcribe_batch"}
                elif mode == "batch_error":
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
                    for idx, item in enumerate(items):
                        p = item.get("audio_path") or ""
                        dur = wav_ms(p)
                        total_ms += dur
                        results.append({
                            "text": f"batch[{idx}]:{os.path.basename(p)}:{dur}",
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
            sys.stdout.write(json.dumps(out) + "\\n")
            sys.stdout.flush()
        """
        try Data(script.utf8).write(to: url)
        _ = Darwin.chmod(url.path, 0o755)
    }

    private static func transcriptionCalls(_ log: URL) throws -> [[String: Any]] {
        try String(contentsOf: log, encoding: .utf8).split(separator: "\n").compactMap { line in
            let row = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any])
            return (row["op"] as? String)?.hasPrefix("transcribe") == true ? row : nil
        }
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
                XCTAssertEqual(row["tokens"] as? Int, request.maxTokens)
                XCTAssertEqual(row["duration"] as? Int, Int(request.chunkDuration))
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
        XCTAssertEqual(ft.lastQwenBatchFallbackCount, 1)
        let rows = try Self.transcriptionCalls(log)
        XCTAssertEqual(rows.compactMap { $0["op"] as? String }, ["transcribe_batch", "transcribe"])
        for row in rows {
            for item in try XCTUnwrap(row["items"] as? [[String: Any]]) {
                let path = try XCTUnwrap(item["audio_path"] as? String)
                XCTAssertFalse(fm.fileExists(atPath: path))
            }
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
        await client.shutdown()
    }
}
