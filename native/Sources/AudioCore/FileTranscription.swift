import AVFoundation
import CoreMedia
import Darwin
import Foundation
import Speech

enum QwenTempWAV {
    static func writeExclusive0600(_ data: Data, to fileURL: URL) throws {
        let fd = fileURL.withUnsafeFileSystemRepresentation { pathPtr -> Int32 in
            guard let pathPtr else { return -1 }
            return Darwin.open(pathPtr, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, mode_t(0o600))
        }
        guard fd >= 0 else {
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
        var closed = false
        defer {
            if !closed { _ = Darwin.close(fd) }
        }
        try data.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { return }
            var offset = 0
            while offset < raw.count {
                let written = Darwin.write(fd, base.advanced(by: offset), raw.count - offset)
                if written < 0 {
                    if errno == EINTR { continue }
                    let err = errno
                    closed = true
                    _ = Darwin.close(fd)
                    try? FileManager.default.removeItem(at: fileURL)
                    throw POSIXError(POSIXErrorCode(rawValue: err) ?? .EIO)
                }
                if written == 0 {
                    closed = true
                    _ = Darwin.close(fd)
                    try? FileManager.default.removeItem(at: fileURL)
                    throw POSIXError(.EIO)
                }
                offset += written
            }
        }
        closed = true
        if Darwin.close(fd) != 0 {
            let err = errno
            try? FileManager.default.removeItem(at: fileURL)
            throw POSIXError(POSIXErrorCode(rawValue: err) ?? .EIO)
        }
    }

    static func withTempWAV<T>(_ samples: [Int16], body: (URL) async throws -> T) async throws -> T {
        try await withTempWAVs([samples]) { urls in try await body(urls[0]) }
    }

    static func withTempWAVs<T>(_ sampleChunks: [[Int16]], body: ([URL]) async throws -> T) async throws -> T {
        let fm = FileManager.default
        let dir = fm.temporaryDirectory.appendingPathComponent(
            "zsjh-qwen-slices-\(ProcessInfo.processInfo.processIdentifier)",
            isDirectory: true
        )
        if Darwin.mkdir(dir.path, 0o700) != 0 && errno != EEXIST {
            try fm.createDirectory(at: dir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        }
        _ = Darwin.chmod(dir.path, 0o700)
        var createdURLs: [URL] = []
        createdURLs.reserveCapacity(sampleChunks.count)
        defer {
            for url in createdURLs {
                try? fm.removeItem(at: url)
            }
        }
        for samples in sampleChunks {
            try Task.checkCancellation()
            let fileURL = dir.appendingPathComponent("slice-\(UUID().uuidString).wav", isDirectory: false)
            let wavData = SpeechPCM.wav(samples)
            try writeExclusive0600(wavData, to: fileURL)
            createdURLs.append(fileURL)
        }
        try Task.checkCancellation()
        return try await body(createdURLs)
    }
}

/// Identify pauses inside an existing Qwen window without changing the model's
/// input or the committed transcript. Pauses alone cannot locate written words.
struct QwenTurnPlan {
    private static let stops = "。？！；.!?;"
    let frames: [Range<Int>]
    // Each interior interval verifies both surrounding boundaries. When either
    // parity would work, re-listen to the shorter half of the audio.
    private let checkIndices: [Int]
    var checks: [Range<Int>] { checkIndices.map { frames[$0] } }

    func canSplit(_ text: String) -> Bool {
        // Do not run extra inference when there cannot be enough sentence ends.
        text.unicodeScalars.count <= 4500 && text.filter(Self.stops.contains).count >= frames.count - 1
    }

    init?(samples: [Int16], rate: Int = SpeechPCM.rate) {
        // Each side needs 1.5 s of signal and 3 s of audio. The 3 s floor
        // keeps a six-hour import below the 8,000-row analysis limit.
        guard rate > 0, rate <= samples.count / 6 else { return nil }
        let minimum = 3 * rate
        var ranges: [Range<Int>] = []
        var start = 0
        var signal = 0
        var quiet = 0
        for i in samples.indices {
            if abs(Int(samples[i])) < LocalQuietValleyChunker.silenceThreshold {
                quiet += 1
                continue
            }
            if quiet >= rate && signal > 0 {
                let cut = i - (quiet + 1) / 2
                guard signal >= minimum / 2, cut - start >= minimum else { return nil }
                ranges.append(start..<cut)
                start = cut
                signal = 0
            }
            signal += 1
            quiet = 0
        }
        guard !ranges.isEmpty, signal >= minimum / 2, samples.count - start >= minimum else { return nil }
        ranges.append(start..<samples.count)
        frames = ranges
        let odds = Array(stride(from: 1, to: ranges.count, by: 2))
        let evens = Array(stride(from: 0, to: ranges.count, by: 2))
        let oddLength = odds.reduce(0) { $0 + ranges[$1].count }
        checkIndices = odds.count == evens.count && 2 * oddLength > samples.count ? evens : odds
    }

    // Only an unambiguous, whole phrase can anchor a cut. The second pass
    // never contributes text, even when it sounds more plausible.
    func split(_ text: String, heard: [String]) -> [String]? {
        guard heard.count == checkIndices.count else { return nil }
        func positions(in value: String) -> [String.Index] {
            let visible = value.indices.filter { !value[$0].isWhitespace }
            var kept: [String.Index] = []
            for (n, i) in visible.enumerated() {
                let c = value[i]
                // Never treat times, decimals and thousands as the same sequence
                // of digits without their separators, including spaced full-width forms.
                if !Self.stops.contains(c) && !"，,、：:".contains(c) {
                    kept.append(i)
                } else if ".,:，：".contains(c), n > 0, n + 1 < visible.count,
                          value[visible[n - 1]].isNumber, value[visible[n + 1]].isNumber {
                    kept.append(i)
                }
            }
            return kept
        }
        let offsets = positions(in: text)
        let source = String(offsets.map { text[$0] })
        guard source.count == offsets.count else { return nil }
        var parts: [String] = []
        var lower = text.startIndex
        func append(before n: Int) -> Bool {
            guard n > 0, n < offsets.count else { return false }
            let end = offsets[n]
            let previous = offsets[n - 1]
            let gap = text[text.index(after: previous)..<end]
            guard end > lower, gap != ".", gap.contains(where: Self.stops.contains) else { return false }
            parts.append(String(text[lower..<end]))
            lower = end
            return true
        }

        for (i, phrase) in zip(checkIndices, heard) {
            let anchor = String(positions(in: phrase).map { phrase[$0] })
            guard anchor.filter({ $0.isLetter || $0.isNumber }).count >= 6,
                  let match = source.range(of: anchor, options: .literal),
                  match == source.range(of: anchor, options: [.literal, .backwards]) else { return nil }
            if i == 0 {
                guard match.lowerBound == source.startIndex else { return nil }
            } else {
                guard append(before: source.distance(from: source.startIndex, to: match.lowerBound)) else { return nil }
            }
            if i == frames.count - 1 {
                guard match.upperBound == source.endIndex else { return nil }
            } else {
                guard append(before: source.distance(from: source.startIndex, to: match.upperBound)) else { return nil }
            }
        }
        parts.append(String(text[lower...]))
        guard parts.count == frames.count,
              parts.allSatisfy({ $0.filter { $0.isLetter || $0.isNumber }.count >= 3 }) else { return nil }
        return parts
    }
}

struct LocalQuietValleyChunker {
    static let silenceThreshold = 24
    let minFrames: Int
    let maxFrames: Int
    let windowFrames: Int
    let tailMergeFrames: Int
    private var buffer: [Int16] = []
    private(set) var sentFrames = 0

    init(rate: Int = SpeechPCM.rate, minSeconds: Int = 22, maxSeconds: Int = 30) {
        self.minFrames = max(rate * 4, minSeconds * rate)
        self.maxFrames = max(self.minFrames + rate * 2, maxSeconds * rate)
        self.windowFrames = max(160, rate / 10)
        self.tailMergeFrames = rate * 2
    }

    mutating func append(_ samples: [Int16]) {
        guard !samples.isEmpty else { return }
        buffer.append(contentsOf: samples)
    }

    mutating func popChunkIfReady(expectedTotalFrames: Int? = nil) -> [Int16]? {
        guard buffer.count > maxFrames + tailMergeFrames else { return nil }
        if let expectedTotalFrames {
            let remainingIfMerged = expectedTotalFrames - sentFrames
            if remainingIfMerged <= maxFrames + tailMergeFrames {
                return nil
            }
        }
        let searchStart = minFrames
        let searchLimit = max(searchStart, min(buffer.count, maxFrames) - windowFrames)
        let cut: Int
        if searchLimit <= searchStart {
            cut = min(buffer.count, maxFrames)
        } else {
            var rollingEnergy: Int64 = 0
            for i in searchStart..<(searchStart + windowFrames) {
                let s = Int64(buffer[i])
                rollingEnergy += s * s
            }
            var bestEnergy = rollingEnergy
            var bestStart = searchStart
            if searchLimit > searchStart {
                for start in (searchStart + 1)...searchLimit {
                    let outgoing = Int64(buffer[start - 1])
                    let incoming = Int64(buffer[start + windowFrames - 1])
                    rollingEnergy += incoming * incoming - outgoing * outgoing
                    if rollingEnergy < bestEnergy {
                        bestEnergy = rollingEnergy
                        bestStart = start
                    }
                }
            }
            cut = min(buffer.count, bestStart + windowFrames / 2)
        }
        let chunk = Array(buffer[0..<cut])
        buffer.removeFirst(cut)
        sentFrames += chunk.count
        return chunk
    }

    mutating func finish() -> [[Int16]] {
        var chunks: [[Int16]] = []
        while buffer.count > maxFrames + tailMergeFrames {
            if let chunk = popChunkIfReady(expectedTotalFrames: nil) {
                chunks.append(chunk)
            } else {
                break
            }
        }
        if !buffer.isEmpty {
            let tail = buffer
            buffer.removeAll(keepingCapacity: false)
            sentFrames += tail.count
            chunks.append(tail)
        }
        return chunks
    }
}

/// Validate file input without opening a capture device or sending audio.
public struct AudioFileInfo: Sendable {
    public static let extensions = ["wav", "m4a", "mp3", "aiff", "aif", "caf", "flac"]
    private static let fastPCMExtensions: Set<String> = ["caf", "wav", "aif", "aiff"]
    public let name: String
    public let durationMS: Int
    public let bytes: Int64

    /// Fast metadata & readability probe strictly for uncompressed Linear PCM containers
    /// (`.caf`, `.wav`, `.aif`, `.aiff`). Compressed formats and any error return `nil`
    /// so `inspect(_:)` falls back seamlessly to `AVURLAsset` + `FileAudioDecoder`.
    internal static func inspectFastPCMIfEligible(_ url: URL, fileSize: Int64) throws -> AudioFileInfo? {
        guard fastPCMExtensions.contains(url.pathExtension.lowercased()) else {
            return nil
        }
        try Task.checkCancellation()
        let file: AVAudioFile
        do {
            file = try AVAudioFile(forReading: url)
        } catch {
            return nil
        }
        guard file.fileFormat.streamDescription.pointee.mFormatID == kAudioFormatLinearPCM else {
            return nil
        }
        let frames = file.length
        let sampleRate = file.fileFormat.sampleRate
        guard frames > 0, sampleRate.isFinite, sampleRate > 0 else {
            return nil
        }
        let duration = Double(frames) / sampleRate
        guard duration.isFinite, duration > 0 else {
            return nil
        }
        guard duration <= 6 * 3600 else {
            throw AudioCoreError.invalidConfig("音频超过六小时，请拆分后导入。")
        }
        let probeCount = AVAudioFrameCount(min(frames, 64))
        guard let probe = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: probeCount) else {
            return nil
        }
        do {
            try file.read(into: probe, frameCount: probeCount)
        } catch {
            return nil
        }
        guard probe.frameLength > 0 else {
            return nil
        }
        try Task.checkCancellation()
        return AudioFileInfo(
            name: url.lastPathComponent,
            durationMS: max(1, Int((duration * 1000).rounded())),
            bytes: fileSize
        )
    }

    public static func inspect(_ url: URL) async throws -> AudioFileInfo {
        guard url.isFileURL, extensions.contains(url.pathExtension.lowercased()) else {
            throw AudioCoreError.invalidConfig("请选择 WAV、M4A、MP3、AIFF、CAF 或 FLAC 音频。")
        }
        let values = try url.resourceValues(forKeys: [.isRegularFileKey, .fileSizeKey])
        guard values.isRegularFile == true, let size = values.fileSize, size > 0, size <= 2_000_000_000 else {
            throw AudioCoreError.invalidConfig("请选择不超过 2 GB 的有效音频文件。")
        }
        if let fast = try inspectFastPCMIfEligible(url, fileSize: Int64(size)) {
            return fast
        }
        let asset = AVURLAsset(url: url, options: [AVURLAssetPreferPreciseDurationAndTimingKey: true])
        let duration: Double
        do { duration = CMTimeGetSeconds(try await asset.load(.duration)) }
        catch is CancellationError { throw CancellationError() }
        catch { throw AudioCoreError.invalidConfig("无法读取这个音频，请检查文件是否完整。") }
        guard duration.isFinite, duration > 0 else {
            throw AudioCoreError.invalidConfig("无法读取有效音频时长，请检查文件是否完整。")
        }
        guard duration <= 6 * 3600 else {
            throw AudioCoreError.invalidConfig("音频超过六小时，请拆分后导入。")
        }
        // Validate actual decoding as well as metadata. Do not mistake missing
        // AVAudioFile frame counts for empty audio, or accept an undecodable file.
        do {
            let decoder = try await FileAudioDecoder.open(asset)
            defer { decoder.cancel() }
            guard try decoder.nextBuffer() != nil else {
                throw AudioCoreError.invalidConfig("文件中没有可读取的音频样本。")
            }
        } catch is CancellationError { throw CancellationError() }
        catch { throw AudioCoreError.invalidConfig("无法解码这个音频，请检查文件是否完整，或重新导出后重试。") }
        try Task.checkCancellation()
        return AudioFileInfo(name: url.lastPathComponent, durationMS: max(1, Int((duration * 1000).rounded())), bytes: Int64(size))
    }
}

/// Throttles intermediate `import.progress` emissions during high-frequency local file decoding
/// (at most once per `minInterval`, default 1.0s) while always emitting initial (`0%` / `initialMS`)
/// and terminal (`100%` / `finalMS`) progress immediately.
internal struct ImportProgressThrottle: Sendable {
    let minInterval: Duration
    let totalMS: Int
    let initialMS: Int
    private(set) var emittedInitial = false
    private(set) var lastEmittedMS: Int
    private var lastEmittedAt: ContinuousClock.Instant?

    init(minInterval: Duration = .seconds(1), totalMS: Int, initialMS: Int = 0) {
        self.minInterval = minInterval
        self.totalMS = max(0, totalMS)
        let clampedInit = max(0, min(self.totalMS, initialMS))
        self.initialMS = clampedInit
        self.lastEmittedMS = clampedInit
    }

    mutating func emitInitialIfNeeded(now: ContinuousClock.Instant = .now) -> Int? {
        guard !emittedInitial else { return nil }
        emittedInitial = true
        lastEmittedMS = initialMS
        lastEmittedAt = now
        return initialMS
    }

    mutating func shouldEmitIntermediate(processedMS: Int, now: ContinuousClock.Instant = .now) -> Int? {
        // Only the caller that observed successful analyzer and result completion
        // can publish the final timestamp, even for a one-result local window.
        guard processedMS < totalMS else { return nil }
        let clamped = max(lastEmittedMS, processedMS)
        if !emittedInitial {
            emittedInitial = true
            lastEmittedMS = clamped
            lastEmittedAt = now
            return clamped
        }
        guard clamped > lastEmittedMS else { return nil }
        if let lastAt = lastEmittedAt, lastAt.duration(to: now) < minInterval {
            return nil
        }
        lastEmittedMS = clamped
        lastEmittedAt = now
        return clamped
    }

    mutating func emitTerminalIfNeeded(finalMS: Int? = nil, now: ContinuousClock.Instant = .now) -> Int? {
        let target = max(lastEmittedMS, min(totalMS, finalMS ?? totalMS))
        if !emittedInitial || target > lastEmittedMS {
            emittedInitial = true
            lastEmittedMS = target
            lastEmittedAt = now
            return target
        }
        return nil
    }
}

@MainActor
public final class FileTranscription {
    internal static let timeRangeResumeMinStartMS = 5_000
    internal static let timeRangeResumePrerollMS = 1_000
    typealias DecoderOpener = (AVURLAsset, AVAudioFormat?, CMTimeRange?) async throws -> FileAudioDecoder

    /// Awaiting delivery gives durable consumers backpressure, including during
    /// finalization. A completed import means every transcript was acknowledged.
    public var onEvent: ((AudioEvent) async throws -> Void)?
    private var analyzer: SpeechAnalyzer?
    private var cloud: CloudFileRecognition?
    private var qwenTask: Task<QwenTranscribeResponse, Error>?
    private var qwenBatchTask: Task<[QwenTranscribeResponse], Error>?
    private let qwenClient: QwenASRClient
    private let qwenInstalledOverride: Bool?
    private let qwenBatchSizeOverride: Int?
    private let qwenBatchOverride: (([QwenTranscribeRequest], Int) async throws -> [QwenTranscribeResponse])?
    private let decoderOpener: DecoderOpener
    private var running = false
    private var cancelled = false
    private var cloudTransport: CloudFileRecognition.Transport?
    private var cloudRetryDelay: (@Sendable (Int) -> Duration)?
    internal private(set) var lastResumeUsedTimeRange = false
    internal private(set) var lastResumeFellBackToFullDecode = false
    internal private(set) var lastQwenBatchCallCount = 0
    internal private(set) var lastQwenBatchFallbackCount = 0

    private static func defaultDecoderOpener(_ asset: AVURLAsset, _ format: AVAudioFormat?, _ range: CMTimeRange?) async throws -> FileAudioDecoder {
        try await FileAudioDecoder.open(asset, format: format, range: range)
    }

    public init() {
        self.qwenClient = .shared
        self.qwenInstalledOverride = nil
        self.qwenBatchSizeOverride = nil
        self.qwenBatchOverride = nil
        self.decoderOpener = Self.defaultDecoderOpener
    }

    init(cloudTransport: @escaping CloudFileRecognition.Transport,
         cloudRetryDelay: (@Sendable (Int) -> Duration)? = nil,
         decoderOpener: DecoderOpener? = nil) {
        self.qwenClient = .shared
        self.qwenInstalledOverride = nil
        self.qwenBatchSizeOverride = nil
        self.qwenBatchOverride = nil
        self.decoderOpener = decoderOpener ?? Self.defaultDecoderOpener
        self.cloudTransport = cloudTransport
        self.cloudRetryDelay = cloudRetryDelay
    }

    init(qwenClient: QwenASRClient,
         qwenInstalledOverride: Bool? = nil,
         decoderOpener: DecoderOpener? = nil,
         qwenBatchSizeOverride: Int? = nil,
         qwenBatchOverride: (([QwenTranscribeRequest], Int) async throws -> [QwenTranscribeResponse])? = nil) {
        self.qwenClient = qwenClient
        self.qwenInstalledOverride = qwenInstalledOverride
        self.qwenBatchSizeOverride = qwenBatchSizeOverride
        self.qwenBatchOverride = qwenBatchOverride
        self.decoderOpener = decoderOpener ?? Self.defaultDecoderOpener
    }

    public func cancel() async {
        cancelled = true
        qwenTask?.cancel()
        qwenBatchTask?.cancel()
        cloud?.cancel()
        await analyzer?.cancelAndFinishNow()
    }

    private func transcribeWithQwen(_ req: QwenTranscribeRequest) async throws -> QwenTranscribeResponse {
        try Task.checkCancellation()
        guard !cancelled else { throw CancellationError() }
        let client = qwenClient
        let task = Task {
            try await client.transcribe(req)
        }
        qwenTask = task
        defer {
            if qwenTask == task { qwenTask = nil }
        }
        return try await withTaskCancellationHandler {
            try await task.value
        } onCancel: {
            task.cancel()
        }
    }

    private func transcribeBatchWithQwen(_ requests: [QwenTranscribeRequest], batchSize: Int) async throws -> [QwenTranscribeResponse] {
        try Task.checkCancellation()
        guard !cancelled else { throw CancellationError() }
        let client = qwenClient
        let overrideFn = qwenBatchOverride
        let task = Task {
            if let overrideFn {
                return try await overrideFn(requests, batchSize)
            }
            return try await client.transcribeBatch(requests, batchSize: batchSize)
        }
        qwenBatchTask = task
        defer {
            if qwenBatchTask == task { qwenBatchTask = nil }
        }
        return try await withTaskCancellationHandler {
            try await task.value
        } onCancel: {
            task.cancel()
        }
    }

    public func run(url: URL, meetingID: String, epoch: String,
                    speech: SpeechSessionConfig? = nil, lease: SpeechLease? = nil,
                    startMS: Int = 0, revision: Int = 1, initialSequence: Int = 0,
                    localWindowMS: Range<Int>? = nil,
                    deferShutdownIfIdle: Bool = true) async throws {
        guard !running else { throw AudioCoreError.alreadyRunning }
        running = true
        let activity = ProcessInfo.processInfo.beginActivity(options: localWindowMS == nil ? .userInitiatedAllowingIdleSystemSleep : .background,
                                                            reason: "正在转写导入音频")
        defer {
            ProcessInfo.processInfo.endActivity(activity)
            running = false
        }
        let info = try await AudioFileInfo.inspect(url)
        if let window = localWindowMS {
            let isLocalProvider = speech == nil || speech?.provider == "apple_local" || speech?.provider == "qwen_local"
            guard isLocalProvider, window.lowerBound >= 0, window.upperBound <= info.durationMS,
                  !window.isEmpty, window.count <= 34_000 else {
                throw AudioCoreError.invalidConfig("本机复听区间无效。")
            }
        }
        if let speech, speech.provider == "qwen_local" {
            try await runQwenLocal(url: url, info: info, meetingID: meetingID, epoch: epoch,
                                   config: speech, startMS: startMS, revision: revision,
                                   initialSequence: initialSequence, localWindowMS: localWindowMS,
                                   deferShutdownIfIdle: deferShutdownIfIdle)
            return
        }
        if let speech, speech.provider != "apple_local" {
            guard let lease else { throw CloudSpeechError.authorizationEnded }
            try await runCloud(url: url, info: info, meetingID: meetingID, epoch: epoch,
                               config: speech, lease: lease, startMS: startMS, revision: revision,
                               initialSequence: initialSequence)
            return
        }
        let status = await LocalSpeechModels.status(locale: "zh-CN")
        guard status == "installed" else {
            throw AudioCoreError.invalidConfig("请先安装文件转写使用的中文识别模型，再重新导入。")
        }
        try Task.checkCancellation()
        guard !cancelled else { throw CancellationError() }
        let module = SpeechTranscriber(locale: Locale(identifier: "zh-CN"), transcriptionOptions: [],
                                       reportingOptions: [], attributeOptions: [])
        guard let compatible = await SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith: [module]),
              let format = AVAudioFormat(commonFormat: compatible.commonFormat, sampleRate: compatible.sampleRate,
                                        channels: compatible.channelCount, interleaved: true) else {
            throw AudioCoreError.invalidConfig("没有可用的本机文件识别音频格式。")
        }
        let range = localWindowMS.map { window in
            CMTimeRange(start: CMTime(value: Int64(window.lowerBound), timescale: 1000),
                        duration: CMTime(value: Int64(window.count), timescale: 1000))
        }
        let decoder = try await FileAudioDecoder.open(AVURLAsset(url: url), format: format, range: range)
        defer { decoder.cancel() }
        let engine = SpeechAnalyzer(modules: [module])
        try await engine.prepareToAnalyze(in: format)
        try Task.checkCancellation()
        guard !cancelled else { throw CancellationError() }
        analyzer = engine
        defer { analyzer = nil }
        var sequence = max(0, initialSequence)
        func event(_ type: String) -> AudioEvent {
            sequence += 1
            return AudioEvent(meetingID: meetingID, captureEpoch: epoch, streamID: "file-\(epoch)",
                              seq: sequence, type: type, source: .file)
        }
        let sink = onEvent
        let progressInitialMS = localWindowMS?.lowerBound ?? max(0, min(info.durationMS, startMS))
        let progressTargetMS = localWindowMS?.upperBound ?? info.durationMS
        let results = Task { @MainActor in
            if self.cancelled || Task.isCancelled { throw CancellationError() }
            var count = 0
            var processed = progressInitialMS
            var progressThrottle = ImportProgressThrottle(
                minInterval: .seconds(1),
                totalMS: progressTargetMS,
                initialMS: progressInitialMS
            )
            if localWindowMS == nil, let initialEmit = progressThrottle.emitInitialIfNeeded(now: .now) {
                var progress = event("import.progress"); progress.audioEndMS = initialEmit
                try await sink?(progress)
            }
            for try await result in module.results {
                if self.cancelled || Task.isCancelled { throw CancellationError() }
                guard result.isFinal else { continue }
                let start = CMTimeGetSeconds(result.range.start), end = CMTimeGetSeconds(result.range.end)
                guard start.isFinite, end.isFinite, start >= 0, end >= start else {
                    throw TranscriptReducerError.invalidRange
                }
                var remaining = String(result.text.characters).trimmingCharacters(in: .whitespacesAndNewlines)
                // Long framework results must still fit the existing transcript
                // contract; split by characters without inventing speaker IDs.
                while !remaining.isEmpty {
                    if self.cancelled || Task.isCancelled { throw CancellationError() }
                    let text = String(remaining.prefix(4500)); remaining.removeFirst(text.count)
                    count += 1
                    var value = event("transcript.final")
                    value.segmentID = "f\(count)"; value.revision = max(1, revision); value.text = text
                    value.provider = "apple_local"
                    let offset = localWindowMS?.lowerBound ?? 0
                    value.audioStartMS = offset + Int((start * 1000).rounded())
                    value.audioEndMS = min(localWindowMS?.upperBound ?? info.durationMS, offset + Int((end * 1000).rounded()))
                    if value.audioEndMS! < value.audioStartMS! { value.audioEndMS = value.audioStartMS }
                    try await sink?(value)
                }
                let offset = localWindowMS?.lowerBound ?? 0
                processed = max(processed, min(progressTargetMS, offset + Int((end * 1000).rounded())))
                if self.cancelled || Task.isCancelled { throw CancellationError() }
                if let emitMS = progressThrottle.shouldEmitIntermediate(processedMS: processed, now: .now) {
                    var progress = event("import.progress"); progress.audioEndMS = emitMS
                    try await sink?(progress)
                }
            }
            if self.cancelled || Task.isCancelled { throw CancellationError() }
            return progressThrottle
        }
        do {
            // Unfolding pulls only when the analyzer asks for another buffer.
            // No full-file PCM copy, background queue, or cloud upload is needed.
            let input = AsyncThrowingStream<AnalyzerInput, Error>(unfolding: {
                guard let buffer = try decoder.nextBuffer() else { return nil }
                return AnalyzerInput(buffer: buffer)
            })
            if let end = try await engine.analyzeSequence(input) {
                try await engine.finalizeAndFinish(through: end)
            } else { try await engine.finalizeAndFinishThroughEndOfInput() }
            var progressThrottle = try await results.value
            try Task.checkCancellation()
            guard !cancelled else { throw CancellationError() }
            if let finalEmit = progressThrottle.emitTerminalIfNeeded(finalMS: progressTargetMS, now: .now) {
                var progress = event("import.progress"); progress.audioEndMS = finalEmit
                try await sink?(progress)
                try Task.checkCancellation()
                guard !cancelled else { throw CancellationError() }
            }
        } catch {
            results.cancel()
            await engine.cancelAndFinishNow()
            _ = try? await results.value
            throw error
        }
    }

    private struct ResumeDecoderAttempt {
        let decoder: FileAudioDecoder
        let firstBuffer: AVAudioPCMBuffer?
        let prefixFramesToSkip: Int
        let usedTimeRange: Bool
    }

    internal static func validatedResumeSeekFrame(
        firstPTSSeconds: Double?,
        prerollStartMS: Int,
        requestedStartMS: Int
    ) -> Int? {
        guard let firstPTSSeconds, firstPTSSeconds.isFinite else { return nil }
        let ptsMS = firstPTSSeconds * 1000.0
        guard ptsMS >= Double(prerollStartMS) - 500.0, ptsMS <= Double(requestedStartMS) else {
            return nil
        }
        return Int((firstPTSSeconds * Double(SpeechPCM.rate)).rounded())
    }

    /// Opens a decoder for resuming at `requestedStartMS`. When `requestedStartMS >= 5_000`,
    /// seeks with a 1,000 ms preroll to warm AAC/MP3 MDCT overlap and the resampler; if opening
    /// or validating the first buffer fails, fall back before committing any audio.
    private func openResumeDecoder(asset: AVURLAsset, requestedStartMS: Int, startFrame: Int) async throws -> ResumeDecoderAttempt {
        lastResumeUsedTimeRange = false
        lastResumeFellBackToFullDecode = false
        if requestedStartMS >= Self.timeRangeResumeMinStartMS {
            let prerollStartMS = max(0, requestedStartMS - Self.timeRangeResumePrerollMS)
            let range = CMTimeRange(
                start: CMTime(value: Int64(prerollStartMS), timescale: 1000),
                duration: .positiveInfinity
            )
            do {
                let ranged = try await decoderOpener(asset, nil, range)
                do {
                    // A usable buffer does not prove a seek succeeded. An ignored
                    // range can otherwise publish several misaligned chunks before
                    // the total duration check at EOF detects the discrepancy.
                    guard let first = try ranged.nextBuffer(),
                          let seekFrame = Self.validatedResumeSeekFrame(
                              firstPTSSeconds: ranged.firstPresentationTimeSeconds,
                              prerollStartMS: prerollStartMS,
                              requestedStartMS: requestedStartMS
                          ) else {
                        throw CloudSpeechError.invalidAudio
                    }
                    lastResumeUsedTimeRange = true
                    return ResumeDecoderAttempt(
                        decoder: ranged,
                        firstBuffer: first,
                        prefixFramesToSkip: max(0, startFrame - seekFrame),
                        usedTimeRange: true
                    )
                } catch {
                    ranged.cancel()
                    throw error
                }
            } catch is CancellationError {
                throw CancellationError()
            } catch {
                try Task.checkCancellation()
                guard !cancelled else { throw CancellationError() }
                lastResumeFellBackToFullDecode = true
            }
        }
        let full = try await decoderOpener(asset, nil, nil)
        return ResumeDecoderAttempt(
            decoder: full,
            firstBuffer: nil,
            prefixFramesToSkip: startFrame,
            usedTimeRange: false
        )
    }

    private func runCloud(url: URL, info: AudioFileInfo, meetingID: String, epoch: String,
                          config: SpeechSessionConfig, lease: SpeechLease, startMS: Int, revision: Int,
                          initialSequence: Int) async throws {
        try Task.checkCancellation()
        guard !cancelled else { throw CancellationError() }
        let worker: CloudFileRecognition
        if let cloudRetryDelay {
            worker = try CloudFileRecognition(config: config, lease: lease, transport: cloudTransport, retryDelay: cloudRetryDelay)
        } else {
            worker = try CloudFileRecognition(config: config, lease: lease, transport: cloudTransport)
        }
        cloud = worker
        defer { worker.close(); cloud = nil }
        let asset = AVURLAsset(url: url, options: [AVURLAssetPreferPreciseDurationAndTimingKey: true])
        let requestedStartMS = max(0, min(startMS, info.durationMS))
        let startFrame = Int((Double(requestedStartMS) * Double(SpeechPCM.rate) / 1000).rounded())
        let durationFrames = Int((Double(info.durationMS) * Double(SpeechPCM.rate) / 1000).rounded())
        // Concurrent inline WAV uploads can consume most of the request
        // deadline on slow links. Keep a single upload in flight.
        let parallelRequests = 1
        var sequence = max(0, initialSequence)
        var pending: [(task: Task<String, Error>, frames: Int, endFrame: Int, last: Bool)] = []
        defer { for chunk in pending { chunk.task.cancel() } }
        var publishedMS = requestedStartMS
        func event(_ type: String) -> AudioEvent {
            sequence += 1
            var value = AudioEvent(meetingID: meetingID, captureEpoch: epoch, streamID: "file-\(epoch)",
                                   seq: sequence, type: type, source: .file)
            value.provider = config.provider
            return value
        }
        func publishProgress(_ offset: Int) async throws {
            var progress = event("import.progress")
            progress.audioEndMS = offset
            try await onEvent?(progress)
            publishedMS = offset
        }
        func publishFirst() async throws {
            guard let chunk = pending.first else { return }
            let text = try await withTaskCancellationHandler {
                try await chunk.task.value
            } onCancel: {
                chunk.task.cancel()
            }
            try Task.checkCancellation()
            try lease.check()
            guard !cancelled else { throw CancellationError() }
            let absoluteEndFrame = startFrame + chunk.endFrame
            let start = min(info.durationMS, Self.milliseconds(absoluteEndFrame - chunk.frames))
            let end = chunk.last ? info.durationMS : min(info.durationMS, Self.milliseconds(absoluteEndFrame))
            let chunkStartMS = start
            for index in stride(from: 0, to: text.unicodeScalars.count, by: 4500) {
                try Task.checkCancellation()
                try lease.check()
                guard !cancelled else { throw CancellationError() }
                let part = text.unicodeScalars.dropFirst(index).prefix(4500)
                var result = event("transcript.final")
                result.segmentID = "chunk-\(chunkStartMS)-\(index / 4500)"
                result.revision = max(1, revision)
                result.text = String(String.UnicodeScalarView(part))
                result.audioStartMS = start; result.audioEndMS = end
                try await onEvent?(result)
            }
            try lease.check()
            if end < info.durationMS { try await publishProgress(end) }
            pending.removeFirst()
        }
        var submittedAnyChunk = false
        func submit(_ samples: [Int16], through endFrame: Int, last: Bool = false) async throws {
            try Task.checkCancellation()
            try lease.check()
            guard !cancelled else { throw CancellationError() }
            guard Self.milliseconds(startFrame + endFrame) <= info.durationMS + 250 else { throw CloudSpeechError.invalidAudio }
            submittedAnyChunk = true
            let task = Task { @MainActor in
                // No audio upload is needed for chunks of digital silence.
                samples.allSatisfy { $0 == 0 } ? "" : try await worker.transcribe(samples)
            }
            pending.append((task, samples.count, endFrame, last))
            // Bound requests AND completed-but-unpublished chunks. Waiting for
            // the oldest acknowledgement preserves a contiguous resume point.
            if pending.count >= parallelRequests { try await publishFirst() }
        }
        func runDecodePass(attempt: ResumeDecoderAttempt) async throws -> (lastChunk: [Int16]?, sentFrames: Int) {
            let decoder = attempt.decoder
            defer { decoder.cancel() }
            let pcm = SpeechPCM()
            var chunker = CloudAudioChunker(minimumSeconds: config.provider == "dashscope" ? 60 : 20,
                                            maximumSeconds: config.provider == "dashscope" ? 90 : 60,
                                            expectedFrames: config.provider == "dashscope" ? durationFrames - startFrame : nil)
            var remainingPrefixFrames = attempt.prefixFramesToSkip
            func feed(_ samples: [Int16]) async throws {
                var input = samples
                if remainingPrefixFrames > 0 {
                    if input.count <= remainingPrefixFrames {
                        remainingPrefixFrames -= input.count
                        return
                    }
                    input = Array(input.dropFirst(remainingPrefixFrames))
                    remainingPrefixFrames = 0
                }
                var offset = 0
                while offset < input.count {
                    if let chunk = chunker.next(input, from: &offset) {
                        try await submit(chunk, through: chunker.sentFrames)
                    }
                }
            }
            if let firstBuffer = attempt.firstBuffer {
                try Task.checkCancellation()
                try lease.check()
                guard !cancelled else { throw CancellationError() }
                try await feed(pcm.samples(firstBuffer))
                await Task.yield()
            }
            while let buffer = try decoder.nextBuffer() {
                try Task.checkCancellation()
                try lease.check()
                guard !cancelled else { throw CancellationError() }
                try await feed(pcm.samples(buffer))
                await Task.yield()
            }
            try await feed(pcm.drain())
            guard remainingPrefixFrames == 0 else { throw CloudSpeechError.invalidAudio }
            let lastChunk = chunker.finish()
            let decodedMS = Self.milliseconds(startFrame + chunker.sentFrames)
            // The resampler may round a few frames. Larger metadata/decoded duration
            // differences must not turn missing audio into an acknowledged interval.
            guard decodedMS > 0, abs(info.durationMS - decodedMS) <= 250 else {
                throw CloudSpeechError.invalidAudio
            }
            return (lastChunk, chunker.sentFrames)
        }
        try await withTaskCancellationHandler {
            let initialAttempt = try await openResumeDecoder(asset: asset, requestedStartMS: requestedStartMS, startFrame: startFrame)
            let passResult: (lastChunk: [Int16]?, sentFrames: Int)
            if initialAttempt.usedTimeRange {
                do {
                    passResult = try await runDecodePass(attempt: initialAttempt)
                } catch is CancellationError {
                    throw CancellationError()
                } catch {
                    if submittedAnyChunk || cancelled || Task.isCancelled {
                        throw error
                    }
                    try lease.check()
                    lastResumeUsedTimeRange = false
                    lastResumeFellBackToFullDecode = true
                    let fallback = try await decoderOpener(asset, nil, nil)
                    passResult = try await runDecodePass(attempt: ResumeDecoderAttempt(
                        decoder: fallback,
                        firstBuffer: nil,
                        prefixFramesToSkip: startFrame,
                        usedTimeRange: false
                    ))
                }
            } else {
                passResult = try await runDecodePass(attempt: initialAttempt)
            }
            if let lastChunk = passResult.lastChunk {
                try await submit(lastChunk, through: passResult.sentFrames, last: true)
            }
            while !pending.isEmpty { try await publishFirst() }
            try Task.checkCancellation()
            try lease.check()
            guard !cancelled else { throw CancellationError() }
            if publishedMS < info.durationMS { try await publishProgress(info.durationMS) }
        } onCancel: {
            Task { @MainActor in worker.cancel() }
        }
    }

    private func runQwenLocal(url: URL, info: AudioFileInfo, meetingID: String, epoch: String,
                              config: SpeechSessionConfig, startMS: Int, revision: Int,
                              initialSequence: Int, localWindowMS: Range<Int>?,
                              deferShutdownIfIdle: Bool = true) async throws {
        let installed: Bool
        if let override = qwenInstalledOverride {
            installed = override
        } else {
            installed = await QwenModelManager.shared.isInstalled()
        }
        guard installed else {
            throw AudioCoreError.invalidConfig("请先在语音转写设置中下载或导入 Qwen3-ASR 本机高精度模型，再重新导入。")
        }
        try Task.checkCancellation()
        guard !cancelled else { throw CancellationError() }

        var sequence = max(0, initialSequence)
        func event(_ type: String) -> AudioEvent {
            sequence += 1
            var value = AudioEvent(meetingID: meetingID, captureEpoch: epoch, streamID: "file-\(epoch)",
                                   seq: sequence, type: type, source: .file)
            value.provider = "qwen_local"
            return value
        }

        let client = qwenClient
        defer {
            if deferShutdownIfIdle {
                Task { await client.shutdownIfIdle() }
            }
        }

        if let window = localWindowMS {
            let req = QwenTranscribeRequest(
                audioURL: url,
                startMS: window.lowerBound,
                endMS: window.upperBound,
                hotwords: config.hotwords,
                priority: .relisten,
                timeoutSeconds: 45.0
            )
            let resp = try await transcribeWithQwen(req)
            try Task.checkCancellation()
            guard !cancelled else { throw CancellationError() }
            var remaining = resp.text.trimmingCharacters(in: .whitespacesAndNewlines)
            var count = 0
            while !remaining.isEmpty {
                try Task.checkCancellation()
                guard !cancelled else { throw CancellationError() }
                let part = String(remaining.prefix(4500))
                remaining.removeFirst(part.count)
                count += 1
                var result = event("transcript.final")
                result.segmentID = "f\(count)"
                result.revision = max(1, revision)
                result.text = part
                result.audioStartMS = window.lowerBound
                result.audioEndMS = window.upperBound
                try await onEvent?(result)
            }
            try Task.checkCancellation()
            guard !cancelled else { throw CancellationError() }
            var progress = event("import.progress")
            progress.audioEndMS = window.upperBound
            try await onEvent?(progress)
            return
        }

        let asset = AVURLAsset(url: url, options: [AVURLAssetPreferPreciseDurationAndTimingKey: true])
        let requestedStartMS = max(0, min(startMS, info.durationMS))
        let startFrame = Int((Double(requestedStartMS) * Double(SpeechPCM.rate) / 1000).rounded())
        let durationFrames = Int((Double(info.durationMS) * Double(SpeechPCM.rate) / 1000).rounded())
        let expectedFrames = max(0, durationFrames - startFrame)
        var publishedMS = requestedStartMS
        var startedQwenWork = false
        lastQwenBatchCallCount = 0
        lastQwenBatchFallbackCount = 0

        let batchSize = max(
            1,
            min(
                qwenBatchSizeOverride ?? QwenASRClient.resolvedOfflineBatchSize(),
                QwenASRClient.maxOfflineBatchSize
            )
        )

        struct PendingQwenChunk {
            let startFrame: Int
            let samples: [Int16]
            let startMS: Int
            let endMS: Int
            let isSilent: Bool
        }
        var pendingBatch: [PendingQwenChunk] = []
        pendingBatch.reserveCapacity(batchSize)

        func publishProgress(_ offset: Int) async throws {
            try Task.checkCancellation()
            guard !cancelled else { throw CancellationError() }
            var progress = event("import.progress")
            progress.audioEndMS = offset
            try await onEvent?(progress)
            publishedMS = offset
        }

        typealias Turn = (text: String, start: Int, end: Int)

        func alignedTurns(_ batch: [PendingQwenChunk], texts: [String]) async throws -> [[Turn]] {
            var rows = zip(batch, texts).map { item, raw in
                [(text: raw.trimmingCharacters(in: .whitespacesAndNewlines), start: item.startMS, end: item.endMS)]
            }
            var plans: [(index: Int, plan: QwenTurnPlan, range: Range<Int>)] = []
            var slices: [[Int16]] = []
            for (i, item) in batch.enumerated() where !item.isSilent {
                guard let plan = QwenTurnPlan(samples: item.samples), plan.canSplit(rows[i][0].text) else { continue }
                let lo = slices.count
                slices += plan.checks.map { Array(item.samples[$0]) }
                plans.append((i, plan, lo..<slices.count))
            }
            guard !plans.isEmpty else { return rows }

            // Use the same bounded client as the primary pass. Failure to locate
            // a sentence can leave a whole row, never replace or discard its text.
            let heard: [String]
            do {
                heard = try await QwenTempWAV.withTempWAVs(slices) { urls in
                    let requests = urls.map {
                        QwenTranscribeRequest(audioURL: $0, hotwords: config.hotwords,
                                              priority: .fileChunk, timeoutSeconds: 90.0)
                    }
                    let responses = try await self.transcribeBatchWithQwen(requests, batchSize: batchSize)
                    return responses.map(\.text)
                }
            } catch is CancellationError {
                throw CancellationError()
            } catch let error as QwenASRError where !error.permitsSingleFallback {
                throw error
            } catch {
                return rows
            }
            guard heard.count == slices.count else { return rows }
            for (i, plan, range) in plans {
                guard let parts = plan.split(rows[i][0].text, heard: Array(heard[range])) else { continue }
                let item = batch[i]
                let starts = plan.frames.map { Self.milliseconds(item.startFrame + $0.lowerBound) }
                guard let last = starts.last, last < item.endMS else { continue }
                let ends = Array(starts.dropFirst()) + [item.endMS]
                rows[i] = parts.indices.map { (parts[$0], starts[$0], ends[$0]) }
            }
            return rows
        }

        func emitChunkOutput(_ item: PendingQwenChunk, turns: [Turn]) async throws {
            try Task.checkCancellation()
            guard !cancelled else { throw CancellationError() }
            startedQwenWork = true
            for (text, start, end) in turns {
                for index in stride(from: 0, to: text.unicodeScalars.count, by: 4500) {
                    try Task.checkCancellation()
                    guard !cancelled else { throw CancellationError() }
                    let part = text.unicodeScalars.dropFirst(index).prefix(4500)
                    var result = event("transcript.final")
                    result.segmentID = "chunk-\(start)-\(index / 4500)"
                    result.revision = max(1, revision)
                    result.text = String(String.UnicodeScalarView(part))
                    result.audioStartMS = start
                    result.audioEndMS = max(start, end)
                    try await onEvent?(result)
                }
            }
            try Task.checkCancellation()
            guard !cancelled else { throw CancellationError() }
            if item.endMS < info.durationMS {
                try await publishProgress(item.endMS)
            }
        }

        func flushPendingBatch() async throws {
            guard !pendingBatch.isEmpty else { return }
            try Task.checkCancellation()
            guard !cancelled else { throw CancellationError() }
            // A worker or filesystem failure is not a seek failure. Never replay
            // the entire file after an attempted batch, even before its first event.
            startedQwenWork = true
            let batch = pendingBatch
            pendingBatch.removeAll(keepingCapacity: true)

            let speechIndices = batch.indices.filter { !batch[$0].isSilent }
            var texts = Array(repeating: "", count: batch.count)

            if speechIndices.count == 1 || batchSize <= 1 {
                for idx in speechIndices {
                    try Task.checkCancellation()
                    guard !cancelled else { throw CancellationError() }
                    texts[idx] = try await QwenTempWAV.withTempWAV(batch[idx].samples) { wavURL in
                        let req = QwenTranscribeRequest(
                            audioURL: wavURL,
                            hotwords: config.hotwords,
                            priority: .fileChunk,
                            timeoutSeconds: 90.0
                        )
                        return try await self.transcribeWithQwen(req).text
                    }
                }
            } else if speechIndices.count >= 2 {
                let speechChunks = speechIndices.map { batch[$0].samples }
                try await QwenTempWAV.withTempWAVs(speechChunks) { wavURLs in
                    let requests = wavURLs.map { wavURL in
                        QwenTranscribeRequest(
                            audioURL: wavURL,
                            hotwords: config.hotwords,
                            priority: .fileChunk,
                            timeoutSeconds: 90.0
                        )
                    }
                    do {
                        lastQwenBatchCallCount += 1
                        let responses = try await self.transcribeBatchWithQwen(requests, batchSize: batchSize)
                        guard responses.count == speechIndices.count else {
                            throw QwenASRError.invalidProtocolResponse
                        }
                        for (pos, idx) in speechIndices.enumerated() {
                            texts[idx] = responses[pos].text
                        }
                    } catch is CancellationError {
                        throw CancellationError()
                    } catch let error as QwenASRError where !error.permitsSingleFallback {
                        throw error
                    } catch {
                        try Task.checkCancellation()
                        guard !cancelled else { throw CancellationError() }
                        // The client owns production fallback, including malformed batch responses.
                        // Retrying its final error would replay an already attempted single.
                        guard qwenBatchOverride != nil else { throw error }
                        lastQwenBatchFallbackCount += 1
                        for (pos, idx) in speechIndices.enumerated() {
                            try Task.checkCancellation()
                            guard !cancelled else { throw CancellationError() }
                            texts[idx] = try await self.transcribeWithQwen(requests[pos]).text
                        }
                    }
                }
            }

            let rows = try await alignedTurns(batch, texts: texts)
            // Emit transcripts and progress checkpoints in strict chunk index order.
            for (i, item) in batch.enumerated() {
                try await emitChunkOutput(item, turns: rows[i])
            }
        }

        func enqueueChunk(_ samples: [Int16], endFrame: Int, isLast: Bool) async throws {
            try Task.checkCancellation()
            guard !cancelled else { throw CancellationError() }
            let absoluteEndFrame = startFrame + endFrame
            guard Self.milliseconds(absoluteEndFrame) <= info.durationMS + 250 else {
                throw CloudSpeechError.invalidAudio
            }
            let start = min(info.durationMS, Self.milliseconds(absoluteEndFrame - samples.count))
            let end = isLast ? info.durationMS : min(info.durationMS, Self.milliseconds(absoluteEndFrame))
            let isSilent = samples.allSatisfy { abs(Int($0)) < LocalQuietValleyChunker.silenceThreshold }
            let item = PendingQwenChunk(startFrame: absoluteEndFrame - samples.count, samples: samples,
                                        startMS: start, endMS: end, isSilent: isSilent)

            if isSilent && pendingBatch.isEmpty {
                try await emitChunkOutput(item, turns: [])
                return
            }
            pendingBatch.append(item)
            let pendingSpeechCount = pendingBatch.reduce(0) { $0 + ($1.isSilent ? 0 : 1) }
            if pendingSpeechCount >= batchSize || pendingBatch.count >= batchSize * 2 {
                try await flushPendingBatch()
            }
        }

        func runQwenDecodePass(attempt: ResumeDecoderAttempt) async throws -> (tailChunks: [[Int16]], sentFrames: Int) {
            let decoder = attempt.decoder
            defer { decoder.cancel() }
            let pcm = SpeechPCM()
            var chunker = LocalQuietValleyChunker(minSeconds: 22, maxSeconds: 30)
            var remainingPrefixFrames = attempt.prefixFramesToSkip

            func feed(_ incoming: [Int16]) async throws {
                var input = incoming
                if remainingPrefixFrames > 0 {
                    if input.count <= remainingPrefixFrames {
                        remainingPrefixFrames -= input.count
                        return
                    }
                    input = Array(input.dropFirst(remainingPrefixFrames))
                    remainingPrefixFrames = 0
                }
                chunker.append(input)
                while let chunk = chunker.popChunkIfReady(expectedTotalFrames: expectedFrames) {
                    try await enqueueChunk(chunk, endFrame: chunker.sentFrames, isLast: false)
                }
            }

            if let firstBuffer = attempt.firstBuffer {
                try Task.checkCancellation()
                guard !cancelled else { throw CancellationError() }
                try await feed(pcm.samples(firstBuffer))
                await Task.yield()
            }
            while let buffer = try decoder.nextBuffer() {
                try Task.checkCancellation()
                guard !cancelled else { throw CancellationError() }
                try await feed(pcm.samples(buffer))
                await Task.yield()
            }
            try await feed(pcm.drain())
            guard remainingPrefixFrames == 0 else { throw CloudSpeechError.invalidAudio }
            let tailChunks = chunker.finish()
            let decodedMS = Self.milliseconds(startFrame + chunker.sentFrames)
            guard decodedMS > 0, abs(info.durationMS - decodedMS) <= 250 else {
                throw CloudSpeechError.invalidAudio
            }
            return (tailChunks, chunker.sentFrames)
        }

        let initialAttempt = try await openResumeDecoder(asset: asset, requestedStartMS: requestedStartMS, startFrame: startFrame)
        let qwenPass: (tailChunks: [[Int16]], sentFrames: Int)
        if initialAttempt.usedTimeRange {
            do {
                qwenPass = try await runQwenDecodePass(attempt: initialAttempt)
            } catch is CancellationError {
                throw CancellationError()
            } catch {
                if startedQwenWork || cancelled || Task.isCancelled || error is QwenASRError {
                    throw error
                }
                pendingBatch.removeAll(keepingCapacity: true)
                lastResumeUsedTimeRange = false
                lastResumeFellBackToFullDecode = true
                let fallback = try await decoderOpener(asset, nil, nil)
                qwenPass = try await runQwenDecodePass(attempt: ResumeDecoderAttempt(
                    decoder: fallback,
                    firstBuffer: nil,
                    prefixFramesToSkip: startFrame,
                    usedTimeRange: false
                ))
            }
        } else {
            qwenPass = try await runQwenDecodePass(attempt: initialAttempt)
        }

        for (idx, chunk) in qwenPass.tailChunks.enumerated() {
            let isLast = idx == qwenPass.tailChunks.count - 1
            let remainingAfter = qwenPass.tailChunks.dropFirst(idx + 1).reduce(0) { $0 + $1.count }
            let chunkEndFrame = qwenPass.sentFrames - remainingAfter
            try await enqueueChunk(chunk, endFrame: chunkEndFrame, isLast: isLast)
        }
        try await flushPendingBatch()
        try Task.checkCancellation()
        guard !cancelled else { throw CancellationError() }
        if publishedMS < info.durationMS {
            try await publishProgress(info.durationMS)
        }
    }

    /// Outcome of one claimed relisten burst iteration.
    public enum RelistenBurstStepOutcome: Equatable, Sendable {
        /// No claimable job or interrupted before finishing; exit burst immediately.
        case stop
        /// Claimed job completed cleanly; proceed to the next claim up to `maxJobs`.
        case completed
        /// Claimed job failed (crash/OOM/timeout/snapshot error) and already reported its finish;
        /// stop the burst immediately so a broken worker does not burn remaining queue entries.
        case failedAfterFinish
    }

    /// Drives a bounded relisten burst with shared warm Qwen worker lifecycle cleanup.
    /// Stops immediately on `.stop`, `.failedAfterFinish`, cancellation, or `canContinue() == false`,
    /// and invokes `shutdownIfIdle()` whenever any iteration marked `usedQwen = true`.
    @MainActor
    public static func runRelistenBurst(
        maxJobs: Int = 16,
        canContinue: @MainActor () -> Bool,
        shutdownIfIdle: @escaping @Sendable () async -> Void,
        runNextJob: @MainActor (_ markUsedQwen: @MainActor () -> Void) async -> RelistenBurstStepOutcome
    ) async {
        var usedQwenInBurst = false
        defer {
            if usedQwenInBurst {
                Task { await shutdownIfIdle() }
            }
        }
        burst: for _ in 0..<max(0, maxJobs) {
            guard canContinue(), !Task.isCancelled else { break burst }
            let outcome = await runNextJob {
                usedQwenInBurst = true
            }
            switch outcome {
            case .completed:
                await Task.yield()
            case .failedAfterFinish, .stop:
                break burst
            }
        }
    }

    private static func milliseconds(_ frames: Int) -> Int {
        Int((Double(frames) * 1000 / Double(SpeechPCM.rate)).rounded())
    }

}
