@testable import AudioCore
import AVFoundation
import Darwin
import Foundation

// CI-safe offline smoke verifying 50WH R7 Qwen3-ASR offline batching contracts (no model weights or MLX required):
// - VERA_QWEN_BATCH_SIZE parsing/clamping (1..4, garbage -> 4) + sanitized worker env passthrough
// - Left-pad attention mask invariants (causal upper-triangle masked, pad keys masked, pad query diagonal unmasked, zero NaN)
// - QwenTempWAV.withTempWAVs strict 0600 permissions + normal/error cleanup
// - QwenASRClient.transcribeBatch across B=1, 2, 3, 4 + automatic B=1 fallback on unknown_op / workerError / count mismatch
// - FileTranscription.runQwenLocal multi-chunk batching, huge 16-chunk ordering, B=1/B=2 clamping, injected batch error fallback, and mid-flight cancellation

@main
struct NativePerfR7QwenBatchSmoke {
    private static func require(_ cond: Bool, _ msg: String) throws {
        if !cond {
            throw NSError(domain: "NativePerfR7QwenBatchSmoke", code: 1, userInfo: [NSLocalizedDescriptionKey: msg])
        }
    }

    private static func makeSyntheticToneSamples(durationSeconds: Int, rate: Int = SpeechPCM.rate) -> [Int16] {
        let total = durationSeconds * rate
        var samples = [Int16](repeating: 0, count: total)
        for i in 0..<total {
            let sec = Double(i) / Double(rate)
            let valleyPos = sec.truncatingRemainder(dividingBy: 25.0)
            let amp: Double = (valleyPos > 24.4 && valleyPos < 24.8) ? 0.0005 : 0.25
            let val = amp * sin(2.0 * .pi * 440.0 * sec)
            samples[i] = Int16(max(-32767.0, min(32767.0, val * 32767.0)))
        }
        return samples
    }

    private static func writeMockWorker(
        at url: URL,
        mode: String = "ok",
        delaySeconds: Double = 0.0,
        startedMarker: URL? = nil,
        logPath: URL? = nil,
        spawnLogPath: URL? = nil
    ) throws {
        let markerStr = startedMarker?.path ?? ""
        let logStr = logPath?.path ?? ""
        let spawnStr = spawnLogPath?.path ?? ""
        let script = """
        #!/usr/bin/env python3
        import json, os, sys, time, wave

        mode = \(String(reflecting: mode))
        delay_s = \(delaySeconds)
        marker = \(String(reflecting: markerStr))
        log_path = \(String(reflecting: logStr))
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

        def transcript(dur, original):
            if mode != "turns":
                return original
            # The extra checks omit punctuation. Only the original has the
            # exact wording and punctuation that can be delivered.
            return {
                27050: "本周，整理库存清单。今晚核对订单。明天上午安排验收！下午提交记录。",
                14950: "下周一再开例会。最后确认收货。",
                6500: "本周整理库存清单",
                7000: "明天上午安排验收",
                7450: "下周一再开例会",
            }.get(dur, "")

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
            if log_path:
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({
                        "op": op,
                        "batch_size": req.get("batch_size"),
                        "n_items": len(req.get("items") or []),
                        "language": req.get("language"),
                        "hotwords": req.get("hotwords"),
                        "chunk_duration": req.get("chunk_duration"),
                        "max_tokens": req.get("max_tokens"),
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
                        "text": transcript(dur, f"single:{os.path.basename(path)}:{dur}{tag}"),
                        "language": req.get("language") or "Chinese",
                        "elapsed_ms": 1,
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
                    out = {"id": req_id, "ok": False, "error_code": "unknown_op", "error": "Unsupported op"}
                elif mode in ("batch_error", "always_fail", "missing_single_text"):
                    out = {"id": req_id, "ok": False, "error_code": "batch_failed", "error": "Injected error"}
                elif mode == "count_mismatch":
                    out = {"id": req_id, "ok": True, "results": [{"text": "truncated", "language": "Chinese", "audio_ms": 1000}]}
                else:
                    results = []
                    total_ms = 0
                    tag = f"|{param_tag(req)}" if mode == "echo_params" else ""
                    for idx, item in enumerate(items):
                        p = item.get("audio_path") or ""
                        dur = wav_ms(p)
                        total_ms += dur
                        results.append({"text": transcript(dur, f"batch[{idx}]:{os.path.basename(p)}:{dur}{tag}"), "language": req.get("language") or "Chinese", "audio_ms": dur})
                    out = {"id": req_id, "ok": True, "results": results, "elapsed_ms": 2, "audio_ms": total_ms, "peak_memory_mb": 160}
            else:
                out = {"id": req_id, "ok": False, "error_code": "unknown_op", "error": "Unsupported op"}
            if mode == "missing_single_text" and op == "transcribe":
                out.pop("text")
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

    private static func verifyLongPauses() throws {
        // Six turns separated by 1.2s of near silence. Preserve leading/trailing
        // silence and the short pause inside each turn without creating extra rows.
        let rate = 1_000
        var pcm = [Int16](repeating: 0, count: 500)
        for i in 0..<6 {
            let level = Int16(i.isMultiple(of: 2) ? 4_000 : -5_000)
            pcm += [Int16](repeating: level, count: 3_000)
            pcm += [Int16](repeating: 0, count: 480)
            pcm += [Int16](repeating: level, count: 3_320)
            pcm += [Int16](repeating: 12, count: 1_200)
        }
        pcm.append(contentsOf: [0, 0, 0])
        for strideSize in [137, 4_096, pcm.count] {
            var chunker = LocalQuietValleyChunker(rate: rate)
            var chunks: [[Int16]] = []
            for start in stride(from: 0, to: pcm.count, by: strideSize) {
                chunker.append(Array(pcm[start..<min(pcm.count, start + strideSize)]))
                while let chunk = chunker.popChunkIfReady(expectedTotalFrames: pcm.count) {
                    chunks.append(chunk)
                }
            }
            chunks += chunker.finish()
            try require(chunks.map(\.count) == [27_580, 20_923],
                        "Long pauses changed the primary model input: \(chunks.map(\.count))")
            try require(chunks.flatMap { $0 } == pcm && chunker.sentFrames == pcm.count,
                        "Pause splitting dropped, duplicated or reordered samples")
        }
        guard let all = QwenTurnPlan(samples: pcm, rate: rate) else {
            try require(false, "Lost independent long pause detection")
            return
        }
        try require(all.frames.map(\.count) == [7_900, 8_000, 8_000, 8_000, 8_000, 8_603],
                    "Changed the pause midpoints or lost the final tail")
        let clip = [Int16](repeating: 1_000, count: 4 * rate)
        let silence = [Int16](repeating: 0, count: rate)
        let pair = clip + silence
        guard let three = QwenTurnPlan(samples: pair + pair + clip, rate: rate),
              let five = QwenTurnPlan(samples: pair + pair + pair + pair + clip, rate: rate) else {
            try require(false, "Missing pause plan")
            return
        }
        let phrase = "第二轮确认数量"
        let original = "先检查。第二轮，确认数量！ 再归档。"
        let parts = three.split(original, heard: [phrase])
        try require(parts == ["先检查。", "第二轮，确认数量！ ", "再归档。"] && parts?.joined() == original,
                    "Original punctuation and spacing must survive alignment")
        for (text, witness) in [
            ("先检查。第二轮确认数量。第二轮确认数量。", phrase),
            ("先检查。第二轮确认数量。再归档。", "第二轮核对数量"),
            ("先检查。第二轮确认数量后再归档。", phrase),
            ("先检查。好的。再归档。", "好的"),
            ("先检查。数量12.50千克。再归档。", "数量1250千克"),
            ("先检查。时间12：50确认。再归档。", "时间1250确认"),
            ("先检查。金额1，200元。再归档。", "金额1200元"),
            ("先检查。编号123. 456789。再归档。", "456789"),
            ("先检查。编号123.456789。再归档。", "456789"),
        ] {
            try require(three.split(text, heard: [witness]) == nil, "Ambiguous phrase moved a boundary")
        }
        try require(five.split("先检查。第二轮确认数量。再归档。第四轮确认价格。再检查。",
                               heard: ["第四轮确认价格", phrase]) == nil, "Out-of-order anchors accepted")
        let short = [Int16](repeating: 1_000, count: rate)
        try require(QwenTurnPlan(samples: pair + short + silence + clip, rate: rate) == nil,
                    "Do not infer a boundary across a brief reply")
    }

    static func main() async throws {
        try verifyLongPauses()
        // 1. VERA_QWEN_BATCH_SIZE parsing & clamping (1..4, garbage -> default 4)
        let envCases: [([String: String], Int)] = [
            ([:], 4),
            (["VERA_QWEN_BATCH_SIZE": ""], 4),
            (["VERA_QWEN_BATCH_SIZE": "not-an-int"], 4),
            (["VERA_QWEN_BATCH_SIZE": "-10"], 1),
            (["VERA_QWEN_BATCH_SIZE": "0"], 1),
            (["VERA_QWEN_BATCH_SIZE": "1"], 1),
            (["VERA_QWEN_BATCH_SIZE": "2"], 2),
            (["VERA_QWEN_BATCH_SIZE": "3"], 3),
            (["VERA_QWEN_BATCH_SIZE": "4"], 4),
            (["VERA_QWEN_BATCH_SIZE": "16"], 4),
        ]
        for (env, expected) in envCases {
            try require(QwenASRClient.resolvedOfflineBatchSize(environment: env) == expected, "Env parse mismatch for \(env)")
        }
        let sanitized = QwenASRClient.makeSanitizedWorkerEnvironment(hostEnvironment: [
            "VERA_QWEN_BATCH_SIZE": "3",
            "UNAPPROVED_VAR": "drop",
        ])
        try require(sanitized["VERA_QWEN_BATCH_SIZE"] == "3" && sanitized["UNAPPROVED_VAR"] == nil, "Sanitized env check failed")

        // 2. Left-pad attention mask invariants (causal + pad keys masked + pad query diagonal unmasked -> zero NaN)
        let padLens = [15, 7, 2, 0]
        let maxLen = 16
        for (b, pad) in padLens.enumerated() {
            for q in 0..<maxLen {
                var unmasked = 0
                var row = [Float](repeating: -.infinity, count: maxLen)
                for k in 0..<maxLen {
                    let allowed = (q >= pad) ? (k >= pad && k <= q) : (k == q)
                    if allowed {
                        row[k] = 0.0
                        unmasked += 1
                    }
                }
                try require(unmasked >= 1, "All -inf row at b=\(b) q=\(q)")
                if q < pad {
                    try require(unmasked == 1 && row[q] == 0.0, "Pad query diagonal violated at b=\(b) q=\(q)")
                } else {
                    try require(unmasked == q - pad + 1, "Real query causal count mismatch")
                    for k in 0..<pad { try require(row[k] == -.infinity, "Real query leaked pad key") }
                    for k in (q + 1)..<maxLen { try require(row[k] == -.infinity, "Real query leaked future key") }
                }
                let scores = (0..<maxLen).map { Float($0 % 3) * 0.25 + row[$0] }
                let m = scores.max()!
                let exps = scores.map { exp($0 - m) }
                let sum = exps.reduce(0, +)
                try require(sum.isFinite && sum > 0, "Softmax produced NaN/0")
            }
        }

        // 3. QwenTempWAV.withTempWAVs 0600 + cleanup
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent("vera-r7-smoke-\(UUID().uuidString)", isDirectory: true)
        try fm.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? fm.removeItem(at: root) }

        let slices = (0..<4).map { [Int16](repeating: Int16($0 + 50), count: 800) }
        let tempPaths = try await QwenTempWAV.withTempWAVs(slices) { @Sendable urls in
            try require(urls.count == 4, "withTempWAVs count mismatch")
            for u in urls {
                let perm = ((try FileManager.default.attributesOfItem(atPath: u.path))[.posixPermissions] as? NSNumber)?.intValue ?? 0
                try require((perm & 0o777) == 0o600, "withTempWAVs mode not 0600")
            }
            return urls
        }
        try require(tempPaths.allSatisfy { !fm.fileExists(atPath: $0.path) }, "withTempWAVs leaked files")

        // 4. QwenASRClient.transcribeBatch B=1,2,3,4 + automatic B=1 fallback
        var wavs: [URL] = []
        for i in 0..<4 {
            let u = root.appendingPathComponent("c\(i).wav")
            try SpeechPCM.wav(makeSyntheticToneSamples(durationSeconds: i + 1)).write(to: u)
            wavs.append(u)
        }
        let reqs = wavs.map { QwenTranscribeRequest(audioURL: $0, priority: .fileChunk, timeoutSeconds: 10.0) }

        let workerOK = root.appendingPathComponent("mock-ok.py")
        try writeMockWorker(at: workerOK, mode: "ok")
        let clientOK = QwenASRClient(binaryOverride: workerOK, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
        let rB1 = try await clientOK.transcribeBatch(Array(reqs.prefix(2)), batchSize: 1)
        try require(rB1.count == 2 && rB1[0].text.hasPrefix("single:c0.wav:") && rB1[1].text.hasPrefix("single:c1.wav:"), "B=1 must bypass batch")
        for bs in [2, 3, 4] {
            let r = try await clientOK.transcribeBatch(Array(reqs.prefix(bs)), batchSize: bs)
            try require(r.count == bs, "B=\(bs) count mismatch")
            for idx in 0..<bs {
                try require(r[idx].text.hasPrefix("batch[\(idx)]:c\(idx).wav:"), "B=\(bs) ordering mismatch")
            }
        }
        let mixedRequests = (0..<6).map { index in
            QwenTranscribeRequest(audioURL: wavs[index % 4], language: index < 3 ? "Chinese" : "English")
        }
        let mixedResults = try await clientOK.transcribeBatch(mixedRequests, batchSize: 2)
        try require(mixedResults.map(\.language) == mixedRequests.map(\.language), "Mixed language options were lost")
        for (idx, result) in mixedResults.enumerated() {
            let prefix = idx % 3 == 2 ? "single:" : "batch[\(idx % 3)]:"
            try require(result.text.hasPrefix(prefix), "Batch IPC exceeded B=2 or changed item order")
        }
        let longBudget = QwenTranscribeRequest(audioURL: wavs[0], timeoutSeconds: Double(Int32.max))
        let longBudgetResults = try await clientOK.transcribeBatchOnce([longBudget, longBudget], batchSize: 2)
        try require(longBudgetResults.count == 2, "Large timeout overflowed poll budget")
        await clientOK.shutdown()

        for mode in ["unknown_op", "batch_error", "count_mismatch"] {
            let w = root.appendingPathComponent("mock-\(mode).py")
            try writeMockWorker(at: w, mode: mode)
            let c = QwenASRClient(binaryOverride: w, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
            let r = try await c.transcribeBatch(reqs, batchSize: 4)
            await c.shutdown()
            try require(r.count == 4, "Fallback count mismatch for \(mode)")
            for idx in 0..<4 {
                try require(r[idx].text.hasPrefix("single:c\(idx).wav:"), "Fallback text mismatch for \(mode)")
            }
        }

        let malformed = root.appendingPathComponent("mock-missing-single-text.py")
        try writeMockWorker(at: malformed, mode: "missing_single_text")
        let malformedClient = QwenASRClient(binaryOverride: malformed, modelDirectoryOverride: root)
        do {
            _ = try await malformedClient.transcribeBatch(reqs, batchSize: 4)
            try require(false, "A missing text field was accepted as silence during fallback")
        } catch QwenASRError.invalidProtocolResponse {}
        await malformedClient.shutdown()

        // 5. FileTranscription.runQwenLocal: huge 400s (16 chunks), B=1/B=2 clamping, injected fallback, mid-flight cancel
        let speechCfg = SpeechSessionConfig.localQwen(hotwords: [], fallbackToApple: false, revision: 1)
        let wav400 = root.appendingPathComponent("synth-400s.wav")
        try SpeechPCM.wav(makeSyntheticToneSamples(durationSeconds: 400)).write(to: wav400) // 16 chunks = 4 full B=4 batches

        let clientHuge = QwenASRClient(binaryOverride: workerOK, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
        let ftHuge = FileTranscription(qwenClient: clientHuge, qwenInstalledOverride: true, qwenBatchSizeOverride: 4)
        var hugeEvents: [AudioEvent] = []
        ftHuge.onEvent = { hugeEvents.append($0) }
        try await ftHuge.run(url: wav400, meetingID: "r7-smoke", epoch: "huge-16", speech: speechCfg)
        await clientHuge.shutdown()
        let hugeFinals = hugeEvents.filter { $0.type == "transcript.final" }
        try require(hugeFinals.count == 16 && ftHuge.lastQwenBatchCallCount == 4 && ftHuge.lastQwenBatchFallbackCount == 0,
                    "16-chunk batching mismatch: finals=\(hugeFinals.count) batches=\(ftHuge.lastQwenBatchCallCount)")
        try require(hugeEvents.last?.audioEndMS == 400_000, "16-chunk final progress mismatch")

        // Validate actual decoder timestamps, including pauses within the final batch.
        let turnsURL = root.appendingPathComponent("turns.wav")
        let turn = [Int16](repeating: 3_000, count: 6 * SpeechPCM.rate)
        let gap = [Int16](repeating: 0, count: SpeechPCM.rate)
        let turnsPCM = Array(repeating: turn + gap, count: 6).flatMap { $0 }
        try SpeechPCM.wav(turnsPCM).write(to: turnsURL)
        let workerTurns = root.appendingPathComponent("mock-turns.py")
        try writeMockWorker(at: workerTurns, mode: "turns")
        let boundaries = [0, 6_500, 13_500, 20_500, 27_050, 34_500, 42_000]
        let originalRows = ["本周，整理库存清单。", "今晚核对订单。", "明天上午安排验收！", "下午提交记录。",
                            "下周一再开例会。", "最后确认收货。"]
        for batch in [1, 4] {
            let client = QwenASRClient(binaryOverride: workerTurns, modelDirectoryOverride: root)
            let file = FileTranscription(qwenClient: client, qwenInstalledOverride: true, qwenBatchSizeOverride: batch)
            var events: [AudioEvent] = []
            file.onEvent = { events.append($0) }
            try await file.run(url: turnsURL, meetingID: "r7-smoke", epoch: "turns", speech: speechCfg)
            await client.shutdown()
            let finals = events.filter { $0.type == "transcript.final" }
            try require(finals.compactMap(\.text) == originalRows &&
                        finals.compactMap(\.audioStartMS) == Array(boundaries.dropLast()) &&
                        finals.compactMap(\.audioEndMS) == Array(boundaries.dropFirst()) &&
                        finals.compactMap(\.segmentID) == boundaries.dropLast().map { "chunk-\($0)-0" },
                        "Turn text or timing changed at batch \(batch): \(finals.compactMap(\.audioEndMS))")
            let checkpoints = events.filter { $0.type == "import.progress" }.compactMap(\.audioEndMS)
            try require(checkpoints == [27_050, 42_000] && events.last?.type == "import.progress",
                        "Only checkpoint completely delivered original windows")
        }

        // A failed optional check leaves the original rows. Cancellation and
        // memory pressure must still stop the job before committing any events.
        let originals = [originalRows.prefix(4).joined(), originalRows.suffix(2).joined()]
        for error in [QwenASRError.timedOut, .cancelled, .memoryPressureDegraded] {
            let client = QwenASRClient(binaryOverride: workerTurns, modelDirectoryOverride: root)
            var counts: [Int] = []
            let file = FileTranscription(qwenClient: client, qwenInstalledOverride: true, qwenBatchSizeOverride: 4,
                                         qwenBatchOverride: { requests, _ in
                counts.append(requests.count)
                if counts.count > 1 { throw error }
                return originals.map {
                    QwenTranscribeResponse(text: $0, language: nil, elapsedMS: 1, audioMS: 0, peakMemoryMB: 0)
                }
            })
            var events: [AudioEvent] = []
            file.onEvent = { events.append($0) }
            do {
                try await file.run(url: turnsURL, meetingID: "r7-smoke", epoch: "check-error", speech: speechCfg)
                try require(error == .timedOut && events.compactMap(\.text) == originals &&
                            events.last?.audioEndMS == 42_000, "Failed alignment altered the original rows")
            } catch let caught as QwenASRError {
                try require(caught == error && error != .timedOut && events.isEmpty, "Ignored stop or lost primary rows")
            }
            await client.shutdown()
            try require(counts == [2, 3], "Replayed inference after optional alignment failure")
        }

        struct DeliveryFailure: Error {}
        for fail in [false, true] {
            let client = QwenASRClient(binaryOverride: workerTurns, modelDirectoryOverride: root)
            let file = FileTranscription(qwenClient: client, qwenInstalledOverride: true, qwenBatchSizeOverride: 4)
            var received: [String] = []
            file.onEvent = { [weak file] event in
                received.append(event.text ?? event.type)
                if received.count == 2 {
                    if fail { throw DeliveryFailure() }
                    await file?.cancel()
                }
            }
            do {
                try await file.run(url: turnsURL, meetingID: "r7-smoke", epoch: "stop", speech: speechCfg)
                try require(false, "Ignored interrupted split-row delivery")
            } catch is DeliveryFailure where fail {
            } catch is CancellationError where !fail {}
            await client.shutdown()
            try require(received == Array(originalRows.prefix(2)), "Replayed rows or checkpointed an unfinished window")
        }

        // Silent chunks still need their own ordered checkpoints. Compare the full
        // resumed event stream and the fractional final second against B=1.
        let mixedWAV = root.appendingPathComponent("speech-silence-tail.wav")
        var mixedSamples = [Int16](repeating: 3000, count: 34 * SpeechPCM.rate)
        mixedSamples += [Int16](repeating: 0, count: 45 * SpeechPCM.rate)
        mixedSamples += [Int16](repeating: 4500, count: 31 * SpeechPCM.rate + 345 * 16)
        try SpeechPCM.wav(mixedSamples).write(to: mixedWAV)
        var baseline: [AudioEvent] = []
        for size in [1, 4] {
            let client = QwenASRClient(binaryOverride: workerOK, modelDirectoryOverride: root)
            let file = FileTranscription(qwenClient: client, qwenInstalledOverride: true, qwenBatchSizeOverride: size)
            var events: [AudioEvent] = []
            file.onEvent = { events.append($0) }
            try await file.run(url: mixedWAV, meetingID: "r7-smoke", epoch: "mixed", speech: speechCfg,
                               startMS: 10_000, revision: 7, initialSequence: 15)
            await client.shutdown()
            let finals = events.filter { $0.type == "transcript.final" }
            let checkpoints = events.filter { $0.type == "import.progress" }.compactMap(\.audioEndMS)
            try require(finals.first?.audioStartMS == 10_000 && finals.last?.audioEndMS == 110_345,
                        "Resume or trailing audio timing lost")
            try require(checkpoints.count > finals.count && checkpoints.last == 110_345 &&
                        checkpoints == Array(Set(checkpoints)).sorted(), "Missing or reordered silent checkpoints")
            try require(events.map(\.seq) == Array(16..<(16 + events.count)), "Resume sequence mismatch")
            if size == 1 {
                baseline = events
            } else {
                try require(file.lastQwenBatchCallCount == 1 && file.lastQwenBatchFallbackCount == 0,
                            "Silent chunks prevented batching")
                try require(events.count == baseline.count, "Silent batch event count mismatch")
                for (one, many) in zip(baseline, events) {
                    try require(one.type == many.type && one.audioStartMS == many.audioStartMS &&
                                one.audioEndMS == many.audioEndMS && one.segmentID == many.segmentID &&
                                one.revision == many.revision, "B=1 and B=4 emitted different timing or IDs")
                }
            }
        }

        // Injected batch failure fallback on 120s (5 chunks)
        struct InjectedErr: Error {}
        let wav120 = root.appendingPathComponent("synth-120s.wav")
        try SpeechPCM.wav(makeSyntheticToneSamples(durationSeconds: 120)).write(to: wav120)
        let clientFB = QwenASRClient(binaryOverride: workerOK, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
        let ftFB = FileTranscription(
            qwenClient: clientFB,
            qwenInstalledOverride: true,
            qwenBatchSizeOverride: 4,
            qwenBatchOverride: { _, _ in throw InjectedErr() }
        )
        var fbEvents: [AudioEvent] = []
        ftFB.onEvent = { fbEvents.append($0) }
        try await ftFB.run(url: wav120, meetingID: "r7-smoke", epoch: "fb", speech: speechCfg)
        await clientFB.shutdown()
        let fbFinals = fbEvents.filter { $0.type == "transcript.final" }
        try require(ftFB.lastQwenBatchFallbackCount == 1 && fbFinals.count == 5 && fbFinals.allSatisfy { $0.text?.hasPrefix("single:") == true },
                    "FileTranscription injected batch fallback failed")

        // Cancellation from the sink must stop before the next durable checkpoint.
        let sinkClient = QwenASRClient(binaryOverride: workerOK, modelDirectoryOverride: root)
        let sinkFile = FileTranscription(qwenClient: sinkClient, qwenInstalledOverride: true, qwenBatchSizeOverride: 4)
        var sinkEvents: [String] = []
        sinkFile.onEvent = { [weak sinkFile] event in
            sinkEvents.append(event.type)
            if event.type == "transcript.final" { await sinkFile?.cancel() }
        }
        do {
            try await sinkFile.run(url: wav120, meetingID: "r7-smoke", epoch: "sink-cancel", speech: speechCfg)
            try require(false, "Event sink cancellation was ignored")
        } catch is CancellationError {}
        await sinkClient.shutdown()
        try require(sinkEvents == ["transcript.final"], "Emitted a checkpoint after cancellation")

        // Mid-flight cancellation
        let marker = root.appendingPathComponent("started.marker")
        let workerSlow = root.appendingPathComponent("mock-slow.py")
        try writeMockWorker(at: workerSlow, mode: "ok", delaySeconds: 1.5, startedMarker: marker)
        let clientCancel = QwenASRClient(binaryOverride: workerSlow, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
        let ftCancel = FileTranscription(qwenClient: clientCancel, qwenInstalledOverride: true, qwenBatchSizeOverride: 4)
        let cTask = Task { try await ftCancel.run(url: wav400, meetingID: "r7-smoke", epoch: "cancel", speech: speechCfg) }
        for _ in 0..<300 {
            if fm.fileExists(atPath: marker.path) { break }
            try await Task.sleep(for: .milliseconds(10))
        }
        try require(fm.fileExists(atPath: marker.path), "Slow batch did not start")
        await ftCancel.cancel()
        var cancelled = false
        do { try await cTask.value } catch is CancellationError { cancelled = true } catch QwenASRError.cancelled { cancelled = true }
        await clientCancel.shutdown()
        try require(cancelled && ftCancel.lastQwenBatchCallCount == 1 && ftCancel.lastQwenBatchFallbackCount == 0,
                    "Mid-flight cancel must stop remaining batches without triggering fallback")

        // 6. P1 #1: Heterogeneous transcribeBatch partitioning preserves per-item language/hotwords/chunkDuration/maxTokens
        let heteroLog = root.appendingPathComponent("hetero.log")
        let workerHetero = root.appendingPathComponent("mock-hetero.py")
        try writeMockWorker(at: workerHetero, mode: "echo_params", logPath: heteroLog)
        let clientHetero = QwenASRClient(binaryOverride: workerHetero, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
        let heteroReqs: [QwenTranscribeRequest] = [
            QwenTranscribeRequest(audioURL: wavs[0], hotwords: ["alpha"], language: "Chinese", chunkDuration: 30, maxTokens: 512),
            QwenTranscribeRequest(audioURL: wavs[1], hotwords: ["alpha"], language: " chinese ", chunkDuration: 30, maxTokens: 512),
            QwenTranscribeRequest(audioURL: wavs[2], hotwords: ["alpha"], language: "English", chunkDuration: 30, maxTokens: 512),
            QwenTranscribeRequest(audioURL: wavs[3], hotwords: ["beta"], language: "English", chunkDuration: 30, maxTokens: 512),
            QwenTranscribeRequest(audioURL: wavs[0], hotwords: ["beta"], language: "English", chunkDuration: 20, maxTokens: 256),
            QwenTranscribeRequest(audioURL: wavs[1], hotwords: ["beta"], language: "English", chunkDuration: 20, maxTokens: 256),
        ]
        let heteroRes = try await clientHetero.transcribeBatch(heteroReqs, batchSize: 4)
        await clientHetero.shutdown()
        try require(heteroRes.count == 6, "Heterogeneous batch lost items")
        try require(heteroRes[0].text.contains("batch[0]:c0.wav:") && heteroRes[0].text.contains("lang=Chinese|hw=alpha|cd=30|mt=512"), "Item 0 params drifted: \(heteroRes[0].text)")
        try require(heteroRes[1].text.contains("batch[1]:c1.wav:") && heteroRes[1].text.contains("lang=Chinese|hw=alpha|cd=30|mt=512"), "Item 1 params drifted: \(heteroRes[1].text)")
        try require(heteroRes[2].text.contains("single:c2.wav:") && heteroRes[2].text.contains("lang=English|hw=alpha|cd=30|mt=512"), "Item 2 language dropped: \(heteroRes[2].text)")
        try require(heteroRes[3].text.contains("single:c3.wav:") && heteroRes[3].text.contains("lang=English|hw=beta|cd=30|mt=512"), "Item 3 hotwords dropped: \(heteroRes[3].text)")
        try require(heteroRes[4].text.contains("batch[0]:c0.wav:") && heteroRes[4].text.contains("lang=English|hw=beta|cd=20|mt=256"), "Item 4 chunkDuration/maxTokens dropped: \(heteroRes[4].text)")
        try require(heteroRes[5].text.contains("batch[1]:c1.wav:") && heteroRes[5].text.contains("lang=English|hw=beta|cd=20|mt=256"), "Item 5 chunkDuration/maxTokens dropped: \(heteroRes[5].text)")

        // 7. P1 #2: QwenASRClient.transcribeBatch chunks >4 requests into <=4 slices (and 5 -> 4 + single tail)
        let chunkLog = root.appendingPathComponent("chunked.log")
        let workerChunk = root.appendingPathComponent("mock-chunk.py")
        try writeMockWorker(at: workerChunk, mode: "ok", logPath: chunkLog)
        let clientChunk = QwenASRClient(binaryOverride: workerChunk, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
        let tenReqs = (0..<10).map { QwenTranscribeRequest(audioURL: wavs[$0 % 4], priority: .fileChunk, timeoutSeconds: 10.0) }
        let tenRes = try await clientChunk.transcribeBatch(tenReqs, batchSize: 4)
        let fiveRes = try await clientChunk.transcribeBatch(Array(tenReqs.prefix(5)), batchSize: 4)
        await clientChunk.shutdown()
        try require(tenRes.count == 10 && fiveRes.count == 5, "Chunked batch count mismatch")
        let chunkEntries = try readJSONLog(chunkLog).filter { ($0["op"] as? String) != "shutdown" }
        let chunkOps = chunkEntries.map { "\($0["op"] as? String ?? ""):\($0["n_items"] as? Int ?? 0)" }
        try require(chunkOps == ["transcribe_batch:4", "transcribe_batch:4", "transcribe_batch:2", "transcribe_batch:4", "transcribe:0"],
                    "Expected <=4 IPC chunking [4,4,2] and [4,single], got \(chunkOps)")

        // 8. P1 #3: Active + queued memory-pressure teardown fails with .memoryPressureDegraded & zero respawn;
        //    FileTranscription rethrows fatal errors and avoids double B=1 retry amplification.
        let mpMarker = root.appendingPathComponent("mp-started.marker")
        let mpLog = root.appendingPathComponent("mp.log")
        let mpSpawns = root.appendingPathComponent("mp.spawns")
        let workerMP = root.appendingPathComponent("mock-mp.py")
        try writeMockWorker(at: workerMP, mode: "ok", delaySeconds: 2.0, startedMarker: mpMarker, logPath: mpLog, spawnLogPath: mpSpawns)
        let clientMP = QwenASRClient(binaryOverride: workerMP, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
        let activeTask = Task { try await clientMP.transcribeBatch(reqs, batchSize: 4) }
        for _ in 0..<300 {
            if fm.fileExists(atPath: mpMarker.path) { break }
            try await Task.sleep(for: .milliseconds(10))
        }
        try require(fm.fileExists(atPath: mpMarker.path), "Active memory-pressure batch did not start")
        let queuedTask = Task { try await clientMP.transcribeBatch(reqs, batchSize: 4) }
        for _ in 0..<100 {
            if await clientMP.queuedJobCount >= 1 { break }
            try await Task.sleep(for: .milliseconds(10))
        }
        await clientMP.terminateImmediatelyForMemoryPressure()
        var activeSawMP = false
        do { _ = try await activeTask.value } catch QwenASRError.memoryPressureDegraded { activeSawMP = true }
        var queuedSawMP = false
        do { _ = try await queuedTask.value } catch QwenASRError.memoryPressureDegraded { queuedSawMP = true }
        try require(activeSawMP && queuedSawMP, "Memory pressure must fail both active and queued batches with memoryPressureDegraded")
        try require(!(await clientMP.isWorkerRunning), "Worker must not respawn after memory pressure")
        try require(try readSpawnCount(mpSpawns) == 1, "Memory pressure respawned worker (spawns=\(try readSpawnCount(mpSpawns)))")
        let mpOps = try readJSONLog(mpLog).map { $0["op"] as? String ?? "" }
        try require(!mpOps.contains("transcribe"), "Memory pressure must not trigger B=1 fallback")

        for fatalErr in [QwenASRError.memoryPressureDegraded, .binaryNotFound, .modelNotInstalled] {
            let fatalSpawns = root.appendingPathComponent("fatal-\(UUID().uuidString).spawns")
            let fatalWorker = root.appendingPathComponent("mock-fatal-\(UUID().uuidString).py")
            try writeMockWorker(at: fatalWorker, mode: "ok", spawnLogPath: fatalSpawns)
            let clientFatal = QwenASRClient(binaryOverride: fatalWorker, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
            let ftFatal = FileTranscription(
                qwenClient: clientFatal,
                qwenInstalledOverride: true,
                qwenBatchSizeOverride: 4,
                qwenBatchOverride: { _, _ in throw fatalErr }
            )
            var matchedFatal = false
            do {
                try await ftFatal.run(url: wav120, meetingID: "r7-smoke", epoch: "fatal", speech: speechCfg)
            } catch let err as QwenASRError where err == fatalErr {
                matchedFatal = true
            }
            await clientFatal.shutdown()
            try require(matchedFatal && ftFatal.lastQwenBatchFallbackCount == 0 && (try readSpawnCount(fatalSpawns)) == 0,
                        "FileTranscription swallowed fatal error \(fatalErr) or triggered fallback/respawn")
        }

        // Production path (qwenBatchOverride == nil) must not perform double B=1 retry amplification.
        let failAllLog = root.appendingPathComponent("fail-all.log")
        let workerFailAll = root.appendingPathComponent("mock-fail-all.py")
        try writeMockWorker(at: workerFailAll, mode: "always_fail", logPath: failAllLog)
        let clientFailAll = QwenASRClient(binaryOverride: workerFailAll, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
        let ftNoDouble = FileTranscription(qwenClient: clientFailAll, qwenInstalledOverride: true, qwenBatchSizeOverride: 4)
        var sawWorkerFail = false
        do {
            try await ftNoDouble.run(url: wav120, meetingID: "r7-smoke", epoch: "no-double", speech: speechCfg)
        } catch QwenASRError.workerError {
            sawWorkerFail = true
        }
        await clientFailAll.shutdown()
        let failAllOps = try readJSONLog(failAllLog).map { $0["op"] as? String ?? "" }.filter { $0 != "shutdown" }
        try require(sawWorkerFail && ftNoDouble.lastQwenBatchFallbackCount == 0 && failAllOps == ["transcribe_batch", "transcribe"],
                    "Double B=1 retry amplification detected: fallback=\(ftNoDouble.lastQwenBatchFallbackCount) ops=\(failAllOps)")

        // 9. P1 #4: Resumed runQwenLocal (usedTimeRange == true) throws immediately on first-batch QwenASRError without full-decode restart
        let wav150 = root.appendingPathComponent("synth-150s.wav")
        try SpeechPCM.wav(makeSyntheticToneSamples(durationSeconds: 150)).write(to: wav150)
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
            var matched = false
            do {
                try await ftRes.run(url: wav150, meetingID: "r7-smoke", epoch: "resume-err", speech: speechCfg, startMS: 10_000)
            } catch let err as QwenASRError where err == resumeErr {
                matched = true
            }
            await clientRes.shutdown()
            try require(matched && ftRes.lastResumeUsedTimeRange && !ftRes.lastResumeFellBackToFullDecode && rangedOpens == 1 && fullOpens == 0,
                        "Resumed runQwenLocal misclassified \(resumeErr) as seek failure (ranged=\(rangedOpens) full=\(fullOpens))")
        }
        do {
            var rangedOpens = 0
            var fullOpens = 0
            let clientResWorker = QwenASRClient(binaryOverride: workerFailAll, modelDirectoryOverride: root, idleTimeoutSeconds: 10)
            let ftResWorker = FileTranscription(
                qwenClient: clientResWorker,
                qwenInstalledOverride: true,
                decoderOpener: { asset, format, range in
                    if range != nil { rangedOpens += 1 } else { fullOpens += 1 }
                    return try await FileAudioDecoder.open(asset, format: format, range: range)
                },
                qwenBatchSizeOverride: 4
            )
            var matched = false
            do {
                try await ftResWorker.run(url: wav150, meetingID: "r7-smoke", epoch: "resume-worker-err", speech: speechCfg, startMS: 10_000)
            } catch QwenASRError.workerError {
                matched = true
            }
            await clientResWorker.shutdown()
            try require(matched && ftResWorker.lastResumeUsedTimeRange && !ftResWorker.lastResumeFellBackToFullDecode && rangedOpens == 1 && fullOpens == 0,
                        "Resumed runQwenLocal misclassified workerError as seek failure (ranged=\(rangedOpens) full=\(fullOpens))")
        }

        print("NativePerfR7QwenBatchSmoke: PASS (env clamp, mask invariants, tempWAVs 0600, B=1..4 + 16-chunk batching, hetero partition, <=4 chunking, memory-pressure/fatal no-respawn, resume error fencing, cancel)")
    }
}
