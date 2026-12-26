import Darwin
import Foundation
import MLX

struct WorkerBatchItemRequest: Decodable {
    let audioPath: String
    let startMS: Int?
    let endMS: Int?

    enum CodingKeys: String, CodingKey {
        case audioPath = "audio_path"
        case startMS = "start_ms"
        case endMS = "end_ms"
    }
}

struct WorkerRequest: Decodable {
    let id: String?
    let op: String
    let modelDir: String?
    let audioPath: String?
    let startMS: Int?
    let endMS: Int?
    let items: [WorkerBatchItemRequest]?
    let batchSize: Int?
    let hotwords: [String]?
    let language: String?
    let chunkDuration: Float?
    let maxTokens: Int?

    enum CodingKeys: String, CodingKey {
        case id
        case op
        case modelDir = "model_dir"
        case audioPath = "audio_path"
        case startMS = "start_ms"
        case endMS = "end_ms"
        case items
        case batchSize = "batch_size"
        case hotwords
        case language
        case chunkDuration = "chunk_duration"
        case maxTokens = "max_tokens"
    }
}

struct WorkerBatchItemResponse: Encodable {
    let text: String
    let language: String?
    let audioMS: Int

    enum CodingKeys: String, CodingKey {
        case text
        case language
        case audioMS = "audio_ms"
    }
}

struct WorkerResponse: Encodable {
    let id: String?
    let ok: Bool
    var text: String? = nil
    var language: String? = nil
    var results: [WorkerBatchItemResponse]? = nil
    var status: String? = nil
    var loaded: Bool? = nil
    var elapsedMS: Int? = nil
    var audioMS: Int? = nil
    var peakMemoryMB: Int? = nil
    var errorCode: String? = nil
    var error: String? = nil

    enum CodingKeys: String, CodingKey {
        case id, ok, text, language, results, status, loaded, error
        case elapsedMS = "elapsed_ms"
        case audioMS = "audio_ms"
        case peakMemoryMB = "peak_memory_mb"
        case errorCode = "error_code"
    }
}

final class QwenASRWorker {
    private var loadedModel: Qwen3ASRModel?
    private var loadedModelPath: String?
    /// Minimum RMS + peak gate to avoid LLM hallucination on pure digital silence.
    private static let silenceRMSFloor: Float = 0.00035
    private static let silencePeakFloor: Float = 0.0025
    /// Hard cap on IPC batch item count so oversized requests cannot load unbounded audio into RAM.
    private static let maxBatchItems = Qwen3ASRModel.maxOfflineBatchSize

    func handle(_ request: WorkerRequest) async -> (response: WorkerResponse, shouldExit: Bool) {
        let started = ContinuousClock.now
        switch request.op {
        case "ping":
            return (
                WorkerResponse(
                    id: request.id,
                    ok: true,
                    status: "ready",
                    loaded: loadedModel != nil,
                    peakMemoryMB: Self.peakMemoryMB()
                ),
                false
            )

        case "warmup":
            guard let rawDir = request.modelDir, !rawDir.isEmpty else {
                return (Self.fail(id: request.id, code: "missing_model_dir", message: "model_dir is required."), false)
            }
            do {
                let model = try ensureLoaded(modelDir: rawDir)
                // Run a 0.5s synthetic tone to pre-compile Metal JIT kernels once.
                var warmupSamples = [Float](repeating: 0, count: 8_000)
                for i in 0..<warmupSamples.count {
                    warmupSamples[i] = 0.02 * sin(Float(i) * 2.0 * Float.pi * 440.0 / 16_000.0)
                }
                _ = model.transcribe(samples: warmupSamples, hotwords: [], language: nil, maxTokensPerChunk: 8)
                Memory.clearCache()
                return (
                    WorkerResponse(
                        id: request.id,
                        ok: true,
                        status: "warmed",
                        loaded: true,
                        elapsedMS: Self.elapsedMS(since: started),
                        peakMemoryMB: Self.peakMemoryMB()
                    ),
                    false
                )
            } catch {
                return (Self.fail(id: request.id, code: "warmup_failed", message: error.localizedDescription), false)
            }

        case "transcribe":
            guard let rawDir = request.modelDir ?? loadedModelPath, !rawDir.isEmpty else {
                return (Self.fail(id: request.id, code: "missing_model_dir", message: "model_dir is required."), false)
            }
            guard let audioPath = request.audioPath, !audioPath.isEmpty else {
                return (Self.fail(id: request.id, code: "missing_audio_path", message: "audio_path is required."), false)
            }
            do {
                let model = try ensureLoaded(modelDir: rawDir)
                let slice = try await AudioLoader.loadMono16k(
                    url: URL(fileURLWithPath: audioPath),
                    startMS: request.startMS,
                    endMS: request.endMS
                )
                if slice.samples.isEmpty || (slice.rms < Self.silenceRMSFloor && slice.peak < Self.silencePeakFloor) {
                    return (
                        WorkerResponse(
                            id: request.id,
                            ok: true,
                            text: "",
                            language: request.language ?? "Chinese",
                            elapsedMS: Self.elapsedMS(since: started),
                            audioMS: slice.durationMS,
                            peakMemoryMB: Self.peakMemoryMB()
                        ),
                        false
                    )
                }
                let chunkSec = max(10.0, min(request.chunkDuration ?? 30.0, 35.0))
                let maxTokens = max(32, min(request.maxTokens ?? 1024, 4096))
                let hotwords = Array((request.hotwords ?? []).prefix(40))
                let language: String? = {
                    guard let lang = request.language?.trimmingCharacters(in: .whitespacesAndNewlines),
                          !lang.isEmpty, lang.lowercased() != "auto" else {
                        return nil
                    }
                    return lang
                }()
                let output = model.transcribe(
                    samples: slice.samples,
                    hotwords: hotwords,
                    language: language,
                    chunkDuration: chunkSec,
                    maxTokensPerChunk: maxTokens
                )
                // Keep the bounded (<=256 MB) Metal buffer pool warm across short live
                // utterances; flush only after long offline file chunks (>20s).
                if slice.durationMS > 20_000 {
                    Memory.clearCache()
                }
                return (
                    WorkerResponse(
                        id: request.id,
                        ok: true,
                        text: output.text,
                        language: output.language,
                        elapsedMS: Self.elapsedMS(since: started),
                        audioMS: slice.durationMS,
                        peakMemoryMB: Self.peakMemoryMB()
                    ),
                    false
                )
            } catch {
                Memory.clearCache()
                return (Self.fail(id: request.id, code: "transcribe_failed", message: error.localizedDescription), false)
            }

        case "transcribe_batch":
            guard let rawDir = request.modelDir ?? loadedModelPath, !rawDir.isEmpty else {
                return (Self.fail(id: request.id, code: "missing_model_dir", message: "model_dir is required."), false)
            }
            guard let items = request.items, !items.isEmpty else {
                return (Self.fail(id: request.id, code: "missing_items", message: "items is required."), false)
            }
            guard items.count <= Self.maxBatchItems else {
                return (Self.fail(
                    id: request.id,
                    code: "batch_too_large",
                    message: "Batch item count \(items.count) exceeds maximum allowed \(Self.maxBatchItems)."
                ), false)
            }
            do {
                let model = try ensureLoaded(modelDir: rawDir)
                let chunkSec = max(10.0, min(request.chunkDuration ?? 33.0, 35.0))
                let maxTokens = max(32, min(request.maxTokens ?? 1024, 4096))
                let hotwords = Array((request.hotwords ?? []).prefix(40))
                let language: String? = {
                    guard let lang = request.language?.trimmingCharacters(in: .whitespacesAndNewlines),
                          !lang.isEmpty, lang.lowercased() != "auto" else {
                        return nil
                    }
                    return lang
                }()
                let envBatch = Qwen3ASRModel.resolveOfflineBatchSize()
                let effectiveBatch = max(1, min(request.batchSize ?? envBatch, Qwen3ASRModel.maxOfflineBatchSize))

                var outputs = Array<WorkerBatchItemResponse?>(repeating: nil, count: items.count)
                var batchableIndices: [Int] = []
                var batchableSamples: [[Float]] = []
                var batchableDurations: [Int] = []
                var singleFallbackItems: [(index: Int, samples: [Float], durationMS: Int)] = []
                var totalAudioMS = 0

                for (idx, item) in items.enumerated() {
                    guard !item.audioPath.isEmpty else {
                        return (Self.fail(id: request.id, code: "missing_audio_path", message: "audio_path is required for batch item \(idx)."), false)
                    }
                    let slice = try await AudioLoader.loadMono16k(
                        url: URL(fileURLWithPath: item.audioPath),
                        startMS: item.startMS,
                        endMS: item.endMS
                    )
                    totalAudioMS += slice.durationMS
                    if slice.samples.isEmpty || (slice.rms < Self.silenceRMSFloor && slice.peak < Self.silencePeakFloor) {
                        outputs[idx] = WorkerBatchItemResponse(
                            text: "",
                            language: request.language ?? "Chinese",
                            audioMS: slice.durationMS
                        )
                        continue
                    }
                    let durationSec = Float(slice.samples.count) / Float(model.sampleRate)
                    if durationSec > chunkSec {
                        singleFallbackItems.append((idx, slice.samples, slice.durationMS))
                    } else {
                        batchableIndices.append(idx)
                        batchableSamples.append(slice.samples)
                        batchableDurations.append(slice.durationMS)
                    }
                }

                if !batchableSamples.isEmpty {
                    let batchResults = model.transcribeBatch(
                        chunks: batchableSamples,
                        hotwords: hotwords,
                        language: language,
                        maxTokensPerChunk: maxTokens,
                        maxBatchSize: effectiveBatch
                    )
                    guard batchResults.count == batchableIndices.count else {
                        Memory.clearCache()
                        return (Self.fail(id: request.id, code: "batch_count_mismatch", message: "Batch output count mismatch."), false)
                    }
                    for (pos, originalIdx) in batchableIndices.enumerated() {
                        outputs[originalIdx] = WorkerBatchItemResponse(
                            text: batchResults[pos].text,
                            language: batchResults[pos].language,
                            audioMS: batchableDurations[pos]
                        )
                    }
                }

                for item in singleFallbackItems {
                    let out = model.transcribe(
                        samples: item.samples,
                        hotwords: hotwords,
                        language: language,
                        chunkDuration: chunkSec,
                        maxTokensPerChunk: maxTokens
                    )
                    outputs[item.index] = WorkerBatchItemResponse(
                        text: out.text,
                        language: out.language,
                        audioMS: item.durationMS
                    )
                    Memory.clearCache()
                }

                Memory.clearCache()
                let resolved = outputs.compactMap { $0 }
                guard resolved.count == items.count else {
                    return (Self.fail(id: request.id, code: "batch_incomplete", message: "Incomplete batch outputs."), false)
                }
                return (
                    WorkerResponse(
                        id: request.id,
                        ok: true,
                        results: resolved,
                        elapsedMS: Self.elapsedMS(since: started),
                        audioMS: totalAudioMS,
                        peakMemoryMB: Self.peakMemoryMB()
                    ),
                    false
                )
            } catch {
                Memory.clearCache()
                return (Self.fail(id: request.id, code: "transcribe_batch_failed", message: error.localizedDescription), false)
            }

        case "shutdown":
            loadedModel = nil
            loadedModelPath = nil
            Memory.clearCache()
            return (
                WorkerResponse(
                    id: request.id,
                    ok: true,
                    status: "shutdown",
                    loaded: false,
                    elapsedMS: Self.elapsedMS(since: started),
                    peakMemoryMB: Self.peakMemoryMB()
                ),
                true
            )

        default:
            return (Self.fail(id: request.id, code: "unknown_op", message: "Unsupported op: \(request.op)"), false)
        }
    }

    private func ensureLoaded(modelDir: String) throws -> Qwen3ASRModel {
        let standardized = URL(fileURLWithPath: modelDir).standardizedFileURL.path
        if let existing = loadedModel, loadedModelPath == standardized {
            return existing
        }
        loadedModel = nil
        loadedModelPath = nil
        Memory.clearCache()
        // Cap MLX Metal buffer cache to 256 MB so idle buffers return promptly between requests.
        Memory.cacheLimit = 256 * 1024 * 1024
        let model = try Qwen3ASRModel.load(from: URL(fileURLWithPath: standardized))
        loadedModel = model
        loadedModelPath = standardized
        return model
    }

    private static func elapsedMS(since start: ContinuousClock.Instant) -> Int {
        let duration = ContinuousClock.now - start
        let ms = Double(duration.components.seconds) * 1000.0 + Double(duration.components.attoseconds) / 1e15
        return max(0, Int(ms.rounded()))
    }

    private static func peakMemoryMB() -> Int {
        Int((Double(Memory.peakMemory) / (1024.0 * 1024.0)).rounded())
    }

    private static func fail(id: String?, code: String, message: String) -> WorkerResponse {
        WorkerResponse(id: id, ok: false, errorCode: code, error: message)
    }
}

func runWorkerLoop() async {
        // Isolate structured NDJSON output on a dedicated descriptor so stray C/C++ stdout logs go to stderr.
        let ipcFD = dup(STDOUT_FILENO)
        guard ipcFD >= 0 else { Darwin.exit(2) }
        _ = dup2(STDERR_FILENO, STDOUT_FILENO)
        let ipcOut = FileHandle(fileDescriptor: ipcFD, closeOnDealloc: true)
        MetalDefaultLibraryBootstrap.install()

        let decoder = JSONDecoder()
        let encoder = JSONEncoder()
        let worker = QwenASRWorker()

        func writeResponse(_ response: WorkerResponse) {
            guard var data = try? encoder.encode(response) else { return }
            data.append(0x0A)
            try? ipcOut.write(contentsOf: data)
        }

        while let line = readLine(strippingNewline: true) {
            let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
            if trimmed.isEmpty { continue }
            guard let raw = trimmed.data(using: .utf8) else {
                writeResponse(WorkerResponse(id: nil, ok: false, errorCode: "invalid_utf8", error: "Invalid UTF-8 line."))
                continue
            }
            let request: WorkerRequest
            do {
                request = try decoder.decode(WorkerRequest.self, from: raw)
            } catch {
                writeResponse(WorkerResponse(id: nil, ok: false, errorCode: "invalid_json", error: "Malformed JSON request."))
                continue
            }
            let (response, shouldExit) = await worker.handle(request)
            writeResponse(response)
            if shouldExit {
                try? ipcOut.close()
                Darwin.exit(0)
            }
        }
        try? ipcOut.close()
        Darwin.exit(0)
}

await runWorkerLoop()
