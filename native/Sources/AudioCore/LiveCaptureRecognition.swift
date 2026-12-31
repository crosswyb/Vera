import AVFoundation
import Darwin
import Dispatch
import Foundation

struct QwenRingBuffer16k: Sendable {
    let capacity: Int
    private var storage: [Int16] = []
    private var writeCursor = 0
    private(set) var totalSamples = 0

    init(seconds: Int = 45, rate: Int = SpeechPCM.rate) {
        self.capacity = max(rate * 10, seconds * rate)
    }

    mutating func reset() {
        writeCursor = 0
        totalSamples = 0
    }

    mutating func append(_ samples: [Int16]) {
        let count = samples.count
        guard count > 0 else { return }
        if storage.count != capacity {
            storage = Array(repeating: 0, count: capacity)
            writeCursor = 0
            totalSamples = 0
        }
        let sampleSize = MemoryLayout<Int16>.stride
        if count >= capacity {
            let startOffset = count - capacity
            samples.withUnsafeBufferPointer { src in
                storage.withUnsafeMutableBufferPointer { dst in
                    guard let srcBase = src.baseAddress, let dstBase = dst.baseAddress else { return }
                    Darwin.memcpy(dstBase, srcBase.advanced(by: startOffset), capacity * sampleSize)
                }
            }
            writeCursor = 0
            totalSamples += count
            return
        }
        let cursor = writeCursor
        let firstCount = min(count, capacity - cursor)
        let secondCount = count - firstCount
        samples.withUnsafeBufferPointer { src in
            storage.withUnsafeMutableBufferPointer { dst in
                guard let srcBase = src.baseAddress, let dstBase = dst.baseAddress else { return }
                Darwin.memcpy(dstBase.advanced(by: cursor), srcBase, firstCount * sampleSize)
                if secondCount > 0 {
                    Darwin.memcpy(dstBase, srcBase.advanced(by: firstCount), secondCount * sampleSize)
                }
            }
        }
        let nextCursor = cursor + count
        writeCursor = nextCursor >= capacity ? (nextCursor - capacity) : nextCursor
        totalSamples += count
    }

    func slice(startSample: Int, endSample: Int) -> [Int16]? {
        guard !storage.isEmpty, totalSamples > 0 else { return nil }
        let earliest = max(0, totalSamples - capacity)
        let clampedStart = max(earliest, startSample)
        let clampedEnd = min(totalSamples, endSample)
        let count = clampedEnd - clampedStart
        guard count > 0 else { return nil }

        let validStored = min(totalSamples, capacity)
        let oldestIndex = totalSamples <= capacity ? 0 : writeCursor
        let offsetFromEarliest = clampedStart - earliest
        guard offsetFromEarliest >= 0, offsetFromEarliest + count <= validStored else { return nil }

        let ringStart = (oldestIndex + offsetFromEarliest) % capacity
        let firstPart = min(count, capacity - ringStart)
        var out: [Int16] = []
        out.reserveCapacity(count)
        out.append(contentsOf: storage[ringStart..<(ringStart + firstPart)])
        let remaining = count - firstPart
        if remaining > 0 {
            out.append(contentsOf: storage[0..<remaining])
        }
        return out
    }
}

/// Structured verifiable receipt emitted only after cloud streaming stops and
/// unsent cloud PCM buffers have been cleared.
public struct LocalOnlySwitchReceipt: Codable, Equatable, Sendable {
    public let meetingID: String
    public let captureEpoch: String
    public let cloudStopped: Bool
    public let bufferCleared: Bool
    public let fallbackProvider: String

    enum CodingKeys: String, CodingKey {
        case meetingID = "meeting_id"
        case captureEpoch = "capture_epoch"
        case cloudStopped = "cloud_stopped"
        case bufferCleared = "buffer_cleared"
        case fallbackProvider = "fallback_provider"
    }

    public init(meetingID: String, captureEpoch: String, cloudStopped: Bool,
                bufferCleared: Bool, fallbackProvider: String) {
        self.meetingID = meetingID
        self.captureEpoch = captureEpoch
        self.cloudStopped = cloudStopped
        self.bufferCleared = bufferCleared
        self.fallbackProvider = fallbackProvider
    }

    public var isVerified: Bool { cloudStopped && bufferCleared }

    public func eventDictionary(type: String = "speech.local_only_receipt") -> [String: Any] {
        [
            "type": type,
            "meeting_id": meetingID,
            "capture_epoch": captureEpoch,
            "cloud_stopped": cloudStopped,
            "buffer_cleared": bufferCleared,
            "fallback_provider": fallbackProvider,
        ]
    }
}

/// Same-session local ASR hot-takeover hook contract.
/// Prefers a ready `qwen_local` model, falls back to `apple_local` when allowed,
/// or returns `local_asr_unavailable` while keeping local recording uninterrupted.
public struct LocalHotTakeoverHooks: Sendable {
    public var preferredLocalProvider: String?
    public var allowAppleFallback: Bool?
    public var hotwords: [String]
    public var checkQwenReady: (@Sendable () async -> Bool)?
    public var checkAppleStatus: (@Sendable (String) async -> String)?
    public var warmupQwen: (@Sendable () async -> Void)?
    public var acquireQwenLease: (@Sendable () async -> UUID)?
    public var releaseQwenLease: (@Sendable (UUID) async -> Void)?
    internal var suppressDefaultWarmup: Bool = false
    internal var simulatedTrackStopOverrideForTesting: (@Sendable (AudioSourceKind) -> (cloudStopped: Bool, bufferCleared: Bool)?)?

    public init(
        preferredLocalProvider: String? = nil,
        allowAppleFallback: Bool? = nil,
        hotwords: [String] = [],
        checkQwenReady: (@Sendable () async -> Bool)? = nil,
        checkAppleStatus: (@Sendable (String) async -> String)? = nil,
        warmupQwen: (@Sendable () async -> Void)? = nil,
        acquireQwenLease: (@Sendable () async -> UUID)? = nil,
        releaseQwenLease: (@Sendable (UUID) async -> Void)? = nil
    ) {
        self.preferredLocalProvider = preferredLocalProvider
        self.allowAppleFallback = allowAppleFallback
        self.hotwords = hotwords
        self.checkQwenReady = checkQwenReady
        self.checkAppleStatus = checkAppleStatus
        self.warmupQwen = warmupQwen
        self.acquireQwenLease = acquireQwenLease
        self.releaseQwenLease = releaseQwenLease
    }

    func resolveQwenReady() async -> Bool {
        if let checkQwenReady { return await checkQwenReady() }
        guard QwenASRClient.locateWorkerBinary() != nil else { return false }
        return await QwenModelManager.shared.isInstalled()
    }

    func resolveAppleStatus(locale: String) async -> String {
        if let checkAppleStatus { return await checkAppleStatus(locale) }
        return await LocalSpeechModels.status(locale: locale)
    }

    func resolveAcquireQwenLease() async -> UUID {
        if let acquireQwenLease { return await acquireQwenLease() }
        return await QwenASRClient.shared.acquireLiveSessionLease()
    }
}

/// One recognizer per source. It receives only audio the capture stream has
/// already processed for recording, and cannot fail or stop that stream.
@MainActor
public final class LiveCaptureRecognition {
    private final class WeakRecognizer {
        weak var value: LiveCaptureRecognition?
        init(_ value: LiveCaptureRecognition) { self.value = value }
    }

    private static var activeRecognizers: [ObjectIdentifier: WeakRecognizer] = [:]
    private static var enforcedEpochOrder: [String] = []
    private static var enforcedEpochSet: Set<String> = []
    private static let maxEnforcedEpochs = 64

    private static func epochKey(meetingID: String, captureEpoch: String) -> String {
        "\(meetingID)|\(captureEpoch)"
    }

    private static func markEpochLocalOnly(meetingID: String, captureEpoch: String) {
        guard !captureEpoch.isEmpty else { return }
        let key = epochKey(meetingID: meetingID, captureEpoch: captureEpoch)
        if enforcedEpochSet.insert(key).inserted {
            enforcedEpochOrder.append(key)
            while enforcedEpochOrder.count > maxEnforcedEpochs {
                let evicted = enforcedEpochOrder.removeFirst()
                enforcedEpochSet.remove(evicted)
            }
        }
    }

    private static func unmarkEpochLocalOnly(meetingID: String, captureEpoch: String) {
        if !captureEpoch.isEmpty {
            let key = epochKey(meetingID: meetingID, captureEpoch: captureEpoch)
            enforcedEpochSet.remove(key)
            enforcedEpochOrder.removeAll { $0 == key }
        }
        if !meetingID.isEmpty && captureEpoch.isEmpty {
            let prefix = "\(meetingID)|"
            enforcedEpochSet = enforcedEpochSet.filter { !$0.hasPrefix(prefix) }
            enforcedEpochOrder.removeAll { $0.hasPrefix(prefix) }
        }
    }

    private static func matchingRecognizers(meetingID: String, captureEpoch: String) -> [LiveCaptureRecognition] {
        var dead: [ObjectIdentifier] = []
        var matches: [LiveCaptureRecognition] = []
        for (id, box) in activeRecognizers {
            guard let rec = box.value else { dead.append(id); continue }
            let epochMatches = captureEpoch.isEmpty || rec.config.captureEpoch == captureEpoch
            let meetingMatches = meetingID.isEmpty || rec.config.meetingID == meetingID
            if !captureEpoch.isEmpty || !meetingID.isEmpty, epochMatches, meetingMatches {
                matches.append(rec)
            }
        }
        for id in dead { activeRecognizers.removeValue(forKey: id) }
        matches.sort { lhs, rhs in
            let lRank = (lhs.config.sources.first == .system) ? 0 : ((lhs.config.sources.first == .microphone) ? 1 : 2)
            let rRank = (rhs.config.sources.first == .system) ? 0 : ((rhs.config.sources.first == .microphone) ? 1 : 2)
            if lRank != rRank { return lRank < rRank }
            return UInt(bitPattern: ObjectIdentifier(lhs)) < UInt(bitPattern: ObjectIdentifier(rhs))
        }
        return matches
    }

    /// Phase 1 (100% synchronous, zero await): immediately block all new cloud audio frames,
    /// cancel cloud transmission tasks, close sockets, and clear unsent cloud PCM buffers.
    @discardableResult
    public static func blockCloudImmediately(meetingID: String, captureEpoch: String)
        -> (matchedCount: Int, cloudStopped: Bool, bufferCleared: Bool)
    {
        markEpochLocalOnly(meetingID: meetingID, captureEpoch: captureEpoch)
        let matches = matchingRecognizers(meetingID: meetingID, captureEpoch: captureEpoch)
        var allStopped = true
        var allCleared = true
        for rec in matches {
            let res = rec.blockCloudImmediately()
            allStopped = allStopped && res.cloudStopped
            allCleared = allCleared && res.bufferCleared
        }
        return (matches.count, allStopped, allCleared)
    }

    /// Phase 2: complete same-session local hot-takeover concurrently across all streams of an epoch
    /// (`system` + `microphone`) and return a structured verifiable stop receipt.
    /// All active tracks must report `cloudStopped && bufferCleared` for the receipt to verify.
    public static func switchEpochToLocalOnly(
        meetingID: String,
        captureEpoch: String,
        hooks: LocalHotTakeoverHooks = .init()
    ) async -> LocalOnlySwitchReceipt {
        let syncResult = blockCloudImmediately(meetingID: meetingID, captureEpoch: captureEpoch)
        let matches = matchingRecognizers(meetingID: meetingID, captureEpoch: captureEpoch)
        if matches.isEmpty {
            let fallback = await resolveStandaloneFallbackProvider(locale: "zh-CN", hooks: hooks)
            return LocalOnlySwitchReceipt(
                meetingID: meetingID,
                captureEpoch: captureEpoch,
                cloudStopped: syncResult.cloudStopped,
                bufferCleared: syncResult.bufferCleared,
                fallbackProvider: fallback
            )
        }
        var perTrackHooks = hooks
        perTrackHooks.suppressDefaultWarmup = true
        let tasks = matches.map { rec in
            Task { @MainActor in
                await rec.switchToLocalOnly(hooks: perTrackHooks)
            }
        }
        var receipts: [LocalOnlySwitchReceipt] = []
        receipts.reserveCapacity(tasks.count)
        for task in tasks {
            receipts.append(await task.value)
        }
        if receipts.contains(where: { $0.fallbackProvider == "qwen_local" }) {
            if let warmup = hooks.warmupQwen {
                Task.detached { await warmup() }
            } else {
                Task.detached { try? await QwenASRClient.shared.warmup() }
            }
        }
        let postMatches = matchingRecognizers(meetingID: meetingID, captureEpoch: captureEpoch)
        let liveTracksVerifiedStopped = postMatches.allSatisfy { !$0.isCloudActiveForTesting && $0.localOnlyEnforced }
        let liveTracksVerifiedCleared = postMatches.allSatisfy { $0.cloudPCM == nil }
        let allStopped = syncResult.cloudStopped
            && !receipts.isEmpty
            && receipts.allSatisfy(\.cloudStopped)
            && liveTracksVerifiedStopped
        let allCleared = syncResult.bufferCleared
            && !receipts.isEmpty
            && receipts.allSatisfy(\.bufferCleared)
            && liveTracksVerifiedCleared
        let chosenFallback: String
        if receipts.contains(where: { $0.fallbackProvider == "local_asr_unavailable" }) {
            chosenFallback = "local_asr_unavailable"
        } else if receipts.allSatisfy({ $0.fallbackProvider == "qwen_local" }) {
            chosenFallback = "qwen_local"
        } else if receipts.contains(where: { $0.fallbackProvider == "apple_local" }) {
            chosenFallback = "apple_local"
        } else {
            chosenFallback = receipts.first?.fallbackProvider ?? "local_asr_unavailable"
        }
        let resolvedMeeting = meetingID.isEmpty ? (receipts.first?.meetingID ?? "") : meetingID
        return LocalOnlySwitchReceipt(
            meetingID: resolvedMeeting,
            captureEpoch: captureEpoch,
            cloudStopped: allStopped,
            bufferCleared: allCleared,
            fallbackProvider: chosenFallback
        )
    }

    /// Re-verify all active streams for `(meetingID, captureEpoch)` when recovering from
    /// `pending_verification` ("重新核实"), ensuring local hot-takeover without restarting healthy local streams.
    public static func reverifyEpochLocalOnly(
        meetingID: String,
        captureEpoch: String,
        hooks: LocalHotTakeoverHooks = .init()
    ) async -> LocalOnlySwitchReceipt {
        await switchEpochToLocalOnly(meetingID: meetingID, captureEpoch: captureEpoch, hooks: hooks)
    }

    /// M33 + F4 zero-replay native resume helper: purges all pre-resume / restricted audio tail buffers FIRST,
    /// and when `resumeCloudAudio == true` with a valid cloud `SpeechSessionConfig` & `SpeechLease`,
    /// lifts the native cloud-audio fence and restarts live `DashScopeRecognition` from `minimumReplayFrameFloor`
    /// onward (even from `local_asr_unavailable` paused state). Fails closed (`cloudAudioResumed: false`)
    /// whenever `cloudConfig` or `lease` is missing/invalid.
    /// M33 + F4 zero-replay native resume helper: purges all pre-resume / restricted audio tail buffers FIRST,
    /// and when `resumeCloudAudio == true` with a valid cloud `SpeechSessionConfig` & `SpeechLease`,
    /// awaits DashScope `task-started` across ALL target tracks before reporting `cloudAudioResumed: true`
    /// (`awaitingDevice` NEVER counts as resumed!). Any track failure, disconnect, timeout, or route change
    /// cancels retries, revokes `lease`, and rolls back ALL tracks into `localOnlyEnforced` protection.
    @discardableResult
    public static func resumeEpochFromLocalOnly(
        meetingID: String,
        captureEpoch: String,
        resumeCloudAudio: Bool,
        cloudConfig: SpeechSessionConfig? = nil,
        lease: SpeechLease? = nil,
        authorizationGeneration: Int? = nil,
        restoredAt: Double = Date().timeIntervalSince1970,
        handshakeTimeout: Duration = .seconds(5),
        onAllTracksHandshakeConfirmed: (() -> Void)? = nil
    ) async -> (matchedCount: Int, bufferCleared: Bool, cloudAudioResumed: Bool) {
        let matches = matchingRecognizers(meetingID: meetingID, captureEpoch: captureEpoch)
        guard resumeCloudAudio else {
            var allCleared = true
            for rec in matches {
                let cleared = rec.purgePreResumeBuffers(liftLocalOnlyFence: false)
                rec.updateAuthorizationGeneration(authorizationGeneration, boundaryWallTime: restoredAt, localOnlyActive: false)
                allCleared = allCleared && cleared
            }
            return (matches.count, allCleared, false)
        }
        guard !matches.isEmpty,
              let cloudConfig,
              !cloudConfig.provider.isEmpty,
              cloudConfig.provider != "qwen_local",
              cloudConfig.provider != "apple_local",
              cloudConfig.provider != "local_asr_unavailable",
              let lease,
              lease.isValid,
              !matches.contains(where: { $0.stopping || $0.awaitingDevice }) else {
            lease?.revoke()
            if !captureEpoch.isEmpty {
                markEpochLocalOnly(meetingID: meetingID, captureEpoch: captureEpoch)
            }
            var allCleared = !matches.isEmpty
            for rec in matches {
                let cleared = rec.purgePreResumeBuffers(liftLocalOnlyFence: false)
                let stopped = rec.blockCloudImmediately()
                allCleared = allCleared && cleared && stopped.bufferCleared
            }
            return (matches.count, allCleared, false)
        }
        unmarkEpochLocalOnly(meetingID: meetingID, captureEpoch: captureEpoch)
        var allCleared = true
        var allResumed = true
        // Phase 1: Establish cloud WebSocket + `run-task` -> `task-started` across ALL tracks with
        // `holdAudioUpload: true` so ZERO PCM bytes can leave ANY fast track before slow tracks confirm!
        await withTaskGroup(of: (Bool, Bool).self) { group in
            for rec in matches {
                group.addTask { @MainActor in
                    await rec.resumeCloudAfterLocalOnly(
                        cloudConfig,
                        lease: lease,
                        authorizationGeneration: authorizationGeneration,
                        restoredAt: restoredAt,
                        handshakeTimeout: handshakeTimeout,
                        deferUploadRelease: true
                    )
                }
            }
            for await (cleared, resumed) in group {
                allCleared = allCleared && cleared
                if !resumed {
                    allResumed = false
                    // Immediately revoke lease so any sibling track still awaiting `task-started` aborts in 0ms.
                    lease.revoke()
                }
            }
        }
        let postMatches = matchingRecognizers(meetingID: meetingID, captureEpoch: captureEpoch)
        let verifiedAllStarted = allResumed
            && lease.isValid
            && postMatches.count == matches.count
            && postMatches.allSatisfy {
                !$0.localOnlyEnforced
                    && !$0.stopping
                    && !$0.awaitingDevice
                    && $0.pausedCode == nil
                    && $0.isCloudTaskStartedForTesting
            }
        if !verifiedAllStarted {
            markEpochLocalOnly(meetingID: meetingID, captureEpoch: captureEpoch)
            lease.revoke()
            for rec in matches {
                let stopped = rec.blockCloudImmediately()
                rec.invalidate()
                rec.provider = "local_asr_unavailable"
                rec.speech = nil
                if !rec.stopping, rec.pausedCode == nil {
                    rec.pause(code: "local_asr_unavailable", detail: "云转写恢复失败，已回退并保持仅本机保护。")
                }
                allCleared = allCleared && stopped.bufferCleared
            }
            return (matches.count, allCleared, false)
        }
        // Phase 2: ALL target tracks confirmed `task-started`! Advance capture-queue `cloudNotBefore` to now,
        // purge any audio frames captured during the handshake wait window, and release upload hold across all tracks.
        onAllTracksHandshakeConfirmed?()
        let confirmedWall = max(restoredAt, Date().timeIntervalSince1970)
        for rec in postMatches {
            let cleared = rec.purgePreResumeBuffers(liftLocalOnlyFence: true)
            rec.updateAuthorizationGeneration(authorizationGeneration, boundaryWallTime: confirmedWall, localOnlyActive: false)
            rec.releaseDeferredCloudUploadHold()
            allCleared = allCleared && cleared
        }
        return (matches.count, allCleared, true)
    }

    private static func resolveStandaloneFallbackProvider(locale: String, hooks: LocalHotTakeoverHooks) async -> String {
        let pref = hooks.preferredLocalProvider
        if pref != "apple_local" && pref != "none" {
            let qwenReady = await hooks.resolveQwenReady()
            if qwenReady { return "qwen_local" }
        }
        let allowApple = (hooks.allowAppleFallback ?? true) && pref != "none"
        if allowApple {
            let status = await hooks.resolveAppleStatus(locale: locale)
            if status == "installed" { return "apple_local" }
        }
        return "local_asr_unavailable"
    }

    private struct Input {
        let buffer: AVAudioPCMBuffer
        let start: Int
        let voiced: Bool
        var end: Int { start + Int(buffer.frameLength) }
    }

    private let config: AudioConfig
    private var speech: SpeechSessionConfig?
    private var lease: SpeechLease?
    private let makeSocket: ((URLRequest) -> any DashScopeSocket)?
    private let retryDelay: @Sendable (Int) -> Duration
    private let onModelStatus: (String) -> Void
    private let onEvent: (String, String, String?, String?, String?, ClosedRange<Int>?) -> Void
    private let onChange: (TranscriptChange, String) -> Void
    private let clock = ContinuousClock()
    private var provider: String
    private var generation = 0
    private var cloud: DashScopeRecognition?
    private var apple: LocalRecognition?
    private var cloudPCM: SpeechPCM?
    private var applePCM = PCMConverter()
    private var reducer = TranscriptReducer()
    private var connecting: Task<Void, Never>?
    private var pump: Task<Void, Never>?
    private var recoveryLeaseHandler: UUID?
    private var results: Task<Void, Never>?
    private var finalize: Task<Void, Never>?
    private var retryAttempts = 0
    private var stopping = false
    private var ready = false
    private var finishDeadline: ContinuousClock.Instant?
    private var pausedCode: String?
    private var captureRate = 0.0
    private var capturedFrames = 0
    private var nextFrame = 0
    private var minimumReplayFrameFloor = 0
    private var generationOriginMS = 0
    private var confirmedThroughMS = 0
    private var accountedThroughMS = 0
    private var tail: [Input?] = []
    private var tailHead = 0
    private var nextTailIndex = 0
    private var drainingPump = false
    private static let tailCompactionThreshold = 256
    private static let pumpBatchLimit = 16
    private var open: [String: TranscriptChange] = [:]

    internal var activeTailBufferCountForTesting: Int { tail.count - tailHead }
    internal var tailBackingCountForTesting: Int { tail.count }
    internal var tailHeadIndexForTesting: Int { tailHead }
    internal var nextTailIndexForTesting: Int { nextTailIndex }
    internal var nextFrameForTesting: Int { nextFrame }
    internal var capturedFramesForTesting: Int { capturedFrames }
    internal var minimumReplayFrameFloorForTesting: Int { minimumReplayFrameFloor }
    internal var hasActiveQwenLeaseForTesting: Bool { qwenLiveLease != nil }
    private static let punctuationPauseSeconds = 0.55
    private static let speechPauseSeconds = 1.10
    private static let maximumUnfinalizedSeconds = 24.0

    private var appendedSeconds = 0.0
    private var speechStartedAt: Double?
    private var voiceSeconds = 0.0
    private var silenceSeconds = 0.0
    private var latestAppleText = ""

    // Qwen3-ASR on-device dual-pass & standalone VAD state
    private var isQwenRequested: Bool
    private(set) var localOnlyEnforced = false
    private var customReleaseQwenLease: (@Sendable (UUID) async -> Void)?
    private var qwenDegraded = false
    private var qwenDualPassActive = false
    private var qwenStandaloneVAD = false
    private var qwenPCM: SpeechPCM?
    private var qwenRing = QwenRingBuffer16k(seconds: 45)
    private var qwenLiveLease: UUID?
    private var memoryPressureSource: (any DispatchSourceMemoryPressure)?
    private var emittedRevisions: [String: Int] = [:]
    private var emittedRevisionOrder: [String] = []
    private var refinedQwenSegments: Set<String> = []
    private var refinedQwenOrder: [String] = []
    private var pendingQwenSegments: [String: TranscriptChange] = [:]
    private let transcribeQwen: (QwenTranscribeRequest) async throws -> String
    private var standaloneIntervals: [UUID: ClosedRange<Int>] = [:]
    private var activeQwenTasks: [UUID: Task<Void, Never>] = [:]
    private var activeQwenTaskIDBySegment: [String: UUID] = [:]
    private var vadSpeechStartSample: Int?
    private var vadVoicedSamples = 0
    private var vadSilenceSamples = 0
    private var vadSegmentCounter = 0
    private var resumingCloudHandshake = false
    private var currentAuthGeneration: Int?
    private var priorAuthGeneration: Int = 0
    private var currentGenerationAnchorMS: Int = 0
    private var currentGenerationAnchorWallTime: Double
    private var priorGenerationAnchorWallTime: Double
    private var transcriptRestrictedToLocalOnly = false

    init(config: AudioConfig, speech: SpeechSessionConfig?, lease: SpeechLease?,
         makeSocket: ((URLRequest) -> any DashScopeSocket)?,
         retryDelay: @escaping @Sendable (Int) -> Duration = { attempt in .seconds(min(2.0, 0.5 * pow(2.0, Double(attempt)))) },
         transcribeQwen: @escaping (QwenTranscribeRequest) async throws -> String = { try await QwenASRClient.shared.transcribe($0).text },
         onModelStatus: @escaping (String) -> Void = { _ in },
         onEvent: @escaping (String, String, String?, String?, String?, ClosedRange<Int>?) -> Void,
         onChange: @escaping (TranscriptChange, String) -> Void) {
        self.config = config
        self.speech = speech
        self.lease = lease
        self.makeSocket = makeSocket
        self.retryDelay = retryDelay
        self.transcribeQwen = transcribeQwen
        self.onModelStatus = onModelStatus
        self.onEvent = onEvent
        self.onChange = onChange
        let initWall = Date().timeIntervalSince1970
        self.currentAuthGeneration = config.authorizationGeneration
        self.currentGenerationAnchorWallTime = initWall
        self.priorGenerationAnchorWallTime = initWall
        self.isQwenRequested = speech?.provider == "qwen_local"
        if let sp = speech {
            if sp.provider == "qwen_local" {
                provider = "qwen_local"
            } else if sp.provider == "apple_local" {
                provider = "apple_local"
            } else {
                provider = "dashscope"
            }
        } else {
            provider = "apple_local"
        }
        if let ep = config.captureEpoch,
           Self.enforcedEpochSet.contains(Self.epochKey(meetingID: config.meetingID, captureEpoch: ep)) {
            localOnlyEnforced = true
            transcriptRestrictedToLocalOnly = true
            currentAuthGeneration = 0
            if let sp = self.speech, sp.provider != "qwen_local" && sp.provider != "apple_local" {
                self.speech = SpeechSessionConfig(provider: "apple_local", fallbackToApple: sp.fallbackToApple,
                                                  revision: sp.revision, hotwords: sp.hotwords)
                provider = "apple_local"
            }
        }
        Self.activeRecognizers[ObjectIdentifier(self)] = WeakRecognizer(self)
    }

    var currentProviderForTesting: String { provider }
    var isCloudActiveForTesting: Bool { cloud != nil || cloudPCM != nil }
    var isCloudTaskStartedForTesting: Bool { cloud?.hasTaskStarted == true }
    var pausedCodeForTesting: String? { pausedCode }
    var hasPendingConnectForTesting: Bool { connecting != nil }
    var hasActiveLeaseForTesting: Bool { lease != nil }
    var isAwaitingDeviceForTesting: Bool { awaitingDevice }

    func updateAuthorizationGeneration(_ generation: Int?, boundaryWallTime: Double = Date().timeIntervalSince1970, localOnlyActive: Bool) {
        if let cur = currentAuthGeneration, !transcriptRestrictedToLocalOnly {
            priorAuthGeneration = cur
        } else {
            priorAuthGeneration = 0
        }
        priorGenerationAnchorWallTime = currentGenerationAnchorWallTime
        currentGenerationAnchorMS = milliseconds(capturedFrames)
        currentGenerationAnchorWallTime = max(boundaryWallTime, Date().timeIntervalSince1970)
        transcriptRestrictedToLocalOnly = localOnlyActive
        currentAuthGeneration = localOnlyActive ? 0 : generation
    }

    func provenanceForSegment(startMS: Int, endMS: Int) -> (authorizationGeneration: Int?, captureStartedAt: Double, captureEndedAt: Double) {
        let safeStartMS = max(0, startMS)
        let safeEndMS = max(safeStartMS, endMS)
        if transcriptRestrictedToLocalOnly || safeStartMS < currentGenerationAnchorMS {
            let maxPreBoundary = max(0, currentGenerationAnchorWallTime - 0.001)
            let started = min(priorGenerationAnchorWallTime + Double(safeStartMS) / 1000.0, maxPreBoundary)
            let ended = max(started, min(priorGenerationAnchorWallTime + Double(safeEndMS) / 1000.0, max(started, currentGenerationAnchorWallTime - 0.0005)))
            return (0, started, ended)
        }
        let started = currentGenerationAnchorWallTime + Double(safeStartMS - currentGenerationAnchorMS) / 1000.0
        let ended = max(started, currentGenerationAnchorWallTime + Double(safeEndMS - currentGenerationAnchorMS) / 1000.0)
        return (currentAuthGeneration, started, ended)
    }

    func start() {
        if localOnlyEnforced {
            Task { @MainActor [weak self] in
                guard let self, !self.stopping else { return }
                _ = await self.switchToLocalOnly()
            }
            return
        }
        if isQwenRequested {
            startQwenLocal()
        } else if let speech, speech.provider != "apple_local" {
            startCloud(speech, deadline: clock.now.advanced(by: .seconds(5)))
        } else {
            startApple(fallback: false)
        }
    }

    func receive(_ buffer: AVAudioPCMBuffer, voiced: Bool) {
        captureRate = buffer.format.sampleRate
        let input = Input(buffer: buffer, start: capturedFrames, voiced: voiced)
        capturedFrames = input.end
        guard pausedCode == nil else { return }
        tail.append(input)
        let cutoff = max(0, capturedFrames - Int(10 * captureRate))
        while tailHead < tail.count, let headInput = tail[tailHead], headInput.end <= cutoff {
            tail[tailHead] = nil
            tailHead += 1
        }
        if nextTailIndex < tailHead {
            nextTailIndex = tailHead
        }
        compactTailIfNeeded()
        schedulePump()
    }

    private var firstTailStart: Int? {
        tailHead < tail.count ? tail[tailHead]?.start : nil
    }

    private func compactTailIfNeeded() {
        if tailHead == tail.count {
            if tailHead > 0 {
                tail.removeAll(keepingCapacity: true)
                tailHead = 0
                nextTailIndex = 0
            }
            return
        }
        guard tailHead >= Self.tailCompactionThreshold && tailHead * 2 >= tail.count else { return }
        let shift = tailHead
        tail.removeFirst(shift)
        tailHead = 0
        nextTailIndex = max(0, nextTailIndex - shift)
    }

    private func clearTail() {
        tail.removeAll()
        tailHead = 0
        nextTailIndex = 0
    }

    private func seekTailIndex(forFrame frame: Int) -> Int {
        var lo = tailHead
        var hi = tail.count
        while lo < hi {
            let mid = lo + ((hi - lo) >> 1)
            if let item = tail[mid], item.end <= frame {
                lo = mid + 1
            } else {
                hi = mid
            }
        }
        return lo
    }

    /// Align ASR timeline when a track receives its first real hardware audio after epoch start.
    func advanceLeadingSilence(frames: Int, sampleRate: Double) {
        guard capturedFrames == 0, frames > 0, sampleRate > 0 else { return }
        captureRate = sampleRate
        capturedFrames = frames
        nextFrame = frames
        let origin = milliseconds(frames)
        generationOriginMS = origin
        accountedThroughMS = max(accountedThroughMS, origin)
    }

    /// Advance timeline accounting after flushing silence or pre-resume fenced frames.
    func advanceTimelineWithoutSending(frames: Int) {
        guard frames > 0 else { return }
        let wasAtAnchor = currentGenerationAnchorMS >= milliseconds(capturedFrames)
        capturedFrames += frames
        nextFrame = max(nextFrame, capturedFrames)
        nextTailIndex = seekTailIndex(forFrame: nextFrame)
        let origin = milliseconds(capturedFrames)
        accountedThroughMS = max(accountedThroughMS, origin)
        if wasAtAnchor {
            minimumReplayFrameFloor = max(minimumReplayFrameFloor, capturedFrames)
            currentGenerationAnchorMS = max(currentGenerationAnchorMS, origin)
        }
    }

    private func startCloud(_ speech: SpeechSessionConfig, deadline: ContinuousClock.Instant, holdAudioUpload: Bool = false) {
        guard !localOnlyEnforced else {
            pause(code: CloudSpeechError.authorizationEnded.code, detail: "本场已切换为仅本机，云端语音上传已阻断。")
            return
        }
        do {
            guard config.recordingDirectory != nil, let lease else { throw CloudSpeechError.invalidConfiguration }
            let session = try DashScopeRecognition(
                config: speech,
                lease: lease,
                makeSocket: makeSocket,
                holdAudioUpload: holdAudioUpload
            )
            let token = generation
            cloud = session
            cloudPCM = SpeechPCM()
            onEvent("asr.status", provider, "connecting", nil, nil, nil)
            session.onStarted = { [weak self] in
                guard let self, self.generation == token else { return }
                // When resuming from local_only (`holdAudioUpload` was gated), replaySeconds is bounded by `minimumReplayFrameFloor`.
                self.becomeReady(replaySeconds: holdAudioUpload ? 0.0 : 4.8, state: "running")
            }
            session.onChange = { [weak self] change in
                guard let self, self.generation == token else { return }
                self.emit(change)
            }
            session.onFailure = { [weak self, weak session] error in
                guard let self, self.generation == token else { return }
                self.cloudFailed(error, retryAfter: session?.retryAfterSeconds)
            }
            session.start(until: deadline)
        } catch {
            cloudFailed(CloudSpeechError.openNetwork(error), retryAfter: nil)
        }
    }

    private func cloudFailed(_ error: CloudSpeechError, retryAfter: Double?) {
        guard !localOnlyEnforced else {
            invalidate()
            return
        }
        if resumingCloudHandshake {
            // Never schedule background reconnect sockets or Apple fallback during a cloud-resume handshake;
            // fail closed immediately so `waitForTaskStarted()` resolves `false` with 0 retry sockets!
            report(error)
            invalidate()
            return
        }
        report(error)
        invalidate()
        guard !stopping, !localOnlyEnforced, let speech else { pause(code: error.code); return }
        let delay = max(retryAfter ?? 0, min(2, 0.5 * pow(2, Double(retryAttempts))))
        if retryAttempts < 3, error.retryable, delay <= 5, lease?.isValid == true {
            let sleepDuration = retryAfter.map { max(Duration.seconds($0), retryDelay(retryAttempts)) } ?? retryDelay(retryAttempts)
            retryAttempts += 1
            onEvent("asr.status", provider, "connecting", error.code, "录音继续，正在重连语音服务。", nil)
            let token = generation
            connecting = Task { [weak self] in
                do { try await Task.sleep(for: sleepDuration) } catch { return }
                guard let self, self.generation == token, !self.stopping else { return }
                self.connecting = nil
                self.lease?.removeHandler(self.recoveryLeaseHandler)
                self.recoveryLeaseHandler = nil
                self.startCloud(speech, deadline: self.clock.now.advanced(by: .seconds(5)))
            }
            recoveryLeaseHandler = lease?.onRevoke { [weak self] in
                guard let self, self.generation == token else { return }
                self.cloudFailed(.authorizationEnded, retryAfter: nil)
            }
        } else if speech.fallbackToApple {
            startApple(fallback: true)
        } else {
            pause(code: error.code)
        }
    }

    private func startApple(fallback: Bool) {
        provider = "apple_local"
        onEvent("asr.status", provider, "connecting", nil, nil, nil)
        let token = generation
        let locale = config.locale
        connecting = Task { [weak self] in
            let status = await LocalSpeechModels.status(locale: locale)
            guard !Task.isCancelled, self?.generation == token else { return }
            if status != "installed" {
                self?.onModelStatus(status)
                let detail = status == "downloadable"
                    ? "Apple 实时转写模型需要安装。请先暂停收听，再到语音转写设置中安装。"
                    : "Apple 实时转写模型尚未就绪，请到语音转写设置中检查。"
                self?.appleFailed(code: "speech_model_unavailable", detail: detail)
                return
            }
            do {
                let recognition = try await LocalRecognition.start(locale: locale)
                guard !Task.isCancelled, let self, self.generation == token else {
                    await recognition.cancel()
                    return
                }
                self.connecting = nil
                self.apple = recognition
                // Leave 2s headroom inside the 10s tail ring buffer so replay starts cleanly without inputOverflow.
                self.becomeReady(replaySeconds: 8.0, state: fallback ? "degraded" : "running")
                self.results = Task { [weak self] in
                    do {
                        for try await piece in recognition.results {
                            guard let self, !Task.isCancelled, self.generation == token else { return }
                            for change in try self.reducer.apply(piece) { self.emit(change) }
                        }
                        if let self, self.generation == token, !self.stopping {
                            self.appleFailed(code: "speech_inactive", detail: "Apple 中文识别已停止。")
                        }
                    } catch {
                        guard let self, self.generation == token else { return }
                        self.appleFailed(code: "speech_recognition_failed", detail: "Apple 中文识别返回错误。")
                    }
                }
            } catch {
                guard let self, self.generation == token, !Task.isCancelled else { return }
                self.appleFailed(code: "speech_start_failed", detail: "Apple 中文识别无法启动。请暂停后重新收听。")
            }
        }
    }

    private func startQwenLocal() {
        provider = "qwen_local"
        onEvent("asr.status", provider, "connecting", nil, nil, nil)
        let token = generation
        let locale = config.locale
        let fallbackAllowed = speech?.fallbackToApple ?? true
        connecting = Task { [weak self] in
            let installed = await QwenModelManager.shared.isInstalled()
            guard !Task.isCancelled, let self, self.generation == token, !self.stopping else { return }
            if !installed {
                self.connecting = nil
                if fallbackAllowed {
                    self.qwenDegraded = true
                    self.onEvent("asr.error", "qwen_local", nil, "qwen_model_missing", "Qwen3-ASR 本机高精度模型尚未安装，已自动回退至 Apple 中文识别。", nil)
                    self.startApple(fallback: true)
                } else {
                    self.onEvent("asr.error", "qwen_local", nil, "qwen_model_missing", "请先在语音转写设置中下载或导入 Qwen3-ASR 本机高精度模型。", nil)
                    self.pause(code: "qwen_model_missing", detail: "请先在语音转写设置中安装 Qwen3-ASR 本机高精度模型。")
                }
                return
            }

            let leaseID = await QwenASRClient.shared.acquireLiveSessionLease()
            guard !Task.isCancelled, self.generation == token, !self.stopping else {
                await QwenASRClient.shared.releaseLiveSessionLease(leaseID)
                return
            }
            self.qwenLiveLease = leaseID
            self.installMemoryPressureMonitor()
            Task.detached { try? await QwenASRClient.shared.warmup() }

            let appleStatus = await LocalSpeechModels.status(locale: locale)
            guard !Task.isCancelled, self.generation == token, !self.stopping else {
                self.releaseCurrentQwenLeaseIfNeeded()
                return
            }
            if appleStatus == "installed" {
                do {
                    let recognition = try await LocalRecognition.start(locale: locale, fastResults: true)
                    guard !Task.isCancelled, self.generation == token, !self.stopping else {
                        await recognition.cancel()
                        self.releaseCurrentQwenLeaseIfNeeded()
                        return
                    }
                    self.connecting = nil
                    self.apple = recognition
                    self.qwenDualPassActive = true
                    self.qwenStandaloneVAD = false
                    self.qwenPCM = SpeechPCM()
                    self.becomeReady(replaySeconds: 8.0, state: "running")
                    self.results = Task { [weak self] in
                        do {
                            for try await piece in recognition.results {
                                guard let self, !Task.isCancelled, self.generation == token else { return }
                                for change in try self.reducer.apply(piece) { self.emit(change) }
                            }
                            if let self, self.generation == token, !self.stopping {
                                self.appleFailed(code: "speech_inactive", detail: "Apple 流式预览已停止。")
                            }
                        } catch {
                            guard let self, self.generation == token else { return }
                            self.appleFailed(code: "speech_recognition_failed", detail: "Apple 流式预览返回错误。")
                        }
                    }
                    return
                } catch {
                    guard self.generation == token, !Task.isCancelled, !self.stopping else {
                        self.releaseCurrentQwenLeaseIfNeeded()
                        return
                    }
                    // Fall through cleanly to standalone VAD Qwen mode if Apple SpeechTranscriber cannot start.
                }
            }

            self.beginStandaloneQwen()
        }
    }

    private func releaseCurrentQwenLeaseIfNeeded() {
        memoryPressureSource?.cancel()
        memoryPressureSource = nil
        if let leaseID = qwenLiveLease {
            let customRelease = customReleaseQwenLease
            qwenLiveLease = nil
            customReleaseQwenLease = nil
            Task {
                if let customRelease { await customRelease(leaseID) }
                else { await QwenASRClient.shared.releaseLiveSessionLease(leaseID) }
            }
        }
    }

    /// Purge pre-resume audio tail buffers so zero audio captured before or during `local_only`
    /// can ever be replayed when external cloud audio resumes (M33).
    @discardableResult
    public func purgePreResumeBuffers(liftLocalOnlyFence: Bool) -> Bool {
        minimumReplayFrameFloor = capturedFrames
        _ = try? cloudPCM?.drain()
        let keepFreshCloudPCM = liftLocalOnlyFence && cloud != nil && !stopping
        cloudPCM = keepFreshCloudPCM ? SpeechPCM() : nil
        let nowMS = milliseconds(capturedFrames)
        if liftLocalOnlyFence {
            clearTail()
            nextFrame = capturedFrames
            generationOriginMS = nowMS
            confirmedThroughMS = max(confirmedThroughMS, nowMS)
            accountedThroughMS = max(accountedThroughMS, nowMS)
            localOnlyEnforced = false
            return activeTailBufferCountForTesting == 0 && (keepFreshCloudPCM ? cloudPCM != nil : cloudPCM == nil) && nextFrame == capturedFrames
        }
        if !ready || pausedCode != nil {
            clearTail()
            nextFrame = capturedFrames
            confirmedThroughMS = max(confirmedThroughMS, nowMS)
            accountedThroughMS = max(accountedThroughMS, nowMS)
        }
        return cloudPCM == nil && minimumReplayFrameFloor == capturedFrames
    }

    /// Tear down any active local engine/lease, purge all pre-resume restricted audio frames (M33),
    /// install a fresh cloud `SpeechLease` + `SpeechSessionConfig`, and restart `DashScopeRecognition`
    /// (recovering cleanly even from `local_asr_unavailable` paused state).
    @discardableResult
    public func resumeCloudAfterLocalOnly(
        _ fresh: SpeechSessionConfig,
        lease newLease: SpeechLease,
        authorizationGeneration: Int? = nil,
        restoredAt: Double = Date().timeIntervalSince1970,
        handshakeTimeout: Duration = .seconds(5),
        deferUploadRelease: Bool = false
    ) async -> (bufferCleared: Bool, cloudResumed: Bool) {
        guard !stopping,
              !awaitingDevice,
              newLease.isValid,
              !fresh.provider.isEmpty,
              fresh.provider != "qwen_local",
              fresh.provider != "apple_local",
              fresh.provider != "local_asr_unavailable" else {
            let cleared = purgePreResumeBuffers(liftLocalOnlyFence: false)
            let stopped = blockCloudImmediately()
            return (cleared && stopped.bufferCleared, false)
        }
        // 1. Stop any running local Qwen/Apple session and release Qwen lease before switching back to cloud.
        invalidate()
        // 2. Purge all pre-resume/restricted frames and advance replay floor to `capturedFrames` (0 historical leak).
        let cleared = purgePreResumeBuffers(liftLocalOnlyFence: true)
        updateAuthorizationGeneration(authorizationGeneration, boundaryWallTime: restoredAt, localOnlyActive: false)
        // 3. Install fresh cloud configuration & lease and await genuine `task-started` confirmation with `holdAudioUpload: true`.
        isQwenRequested = false
        qwenDegraded = false
        speech = fresh
        lease = newLease
        provider = fresh.provider
        pausedCode = nil
        retryAttempts = 0
        resumingCloudHandshake = true
        defer { resumingCloudHandshake = false }

        startCloud(fresh, deadline: clock.now.advanced(by: handshakeTimeout), holdAudioUpload: true)
        guard let session = cloud,
              !localOnlyEnforced,
              !stopping,
              !awaitingDevice,
              pausedCode == nil,
              newLease.isValid else {
            let rollback = blockCloudImmediately()
            invalidate()
            provider = "local_asr_unavailable"
            speech = nil
            if !stopping, pausedCode == nil {
                pause(code: "local_asr_unavailable", detail: "云转写恢复失败，继续保持仅本机保护。")
            }
            return (cleared && rollback.bufferCleared, false)
        }

        let startedOK = await session.waitForTaskStarted()
        let resumed = startedOK
            && cloud === session
            && session.hasTaskStarted
            && !localOnlyEnforced
            && !stopping
            && !awaitingDevice
            && pausedCode == nil
            && newLease.isValid
        if !resumed {
            let rollback = blockCloudImmediately()
            invalidate()
            provider = "local_asr_unavailable"
            speech = nil
            if !stopping, pausedCode == nil {
                pause(code: "local_asr_unavailable", detail: "云转写恢复握手未确认，继续保持仅本机保护。")
            }
            return (cleared && rollback.bufferCleared, false)
        }
        if !deferUploadRelease {
            let postCleared = purgePreResumeBuffers(liftLocalOnlyFence: true)
            releaseDeferredCloudUploadHold()
            return (cleared && postCleared, true)
        }
        return (cleared, true)
    }

    func releaseDeferredCloudUploadHold() {
        guard !localOnlyEnforced, !stopping, !awaitingDevice, pausedCode == nil, lease?.isValid == true else { return }
        cloud?.releaseAudioUploadHold()
    }

    /// Synchronously stop any active or connecting cloud stream and clear all unsent cloud PCM buffers.
    @discardableResult
    public func blockCloudImmediately() -> (cloudStopped: Bool, bufferCleared: Bool) {
        localOnlyEnforced = true
        transcriptRestrictedToLocalOnly = true
        currentAuthGeneration = 0
        if let ep = config.captureEpoch {
            Self.markEpochLocalOnly(meetingID: config.meetingID, captureEpoch: ep)
        }
        lease?.removeHandler(recoveryLeaseHandler)
        recoveryLeaseHandler = nil
        lease = nil
        let preservedHotwords = speech?.hotwords ?? []
        let preservedFallback = speech?.fallbackToApple ?? true
        let preservedRevision = speech?.revision ?? 0
        let hadNonLocalSpeech: Bool = {
            if let sp = speech {
                return sp.provider != "qwen_local" && sp.provider != "apple_local"
            }
            return false
        }()
        if hadNonLocalSpeech {
            // Wipe cloud endpoint and API key from memory immediately.
            speech = SpeechSessionConfig(
                provider: "apple_local",
                fallbackToApple: preservedFallback,
                revision: preservedRevision,
                hotwords: preservedHotwords
            )
        }
        let isCloudOrPendingRetry = cloud != nil
            || cloudPCM != nil
            || hadNonLocalSpeech
            || (provider != "qwen_local" && provider != "apple_local" && provider != "local_asr_unavailable")
            || (connecting != nil && !isQwenRequested && provider != "apple_local")
        if isCloudOrPendingRetry {
            let cloudStop = cloud?.stopCloudImmediately() ?? (cloudStopped: true, bufferCleared: true)
            _ = try? cloudPCM?.drain()
            cloudPCM = nil
            invalidate(cancelSession: false)
            return (
                cloudStopped: cloud == nil && connecting == nil && cloudStop.cloudStopped,
                bufferCleared: cloudPCM == nil && cloudStop.bufferCleared
            )
        }
        return (cloudStopped: cloud == nil, bufferCleared: cloudPCM == nil)
    }

    /// Execute immediate cloud teardown + buffer clear, then perform same-session local ASR hot-takeover
    /// (`qwen_local` preferred -> `apple_local` fallback -> `local_asr_unavailable` with recording preserved).
    public func switchToLocalOnly(hooks: LocalHotTakeoverHooks = .init()) async -> LocalOnlySwitchReceipt {
        let rawImmediate = blockCloudImmediately()
        let streamSource = config.sources.first ?? .system
        let immediate = hooks.simulatedTrackStopOverrideForTesting?(streamSource) ?? rawImmediate
        let epoch = config.captureEpoch ?? ""
        if stopping {
            clearTail()
            return LocalOnlySwitchReceipt(
                meetingID: config.meetingID,
                captureEpoch: epoch,
                cloudStopped: immediate.cloudStopped && cloud == nil,
                bufferCleared: immediate.bufferCleared && cloudPCM == nil && activeTailBufferCountForTesting == 0,
                fallbackProvider: "local_asr_unavailable"
            )
        }

        // If already running healthy on a local engine (qwen_local ready/connecting, or apple_local already ready),
        // keep it uninterrupted without leaking or duplicating leases.
        let healthyQwen = (provider == "qwen_local" && !qwenDegraded && (ready || connecting != nil))
        let healthyApple = (provider == "apple_local" && ready)
        if (healthyQwen || healthyApple), pausedCode == nil, cloud == nil {
            return LocalOnlySwitchReceipt(
                meetingID: config.meetingID,
                captureEpoch: epoch,
                cloudStopped: immediate.cloudStopped && cloud == nil,
                bufferCleared: immediate.bufferCleared && cloudPCM == nil,
                fallbackProvider: provider
            )
        }

        pausedCode = nil
        let mergedHotwords = hooks.hotwords.isEmpty ? (speech?.hotwords ?? []) : hooks.hotwords
        let allowApple = (hooks.allowAppleFallback ?? speech?.fallbackToApple ?? true)
            && hooks.preferredLocalProvider != "none"
        let revision = speech?.revision ?? 0
        let locale = config.locale

        // 1. Prefer ready on-device Qwen3-ASR unless caller explicitly pinned apple_local / none.
        if hooks.preferredLocalProvider != "apple_local" && hooks.preferredLocalProvider != "none" {
            let qwenReady = await hooks.resolveQwenReady()
            if stopping {
                invalidate()
                clearTail()
                return LocalOnlySwitchReceipt(
                    meetingID: config.meetingID, captureEpoch: epoch,
                    cloudStopped: immediate.cloudStopped && cloud == nil,
                    bufferCleared: immediate.bufferCleared && cloudPCM == nil,
                    fallbackProvider: "local_asr_unavailable"
                )
            }
            if qwenReady {
                let activated = await activateQwenHotTakeover(
                    locale: locale,
                    hotwords: mergedHotwords,
                    allowAppleFallback: allowApple,
                    revision: revision,
                    hooks: hooks
                )
                if activated {
                    return LocalOnlySwitchReceipt(
                        meetingID: config.meetingID,
                        captureEpoch: epoch,
                        cloudStopped: immediate.cloudStopped && cloud == nil && localOnlyEnforced,
                        bufferCleared: immediate.bufferCleared && cloudPCM == nil,
                        fallbackProvider: "qwen_local"
                    )
                }
            }
        }

        // 2. Conditional fallback to Apple SpeechTranscriber on-device.
        if allowApple, !stopping {
            let appleStatus = await hooks.resolveAppleStatus(locale: locale)
            if appleStatus != "installed" {
                onModelStatus(appleStatus)
            } else if !stopping {
                let activated = await activateAppleHotTakeover(locale: locale, revision: revision)
                if activated {
                    return LocalOnlySwitchReceipt(
                        meetingID: config.meetingID,
                        captureEpoch: epoch,
                        cloudStopped: immediate.cloudStopped && cloud == nil && localOnlyEnforced,
                        bufferCleared: immediate.bufferCleared && cloudPCM == nil,
                        fallbackProvider: "apple_local"
                    )
                }
            }
        }

        // 3. No local ASR engine available: release any partial tasks/leases, keep local recording running,
        //    pause ASR explicitly, never resume upload.
        invalidate()
        speech = nil
        isQwenRequested = false
        provider = "local_asr_unavailable"
        pause(code: "local_asr_unavailable", detail: "云转写已停，本机转写暂不可用。")
        return LocalOnlySwitchReceipt(
            meetingID: config.meetingID,
            captureEpoch: epoch,
            cloudStopped: immediate.cloudStopped && cloud == nil && localOnlyEnforced,
            bufferCleared: immediate.bufferCleared && cloudPCM == nil && activeTailBufferCountForTesting == 0,
            fallbackProvider: "local_asr_unavailable"
        )
    }

    private func activateQwenHotTakeover(
        locale: String,
        hotwords: [String],
        allowAppleFallback: Bool,
        revision: Int,
        hooks: LocalHotTakeoverHooks
    ) async -> Bool {
        guard !stopping else { return false }
        invalidate()
        isQwenRequested = true
        qwenDegraded = false
        provider = "qwen_local"
        speech = SpeechSessionConfig.localQwen(
            hotwords: hotwords,
            fallbackToApple: allowAppleFallback,
            revision: revision
        )
        let token = generation
        onEvent("asr.status", "qwen_local", "connecting", nil, "正在切换至本机高精度转写…", nil)
        let leaseID = await hooks.resolveAcquireQwenLease()
        guard !stopping, generation == token else {
            if let release = hooks.releaseQwenLease {
                await release(leaseID)
            } else {
                await QwenASRClient.shared.releaseLiveSessionLease(leaseID)
            }
            return false
        }
        qwenLiveLease = leaseID
        customReleaseQwenLease = hooks.releaseQwenLease
        installMemoryPressureMonitor()
        if !hooks.suppressDefaultWarmup {
            if let warmup = hooks.warmupQwen {
                Task.detached { await warmup() }
            } else {
                Task.detached { try? await QwenASRClient.shared.warmup() }
            }
        }

        let appleStatus = await hooks.resolveAppleStatus(locale: locale)
        guard !stopping, generation == token else {
            releaseCurrentQwenLeaseIfNeeded()
            return false
        }
        if appleStatus == "installed" {
            do {
                let recognition = try await LocalRecognition.start(locale: locale, fastResults: true)
                guard !stopping, generation == token else {
                    await recognition.cancel()
                    releaseCurrentQwenLeaseIfNeeded()
                    return false
                }
                connecting = nil
                apple = recognition
                qwenDualPassActive = true
                qwenStandaloneVAD = false
                qwenPCM = SpeechPCM()
                becomeReady(replaySeconds: 8.0, state: "running", detail: "已切换至仅本机（Qwen3-ASR 实时精修）。")
                results = Task { [weak self] in
                    do {
                        for try await piece in recognition.results {
                            guard let self, !Task.isCancelled, self.generation == token else { return }
                            for change in try self.reducer.apply(piece) { self.emit(change) }
                        }
                        if let self, self.generation == token, !self.stopping {
                            self.appleFailed(code: "speech_inactive", detail: "Apple 流式预览已停止。")
                        }
                    } catch {
                        guard let self, self.generation == token else { return }
                        self.appleFailed(code: "speech_recognition_failed", detail: "Apple 流式预览返回错误。")
                    }
                }
                return true
            } catch {
                guard !stopping, generation == token else {
                    releaseCurrentQwenLeaseIfNeeded()
                    return false
                }
                // Fall through cleanly to standalone Qwen VAD mode.
            }
        }
        beginStandaloneQwen()
        return true
    }

    private func activateAppleHotTakeover(locale: String, revision: Int) async -> Bool {
        guard !stopping else { return false }
        invalidate()
        isQwenRequested = false
        provider = "apple_local"
        speech = SpeechSessionConfig(provider: "apple_local", fallbackToApple: true, revision: revision)
        let token = generation
        onEvent("asr.status", "apple_local", "connecting", nil, "正在切换至 Apple 本机转写…", nil)
        do {
            let recognition = try await LocalRecognition.start(locale: locale)
            guard !stopping, generation == token else {
                await recognition.cancel()
                return false
            }
            connecting = nil
            apple = recognition
            becomeReady(replaySeconds: 8.0, state: "degraded", detail: "已切换至仅本机（Apple 中文识别）。")
            results = Task { [weak self] in
                do {
                    for try await piece in recognition.results {
                        guard let self, !Task.isCancelled, self.generation == token else { return }
                        for change in try self.reducer.apply(piece) { self.emit(change) }
                    }
                    if let self, self.generation == token, !self.stopping {
                        self.appleFailed(code: "speech_inactive", detail: "Apple 中文识别已停止。")
                    }
                } catch {
                    guard let self, self.generation == token else { return }
                    self.appleFailed(code: "speech_recognition_failed", detail: "Apple 中文识别返回错误。")
                }
            }
            return true
        } catch {
            return false
        }
    }

    func beginStandaloneQwen() {
        connecting = nil
        qwenDualPassActive = false
        qwenStandaloneVAD = true
        qwenPCM = SpeechPCM()
        becomeReady(replaySeconds: 8.0, state: "running",
                    detail: "未启用 Apple 流式预览，已使用 Qwen3-ASR 本机句末直出模式。")
    }

    private func installMemoryPressureMonitor() {
        memoryPressureSource?.cancel()
        let source = DispatchSource.makeMemoryPressureSource(eventMask: [.critical], queue: .main)
        source.setEventHandler { [weak self] in
            Task { @MainActor [weak self] in
                self?.handleCriticalMemoryPressure()
            }
        }
        source.resume()
        memoryPressureSource = source
    }

    private func handleCriticalMemoryPressure() {
        guard isQwenRequested, !qwenDegraded else { return }
        qwenDegraded = true
        memoryPressureSource?.cancel()
        memoryPressureSource = nil
        cancelRemainingQwenTasks(gapCode: "memory_pressure")
        let oldLease = qwenLiveLease
        let customRelease = customReleaseQwenLease
        qwenLiveLease = nil
        customReleaseQwenLease = nil
        Task {
            await QwenASRClient.shared.terminateImmediatelyForMemoryPressure()
            if let oldLease {
                if let customRelease { await customRelease(oldLease) }
                else { await QwenASRClient.shared.releaseLiveSessionLease(oldLease) }
            }
        }
        if qwenDualPassActive, apple != nil {
            qwenDualPassActive = false
            qwenPCM = nil
            qwenRing.reset()
            provider = "apple_local"
            onEvent("asr.status", "apple_local", "degraded", "memory_pressure",
                    "系统内存紧张，已自动切回 Apple 中文识别，录音不受影响。", nil)
        } else {
            qwenStandaloneVAD = false
            qwenPCM = nil
            qwenRing.reset()
            invalidate()
            pause(code: "memory_pressure", detail: "系统内存严重不足，已释放本机高精度模型，录音继续保存。")
        }
    }

    private func becomeReady(replaySeconds: Double, state: String, detail: String? = nil) {
        let replayFloor = max(confirmedThroughMS, accountedThroughMS)
        let retainedStart = max(0, capturedFrames - Int(replaySeconds * captureRate))
        let floorFrame = Int((Double(replayFloor) * captureRate / 1000).rounded(.up))
        nextFrame = min(capturedFrames, max(floorFrame, retainedStart, firstTailStart ?? 0, minimumReplayFrameFloor))
        nextTailIndex = seekTailIndex(forFrame: nextFrame)
        generationOriginMS = milliseconds(nextFrame)
        qwenRing.reset()
        vadSpeechStartSample = nil
        vadVoicedSamples = 0
        vadSilenceSamples = 0
        gap(from: replayFloor, to: generationOriginMS, code: "speech_replay_window")
        ready = true
        onEvent("asr.status", provider, state, nil, detail, nil)
        schedulePump()
    }

    private func schedulePump() {
        guard ready, nextFrame < capturedFrames, pump == nil, !drainingPump else { return }
        let token = generation
        if !drainPumpBatch(token: token, limit: Self.pumpBatchLimit) {
            return
        }
        guard generation == token, ready, nextFrame < capturedFrames else { return }
        pump = Task { [weak self] in
            defer {
                if let self, self.generation == token { self.pump = nil }
            }
            while !Task.isCancelled, let self, self.generation == token, self.nextFrame < self.capturedFrames {
                await Task.yield()
                guard !Task.isCancelled, self.generation == token, self.ready else { break }
                if !self.drainPumpBatch(token: token, limit: Self.pumpBatchLimit) {
                    return
                }
                if let deadline = self.finishDeadline, self.clock.now >= deadline { break }
            }
        }
    }

    private func drainPumpBatch(token: Int, limit: Int) -> Bool {
        drainingPump = true
        defer { drainingPump = false }
        var sent = 0
        while sent < limit, generation == token, ready, nextFrame < capturedFrames {
            if let deadline = finishDeadline, clock.now >= deadline { return false }
            do {
                try sendNext()
            } catch {
                // Lease expiration can synchronously invalidate this generation.
                guard generation == token else { return false }
                if let cloud {
                    let failure = (error as? CloudSpeechError) ?? .invalidAudio
                    cloudFailed(failure, retryAfter: cloud.retryAfterSeconds)
                } else {
                    appleFailed(code: "speech_input_failed", detail: "无法向 Apple 中文识别传入录音。")
                }
                return false
            }
            sent += 1
        }
        return generation == token && ready
    }

    private func sendNext() throws {
        let earliest = max(0, capturedFrames - Int(10 * captureRate))
        guard nextFrame >= earliest else {
            throw CloudSpeechError.inputOverflow
        }
        if nextTailIndex < tailHead {
            nextTailIndex = tailHead
        }
        while nextTailIndex < tail.count, let candidate = tail[nextTailIndex], candidate.end <= nextFrame {
            nextTailIndex += 1
        }
        guard nextTailIndex < tail.count, let input = tail[nextTailIndex], input.start <= nextFrame else {
            throw CloudSpeechError.inputOverflow
        }
        let offset = nextFrame - input.start
        let buffer = try suffix(input.buffer, after: offset)
        if let cloud, let cloudPCM {
            guard !localOnlyEnforced else { throw CloudSpeechError.authorizationEnded }
            let samples = try cloudPCM.samples(buffer)
            if !samples.isEmpty { try cloud.append(SpeechPCM.bytes(samples)) }
        } else if let apple {
            if qwenDualPassActive, !qwenDegraded, let qwenPCM {
                let samples16k = try qwenPCM.samples(buffer)
                if !samples16k.isEmpty { qwenRing.append(samples16k) }
            }
            guard let audio = applePCM.convert(buffer, to: apple.format, allowEmpty: true) else {
                throw AudioCoreError.conversionFailed
            }
            if audio.frameLength > 0 {
                try apple.append(audio)
                scheduleAppleFinalize(apple, length: Double(audio.frameLength) / audio.format.sampleRate, voiced: input.voiced)
            }
        } else if qwenStandaloneVAD, !qwenDegraded, let qwenPCM {
            let samples16k = try qwenPCM.samples(buffer)
            if !samples16k.isEmpty {
                qwenRing.append(samples16k)
                observeStandaloneVAD(samples16k, hardwareVoiced: input.voiced)
            }
        }
        nextFrame = input.end
        nextTailIndex += 1
    }

    private func suffix(_ buffer: AVAudioPCMBuffer, after offset: Int) throws -> AVAudioPCMBuffer {
        guard offset > 0 else { return buffer }
        let count = buffer.frameLength - AVAudioFrameCount(offset)
        guard let result = AVAudioPCMBuffer(pcmFormat: buffer.format, frameCapacity: count) else {
            throw AudioCoreError.conversionFailed
        }
        result.frameLength = count
        let stride = Int(buffer.format.streamDescription.pointee.mBytesPerFrame)
        let inputs = UnsafeMutableAudioBufferListPointer(buffer.mutableAudioBufferList)
        let outputs = UnsafeMutableAudioBufferListPointer(result.mutableAudioBufferList)
        for (input, output) in zip(inputs, outputs) {
            guard let source = input.mData, let target = output.mData else { throw AudioCoreError.conversionFailed }
            memcpy(target, source.advanced(by: offset * stride), Int(count) * stride)
        }
        return result
    }

    private func scheduleAppleFinalize(_ apple: LocalRecognition, length: Double, voiced: Bool) {
        appendedSeconds += length
        if voiced {
            if speechStartedAt == nil { speechStartedAt = appendedSeconds - length }
            voiceSeconds += length
            silenceSeconds = 0
        } else { silenceSeconds += length }
        guard !stopping, finalize == nil, voiceSeconds >= 0.25, let speechStartedAt else { return }
        // Leading silence never consumes the timeout for the next utterance.
        let elapsed = appendedSeconds - speechStartedAt
        if qwenDualPassActive && !qwenDegraded {
            guard QwenASRClient.shouldFinalizeDualPassUtterance(
                latestText: latestAppleText,
                elapsed: elapsed,
                silenceSeconds: silenceSeconds
            ) else { return }
        } else {
            let hasSentencePunctuation = latestAppleText.last.map { "。！？；.!?;".contains($0) } ?? false
            let pauseThreshold = hasSentencePunctuation ? Self.punctuationPauseSeconds : Self.speechPauseSeconds
            let reachedPause = silenceSeconds >= pauseThreshold && elapsed >= 1.5
            let reachedLimit = elapsed >= Self.maximumUnfinalizedSeconds
            guard reachedPause || reachedLimit else { return }
        }
        self.speechStartedAt = nil
        voiceSeconds = 0
        silenceSeconds = 0
        let boundary = appendedSeconds
        let token = generation
        finalize = Task { [weak self] in
            do { try await apple.finalize(through: boundary) }
            catch {
                if let self, self.generation == token, !self.stopping {
                    self.appleFailed(code: "speech_finalization_failed", detail: "Apple 中文识别无法定稿。")
                }
            }
            if let self, self.generation == token { self.finalize = nil }
        }
    }

    private func emit(_ change: TranscriptChange) {
        let fullID = "asr\(generation)-\(change.segmentID)"
        if refinedQwenSegments.contains(fullID), change.type != "transcript.retracted" {
            return
        }
        let isDualPassFinal = qwenDualPassActive && !qwenDegraded && change.type == "transcript.final"
        let pass1Code: String? = isDualPassFinal ? "pending_refinement" : change.code
        let value = TranscriptChange(type: change.type, segmentID: fullID,
                                     revision: change.revision, supersedesRevision: change.supersedesRevision,
                                     text: String(String.UnicodeScalarView(change.text.unicodeScalars.prefix(4500))),
                                     startMS: generationOriginMS + change.startMS,
                                     endMS: min(milliseconds(capturedFrames), generationOriginMS + change.endMS),
                                     code: pass1Code)
        guard value.startMS <= value.endMS else { return }
        if provider == "apple_local" || qwenDualPassActive {
            if value.type == "transcript.interim" {
                latestAppleText = value.text
            }
            if value.type == "transcript.final" || value.type == "transcript.retracted" {
                latestAppleText = ""
            }
        }
        if value.type == "transcript.interim" {
            open[value.segmentID] = value
        } else {
            open.removeValue(forKey: value.segmentID)
            if value.type == "transcript.retracted" {
                pendingQwenSegments.removeValue(forKey: value.segmentID)
                if let oldTaskID = activeQwenTaskIDBySegment.removeValue(forKey: value.segmentID) {
                    activeQwenTasks.removeValue(forKey: oldTaskID)?.cancel()
                }
            }
            if value.type == "transcript.final", value.endMS > confirmedThroughMS {
                confirmedThroughMS = value.endMS
                retryAttempts = 0
            }
        }
        let emitProvider = qwenDualPassActive ? "apple_local" : provider
        let delivered = deliverChange(value, provider: emitProvider)

        if isDualPassFinal {
            scheduleQwenPass2Refinement(pass1: delivered, relativeStartMS: change.startMS, relativeEndMS: change.endMS)
        }
    }

    @discardableResult
    private func deliverChange(_ raw: TranscriptChange, provider outProvider: String) -> TranscriptChange {
        let existing = emittedRevisions[raw.segmentID]
        let prior = existing ?? 0
        let nextRevision = max(raw.revision, prior + 1)
        let supersedes = prior > 0 ? prior : raw.supersedesRevision
        if existing == nil {
            emittedRevisionOrder.append(raw.segmentID)
        }
        emittedRevisions[raw.segmentID] = nextRevision
        if emittedRevisionOrder.count > 1024 {
            let dropCount = 512
            for key in emittedRevisionOrder.prefix(dropCount) where key != raw.segmentID {
                emittedRevisions.removeValue(forKey: key)
            }
            emittedRevisionOrder.removeFirst(min(dropCount, emittedRevisionOrder.count))
            if emittedRevisions[raw.segmentID] == nil {
                emittedRevisions[raw.segmentID] = nextRevision
                emittedRevisionOrder.append(raw.segmentID)
            }
        }
        let adjusted = TranscriptChange(
            type: raw.type,
            segmentID: raw.segmentID,
            revision: nextRevision,
            supersedesRevision: supersedes,
            text: raw.text,
            startMS: raw.startMS,
            endMS: raw.endMS,
            code: raw.code
        )
        onChange(adjusted, outProvider)
        return adjusted
    }

    private func markQwenSegmentRefined(_ segmentID: String) {
        let (inserted, _) = refinedQwenSegments.insert(segmentID)
        if inserted {
            refinedQwenOrder.append(segmentID)
        }
        if refinedQwenOrder.count > 1024 {
            let dropCount = 512
            for key in refinedQwenOrder.prefix(dropCount) where key != segmentID {
                refinedQwenSegments.remove(key)
            }
            refinedQwenOrder.removeFirst(min(dropCount, refinedQwenOrder.count))
            if !refinedQwenSegments.contains(segmentID) {
                refinedQwenSegments.insert(segmentID)
                refinedQwenOrder.append(segmentID)
            }
        }
    }

    private func scheduleQwenPass2Refinement(pass1: TranscriptChange, relativeStartMS: Int, relativeEndMS: Int) {
        if let oldTaskID = activeQwenTaskIDBySegment.removeValue(forKey: pass1.segmentID) {
            activeQwenTasks.removeValue(forKey: oldTaskID)?.cancel()
        }
        let rawSpanMS = relativeEndMS - relativeStartMS
        let coreChars = pass1.text.trimmingCharacters(in: .whitespacesAndNewlines.union(.punctuationCharacters))
        if rawSpanMS < 240 || (rawSpanMS < 420 && coreChars.count <= 1) {
            deliverChange(TranscriptChange(
                type: "transcript.final", segmentID: pass1.segmentID, revision: pass1.revision + 1,
                supersedesRevision: pass1.revision, text: pass1.text, startMS: pass1.startMS,
                endMS: pass1.endMS, code: "fallback_unrefined"
            ), provider: "apple_local")
            return
        }
        let relStart = max(0, relativeStartMS - 150)
        let relEnd = max(relStart + 120, relativeEndMS + 150)
        let earliestRingSample = max(0, qwenRing.totalSamples - qwenRing.capacity)
        guard relStart * 16 >= earliestRingSample,
              let samples = qwenRing.slice(startSample: relStart * 16, endSample: relEnd * 16),
              samples.count >= 1_600 else {
            deliverChange(TranscriptChange(
                type: "transcript.final", segmentID: pass1.segmentID, revision: pass1.revision + 1,
                supersedesRevision: pass1.revision, text: pass1.text, startMS: pass1.startMS,
                endMS: pass1.endMS, code: "fallback_unrefined"
            ), provider: "apple_local")
            return
        }
        let expectedRevision = pass1.revision
        pendingQwenSegments[pass1.segmentID] = pass1
        let hotwords = QwenASRClient.mergedSegmentHotwords(
            base: speech?.hotwords ?? [],
            applePass1Text: pass1.text,
            limit: 40,
            maxUTF8Bytes: 400
        )
        let sliceDurationMS = relEnd - relStart
        let liveMaxTokens = max(48, min(384, Int((Double(sliceDurationMS) / 1000.0 * 14.0).rounded(.up)) + 32))
        let token = generation
        let taskID = UUID()
        let task = Task { @MainActor [weak self, transcribeQwen] in
            defer {
                self?.activeQwenTasks.removeValue(forKey: taskID)
                if self?.activeQwenTaskIDBySegment[pass1.segmentID] == taskID {
                    self?.activeQwenTaskIDBySegment.removeValue(forKey: pass1.segmentID)
                }
            }
            do {
                let responseText = try await QwenTempWAV.withTempWAV(samples) { wavURL in
                    let req = QwenTranscribeRequest(
                        audioURL: wavURL,
                        hotwords: hotwords,
                        referenceText: pass1.text,
                        maxTokens: liveMaxTokens,
                        priority: .liveRefinement,
                        timeoutSeconds: 12.0
                    )
                    try Task.checkCancellation()
                    return try await transcribeQwen(req)
                }
                guard let self, !Task.isCancelled, self.generation == token else { return }
                guard let currentPass1 = self.pendingQwenSegments[pass1.segmentID],
                      currentPass1.revision == expectedRevision else { return }
                self.pendingQwenSegments.removeValue(forKey: pass1.segmentID)
                let trimmed = String(String.UnicodeScalarView(
                    responseText.trimmingCharacters(in: .whitespacesAndNewlines).unicodeScalars.prefix(4500)
                ))
                if Self.isValidQwenRefinement(rawAppleText: currentPass1.text, refinedText: trimmed, durationMS: sliceDurationMS) {
                    self.markQwenSegmentRefined(currentPass1.segmentID)
                    self.deliverChange(TranscriptChange(
                        type: "transcript.final", segmentID: currentPass1.segmentID,
                        revision: currentPass1.revision + 1, supersedesRevision: currentPass1.revision,
                        text: trimmed, startMS: currentPass1.startMS, endMS: currentPass1.endMS,
                        code: "refined"
                    ), provider: "qwen_local")
                } else {
                    self.deliverChange(TranscriptChange(
                        type: "transcript.final", segmentID: currentPass1.segmentID,
                        revision: currentPass1.revision + 1, supersedesRevision: currentPass1.revision,
                        text: currentPass1.text, startMS: currentPass1.startMS, endMS: currentPass1.endMS,
                        code: "fallback_unrefined"
                    ), provider: "apple_local")
                }
            } catch {
                guard let self, self.generation == token else { return }
                if let currentPass1 = self.pendingQwenSegments[pass1.segmentID],
                   currentPass1.revision == expectedRevision {
                    self.pendingQwenSegments.removeValue(forKey: pass1.segmentID)
                    self.deliverChange(TranscriptChange(
                        type: "transcript.final", segmentID: currentPass1.segmentID,
                        revision: currentPass1.revision + 1, supersedesRevision: currentPass1.revision,
                        text: currentPass1.text, startMS: currentPass1.startMS, endMS: currentPass1.endMS,
                        code: "fallback_unrefined"
                    ), provider: "apple_local")
                }
            }
        }
        activeQwenTasks[taskID] = task
        activeQwenTaskIDBySegment[pass1.segmentID] = taskID
    }

    private func observeStandaloneVAD(_ samples: [Int16], hardwareVoiced: Bool) {
        var sumSquares: Double = 0
        for s in samples {
            let norm = Double(s) / 32768.0
            sumSquares += norm * norm
        }
        let rms = sqrt(sumSquares / Double(max(1, samples.count)))
        let voiced = hardwareVoiced || rms >= 0.008
        let endSample = qwenRing.totalSamples
        if voiced {
            if vadSpeechStartSample == nil {
                vadSpeechStartSample = max(0, endSample - samples.count)
            }
            vadVoicedSamples += samples.count
            vadSilenceSamples = 0
        } else if vadSpeechStartSample != nil {
            vadSilenceSamples += samples.count
        }
        if vadVoicedSamples < 4_000 {
            if vadSilenceSamples >= 12_000 {
                vadSpeechStartSample = nil
                vadVoicedSamples = 0
                vadSilenceSamples = 0
            }
            return
        }
        guard !stopping, let startSample = vadSpeechStartSample else { return }
        let totalSpan = endSample - startSample
        let reachedPause = vadSilenceSamples >= 10_400 && totalSpan >= 16_000
        let reachedMax = totalSpan >= 176_000
        guard reachedPause || reachedMax else { return }
        dispatchStandaloneVADUtterance(startSample: startSample, endSample: endSample)
    }

    private func drainQwenInput() throws {
        guard !qwenDegraded, let qwenPCM else { return }
        let tail = try qwenPCM.drain()
        guard !tail.isEmpty else { return }
        qwenRing.append(tail)
        // At stop the resampler can still hold the end of a short utterance.
        // Count voiced samples, but do not age out an already eligible tail.
        if qwenStandaloneVAD, vadVoicedSamples < 2_400 {
            observeStandaloneVAD(tail, hardwareVoiced: false)
        }
    }

    private func flushStandaloneVADIfNeeded() {
        guard qwenStandaloneVAD, !qwenDegraded, let startSample = vadSpeechStartSample, vadVoicedSamples >= 2_400 else {
            vadSpeechStartSample = nil
            vadVoicedSamples = 0
            vadSilenceSamples = 0
            return
        }
        dispatchStandaloneVADUtterance(startSample: startSample, endSample: qwenRing.totalSamples)
    }

    private func dispatchStandaloneVADUtterance(startSample: Int, endSample: Int) {
        vadSpeechStartSample = nil
        vadVoicedSamples = 0
        vadSilenceSamples = 0
        let paddedStart = max(0, startSample - 2_400)
        let earliestSample = max(0, qwenRing.totalSamples - qwenRing.capacity)
        if paddedStart < earliestSample {
            let droppedStartMS = generationOriginMS + Int((Double(paddedStart) * 1000.0 / Double(SpeechPCM.rate)).rounded())
            let retainedStartMS = generationOriginMS + Int((Double(earliestSample) * 1000.0 / Double(SpeechPCM.rate)).rounded())
            gap(from: droppedStartMS, to: retainedStartMS, code: "qwen_vad_ring_evicted")
        }
        let effectiveStart = max(earliestSample, paddedStart)
        guard let samples = qwenRing.slice(startSample: effectiveStart, endSample: endSample),
              samples.count >= 2_400 else { return }
        vadSegmentCounter += 1
        let segID = "asr\(generation)-qvad\(vadSegmentCounter)"
        let absStartMS = generationOriginMS + Int((Double(effectiveStart) * 1000.0 / Double(SpeechPCM.rate)).rounded())
        let absEndMS = min(milliseconds(capturedFrames),
                           generationOriginMS + Int((Double(endSample) * 1000.0 / Double(SpeechPCM.rate)).rounded()))
        guard absStartMS <= absEndMS else { return }
        let hotwords = speech?.hotwords ?? []
        let token = generation
        let taskID = UUID()
        let task = Task { @MainActor [weak self, transcribeQwen] in
            defer {
                self?.activeQwenTasks.removeValue(forKey: taskID)
                self?.standaloneIntervals.removeValue(forKey: taskID)
            }
            do {
                let responseText = try await QwenTempWAV.withTempWAV(samples) { wavURL in
                    let req = QwenTranscribeRequest(
                        audioURL: wavURL,
                        hotwords: hotwords,
                        priority: .liveRefinement,
                        timeoutSeconds: 15.0
                    )
                    try Task.checkCancellation()
                    return try await transcribeQwen(req)
                }
                guard let self, !Task.isCancelled, self.generation == token else { return }
                let trimmed = String(String.UnicodeScalarView(
                    responseText.trimmingCharacters(in: .whitespacesAndNewlines).unicodeScalars.prefix(4500)
                ))
                guard !trimmed.isEmpty, !Self.hasDegenerateRepetition(trimmed) else {
                    if absEndMS > self.accountedThroughMS {
                        self.accountedThroughMS = absEndMS
                    }
                    return
                }
                if absEndMS > self.confirmedThroughMS {
                    self.confirmedThroughMS = absEndMS
                }
                self.deliverChange(TranscriptChange(
                    type: "transcript.final", segmentID: segID, revision: 1, supersedesRevision: nil,
                    text: trimmed, startMS: absStartMS, endMS: absEndMS, code: "refined"
                ), provider: "qwen_local")
            } catch {
                guard let self, !Task.isCancelled, self.generation == token else { return }
                self.gap(from: absStartMS, to: absEndMS, code: "qwen_vad_dropped")
                return
            }
        }
        standaloneIntervals[taskID] = absStartMS...absEndMS
        activeQwenTasks[taskID] = task
    }

    private func flushUnrefinedPendingSegments() {
        guard !pendingQwenSegments.isEmpty else { return }
        let remaining = pendingQwenSegments.values.sorted { $0.startMS < $1.startMS }
        pendingQwenSegments.removeAll()
        for seg in remaining {
            deliverChange(TranscriptChange(
                type: "transcript.final", segmentID: seg.segmentID,
                revision: seg.revision + 1, supersedesRevision: seg.revision,
                text: seg.text, startMS: seg.startMS, endMS: seg.endMS,
                code: "fallback_unrefined"
            ), provider: "apple_local")
        }
    }

    private func cancelRemainingQwenTasks(gapCode: String) {
        for task in activeQwenTasks.values { task.cancel() }
        activeQwenTasks.removeAll()
        activeQwenTaskIDBySegment.removeAll()
        // Standalone recognition has no Apple draft to fall back to. Account for
        // each pending interval even if a later interval has already been confirmed.
        for interval in standaloneIntervals.values.sorted(by: { $0.lowerBound < $1.lowerBound }) {
            gap(from: interval.lowerBound, to: interval.upperBound, code: gapCode)
        }
        standaloneIntervals.removeAll()
        flushUnrefinedPendingSegments()
    }

    private func drainQwenTasks(until deadline: ContinuousClock.Instant) async {
        guard !activeQwenTasks.isEmpty else { return }
        let tailKeep = qwenStandaloneVAD ? 6 : 2
        let trim = Task { await QwenASRClient.shared.trimLiveRefinements(maxTailItems: tailKeep, before: deadline) }
        defer { trim.cancel() }
        // Cancellation of a waiter on Task.value does not end that wait.
        // Observe only this capture's registered work, never join a late IPC response.
        while !activeQwenTasks.isEmpty, clock.now < deadline {
            do { try await clock.sleep(until: min(deadline, clock.now.advanced(by: .milliseconds(20)))) }
            catch { break }
        }
        cancelRemainingQwenTasks(gapCode: "speech_finalization_incomplete")
    }

    static func hasUnconfirmedOpenTail(_ open: [String: TranscriptChange], confirmedThroughMS: Int) -> Bool {
        open.values.contains { change in
            change.endMS > confirmedThroughMS
                || (confirmedThroughMS == 0 && !change.text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
        }
    }

    static func isValidQwenRefinement(rawAppleText: String, refinedText: String, durationMS: Int) -> Bool {
        let trimmed = refinedText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return false }
        let seconds = max(0.5, Double(max(1, durationMS)) / 1000.0)
        let maxAllowedChars = max(rawAppleText.count * 3 + 16, Int((seconds * 15.0).rounded(.up)) + 24)
        if trimmed.count > maxAllowedChars { return false }
        if hasDegenerateRepetition(trimmed) && !hasDegenerateRepetition(rawAppleText) {
            return false
        }
        return true
    }

    static func hasDegenerateRepetition(_ text: String) -> Bool {
        let chars = Array(text)
        guard chars.count >= 14 else { return false }
        var singleRun = 1
        for i in 1..<chars.count {
            if chars[i] == chars[i - 1] {
                singleRun += 1
                if singleRun >= 8 { return true }
            } else {
                singleRun = 1
            }
        }
        for unitLen in 2...6 {
            guard chars.count >= unitLen * 5 else { continue }
            var consecutiveMatches = 1
            var idx = unitLen
            while idx + unitLen <= chars.count {
                if chars[idx..<(idx + unitLen)] == chars[(idx - unitLen)..<idx] {
                    consecutiveMatches += 1
                    if consecutiveMatches >= 5 { return true }
                    idx += unitLen
                } else {
                    consecutiveMatches = 1
                    idx += 1
                }
            }
        }
        return false
    }

    private func report(_ error: CloudSpeechError) {
        onEvent("asr.error", provider, nil, error.code, error.localizedDescription, nil)
    }

    private func appleFailed(code: String, detail: String) {
        onEvent("asr.error", provider, nil, code, detail, nil)
        invalidate()
        pause(code: code, detail: detail)
    }

    private func invalidate(cancelSession: Bool = true) {
        generation += 1
        ready = false
        connecting?.cancel(); connecting = nil
        lease?.removeHandler(recoveryLeaseHandler)
        recoveryLeaseHandler = nil
        pump?.cancel(); pump = nil
        results?.cancel(); results = nil
        finalize?.cancel(); finalize = nil
        memoryPressureSource?.cancel(); memoryPressureSource = nil
        cancelRemainingQwenTasks(gapCode: "speech_finalization_interrupted")
        if let leaseID = qwenLiveLease {
            let customRelease = customReleaseQwenLease
            qwenLiveLease = nil
            customReleaseQwenLease = nil
            Task {
                if let customRelease { await customRelease(leaseID) }
                else { await QwenASRClient.shared.releaseLiveSessionLease(leaseID) }
            }
        }
        let retractProvider = qwenDualPassActive ? "apple_local" : provider
        for change in open.values.sorted(by: { $0.startMS < $1.startMS }) {
            deliverChange(TranscriptChange(type: "transcript.retracted", segmentID: change.segmentID,
                                           revision: change.revision + 1, supersedesRevision: change.revision,
                                           text: "", startMS: change.startMS, endMS: change.endMS), provider: retractProvider)
        }
        open.removeAll()
        if cancelSession {
            cloud?.cancel()
            if let apple { Task { await apple.cancel() } }
        }
        cloud = nil
        cloudPCM = nil
        apple = nil
        qwenPCM = nil
        qwenDualPassActive = false
        qwenStandaloneVAD = false
        qwenRing.reset()
    }

    private func pause(code: String, detail: String? = nil) {
        guard pausedCode == nil else { return }
        pausedCode = code
        clearTail()
        let message = "转写暂停，录音继续。"
        onEvent("asr.status", provider, "paused", code, detail.map { message + $0 } ?? message, nil)
    }

    func pauseForDeliveryBacklog() {
        guard pausedCode == nil else { return }
        invalidate()
        pause(code: "delivery_backlog")
    }

    private var awaitingDevice = false

    func replaceCloudGrant(_ fresh: SpeechSessionConfig, lease newLease: SpeechLease) {
        guard !stopping, lease != nil, newLease.isValid else { return }
        invalidate()
        clearTail()
        nextFrame = capturedFrames
        accountedThroughMS = max(accountedThroughMS, milliseconds(capturedFrames))
        speech = fresh
        lease = newLease
        provider = fresh.provider
        pausedCode = nil
        retryAttempts = 0
        if !awaitingDevice { start() }
    }

    func interruptForDeviceChange() {
        guard !stopping, pausedCode == nil else { return }
        invalidate()
        clearTail()
        reducer = TranscriptReducer()
        applePCM = PCMConverter()
        appendedSeconds = 0; speechStartedAt = nil
        voiceSeconds = 0; silenceSeconds = 0; latestAppleText = ""
        awaitingDevice = true
    }

    func resumeAfterDeviceChange(skipping frames: Int, rate: Double) {
        captureRate = rate
        advanceTimelineWithoutSending(frames: frames)
        nextFrame = capturedFrames
        generationOriginMS = milliseconds(nextFrame)
        guard awaitingDevice, !stopping, pausedCode == nil else { return }
        awaitingDevice = false
        if let lease, !lease.isValid {
            pause(code: "source_changed")
            return
        }
        start()
    }

    func prepareToStop() { stopping = true }

    func finish(graceful: Bool, deadline: ContinuousClock.Instant) async {
        prepareToStop()
        finishDeadline = deadline
        if graceful {
            // Allow a connection already in progress to finish opening within
            // this stop. No new connection is started during shutdown.
            while !ready, pausedCode == nil, clock.now < deadline,
                  cloud != nil || ((provider == "apple_local" || isQwenRequested) && connecting != nil) {
                do { try await clock.sleep(until: min(deadline, clock.now.advanced(by: .milliseconds(20)))) }
                catch { break }
            }
        }
        var failureCode = pausedCode
        var completed = false
        if graceful && failureCode == nil && ready {
            await pump?.value
            if nextFrame < capturedFrames || clock.now >= deadline {
                failureCode = pausedCode ?? CloudSpeechError.timeout.code
            } else if let cloud, let cloudPCM {
                do {
                    let remaining = try cloudPCM.drain()
                    if !remaining.isEmpty { try cloud.append(SpeechPCM.bytes(remaining)) }
                    try await cloud.finish(until: deadline)
                    completed = true
                } catch { failureCode = CloudSpeechError.openNetwork(error).code }
            } else if let apple {
                if qwenDualPassActive {
                    do { try drainQwenInput() }
                    catch { failureCode = "speech_finalization_incomplete" }
                }
                do { try applePCM.drain { try apple.append($0) } }
                catch { failureCode = "speech_input_failed" }
                // Finalize the audio already accepted even if the last append failed.
                // Stale interim drafts strictly before confirmedThroughMS were already
                // superseded by later finalized speech and will be retracted on teardown;
                // only an unconfirmed tail beyond confirmedThroughMS indicates a stop gap.
                let appleFinished = await finishApple(apple, deadline: deadline)
                completed = appleFinished
                    && !Self.hasUnconfirmedOpenTail(open, confirmedThroughMS: confirmedThroughMS)
                    && pausedCode == nil
                    && failureCode == nil
                if !completed { failureCode = pausedCode ?? failureCode ?? "speech_finalization_incomplete" }
                if isQwenRequested && !qwenDegraded {
                    await drainQwenTasks(until: deadline)
                }
            } else if qwenStandaloneVAD {
                do { try drainQwenInput() }
                catch { failureCode = "speech_finalization_incomplete" }
                flushStandaloneVADIfNeeded()
                if !qwenDegraded {
                    await drainQwenTasks(until: deadline)
                }
                completed = pausedCode == nil && failureCode == nil
            }
        }
        if !completed {
            gap(from: max(confirmedThroughMS, accountedThroughMS), to: milliseconds(capturedFrames),
                code: failureCode ?? "speech_finalization_interrupted")
        }
        // invalidate also releases this capture's model lease asynchronously:
        // parking an idle worker is not part of committing the local recording.
        invalidate(cancelSession: !completed)
        clearTail()
        Self.activeRecognizers.removeValue(forKey: ObjectIdentifier(self))
    }

    private func finishApple(_ apple: LocalRecognition, deadline: ContinuousClock.Instant) async -> Bool {
        let (completion, signal) = AsyncStream.makeStream(of: Bool.self, bufferingPolicy: .bufferingOldest(1))
        let reader = results
        let worker = Task {
            do {
                try await apple.finish()
                await reader?.value
                signal.yield(true)
            } catch { signal.yield(false) }
        }
        let timer = Task { [clock] in
            do { try await clock.sleep(until: deadline) } catch { return }
            signal.yield(false)
        }
        var iterator = completion.makeAsyncIterator()
        let complete = await iterator.next() ?? false
        timer.cancel()
        worker.cancel()
        signal.finish()
        return complete
    }

    private func milliseconds(_ frames: Int) -> Int {
        captureRate > 0 ? Int((Double(frames) * 1000 / captureRate).rounded()) : 0
    }

    private func gap(from start: Int, to end: Int, code: String) {
        guard end > start else { return }
        accountedThroughMS = max(accountedThroughMS, end)
        onEvent("asr.gap", provider, nil, code, nil, start...end)
    }
}
