import AppKit
import AudioCore
import AVFoundation
import CryptoKit
import Darwin
import Foundation
import UniformTypeIdentifiers
import WebKit

private struct DesktopError: LocalizedError {
    let message: String
    var errorDescription: String? { message }
}

/// Release builds have no QA activation. The ID check in main also
/// rejects an accidental release binary copied into a QA wrapper.
private struct SpeakerQAWorkspace {
    static let identifier = "dev.vera.speaker-qa"
    let root: URL
    let cleanupOnly: Bool
    var state: URL { root.appendingPathComponent("state", isDirectory:true) }
    var output: URL { root.appendingPathComponent("meetings", isDirectory:true) }

    #if VERA_SPEAKER_QA
    static func validated(root path: String?, revision: String?, cleanupOnly: Bool) throws -> SpeakerQAWorkspace {
        let message = DesktopError(message:"无效的 Vera 隔离验收工作区。")
        let prefix = "/private/tmp/vera-speaker-app-qa-"
        guard let path, path.hasPrefix(prefix), path.utf8.count < 220,
              let revision, revision.count == 40,
              revision.utf8.allSatisfy({ byte in (48...57).contains(byte) || (97...102).contains(byte) }) else { throw message }
        let suffix = path.utf8.dropFirst(prefix.utf8.count)
        guard !suffix.isEmpty, suffix.allSatisfy({ byte in
            (48...57).contains(byte) || (65...90).contains(byte) || (97...122).contains(byte) || byte == 45
        }) else { throw message }
        let flags = O_RDONLY | O_CLOEXEC | O_DIRECTORY | O_NOFOLLOW
        func guardedDirectory(_ fd: Int32) -> Bool {
            var info = stat()
            return fd >= 0 && fstat(fd, &info) == 0 && info.st_mode & S_IFMT == S_IFDIR
                && info.st_mode & 0o777 == 0o700 && info.st_uid == geteuid()
        }
        let directory = open(path, flags)
        guard directory >= 0 else { throw message }
        defer { close(directory) }
        guard guardedDirectory(directory) else { throw message }
        for entry in ["state", "meetings", "home", "tmp"] {
            let fd = openat(directory, entry, flags)
            guard fd >= 0 else { throw message }
            defer { close(fd) }
            guard guardedDirectory(fd) else { throw message }
            if entry == "state" {
                var config = stat()
                guard fstatat(fd, "workbench.env", &config, AT_SYMLINK_NOFOLLOW) != 0, errno == ENOENT else { throw message }
            }
        }
        let marker = openat(directory, ".vera-speaker-qa-v1", O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK)
        guard marker >= 0 else { throw message }
        defer { close(marker) }
        var info = stat()
        guard fstat(marker, &info) == 0, info.st_mode & S_IFMT == S_IFREG,
              info.st_mode & 0o777 == 0o600, info.st_nlink == 1, info.st_uid == geteuid(),
              info.st_size == 41,
              try FileHandle(fileDescriptor:marker, closeOnDealloc:false).read(upToCount:42) == Data((revision + "\n").utf8) else {
            throw message
        }
        // No previously seeded payload can contain links, devices or hard
        // links into other state. The workspace and wrapper are user-owned
        // trusted test fixtures, not a sandbox for an adversarial same UID.
        let root = URL(fileURLWithPath:path,isDirectory:true)
        let keys: [URLResourceKey] = [.isSymbolicLinkKey,.isRegularFileKey,.isDirectoryKey]
        var walkFailed = false
        guard let tree = FileManager.default.enumerator(at:root, includingPropertiesForKeys:keys,
                                                       errorHandler:{ _,_ in walkFailed = true; return false }) else {
            throw message
        }
        var count = 0
        for case let url as URL in tree {
            count += 1
            var item = stat()
            guard count <= 1024, lstat(url.path, &item) == 0, item.st_uid == geteuid(),
                  item.st_mode & 0o022 == 0,
                  item.st_mode & S_IFMT == S_IFDIR ||
                  item.st_mode & S_IFMT == S_IFREG && item.st_nlink == 1 else { throw message }
        }
        guard !walkFailed else { throw message }
        return SpeakerQAWorkspace(root:root,cleanupOnly:cleanupOnly)
    }
    #endif
}

private struct HTTPFailure: LocalizedError {
    let status: Int
    let body: Data?
    init(status: Int, body: Data? = nil) {
        self.status = status
        self.body = body
    }
    var errorDescription: String? { "会议服务拒绝请求（\(status)）。" }
}

private final class LocalRequestDelegate: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil) // An API redirect must never carry native credentials elsewhere.
    }
}

/// Pipes have a per-line cap. Private backend handshakes never become logs.
/// Aggregates all complete lines parsed from each 4 KB `Darwin.read` into one batch
/// so MainActor consumers pay a single `Task { @MainActor }` + semaphore round-trip per chunk.
private final class LineReader: @unchecked Sendable {
    private let reader: PipeLineBatchReader
    init(_ handle: FileHandle, limit: Int = 65_536) {
        self.reader = PipeLineBatchReader(handle, limit: limit, chunkSize: 4_096)
    }
    func start(line: @escaping @Sendable (Data) -> Void, ended: @escaping @Sendable () -> Void) {
        reader.start(line: line, ended: ended)
    }
    func startBatch(batch: @escaping @Sendable ([Data]) -> Void, ended: @escaping @Sendable () -> Void) {
        reader.startBatch(batch: batch, ended: ended)
    }
}

/// One pending main-actor delivery per reader; a busy UI cannot create an
/// unbounded collection of tasks before the bridge's event cap is checked.
private func deliverToMain(_ action: @MainActor @escaping () -> Void) {
    let delivered = DispatchSemaphore(value: 0)
    Task { @MainActor in action(); delivered.signal() }
    delivered.wait()
}

@MainActor
private final class DesktopController: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler, WKDownloadDelegate {
    private var window: NSWindow!
    private var webView: WKWebView!
    private let startupView = NSView()
    private let startupTitle = NSTextField(labelWithString: "正在打开工作区")
    private let startupDetail = NSTextField(wrappingLabelWithString: "正在准备本机服务…")
    private let startupSpinner = NSProgressIndicator()
    private let startupExit = NSButton(title: "退出应用", target: nil, action: nil)
    private let startupRetry = NSButton(title: "重试连接", target: nil, action: nil)
    private let startupCopyDiagnostics = NSButton(title: "复制诊断信息", target: nil, action: nil)
    private var startupFailed = false
    private var initialStartupInProgress = false
    private var workbenchConnected = false
    private var workbenchConnectionTimeout: Task<Void, Never>?
    private var recoveryInProgress = false
    private var recoveryMessage: String?
    private var recoveryFragment: String?
    private var diagnosticsCopied = false
    private let updates = VeraUpdateChecker(
        version: Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "未知版本",
        build: (Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String).flatMap(Int.init))
    private var updateTask: Task<Void, Never>?
    private var updateReadinessTask: Task<Void, Never>?
    private var updateLastPublishedState: String = ""
    private var updateLastPublishedBytes: Int64 = 0
    private var updateLastProgressPublish: ContinuousClock.Instant?
    private var updateBackendBlockReason = "正在确认会议与任务状态…"
    private var updatePromptVisible = false
    private var updatePromptPending = false
    private let updateItem = NSMenuItem(title: "检查更新…", action: nil, keyEquivalent: "")
    private var status = "正在启动…" { didSet { publishNativeState() } }
    private let startItem = NSMenuItem(title: "开始收听", action: nil, keyEquivalent: "")
    private let stopItem = NSMenuItem(title: "停止收听", action: nil, keyEquivalent: "")
    private let recordingStatusItem = NSMenuItem(title: "未在收听", action: nil, keyEquivalent: "")
    private let statusRecordingItem = NSMenuItem(title: "未在收听", action: nil, keyEquivalent: "")
    private var statusItem: NSStatusItem?
    private let statusShowItem = NSMenuItem(title: "打开 Vera", action: nil, keyEquivalent: "")
    private let statusStopItem = NSMenuItem(title: "停止并保存", action: nil, keyEquivalent: "")
    private var pendingVaultRoute: VaultNavigation?
    private var pendingVaultRouteGeneration = UUID()
    private var choosingVault = false
    private var pendingRecordingRoute: String?
    private let modelItem = NSMenuItem(title: "检查中文模型", action: nil, keyEquivalent: "")
    private let installItem = NSMenuItem(title: "安装中文模型…", action: nil, keyEquivalent: "")
    private var backend: Process?
    private var helper: Process?
    private weak var retiringHelper: Process?
    private var helperInput: FileHandle?
    private var backendExecutableOverride: URL?
    private var helperExecutableOverride: URL?
    private var readyWaiter: CheckedContinuation<Void, Error>?
    private var port = 0
    private var ownerToken = ""
    private var agentToken = ""
    private var speechToken = ""
    private var speakerLocalToken = ""
    private var supportsSpeakerLocalWake = false
    private var speakerModelSnapshot: SpeakerModelSnapshotStatus?
    private var speakerMutatingModel = false
    private var speakerLastProgressPublish: ContinuousClock.Instant = .now
    private var speakerLocalCoordinator: SpeakerLocalCoordinator?
    private var speakerLocalTask: Task<Void, Never>?
    private var activeSpeakerSessionID: String?
    private var activeSpeakerSources: [AudioSourceKind] = []
    private var activeSpeakerTargets: [SpeakerLiveTrackTarget] = []
    private var attachedSpeakerSources: Set<AudioSourceKind> = []
    private var speakerReconnectCount = 0
    private var speakerReconnectTask: Task<Void, Never>?
    private var speakerLiveWarning: String?
    private var pendingSpeakerIntent: (meeting: String, enabled: Bool)?
    private var speakerAttachTask: Task<Void, Never>?
    private var pendingSpeakerArm: (sessionID: String, continuation: CheckedContinuation<[String: UInt64]?, Never>)?
    private var markdownSaveBusy = false
    private var speechLiveProvider = "apple_local"
    private var menuCaptureDispatchPending = false
    private var speechFileProvider = "apple_local"
    private var speechFallbackToApple = true
    private var speechLiveReady = false
    private var speechFileReady = false
    private var speechRevision = 0
    private var qwenModelSnapshot: QwenModelSnapshotStatus?
    private var qwenVerifyRunning = false
    private var qwenMutatingModel = false
    private var qwenProbeResult: [String: Any]?
    private var qwenLastProgressPublish: ContinuousClock.Instant = .now
    private var speechTestID: String?
    private var speechTestError: String?
    private var readinessDevices: [String: String] = [:]
    private var readinessProbe: [String: Any]?
    private var readinessToken: String?
    private var systemAudioGeneration = 0
    private var readinessTimeout: Task<Void, Never>?
    private var readinessFileTask: Task<Void, Never>?
    private var speechLeaseTask: Task<Void, Never>?
    private var recheckSpeechLease: (() -> Void)?
    private var fileLease: SpeechLease?
    private var localOnlyMeetings: Set<String> = []
    private var localOnlySwitchState: [String: Any]? { didSet { publishNativeState() } }
    private var localOnlyReceiptWatchdog: Task<Void, Never>?
    private var localOnlyBackendSwitchTask: Task<Bool, Never>?
    private var localOnlyWatchdogTimeout: Duration = .seconds(3)
    private struct PendingCloudResumeContext {
        let requestID: String
        let meetingID: String
        let captureEpoch: String
        let provider: String
        let sources: [AudioSourceKind]
        let fallbackProvider: String?
    }
    private var pendingCloudResumeContext: PendingCloudResumeContext?
    private var cloudResumeWatchdog: Task<Void, Never>?
    private var cloudResumeWatchdogTimeout: Duration = .seconds(6)
    private var captureInputsStopped = false
    private var routeStates: [String: String] = [:]
    private var routeRequiresConsent = false
    private var cloudRouteToken: String?
    private var activeRecordingDirectory: URL?
    private var activeRecordingFailed = false
    private var activeCaptureFinishRejected = false
    private var activeLiveProvider: String?
    private var pendingReviewEpoch: String?
    private var activeEpoch: String? {
        didSet {
            captureInputsStopped = false; captureStoppedAt = nil
            routeStates.removeAll(); routeRequiresConsent = false
            cloudRouteToken = nil
            cloudResumeWatchdog?.cancel(); cloudResumeWatchdog = nil
            pendingCloudResumeContext = nil
            activeLiveProvider = nil
            activeRecordingDirectory = nil; activeRecordingFailed = false; activeCaptureFinishRejected = false
        }
    }
    private var activeOutbox: URL?
    private var outboxTask: Task<Void, Never>?
    private var outboxWakeContinuation: CheckedContinuation<Void, Never>?
    private var outboxWakeWaitID: UUID?
    private var outboxWakePending = false
    private var lastMeetingDirtyPushAt: ContinuousClock.Instant?
    private var meetingDirtyFlushTask: Task<Void, Never>?
    private var pendingDirtyMeetingID: String?
    private var replayTask: Task<Void, Never>?
    private var retiringHelpers: [String: DispatchSourceProcess] = [:]
    private var captureFinish: String?
    private var captureFinishMeetingId: String?
    private var transcription: [String: [String: String]] = [:]
    private var backendFailureKind = ""
    private var privateStateRejected = false
    private var activeMeeting: String? {
        didSet {
            if activeMeeting != oldValue { window?.subtitle = "" }
            if let active = activeMeeting,
               let tracked = localOnlySwitchState?["meetingId"] as? String,
               tracked != active {
                localOnlyReceiptWatchdog?.cancel()
                localOnlyReceiptWatchdog = nil
                localOnlyBackendSwitchTask?.cancel()
                localOnlyBackendSwitchTask = nil
                localOnlySwitchState = nil
            }
            if backgroundMeeting == nil {
                captureStartedAt = nil
                recordingStatusTimer?.invalidate()
                recordingStatusTimer = nil
            } else if captureStartedAt == nil {
                captureStartedAt = Date()
                startRecordingStatusTimer()
            }
            publishNativeState()
        }
    }
    private var captureStartedAt: Date?
    private var captureStoppedAt: Date?
    private var recordingStatusTimer: Timer?
    private var lastMeeting: String?
    private struct PendingLiveClassifyDispatch {
        let coord: SpeakerLocalCoordinator
        let meetingID: String
        let epoch: String
        let sessionID: String
        let source: AudioSourceKind
        let segmentID: String
        let startMS: Int
        let endMS: Int
        let revision: Int
        let acousticRevision: Int
    }
    private static let maxKnownEndedMeetings = 2_000
    private static let maxMeetingStateETagEntries = 256
    private static let maxPendingLiveClassifyQueue = 512
    private var knownEndedMeetings: Set<String> = []
    private var knownEndedMeetingOrder: [String] = []
    private var knownEndedMeetingHead = 0
    private var captureStateEndpointUnsupported = false
    private var audioBatchEndpointUnsupported = false
    private var meetingStateETagCache: [String: (etag: String, state: String)] = [:]
    private var pendingLiveClassifyQueue: [PendingLiveClassifyDispatch] = []
    private var liveClassifyDrainTask: Task<Void, Never>?
    private var captureState = "idle" { didSet { publishNativeState() } }
    private var modelState = "unknown" { didSet { publishNativeState() } }
    private var fileModelState = "unknown" { didSet { publishNativeState() } }
    private let preferences: UserDefaults?
    private var themePreference: String
    private var layoutPreference: String
    private var densityPreference: String
    private var beginningCapture = false {
        didSet {
            if beginningCapture { interruptRelisten() }
            if !beginningCapture && activeMeeting == nil { window?.subtitle = "" }
            publishNativeState()
        }
    }
    private var captureGeneration = 0
    private var pageLoaded = false
    private var captureProblem: String?
    private var captureProblemCode: String?
    private struct LiveInputSelection {
        private static let maxRevision = 9_007_199_254_740_991 // Number.MAX_SAFE_INTEGER in the workbench
        private let defaults: UserDefaults?
        private(set) var input: LiveAudioInput
        private(set) var revision: Int

        init(defaults: UserDefaults?) {
            self.defaults = defaults
            input = LiveAudioInput(rawValue: defaults?.string(forKey: "liveAudioInput") ?? "system") ?? .system
            revision = min(Self.maxRevision, max(0, defaults?.integer(forKey: "liveAudioInputRevision") ?? 0))
        }

        func revision(for choice: LiveAudioInput) -> Int {
            guard choice != input else { return revision }
            return revision == Self.maxRevision ? 1 : revision + 1
        }

        mutating func select(_ choice: LiveAudioInput) {
            guard choice != input else { return }
            revision = revision(for: choice)
            input = choice
            defaults?.set(revision, forKey: "liveAudioInputRevision")
            defaults?.set(input.rawValue, forKey: "liveAudioInput")
        }

        mutating func invalidateRoute() {
            revision = revision == Self.maxRevision ? 1 : revision + 1
            defaults?.set(revision, forKey: "liveAudioInputRevision")
        }
    }
    private var liveInput: LiveInputSelection
    private var sourceLevels: [String: Float] = [:]
    private var sourceFrames: [String: UInt64] = [:]
    private var pendingInterims: [String: (String, Data)] = [:]
    private var postingInterims = false
    private var bridgeFailed = false
    private var closing = false
    private var quitting = false
    private var healthTask: Task<Void, Never>?
    private var stopWatchdog: Task<Void, Never>?
    private var inputWatchdog: Task<Void, Never>?
    var stopWatchdogTimeout: Duration = .seconds(10)
    var speakerAttachTimeout: Duration = .milliseconds(850)
    var speakerAttachPollInterval: Duration = .milliseconds(25)
    private struct SelectedAudio {
        let id: String
        let url: URL
        let info: AudioFileInfo
        let digest: String
    }
    private var transcriptPlayer: AVAudioPlayer?
    private var transcriptPlayback: (requestID: String?, task: Task<Void, Never>)?
    private var relistenTimer: Timer?
    private var relistenTask: Task<Void, Never>?
    private var relistenWorker: FileTranscription?
    private var selectedAudio: SelectedAudio?
    private var selectedAudioError = ""
    private var audioSelectionRequestID: String?
    private var pendingAudioPicker: (token: UUID, requestID: String?)?
    private var audioSelectionTask: Task<Void, Never>?
    private var activeInput = "live"
    private var fileTask: Task<Void, Never>?
    private var fileTranscriber: FileTranscription?
    private struct MarkdownExport {
        let download: WKDownload
        var temporaryDirectory: URL?
        var destination: URL?
        var replacingExisting = false
    }
    private var exports: [ObjectIdentifier: MarkdownExport] = [:]
    private lazy var session = Self.localSession(requestTimeout: 3, resourceTimeout: 4)
    // Resume verifies up to 2 GB on the archive volume before changing state.
    private lazy var resumeSession = Self.localSession(requestTimeout: 120, resourceTimeout: 125)
    private lazy var originalSaveSession = Self.localSession(requestTimeout: 45, resourceTimeout: 900)
    private var originalSaveTask: Task<Void, Never>?
    private static func localSession(requestTimeout: TimeInterval, resourceTimeout: TimeInterval) -> URLSession {
        let config = URLSessionConfiguration.ephemeral
        config.connectionProxyDictionary = [:]
        config.httpShouldSetCookies = false
        config.urlCache = nil
        config.timeoutIntervalForRequest = requestTimeout
        config.timeoutIntervalForResource = resourceTimeout
        return URLSession(configuration: config, delegate: LocalRequestDelegate(), delegateQueue: nil)
    }
    private static func resolveDirectoryOverrideWithFlag(
        environment: [String: String] = ProcessInfo.processInfo.environment,
        keys: [String],
        defaultRelativePath: String
    ) -> (url: URL, isCustomOverride: Bool) {
        for key in keys {
            if let raw = environment[key]?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty {
                let expanded = (raw as NSString).expandingTildeInPath
                if expanded.hasPrefix("/") {
                    return (URL(fileURLWithPath: expanded, isDirectory: true).standardizedFileURL, true)
                }
            }
        }
        return (
            FileManager.default.homeDirectoryForCurrentUser
                .appendingPathComponent(defaultRelativePath, isDirectory: true),
            false
        )
    }

    private static func resolveDirectoryOverride(
        environment: [String: String] = ProcessInfo.processInfo.environment,
        keys: [String],
        defaultRelativePath: String
    ) -> URL {
        resolveDirectoryOverrideWithFlag(environment: environment, keys: keys, defaultRelativePath: defaultRelativePath).url
    }

    private let stateDirectory: URL
    private let stateDirectoryIsCustom: Bool
    private let outputRoot: URL
    private let outputRootIsCustom: Bool
    private let speakerQA: SpeakerQAWorkspace?
    private var latchedMinutesV2Enabled: Bool
    #if VERA_SPEAKER_QA
    private var speakerCleanupToken: String?
    private var speakerCleanupTask: Task<Void,Never>?
    #endif
    #if VERA_SPEAKER_QA && VERA_SPEAKER_WORKER_LAB
    private var syntheticSpeakerCaptureRunning = false
    #endif
    #if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB
    private var speakerQAVaultToken: String?
    private var speakerQAVaultTask: Task<Void,Never>?
    #endif
    #if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB && VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
    private var speakerQALiveToken:String?
    private var speakerQALiveVault:SpeakerQAVaultCoordinator?
    private var speakerQALiveCapture:SpeakerQALiveDigitalCapture?
    private var speakerQALiveMatch:Task<Void,Never>?
    private var speakerQALiveSequence=UUID()
    private var speakerQALiveEvents:[AudioEvent]=[]
    private var speakerQALiveDraining=false
    private var speakerQALiveSawRecording=false
    private var speakerQALiveEventFailure=false
    #endif

    private static func workspacePreferenceDomain(_ stateDirectory: URL) -> String {
        let path = stateDirectory.standardizedFileURL.resolvingSymlinksInPath().path
        let digest = SHA256.hash(data: Data(path.utf8)).map { String(format: "%02x", $0) }.joined()
        return "dev.vera.workspace." + digest
    }

    private static func workspacePreferences(stateDirectory: URL, hasTeamID: Bool) -> UserDefaults? {
        // A temporary HOME does not isolate the macOS preferences daemon.
        // Never fall back to the installed app's domain for unsigned workspaces.
        if hasTeamID { return .standard }
        return UserDefaults(suiteName: workspacePreferenceDomain(stateDirectory))
    }

    init(speakerQA: SpeakerQAWorkspace? = nil) {
        let hasTeamID = speakerQA == nil && VeraWorkspaceIsolation.currentProcessHasTeamIdentifier()
        self.speakerQA = speakerQA
        if let qa = speakerQA {
            self.stateDirectory = qa.state
            self.stateDirectoryIsCustom = true
            self.outputRoot = qa.output
            self.outputRootIsCustom = true
            self.latchedMinutesV2Enabled = false
        } else {
            let resolved = VeraWorkspaceIsolation.resolveWorkspaceDirectories(hasTeamID: hasTeamID, createUnsignedDirectories: true)
            self.stateDirectory = resolved.stateDirectory
            self.stateDirectoryIsCustom = resolved.stateDirectoryIsCustom
            self.outputRoot = resolved.outputRoot
            self.outputRootIsCustom = resolved.outputRootIsCustom
            self.latchedMinutesV2Enabled = Self.resolveMinutesV2Enabled(
                envFileURL: resolved.stateDirectory.appendingPathComponent("workbench.env")
            )
        }
        let prefs = Self.workspacePreferences(stateDirectory: stateDirectory, hasTeamID: hasTeamID)
        self.preferences = prefs
        self.themePreference = prefs?.string(forKey: "themePreference") ?? "system"
        self.layoutPreference = prefs?.string(forKey: "layoutPreference") == "b" ? "b" : "a"
        self.densityPreference = prefs?.string(forKey: "densityPreference") == "compact" ? "compact" : "comfortable"
        self.liveInput = LiveInputSelection(defaults: prefs)
        super.init()
    }

    private static func makeChildEnvironment(
        hostEnvironment: [String: String] = ProcessInfo.processInfo.environment,
        stateDirectoryOverride: URL? = nil,
        outputRootOverride: URL? = nil
    ) -> [String: String] {
        let systemKeys = Set([
            "HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "__CF_USER_TEXT_ENCODING",
            "VERA_WORKBENCH_STATE_DIR", "ZSJH_WORKBENCH_STATE_DIR",
            "VERA_WORKBENCH_OUTPUT_ROOT", "ZSJH_WORKBENCH_OUTPUT_ROOT",
        ])
        var values = hostEnvironment.filter { systemKeys.contains($0.key) }
        if let stateDirectoryOverride {
            values["VERA_WORKBENCH_STATE_DIR"] = stateDirectoryOverride.path
        }
        if let outputRootOverride {
            values["VERA_WORKBENCH_OUTPUT_ROOT"] = outputRootOverride.path
        }
        if let qwenDir = VeraWorkspaceIsolation.resolveExplicitDirectory(
            environment: hostEnvironment,
            keys: ["VERA_QWEN_MODEL_DIR"]
        ) {
            values["VERA_QWEN_MODEL_DIR"] = qwenDir.path
        }
        if let speakerDir = VeraWorkspaceIsolation.resolveExplicitDirectory(
            environment: hostEnvironment,
            keys: ["VERA_SPEAKER_MODELS_DIR"]
        ) {
            values["VERA_SPEAKER_MODELS_DIR"] = speakerDir.path
        }
        values["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
        return values
    }

    private nonisolated static let finishedMemoryAskOptOutKey = "VERA_DISABLE_FINISHED_MEMORY_ASK"
    private nonisolated static let configurationExitStatus: Int32 = 2
    private nonisolated static let invalidFinishedMemoryAskOptOutMessage =
        "配置错误：VERA_DISABLE_FINISHED_MEMORY_ASK 仅接受精确值 0 或 1。"
    private nonisolated static let invalidInitializationConfigError =
        "配置错误：VERA_DISABLE_FINISHED_MEMORY_ASK 仅接受精确值 0 或 1，请检查 workbench.env 或启动环境变量。"

    private nonisolated static func parseDiagnosticFailureKind(_ line: String) -> String? {
        // Keep only exception classes; tracebacks may contain private data.
        let kinds = [
            "PermissionError", "sqlite3.OperationalError", "sqlite3.DatabaseError",
            "FileNotFoundError", "ImportError", "ModuleNotFoundError",
            "RuntimeError", "ValueError", "TypeError", "KeyError", "OSError",
        ]
        return kinds.first(where: { line.hasPrefix($0 + ":") })
            ?? (line.contains("Failed to load Python shared library") ? "Python runtime load failed" : nil)
    }

    nonisolated static func isMinutesV2Disabled(_ raw: String?) -> Bool {
        guard let normalized = raw?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
              !normalized.isEmpty else {
            return false
        }
        return normalized == "0" || normalized == "false" || normalized == "no"
    }

    nonisolated static func resolveMinutesV2Enabled(
        hostEnvironment: [String: String] = ProcessInfo.processInfo.environment,
        envFileURL: URL? = nil
    ) -> Bool {
        if let rawHost = hostEnvironment["VERA_MINUTES_V2"]?.trimmingCharacters(in: .whitespacesAndNewlines),
           !rawHost.isEmpty {
            return !isMinutesV2Disabled(rawHost)
        }
        if let envFileURL,
           let rawFile = readEnvFileValue(key: "VERA_MINUTES_V2", envFileURL: envFileURL)?
               .trimmingCharacters(in: .whitespacesAndNewlines),
           !rawFile.isEmpty {
            return !isMinutesV2Disabled(rawFile)
        }
        return true
    }

    nonisolated static func readEnvFileValue(key: String, envFileURL: URL) -> String? {
        guard !key.isEmpty else { return nil }
        let fd = Darwin.open(envFileURL.path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        guard fd >= 0 else { return nil }
        defer { Darwin.close(fd) }
        var st = stat()
        guard Darwin.fstat(fd, &st) == 0,
              (st.st_mode & S_IFMT) == S_IFREG,
              st.st_uid == geteuid(),
              st.st_size >= 0,
              st.st_size <= 262_144 else {
            return nil
        }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: false)
        guard let data = try? handle.read(upToCount: Int(st.st_size) + 1),
              data.count <= 262_144,
              let content = String(data: data, encoding: .utf8) else {
            return nil
        }
        var found: String?
        for rawLine in content.components(separatedBy: .newlines) {
            var line = rawLine.trimmingCharacters(in: .whitespaces)
            if line.isEmpty || line.hasPrefix("#") { continue }
            if line.hasPrefix("export ") {
                line = String(line.dropFirst("export ".count)).trimmingCharacters(in: .whitespaces)
            }
            guard let eqIdx = line.firstIndex(of: "=") else { continue }
            let k = line[..<eqIdx].trimmingCharacters(in: .whitespaces)
            guard k == key else { continue }
            var val = String(line[line.index(after: eqIdx)...]).trimmingCharacters(in: .whitespaces)
            if val.count >= 2,
               (val.hasPrefix("\"") && val.hasSuffix("\"")) || (val.hasPrefix("'") && val.hasSuffix("'")) {
                val = String(val.dropFirst().dropLast())
            } else if let commentRange = val.range(of: " #") {
                val = String(val[..<commentRange.lowerBound]).trimmingCharacters(in: .whitespaces)
            }
            found = val
        }
        return found
    }

    func refreshLatchedMinutesV2(
        hostEnvironment: [String: String] = ProcessInfo.processInfo.environment,
        envFileURL: URL? = nil
    ) {
        if speakerQA != nil {
            latchedMinutesV2Enabled = false
        } else {
            let targetEnvURL = envFileURL ?? stateDirectory.appendingPathComponent("workbench.env")
            latchedMinutesV2Enabled = Self.resolveMinutesV2Enabled(
                hostEnvironment: hostEnvironment,
                envFileURL: targetEnvURL
            )
        }
    }

    var isMinutesV2Enabled: Bool {
        latchedMinutesV2Enabled
    }

    private static func makeBackendEnvironment(
        hostEnvironment: [String: String] = ProcessInfo.processInfo.environment,
        baseEnvironment: [String: String],
        bundleValue: (String) -> String? = { Bundle.main.object(forInfoDictionaryKey: $0) as? String }
    ) throws -> [String: String] {
        var backendEnvironment = baseEnvironment
        for key in ["VERA_FIRST_RUN_ENABLED", "VERA_READINESS_ENABLED"] {
            if let flag = hostEnvironment[key], flag == "0" || flag == "1" {
                backendEnvironment[key] = flag
            }
        }
        // Only recognized opt-outs go to the local backend, never to the audio helper.
        for key in ["VERA_DISABLE_SUMMARY_REGENERATION", "VERA_DISABLE_SUMMARY_DIAGNOSTICS"]
            where hostEnvironment[key] == "1" {
            backendEnvironment[key] = "1"
        }
        if let rawMinutesV2 = hostEnvironment["VERA_MINUTES_V2"]?
            .trimmingCharacters(in: .whitespacesAndNewlines),
           !rawMinutesV2.isEmpty {
            backendEnvironment["VERA_MINUTES_V2"] = isMinutesV2Disabled(rawMinutesV2) ? "0" : "1"
        }
        if let rawAuthority = hostEnvironment["VERA_MINUTES_AUTHORITY_ROOT"]?
            .trimmingCharacters(in: .whitespacesAndNewlines),
           !rawAuthority.isEmpty {
            backendEnvironment["VERA_MINUTES_AUTHORITY_ROOT"] = rawAuthority
        }
        if let raw = hostEnvironment[finishedMemoryAskOptOutKey] {
            guard raw == "0" || raw == "1" else {
                throw DesktopError(message: invalidFinishedMemoryAskOptOutMessage)
            }
            backendEnvironment[finishedMemoryAskOptOutKey] = raw
        }
        for key in ["CFBundleShortVersionString", "CFBundleVersion", "ZSJHSourceRevision"] {
            backendEnvironment["VERA_RUNTIME_" + key] = bundleValue(key) ?? "unknown"
        }
        return backendEnvironment
    }

    private var childEnvironment: [String: String] {
        Self.makeChildEnvironment(
            stateDirectoryOverride: stateDirectoryIsCustom ? stateDirectory : nil,
            outputRootOverride: outputRootIsCustom ? outputRoot : nil
        )
    }

    private static func raiseFileDescriptorLimit(target: rlim_t = 4096) {
        var lim = rlimit()
        guard Darwin.getrlimit(RLIMIT_NOFILE, &lim) == 0 else { return }
        let hardCap: rlim_t = min(lim.rlim_max, 10240)
        let desired = min(max(lim.rlim_cur, target), hardCap)
        guard desired > lim.rlim_cur else { return }
        lim.rlim_cur = desired
        _ = Darwin.setrlimit(RLIMIT_NOFILE, &lim)
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        Self.raiseFileDescriptorLimit()
        NSWorkspace.shared.notificationCenter.addObserver(
            self, selector: #selector(workspaceDidActivate(_:)),
            name: NSWorkspace.didActivateApplicationNotification, object: nil
        )
        buildWindow()
        Task {
            await performInitialStartup()
        }
    }

    @discardableResult
    private func teardownStartupHelper() -> Process? {
        guard let process = helper else { return nil }
        helper = nil
        try? helperInput?.close()
        helperInput = nil
        if process.isRunning {
            process.terminate()
        }
        return process
    }

    @discardableResult
    private func teardownStartupBackend() -> Process? {
        teardownSpeakerLocalCoordinator()
        let process = backend
        backend = nil
        completeReady(DesktopError(message: "本机服务已停止。"))
        port = 0
        ownerToken = ""
        agentToken = ""
        speechToken = ""
        speakerLocalToken = ""
        supportsSpeakerLocalWake = false
        speechTestID = nil
        #if VERA_SPEAKER_QA
        speakerCleanupTask?.cancel(); speakerCleanupTask = nil
        speakerCleanupToken = nil
        #endif
        #if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB
        speakerQAVaultTask?.cancel(); speakerQAVaultTask = nil
        speakerQAVaultToken = nil
        #endif
        #if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB && VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
        speakerQALiveMatch?.cancel(); speakerQALiveMatch = nil
        speakerQALiveToken = nil; speakerQALiveVault = nil
        if let capture = speakerQALiveCapture {
            capture.revoke()
            speakerQALiveCapture = nil
            Task { await capture.stop() }
        }
        #endif
        if let process, process.isRunning {
            process.terminate()
        }
        return process
    }

    private func waitForStartupProcessesToExit(backend backendProcess: Process?, helper helperProcess: Process?) async {
        let processes = [backendProcess, helperProcess].compactMap { $0 }
        guard processes.contains(where: { $0.isRunning }) else { return }
        for _ in 0..<200 {
            guard !closing else { return }
            if processes.allSatisfy({ !$0.isRunning }) { return }
            try? await Task.sleep(for: .milliseconds(10))
        }
        for process in processes where process.isRunning && process.processIdentifier > 0 {
            _ = Darwin.kill(process.processIdentifier, SIGKILL)
        }
        for _ in 0..<50 {
            guard !closing else { return }
            if processes.allSatisfy({ !$0.isRunning }) { return }
            try? await Task.sleep(for: .milliseconds(10))
        }
    }

    private func performInitialStartup() async {
        guard !closing, !initialStartupInProgress, !recoveryInProgress else { return }
        initialStartupInProgress = true
        defer { initialStartupInProgress = false }
        var helperLaunchedConcurrently = false
        var concurrentHelperError: Error?
        do {
            if speakerQA != nil {
                try await bootBackend()
                guard !closing, let speakerQA else { return }
                try await restrictQAWebKit(in:speakerQA)
                guard !closing else { return }
                initialStartupInProgress = false
                showStartupProgress("正在加载隔离验收应用…")
                status = speakerQA.cleanupOnly ? "隔离数据清理 · 已关闭处理" : "隔离验收 · 仅合成资料"
                loadWorkbench()
                return
            }
            // In standard mode, AudioHelper and local model status probes depend only
            // on childEnvironment and local storage (never backend port/token). Start
            // them as soon as backend prechecks pass and backend boot begins awaiting.
            try await bootBackend {
                guard !self.closing else { return }
                do {
                    try self.launchHelper()
                    helperLaunchedConcurrently = true
                    self.checkModel()
                    self.checkQwenModel()
                    self.checkSpeakerModels()
                } catch {
                    concurrentHelperError = error
                }
            }
            guard !closing else { return }
            if let concurrentHelperError {
                throw concurrentHelperError
            }
            if !helperLaunchedConcurrently {
                showStartupProgress("正在连接音频组件…")
                try launchHelper()
                checkModel()
                checkQwenModel()
                checkSpeakerModels()
            }
            guard !bridgeFailed, helper?.isRunning == true else {
                throw DesktopError(message: recoveryMessage ?? "音频组件已退出，收听已停止。")
            }
            initialStartupInProgress = false
            showStartupProgress("正在加载应用…")
            replaySavedCaptures()
            loadWorkbench()
            if modelState == "unknown" {
                status = "未在收听"
            }
            Task { try? await self.refreshSpeechConfiguration() }
        } catch {
            let tornDownBackend = teardownStartupBackend()
            let tornDownHelper = teardownStartupHelper()
            if activeOutbox == nil {
                bridgeFailed = false
                if captureState == "error" {
                    captureState = "idle"
                }
            }
            await waitForStartupProcessesToExit(backend: tornDownBackend, helper: tornDownHelper)
            initialStartupInProgress = false
            status = error.localizedDescription
            showStartupFailure(error.localizedDescription)
        }
    }

    private func buildWindow() {
        applyThemePreference(themePreference)
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 820),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = speakerQA == nil ? "真实交互" :
            speakerQA?.cleanupOnly == true ? "Vera · 处理已关闭，只清理" : "Vera · 隔离验收（仅合成资料）"
        window.isReleasedWhenClosed = false
        window.delegate = self
        window.minSize = NSSize(width: 980, height: 680)
        let root = NSView()
        window.contentView = root
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        configuration.preferences.javaScriptCanOpenWindowsAutomatically = false
        configuration.userContentController.add(self, name: "workbench")
        webView = WKWebView(frame: .zero, configuration: configuration)
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.translatesAutoresizingMaskIntoConstraints = false
        root.addSubview(webView)
        NSLayoutConstraint.activate([
            webView.topAnchor.constraint(equalTo: root.topAnchor),
            webView.leadingAnchor.constraint(equalTo: root.leadingAnchor),
            webView.trailingAnchor.constraint(equalTo: root.trailingAnchor),
            webView.bottomAnchor.constraint(equalTo: root.bottomAnchor),
        ])
        buildStartupView()
        for item in [startItem, stopItem] { item.isEnabled = false; item.target = self }
        startItem.action = #selector(startCapture)
        stopItem.action = #selector(stopCapture)
        recordingStatusItem.isEnabled = false
        statusShowItem.target = self; statusShowItem.action = #selector(showRecordingStatus)
        statusStopItem.target = self; statusStopItem.action = #selector(stopCapture)
        modelItem.target = self; modelItem.action = #selector(checkModel); modelItem.isEnabled = false
        installItem.target = self; installItem.action = #selector(installModel); installItem.isEnabled = false
        let appMenu = NSMenu()
        let rootItem = NSMenuItem()
        let menu = NSMenu()
        let aboutItem = menu.addItem(withTitle: "关于真实交互", action: #selector(showAbout), keyEquivalent: "")
        aboutItem.target = self
        updateItem.target = self; updateItem.action = #selector(checkForUpdate(_:))
        if speakerQA == nil { menu.addItem(updateItem) }
        #if VERA_SPEAKER_QA && VERA_SPEAKER_WORKER_LAB
        if speakerQA?.cleanupOnly == false {
            menu.addItem(withTitle:"运行合成采集验收（不使用麦克风）",
                         action:#selector(runSyntheticSpeakerCapture),keyEquivalent:"").target = self
        }
        #endif
        menu.addItem(.separator())
        menu.addItem(withTitle: "退出真实交互", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        rootItem.submenu = menu; appMenu.addItem(rootItem)
        let editItem = NSMenuItem(title: "编辑", action: nil, keyEquivalent: "")
        let edit = NSMenu(title: "编辑")
        for (title, action, key) in [("撤销", "undo:", "z"), ("剪切", "cut:", "x"), ("复制", "copy:", "c"),
                                      ("粘贴", "paste:", "v"), ("全选", "selectAll:", "a")] {
            edit.addItem(withTitle: title, action: Selector(action), keyEquivalent: key)
        }
        editItem.submenu = edit; appMenu.addItem(editItem)
        let audioItem = NSMenuItem(title: "音频", action: nil, keyEquivalent: "")
        let audioMenu = NSMenu(title: "音频"); audioMenu.autoenablesItems = false
        audioMenu.addItem(recordingStatusItem); audioMenu.addItem(.separator())
        audioMenu.addItem(startItem); audioMenu.addItem(stopItem); audioMenu.addItem(.separator())
        audioMenu.addItem(modelItem); audioMenu.addItem(installItem)
        audioItem.submenu = audioMenu
        if speakerQA == nil { appMenu.addItem(audioItem) }
        NSApp.mainMenu = appMenu
        guard speakerQA == nil else {
            window.center(); window.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps:true)
            return
        }
        let status = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusItem = status
        status.button?.title = "Vera"
        let statusMenu = NSMenu(title: "Vera")
        statusMenu.autoenablesItems = false
        statusRecordingItem.isEnabled = false
        statusMenu.addItem(statusRecordingItem)
        statusMenu.addItem(.separator())
        statusMenu.addItem(statusShowItem)
        statusMenu.addItem(statusStopItem)
        statusMenu.addItem(.separator())
        statusMenu.addItem(withTitle: "退出 Vera", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q").target = NSApp
        status.menu = statusMenu
        updateRecordingStatus()
        window.center(); window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    #if VERA_SPEAKER_QA && VERA_SPEAKER_WORKER_LAB
    @objc private func runSyntheticSpeakerCapture() {
        guard let speakerQA, !speakerQA.cleanupOnly, !closing, !syntheticSpeakerCaptureRunning,
              let resources = Bundle.main.resourceURL else { return }
        syntheticSpeakerCaptureRunning = true
        Task {
            defer { syntheticSpeakerCaptureRunning = false }
            let tmp = speakerQA.root.appendingPathComponent("tmp",isDirectory:true)
            let tool = resources.appendingPathComponent("qa-tools/SpeakerWorker")
            let pinned = tmp.appendingPathComponent("pinned-speaker.mlmodelc",isDirectory:true)
            let manager = FileManager.default
            let worker = manager.isExecutableFile(atPath:tool.path) ? tool : nil
            let model = manager.fileExists(atPath:pinned.path) ? pinned : nil
            do {
                let results = try await SpeakerQACaptureHarness.run(root:tmp,worker:worker,model:model)
                let encoder = JSONEncoder()
                encoder.outputFormatting = [.prettyPrinted,.sortedKeys]
                let name = "speaker-native-capture-" + UUID().uuidString + ".json"
                let report = tmp.appendingPathComponent(name)
                try encoder.encode(results).write(to:report,options:.withoutOverwriting)
                try manager.setAttributes([.posixPermissions:0o600],ofItemAtPath:report.path)
                let dialog = NSAlert()
                if results.acousticPathPassed {
                    dialog.messageText = "合成录音与本机分人验收通过"
                } else if results.originalPreserved && results.modelMode == "model_unavailable" {
                    dialog.messageText = "模型不可用，仅通过原录音保全"
                } else {
                    dialog.alertStyle = .warning
                    dialog.messageText = "合成录音验收未通过"
                }
                dialog.informativeText = """
                本机合成录音：\(results.activeFrames) 帧，和不启用分人时的录音尾部\(results.identicalTail ? "相同" : "不同")。
                正常封存后的补尾：\(results.authorizedTailWindows) 段；撤权后的新结果：\(results.windowsAfterWithdrawal) 段。
                未请求麦克风权限，未产生姓名。详细回执：\(name)
                """
                if let window, !closing { dialog.beginSheetModal(for:window,completionHandler:nil) }
            } catch {
                showNativeError("合成采集验收未完成，未打开任何录音设备。")
            }
        }
    }
    #endif

    @objc private func showAbout() {
        NSApp.orderFrontStandardAboutPanel(options: [.applicationName: "真实交互 · Vera"])
    }

    @objc private func showRecordingStatus() {
        window?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        pendingRecordingRoute = backgroundMeeting
        dispatchRecordingRoute()
    }

    private func dispatchRecordingRoute() {
        guard pageLoaded, isWorkbench(webView.url), let route = pendingRecordingRoute else { return }
        pendingRecordingRoute = nil
        guard route == backgroundMeeting, let data = try? JSONEncoder().encode(route),
              let encoded = String(data: data, encoding: .utf8) else { return }
        webView.evaluateJavaScript("window.dispatchEvent(new CustomEvent('zsjh-show-recording',{detail:\(encoded)}));", completionHandler: nil)
    }

    private var backgroundMeeting: String? { activeInput == "live" ? activeMeeting : nil }

    private func startRecordingStatusTimer() {
        recordingStatusTimer?.invalidate()
        let timer = Timer(timeInterval: 1, repeats: true) { [weak self] _ in
            Task { @MainActor [weak self] in self?.publishNativeState() }
        }
        RunLoop.main.add(timer, forMode: .common)
        recordingStatusTimer = timer
    }

    private func updateRecordingStatus() {
        guard backgroundMeeting != nil else {
            recordingStatusItem.title = "未在收听"
            statusRecordingItem.title = "未在收听"
            statusItem?.button?.title = "Vera"
            statusShowItem.title = "打开 Vera"
            statusStopItem.isEnabled = false
            return
        }
        let elapsed = recordingElapsed()
        let label: String
        switch captureState {
        case "starting": label = "正在连接音频"
        case "stopping": label = "正在保存录音"
        case "error": label = "录音状态异常"
        default: label = "正在录音"
        }
        recordingStatusItem.title = "\(label) · \(elapsed)"
        statusRecordingItem.title = recordingStatusItem.title
        statusItem?.button?.title = captureState == "listening" ? "● \(elapsed)" : "Vera · \(label)"
        statusShowItem.title = "回到录音会议"
        statusStopItem.isEnabled = canStop && helper?.isRunning == true
        statusStopItem.title = captureState == "error" ? "重试保存" : "停止并保存"
    }

    private func recordingElapsed() -> String {
        guard let started = captureStartedAt else { return "00:00" }
        let elapsed = (captureStoppedAt ?? .now).timeIntervalSince(started)
        return formatDuration(max(0, Int(elapsed * 1000)))
    }

    @objc private func checkForUpdate(_ sender: NSMenuItem) {
        if updates.prepared != nil {
            Task { await promptToInstallUpdate() }
            return
        }
        checkForUpdates(showResult: true)
    }

    private func handleUpdateStateChange() {
        let state = updates.payload["state"] as? String ?? ""
        let stateChanged = (state != updateLastPublishedState)
        updateLastPublishedState = state
        let now = ContinuousClock.now
        let isDownloadingProgress = (state == "downloading" && !stateChanged)
        let isFirstBytes = (updateLastPublishedBytes == 0 && updates.downloadedBytes > 0)
        let isBoundary = (updates.downloadedBytes <= 0)
            || isFirstBytes
            || (updates.totalBytes > 0 && updates.downloadedBytes >= updates.totalBytes)
        if !isDownloadingProgress || isBoundary
            || updateLastProgressPublish == nil
            || updateLastProgressPublish!.duration(to: now) >= .milliseconds(115) {
            updateLastProgressPublish = now
            updateLastPublishedBytes = updates.downloadedBytes
            publishNativeState()
        }
    }

    private func startUpdateChecks() {
        guard speakerQA == nil, updateTask == nil else { return }
        updates.didChange = { [weak self] in self?.handleUpdateStateChange() }
        updates.didPrepare = { [weak self] in Task { await self?.promptToInstallUpdate() } }
        updateReadinessTask = Task { [weak self] in
            while !Task.isCancelled {
                if let self, self.updates.prepared != nil, !self.updates.installing {
                    await self.refreshUpdateReadiness()
                    if self.updatePromptPending { await self.promptToInstallUpdate() }
                }
                do { try await Task.sleep(for: .seconds(5)) } catch { return }
            }
        }
        updateTask = Task { [weak self] in
            while !Task.isCancelled {
                guard let self, !self.closing else { return }
                await self.updates.check(automatically: true)
                do { try await Task.sleep(for: .seconds(VeraUpdateChecker.automaticInterval)) }
                catch { return }
            }
        }
    }

    @objc private func workspaceDidActivate(_ notification: Notification) {
        let app = notification.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
        invalidateSystemTrialIfNeeded(app?.bundleIdentifier)
    }

    private func invalidateSystemTrialIfNeeded(_ bundleID: String?) {
        // Core Audio taps have no reliable permission preflight. Recheck after
        // visiting System Settings, but keep the trial when stopping test playback.
        guard !readinessDevices.isEmpty, bundleID == "com.apple.systempreferences" else { return }
        systemAudioGeneration &+= 1
        if readinessProbe?["audioSource"] as? String == "system" {
            cancelReadiness(reason: "deviceChanged")
        }
    }

    func applicationDidBecomeActive(_ notification: Notification) {
        guard speakerQA == nil, pageLoaded, !closing else { return }
        if !readinessDevices.isEmpty {
            sendHelper(["command": "readiness_devices"])
        }
        Task { await updates.check(automatically: true) }
    }

    private func checkForUpdates(showResult: Bool) {
        guard speakerQA == nil, !updates.checking, !updates.preparing, !updates.installing, !closing else { return }
        if let coord = speakerLocalCoordinator { Task { await coord.wake() } }
        Task {
            guard !updates.checking else { return }
            await updates.retry()
            guard showResult, !closing else { return }
            if updates.available, updates.failure == nil { return }
            let alert = NSAlert()
            if let failure = updates.failure {
                alert.messageText = updates.available ? "更新未完成" : "未能检查更新"
                alert.informativeText = failure
            } else {
                alert.messageText = "当前没有更新"
                alert.informativeText = "已安装 build \(updates.currentBuild ?? 0)，最新正式版为 \(updates.latest?.tag_name ?? "未知")。"
            }
            alert.addButton(withTitle: "好")
            await alert.beginSheetModal(for: window)
        }
    }

    private var updateInstallBlockedReason: String {
        if readinessToken != nil { return "请先结束试音或本机转写检查。" }
        if activeMeeting != nil || beginningCapture || fileTask != nil || activeOutbox != nil {
            return "录音、导入或保存尚未完成，请完成后再安装更新。"
        }
        if !hostReady { return "会议服务尚未就绪，请稍后重试。" }
        return updateBackendBlockReason
    }

    private func refreshUpdateReadiness() async {
        var speakerBlocked = false
        do {
            let data = try await request("/live/v2/update-readiness")
            guard let readiness = try JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let allowed = readiness["can_install"] as? Bool, let reason = readiness["reason"] as? String,
                  allowed == reason.isEmpty else { throw DesktopError(message: "无法确认会议与任务状态。") }
            updateBackendBlockReason = reason
            speakerBlocked = !allowed && (reason.contains("发言人") || reason.contains("声纹"))
        } catch { updateBackendBlockReason = "无法确认会议与任务状态，请稍后重试。" }
        if speakerBlocked, let coord = speakerLocalCoordinator {
            await coord.wake()
        }
        publishNativeState()
    }

    private func promptToInstallUpdate() async {
        guard !updatePromptVisible, !updates.installing, !closing,
              let release = updates.latest, let source = updates.prepared, let window else { return }
        updatePromptPending = true
        guard window.attachedSheet == nil else { return }
        updatePromptVisible = true
        defer { updatePromptVisible = false }
        await refreshUpdateReadiness()
        guard !closing, window.attachedSheet == nil else { return }
        updatePromptPending = false
        let alert = NSAlert()
        alert.messageText = "新版 Vera 已下载"
        let reason = updateInstallBlockedReason
        alert.informativeText = "\(release.tag_name) 已下载并通过校验。现在安装并重新打开应用吗？会议文件和设置将保留。"
            + (reason.isEmpty ? "" : "\n\n" + reason)
        alert.addButton(withTitle: "安装并重新打开")
        alert.addButton(withTitle: "稍后")
        alert.buttons[0].isEnabled = reason.isEmpty
        guard await alert.beginSheetModal(for: window) == .alertFirstButtonReturn else { return }
        await refreshUpdateReadiness()
        guard updateInstallBlockedReason.isEmpty else { return }
        guard updates.latest?.tag_name == release.tag_name,
              updates.latest?.archive.digest == release.archive.digest,
              updates.prepared == source else {
            // A newer download can finish while the confirmation remains open.
            // Ask about that exact candidate before installing it.
            updatePromptPending = true
            return
        }
        await installPreparedUpdate()
    }

    private func installPreparedUpdate() async {
        guard !updates.installing, !closing, updateInstallBlockedReason.isEmpty,
              let source = updates.prepared, let release = updates.latest, let previousBuild = updates.currentBuild,
              let executable = Bundle.main.executableURL else { return }
        let process = Process()
        do {
            let plan = VeraUpdateInstallPlan(source: source, destination: Bundle.main.bundleURL,
                version: String(release.tag_name.dropFirst().components(separatedBy: "-build")[0]), build: release.build,
                previousBuild: previousBuild, team: try VeraUpdatePackage.signingTeam(Bundle.main.bundleURL), parentPID: getpid())
            try plan.preflight()
            let job = VeraUpdatePackage.cacheDirectory.appendingPathComponent("install-" + UUID().uuidString, isDirectory: true)
            try FileManager.default.createDirectory(at: job, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
            let planURL = job.appendingPathComponent("plan.json")
            try JSONEncoder().encode(plan).write(to: planURL, options: .atomic)
            process.executableURL = executable
            process.arguments = ["--install-update", planURL.path]
            process.environment = childEnvironment
            process.standardInput = FileHandle.nullDevice
            process.standardOutput = FileHandle.nullDevice
            process.standardError = FileHandle.nullDevice
            updates.installationStarted()
            try process.run()
            let deadline = Date().addingTimeInterval(10)
            while !FileManager.default.fileExists(atPath: planURL.appendingPathExtension("ready").path) {
                guard process.isRunning, Date() < deadline else { throw DesktopError(message: "安装程序未能启动，当前 App 未作更改。") }
                try await Task.sleep(for: .milliseconds(100))
            }
            await refreshUpdateReadiness()
            guard updateInstallBlockedReason.isEmpty else { throw DesktopError(message: updateInstallBlockedReason) }
            NSApp.terminate(nil)
        } catch {
            if process.isRunning { process.terminate() }
            updates.installationFailed(error)
            let alert = NSAlert()
            alert.messageText = "暂时无法安装更新"
            alert.informativeText = error.localizedDescription
            alert.addButton(withTitle: "好")
            alert.runModal()
        }
    }

    private func buildStartupView() {
        startupView.wantsLayer = true
        startupView.layer?.backgroundColor = NSColor.windowBackgroundColor.cgColor
        startupView.translatesAutoresizingMaskIntoConstraints = false
        startupSpinner.style = .spinning
        startupSpinner.controlSize = .regular
        startupSpinner.isDisplayedWhenStopped = false
        startupTitle.font = .systemFont(ofSize: 22, weight: .semibold)
        startupTitle.alignment = .center
        startupDetail.font = .systemFont(ofSize: 15)
        startupDetail.textColor = .secondaryLabelColor
        startupDetail.alignment = .center
        startupDetail.preferredMaxLayoutWidth = 520
        startupDetail.widthAnchor.constraint(equalToConstant: 520).isActive = true
        startupExit.bezelStyle = .rounded
        startupExit.target = NSApp
        startupExit.action = #selector(NSApplication.terminate(_:))
        startupExit.isHidden = true
        startupRetry.bezelStyle = .rounded
        startupRetry.target = self
        startupRetry.action = #selector(retryStartup)
        startupRetry.isHidden = true
        startupCopyDiagnostics.bezelStyle = .rounded
        startupCopyDiagnostics.target = self
        startupCopyDiagnostics.action = #selector(copyDiagnostics)
        startupCopyDiagnostics.isHidden = true
        let actions = NSStackView(views: [startupRetry, startupCopyDiagnostics, startupExit])
        actions.orientation = .horizontal
        actions.spacing = 8
        let stack = NSStackView(views: [startupSpinner, startupTitle, startupDetail, actions])
        stack.orientation = .vertical; stack.alignment = .centerX; stack.spacing = 14
        stack.translatesAutoresizingMaskIntoConstraints = false
        startupView.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.centerXAnchor.constraint(equalTo: startupView.centerXAnchor),
            stack.centerYAnchor.constraint(equalTo: startupView.centerYAnchor),
        ])
        showStartupProgress("正在准备本机工作区…")
    }

    private func attachStartupView() {
        guard startupView.superview == nil, let root = window?.contentView else { return }
        root.addSubview(startupView)
        NSLayoutConstraint.activate([
            startupView.topAnchor.constraint(equalTo: root.topAnchor),
            startupView.leadingAnchor.constraint(equalTo: root.leadingAnchor),
            startupView.trailingAnchor.constraint(equalTo: root.trailingAnchor),
            startupView.bottomAnchor.constraint(equalTo: root.bottomAnchor),
        ])
    }

    private func showStartupProgress(_ message: String) {
        guard !closing, !startupFailed else { return }
        attachStartupView()
        startupTitle.stringValue = "正在打开工作区"
        startupDetail.stringValue = message
        startupExit.isHidden = true
        startupRetry.isHidden = true
        startupCopyDiagnostics.isHidden = true
        startupSpinner.startAnimation(nil)
    }

    private func showStartupFailure(_ message: String) {
        guard !closing else { return }
        stopTranscriptPlayback()
        workbenchConnectionTimeout?.cancel()
        startupFailed = true
        recoveryMessage = message
        diagnosticsCopied = false
        attachStartupView()
        startupSpinner.stopAnimation(nil)
        startupTitle.stringValue = "无法打开工作区"
        let guidance = backgroundMeeting != nil && captureState == "listening"
            ? "录音仍在后台进行，可从菜单栏停止并保存。你也可以重试连接页面。"
            : "可以重试连接，或复制诊断信息后继续排查。"
        startupDetail.stringValue = message + "\n" + guidance
        startupExit.isHidden = false
        startupRetry.isHidden = false
        startupCopyDiagnostics.title = "复制诊断信息"
        startupCopyDiagnostics.isHidden = false
        publishNativeState()
    }

    @objc private func retryStartup() {
        guard !closing, !initialStartupInProgress, !recoveryInProgress else { return }
        if hostReady {
            reloadWorkbench()
            return
        }
        reconnectHost()
    }

    private var canReloadWorkbench: Bool { hostReady && !quitting && !recoveryInProgress && !updates.installing }

    private func reloadWorkbench() {
        guard canReloadWorkbench else { return }
        startupFailed = false
        showStartupProgress("正在重新加载页面…")
        if !isWorkbench(webView.url) || webView.reload() == nil { loadWorkbench() }
    }

    @objc private func copyDiagnostics() {
        guard speakerQA == nil else { return }
        let lines = [
            "Vera 本机诊断",
            "版本：\(updates.currentVersion) · 构建 \(updates.currentBuild.map(String.init) ?? "未知")",
            "工作台页面：\(pageLoaded ? "已加载" : "未加载")",
            "本机服务：\(backend?.isRunning == true ? "运行中" : "已停止")",
            "音频组件：\(helper?.isRunning == true ? "运行中" : "已停止")",
            "音频桥接：\(bridgeFailed ? "不可用" : "未报告故障")",
            "录音状态：\(captureState)",
            "服务错误类型：\(backendFailureKind.isEmpty ? "无" : backendFailureKind)",
        ]
        NSPasteboard.general.clearContents()
        if NSPasteboard.general.setString(lines.joined(separator: "\n"), forType: .string) {
            if startupFailed { startupCopyDiagnostics.title = "已复制诊断信息" }
            diagnosticsCopied = true
            publishNativeState()
        }
    }

    private var canReconnectBackend: Bool {
        guard speakerQA == nil, readinessToken == nil, !closing, !quitting, !initialStartupInProgress,
              !recoveryInProgress, !beginningCapture, !updates.installing else { return false }
        if activeMeeting == nil, activeOutbox == nil { return true }
        guard activeOutbox != nil, activeInput == "live" else { return false }
        if helper?.isRunning != true { return true }
        // A stopped helper can finish sealing while the backend restarts.
        return captureInputsStopped && !bridgeFailed && backend?.isRunning != true
    }

    private func teardownSpeakerLocalCoordinator() {
        if let sid = activeSpeakerSessionID, let epoch = activeEpoch {
            sendHelper(["command": "speaker_stop", "capture_epoch": epoch, "speaker_session_id": sid])
        }
        cancelSpeakerAttachment()
        activeSpeakerSessionID = nil
        activeSpeakerSources = []
        speakerLiveWarning = nil
        speakerLocalTask?.cancel()
        speakerLocalTask = nil
        if let coord = speakerLocalCoordinator {
            speakerLocalCoordinator = nil
            Task { await coord.shutdown() }
        }
        if closing {
            VeraChildProcessRegistry.terminateDirectManagedChildrenSynchronously(names: ["SpeakerWorker"])
            VeraChildProcessRegistry.cleanupStaleLiveSocketDirectories()
        }
        speakerLocalToken = ""
        supportsSpeakerLocalWake = false
    }

    private func handleCoordinatorLiveRevoked(meetingID: String, epoch: String, sessionID: String?, unexpected: Bool = false) {
        guard activeMeeting == meetingID, let sessionID else { return }
        disconnectSpeaker(sessionID: sessionID, epoch: epoch, warn: unexpected)
    }

    private func reconnectHost() {
        guard canReconnectBackend else { return }
        stopTranscriptPlayback()
        if let url = webView?.url, isWorkbench(url) {
            recoveryFragment = URLComponents(url: url, resolvingAgainstBaseURL: false)?.percentEncodedFragment
        }
        let hadActiveOutboxAtStart = activeOutbox != nil
        let preserveHelper = activeOutbox != nil && captureInputsStopped && !bridgeFailed && helper?.isRunning == true
        let previousBackend = backend
        let previousHelper = preserveHelper ? nil : helper
        teardownSpeakerLocalCoordinator()
        recoveryInProgress = true
        startupFailed = false
        recoveryMessage = "正在重新连接本机服务…"
        diagnosticsCopied = false
        publishNativeState()
        pageLoaded = false
        backend = nil
        if previousBackend?.isRunning == true { previousBackend?.terminate() }
        if !preserveHelper {
            helper = nil
            try? helperInput?.close(); helperInput = nil
        }
        showStartupProgress("正在重新连接本机服务…")
        Task { [weak self] in
            guard let self else { return }
            defer { self.recoveryInProgress = false; self.publishNativeState() }
            self.replayTask?.cancel()
            self.outboxTask?.cancel()
            await self.outboxTask?.value
            await self.replayTask?.value
            var startedReconnectBoot = false
            do {
                for _ in 0..<20 {
                    if previousBackend?.isRunning != true, previousHelper?.isRunning != true { break }
                    try await Task.sleep(for: .milliseconds(100))
                }
                guard !self.closing else { return }
                guard previousBackend?.isRunning != true, previousHelper?.isRunning != true else {
                    self.backend = previousBackend
                    if !preserveHelper { self.helper = previousHelper }
                    throw DesktopError(message: "本机组件仍在退出，请重试连接。")
                }
                startedReconnectBoot = true
                self.bridgeFailed = false
                self.backendFailureKind = ""
                self.port = 0
                self.speechTestID = nil
                try await self.bootBackend()
                guard !self.closing else { return }
                if self.helper?.isRunning != true {
                    self.bridgeFailed = false
                    self.releaseInterruptedCapture()
                    try self.launchHelper()
                }
                guard self.hostReady else { throw DesktopError(message: "本机组件尚未就绪，请重试连接。") }
                self.resumeCaptureDeliveryAfterReconnect()
                self.startupFailed = false
                self.loadWorkbench(fragment: self.recoveryFragment)
                Task { [weak self] in try? await self?.refreshSpeechConfiguration() }
                if self.activeOutbox == nil {
                    self.status = "本机服务已重新连接"
                    self.checkModel()
                    // A failed first launch can precede the initial model probes.
                    if self.qwenModelSnapshot == nil { self.checkQwenModel() }
                    if self.speakerModelSnapshot == nil { self.checkSpeakerModels() }
                }
            } catch {
                if startedReconnectBoot, self.activeOutbox == nil {
                    let tornDownBackend = self.teardownStartupBackend()
                    let tornDownHelper = preserveHelper ? nil : self.teardownStartupHelper()
                    self.bridgeFailed = false
                    if !hadActiveOutboxAtStart, self.captureState == "error" {
                        self.captureState = "idle"
                    }
                    await self.waitForStartupProcessesToExit(backend: tornDownBackend, helper: tornDownHelper)
                }
                self.status = error.localizedDescription
                self.showStartupFailure(error.localizedDescription)
            }
        }
    }

    private func resumeCaptureDeliveryAfterReconnect() {
        guard !privateStateRejected else { return }
        // The general sweep skips the active journal. Reattach it explicitly
        // after the replacement backend authenticated; never infer an ACK.
        if let directory = activeOutbox, let epoch = activeEpoch, let meeting = activeMeeting,
           directory.lastPathComponent == epoch,
           let manifest = try? CaptureEventOutbox.Manifest.read(from: directory),
           manifest.epoch == epoch, manifest.meetingID == meeting {
            processActiveOutbox(manifest, directory: directory)
        }
        replaySavedCaptures()
    }

    private func releaseInterruptedCapture() {
        guard let activeOutbox, (try? CaptureEventOutbox.Seal.read(from: activeOutbox)) == nil else { return }
        // Replay will deliver the pending events, then keep the unsealed log.
        // An input process that died cannot attest to successful finalization.
        outboxTask?.cancel(); stopWatchdog?.cancel(); healthTask?.cancel()
        captureFinish = "failed"; captureFinishMeetingId = activeMeeting
        captureProblem = "上次录音已中断，部分内容尚未确认保存。请检查会议文件。"
        captureProblemCode = "capture_interrupted"
        pendingInterims.removeAll()
        self.activeOutbox = nil; activeEpoch = nil; activeMeeting = nil
        captureState = "error"
    }

    private func arguments() -> [String] {
        ["--state-dir", stateDirectory.path, "--env-file", stateDirectory.appendingPathComponent("workbench.env").path,
         "--output-root", outputRoot.path]
    }

    private static func makeSpeakerQABaseEnvironment(
        speakerQA: SpeakerQAWorkspace,
        stateDirectory: URL,
        outputRoot: URL
    ) -> [String: String] {
        [
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": speakerQA.root.appendingPathComponent("home").path,
            "TMPDIR": speakerQA.root.appendingPathComponent("tmp").path,
            "VERA_WORKBENCH_STATE_DIR": stateDirectory.path,
            "VERA_WORKBENCH_OUTPUT_ROOT": outputRoot.path,
            "VERA_MINUTES_V2": "0",
        ]
    }

    private func bootBackend(onAsyncWaitStarted: (() -> Void)? = nil) async throws {
        captureStateEndpointUnsupported = false
        audioBatchEndpointUnsupported = false
        meetingStateETagCache.removeAll()
        clearKnownEndedMeetings()
        refreshLatchedMinutesV2()
        let backendEnvironment: [String: String]
        do {
            if let speakerQA {
                let base = Self.makeSpeakerQABaseEnvironment(
                    speakerQA: speakerQA,
                    stateDirectory: stateDirectory,
                    outputRoot: outputRoot
                )
                backendEnvironment = try Self.makeBackendEnvironment(hostEnvironment:[:],baseEnvironment:base)
            } else {
                backendEnvironment = try Self.makeBackendEnvironment(baseEnvironment:childEnvironment)
            }
        } catch {
            backendFailureKind = "ValueError"
            FileHandle.standardError.write(Data((Self.invalidFinishedMemoryAskOptOutMessage + "\n").utf8))
            throw error
        }
        let executable: URL
        if let override = backendExecutableOverride {
            executable = override
        } else {
            guard let resources = Bundle.main.resourceURL else { throw DesktopError(message: "请从已打包的真实交互 App 启动。") }
            executable = resources.appendingPathComponent("backend/zsjh-workbench-backend")
        }
        guard FileManager.default.isExecutableFile(atPath: executable.path) else { throw DesktopError(message: "应用包缺少本机服务，请重新构建。") }
        var notifiedAsyncWait = false
        let notifyAsyncWaitOnce = {
            guard !notifiedAsyncWait else { return }
            notifiedAsyncWait = true
            onAsyncWaitStarted?()
        }
        if !FileManager.default.fileExists(atPath: stateDirectory.appendingPathComponent("credentials.json").path) {
            guard speakerQA?.cleanupOnly != true else {
                throw DesktopError(message:"原隔离工作区不存在；不会创建或恢复发言人资料。")
            }
            showStartupProgress("正在创建本机工作区…")
            notifyAsyncWaitOnce()
            try await runInitialization(executable, environment: backendEnvironment)
            guard !closing else { throw CancellationError() }
        }
        showStartupProgress("正在启动本机服务…")
        let process = Process()
        let output = Pipe()
        let diagnostic = Pipe()
        process.executableURL = executable
        process.environment = backendEnvironment
        let inputMode = speakerQA?.cleanupOnly == true ? "--existing-speaker-cleanup" : "--audio"
        process.arguments = ["serve"] + arguments() + ["--port", "0", "--desktop", inputMode]
        process.standardInput = FileHandle.nullDevice
        #if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB
        let vaultInput: Pipe? = speakerQA?.cleanupOnly == false ? Pipe() : nil
        if let vaultInput {
            var random = SystemRandomNumberGenerator()
            func privateToken() -> String {
                Data((0..<32).map { _ in UInt8.random(in:.min ... .max,using:&random) })
                    .base64EncodedString().replacingOccurrences(of:"+",with:"-")
                    .replacingOccurrences(of:"/",with:"_").replacingOccurrences(of:"=",with:"")
            }
            speakerQAVaultToken = privateToken()
            #if VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
            if speakerQALiveMeetingID() != nil { speakerQALiveToken = privateToken() }
            #endif
            process.standardInput = vaultInput
        }
        #endif
        process.standardOutput = output
        process.standardError = diagnostic
        backend = process
        process.terminationHandler = { [weak self] process in
            Task { @MainActor in self?.backendExited(process) }
        }
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            readyWaiter = continuation
            do {
                try process.run()
                #if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB
                if let vaultInput, let token = speakerQAVaultToken {
                    do {
                        #if VERA_SPEAKER_MATCH_QA
                        var request = token + "\nmatch-qa-v1\n"
                        #if VERA_SPEAKER_LIVE_MATCH_QA
                        if let speakerQALiveToken { request += "live-match-qa-v1:" + speakerQALiveToken + "\n" }
                        #endif
                        #else
                        let request = token + "\n"
                        #endif
                        try vaultInput.fileHandleForWriting.write(contentsOf:Data(request.utf8))
                        try vaultInput.fileHandleForWriting.close()
                    } catch {
                        try? vaultInput.fileHandleForWriting.close()
                        speakerQAVaultToken = nil
                        process.terminate()
                        throw error
                    }
                }
                #endif
                LineReader(diagnostic.fileHandleForReading).startBatch(batch: { [weak self, weak process] lines in
                    var lastKind: String? = nil
                    for data in lines {
                        let line = String(data: data, encoding: .utf8) ?? ""
                        if let kind = Self.parseDiagnosticFailureKind(line) {
                            lastKind = kind
                        }
                    }
                    if let kind = lastKind {
                        deliverToMain {
                            guard let self, let process, self.backend === process else { return }
                            self.backendFailureKind = kind
                        }
                    }
                }, ended: {})
                LineReader(output.fileHandleForReading).startBatch(batch: { [weak self, weak process] lines in
                    deliverToMain {
                        guard let self, let process, self.backend === process else { return }
                        for data in lines {
                            self.backendLine(data)
                        }
                    }
                // EOF can precede process exit. Only the exit handler interprets
                // the startup error; the timer still bounds a stuck process.
                }, ended: {})
                Task { [weak self, weak process] in
                    try? await Task.sleep(for: .seconds(45))
                    guard let self, let process, self.backend === process, self.readyWaiter != nil else { return }
                    self.completeReady(DesktopError(message: "本机服务启动超时，尚未收听。"))
                    if process.isRunning { process.terminate() }
                }
                notifyAsyncWaitOnce()
            } catch { completeReady(DesktopError(message: "无法启动本机服务。")) }
        }
    }

    // EX_CONFIG is the CLI's stable private-state-policy rejection.
    private nonisolated static let privateStateExitStatus: Int32 = 78
    private nonisolated static let privateStateError = "Vera 无法使用当前状态目录。请使用仅自己可写的本地目录，并检查上级目录权限。"

    private func makeInitializationProcess(
        _ executable: URL,
        environment: [String: String],
        standardError: Any = FileHandle.nullDevice
    ) -> Process {
        let process = Process()
        process.executableURL = executable; process.arguments = ["init"] + arguments()
        process.environment = environment
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = FileHandle.nullDevice; process.standardError = standardError
        return process
    }

    private func runInitialization(_ executable: URL, environment: [String: String]) async throws {
        let diagnostic = Pipe()
        let process = makeInitializationProcess(executable, environment: environment, standardError: diagnostic)
        backend = process
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            final class InitOutcomeBox: @unchecked Sendable {
                let lock = NSLock()
                var detectedKind: String?
                var terminationStatus: Int32?
                var pipeEnded = false
                var resumed = false
            }
            let box = InitOutcomeBox()

            @Sendable func settleIfReady(forcePipeEnd: Bool = false) {
                var decision: (Int32, String?)?
                box.lock.lock()
                if forcePipeEnd { box.pipeEnded = true }
                if !box.resumed, let status = box.terminationStatus, box.pipeEnded {
                    box.resumed = true
                    decision = (status, box.detectedKind)
                }
                box.lock.unlock()
                guard let (status, kind) = decision else { return }
                if status == 0 {
                    continuation.resume()
                    return
                }
                Task { @MainActor in
                    if status == Self.privateStateExitStatus {
                        if self.backend === process { self.rejectPrivateState() }
                        continuation.resume(throwing: DesktopError(message: Self.privateStateError))
                    } else if status == Self.configurationExitStatus || kind == "ValueError" {
                        if self.backend === process { self.backendFailureKind = kind ?? "ValueError" }
                        continuation.resume(throwing: DesktopError(message: Self.invalidInitializationConfigError))
                    } else {
                        if let kind, self.backend === process { self.backendFailureKind = kind }
                        continuation.resume(throwing: DesktopError(message: "无法初始化私有工作区，请检查目录权限。"))
                    }
                }
            }

            process.terminationHandler = { result in
                box.lock.lock()
                box.terminationStatus = result.terminationStatus
                box.lock.unlock()
                settleIfReady()
                Task {
                    try? await Task.sleep(for: .milliseconds(200))
                    settleIfReady(forcePipeEnd: true)
                }
            }
            do {
                try process.run()
                LineReader(diagnostic.fileHandleForReading).start(line: { data in
                    let line = String(data: data, encoding: .utf8) ?? ""
                    if let kind = Self.parseDiagnosticFailureKind(line) {
                        box.lock.lock()
                        if box.detectedKind == nil { box.detectedKind = kind }
                        box.lock.unlock()
                    }
                }, ended: {
                    box.lock.lock()
                    box.pipeEnded = true
                    box.lock.unlock()
                    settleIfReady()
                })
            } catch {
                try? diagnostic.fileHandleForWriting.close()
                try? diagnostic.fileHandleForReading.close()
                box.lock.lock()
                let shouldResume = !box.resumed
                box.resumed = true
                box.lock.unlock()
                if shouldResume {
                    continuation.resume(throwing: DesktopError(message: "无法运行工作区初始化。"))
                }
            }
            Task {
                try? await Task.sleep(for: .seconds(30))
                if process.isRunning { process.terminate() }
            }
        }
    }

    private func backendLine(_ data: Data) {
        guard readyWaiter != nil else {
            // The first serve() tick reads work queued before coordinator startup.
            guard supportsSpeakerLocalWake, !closing, let coord = speakerLocalCoordinator,
                  data == Data(#"{"type":"speaker_local_wake"}"#.utf8) else { return }
            Task { await coord.wake() }
            return
        }
        guard let value = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              value["type"] as? String == "ready", let candidate = value["port"] as? Int, (1...65_535).contains(candidate),
              let owner = value["owner_token"] as? String, !owner.isEmpty,
              let agent = value["agent_token"] as? String, !agent.isEmpty else { return }
        #if VERA_SPEAKER_QA
        if speakerQA?.cleanupOnly == true {
            guard let token = value["speaker_cleanup_token"] as? String, token.utf8.count == 43,
                  (value["speech_token"] as? String ?? "").isEmpty else {
                completeReady(DesktopError(message:"本机清理握手不可用；未启动发言人处理。"))
                backend?.terminate()
                return
            }
            speakerCleanupToken = token
        }
        #endif
        privateStateRejected = false
        port = candidate; ownerToken = owner; agentToken = agent
        speechToken = value["speech_token"] as? String ?? ""
        speakerLocalToken = value["speaker_local_token"] as? String ?? ""
        supportsSpeakerLocalWake = !speakerLocalToken.isEmpty && value["speaker_local_wake"] as? Bool == true
        completeReady(nil)
    }

    private func completeReady(_ error: Error?) {
        let continuation = readyWaiter; readyWaiter = nil
        if let error { continuation?.resume(throwing: error) } else { continuation?.resume() }
    }

    private func rejectPrivateState() {
        privateStateRejected = true
        outboxTask?.cancel(); replayTask?.cancel()
        failBridge(Self.privateStateError)
        startItem.isEnabled = false
    }

    private func backendExited(_ process: Process) {
        guard !closing, backend === process else { return }
        teardownSpeakerLocalCoordinator()
        #if VERA_SPEAKER_QA
        speakerCleanupTask?.cancel(); speakerCleanupTask = nil
        speakerCleanupToken = nil
        #endif
        #if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB
        speakerQAVaultTask?.cancel(); speakerQAVaultTask = nil
        speakerQAVaultToken = nil
        #endif
        #if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB && VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
        speakerQALiveMatch?.cancel(); speakerQALiveMatch=nil
        speakerQALiveToken=nil; speakerQALiveVault=nil
        if let capture=speakerQALiveCapture {
            capture.revoke()
            speakerQALiveCapture=nil
            Task { await capture.stop() }
        }
        #endif
        if process.terminationStatus == Self.privateStateExitStatus {
            rejectPrivateState()
            completeReady(DesktopError(message: Self.privateStateError))
            return
        }
        completeReady(DesktopError(message: "本机服务已退出。"))
        let detail = [backendFailureKind, "退出码 \(process.terminationStatus)"].filter { !$0.isEmpty }.joined(separator: " · ")
        if activeMeeting != nil, activeInput == "live" {
            recoveryMessage = "本机服务中断。请先停止录音，再重连服务以恢复保存。"
            status = "本机服务中断。录音继续，转写等待保存。"
            revokeSpeech()
        } else {
            failBridge(detail.isEmpty ? "本机服务已停止。" : "本机服务已停止（\(detail)）。")
        }
        startItem.isEnabled = false
    }

    private func restrictQAWebKit(in qa: SpeakerQAWorkspace) async throws {
        let source = #"""
        [{"trigger":{"url-filter":"^http://"},"action":{"type":"block"}},
         {"trigger":{"url-filter":"^https://"},"action":{"type":"block"}},
         {"trigger":{"url-filter":"^ws://"},"action":{"type":"block"}},
         {"trigger":{"url-filter":"^wss://"},"action":{"type":"block"}},
         {"trigger":{"url-filter":"^http://127[.]0[.]0[.]1:\#(port)/"},"action":{"type":"ignore-previous-rules"}}]
        """#
        let directory = qa.root.appendingPathComponent("tmp/rules",isDirectory:true)
        guard let store = WKContentRuleListStore(url:directory) else {
            throw DesktopError(message:"无法建立隔离验收的网页请求限制。")
        }
        guard let rules = try await store.compileContentRuleList(
            forIdentifier:"vera-speaker-qa-loopback", encodedContentRuleList:source) else {
            throw DesktopError(message:"网页请求限制未能启用。")
        }
        webView.configuration.userContentController.add(rules)
    }

    private func loadWorkbench(fragment: String? = nil) {
        guard let webView else { return }
        if speakerQA == nil, relistenTimer == nil {
            relistenTimer = Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { [weak self] _ in
                Task { @MainActor in self?.claimRelistenIfIdle() }
            }
            relistenTimer?.tolerance = 5
        }
        let encoded = String(data: try! JSONSerialization.data(withJSONObject: [ownerToken]), encoding: .utf8)!
        let theme = String(data: try! JSONSerialization.data(withJSONObject: [themePreference]), encoding: .utf8)!
        let layout = String(data: try! JSONSerialization.data(withJSONObject: [layoutPreference]), encoding: .utf8)!
        let density = String(data: try! JSONSerialization.data(withJSONObject: [densityPreference]), encoding: .utf8)!
        let script = """
        if (location.origin === 'http://127.0.0.1:\(port)' && location.pathname === '/workbench') {
            window.__ZSJH_WORKBENCH_ACCESS__ = \(encoded)[0];
            window.__ZSJH_THEME_PREFERENCE__ = \(theme)[0];
            window.__ZSJH_LAYOUT_PREFERENCE__ = \(layout)[0];
            window.__ZSJH_DENSITY_PREFERENCE__ = \(density)[0];
        }
        """
        let scripts = webView.configuration.userContentController
        scripts.removeAllUserScripts()
        scripts.addUserScript(WKUserScript(source: script, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        var destination = URLComponents(string: "http://127.0.0.1:\(port)/workbench")!
        destination.percentEncodedFragment = fragment
        webView.load(URLRequest(url: destination.url!))
    }

    private func isLocal(_ url: URL) -> Bool {
        url.scheme == "http" && url.host == "127.0.0.1" && url.port == port && url.user == nil && url.password == nil
    }

    private func isWorkbench(_ url: URL?) -> Bool {
        guard let url else { return false }
        return isLocal(url) && url.path == "/workbench"
    }

    private func isWorkbenchFrame(_ frame: WKFrameInfo) -> Bool {
        let origin = frame.securityOrigin
        return frame.isMainFrame && frame.webView === webView && isWorkbench(frame.request.url)
            && origin.protocol == "http" && origin.host == "127.0.0.1" && origin.port == port
    }

    private var hostReady: Bool {
        !closing && !bridgeFailed && port > 0 && backend?.isRunning == true && (speakerQA != nil || helper?.isRunning == true)
    }

    private var isQwenInstalled: Bool {
        qwenModelSnapshot?.status == "installed"
    }

    private var isSpeakerModelsInstalled: Bool {
        speakerModelSnapshot?.status == "installed"
    }

    private var speakerModelsPayload: [String: Any] {
        guard let snap = speakerModelSnapshot else {
            return [
                "status": "unknown",
                "supportedArchitecture": SpeakerModelManager.isAppleSilicon,
                "downloadedBytes": 0,
                "totalBytes": SpeakerModelManifest.totalBytes,
                "speedBytesPerSec": 0,
                "activeSourceLabel": NSNull(),
                "hasLocalCache": false,
                "freeDiskBytes": 0,
                "errorMessage": NSNull(),
            ]
        }
        return [
            "status": snap.status,
            "supportedArchitecture": snap.supportedArchitecture,
            "downloadedBytes": snap.downloadedBytes,
            "totalBytes": snap.totalBytes,
            "speedBytesPerSec": snap.speedBytesPerSec,
            "activeSourceLabel": snap.activeSourceLabel as Any? ?? NSNull(),
            "hasLocalCache": snap.hasLocalCache,
            "freeDiskBytes": snap.freeDiskBytes,
            "errorMessage": snap.errorMessage as Any? ?? NSNull(),
        ]
    }

    private var qwenModelPayload: [String: Any] {
        guard let snap = qwenModelSnapshot else {
            return [
                "status": "unknown",
                "supportedArchitecture": QwenModelManager.isAppleSilicon,
                "downloadedBytes": 0,
                "totalBytes": QwenModelManifest.totalBytes,
                "speedBytesPerSec": 0,
                "activeSourceLabel": NSNull(),
                "hasLocalCache": false,
                "lowMemoryWarning": ProcessInfo.processInfo.physicalMemory < QwenModelManifest.recommendedMemoryBytes,
                "freeDiskBytes": 0,
                "errorMessage": NSNull(),
                "verifyingProbe": qwenVerifyRunning,
                "probe": qwenProbeResult as Any? ?? NSNull(),
            ]
        }
        return [
            "status": snap.status,
            "supportedArchitecture": snap.supportedArchitecture,
            "downloadedBytes": snap.downloadedBytes,
            "totalBytes": snap.totalBytes,
            "speedBytesPerSec": snap.speedBytesPerSec,
            "activeSourceLabel": snap.activeSourceLabel as Any? ?? NSNull(),
            "hasLocalCache": snap.hasLocalCache,
            "lowMemoryWarning": snap.lowMemoryWarning,
            "freeDiskBytes": snap.freeDiskBytes,
            "errorMessage": snap.errorMessage as Any? ?? NSNull(),
            "verifyingProbe": qwenVerifyRunning,
            "probe": qwenProbeResult as Any? ?? NSNull(),
        ]
    }

    private var canPrepareSpeech: Bool {
        speakerQA == nil && hostReady && pageLoaded && !quitting && activeMeeting == nil && !beginningCapture && !updates.installing
            && !qwenVerifyRunning && !qwenMutatingModel && readinessToken == nil
    }

    private var canStart: Bool {
        #if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB && VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
        if speakerQA != nil { return speakerQALiveToken != nil && speakerQALiveVault != nil && hostReady && pageLoaded
                                  && activeMeeting == nil && !beginningCapture && !closing }
        #endif
        return canPrepareSpeech
            && (speechLiveProvider == "apple_local" ? modelState == "installed"
                : speechLiveProvider == "qwen_local" ? isQwenInstalled
                : speechLiveReady)
    }

    private var canStop: Bool {
        activeMeeting != nil && captureState != "stopping" && captureState != "stopped" && !closing
    }

    private var canImport: Bool {
        canPrepareSpeech
            && (speechFileProvider == "apple_local" ? fileModelState == "installed"
                : speechFileProvider == "qwen_local" ? isQwenInstalled
                : speechFileReady)
    }

    private func applyThemePreference(_ value: String) {
        let preference = ["system", "light", "dark"].contains(value) ? value : "system"
        themePreference = preference
        preferences?.set(preference, forKey: "themePreference")
        NSApp.appearance = preference == "system" ? nil : NSAppearance(named: preference == "dark" ? .darkAqua : .aqua)
    }

    private func publishNativeState() {
        updates.installBlockedReason = updateInstallBlockedReason
        updateItem.isEnabled = !updates.checking && !updates.preparing && !updates.installing
        if updates.prepareStage == .verifying {
            updateItem.title = "正在验证更新包…"
        } else if updates.prepareStage == .downloading {
            updateItem.title = "正在下载更新…"
        } else if updates.preparing {
            updateItem.title = "正在准备更新…"
        } else if updates.prepared != nil {
            updateItem.title = "安装已下载的更新…"
        } else if updates.checking {
            updateItem.title = "正在检查更新…"
        } else {
            updateItem.title = "检查更新…"
        }
        startItem.isEnabled = canStart; stopItem.isEnabled = canStop
        modelItem.isEnabled = speakerQA == nil && hostReady
        updateItem.isEnabled = speakerQA == nil && updateItem.isEnabled
        installItem.isEnabled = speakerQA == nil && hostReady && activeMeeting == nil && !beginningCapture
            && readinessToken == nil
            && ![modelState, fileModelState].contains("downloading")
            && [modelState, fileModelState].contains(where: { ["downloadable", "unknown"].contains($0) })
        updateRecordingStatus()
        guard let webView, pageLoaded, isWorkbench(webView.url), !closing else { return }
        let recoveryFailed = startupFailed || bridgeFailed || !hostReady
        let recoveryState = recoveryInProgress && !startupFailed ? "retrying" : recoveryFailed ? "failed" : "ready"
        var payload: [String: Any] = [
            "ready": hostReady, "captureState": captureState, "status": status,
            "recoveryState": recoveryState, "recoveryMessage": recoveryMessage as Any? ?? NSNull(),
            "diagnosticsCopied": diagnosticsCopied,
            "canReloadWorkbench": canReloadWorkbench, "canReconnectBackend": canReconnectBackend,
            "themePreference": themePreference,
            "layoutPreference": layoutPreference,
            "densityPreference": densityPreference,
            "updates": updates.payload,
            "meetingId": activeMeeting.map { $0 as Any } ?? NSNull(), "modelState": modelState,
            "qwenModel": qwenModelPayload,
            "speakerModels": speakerModelsPayload,
            // Product speaker-memory status (local suggestion-only beta, default opt-in off).
            "speakerMemory": [
                "protocolVersion": 2,
                "liveWarning": speakerLiveWarning as Any? ?? NSNull(),
                "diarizationAvailable": speakerQA == nil && isSpeakerModelsInstalled,
                "voiceProfilesAvailable": speakerQA == nil && isSpeakerModelsInstalled,
                "mode": "local_suggestion_beta",
                "reason": speakerQA != nil ? "qa_isolated" : (isSpeakerModelsInstalled ? "ready" : "models_not_installed"),
            ] as [String: Any],
            "speechLiveProvider": speechLiveProvider, "speechFileProvider": speechFileProvider,
            "localOnlySwitch": localOnlySwitchState as Any? ?? NSNull(),
            "captureProvider": activeLiveProvider as Any? ?? NSNull(),
            "captureFinish": captureFinish as Any? ?? NSNull(),
            "captureEpoch": activeEpoch as Any? ?? NSNull(),
            "captureFinishMeetingId": captureFinishMeetingId as Any? ?? NSNull(),
            "speechTestError": speechTestError as Any? ?? NSNull(),
            "readinessProbe": readinessProbe as Any? ?? NSNull(),
            "readinessBusy": readinessToken != nil,
            "systemAudioGeneration": systemAudioGeneration,
            "transcription": transcription,
            "canStart": canStart, "canStop": canStop,
            "backgroundRecording": backgroundMeeting.map { ["meetingId": $0, "captureState": captureState, "status": status,
                "elapsed": recordingElapsed()] as [String: Any] } as Any? ?? NSNull(),
            "canSelectSource": speakerQA == nil && hostReady && activeMeeting == nil && !beginningCapture,
            "canImport": canImport, "fileModelState": fileModelState,
            "inputKind": activeInput, "audioFileError": selectedAudioError,
            "audioSource": liveInput.input.rawValue, "audioSourceRevision": liveInput.revision,
            "sourceLevels": sourceLevels, "sourceFrames": sourceFrames,
            "routeStates": routeStates, "routeRequiresConsent": routeRequiresConsent,
            "captureProblem": captureProblem as Any? ?? NSNull(), "captureProblemCode": captureProblemCode as Any? ?? NSNull(),
            "lastMeetingId": lastMeeting as Any? ?? NSNull(),
            "audioFile": selectedAudio.map { ["id": $0.id, "name": $0.info.name,
                "durationMS": $0.info.durationMS, "bytes": $0.info.bytes, "digest": $0.digest] as [String: Any] } as Any? ?? NSNull(),
        ]
        for (key, value) in readinessDevices { payload[key] = value }
        if let audioSelectionRequestID { payload["audioSelectionRequestId"] = audioSelectionRequestID }
        #if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB && VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
        if speakerQALiveToken != nil,speakerQALiveVault != nil,let mid=speakerQALiveMeetingID() {
            payload["speakerLiveQA"]=["enabled":true,"availableMeetingId":mid]
        }
        #endif
        guard let data = try? JSONSerialization.data(withJSONObject: payload),
              let encoded = String(data: data, encoding: .utf8) else { return }
        webView.evaluateJavaScript("window.__ZSJH_NATIVE__=\(encoded);window.dispatchEvent(new CustomEvent('zsjh-native-state',{detail:window.__ZSJH_NATIVE__}));", completionHandler: nil)
    }

    func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
        cancelReadiness()
        stopTranscriptPlayback()
        workbenchConnectionTimeout?.cancel()
        workbenchConnected = false
        pageLoaded = false; publishNativeState()
        showStartupProgress("正在加载应用…")
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        pageLoaded = isWorkbench(webView.url)
        guard !startupFailed else { return }
        guard pageLoaded, hostReady else {
            showStartupFailure("应用尚未成功连接本机服务。")
            return
        }
        publishNativeState()
        dispatchRecordingRoute()
        dispatchVaultRoute()
        if workbenchConnected {
            finishWorkbenchStartup()
        } else {
            workbenchConnectionTimeout = Task { [weak self] in
                do { try await Task.sleep(for: .seconds(30)) } catch { return }
                self?.showStartupFailure("工作区连接超时。")
            }
        }
    }

    private func finishWorkbenchStartup() {
        guard pageLoaded, workbenchConnected, hostReady, !startupFailed else { return }
        workbenchConnectionTimeout?.cancel()
        recoveryMessage = nil
        recoveryFragment = nil
        diagnosticsCopied = false
        startupSpinner.stopAnimation(nil)
        startupView.removeFromSuperview()
        publishNativeState()
        startUpdateChecks()
        if speakerQA == nil, !speakerLocalToken.isEmpty, speakerLocalCoordinator == nil {
            let vaultRoot = stateDirectoryIsCustom
                ? stateDirectory.appendingPathComponent("SpeakerVault", isDirectory: true)
                : stateDirectory.deletingLastPathComponent().appendingPathComponent("SpeakerVault", isDirectory: true)
            let hasTeamID = SpeakerLocalCoordinator.currentProcessHasTeamIdentifier()
            let coord = SpeakerLocalCoordinator(
                vaultRoot: vaultRoot,
                outputRoot: outputRoot,
                port: port,
                agentToken: agentToken,
                localSpeakerToken: speakerLocalToken,
                useLoginKeychainUnlock: !stateDirectoryIsCustom && hasTeamID,
                supportsBackendWake: supportsSpeakerLocalWake,
                isUnsignedStandardWorkspace: !stateDirectoryIsCustom && !hasTeamID,
                onMeetingUpdated: { [weak self] mid in
                    Task { @MainActor [weak self] in
                        self?.notifyWorkbenchMeetingDirty(mid)
                    }
                },
                onLiveSessionRevoked: { [weak self] mid, ep, sid, unexpected in
                    Task { @MainActor [weak self] in
                        self?.handleCoordinatorLiveRevoked(meetingID: mid, epoch: ep, sessionID: sid, unexpected: unexpected)
                    }
                }
            )
            speakerLocalCoordinator = coord
            speakerLocalTask = Task { await coord.serve() }
        }
        #if VERA_SPEAKER_QA
        if let qa = speakerQA, qa.cleanupOnly {
            if speakerCleanupTask == nil, let token = speakerCleanupToken,
               let eraser = try? SpeakerQACleanupOnly(workspace:qa.root,port:port,agent:agentToken,token:token) {
                speakerCleanupTask = Task { await eraser.serve() }
            }
            return
        }
        #endif
        #if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB
        if let qa = speakerQA, let token = speakerQAVaultToken, speakerQAVaultTask == nil,
           let vault = try? SpeakerQAVaultCoordinator(workspace:qa.root,output:qa.output,port:port,agent:agentToken,token:token) {
            speakerQAVaultTask = Task { await vault.serve() }
            #if VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
            if speakerQALiveToken != nil { speakerQALiveVault=vault; publishNativeState() }
            #endif
        }
        #endif
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationResponse: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        if navigationResponse.isForMainFrame, isWorkbench(navigationResponse.response.url),
           let response = navigationResponse.response as? HTTPURLResponse,
           !(200...299).contains(response.statusCode) {
            showStartupFailure("本机服务未能打开应用页面（\(response.statusCode)）。")
            decisionHandler(.cancel); return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        showNavigationFailure(error)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        showNavigationFailure(error)
    }

    private func showNavigationFailure(_ error: Error) {
        let failure = error as NSError
        guard !(failure.domain == NSURLErrorDomain && failure.code == NSURLErrorCancelled) else { return }
        pageLoaded = false; publishNativeState()
        if !startupFailed {
            showStartupFailure(failure.domain == NSURLErrorDomain && failure.code == NSURLErrorTimedOut
                               ? "应用页面连接超时。" : "无法加载本机应用页面。")
        }
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        cancelReadiness()
        pageLoaded = false; publishNativeState()
        showStartupFailure("应用页面进程已退出。")
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == "workbench", message.webView === webView, isWorkbench(webView.url),
              isWorkbenchFrame(message.frameInfo), let body = message.body as? [String: Any],
              let action = body["action"] as? String else { return }
        if action == "saveMarkdown" {
            receiveSaveMarkdownMessage(body)
            return
        }
        guard body.count <= 5 else { return }
        let allowedKeys: Set<String>
        switch action {
        case "startReadinessProbe":
            allowedKeys = ["action", "requestId", "audioSource", "expectedSpeechProvider", "speechPurpose"]
        case "cancelReadinessProbe", "clearReadinessResult":
            allowedKeys = ["action", "requestId"]
        case "refreshReadiness", "openSoundSettings":
            allowedKeys = ["action"]
        case "chooseObsidianVault":
            allowedKeys = ["action"]
        case "openObsidianArtifact":
            allowedKeys = ["action", "vaultId", "fileId", "blockId"]
        case "playTranscriptSource":
            allowedKeys = ["action", "meetingId", "segmentId", "revision", "requestId"]
        case "stopTranscriptSource":
            allowedKeys = ["action", "requestId"]
        case "syncLiveSpeakerSession":
            allowedKeys = ["action", "meetingId", "enabled"]
        case "chooseAudioFile", "discardAudioSelection":
            allowedKeys = ["action", "requestId"]
        case "useMeetingAudio":
            allowedKeys = ["action", "meetingId", "fileId", "requestId"]
        case "importAudioFile":
            allowedKeys = ["action", "meetingId", "fileId", "expectedSpeechProvider", "expectedSpeechRevision"]
        case "endCapture":
            allowedKeys = ["action", "meetingId", "requestId"]
        case "startCapture":
            allowedKeys = ["action", "meetingId", "audioSource", "expectedSpeechProvider", "expectedSpeechRevision"]
        case "switchToLocalOnly", "reverifyLocalOnly":
            allowedKeys = ["action", "meetingId", "captureEpoch", "notifyBackend"]
        case "resumeFromLocalOnly":
            allowedKeys = ["action", "meetingId", "resumeCloudAudio"]
        default:
            allowedKeys = ["action", "meetingId", "fileId", "audioSource", "themePreference", "layoutPreference",
                           "densityPreference", "testId"]
        }
        guard Set(body.keys).isSubset(of: allowedKeys) else { return }
        let expectedSpeech = ExpectedSpeech(message: body)
        if expectedSpeech == nil && (body["expectedSpeechProvider"] != nil || body["expectedSpeechRevision"] != nil) {
            return
        }
        let requestID = body["requestId"] as? String
        if body["requestId"] != nil {
            guard let requestID, !requestID.isEmpty, requestID.utf8.count <= 128,
                  requestID.allSatisfy({ $0.isASCII && ($0.isLetter || $0.isNumber || "-_.".contains($0)) }) else { return }
        }
        #if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB && VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
        if speakerQA != nil,["startCapture","stopCapture"].contains(action) {
            guard let meeting=body["meetingId"] as? String,meeting == speakerQALiveMeetingID(),pageLoaded else { return }
            if action == "startCapture" { startQALiveCapture(meeting:meeting) }
            else { stopQALiveCapture(meeting:meeting) }
            return
        }
        #endif
        if speakerQA != nil && !["requestState","workbenchConnected","workbenchConnectionFailed","reloadWorkbench"].contains(action) {
            return
        }
        guard !updates.installing || action == "requestState" || action == "stopTranscriptSource" else { return }
        if readinessToken != nil, ["speechTest", "installQwenModel", "importCachedQwenModel", "verifyQwenModel",
                                  "removeQwenModel", "installSpeakerModels", "importCachedSpeakerModels",
                                  "removeSpeakerModels", "wakeSpeakerLocal"].contains(action) { return }
        switch action {
        case "startReadinessProbe":
            if let requestID, UUID(uuidString: requestID) != nil { startReadiness(id: requestID, body: body) }
        case "cancelReadinessProbe":
            if let requestID, requestID == readinessProbe?["requestId"] as? String { cancelReadiness() }
        case "clearReadinessResult":
            if readinessToken == nil, let requestID, requestID == readinessProbe?["requestId"] as? String {
                readinessProbe = nil
                publishNativeState()
            }
        case "refreshReadiness":
            sendHelper(["command": "readiness_devices"])
        case "openSoundSettings":
            if let url = URL(string: "x-apple.systempreferences:com.apple.Sound-Settings.extension") {
                NSWorkspace.shared.open(url)
            }
        case "requestState": publishNativeState()
        case "workbenchConnected":
            workbenchConnected = true
            finishWorkbenchStartup()
            dispatchVaultRoute()
        case "workbenchConnectionFailed":
            workbenchConnected = false
            showStartupFailure("应用未能连接本机工作区。")
        case "reloadWorkbench": reloadWorkbench()
        case "reconnectBackend": reconnectHost()
        case "copyDiagnostics": copyDiagnostics()
        case "checkForUpdates": checkForUpdates(showResult: false)
        case "openUpdateRelease":
            if updates.failure != nil {
                let page = updates.available ? updates.latest?.page : nil
                openExternal(page ?? VeraRelease.releasesPage)
            }
        case "installUpdate": Task { await promptToInstallUpdate() }
        case "refreshSpeechSettings":
            // A completed settings save wakes the lease check immediately.
            // Only the backend can decide whether this particular task changed.
            recheckSpeechLease?()
            Task { try? await refreshSpeechConfiguration() }
        case "speechTest":
            guard let test = body["testId"] as? String, validMeetingID(test) else { return }
            startSpeechProbe(test)
        case "cancelSpeechTest":
            if let test = body["testId"] as? String, test == speechTestID {
                sendHelper(["command": "cancel_speech_probe", "test_id": test])
            }
        case "revokeSpeech":
            if let meeting = body["meetingId"] as? String, meeting == activeMeeting {
                // The backend remains the authority. Promptly recheck the
                // lease rather than trusting the page to grant credentials.
                revokeSpeech()
            }
        case "switchToLocalOnly":
            guard let meeting = body["meetingId"] as? String, validMeetingID(meeting) else { return }
            let requestedEpoch = body["captureEpoch"] as? String
            let notifyBackend = (body["notifyBackend"] as? Bool) ?? true
            switchToLocalOnly(meetingID: meeting, requestEpoch: requestedEpoch, notifyBackend: notifyBackend)
        case "reverifyLocalOnly":
            guard let meeting = body["meetingId"] as? String, validMeetingID(meeting) else { return }
            let requestedEpoch = body["captureEpoch"] as? String
            let notifyBackend = (body["notifyBackend"] as? Bool) ?? true
            reverifyLocalOnly(meetingID: meeting, requestEpoch: requestedEpoch, notifyBackend: notifyBackend)
        case "resumeFromLocalOnly":
            guard let meeting = body["meetingId"] as? String, validMeetingID(meeting),
                  let resumeCloudAudio = body["resumeCloudAudio"] as? Bool else { return }
            resumeFromLocalOnly(meetingID: meeting, resumeCloudAudio: resumeCloudAudio)
        case "setThemePreference":
            guard let preference = body["themePreference"] as? String, ["system", "light", "dark"].contains(preference) else { return }
            applyThemePreference(preference)
            publishNativeState()
        case "setLayoutPreference":
            guard let preference = body["layoutPreference"] as? String, ["a", "b"].contains(preference) else { return }
            layoutPreference = preference
            preferences?.set(preference, forKey: "layoutPreference")
            publishNativeState()
        case "setDensityPreference":
            guard let preference = body["densityPreference"] as? String, ["comfortable", "compact"].contains(preference) else { return }
            densityPreference = preference
            preferences?.set(preference, forKey: "densityPreference")
            publishNativeState()
        case "setAudioSource":
            guard let raw = body["audioSource"] as? String, let input = LiveAudioInput(rawValue: raw) else { return }
            guard activeMeeting == nil, !beginningCapture else { publishNativeState(); return }
            selectInput(input)
        case "openMicrophoneSettings":
            if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone") {
                NSWorkspace.shared.open(url)
            }
        case "openSystemAudioSettings":
            if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_AudioCapture") {
                NSWorkspace.shared.open(url)
            }
        case "chooseAudioFile": chooseAudioFile(requestID: requestID)
        case "discardAudioSelection":
            if let requestID { discardAudioSelection(requestID: requestID) }
        case "useMeetingAudio":
            guard let meeting = body["meetingId"] as? String, validMeetingID(meeting),
                  let file = body["fileId"] as? String, activeMeeting == nil, !beginningCapture else { return }
            useMeetingAudio(meeting: meeting, fileID: file, requestID: requestID)
        case "saveDeletedOriginal":
            guard body.count == 2, let meeting = body["meetingId"] as? String, validMeetingID(meeting),
                  originalSaveTask == nil else { return }
            originalSaveTask = Task { [weak self] in
                guard let self else { return }
                defer {
                    originalSaveTask = nil
                    if window?.subtitle == Self.originalSaveNotice { window?.subtitle = "" }
                }
                await saveDeletedOriginal(meeting: meeting)
            }
        case "importAudioFile":
            guard let id = body["meetingId"] as? String, validMeetingID(id),
                  let fileID = body["fileId"] as? String, fileID == selectedAudio?.id else { return }
            beginFileImport(meeting: id, fileID: fileID, expectedSpeech: expectedSpeech)
        case "resumeAudioImport":
            guard let id = body["meetingId"] as? String, validMeetingID(id),
                  let fileID = body["fileId"] as? String, fileID == selectedAudio?.id else { return }
            beginFileImport(meeting: id, fileID: fileID, resume: true)
        case "retranscribeAudioFile":
            guard let id = body["meetingId"] as? String, validMeetingID(id),
                  let fileID = body["fileId"] as? String, fileID == selectedAudio?.id else { return }
            beginFileImport(meeting: id, fileID: fileID, replacing: true)
        case "playTranscriptSource":
            guard window.isVisible, pageLoaded, !startupFailed, !closing, !quitting,
                  let id = body["meetingId"] as? String, validMeetingID(id),
                  let segment = body["segmentId"] as? String,
                  let revision = body["revision"] as? Int else { return }
            playTranscriptSource(meeting: id, segmentID: segment, revision: revision, requestID: requestID)
        case "stopTranscriptSource":
            guard let requestID else { return }
            stopTranscriptPlayback(requestID: requestID)
        case "endCapture":
            guard let mid = body["meetingId"] as? String, mid == activeMeeting, activeInput == "live",
                  let epoch = requestID, activeEpoch == epoch, let directory = activeOutbox else { return }
            stopWithStatus("正在结束会议…")
            // Preserve intent across a lost backend response. The registration
            // UUID also fences a delayed request against a newer live round.
            do { try Data(epoch.utf8).write(to: directory.appendingPathComponent("end.request"), options: .atomic) }
            catch {
                status = "无法保存结束请求，正在停止收听。请检查磁盘空间，保持应用打开。"
            }
        case "resumeCloudRoute":
            guard let mid = body["meetingId"] as? String, mid == activeMeeting,
                  let epoch = activeEpoch, captureState == "listening",
                  let token = cloudRouteToken, routeRequiresConsent, routeStates.isEmpty else { return }
            resumeCloudRoute(meeting: mid, epoch: epoch, token: token)
        case "retryRoutes":
            guard let mid = body["meetingId"] as? String, mid == activeMeeting,
                  let epoch = activeEpoch, captureState == "listening", !routeStates.isEmpty else { return }
            sendHelper(["command": "retry_routes", "capture_epoch": epoch])
        case "retryRecordingReview":
            guard let mid = body["meetingId"] as? String, validMeetingID(mid) else { return }
            replaySavedCaptures(only: mid)
        case "startCapture", "stopCapture":
            guard let id = body["meetingId"] as? String, validMeetingID(id), pageLoaded else { return }
            if action == "startCapture" {
                guard let raw = body["audioSource"] as? String, let input = LiveAudioInput(rawValue: raw) else { return }
                beginCapture(expectedMeeting: id, input: input, expectedSpeech: expectedSpeech)
            }
            else { stopRequestedCapture(expectedMeeting: id) }
        case "checkModel": if modelItem.isEnabled { checkModel() }
        case "installModel": if installItem.isEnabled { installModel() }
        case "checkQwenModel": checkQwenModel()
        case "installQwenModel": installQwenModel()
        case "importCachedQwenModel": importCachedQwenModel()
        case "cancelQwenDownload": cancelQwenDownload()
        case "verifyQwenModel": verifyQwenModel()
        case "removeQwenModel": removeQwenModel()
        case "checkSpeakerModels": checkSpeakerModels()
        case "installSpeakerModels": installSpeakerModels()
        case "importCachedSpeakerModels": importCachedSpeakerModels()
        case "cancelSpeakerModelsDownload": cancelSpeakerModelsDownload()
        case "removeSpeakerModels": removeSpeakerModels()
        case "wakeSpeakerLocal":
            if let coord = speakerLocalCoordinator { Task { await coord.wake() } }
        case "syncLiveSpeakerSession":
            guard let mid = body["meetingId"] as? String, validMeetingID(mid),
                  let enabled = body["enabled"] as? Bool else { return }
            syncLiveSpeakerSession(meetingID: mid, enabled: enabled)
        case "openConfiguration": openConfiguration()
        case "chooseObsidianVault": chooseObsidianVault()
        case "openObsidianArtifact":
            guard let vault = body["vaultId"] as? String, VaultNavigation.isHandle(vault),
                  let artifact = body["fileId"] as? String, VaultNavigation.isHandle(artifact) else { return }
            let block = body["blockId"] as? String
            guard block.map(VaultNavigation.isHandle) != false else { return }
            openObsidianArtifact(vault: vault, artifact: artifact, block: block)
        case "chooseOutputDirectory": chooseOutputDirectory()
        case "openOutput":
            if let value = body["meetingId"] {
                guard let id = value as? String, validMeetingID(id) else { return }
                openOutput(meetingID: id)
            } else { openOutput(meetingID: nil) }
        case "openMeetingAudio":
            guard let id = body["meetingId"] as? String, validMeetingID(id), let fileID = body["fileId"] as? String else { return }
            Task {
                do {
                    let snapshot = try await meetingSnapshot(id)
                    guard let meeting = snapshot["meeting"] as? [String: Any] else { throw DesktopError(message: "录音尚未保存。") }
                    let relative: String
                    if fileID == "merged" {
                        guard let merged = meeting["merged_audio"] as? [String: Any],
                              merged["state"] as? String == "saved",
                              let mergedPath = merged["path"] as? String else {
                            throw DesktopError(message: "完整会议音频尚未保存。")
                        }
                        relative = mergedPath
                    } else {
                        guard let recordings = meeting["recordings"] as? [[String: Any]],
                              let record = recordings.first(where: { $0["id"] as? String == fileID }),
                              ["saved", "partial"].contains(record["state"] as? String ?? ""),
                              let trackPath = record["path"] as? String else { throw DesktopError(message: "录音尚未保存。") }
                        relative = trackPath
                    }
                    let url = try meetingFileURL(relative, meeting: meeting)
                    guard FileManager.default.fileExists(atPath: url.path) else {
                        throw DesktopError(message: "找不到本场录音。")
                    }
                    if let player = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.apple.QuickTimePlayerX") {
                        NSWorkspace.shared.open([url], withApplicationAt: player, configuration: NSWorkspace.OpenConfiguration()) { [weak self] _, error in
                            if error != nil { Task { @MainActor in self?.showNativeError("无法播放录音，请打开会议文件夹查看原文件。") } }
                        }
                    } else { NSWorkspace.shared.activateFileViewerSelecting([url]) }
                } catch { showNativeError(error.localizedDescription) }
            }
        default: break
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = navigationAction.request.url else { decisionHandler(.cancel); return }
        if speakerQA != nil {
            decisionHandler(isWorkbench(url) && navigationAction.targetFrame?.isMainFrame == true
                            && !navigationAction.shouldPerformDownload ? .allow : .cancel)
            return
        }
        if navigationAction.shouldPerformDownload, isLocalBlob(url), isWorkbench(webView.url),
           isWorkbenchFrame(navigationAction.sourceFrame), exports.isEmpty {
            decisionHandler(.download); return
        }
        if isWorkbench(url), navigationAction.targetFrame?.isMainFrame == true { decisionHandler(.allow); return }
        if navigationAction.navigationType == .linkActivated { openExternal(url) }
        decisionHandler(.cancel)
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = navigationAction.request.url { openExternal(url) }
        return nil
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        guard speakerQA == nil, !closing, !updates.installing, pageLoaded, isWorkbench(webView.url),
              isWorkbenchFrame(frame), let window else {
            completionHandler(nil)
            return
        }
        let panel = NSOpenPanel()
        panel.title = "选择参考文档"
        panel.prompt = "添加文档"
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        panel.allowedContentTypes = ["pdf", "pptx", "docx", "md", "markdown", "txt", "html", "htm"].compactMap {
            UTType(filenameExtension: $0)
        }
        panel.beginSheetModal(for: window) { [weak self] response in
            guard let self, !self.closing, !self.updates.installing, self.pageLoaded,
                  self.isWorkbench(webView.url), self.isWorkbenchFrame(frame), response == .OK else {
                completionHandler(nil)
                return
            }
            completionHandler(panel.urls)
        }
    }

    func webView(_ webView: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin,
                 initiatedByFrame frame: WKFrameInfo, type: WKMediaCaptureType,
                 decisionHandler: @escaping (WKPermissionDecision) -> Void) {
        decisionHandler(.deny)
    }

    private func openExternal(_ url: URL) {
        guard speakerQA == nil, ["http", "https"].contains(url.scheme), !isLocal(url), url.user == nil, url.password == nil else { return }
        NSWorkspace.shared.open(url)
    }

    private func openConfiguration() {
        do {
            let manager = FileManager.default
            try manager.createDirectory(at: stateDirectory, withIntermediateDirectories: true,
                                        attributes: [.posixPermissions: 0o700])
            let url = stateDirectory.appendingPathComponent("workbench.env")
            if !manager.fileExists(atPath: url.path) {
                // A private template never imports repo credentials. Calls also
                // require configured services and each meeting's visible controls.
                let template = """
                # 修改后请退出并重新打开应用。只在本机填写密钥。
                # 配置服务后，新会议默认联网查证；创建时可关闭。调用不设次数上限。
                ZSJH_LIVE_MODEL_ENDPOINT=https://api.deepseek.com
                ZSJH_LIVE_MODEL_PROVIDER=deepseek
                ZSJH_LIVE_MODEL_NAME=deepseek-flash
                ZSJH_LIVE_MODEL_THINKING=disabled
                ZSJH_LIVE_MODEL_MAX_TOKENS=auto
                ZSJH_LIVE_MODEL_API_KEY=
                ZSJH_LIVE_MODEL_REQUEST_LIMIT=0
                ZSJH_WB_MODEL_REQUEST_LIMIT=unlimited
                ZSJH_WB_MODEL_APPROVED=true
                ZSJH_WB_MODEL_MEETING_IDS=
                ZSJH_WB_SEARCH_APPROVED=true
                ZSJH_WB_SEARCH_MEETING_IDS=
                # 搜索接口留空即使用所选服务商的默认地址。
                ZSJH_WB_SEARCH_PROVIDER=deepseek
                ZSJH_WB_SEARCH_ENDPOINT=
                ZSJH_WB_SEARCH_API_KEY=
                ZSJH_WB_SEARCH_REQUEST_LIMIT=unlimited

                """
                let descriptor = Darwin.open(url.path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, S_IRUSR | S_IWUSR)
                guard descriptor >= 0 else { throw DesktopError(message: "无法创建本机配置文件，请检查目录权限。") }
                let handle = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
                do { try handle.write(contentsOf: Data(template.utf8)); try handle.close() }
                catch { try? handle.close(); throw error }
            }
            let attributes = try manager.attributesOfItem(atPath: url.path)
            guard attributes[.type] as? FileAttributeType == .typeRegular else {
                throw DesktopError(message: "配置文件必须是本机普通文件，不能是链接。")
            }
            if let editor = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.apple.TextEdit") {
                NSWorkspace.shared.open([url], withApplicationAt: editor, configuration: NSWorkspace.OpenConfiguration()) { [weak self] _, error in
                    if error != nil { Task { @MainActor in self?.showNativeError("无法打开配置文件，请在 Finder 中查看本机配置目录。") } }
                }
            } else { NSWorkspace.shared.activateFileViewerSelecting([url]) }
        } catch { showNativeError(error.localizedDescription) }
    }

    private func openOutput(meetingID: String?) {
        Task {
            do {
                let destination: URL
                if let id = meetingID {
                    let snapshot = try await meetingSnapshot(id)
                    guard let meeting = snapshot["meeting"] as? [String: Any], let relative = meeting["directory"] as? String else {
                        throw DesktopError(message: "该会议资料目录不可用。")
                    }
                    destination = try meetingFileURL(relative, meeting: meeting)
                } else {
                    destination = try await configuredOutputRoot()
                }
                guard !closing, pageLoaded, isWorkbench(webView.url) else { return }
                var directory: ObjCBool = false
                guard FileManager.default.fileExists(atPath: destination.path, isDirectory: &directory), directory.boolValue,
                      NSWorkspace.shared.open(destination) else { throw DesktopError(message: "会议资料目录不存在或无法打开。") }
            } catch { showNativeError(error.localizedDescription) }
        }
    }

    private func meetingFileURL(_ relative: String, meeting: [String: Any]) throws -> URL {
        guard let path = meeting["output_root"] as? String, path.hasPrefix("/"),
              let directory = meeting["directory"] as? String, !directory.isEmpty,
              !relative.hasPrefix("/"), !directory.hasPrefix("/"),
              !directory.split(separator: "/").contains("..") else {
            throw DesktopError(message: "会议保存位置不可用，请重新打开应用后重试。")
        }
        let root = URL(fileURLWithPath: path, isDirectory: true).standardizedFileURL
        let folder = root.appendingPathComponent(directory).standardizedFileURL
        let file = root.appendingPathComponent(relative).standardizedFileURL
        guard folder != root, contains(folder, under: root), contains(file, under: folder),
              file == folder || file.deletingLastPathComponent() == folder,
              contains(folder.resolvingSymlinksInPath(), under: root.resolvingSymlinksInPath()),
              contains(file.resolvingSymlinksInPath(), under: folder.resolvingSymlinksInPath()) else {
            throw DesktopError(message: "会议文件路径超出本场保存位置。")
        }
        return file
    }

    private func configuredOutputRoot() async throws -> URL {
        let data = try await request("/live/v2/storage", owner: true)
        guard let settings = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let path = settings["output_root"] as? String, path.hasPrefix("/") else {
            throw DesktopError(message: "无法读取会议文件保存位置。")
        }
        return URL(fileURLWithPath: path, isDirectory: true)
    }

    private var vaultNavigationReady: Bool {
        isMinutesV2Enabled && speakerQA == nil &&
            hostReady && !privateStateRejected && !updates.installing && pageLoaded && workbenchConnected && isWorkbench(webView.url)
    }

    private func chooseObsidianVault() {
        guard vaultNavigationReady, !choosingVault, let window else { return }
        choosingVault = true
        let panel = NSOpenPanel()
        panel.title = "选择已有 Obsidian 库"
        panel.message = "选择后仅登记此库，不会自动查看或写入笔记。返回 Vera 后再确认权限。"
        panel.prompt = "选择此库"
        panel.canChooseFiles = false
        panel.canChooseDirectories = true
        panel.canCreateDirectories = false
        panel.allowsMultipleSelection = false
        panel.beginSheetModal(for: window) { [weak self] response in
            guard let self else { return }
            guard response == .OK, let selection = panel.url, self.vaultNavigationReady else {
                self.choosingVault = false
                return
            }
            Task { @MainActor in
                defer { self.choosingVault = false }
                do {
                    let endpoint = "/live/v2/vaults/native-select"
                    let body = try JSONEncoder().encode(["path": selection.path])
                    let data = try await self.request(endpoint, body: body, owner: true, speech: true)
                    guard self.vaultNavigationReady else { return }
                    let result = try JSONSerialization.jsonObject(with: data) as? [String: Any]
                    if let token = result?["reconnect"] as? String {
                        let alert = NSAlert()
                        alert.messageText = "重新连接原来的 Obsidian 库？"
                        alert.informativeText = """
                        所选位置的磁盘标识已变化。请确认这里仍是原来的库。
                        \(selection.path)

                        确认后，Vera 将核对已导出的文件，恢复原来的读取、写入和自动发布设置。库内文件可能由第三方同步。
                        """
                        alert.addButton(withTitle: "取消")
                        alert.addButton(withTitle: "确认重连")
                        guard await alert.beginSheetModal(for: window) == .alertSecondButtonReturn,
                              self.vaultNavigationReady else { return }
                        let confirm = try JSONEncoder().encode(["path": selection.path, "reconnect": token])
                        _ = try await self.request(endpoint, body: confirm, owner: true, speech: true)
                    }
                    guard self.vaultNavigationReady else { return }
                    _ = try await self.webView.evaluateJavaScript("window.dispatchEvent(new Event('vera-vaults-changed'))")
                } catch {
                    if self.vaultNavigationReady { self.showNativeError(error.localizedDescription) }
                }
            }
        }
    }

    private func openObsidianArtifact(vault: String, artifact: String, block: String?) {
        guard vaultNavigationReady else { return }
        Task { @MainActor in
            do {
                var body = ["artifact_id":artifact]
                if let block { body["block_id"] = block }
                let data = try await request("/live/v2/vaults/" + vault + "/open-target",
                    body:try JSONEncoder().encode(body), owner:true, speech:true)
                guard vaultNavigationReady, let target = try JSONSerialization.jsonObject(with:data) as? [String:Any],
                      let path = target["path"] as? String else { throw DesktopError(message:"无法确认笔记位置。") }
                let destination: URL?
                if let block {
                    destination = VaultNavigation.obsidianBlock(vault:target["vault"] as? String ?? "",
                        fileWithAnchor:target["file"] as? String ?? "", expectedBlock:block)
                } else {
                    destination = VaultNavigation.obsidianFile(path)
                }
                guard let uri = destination else { throw DesktopError(message:"无法确认唯一的笔记或原文块，未打开其他位置。") }
                guard let app = NSWorkspace.shared.urlForApplication(withBundleIdentifier:"md.obsidian") else {
                    throw DesktopError(message:"未找到 Obsidian，请按同步记录中的相对位置打开笔记。")
                }
                _ = try await NSWorkspace.shared.open([uri], withApplicationAt:app, configuration:NSWorkspace.OpenConfiguration())
            } catch {
                if vaultNavigationReady { showNativeError(error.localizedDescription) }
            }
        }
    }

    func application(_ application: NSApplication, open urls: [URL]) {
        guard isMinutesV2Enabled, urls.count == 1,
              let url = urls.first, let route = VaultNavigation(url) else { return }
        pendingVaultRouteGeneration = UUID()
        pendingVaultRoute = route
        dispatchVaultRoute()
    }

    private func dispatchVaultRoute() {
        guard hostReady, let route = pendingVaultRoute, vaultNavigationReady else { return }
        let generation = pendingVaultRouteGeneration
        pendingVaultRoute = nil
        Task { @MainActor in
            do {
                let body = try JSONEncoder().encode(["meeting":route.meeting, "anchor":route.anchor])
                let data = try await request("/live/v2/vaults/resolve-link", body:body, owner:true, speech:true)
                guard generation == pendingVaultRouteGeneration else { return }
                guard vaultNavigationReady, let result = try JSONSerialization.jsonObject(with:data) as? [String:Any],
                      let mid = result["meeting_id"] as? String, validMeetingID(mid) else { throw DesktopError(message:"会议链接已失效。") }
                var destination: [String:Any] = ["meetingId":mid]
                if route.anchor != "current" {
                    guard let sid = result["segment_id"] as? String, VaultNavigation.isHandle(sid) else { throw DesktopError(message:"原话版本不可用，未转至其他段落。") }
                    guard let revision = result["revision"] as? Int, revision > 0 else { throw DesktopError(message:"缺少可核对的原话版本，未打开。") }
                    destination["segmentId"] = sid
                    destination["revision"] = revision
                }
                let payload = String(decoding:try JSONSerialization.data(withJSONObject:destination), as:UTF8.self)
                _ = try await webView.evaluateJavaScript("window.dispatchEvent(new CustomEvent('vera-vault-route',{detail:\(payload)}))")
            } catch {
                if generation == pendingVaultRouteGeneration && vaultNavigationReady { showNativeError(error.localizedDescription) }
            }
        }
    }

    private var choosingOutputDirectory = false
    private func chooseOutputDirectory() {
        guard hostReady, !choosingOutputDirectory, let window else { return }
        choosingOutputDirectory = true
        Task {
            do {
                let current = try await configuredOutputRoot()
                guard !closing else { choosingOutputDirectory = false; return }
                let panel = NSOpenPanel()
                panel.title = "选择会议文件保存位置"
                panel.message = "新会议保存到这里，已有会议继续使用原位置。"
                panel.prompt = "使用此文件夹"
                panel.canChooseFiles = false; panel.canChooseDirectories = true
                panel.canCreateDirectories = true; panel.allowsMultipleSelection = false
                panel.directoryURL = current
                panel.beginSheetModal(for: window) { [weak self = self] response in
                    guard let self else { return }
                    guard response == .OK, let url = panel.url else { self.choosingOutputDirectory = false; return }
                    Task { @MainActor in
                        defer { self.choosingOutputDirectory = false }
                        do {
                            let body = try JSONSerialization.data(withJSONObject: ["output_root": url.path])
                            _ = try await self.request("/live/v2/storage", body: body, method: "PUT", owner: true)
                            _ = try? await self.webView.evaluateJavaScript("window.dispatchEvent(new CustomEvent('zsjh-storage-changed'));")
                        } catch {
                            // A lost response does not prove the server rolled
                            // back the setting. Read it back before reporting.
                            let message = error.localizedDescription
                            if let actual = try? await self.configuredOutputRoot() {
                                _ = try? await self.webView.evaluateJavaScript("window.dispatchEvent(new CustomEvent('zsjh-storage-changed'));")
                                if actual.resolvingSymlinksInPath() != url.resolvingSymlinksInPath() {
                                    self.showNativeError("未保存所选位置：" + message + "\n当前保存位置：" + actual.path)
                                }
                            } else {
                                self.showNativeError("保存结果暂无法确认，请重新打开设置核对。\n" + message)
                            }
                        }
                    }
                }
            } catch { choosingOutputDirectory = false; showNativeError(error.localizedDescription) }
        }
    }

    private func contains(_ candidate: URL, under root: URL) -> Bool {
        candidate.isFileURL && root.isFileURL && candidate.pathComponents.starts(with: root.pathComponents)
    }

    private func showNativeError(_ message: String) {
        guard !closing else { return }
        let alert = NSAlert(); alert.messageText = message; alert.addButton(withTitle: "好")
        alert.beginSheetModal(for: window)
    }

    private func chooseDeletedOriginal(_ choices: [DeletedOriginalChoice], window: NSWindow) async -> DeletedOriginalChoice? {
        let popup = NSPopUpButton(frame: NSRect(x: 0, y: 0, width: 300, height: 26), pullsDown: false)
        for (index, item) in choices.enumerated() {
            let size = ByteCountFormatter.string(fromByteCount: item.bytes, countStyle: .file)
            popup.addItem(withTitle: "\(index + 1). \(item.label) · \(item.fileExtension.uppercased()) · \(size)")
        }
        let alert = NSAlert()
        alert.messageText = "选择要另存的原始录音"
        alert.informativeText = "只列出仍存在且有保存凭据的录音。还会核实文件能否读取，不代表整场会议完整。"
        alert.accessoryView = popup
        alert.addButton(withTitle: "选择保存位置…")
        alert.addButton(withTitle: "取消")
        let answer = await withCheckedContinuation { continuation in
            alert.beginSheetModal(for: window) { continuation.resume(returning: $0) }
        }
        guard answer == .alertFirstButtonReturn, choices.indices.contains(popup.indexOfSelectedItem) else { return nil }
        return choices[popup.indexOfSelectedItem]
    }

    private func saveDeletedOriginal(meeting: String) async {
        guard hostReady, !privateStateRejected, let window, window.attachedSheet == nil else { return }
        let portAtStart = port, tokenAtStart = speechToken
        let base = "/live/v2/meetings/\(meeting)/deletion-originals"
        func stillHere() -> Bool {
            !Task.isCancelled && hostReady && !privateStateRejected && !updates.installing
                && port == portAtStart && speechToken == tokenAtStart && isWorkbench(webView.url)
        }
        do {
            let items = try await request(base, body: Data("{}".utf8), owner: true, speech: true)
            struct Choices: Decodable { let items: [DeletedOriginalChoice] }
            let choices = try JSONDecoder().decode(Choices.self, from: items).items.filter {
                ["system", "microphone", "file"].contains($0.source)
                    && ["wav", "m4a", "mp3", "aiff", "aif", "caf", "flac"].contains($0.fileExtension)
                    && $0.bytes > 0 && $0.frames >= 0
            }
            guard stillHere() else { return }
            guard !choices.isEmpty else { showNativeError("没有仍在本机且有凭据可核实的原始录音。"); return }
            guard let choice = await chooseDeletedOriginal(choices, window: window), stillHere() else { return }
            guard let format = UTType(filenameExtension: choice.fileExtension) else { return }
            let panel = NSSavePanel()
            panel.title = "另存本机原始录音"
            panel.message = "只另存这一条。请选择 Vera 会议和私有资料目录之外的新文件。"
            panel.nameFieldStringValue = "原始录音-\(choice.label).\(choice.fileExtension)"
            panel.allowedContentTypes = [format]
            panel.canCreateDirectories = false
            let answer = await withCheckedContinuation { continuation in
                panel.beginSheetModal(for: window) { continuation.resume(returning: $0) }
            }
            guard answer == .OK, let chosen = panel.url, chosen.isFileURL, stillHere() else { return }
            let parent = chosen.deletingLastPathComponent().standardizedFileURL.resolvingSymlinksInPath()
            let volume = try parent.resourceValues(forKeys: [.volumeIsLocalKey, .isUbiquitousItemKey])
            let library = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library")
            let syncedLocations = ["CloudStorage", "Mobile Documents"].map {
                library.appendingPathComponent($0).standardizedFileURL.resolvingSymlinksInPath().path
            }
            guard volume.volumeIsLocal == true, volume.isUbiquitousItem != true,
                  !syncedLocations.contains(where: { parent.path == $0 || parent.path.hasPrefix($0 + "/") }) else {
                throw DesktopError(message: "请选择本机目录；不会写入已知云同步位置或网络磁盘。")
            }
            let destination = parent.appendingPathComponent(chosen.lastPathComponent, isDirectory: false)
            guard destination.pathExtension.lowercased() == choice.fileExtension,
                  !FileManager.default.fileExists(atPath: destination.path) else {
                throw DesktopError(message: "请选择新的文件名；不会覆盖已有文件。")
            }
            var transfer = URLRequest(url: URL(string: "http://127.0.0.1:\(port)\(base)/transfer")!)
            transfer.httpMethod = "POST"
            transfer.setValue("application/json", forHTTPHeaderField: "Content-Type")
            transfer.setValue("Bearer " + ownerToken, forHTTPHeaderField: "Authorization")
            transfer.setValue(speechToken, forHTTPHeaderField: "X-ZSJH-Speech-Token")
            transfer.httpBody = try JSONSerialization.data(withJSONObject: [
                "ticket": choice.ticket, "destination": destination.path,
            ])
            let (download, response) = try await originalSaveSession.download(for: transfer)
            defer { try? FileManager.default.removeItem(at: download) }
            guard let http = response as? HTTPURLResponse, http.statusCode == 200,
                  http.expectedContentLength == choice.bytes, stillHere() else {
                throw DesktopError(message: "原始录音已变化，或保存位置不符合要求，未另存。")
            }
            let copy = Task.detached(priority: .utility) {
                try OriginalSaveStaging.prepare(download, destination: destination, choice: choice)
            }
            let staging = try await withTaskCancellationHandler {
                try await copy.value
            } onCancel: {
                copy.cancel()
            }
            guard stillHere() else { return }
            let payload = try JSONSerialization.data(withJSONObject: [
                "ticket": choice.ticket, "sha256": staging.digest,
            ])
            let final = try await request(base + "/commit", body: payload, owner: true, speech: true)
            guard stillHere(), let result = try JSONSerialization.jsonObject(with: final) as? [String: Bool],
                  result["authorized"] == true else {
                throw DesktopError(message: "另存授权已变化，没有写入文件。")
            }
            // The backend permission decision is the linearization point.
            // A later cleanup cannot revoke an already-authorized local copy.
            try staging.publish()
            showNativeError("已另存这一条原始录音，不会恢复会议或其他资料。")
        } catch {
            if !closing, !Task.isCancelled {
                showNativeError("原始录音未另存。请确认本机目录、录音及删除状态后重新选择。")
            }
        }
    }

    private func isLocalBlob(_ url: URL) -> Bool {
        guard url.scheme == "blob", let origin = URL(string: String(url.absoluteString.dropFirst(5))) else { return false }
        return isLocal(origin)
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        guard exports.isEmpty, isWorkbench(webView.url), isWorkbenchFrame(download.originatingFrame),
              let url = download.originalRequest?.url, isLocalBlob(url) else { download.cancel(nil); return }
        exports[ObjectIdentifier(download)] = MarkdownExport(download: download)
        download.delegate = self
    }

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse,
                  suggestedFilename: String, completionHandler: @escaping (URL?) -> Void) {
        let key = ObjectIdentifier(download)
        guard exports[key] != nil, isWorkbench(webView.url), isWorkbenchFrame(download.originatingFrame),
              ["text/markdown", "text/plain"].contains(response.mimeType?.lowercased() ?? ""),
              let filename = markdownFilename(suggestedFilename) else {
            exports.removeValue(forKey: key); completionHandler(nil); return
        }
        let panel = NSSavePanel()
        panel.title = "导出 Markdown"
        panel.nameFieldStringValue = filename
        panel.allowedContentTypes = [UTType(filenameExtension: "md") ?? .plainText]
        panel.canCreateDirectories = true
        panel.beginSheetModal(for: window) { [weak self] result in
            guard let self else { completionHandler(nil); return }
            guard !self.closing, result == .OK, let destination = panel.url,
                  destination.isFileURL, destination.pathExtension.lowercased() == "md",
                  var record = self.exports[key] else {
                self.exports.removeValue(forKey: key); completionHandler(nil); return
            }
            do {
                // WebKit requires a nonexistent destination. Stage privately so
                // an approved replacement occurs only after the whole download.
                let staging = FileManager.default.temporaryDirectory
                    .appendingPathComponent("zsjh-markdown-" + UUID().uuidString, isDirectory: true)
                try FileManager.default.createDirectory(at: staging, withIntermediateDirectories: false,
                                                        attributes: [.posixPermissions: 0o700])
                record.temporaryDirectory = staging; record.destination = destination
                record.replacingExisting = FileManager.default.fileExists(atPath: destination.path)
                self.exports[key] = record
                completionHandler(staging.appendingPathComponent("document.md"))
            } catch {
                self.exports.removeValue(forKey: key); completionHandler(nil)
                self.showNativeError("无法创建文档导出文件，请检查保存位置。")
            }
        }
    }

    private func markdownFilename(_ suggestion: String) -> String? {
        let basename = (suggestion as NSString).lastPathComponent
        guard (basename as NSString).pathExtension.lowercased() == "md" else { return nil }
        let rawStem = (basename as NSString).deletingPathExtension
        let stem = rawStem.unicodeScalars.map { CharacterSet.controlCharacters.contains($0) || "/\\:".unicodeScalars.contains($0) ? "_" : String($0) }.joined()
        var shortStem = ""
        for character in stem {
            guard shortStem.utf8.count + String(character).utf8.count <= 220 else { break }
            shortStem.append(character)
        }
        return (shortStem.isEmpty || shortStem == "." ? "研究回答" : shortStem) + ".md"
    }

    func download(_ download: WKDownload, willPerformHTTPRedirection response: HTTPURLResponse,
                  newRequest request: URLRequest, decisionHandler: @escaping (WKDownload.RedirectPolicy) -> Void) {
        decisionHandler(.cancel)
    }

    func downloadDidFinish(_ download: WKDownload) {
        guard let record = exports.removeValue(forKey: ObjectIdentifier(download)),
              let staging = record.temporaryDirectory, let destination = record.destination else { return }
        defer { try? FileManager.default.removeItem(at: staging) }
        do {
            let source = staging.appendingPathComponent("document.md")
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: source.path)
            if record.replacingExisting {
                _ = try FileManager.default.replaceItemAt(destination, withItemAt: source)
            } else { try FileManager.default.moveItem(at: source, to: destination) }
        } catch { showNativeError("Markdown 导出未完成，请重试或换一个保存位置。") }
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        guard let record = exports.removeValue(forKey: ObjectIdentifier(download)) else { return }
        if let staging = record.temporaryDirectory { try? FileManager.default.removeItem(at: staging) }
        if (error as NSError).code != NSURLErrorCancelled { showNativeError("Markdown 导出未完成，请重试。") }
    }

    private func emitMarkdownExportResult(
        requestId: String,
        meetingId: String,
        status: String,
        error: String? = nil,
        filename: String? = nil
    ) {
        guard !requestId.isEmpty, let webView, pageLoaded, isWorkbench(webView.url), !closing else { return }
        var detail: [String: Any] = [
            "requestId": requestId,
            "meetingId": meetingId,
            "status": status,
        ]
        if let error, !error.isEmpty { detail["error"] = error }
        if let filename, !filename.isEmpty { detail["filename"] = filename }
        guard let data = try? JSONSerialization.data(withJSONObject: detail),
              let encoded = String(data: data, encoding: .utf8) else { return }
        webView.evaluateJavaScript(
            "window.dispatchEvent(new CustomEvent('zsjh-markdown-export-result',{detail:\(encoded)}));",
            completionHandler: nil
        )
    }

    /// Validated native Markdown save bridge with guaranteed one-shot receipt on every branch (G7).
    func receiveSaveMarkdownMessage(_ body: [String: Any]) {
        let reqID = (body["requestId"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let mid = (body["meetingId"] as? String) ?? ""
        var completed = false
        let finishOnce: (String, String?, String?) -> Void = { [weak self] status, err, savedName in
            guard !completed else { return }
            completed = true
            self?.emitMarkdownExportResult(
                requestId: reqID,
                meetingId: mid,
                status: status,
                error: err,
                filename: savedName
            )
        }
        let allowed: Set<String> = ["action", "requestId", "meetingId", "filename", "content"]
        guard !reqID.isEmpty, reqID.utf8.count <= 120,
              Set(body.keys).isSubset(of: allowed), body.count <= 5 else {
            finishOnce("failed", "导出参数不合法，请重试。", nil)
            return
        }
        guard speakerQA == nil else {
            finishOnce("failed", "当前处于隔离演示模式，无法保存文件。", nil)
            return
        }
        guard !updates.installing, !closing else {
            finishOnce("failed", "应用正在更新或关闭，请稍后重试导出。", nil)
            return
        }
        guard !markdownSaveBusy else {
            finishOnce("failed", "已有导出保存窗口打开，请先完成当前操作。", nil)
            return
        }
        guard let rawFilename = body["filename"] as? String,
              let filename = markdownFilename(rawFilename),
              let content = body["content"] as? String else {
            finishOnce("failed", "导出文件名或内容格式无效。", nil)
            return
        }
        let contentBytes = Data(content.utf8)
        guard contentBytes.count <= 8 * 1024 * 1024 else {
            finishOnce("failed", "导出内容超过 8 MiB 上限。", nil)
            return
        }
        guard let win = window else {
            finishOnce("failed", "应用窗口暂不可用，请重试。", nil)
            return
        }

        let staging: URL
        let tempFile: URL
        do {
            staging = FileManager.default.temporaryDirectory
                .appendingPathComponent("zsjh-md-save-" + UUID().uuidString, isDirectory: true)
            try FileManager.default.createDirectory(
                at: staging, withIntermediateDirectories: false,
                attributes: [.posixPermissions: 0o700]
            )
            tempFile = staging.appendingPathComponent("document.md")
            let fd = Darwin.open(tempFile.path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
            guard fd >= 0 else {
                try? FileManager.default.removeItem(at: staging)
                finishOnce("failed", "无法创建临时导出文件，请检查磁盘空间。", nil)
                return
            }
            defer { Darwin.close(fd) }
            try FileHandle(fileDescriptor: fd, closeOnDealloc: false).write(contentsOf: contentBytes)
        } catch {
            finishOnce("failed", "准备导出文件失败，请检查磁盘空间后重试。", nil)
            return
        }

        markdownSaveBusy = true
        let panel = NSSavePanel()
        panel.title = "导出实名阅读稿"
        panel.nameFieldStringValue = filename
        panel.allowedContentTypes = [UTType(filenameExtension: "md") ?? .plainText]
        panel.canCreateDirectories = true

        let handlePanelResult: (NSApplication.ModalResponse) -> Void = { [weak self] result in
            defer {
                try? FileManager.default.removeItem(at: staging)
                self?.markdownSaveBusy = false
            }
            guard let self, !self.closing else {
                finishOnce("cancelled", nil, nil)
                return
            }
            guard result == .OK, let destination = panel.url, destination.isFileURL else {
                finishOnce("cancelled", nil, nil)
                return
            }
            guard destination.pathExtension.lowercased() == "md" else {
                finishOnce("failed", "请保存为 .md 格式文件。", nil)
                return
            }
            do {
                try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: tempFile.path)
                if FileManager.default.fileExists(atPath: destination.path) {
                    _ = try FileManager.default.replaceItemAt(destination, withItemAt: tempFile)
                } else {
                    try FileManager.default.moveItem(at: tempFile, to: destination)
                }
                finishOnce("saved", nil, destination.lastPathComponent)
            } catch {
                finishOnce("failed", "文件未能保存到所选位置，请检查目录权限后重试。", nil)
            }
        }

        if win.isVisible && win.attachedSheet == nil {
            panel.beginSheetModal(for: win, completionHandler: handlePanelResult)
        } else {
            let response = panel.runModal()
            handlePanelResult(response)
        }
    }

    private func launchHelper() throws {
        let executable: URL
        if let override = helperExecutableOverride {
            executable = override
        } else {
            guard let resource = Bundle.main.resourceURL else { throw DesktopError(message: "缺少音频组件。") }
            executable = resource.appendingPathComponent("ZSJHAudioHelper.app/Contents/MacOS/AudioHelper")
        }
        let process = Process(), input = Pipe(), output = Pipe()
        process.executableURL = executable
        process.environment = childEnvironment
        process.standardInput = input; process.standardOutput = output; process.standardError = FileHandle.nullDevice
        process.terminationHandler = { [weak self] process in Task { @MainActor in
            guard let self, !self.closing, self.helper === process else { return }
            let expectedExit = self.retiringHelper === process
            self.retiringHelper = nil
            if expectedExit, self.activeOutbox == nil, !self.privateStateRejected, !self.recoveryInProgress {
                self.helper = nil; self.helperInput = nil
                if !self.quitting {
                    do { try self.launchHelper(); self.publishNativeState() }
                    catch { self.failBridge("音频组件未能重新启动，请重连本机服务。") }
                }
                return
            }
            if !self.initialStartupInProgress, !self.recoveryInProgress, !self.privateStateRejected,
               self.activeInput == "live", let directory = self.activeOutbox,
               let manifest = self.boundManifest(in: directory), manifest.helperPID == process.processIdentifier {
                // The exact child that owned this epoch exited. Never let its
                // EOF, old callbacks or missing seal control the next child.
                self.helper = nil; self.helperInput = nil
                self.captureInputsStopped = true
                self.captureState = "stopping"
                self.markRelease(directory, manifest, evidence: "helper_exited")
                self.processActiveOutbox(manifest, directory: directory)
                if !self.quitting {
                    do { try self.launchHelper() }
                    catch { self.failBridge("音频组件未能重新启动，请重连本机服务。") }
                }
                return
            }
            self.failBridge("音频组件已退出，收听已停止。")
            self.startItem.isEnabled = false; self.modelItem.isEnabled = false; self.installItem.isEnabled = false
        } }
        try process.run()
        helper = process; helperInput = input.fileHandleForWriting
        sendHelper(["command": "readiness_devices"])
        LineReader(output.fileHandleForReading).startBatch(batch: { [weak self, weak process] lines in
            deliverToMain {
                guard let self, let process, self.helper === process else { return }
                for value in lines {
                    self.audioLine(value)
                }
            }
        }, ended: { [weak self, weak process] in Task { @MainActor in
                guard let self, let process, !self.closing, self.helper === process, process.isRunning else { return }
                self.status = "音频显示连接中断，录音与关键事件仍在本机保存。"
            } })
    }

    private func sendHelper(_ command: [String: Any]) {
        guard helper?.isRunning == true, let input = helperInput,
              var data = try? JSONSerialization.data(withJSONObject: command) else { return }
        data.append(10)
        do { try input.write(contentsOf: data) }
        catch { failBridge("音频控制通道不可用，收听已停止。") }
    }

    private func formatDuration(_ milliseconds: Int) -> String {
        let total = max(0, milliseconds / 1000)
        let hours = total / 3600
        let minutes = (total % 3600) / 60
        let seconds = total % 60
        return hours > 0 ? String(format: "%d:%02d:%02d", hours, minutes, seconds)
            : String(format: "%02d:%02d", minutes, seconds)
    }

    private func validMeetingID(_ id: String) -> Bool {
        !id.isEmpty && id.utf8.count <= 120
            && id.allSatisfy { $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "-" || $0 == "_") }
    }

    private func selectedMeeting() async throws -> String {
        guard pageLoaded, isWorkbench(webView.url) else { throw DesktopError(message: "请等待会议页面完成连接。") }
        let value = try await webView.evaluateJavaScript("document.getElementById('meeting-select')?.value || ''")
        guard let id = value as? String, validMeetingID(id) else {
            throw DesktopError(message: "请先在应用选择一场进行中的会议。")
        }
        return id
    }

    private func resolveStartupSelectedMeeting(
        expected: String,
        mismatchMessage: String,
        pollInterval: Duration = .milliseconds(25),
        timeout: Duration = .milliseconds(750),
        readSelection: () async throws -> String
    ) async throws -> String {
        let deadline = ContinuousClock.now.advanced(by: timeout)
        var lastError: Error?
        while !Task.isCancelled {
            do {
                let current = try await readSelection()
                if current == expected {
                    return current
                }
                lastError = DesktopError(message: mismatchMessage)
            } catch {
                lastError = error
            }
            guard ContinuousClock.now < deadline else { break }
            try await Task.sleep(for: pollInterval)
        }
        try Task.checkCancellation()
        throw lastError ?? DesktopError(message: mismatchMessage)
    }

    private func awaitSelectedMeeting(expected: String, mismatchMessage: String) async throws -> String {
        guard pageLoaded, isWorkbench(webView?.url) else {
            throw DesktopError(message: "请等待会议页面完成连接。")
        }
        return try await resolveStartupSelectedMeeting(expected: expected, mismatchMessage: mismatchMessage) { [self] in
            try await selectedMeeting()
        }
    }

    private func recordUnregisteredFileImportFailure(meeting: String, message: String) {
        captureFinish = "failed"
        captureFinishMeetingId = meeting
        captureProblem = nil
        captureProblemCode = nil
        selectedAudioError = message
        captureState = "error"
        status = "导入失败：" + message
    }

    nonisolated static func usesLongTimeoutTransport(path: String, owner: Bool, hasBody: Bool) -> Bool {
        path.hasSuffix("/audio-import/resume")
            || path.hasSuffix("/audio-import/finish")
            || path.hasSuffix("/capture/finish")
            || path.hasSuffix("/vaults/native-select")
            || (owner && path.contains("/transcript/") && !hasBody)
    }

    private func request(_ path: String, body: Data? = nil, method: String? = nil, owner: Bool = false,
                         speech: Bool = false) async throws -> Data {
        guard !privateStateRejected else { throw DesktopError(message: Self.privateStateError) }
        var request = URLRequest(url: URL(string: "http://127.0.0.1:\(port)\(path)")!)
        request.setValue("Bearer " + (owner ? ownerToken : agentToken), forHTTPHeaderField: "Authorization")
        if speech {
            guard !speechToken.isEmpty else { throw DesktopError(message: "语音组件尚未连接。") }
            request.setValue(speechToken, forHTTPHeaderField: "X-ZSJH-Speech-Token")
        }
        if let body { request.httpMethod = "POST"; request.httpBody = body; request.setValue("application/json", forHTTPHeaderField: "Content-Type") }
        if let method { request.httpMethod = method }
        // Heavy whole-file verification, capture/import finalization, and large Obsidian vault scans use the 120s transport.
        let transport = Self.usesLongTimeoutTransport(path: path, owner: owner, hasBody: body != nil) ? resumeSession : session
        let (data, response) = try await transport.data(for: request)
        guard let http = response as? HTTPURLResponse else { throw DesktopError(message: "会议服务响应无效。") }
        guard (200...299).contains(http.statusCode) else {
            // Renewal must distinguish a denied lease from a transient failure.
            if speech && path.hasSuffix("/speech-session/lease") {
                throw HTTPFailure(status: http.statusCode)
            }
            if owner || speech, let error = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let message = error["error"] as? String { throw DesktopError(message: message) }
            throw HTTPFailure(status: http.statusCode, body: data)
        }
        return data
    }

    /// The displayed speech choice and the native settings refresh can straddle a settings save.
    /// A local-only choice may arrive before a settings revision is available.
    private struct ExpectedSpeech {
        let provider: String
        let revision: Int?

        init?(localProvider: String) {
            guard localProvider == "apple_local" || localProvider == "qwen_local" else { return nil }
            provider = localProvider
            revision = nil
        }

        init?(message: [String: Any]) {
            guard let provider = message["expectedSpeechProvider"] as? String, !provider.isEmpty else { return nil }
            if let raw = message["expectedSpeechRevision"] {
                guard let number = raw as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
                      let revision = raw as? Int, revision >= 0 else { return nil }
                self.provider = provider
                self.revision = revision
            } else {
                guard let local = Self(localProvider: provider) else { return nil }
                self = local
            }
        }
    }

    private func verifySpeechSelection(_ expected: ExpectedSpeech?, provider: String) throws {
        guard let expected else { return } // Older workbench messages.
        guard expected.provider == provider, expected.revision == nil || expected.revision == speechRevision else {
            notifySpeechSettingsChanged()
            throw DesktopError(message: "转写服务或设置已变化，请重新确认转写方式和音频发送范围后重试。")
        }
    }

    private func notifySpeechSettingsChanged() {
        webView?.evaluateJavaScript("window.dispatchEvent(new CustomEvent('zsjh-speech-settings-changed'));", completionHandler: nil)
    }

    private func refreshSpeechConfiguration() async throws {
        let data = try await request("/live/v2/settings", owner: true)
        guard let settings = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let value = settings["speech"] as? [String: Any],
              let revision = settings["revision"] as? Int else {
            throw DesktopError(message: "无法读取语音设置，请重新确认转写服务后重试。")
        }
        guard revision >= speechRevision else { return }
        if let purpose = readinessProbe?["speechPurpose"] as? String,
           readinessProbe?["expectedSpeechProvider"] != nil,
           (purpose == "file" ? speechFileProvider : speechLiveProvider)
            != (value[purpose == "file" ? "file_provider" : "live_provider"] as? String ?? "apple_local") {
            cancelReadiness()
        }
        speechRevision = revision
        speechLiveProvider = value["live_provider"] as? String ?? "apple_local"
        speechFileProvider = value["file_provider"] as? String ?? "apple_local"
        speechFallbackToApple = value["fallback_to_apple"] as? Bool ?? true
        let statuses = value["verification"] as? [String: [String: [String: Any]]] ?? [:]
        speechLiveReady = statuses[speechLiveProvider]?["live"]?["status"] as? String == "passed"
        speechFileReady = statuses[speechFileProvider]?["file"]?["status"] as? String == "passed"
        publishNativeState()
    }

    private func startReadiness(id: String, body: [String: Any]) {
        func reject(_ reason: String) {
            readinessProbe = ["requestId": id, "status": "failed", "reason": reason]
            publishNativeState()
        }
        if readinessToken != nil {
            // A second click cannot replace the snapshot that owns a running trial.
            if readinessProbe?["requestId"] as? String == id { publishNativeState() }
            else {
                let current = readinessProbe
                reject("busy")
                readinessProbe = current
            }
            return
        }
        let track = (body["audioSource"] as? String).flatMap(AudioSourceKind.init(rawValue:))
        let provider = body["expectedSpeechProvider"] as? String
        let purpose = body["speechPurpose"] as? String ?? "live"
        guard (body["audioSource"] == nil || track == .microphone || track == .system),
              (body["speechPurpose"] == nil || body["speechPurpose"] is String),
              purpose == "live" || (purpose == "file" && track == nil)
                || (purpose == "speaker" && track == nil && body["expectedSpeechProvider"] == nil),
              provider == nil || provider == "apple_local" || provider == "qwen_local",
              track != nil || provider != nil || purpose == "speaker" else { reject("invalid"); return }
        if purpose == "speaker" && (!isSpeakerModelsInstalled || speakerLocalCoordinator == nil) {
            reject("unavailable")
            return
        }
        guard hostReady, pageLoaded, !bridgeFailed, !quitting else { reject("unavailable"); return }
        guard canPrepareSpeech, !recoveryInProgress, !speakerMutatingModel, activeOutbox == nil,
              fileTask == nil, speechTestID == nil, relistenWorker == nil,
              ![modelState, fileModelState].contains("downloading") else { reject("busy"); return }
        if provider == "qwen_local" && !isQwenInstalled ||
            provider == "apple_local" && (purpose == "file" ? fileModelState : modelState) != "installed" {
            reject("unavailable")
            return
        }

        // A separate, native generation keeps late WebKit or helper replies out of a reused page ID.
        let token = UUID().uuidString
        var state: [String: Any] = ["requestId": id, "speechPurpose": purpose,
                                    "status": track == nil ? "recognizing" : "running"]
        state["audioSource"] = track?.rawValue
        state["expectedSpeechProvider"] = provider
        readinessToken = token
        readinessProbe = state
        interruptRelisten()
        publishNativeState()
        readinessTimeout = Task { [weak self] in
            do { try await Task.sleep(for: .seconds(55)) } catch { return }
            guard let self, self.readinessToken == token else { return }
            self.cancelReadiness(reason: "timeout")
        }
        if purpose == "speaker" {
            let sample = resolveProbeSampleURL()
            readinessFileTask = Task { @MainActor [weak self] in
                let passed: Bool
                if let sample, let coordinator = self?.speakerLocalCoordinator {
                    passed = (try? await coordinator.checkSyntheticVoices(sample: sample)) == true
                } else {
                    passed = false
                }
                self?.receiveReadiness(token: token, result: ["status": passed ? "passed" : "failed"])
            }
        } else if purpose == "file" {
            // Apple tracks installed assets by application identity. Exercise the process
            // that actually performs file recognition, using only the packaged sample.
            let sample = resolveProbeSampleURL()
            readinessFileTask = Task { @MainActor [weak self] in
                let result = await ReadinessProbe.run(source: nil, provider: provider, sample: sample) { _ in }
                self?.receiveReadiness(token: token, result: result)
            }
        } else {
            var command: [String: Any] = ["command": "readiness_probe", "test_id": token]
            command["source"] = track?.rawValue
            command["localProvider"] = provider
            sendHelper(command)
        }
    }

    private func updateReadinessDevices(_ devices: [String: String]) {
        let previous = readinessDevices
        readinessDevices = devices
        if previous.isEmpty || liveInput.input.sources.contains(where: { source in
            let key = source == .microphone ? "inputDeviceID" : "outputDeviceID"
            return previous[key] != devices[key]
        }) {
            liveInput.invalidateRoute()
        }
        let source = readinessProbe?["audioSource"] as? String
        if !previous.isEmpty, let source {
            let mic = source == "microphone"
            let device = mic ? "inputDeviceID" : "outputDeviceID"
            let revoked = mic && previous["microphonePermission"] == "authorized"
                && devices["microphonePermission"] != "authorized"
            if previous[device] != devices[device] || revoked {
                cancelReadiness(reason: "deviceChanged")
                return
            }
        }
        publishNativeState()
    }

    private func receiveReadiness(token: String, result: [String: Any]) {
        guard token == readinessToken, let status = result["status"] as? String else { return }
        if status != "running" && status != "recognizing" {
            readinessToken = nil
            readinessFileTask = nil
            readinessTimeout?.cancel()
            readinessTimeout = nil
        }
        // Cancellation clears the UI immediately but reserves the devices until
        // the helper acknowledges teardown. Late progress/text cannot restore it.
        guard let current = readinessProbe?["status"] as? String, ["running", "recognizing"].contains(current) else {
            publishNativeState()
            return
        }
        guard activeMeeting == nil, !beginningCapture, hostReady, pageLoaded else {
            cancelReadiness(reason: "unavailable")
            return
        }
        readinessProbe?["status"] = status
        readinessProbe?["text"] = status == "passed" ? result["text"] as? String : nil
        readinessProbe?["reason"] = result["reason"] as? String
        readinessProbe?["level"] = result["level"] as? Double
        publishNativeState()
    }

    private func cancelReadiness(reason: String? = nil) {
        guard let request = readinessProbe?["requestId"] as? String else { return }
        let token = readinessToken
        readinessTimeout?.cancel()
        readinessTimeout = nil
        readinessProbe = ["requestId": request, "status": reason == nil ? "cancelled" : "failed"]
        readinessProbe?["reason"] = reason
        if let task = readinessFileTask {
            task.cancel()
            readinessFileTask = nil
        } else if let token, !bridgeFailed {
            sendHelper(["command": "cancel_readiness_probe", "test_id": token])
        }
        if bridgeFailed {
            readinessToken = nil
        } else if let token {
            // Preserve exclusion until capture teardown is acknowledged. If the
            // worker hangs, fail closed and offer the idle host recovery path.
            readinessTimeout = Task { [weak self] in
                do { try await Task.sleep(for: .seconds(4)) } catch { return }
                self?.readinessTeardownExpired(token: token)
            }
        }
        publishNativeState()
    }

    private func readinessTeardownExpired(token: String) {
        guard readinessToken == token, !closing, !quitting,
              activeMeeting == nil, activeOutbox == nil, !beginningCapture else { return }
        failBridge("音频检查未能正常结束。请重连本机服务后再试。")
        publishNativeState()
    }

    private func startSpeechProbe(_ testID: String) {
        guard hostReady, speechTestID == nil else { return }
        speechTestID = testID; speechTestError = nil
        Task {
            do {
                let path = "/live/v2/settings/speech/tests/\(testID)"
                let test = try await request(path, owner: true)
                guard let info = try JSONSerialization.jsonObject(with: test) as? [String: Any],
                      let kind = info["kind"] as? String, ["live", "file"].contains(kind) else {
                    throw DesktopError(message: "找不到待执行的转写测试。")
                }
                let data = try await request(path + "/session", body: Data("{}".utf8), owner: true, speech: true)
                guard var candidate = try JSONSerialization.jsonObject(with: data) as? [String: Any],
                      let sampleVersion = candidate.removeValue(forKey: "sample_version") as? String else {
                    throw DesktopError(message: "语音测试配置不完整，请重新安装应用。")
                }
                sendHelper(["command": "speech_probe", "test_id": testID, "kind": kind,
                            "speech": candidate, "sample_version": sampleVersion])
                try? await Task.sleep(for: .seconds(30))
                if speechTestID == testID {
                    sendHelper(["command": "cancel_speech_probe", "test_id": testID])
                    speechTestID = nil; speechTestError = "语音转写测试超时。"; publishNativeState()
                }
            } catch {
                speechTestID = nil; speechTestError = error.localizedDescription
                publishNativeState()
            }
        }
    }

    private func finishSpeechProbe(_ event: [String: Any]) {
        guard let testID = event["test_id"] as? String, speechTestID == testID else { return }
        var report = event
        report.removeValue(forKey: "type")
        report.removeValue(forKey: "test_id")
        Task {
            defer { if speechTestID == testID { speechTestID = nil }; publishNativeState() }
            do {
                let body = try JSONSerialization.data(withJSONObject: report)
                _ = try await request("/live/v2/settings/speech/tests/\(testID)/result", body: body, owner: true, speech: true)
            } catch { speechTestError = error.localizedDescription }
        }
    }

    private func resumeCloudRoute(meeting: String, epoch: String, token: String) {
        let revision = liveInput.revision, sources = liveInput.input.sources
        Task {
            do {
                let body = try JSONSerialization.data(withJSONObject: ["task_id": epoch, "kind": "live",
                    "sources": sources.map(\.rawValue), "source_revision": revision])
                let begin = ContinuousClock.now
                let data = try await request("/live/v2/meetings/\(meeting)/speech-session", body: body, speech: true)
                guard activeEpoch == epoch, activeMeeting == meeting, captureState == "listening",
                      liveInput.revision == revision, cloudRouteToken == token,
                      let speech = try JSONSerialization.jsonObject(with: data) as? [String: Any],
                      let seconds = speech["lease_seconds"] as? Double else { return }
                sendHelper(["command": "resume_cloud", "capture_epoch": epoch, "route_token": token,
                            "speech": speech, "lease_expires_uptime": ProcessInfo.processInfo.systemUptime
                            + max(0, seconds - secondsSince(begin))])
            } catch {
                guard activeEpoch == epoch, cloudRouteToken == token else { return }
                liveInput.invalidateRoute()
                status = "未能恢复云端转写，录音仍在本机。"
            }
        }
    }

    private func speechSession(meeting: String, epoch: String, kind: String,
                               sources: [AudioSourceKind]) async throws -> [String: Any] {
        let body = try speechRequest(epoch: epoch, kind: kind, sources: sources)
        let issuedAt = ContinuousClock.now
        let data = try await request("/live/v2/meetings/\(meeting)/speech-session", body: body, speech: true)
        guard var result = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let seconds = result["lease_seconds"] as? Double else {
            throw DesktopError(message: "云端转写授权响应无效。")
        }
        result["lease_expires_uptime"] = ProcessInfo.processInfo.systemUptime + max(0, seconds - secondsSince(issuedAt))
        result["lease_seconds"] = max(0, seconds - secondsSince(issuedAt))
        return result
    }

    private func speechRequest(epoch: String, kind: String, sources: [AudioSourceKind]) throws -> Data {
        try JSONSerialization.data(withJSONObject: ["task_id": epoch, "kind": kind, "sources": sources.map(\.rawValue)])
    }

    private func secondsSince(_ start: ContinuousClock.Instant) -> Double {
        let elapsed = start.duration(to: .now).components
        return Double(elapsed.seconds) + Double(elapsed.attoseconds) / 1e18
    }

    private func renewSpeechLease(meeting: String, epoch: String, kind: String, sources: [AudioSourceKind]) {
        speechLeaseTask?.cancel()
        recheckSpeechLease = { [weak self] in
            guard let self, self.activeMeeting == meeting, self.activeEpoch == epoch, !self.closing else { return }
            self.renewSpeechLease(meeting: meeting, epoch: epoch, kind: kind, sources: sources)
        }
        speechLeaseTask = Task { [weak self] in
            var consecutiveFailures = 0
            while !Task.isCancelled {
                guard let self, self.activeMeeting == meeting, self.activeEpoch == epoch else { return }
                let issuedAt = ContinuousClock.now
                do {
                    let body = try self.speechRequest(epoch: epoch, kind: kind, sources: sources)
                    let response = try await self.request("/live/v2/meetings/\(meeting)/speech-session/lease", body: body, speech: true)
                    guard !Task.isCancelled, self.activeEpoch == epoch else { return }
                    let value = try JSONSerialization.jsonObject(with: response) as? [String: Any]
                    guard let seconds = value?["lease_seconds"] as? Double else { throw DesktopError(message: "语音续租响应无效。") }
                    let remaining = max(0, seconds - self.secondsSince(issuedAt))
                    consecutiveFailures = 0
                    if kind == "live" {
                        self.sendHelper(["command": "speech_lease", "capture_epoch": epoch,
                                         "lease_expires_uptime": ProcessInfo.processInfo.systemUptime + remaining])
                    } else { self.fileLease?.renew(seconds: remaining) }
                } catch {
                    guard !Task.isCancelled, self.activeEpoch == epoch else { return }
                    if let failure = error as? HTTPFailure, [401, 403, 404, 409].contains(failure.status) {
                        self.revokeSpeech()
                        return
                    }
                    consecutiveFailures += 1
                    if consecutiveFailures >= 3 {
                        self.revokeSpeech()
                        return
                    }
                    // A transient local-server or network delay must not abort a long import.
                }
                do { try await Task.sleep(for: .seconds(1)) } catch { return }
            }
        }
    }

    private func revokeSpeech() {
        cloudResumeWatchdog?.cancel(); cloudResumeWatchdog = nil
        pendingCloudResumeContext = nil
        recheckSpeechLease = nil
        speechLeaseTask?.cancel(); speechLeaseTask = nil
        if let activeEpoch, activeInput == "live" {
            sendHelper(["command": "speech_revoke", "capture_epoch": activeEpoch])
        }
        fileLease?.revoke()
    }

    private func matchesActiveMeetingAndEpoch(meetingID: String, expectedEpoch: String?) -> Bool {
        guard self.activeMeeting == meetingID else { return false }
        if let expectedEpoch, !expectedEpoch.isEmpty, expectedEpoch != "idle" {
            return self.activeEpoch == expectedEpoch
        }
        return self.activeEpoch == nil || self.activeEpoch?.isEmpty == true
    }

    private func canPublishLocalOnlyState(meetingID: String, expectedEpoch: String?) -> Bool {
        if self.activeMeeting != nil {
            return matchesActiveMeetingAndEpoch(meetingID: meetingID, expectedEpoch: expectedEpoch)
        }
        return (expectedEpoch == nil || expectedEpoch == "idle")
            && (self.localOnlySwitchState?["meetingId"] as? String == meetingID)
    }

    private func revokeSpeechForTarget(meetingID: String, expectedEpoch: String?) {
        guard matchesActiveMeetingAndEpoch(meetingID: meetingID, expectedEpoch: expectedEpoch) else {
            return
        }
        recheckSpeechLease = nil
        speechLeaseTask?.cancel(); speechLeaseTask = nil
        if let expectedEpoch, !expectedEpoch.isEmpty, expectedEpoch != "idle", activeInput == "live" {
            sendHelper(["command": "speech_revoke", "capture_epoch": expectedEpoch])
        }
        fileLease?.revoke()
    }

    private func resolvedLocalFallbackProvider(forFile: Bool) -> String {
        if isQwenInstalled { return "qwen_local" }
        if speechFallbackToApple {
            let appleReady = forFile ? (fileModelState == "installed") : (modelState == "installed")
            if appleReady { return "apple_local" }
        }
        return "local_asr_unavailable"
    }

    private static func makeLocalOnlySwitchState(
        meetingID: String,
        captureEpoch: String,
        state: String,
        label: String,
        cloudStopped: Bool,
        bufferCleared: Bool,
        fallbackProvider: String?,
        reason: String?
    ) -> [String: Any] {
        [
            "meetingId": meetingID,
            "captureEpoch": captureEpoch,
            "state": state,
            "label": label,
            "cloudStopped": cloudStopped,
            "bufferCleared": bufferCleared,
            "fallbackProvider": fallbackProvider as Any? ?? NSNull(),
            "reason": reason as Any? ?? NSNull(),
        ]
    }

    /// Synchronously cut off outbound native audio upload on the local host (without waiting
    /// for backend HTTP round-trip), trigger backend local-only persistence, and transition
    /// to `local_only` only after a verified `LocalOnlySwitchReceipt` + backend 200 ACK arrive.
    private func switchToLocalOnly(meetingID: String, requestEpoch: String? = nil, notifyBackend: Bool = true) {
        localOnlyMeetings.insert(meetingID)
        let ownsActiveCapture = (activeMeeting == meetingID)
        let targetEpoch: String = {
            if ownsActiveCapture, let ep = activeEpoch, !ep.isEmpty { return ep }
            if let req = requestEpoch, !req.isEmpty { return req }
            return "idle"
        }()

        localOnlyReceiptWatchdog?.cancel()
        localOnlyReceiptWatchdog = nil
        cloudResumeWatchdog?.cancel()
        cloudResumeWatchdog = nil
        pendingCloudResumeContext = nil
        localOnlyBackendSwitchTask?.cancel()
        localOnlyBackendSwitchTask = nil
        localOnlySwitchState = Self.makeLocalOnlySwitchState(
            meetingID: meetingID,
            captureEpoch: targetEpoch,
            state: "stopping_external",
            label: "正在停止外部处理",
            cloudStopped: false,
            bufferCleared: false,
            fallbackProvider: nil,
            reason: nil
        )

        // 1. Immediate synchronous native cloud block (zero HTTP wait).
        var synthesizedReceipt: LocalOnlySwitchReceipt?
        var helperUnavailableEpoch: String?
        if ownsActiveCapture {
            recheckSpeechLease = nil
            speechLeaseTask?.cancel(); speechLeaseTask = nil
            if activeInput == "live", let epoch = activeEpoch {
                if helper?.isRunning == true, helperInput != nil {
                    // Always probe real local Qwen readiness inside AudioHelper first; fallback_to_apple controls secondary fallback.
                    sendHelper([
                        "command": "switch_to_local_only",
                        "meeting_id": meetingID,
                        "capture_epoch": epoch,
                        "preferred_local_provider": "qwen_local",
                        "fallback_to_apple": speechFallbackToApple,
                    ])
                    armLocalOnlyReceiptWatchdog(meetingID: meetingID, captureEpoch: epoch, notifyBackend: notifyBackend)
                } else {
                    // Fail-closed: helper process died or pipe closed -> cannot verify native buffer clear.
                    helperUnavailableEpoch = epoch
                    markLocalOnlyPendingVerification(
                        meetingID: meetingID,
                        captureEpoch: epoch,
                        reason: "helper_unavailable",
                        notifyBackend: false
                    )
                }
            } else if activeInput == "audio_file", let epoch = activeEpoch {
                fileLease?.revoke()
                fileTask?.cancel()
                let fallback = resolvedLocalFallbackProvider(forFile: true)
                let transcriber = fileTranscriber
                Task { @MainActor [weak self] in
                    await transcriber?.cancel()
                    guard let self else { return }
                    self.handleLocalOnlyReceipt(
                        LocalOnlySwitchReceipt(
                            meetingID: meetingID,
                            captureEpoch: epoch,
                            cloudStopped: true,
                            bufferCleared: true,
                            fallbackProvider: fallback
                        ),
                        notifyBackend: notifyBackend
                    )
                }
            } else {
                synthesizedReceipt = LocalOnlySwitchReceipt(
                    meetingID: meetingID,
                    captureEpoch: targetEpoch,
                    cloudStopped: true,
                    bufferCleared: true,
                    fallbackProvider: resolvedLocalFallbackProvider(forFile: false)
                )
            }
        } else {
            synthesizedReceipt = LocalOnlySwitchReceipt(
                meetingID: meetingID,
                captureEpoch: targetEpoch,
                cloudStopped: true,
                bufferCleared: true,
                fallbackProvider: resolvedLocalFallbackProvider(forFile: false)
            )
        }

        // 2. Concurrent backend transaction persistence + receipt/failure synchronization.
        if notifyBackend && port > 0 && !ownerToken.isEmpty {
            let immediateReceipt = synthesizedReceipt
            let failedHelperEpoch = helperUnavailableEpoch
            let switchTask = Task<Bool, Never> { @MainActor [weak self] in
                guard let self else { return false }
                var switchPayload: [String: Any] = [:]
                if targetEpoch != "idle" { switchPayload["capture_epoch"] = targetEpoch }
                do {
                    let body = try JSONSerialization.data(withJSONObject: switchPayload)
                    _ = try await self.request("/live/v2/meetings/\(meetingID)/local-only", body: body, owner: true)
                } catch {
                    self.markLocalOnlyPendingVerification(
                        meetingID: meetingID,
                        captureEpoch: targetEpoch,
                        reason: "backend_switch_failed",
                        notifyBackend: false
                    )
                    return false
                }
                if let failedHelperEpoch {
                    let timeoutPayload: [String: Any] = [
                        "capture_epoch": failedHelperEpoch,
                        "reason": "helper_unavailable",
                    ]
                    if let timeoutBody = try? JSONSerialization.data(withJSONObject: timeoutPayload) {
                        _ = try? await self.request(
                            "/live/v2/meetings/\(meetingID)/local-only/verify-timeout",
                            body: timeoutBody,
                            owner: true
                        )
                    }
                }
                return true
            }
            localOnlyBackendSwitchTask = switchTask
            if let immediateReceipt {
                Task { @MainActor [weak self] in
                    let ok = await switchTask.value
                    guard let self, ok else { return }
                    self.handleLocalOnlyReceipt(immediateReceipt, notifyBackend: true)
                }
            }
        } else if let synthesizedReceipt {
            handleLocalOnlyReceipt(synthesizedReceipt, notifyBackend: false)
        }
    }

    private func armLocalOnlyReceiptWatchdog(meetingID: String, captureEpoch: String, notifyBackend: Bool) {
        localOnlyReceiptWatchdog?.cancel()
        let timeout = localOnlyWatchdogTimeout
        localOnlyReceiptWatchdog = Task { @MainActor [weak self] in
            do { try await Task.sleep(for: timeout) } catch { return }
            guard let self,
                  let current = self.localOnlySwitchState,
                  current["meetingId"] as? String == meetingID,
                  current["captureEpoch"] as? String == captureEpoch,
                  current["state"] as? String == "stopping_external" else { return }
            self.markLocalOnlyPendingVerification(
                meetingID: meetingID,
                captureEpoch: captureEpoch,
                reason: "native_receipt_timeout",
                notifyBackend: notifyBackend
            )
        }
    }

    /// Single topbar「重新核实」recovery action when `localOnlySwitch.state == "pending_verification"`.
    /// Re-verifies AudioHelper cloud stop & buffer clear and re-submits `/local-only/receipt`;
    /// transitions to `local_only` ONLY after verified native receipt + backend 200 ACK.
    private func reverifyLocalOnly(meetingID: String, requestEpoch: String? = nil, notifyBackend: Bool = true) {
        localOnlyMeetings.insert(meetingID)
        let ownsActiveCapture = (activeMeeting == meetingID)
        let targetEpoch: String = {
            if ownsActiveCapture, let ep = activeEpoch, !ep.isEmpty { return ep }
            if let req = requestEpoch, !req.isEmpty { return req }
            if localOnlySwitchState?["meetingId"] as? String == meetingID,
               let prev = localOnlySwitchState?["captureEpoch"] as? String, !prev.isEmpty {
                return prev
            }
            return "idle"
        }()

        localOnlyReceiptWatchdog?.cancel()
        localOnlyReceiptWatchdog = nil
        cloudResumeWatchdog?.cancel()
        cloudResumeWatchdog = nil
        pendingCloudResumeContext = nil
        // Clear any stale failed switch task so `/local-only/receipt` can atomically fence & verify on backend.
        localOnlyBackendSwitchTask?.cancel()
        localOnlyBackendSwitchTask = nil
        localOnlySwitchState = Self.makeLocalOnlySwitchState(
            meetingID: meetingID,
            captureEpoch: targetEpoch,
            state: "stopping_external",
            label: "正在停止外部处理",
            cloudStopped: false,
            bufferCleared: false,
            fallbackProvider: nil,
            reason: nil
        )

        if ownsActiveCapture {
            recheckSpeechLease = nil
            speechLeaseTask?.cancel(); speechLeaseTask = nil
            if activeInput == "live", let epoch = activeEpoch {
                if helper?.isRunning == true, helperInput != nil {
                    sendHelper([
                        "command": "reverify_local_only",
                        "meeting_id": meetingID,
                        "capture_epoch": epoch,
                        "preferred_local_provider": "qwen_local",
                        "fallback_to_apple": speechFallbackToApple,
                    ])
                    armLocalOnlyReceiptWatchdog(meetingID: meetingID, captureEpoch: epoch, notifyBackend: notifyBackend)
                } else {
                    markLocalOnlyPendingVerification(
                        meetingID: meetingID,
                        captureEpoch: epoch,
                        reason: "helper_unavailable",
                        notifyBackend: notifyBackend
                    )
                }
                return
            } else if activeInput == "audio_file", let epoch = activeEpoch {
                fileLease?.revoke()
                fileTask?.cancel()
                let fallback = resolvedLocalFallbackProvider(forFile: true)
                let transcriber = fileTranscriber
                Task { @MainActor [weak self] in
                    await transcriber?.cancel()
                    guard let self else { return }
                    self.handleLocalOnlyReceipt(
                        LocalOnlySwitchReceipt(
                            meetingID: meetingID,
                            captureEpoch: epoch,
                            cloudStopped: true,
                            bufferCleared: true,
                            fallbackProvider: fallback
                        ),
                        notifyBackend: notifyBackend
                    )
                }
                return
            }
        }

        handleLocalOnlyReceipt(
            LocalOnlySwitchReceipt(
                meetingID: meetingID,
                captureEpoch: targetEpoch,
                cloudStopped: true,
                bufferCleared: true,
                fallbackProvider: resolvedLocalFallbackProvider(forFile: false)
            ),
            notifyBackend: notifyBackend
        )
    }

    /// Invoked after backend approves per-channel resume (`POST /live/v2/meetings/<mid>/local-only/resume`).
    /// Re-checks backend approval before lifting `localOnlyMeetings`, keeps the native cloud-audio fence
    /// intact whenever `resumeCloudAudio == false` (or unapproved), and purges pre-resume audio buffers (M33).
    private func resumeFromLocalOnly(meetingID: String, resumeCloudAudio: Bool) {
        guard port > 0, !ownerToken.isEmpty else {
            localOnlyMeetings.insert(meetingID)
            return
        }
        Task { @MainActor [weak self] in
            guard let self else { return }
            let initialExpectedEpoch: String? = {
                if self.activeMeeting == meetingID, let ep = self.activeEpoch, !ep.isEmpty { return ep }
                if self.localOnlySwitchState?["meetingId"] as? String == meetingID,
                   let prev = self.localOnlySwitchState?["captureEpoch"] as? String,
                   !prev.isEmpty,
                   prev != "idle" {
                    return prev
                }
                return nil
            }()
            let initialEpoch = initialExpectedEpoch ?? "idle"
            let initialFallback = (self.localOnlySwitchState?["meetingId"] as? String == meetingID)
                ? (self.localOnlySwitchState?["fallbackProvider"] as? String)
                : nil
            let backendStatus: [String: Any]
            do {
                let data = try await self.request("/live/v2/meetings/\(meetingID)/local-only", owner: true)
                guard let parsed = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                    throw DesktopError(message: "无法解析仅本机状态响应。")
                }
                backendStatus = parsed
            } catch {
                // M3 / M-R2: If GET /local-only fails after frontend POST /local-only/resume, fail closed completely:
                // keep `localOnlyMeetings`, revoke backend `/speech-authorization` for `meetingID` when `resumeCloudAudio == true`,
                // and touch Helper / `activeLiveProvider` / `localOnlySwitchState` ONLY if `(meetingID, initialExpectedEpoch)`
                // still matches `self.activeMeeting` & `self.activeEpoch`!
                self.localOnlyMeetings.insert(meetingID)
                if resumeCloudAudio {
                    self.failPendingCloudResume(
                        meetingID: meetingID,
                        captureEpoch: initialEpoch,
                        expectedEpoch: initialExpectedEpoch,
                        fallbackProvider: initialFallback,
                        bufferCleared: true,
                        reason: "local_only_status_check_failed"
                    )
                } else if self.canPublishLocalOnlyState(meetingID: meetingID, expectedEpoch: initialExpectedEpoch) {
                    let fallback = initialFallback ?? self.resolvedLocalFallbackProvider(forFile: self.activeInput == "audio_file")
                    let failedCheck = Self.makeLocalOnlySwitchState(
                        meetingID: meetingID,
                        captureEpoch: initialEpoch,
                        state: "normal",
                        label: "常规模式",
                        cloudStopped: true,
                        bufferCleared: true,
                        fallbackProvider: fallback,
                        reason: "local_only_status_check_failed"
                    )
                    self.localOnlySwitchState = failedCheck
                    self.dispatchLocalOnlyReceiptDOMEvent(failedCheck)
                    self.publishNativeState()
                }
                return
            }

            let stillLocalOnly = (backendStatus["active"] as? Bool) ?? true
            guard !stillLocalOnly else {
                // Backend has NOT approved leaving local_only; refuse to lift fence.
                self.localOnlyMeetings.insert(meetingID)
                return
            }
            let backendCloudApproved = (backendStatus["cloud_audio_resumed"] as? Bool == true)
            let resumedAuthGen = backendStatus["authorization_generation"] as? Int
            let restoredAt = (backendStatus["restored_at"] as? Double) ?? Date().timeIntervalSince1970
            let wantCloudAudio = resumeCloudAudio && backendCloudApproved

            // M-R2: If the active meeting or capture epoch changed while GET /local-only was in flight,
            // never clobber the new meeting's watchdogs, Helper lease, or UI state; revoke `meetingID`'s
            // backend cloud speech grant if `wantCloudAudio` was pending native confirmation.
            if self.activeMeeting != nil && !self.matchesActiveMeetingAndEpoch(meetingID: meetingID, expectedEpoch: initialExpectedEpoch) {
                self.localOnlyMeetings.insert(meetingID)
                if wantCloudAudio {
                    self.failPendingCloudResume(
                        meetingID: meetingID,
                        captureEpoch: initialEpoch,
                        expectedEpoch: initialExpectedEpoch,
                        fallbackProvider: initialFallback,
                        bufferCleared: true,
                        reason: "meeting_or_epoch_changed_during_resume"
                    )
                }
                return
            }

            if (self.localOnlySwitchState?["meetingId"] as? String == meetingID) || self.activeMeeting == meetingID {
                self.localOnlyReceiptWatchdog?.cancel()
                self.localOnlyReceiptWatchdog = nil
                self.localOnlyBackendSwitchTask?.cancel()
                self.localOnlyBackendSwitchTask = nil
            }
            if self.pendingCloudResumeContext?.meetingID == meetingID {
                self.cloudResumeWatchdog?.cancel()
                self.cloudResumeWatchdog = nil
                self.pendingCloudResumeContext = nil
            }

            let targetEpoch: String = {
                if self.activeMeeting == meetingID, let ep = self.activeEpoch, !ep.isEmpty { return ep }
                if self.localOnlySwitchState?["meetingId"] as? String == meetingID,
                   let prev = self.localOnlySwitchState?["captureEpoch"] as? String, !prev.isEmpty {
                    return prev
                }
                return "idle"
            }()

            let priorFallback = (self.localOnlySwitchState?["meetingId"] as? String == meetingID)
                ? (self.localOnlySwitchState?["fallbackProvider"] as? String)
                : nil

            if self.activeMeeting == meetingID, self.activeInput == "live", let epoch = self.activeEpoch, !epoch.isEmpty {
                if wantCloudAudio {
                    let localFallback = priorFallback ?? self.resolvedLocalFallbackProvider(forFile: false)
                    // B4: Enter explicit `resuming_cloud` pending confirmation state BEFORE `/speech-session` or Helper receipt!
                    // Keep `localOnlyMeetings` fenced, `activeLiveProvider` local, and `cloudStopped: true` until
                    // `AudioHelper` confirms every target track received DashScope `task-started`.
                    self.localOnlyMeetings.insert(meetingID)
                    let pendingPayload = Self.makeLocalOnlySwitchState(
                        meetingID: meetingID,
                        captureEpoch: epoch,
                        state: "resuming_cloud",
                        label: "正在确认云转写恢复…",
                        cloudStopped: true,
                        bufferCleared: true,
                        fallbackProvider: localFallback,
                        reason: nil
                    )
                    self.localOnlySwitchState = pendingPayload
                    self.dispatchLocalOnlyReceiptDOMEvent(pendingPayload)
                    self.publishNativeState()

                    let captureSources = self.activeSpeakerSources.isEmpty ? self.liveInput.input.sources : self.activeSpeakerSources
                    guard self.helper?.isRunning == true, self.helperInput != nil, !self.speechToken.isEmpty else {
                        self.failPendingCloudResume(
                            meetingID: meetingID,
                            captureEpoch: epoch,
                            expectedEpoch: epoch,
                            fallbackProvider: localFallback,
                            bufferCleared: true,
                            reason: "helper_unavailable"
                        )
                        return
                    }
                    do {
                        var freshSpeech = try await self.speechSession(
                            meeting: meetingID,
                            epoch: epoch,
                            kind: "live",
                            sources: captureSources
                        )
                        let expiresUptime = freshSpeech.removeValue(forKey: "lease_expires_uptime") as? Double ?? 0
                        let providerName = (freshSpeech["provider"] as? String) ?? ""
                        guard self.activeMeeting == meetingID,
                              self.activeEpoch == epoch,
                              self.localOnlySwitchState?["meetingId"] as? String == meetingID,
                              self.localOnlySwitchState?["state"] as? String == "resuming_cloud",
                              self.helper?.isRunning == true,
                              self.helperInput != nil,
                              expiresUptime > ProcessInfo.processInfo.systemUptime,
                              !providerName.isEmpty,
                              providerName != "qwen_local",
                              providerName != "apple_local" else {
                            throw DesktopError(message: "云端转写会话状态已变更，保持本机保护。")
                        }
                        let resumeRequestID = UUID().uuidString.lowercased()
                        self.pendingCloudResumeContext = PendingCloudResumeContext(
                            requestID: resumeRequestID,
                            meetingID: meetingID,
                            captureEpoch: epoch,
                            provider: providerName,
                            sources: captureSources,
                            fallbackProvider: localFallback
                        )
                        var helperCmd: [String: Any] = [
                            "command": "resume_from_local_only",
                            "resume_request_id": resumeRequestID,
                            "meeting_id": meetingID,
                            "capture_epoch": epoch,
                            "resume_cloud_audio": true,
                            "speech": freshSpeech,
                            "lease_expires_uptime": expiresUptime,
                            "restored_at": restoredAt,
                        ]
                        if let resumedAuthGen {
                            helperCmd["authorization_generation"] = resumedAuthGen
                        }
                        self.sendHelper(helperCmd)
                        self.armCloudResumeWatchdog(meetingID: meetingID, captureEpoch: epoch, requestID: resumeRequestID)
                        return
                    } catch {
                        if self.matchesActiveMeetingAndEpoch(meetingID: meetingID, expectedEpoch: epoch) {
                            var fallbackCmd: [String: Any] = [
                                "command": "resume_from_local_only",
                                "meeting_id": meetingID,
                                "capture_epoch": epoch,
                                "resume_cloud_audio": false,
                                "restored_at": restoredAt,
                            ]
                            if let resumedAuthGen {
                                fallbackCmd["authorization_generation"] = resumedAuthGen
                            }
                            self.sendHelper(fallbackCmd)
                        }
                        self.failPendingCloudResume(
                            meetingID: meetingID,
                            captureEpoch: epoch,
                            expectedEpoch: epoch,
                            fallbackProvider: localFallback,
                            bufferCleared: true,
                            reason: "cloud_speech_session_failed"
                        )
                        return
                    }
                } else {
                    var textOnlyCmd: [String: Any] = [
                        "command": "resume_from_local_only",
                        "meeting_id": meetingID,
                        "capture_epoch": epoch,
                        "resume_cloud_audio": false,
                        "restored_at": restoredAt,
                    ]
                    if let resumedAuthGen {
                        textOnlyCmd["authorization_generation"] = resumedAuthGen
                    }
                    self.sendHelper(textOnlyCmd)
                    self.localOnlyMeetings.insert(meetingID)
                    let effectiveFallback = priorFallback ?? self.resolvedLocalFallbackProvider(forFile: false)
                    let resumedPayload = Self.makeLocalOnlySwitchState(
                        meetingID: meetingID,
                        captureEpoch: targetEpoch,
                        state: "normal",
                        label: "常规模式",
                        cloudStopped: true,
                        bufferCleared: true,
                        fallbackProvider: effectiveFallback,
                        reason: nil
                    )
                    self.localOnlySwitchState = resumedPayload
                    self.dispatchLocalOnlyReceiptDOMEvent(resumedPayload)
                    self.publishNativeState()
                    return
                }
            }

            // Idle / non-live capture context (e.g. text-only resume while idle, or file import resume):
            if wantCloudAudio && self.activeMeeting == meetingID && self.activeInput == "audio_file" {
                self.localOnlyMeetings.remove(meetingID)
            } else {
                self.localOnlyMeetings.insert(meetingID)
            }
            guard self.canPublishLocalOnlyState(meetingID: meetingID, expectedEpoch: initialExpectedEpoch) else {
                return
            }
            let fileCloudResumed = wantCloudAudio && self.activeMeeting == meetingID && self.activeInput == "audio_file"
            let effectiveFallback = fileCloudResumed
                ? nil
                : (priorFallback ?? self.resolvedLocalFallbackProvider(forFile: self.activeInput == "audio_file"))
            let resumedPayload = Self.makeLocalOnlySwitchState(
                meetingID: meetingID,
                captureEpoch: targetEpoch,
                state: "normal",
                label: "常规模式",
                cloudStopped: !fileCloudResumed,
                bufferCleared: true,
                fallbackProvider: effectiveFallback,
                reason: nil
            )
            self.localOnlySwitchState = resumedPayload
            self.dispatchLocalOnlyReceiptDOMEvent(resumedPayload)
            self.publishNativeState()
        }
    }

    private func armCloudResumeWatchdog(meetingID: String, captureEpoch: String, requestID: String) {
        cloudResumeWatchdog?.cancel()
        let timeout = cloudResumeWatchdogTimeout
        cloudResumeWatchdog = Task { @MainActor [weak self] in
            do { try await Task.sleep(for: timeout) } catch { return }
            guard let self,
                  let ctx = self.pendingCloudResumeContext,
                  ctx.requestID == requestID,
                  ctx.meetingID == meetingID,
                  ctx.captureEpoch == captureEpoch else { return }
            self.failPendingCloudResume(
                meetingID: meetingID,
                captureEpoch: captureEpoch,
                expectedEpoch: captureEpoch,
                fallbackProvider: ctx.fallbackProvider,
                bufferCleared: true,
                reason: "cloud_resume_timeout",
                requestID: requestID
            )
        }
    }

    private func failPendingCloudResume(
        meetingID: String,
        captureEpoch: String,
        expectedEpoch: String? = nil,
        fallbackProvider: String?,
        bufferCleared: Bool,
        reason: String,
        requestID: String? = nil
    ) {
        let normalizedExpectedEpoch: String? = {
            if let expectedEpoch, !expectedEpoch.isEmpty, expectedEpoch != "idle" {
                return expectedEpoch
            }
            if !captureEpoch.isEmpty, captureEpoch != "idle" {
                return captureEpoch
            }
            return nil
        }()
        var ctxFallback: String? = nil
        if let ctx = pendingCloudResumeContext,
           ctx.meetingID == meetingID,
           (requestID == nil || ctx.requestID == requestID),
           (normalizedExpectedEpoch == nil || ctx.captureEpoch == normalizedExpectedEpoch) {
            ctxFallback = ctx.fallbackProvider
            cloudResumeWatchdog?.cancel()
            cloudResumeWatchdog = nil
            pendingCloudResumeContext = nil
        }

        // Always keep `meetingID` fenced locally and revoke `meetingID`'s backend speech authorization.
        localOnlyMeetings.insert(meetingID)
        if port > 0, !ownerToken.isEmpty {
            Task { @MainActor [weak self] in
                guard let self else { return }
                if let revokeBody = try? JSONSerialization.data(withJSONObject: ["revoke": true]) {
                    _ = try? await self.request(
                        "/live/v2/meetings/\(meetingID)/speech-authorization",
                        body: revokeBody,
                        method: "PUT",
                        owner: true
                    )
                }
                self.notifyWorkbenchMeetingDirty(meetingID)
            }
        }

        // M-R2: Touch Helper (`speech_revoke`), `activeLiveProvider`, and global `localOnlySwitchState`
        // ONLY when `self.activeMeeting == meetingID` AND `self.activeEpoch` matches `normalizedExpectedEpoch`!
        guard matchesActiveMeetingAndEpoch(meetingID: meetingID, expectedEpoch: normalizedExpectedEpoch) else {
            return
        }
        revokeSpeechForTarget(meetingID: meetingID, expectedEpoch: normalizedExpectedEpoch)
        let trackedFallback = (localOnlySwitchState?["meetingId"] as? String == meetingID)
            ? (localOnlySwitchState?["fallbackProvider"] as? String)
            : nil
        let resolvedFallback = fallbackProvider
            ?? ctxFallback
            ?? trackedFallback
            ?? resolvedLocalFallbackProvider(forFile: activeInput == "audio_file")
        if activeInput == "live" {
            activeLiveProvider = resolvedFallback
        }
        let downgraded = Self.makeLocalOnlySwitchState(
            meetingID: meetingID,
            captureEpoch: captureEpoch,
            state: "normal",
            label: "常规模式",
            cloudStopped: true,
            bufferCleared: bufferCleared,
            fallbackProvider: resolvedFallback,
            reason: reason
        )
        localOnlySwitchState = downgraded
        dispatchLocalOnlyReceiptDOMEvent(downgraded)
        publishNativeState()
    }

    private func markLocalOnlyPendingVerification(
        meetingID: String,
        captureEpoch: String,
        reason: String,
        notifyBackend: Bool
    ) {
        localOnlyReceiptWatchdog?.cancel()
        localOnlyReceiptWatchdog = nil
        let sameContext = (localOnlySwitchState?["meetingId"] as? String == meetingID)
            && (localOnlySwitchState?["captureEpoch"] as? String == captureEpoch)
        let prevStopped = sameContext ? ((localOnlySwitchState?["cloudStopped"] as? Bool) ?? false) : false
        let prevCleared = sameContext ? ((localOnlySwitchState?["bufferCleared"] as? Bool) ?? false) : false
        let prevFallback = sameContext ? (localOnlySwitchState?["fallbackProvider"] as? String) : nil
        let pendingPayload = Self.makeLocalOnlySwitchState(
            meetingID: meetingID,
            captureEpoch: captureEpoch,
            state: "pending_verification",
            label: "停止状态待核实",
            cloudStopped: prevStopped,
            bufferCleared: prevCleared,
            fallbackProvider: prevFallback,
            reason: reason
        )
        localOnlySwitchState = pendingPayload
        dispatchLocalOnlyReceiptDOMEvent(pendingPayload)
        if notifyBackend, port > 0, !ownerToken.isEmpty {
            Task { @MainActor [weak self] in
                guard let self else { return }
                let payload: [String: Any] = ["capture_epoch": captureEpoch, "reason": reason]
                if let body = try? JSONSerialization.data(withJSONObject: payload) {
                    _ = try? await self.request(
                        "/live/v2/meetings/\(meetingID)/local-only/verify-timeout",
                        body: body,
                        owner: true
                    )
                }
            }
        }
    }

    private func dispatchLocalOnlyReceiptDOMEvent(_ statePayload: [String: Any]) {
        guard let webView, pageLoaded, isWorkbench(webView.url), !closing,
              let data = try? JSONSerialization.data(withJSONObject: statePayload),
              let encoded = String(data: data, encoding: .utf8) else { return }
        webView.evaluateJavaScript(
            "window.dispatchEvent(new CustomEvent('zsjh-local-only-receipt',{detail:\(encoded)}));",
            completionHandler: nil
        )
    }

    private func isCurrentLocalOnlyReceiptTarget(_ receipt: LocalOnlySwitchReceipt, fromHelperPipe: Bool = false) -> Bool {
        guard !receipt.meetingID.isEmpty else { return false }
        // Helper pipe receipts belong strictly to the currently active live capture meeting & epoch.
        if fromHelperPipe {
            guard let active = activeMeeting, !active.isEmpty, receipt.meetingID == active else { return false }
            if let currentEpoch = activeEpoch, !currentEpoch.isEmpty, receipt.captureEpoch != currentEpoch {
                return false
            }
        }
        let trackedMeeting = localOnlySwitchState?["meetingId"] as? String
        let trackedEpoch = localOnlySwitchState?["captureEpoch"] as? String
        let trackedState = localOnlySwitchState?["state"] as? String

        if let trackedMeeting, !trackedMeeting.isEmpty {
            guard receipt.meetingID == trackedMeeting else { return false }
            // Never allow a late pre-resume receipt to overwrite an already-resumed `normal` state.
            if trackedState == "normal" { return false }
        } else if let active = activeMeeting, !active.isEmpty {
            guard receipt.meetingID == active else { return false }
        } else {
            return false
        }

        if activeMeeting == receipt.meetingID, let currentEpoch = activeEpoch, !currentEpoch.isEmpty {
            guard receipt.captureEpoch == currentEpoch else { return false }
        } else if let trackedEpoch, !trackedEpoch.isEmpty, trackedEpoch != "idle" {
            guard receipt.captureEpoch == trackedEpoch else { return false }
        }
        return true
    }

    private func handleLocalOnlyReceipt(
        _ receipt: LocalOnlySwitchReceipt,
        notifyBackend: Bool = true,
        fromHelperPipe: Bool = false
    ) {
        // M4: Discard late receipts from older meetings or expired capture epochs so they can never
        // overwrite the current meeting's topbar `localOnlySwitchState` or emit stale DOM events.
        guard isCurrentLocalOnlyReceiptTarget(receipt, fromHelperPipe: fromHelperPipe) else {
            return
        }
        localOnlyReceiptWatchdog?.cancel()
        localOnlyReceiptWatchdog = nil
        let verified = receipt.cloudStopped && receipt.bufferCleared
        let needsBackendAck = notifyBackend && port > 0 && !agentToken.isEmpty && !speechToken.isEmpty

        if !verified {
            let unverifiedPayload = Self.makeLocalOnlySwitchState(
                meetingID: receipt.meetingID,
                captureEpoch: receipt.captureEpoch,
                state: "pending_verification",
                label: "停止状态待核实",
                cloudStopped: receipt.cloudStopped,
                bufferCleared: receipt.bufferCleared,
                fallbackProvider: receipt.fallbackProvider,
                reason: !receipt.cloudStopped ? "cloud_not_stopped" : "buffer_not_cleared"
            )
            localOnlySwitchState = unverifiedPayload
            dispatchLocalOnlyReceiptDOMEvent(unverifiedPayload)
            if needsBackendAck {
                let pendingSwitch = localOnlyBackendSwitchTask
                Task { @MainActor [weak self] in
                    _ = await pendingSwitch?.value
                    guard let self else { return }
                    let bodyObj: [String: Any] = [
                        "meeting_id": receipt.meetingID,
                        "capture_epoch": receipt.captureEpoch,
                        "cloud_stopped": receipt.cloudStopped,
                        "buffer_cleared": receipt.bufferCleared,
                        "fallback_provider": receipt.fallbackProvider,
                    ]
                    if let body = try? JSONSerialization.data(withJSONObject: bodyObj) {
                        _ = try? await self.request(
                            "/live/v2/meetings/\(receipt.meetingID)/local-only/receipt",
                            body: body,
                            speech: true
                        )
                    }
                }
            }
            return
        }

        if !needsBackendAck {
            if activeMeeting == receipt.meetingID, activeInput == "live", activeEpoch == receipt.captureEpoch {
                activeLiveProvider = receipt.fallbackProvider
            }
            let finalPayload = Self.makeLocalOnlySwitchState(
                meetingID: receipt.meetingID,
                captureEpoch: receipt.captureEpoch,
                state: "local_only",
                label: "仅本机",
                cloudStopped: true,
                bufferCleared: true,
                fallbackProvider: receipt.fallbackProvider,
                reason: nil
            )
            localOnlySwitchState = finalPayload
            dispatchLocalOnlyReceiptDOMEvent(finalPayload)
            publishNativeState()
            return
        }

        // V3.1 §9.3 / §10.3: Keep `stopping_external` until BOTH native receipt AND backend
        // receipt confirmation succeed — never flash `local_only` prematurely before HTTP ACK.
        localOnlySwitchState = Self.makeLocalOnlySwitchState(
            meetingID: receipt.meetingID,
            captureEpoch: receipt.captureEpoch,
            state: "stopping_external",
            label: "正在停止外部处理",
            cloudStopped: true,
            bufferCleared: true,
            fallbackProvider: receipt.fallbackProvider,
            reason: nil
        )

        let pendingSwitch = localOnlyBackendSwitchTask
        Task { @MainActor [weak self] in
            if let pendingSwitch {
                let switchOK = await pendingSwitch.value
                guard let self else { return }
                if !switchOK {
                    guard self.localOnlySwitchState?["meetingId"] as? String == receipt.meetingID,
                          self.localOnlySwitchState?["captureEpoch"] as? String == receipt.captureEpoch else { return }
                    let failedPayload = Self.makeLocalOnlySwitchState(
                        meetingID: receipt.meetingID,
                        captureEpoch: receipt.captureEpoch,
                        state: "pending_verification",
                        label: "停止状态待核实",
                        cloudStopped: true,
                        bufferCleared: true,
                        fallbackProvider: receipt.fallbackProvider,
                        reason: "backend_switch_failed"
                    )
                    self.localOnlySwitchState = failedPayload
                    self.dispatchLocalOnlyReceiptDOMEvent(failedPayload)
                    return
                }
            }
            guard let self else { return }
            let bodyObj: [String: Any] = [
                "meeting_id": receipt.meetingID,
                "capture_epoch": receipt.captureEpoch,
                "cloud_stopped": receipt.cloudStopped,
                "buffer_cleared": receipt.bufferCleared,
                "fallback_provider": receipt.fallbackProvider,
            ]
            do {
                let body = try JSONSerialization.data(withJSONObject: bodyObj)
                let resp = try await self.request(
                    "/live/v2/meetings/\(receipt.meetingID)/local-only/receipt",
                    body: body,
                    speech: true
                )
                guard self.localOnlySwitchState?["meetingId"] as? String == receipt.meetingID,
                      self.localOnlySwitchState?["captureEpoch"] as? String == receipt.captureEpoch else { return }
                let ack = (try? JSONSerialization.jsonObject(with: resp) as? [String: Any]) ?? [:]
                let backendState = (ack["state"] as? String) ?? "pending_verification"
                let confirmed = backendState == "local_only"
                if confirmed,
                   self.activeMeeting == receipt.meetingID,
                   self.activeInput == "live",
                   self.activeEpoch == receipt.captureEpoch {
                    self.activeLiveProvider = receipt.fallbackProvider
                }
                let settled = Self.makeLocalOnlySwitchState(
                    meetingID: receipt.meetingID,
                    captureEpoch: receipt.captureEpoch,
                    state: confirmed ? "local_only" : "pending_verification",
                    label: confirmed ? "仅本机" : "停止状态待核实",
                    cloudStopped: true,
                    bufferCleared: true,
                    fallbackProvider: receipt.fallbackProvider,
                    reason: confirmed ? nil : ((ack["verification_reason"] as? String) ?? "backend_unverified")
                )
                self.localOnlySwitchState = settled
                self.dispatchLocalOnlyReceiptDOMEvent(settled)
                self.publishNativeState()
            } catch {
                guard self.localOnlySwitchState?["meetingId"] as? String == receipt.meetingID,
                      self.localOnlySwitchState?["captureEpoch"] as? String == receipt.captureEpoch else { return }
                let degraded = Self.makeLocalOnlySwitchState(
                    meetingID: receipt.meetingID,
                    captureEpoch: receipt.captureEpoch,
                    state: "pending_verification",
                    label: "停止状态待核实",
                    cloudStopped: true,
                    bufferCleared: true,
                    fallbackProvider: receipt.fallbackProvider,
                    reason: "receipt_ack_failed"
                )
                self.localOnlySwitchState = degraded
                self.dispatchLocalOnlyReceiptDOMEvent(degraded)
            }
        }
    }

    private func meetingSnapshot(_ id: String) async throws -> [String: Any] {
        guard validMeetingID(id) else { throw DesktopError(message: "会议标识无效。") }
        let data = try await request("/live/v2/meetings/\(id)/snapshot")
        guard let value = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              (value["meeting"] as? [String: Any])?["id"] as? String == id else {
            throw DesktopError(message: "会议服务返回了不匹配的会议。")
        }
        return value
    }

    private func meetingState(_ id: String) async throws -> String {
        guard validMeetingID(id) else { throw DesktopError(message: "会议标识无效。") }
        guard !privateStateRejected else { throw DesktopError(message: Self.privateStateError) }
        if !captureStateEndpointUnsupported {
            do {
                let data = try await request("/internal/live/v2/meetings/\(id)/capture-state")
                if let value = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                    let meetingObj = value["meeting"] as? [String: Any]
                    let returnedID = (value["id"] as? String)
                        ?? (value["meeting_id"] as? String)
                        ?? (meetingObj?["id"] as? String)
                    let state = (value["state"] as? String) ?? (meetingObj?["state"] as? String)
                    if returnedID == id, let state, !state.isEmpty {
                        return state
                    }
                }
            } catch let failure as HTTPFailure where failure.status == 404 || failure.status == 405 {
                captureStateEndpointUnsupported = true
            }
        }
        var urlRequest = URLRequest(url: URL(string: "http://127.0.0.1:\(port)/live/v2/meetings/\(id)/snapshot")!)
        urlRequest.setValue("Bearer " + agentToken, forHTTPHeaderField: "Authorization")
        if let cached = meetingStateETagCache[id] {
            urlRequest.setValue(cached.etag, forHTTPHeaderField: "If-None-Match")
        }
        let (data, response) = try await session.data(for: urlRequest)
        guard let http = response as? HTTPURLResponse else {
            throw DesktopError(message: "会议服务响应无效。")
        }
        if http.statusCode == 304, let cached = meetingStateETagCache[id] {
            return cached.state
        }
        guard (200...299).contains(http.statusCode) else {
            throw HTTPFailure(status: http.statusCode)
        }
        guard let value = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let meeting = value["meeting"] as? [String: Any],
              meeting["id"] as? String == id else {
            throw DesktopError(message: "会议服务返回了不匹配的会议。")
        }
        let state = meeting["state"] as? String ?? "unknown"
        if let etag = http.value(forHTTPHeaderField: "ETag"), !etag.isEmpty {
            if meetingStateETagCache[id] == nil && meetingStateETagCache.count >= Self.maxMeetingStateETagEntries {
                meetingStateETagCache.removeAll(keepingCapacity: true)
            }
            meetingStateETagCache[id] = (etag: etag, state: state)
        }
        return state
    }

    private func validateCaptureMeeting(_ id: String, inputKind: String = "live", replacing: Bool = false) async throws {
        let homeData = try await request("/live/v2/home")
        guard let home = try JSONSerialization.jsonObject(with: homeData) as? [String: Any],
              let member = home["member"] as? [String: Any], member["role"] as? String == "agent",
              member["enabled"] as? Bool == true, let projectID = member["project_id"] as? String,
              !projectID.isEmpty else { throw DesktopError(message: "本机采音身份不可用，请重新打开应用。") }
        let snapshot = try await meetingSnapshot(id)
        guard let meeting = snapshot["meeting"] as? [String: Any],
              let state = meeting["state"] as? String, state == "active" || (replacing && state == "ended") else {
            throw DesktopError(message: "当前会议已结束，请新建或选择会议。")
        }
        guard meeting["project_id"] as? String == projectID,
              (snapshot["capabilities"] as? [String: Any])?["audio_enabled"] as? Bool == true else {
            throw DesktopError(message: "当前会议未启用本机采音。")
        }
        guard (meeting["input_kind"] as? String ?? "live") == inputKind else {
            throw DesktopError(message: "会议输入方式不匹配，请从对应入口开始。")
        }
        guard inputKind == "audio_file" || meeting["data_scope"] as? String == "real" else {
            throw DesktopError(message: "示例会议不收听真实音频，请创建一场新会议。")
        }
    }

    @discardableResult
    private func postAudio(_ meeting: String, _ data: Data) async throws -> [String: Any]? {
        let respData = try await request("/internal/live/v2/meetings/\(meeting)/audio-events", body: data)
        notifyWorkbenchMeetingDirty(meeting)
        return (try? JSONSerialization.jsonObject(with: respData)) as? [String: Any]
    }

    private func notifyWorkbenchMeetingDirty(_ meeting: String) {
        guard let webView, pageLoaded, isWorkbench(webView.url), !closing else { return }
        let now = ContinuousClock.now
        let minInterval: Duration = .milliseconds(75)
        if let last = lastMeetingDirtyPushAt, now < last.advanced(by: minInterval) {
            if pendingDirtyMeetingID == nil {
                pendingDirtyMeetingID = meeting
            } else if meeting.isEmpty || pendingDirtyMeetingID != meeting {
                pendingDirtyMeetingID = ""
            }
            guard meetingDirtyFlushTask == nil else { return }
            let wait = now.duration(to: last.advanced(by: minInterval))
            meetingDirtyFlushTask = Task { @MainActor [weak self] in
                try? await Task.sleep(for: wait)
                guard let self else { return }
                self.meetingDirtyFlushTask = nil
                let target = self.pendingDirtyMeetingID ?? meeting
                self.pendingDirtyMeetingID = nil
                self.emitWorkbenchMeetingDirty(target)
            }
            return
        }
        pendingDirtyMeetingID = nil
        emitWorkbenchMeetingDirty(meeting)
    }

    private func emitWorkbenchMeetingDirty(_ meeting: String) {
        guard let webView, pageLoaded, isWorkbench(webView.url), !closing,
              let payload = try? JSONSerialization.data(withJSONObject: ["meetingId": meeting]),
              let encoded = String(data: payload, encoding: .utf8) else { return }
        lastMeetingDirtyPushAt = .now
        webView.evaluateJavaScript(
            "window.dispatchEvent(new CustomEvent('zsjh-meeting-dirty',{detail:\(encoded)}));",
            completionHandler: nil
        )
    }

    @objc private func startCapture() {
        #if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB && VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
        if speakerQA != nil { return /* QA owns the selected workbench action, not a global hotkey */ }
        #endif
        guard canStart, !quitting, !startupFailed, !menuCaptureDispatchPending, let window else { return }
        if window.isMiniaturized { window.deminiaturize(nil) }
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        guard window.attachedSheet == nil else { return }
        let guidance = "请在工作台打开一场进行中的实况会议，再开始收听。"
        guard workbenchConnected, let webView, isWorkbench(webView.url) else {
            showNativeError(guidance)
            return
        }
        if let local = ExpectedSpeech(localProvider: speechLiveProvider) {
            beginCapture(expectedMeeting: nil, expectedSpeech: local)
            return
        }
        // Read the selection and request consent in one turn of the workbench's event loop.
        let script = """
        (() => {
            if (location.origin !== 'http://127.0.0.1:\(port)' || location.pathname !== '/workbench') return false;
            const meetingId = document.getElementById('meeting-select')?.value;
            if (!meetingId) return false;
            return !window.dispatchEvent(new CustomEvent('zsjh-request-start-capture', {
                cancelable: true, detail: {meetingId}
            }));
        })()
        """
        menuCaptureDispatchPending = true
        webView.evaluateJavaScript(script) { [weak self] handled, error in
            guard let self else { return }
            self.menuCaptureDispatchPending = false
            guard error != nil || handled as? Bool != true, !self.closing, !self.quitting,
                  !self.beginningCapture, self.activeMeeting == nil, self.window?.attachedSheet == nil else { return }
            self.showNativeError(guidance)
        }
    }

    nonisolated private static func audioDigest(_ url: URL) async throws -> String {
        let read = Task.detached(priority: .utility) {
            try Task.checkCancellation()
            let file = try FileHandle(forReadingFrom: url)
            defer { try? file.close() }
            var digest = SHA256()
            var size = 0
            while let bytes = try file.read(upToCount: 1_048_576), !bytes.isEmpty {
                try Task.checkCancellation()
                size += bytes.count
                guard size <= 2_000_000_000 else { throw DesktopError(message: "录音已变化，请重新选择。") }
                digest.update(data: bytes)
            }
            return digest.finalize().map { String(format: "%02x", $0) }.joined()
        }
        return try await withTaskCancellationHandler {
            try await read.value
        } onCancel: {
            read.cancel()
        }
    }

    private static func playbackIdentity(_ url: URL) throws -> String {
        var st = stat()
        guard lstat(url.path, &st) == 0, st.st_mode & S_IFMT == S_IFREG, st.st_size > 0 else {
            throw DesktopError(message: "未找到可播放的本机录音，请检查会议文件夹。")
        }
        let mtime = Int64(st.st_mtimespec.tv_sec) * 1_000_000_000 + Int64(st.st_mtimespec.tv_nsec)
        let fingerprint = "\(st.st_dev):\(st.st_ino):\(st.st_size):\(mtime)"
        return SHA256.hash(data: Data(fingerprint.utf8)).map { String(format: "%02x", $0) }.joined()
    }

    private func resolveTranscriptAudio(_ source: [String: Any], meeting: [String: Any]) throws -> URL {
        let unavailable = DesktopError(message: "录音来源或时间已变化，请重新查看出处。")
        guard let epoch = source["capture_epoch"] as? String, !epoch.isEmpty,
              let channel = source["source"] as? String,
              let recordID = source["recording_id"] as? String,
              let end = (source["playback_end_ms"] ?? source["audio_end_ms"]) as? Int,
              let expected = source["playback_identity"] as? String else { throw unavailable }
        let record: [String: Any]
        if recordID == "merged" {
            guard source["playback_via"] as? String == "merged_audio",
                  ["microphone", "system"].contains(channel),
                  let merged = meeting["merged_audio"] as? [String: Any],
                  merged["state"] as? String == "saved",
                  merged["epoch_count"] as? Int == 1,
                  merged["alignment_warning"] as? Bool != true,
                  let sources = merged["source_ids"] as? [String], sources.contains("\(epoch):\(channel)") else {
                throw unavailable
            }
            record = merged
        } else {
            guard let recordings = meeting["recordings"] as? [[String: Any]],
                  let track = recordings.first(where: { $0["id"] as? String == recordID }),
                  track["source"] as? String == channel, track["epoch"] as? String == epoch,
                  ["saved", "partial"].contains(track["state"] as? String ?? "") else { throw unavailable }
            record = track
        }
        guard let duration = record["duration_ms"] as? Int, duration >= end - 50,
              let path = record["path"] as? String else { throw unavailable }
        let url = try meetingFileURL(path, meeting: meeting)
        guard try Self.playbackIdentity(url) == expected else { throw unavailable }
        return url
    }

    private static func transcriptAudioPlayer(_ url: URL) throws -> AVAudioPlayer {
        do { return try AVAudioPlayer(contentsOf: url) }
        catch { throw DesktopError(message: "无法读取这段本机音频，文件可能已损坏或格式不受支持。") }
    }

    private static func playbackRange(start: Int, end: Int, duration: TimeInterval) throws -> Range<TimeInterval> {
        let durationMS = duration * 1000
        guard start >= 0, start < end, Double(start) < durationMS,
              Double(end) <= durationMS + 50 + 0.000001 else {
            throw DesktopError(message: "原音时间超出录音范围。")
        }
        return max(0, Double(start) / 1000 - 2)..<min(duration, Double(end) / 1000 + 2)
    }

    private func stopTranscriptPlayback(requestID: String? = nil) {
        // The owner of a retired dialog must not interrupt a newer clip.
        if let requestID, requestID != transcriptPlayback?.requestID { return }
        transcriptPlayback?.task.cancel()
        transcriptPlayback = nil
        transcriptPlayer?.stop()
        transcriptPlayer = nil
    }

    private func playTranscriptClip(_ player: AVAudioPlayer, range: Range<TimeInterval>) async throws {
        try Task.checkCancellation()
        transcriptPlayer = player
        defer {
            if transcriptPlayer === player {
                player.stop()
                transcriptPlayer = nil
            }
        }
        player.currentTime = range.lowerBound
        guard player.play() else { throw DesktopError(message: "无法播放这段原音。") }
        try await Task.sleep(for: .seconds(range.upperBound - range.lowerBound))
    }

    private func playTranscriptSource(meeting: String, segmentID: String, revision: Int, requestID: String? = nil) {
        let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: ":_-"))
        guard segmentID.count <= 400, let key = segmentID.addingPercentEncoding(withAllowedCharacters: allowed) else { return }
        stopTranscriptPlayback()
        let task = Task {
            defer {
                if !Task.isCancelled { transcriptPlayback = nil }
            }
            do {
                // A single refresh lets a concurrently archived track resolve through the same checks.
                for attempt in 0...1 {
                    try Task.checkCancellation()
                    let data = try await request("/live/v2/meetings/\(meeting)/transcript/\(key)", owner: true)
                    try Task.checkCancellation()
                    let snapshot = try await meetingSnapshot(meeting)
                    try Task.checkCancellation()
                    guard let source = try JSONSerialization.jsonObject(with: data) as? [String: Any],
                          source["revision"] as? Int == revision,
                          let start = (source["playback_start_ms"] ?? source["audio_start_ms"]) as? Int,
                          let end = (source["playback_end_ms"] ?? source["audio_end_ms"]) as? Int,
                          start >= 0, end > start, let info = snapshot["meeting"] as? [String: Any] else {
                        throw DesktopError(message: "这段原话已更新，请重新查看出处。")
                    }
                    if let reason = source["audio_unavailable_reason"] as? String {
                        throw DesktopError(message: reason)
                    }
                    let player: AVAudioPlayer
                    do {
                        let url = try resolveTranscriptAudio(source, meeting: info)
                        player = try Self.transcriptAudioPlayer(url)
                        guard try Self.playbackIdentity(url) == source["playback_identity"] as? String else {
                            throw DesktopError(message: "录音已变化，请重新查看出处。")
                        }
                    } catch where attempt == 0 { continue }
                    let range = try Self.playbackRange(start: start, end: end, duration: player.duration)
                    try await playTranscriptClip(player, range: range)
                    return
                }
            } catch is CancellationError {
                return
            } catch {
                if !Task.isCancelled { showNativeError((error as? DesktopError)?.message ?? "无法打开本机录音，请重新查看出处。") }
            }
        }
        transcriptPlayback = (requestID, task)
    }

    private var canRelisten: Bool {
        hostReady && retiringHelper == nil && readinessToken == nil && !closing && !quitting && !beginningCapture && activeMeeting == nil &&
            fileTask == nil && speechTestID == nil && !qwenVerifyRunning && !qwenMutatingModel &&
            (fileModelState == "installed" || isQwenInstalled)
    }

    private func interruptRelisten() {
        relistenTask?.cancel()
        if let worker = relistenWorker { Task { await worker.cancel() } }
        Task { await QwenASRClient.shared.shutdownIfIdle() }
    }

    private func claimRelistenIfIdle() {
        guard canRelisten, relistenTask == nil else { return }
        relistenTask = Task(priority: .utility) { [self] in
            defer {
                relistenWorker = nil
                relistenTask = nil
            }
            await FileTranscription.runRelistenBurst(
                maxJobs: 16,
                canContinue: { [self] in canRelisten },
                shutdownIfIdle: { await QwenASRClient.shared.shutdownIfIdle() }
            ) { [self] markUsedQwen in
                guard let claim = try? await request("/internal/live/v2/transcript-relisten/claim",
                                                      body: Data("{}".utf8), speech: true),
                      let job = try? JSONSerialization.jsonObject(with: claim) as? [String: Any],
                      let meeting = job["meeting_id"] as? String, validMeetingID(meeting),
                      let recording = job["recording_id"] as? String, let lease = job["lease"] as? String,
                      let start = job["start_ms"] as? Int, let end = job["end_ms"] as? Int,
                      let from = job["from_ms"] as? Int, let until = job["until_ms"] as? Int,
                      0 <= from, from <= start, start < end, end <= until, until - from <= 34_000,
                      canRelisten, !Task.isCancelled else { return .stop }
                var text = ""
                var relistenProvider = "apple_local"
                var jobFailed = false
                do {
                    let snapshot = try await meetingSnapshot(meeting)
                    guard let info = snapshot["meeting"] as? [String: Any],
                          let records = info["recordings"] as? [[String: Any]],
                          let record = records.first(where: { $0["id"] as? String == recording }),
                          ["saved", "partial"].contains(record["state"] as? String ?? ""),
                          let path = record["path"] as? String, canRelisten, !Task.isCancelled else { return .stop }
                    let url = try meetingFileURL(path, meeting: info)
                    let worker = FileTranscription()
                    relistenWorker = worker
                    defer { if relistenWorker === worker { relistenWorker = nil } }
                    worker.onEvent = { [weak self] event in
                        guard self?.canRelisten == true, !Task.isCancelled else { throw CancellationError() }
                        guard event.type == "transcript.final", let a = event.audioStartMS,
                              let b = event.audioEndMS, a >= max(0, start - 120), b <= end + 120,
                              a < end, b > start, let words = event.text else { return }
                        text.append(words)
                        if text.count > 5000 { throw DesktopError(message: "复听未能定位到这句原话。") }
                    }
                    let timeout = Task {
                        try await Task.sleep(for: .seconds(45))
                        await worker.cancel()
                    }
                    defer { timeout.cancel() }
                    let relistenHotwords = job["hotwords"] as? [String] ?? []
                    let requestedProvider = job["provider"] as? String
                    let useQwenForRelisten = (requestedProvider == "qwen_local" && isQwenInstalled)
                        || (requestedProvider != "qwen_local" && fileModelState != "installed" && isQwenInstalled)
                    relistenProvider = useQwenForRelisten ? "qwen_local" : "apple_local"
                    let relistenSpeech: SpeechSessionConfig? = useQwenForRelisten
                        ? .localQwen(hotwords: relistenHotwords, fallbackToApple: speechFallbackToApple, revision: speechRevision)
                        : nil
                    let targetWindow: Range<Int>
                    if relistenSpeech != nil {
                        let qLow = max(from, max(0, start - 120))
                        let qHigh = min(until, end + 120)
                        guard qLow < qHigh else { return .stop }
                        targetWindow = qLow..<qHigh
                        markUsedQwen()
                    } else {
                        targetWindow = from..<until
                    }
                    try await worker.run(url: url, meetingID: meeting, epoch: lease, speech: relistenSpeech,
                                         localWindowMS: targetWindow, deferShutdownIfIdle: false)
                } catch {
                    text = ""
                    jobFailed = true
                }
                guard canRelisten, !Task.isCancelled else { return .stop }
                guard let body = try? JSONSerialization.data(withJSONObject: ["lease": lease, "text": text, "provider": relistenProvider]),
                      (try? await request("/internal/live/v2/meetings/\(meeting)/transcript-relisten/finish",
                                          body: body, speech: true)) != nil else {
                    return .stop
                }
                return jobFailed ? .failedAfterFinish : .completed
            }
        }
    }

    private static func inspectAudioFile(_ url: URL) async throws -> AudioFileInfo {
        guard FileManager.default.fileExists(atPath: url.path) else {
            throw DesktopError(message: "找不到所选音频，请检查原文件。")
        }
        do { return try await AudioFileInfo.inspect(url) }
        catch is CancellationError { throw CancellationError() }
        catch AudioCoreError.invalidConfig(let reason) { throw DesktopError(message: reason) }
        catch { throw DesktopError(message: "无法读取所选音频，请检查文件格式和访问权限。") }
    }

    private func chooseAudioFile(requestID: String?) {
        guard fileTask == nil else { return }
        guard hostReady, activeMeeting == nil, !beginningCapture, let window else {
            if audioSelectionRequestID != requestID {
                cancelAudioSelectionWork()
                selectedAudio = nil
                audioSelectionRequestID = requestID
            }
            selectedAudioError = "请先停止当前收听或导入。"; publishNativeState(); return
        }
        // A panel is provisional. Its cancellation must preserve the last confirmed choice,
        // including its original request ID when the user is retrying a failed import.
        let token = UUID()
        pendingAudioPicker = (token, requestID)
        let panel = NSOpenPanel()
        panel.title = "导入会议音频"
        panel.prompt = "选择音频"
        panel.canChooseDirectories = false; panel.allowsMultipleSelection = false
        panel.allowedContentTypes = AudioFileInfo.extensions.compactMap { UTType(filenameExtension: $0) }
        panel.beginSheetModal(for: window) { [weak self] response in
            self?.finishAudioPicker(token: token, url: response == .OK ? panel.url : nil)
        }
    }

    private func useMeetingAudio(meeting: String, fileID: String, requestID: String? = nil) {
        readAudioSelection(requestID: requestID, fallback: "无法读取指定录音，请检查原文件。") { [weak self] in
            guard let self else { throw CancellationError() }
            let snapshot = try await meetingSnapshot(meeting)
            try Task.checkCancellation()
            guard let source = snapshot["meeting"] as? [String: Any],
                  let recordings = source["recordings"] as? [[String: Any]],
                  let record = recordings.first(where: { $0["id"] as? String == fileID }),
                  ["saved", "partial"].contains(record["state"] as? String ?? ""),
                  let relative = record["path"] as? String else { throw DesktopError(message: "找不到已保存的录音。") }
            let url = try meetingFileURL(relative, meeting: source)
            return try await Self.loadSelectedAudio(url, checkName: false)
        }
    }

    private func finishAudioPicker(token: UUID, url: URL?) {
        guard let picker = pendingAudioPicker, picker.token == token else { return }
        pendingAudioPicker = nil
        guard let url else { return }
        readAudioSelection(requestID: picker.requestID, fallback: "无法读取所选音频，请重新选择。") {
            try await Self.loadSelectedAudio(url, checkName: true)
        }
    }

    private static func loadSelectedAudio(_ url: URL, checkName: Bool) async throws -> SelectedAudio {
        let info = try await inspectAudioFile(url)
        try Task.checkCancellation()
        if checkName && info.name.count > 255 { throw DesktopError(message: "文件名过长，请缩短后重试。") }
        let digest = try await audioDigest(url)
        return SelectedAudio(id: UUID().uuidString, url: url, info: info, digest: digest)
    }

    private func cancelAudioSelectionWork() {
        pendingAudioPicker = nil
        audioSelectionTask?.cancel()
        audioSelectionTask = nil
    }

    private func discardAudioSelection(requestID: String) {
        guard fileTask == nil else { return }
        if pendingAudioPicker?.requestID == requestID { pendingAudioPicker = nil }
        guard audioSelectionRequestID == requestID else { return }
        audioSelectionTask?.cancel()
        audioSelectionTask = nil
        audioSelectionRequestID = nil
        selectedAudio = nil
        selectedAudioError = ""
        publishNativeState()
    }

    private func readAudioSelection(requestID: String?, fallback: String,
                                    load: @escaping @MainActor () async throws -> SelectedAudio) {
        guard activeMeeting == nil, !beginningCapture, fileTask == nil, !closing else { return }
        cancelAudioSelectionWork()
        audioSelectionRequestID = requestID
        selectedAudio = nil
        selectedAudioError = ""
        audioSelectionTask = Task { [weak self] in
            guard !Task.isCancelled else { return }
            let selection: SelectedAudio?
            let message: String
            do {
                selection = try await load()
                message = ""
            } catch {
                selection = nil
                message = (error as? DesktopError)?.message ?? fallback
            }
            // Two choices in one dialog share a request ID. Cancellation also fences
            // a late success or error from the superseded choice within that dialog.
            guard let self, !Task.isCancelled, audioSelectionRequestID == requestID else { return }
            audioSelectionTask = nil
            guard activeMeeting == nil, !beginningCapture, fileTask == nil, !closing else { return }
            selectedAudio = selection
            selectedAudioError = message
            publishNativeState()
        }
        publishNativeState()
    }

    private func beginFileImport(meeting: String, fileID: String, resume: Bool = false, replacing: Bool = false,
                                 expectedSpeech: ExpectedSpeech? = nil) {
        guard activeMeeting == nil, !beginningCapture, readinessToken == nil else {
            selectedAudioError = "请先停止当前收听或导入。"; publishNativeState(); return
        }
        guard let selection = selectedAudio, selection.id == fileID,
              resume || replacing || canImport || (expectedSpeech != nil && canPrepareSpeech),
              !replacing || fileModelState == "installed" || isQwenInstalled else {
            recordUnregisteredFileImportFailure(meeting: meeting, message: "所选文件转写服务尚未就绪。")
            publishNativeState()
            return
        }
        cancelAudioSelectionWork()
        selectedAudioError = ""
        beginningCapture = true
        fileTask = Task { [self] in
            var registered = false
            var preserveSelectedAudio = false
            var epoch = UUID().uuidString
            var startMS = 0
            var revision = 1
            var initialSequence = 0
            do {
                _ = try await awaitSelectedMeeting(expected: meeting, mismatchMessage: "会议已切换，请重新导入。")
                try await validateCaptureMeeting(meeting, inputKind: "audio_file", replacing: replacing)
                guard hostReady, !quitting, try await selectedMeeting() == meeting, activeMeeting == nil else {
                    throw DesktopError(message: "应用状态已变化，请重新导入。")
                }
                try await refreshSpeechConfiguration()
                let info = try await Self.inspectAudioFile(selection.url)
                let replacingProvider: String
                if speechFileProvider == "apple_local", fileModelState == "installed" {
                    replacingProvider = "apple_local"
                } else if speechFileProvider == "qwen_local", isQwenInstalled {
                    replacingProvider = "qwen_local"
                } else {
                    replacingProvider = isQwenInstalled ? "qwen_local" : "apple_local"
                }
                var provider = replacing ? replacingProvider : speechFileProvider
                let registeredData: Data
                if resume {
                    let snapshot = try await meetingSnapshot(meeting)
                    guard let source = snapshot["meeting"] as? [String: Any],
                          let existing = source["audio_import"] as? [String: Any],
                          let existingID = existing["import_id"] as? String,
                          let existingProvider = existing["provider"] as? String,
                          ["failed", "cancelled", "interrupted"].contains(existing["state"] as? String ?? "") else {
                        throw DesktopError(message: "当前会议没有可恢复的导入任务。")
                    }
                    epoch = existingID
                    provider = existingProvider
                    let body = try JSONSerialization.data(withJSONObject: ["import_id": epoch])
                    registeredData = try await request("/internal/live/v2/meetings/\(meeting)/audio-import/resume", body: body, speech: true)
                } else {
                    // Check after the asynchronous file inspection, immediately before registration.
                    try verifySpeechSelection(expectedSpeech, provider: provider)
                    let fileReady = provider == "apple_local" ? (fileModelState == "installed")
                        : provider == "qwen_local" ? isQwenInstalled
                        : speechFileReady
                    guard fileReady else {
                        throw DesktopError(message: "所选文件转写服务尚未就绪。")
                    }
                    let body = try JSONSerialization.data(withJSONObject: ["import_id": epoch, "file_name": info.name,
                        "duration_ms": info.durationMS, "bytes": info.bytes, "provider": provider,
                        "settings_revision": speechRevision, "audio_digest": selection.digest])
                    let route = replacing ? "audio-import/retranscribe" : "audio-import"
                    registeredData = try await request("/internal/live/v2/meetings/\(meeting)/\(route)", body: body, speech: true)
                }
                registered = true
                guard let registeredMeeting = try JSONSerialization.jsonObject(with: registeredData) as? [String: Any],
                      let job = registeredMeeting[replacing ? "audio_retranscription" : "audio_import"] as? [String: Any],
                      let relative = job["original_path"] as? String else { throw DesktopError(message: "音频归档位置不可用。") }
                if let resumeFrom = job["resume_from_ms"] as? Int { startMS = max(0, resumeFrom) }
                if let resumeCount = job["resume_count"] as? Int { revision = max(1, resumeCount + 1) }
                if let lastSequence = job["last_event_seq"] as? Int { initialSequence = max(0, lastSequence) }
                let destination = try meetingFileURL(relative, meeting: registeredMeeting)
                activeInput = "audio_file"; captureProblem = nil; captureProblemCode = nil
                sourceLevels = [:]; sourceFrames = [:]; transcription = [:]
                captureFinish = nil; captureFinishMeetingId = meeting
                activeEpoch = epoch; activeMeeting = meeting; lastMeeting = meeting; captureState = "importing"
                beginningCapture = false
                if replacing {
                    guard try await Self.audioDigest(destination) == selection.digest else {
                        throw DesktopError(message: "原始录音内容已变化，保留上一版转写。")
                    }
                } else if resume {
                    status = "正在从 \(formatDuration(startMS)) 继续转写…"
                } else {
                    status = "正在保存原始音频副本…"
                    try await Task.detached(priority: .utility) {
                        let part = destination.appendingPathExtension("part")
                        guard !FileManager.default.fileExists(atPath: destination.path), !FileManager.default.fileExists(atPath: part.path) else {
                            throw DesktopError(message: "音频归档文件已存在，保留原文件。")
                        }
                        try FileManager.default.copyItem(at: selection.url, to: part)
                        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: part.path)
                        try FileManager.default.moveItem(at: part, to: destination)
                    }.value
                    guard try await Self.audioDigest(destination) == selection.digest else {
                        throw DesktopError(message: "选择后录音内容已变化，请重新导入。")
                    }
                    var recordingEvent = AudioEvent(meetingID: meeting, captureEpoch: epoch, streamID: "archive-\(epoch)",
                        seq: 1, type: "audio.recording", source: .file)
                    recordingEvent.state = "saved"; recordingEvent.audioEndMS = info.durationMS
                    try await postAudio(meeting, JSONEncoder().encode(recordingEvent))
                }
                try Task.checkCancellation()
                status = resume ? "已找到原始音频，正在继续转写…" : "原始音频已保存，正在转写…"
                let importAuthGen = registeredMeeting["authorization_generation"] as? Int
                let importStartWall = Date().timeIntervalSince1970
                let worker = FileTranscription(); fileTranscriber = worker
                worker.onEvent = { [weak self] rawEvent in
                    guard let self, !self.closing else { throw CancellationError() }
                    var event = rawEvent
                    if self.localOnlyMeetings.contains(meeting) {
                        event.authorizationGeneration = 0
                    } else if event.authorizationGeneration == nil {
                        event.authorizationGeneration = importAuthGen
                    }
                    if event.captureStartedAt == nil {
                        let nowWall = Date().timeIntervalSince1970
                        event.captureStartedAt = max(importStartWall, nowWall)
                        event.captureEndedAt = max(event.captureStartedAt ?? nowWall, nowWall)
                    }
                    let data = try JSONEncoder().encode(event)
                    try await self.postAudio(meeting, data)
                }
                if provider == "apple_local" {
                    try await worker.run(url: destination, meetingID: meeting, epoch: epoch, startMS: startMS, revision: revision)
                } else if provider == "qwen_local" {
                    guard isQwenInstalled else {
                        throw DesktopError(message: "尚未安装 Qwen3-ASR 模型，请先在设置中下载或导入。")
                    }
                    let hotwords = (job["hotwords"] as? [String]) ?? (registeredMeeting["hotwords"] as? [String]) ?? []
                    let localConfig = SpeechSessionConfig.localQwen(
                        hotwords: hotwords,
                        fallbackToApple: speechFallbackToApple,
                        revision: speechRevision
                    )
                    try await worker.run(url: destination, meetingID: meeting, epoch: epoch, speech: localConfig,
                                        startMS: startMS, revision: revision, initialSequence: initialSequence)
                } else {
                    guard !localOnlyMeetings.contains(meeting) else {
                        throw DesktopError(message: "本场已切换为仅本机模式，禁止上传音频至云端。")
                    }
                    let privateConfig = try await speechSession(meeting: meeting, epoch: epoch, kind: "file", sources: [.file])
                    let config = try JSONDecoder().decode(SpeechSessionConfig.self, from: JSONSerialization.data(withJSONObject: privateConfig))
                    let lease = SpeechLease(seconds: config.leaseSeconds ?? 0)
                    fileLease = lease
                    renewSpeechLease(meeting: meeting, epoch: epoch, kind: "file", sources: [.file])
                    try await worker.run(url: destination, meetingID: meeting, epoch: epoch, speech: config,
                                        lease: lease, startMS: startMS, revision: revision, initialSequence: initialSequence)
                }
                try Task.checkCancellation()
                captureState = "stopping"; status = "正在保存完整转写…"
                let jobKey = replacing ? "audio_retranscription" : "audio_import"
                let finish = try JSONSerialization.data(withJSONObject: ["import_id": epoch, "state": "completed"])
                let finalJob: [String: Any]?
                do {
                    let response = try await request("/internal/live/v2/meetings/\(meeting)/audio-import/finish", body: finish)
                    let completed = try JSONSerialization.jsonObject(with: response) as? [String: Any]
                    finalJob = completed?[jobKey] as? [String: Any]
                } catch {
                    if !closing,
                       let snapshot = try? await meetingSnapshot(meeting),
                       let snapMeeting = snapshot["meeting"] as? [String: Any],
                       let committedJob = snapMeeting[jobKey] as? [String: Any],
                       committedJob["import_id"] as? String == epoch,
                       committedJob["state"] as? String == "completed" {
                        finalJob = committedJob
                    } else {
                        throw error
                    }
                }
                if finalJob?["state"] as? String == "completed" {
                    status = "文件转写已完成，查证可继续进行"
                    captureState = "stopped"; captureFinish = "complete"
                } else {
                    status = finalJob?["error"] as? String ?? "无法确认转写是否完成。"
                    captureState = "error"; captureFinish = "with_gaps"
                }
            } catch {
                let cancelled = error is CancellationError || Task.isCancelled
                captureFinishMeetingId = meeting
                let jobKey = replacing ? "audio_retranscription" : "audio_import"
                if registered, !closing,
                   let snapshot = try? await meetingSnapshot(meeting),
                   let snapMeeting = snapshot["meeting"] as? [String: Any],
                   let committedJob = snapMeeting[jobKey] as? [String: Any],
                   committedJob["import_id"] as? String == epoch,
                   committedJob["state"] as? String == "completed" {
                    status = "文件转写已完成，查证可继续进行"
                    captureState = "stopped"; captureFinish = "complete"
                } else if registered, !closing {
                    let message = String(error.localizedDescription.prefix(300))
                    let finish = try? JSONSerialization.data(withJSONObject: ["import_id": epoch,
                        "state": cancelled ? "cancelled" : "failed",
                        "error": cancelled ? "导入已停止，已有转写保留。" : message])
                    let save = Task { [self] in
                        guard let finish else { return false }
                        return (try? await request("/internal/live/v2/meetings/\(meeting)/audio-import/finish", body: finish)) != nil
                    }
                    captureFinish = await save.value ? "with_gaps" : "failed"
                    captureState = cancelled && captureFinish != "failed" ? "stopped" : "error"
                    status = cancelled ? "导入已停止，已有转写保留" : "导入失败：" + error.localizedDescription
                } else if cancelled {
                    captureState = "stopped"
                    status = "导入已停止，已有转写保留"
                } else {
                    preserveSelectedAudio = true
                    recordUnregisteredFileImportFailure(meeting: meeting, message: error.localizedDescription)
                }
            }
            revokeSpeech(); fileLease = nil; fileTranscriber = nil; fileTask = nil; beginningCapture = false
            activeEpoch = nil; activeMeeting = nil
            if !preserveSelectedAudio {
                selectedAudio = nil
                audioSelectionRequestID = nil
                selectedAudioError = ""
            }
            if registered, let coord = speakerLocalCoordinator {
                Task { await coord.wake() }
            }
            publishNativeState()
        }
    }

    private func selectInput(_ input: LiveAudioInput) {
        if liveInput.input != input { cancelReadiness() }
        liveInput.select(input)
        publishNativeState()
    }

    private func recordingBody(epoch: String, input: LiveAudioInput, provider: String, speakerReady: Bool) throws -> Data {
        var body: [String: Any] = ["recording_id": epoch, "sources": input.sources.map(\.rawValue),
                                   "provider": provider, "settings_revision": speechRevision, "speaker_ready": speakerReady]
        if ExpectedSpeech(localProvider: provider) == nil {
            // A direct start can choose a new source before selectInput commits it.
            body["source_revision"] = liveInput.revision(for: input)
        }
        return try JSONSerialization.data(withJSONObject: body)
    }

    private func liveStartIsCurrent(_ generation: Int) -> Bool {
        hostReady && !closing && !quitting && activeMeeting == nil && captureGeneration == generation
    }

    private func beginCapture(expectedMeeting: String?, input: LiveAudioInput? = nil,
                              expectedSpeech: ExpectedSpeech? = nil) {
        guard canStart || (expectedSpeech != nil && canPrepareSpeech) else { publishNativeState(); return }
        cancelAudioSelectionWork()
        let requestedInput = input ?? liveInput.input
        let startingGeneration = captureGeneration
        beginningCapture = true
        status = "正在准备会议…"
        pendingSpeakerIntent = nil
        Task { [self] in
            defer { beginningCapture = false; pendingSpeakerIntent = nil; publishNativeState() }
            var unopened: (CaptureEventOutbox.Manifest, URL)?
            do {
                let meeting: String
                if let expectedMeeting {
                    meeting = try await awaitSelectedMeeting(expected: expectedMeeting, mismatchMessage: "会议已切换，请重新开始收听。")
                } else {
                    meeting = try await selectedMeeting()
                }
                try await validateCaptureMeeting(meeting)
                try await refreshSpeechConfiguration()
                guard liveStartIsCurrent(startingGeneration), try await selectedMeeting() == meeting,
                      liveStartIsCurrent(startingGeneration) else {
                    throw DesktopError(message: "会议或语音服务未就绪。")
                }
                let provider = speechLiveProvider
                try verifySpeechSelection(expectedSpeech, provider: provider)
                let sources = requestedInput.sources
                let liveReady = provider == "apple_local" ? (modelState == "installed")
                    : provider == "qwen_local" ? isQwenInstalled
                    : speechLiveReady
                guard liveReady else { throw DesktopError(message: "会议或语音服务未就绪。") }
                let epoch = UUID().uuidString
                let manifest = CaptureEventOutbox.Manifest(meetingID: meeting, epoch: epoch, sources: sources,
                    helperPID: helper?.processIdentifier, ownerPID: getpid())
                let outbox = outboxRoot.appendingPathComponent(epoch, isDirectory: true)
                try manifest.write(to: outbox)
                unopened = (manifest, outbox)
                let speakerReady = speakerQA == nil && isSpeakerModelsInstalled &&
                    speakerLocalCoordinator?.workerAvailable() == true
                let body = try recordingBody(epoch: epoch, input: requestedInput, provider: provider, speakerReady: speakerReady)
                let issuedRoute = liveInput.revision(for: requestedInput)
                let registration = try await request("/internal/live/v2/meetings/\(meeting)/recordings", body: body, speech: true)
                let snapshot = try await meetingSnapshot(meeting)
                guard let registered = try JSONSerialization.jsonObject(with: registration) as? [String: Any],
                      let directory = registered["recording_directory"] as? String,
                      let savedMeeting = snapshot["meeting"] as? [String: Any],
                      let relative = savedMeeting["directory"] as? String else {
                    throw DesktopError(message: "录音保存位置不可用，未开始收听。")
                }
                let expectedDirectory = try meetingFileURL(relative, meeting: savedMeeting)
                let registeredURL = URL(fileURLWithPath: directory, isDirectory: true)
                guard registeredURL.standardizedFileURL.path == expectedDirectory.standardizedFileURL.path,
                      registeredURL.resolvingSymlinksInPath().path == expectedDirectory.resolvingSymlinksInPath().path else {
                    throw DesktopError(message: "录音保存位置不可用，未开始收听。")
                }
                var command: [String: Any] = ["command": "start", "meeting_id": meeting, "sources": sources.map(\.rawValue),
                    "locale": "zh-CN", "capture_epoch": epoch, "recording_directory": directory, "outbox": outbox.path]
                if let authGen = savedMeeting["authorization_generation"] as? Int {
                    command["authorization_generation"] = authGen
                }
                // The authenticated registration response is the only initial speaker grant.
                if provider == "qwen_local" {
                    let hotwords = registered["hotwords"] as? [String] ?? []
                    command["speech"] = SpeechSessionConfig.localQwen(
                        hotwords: hotwords,
                        fallbackToApple: speechFallbackToApple,
                        revision: speechRevision
                    ).dictionaryRepresentation()
                } else if provider != "apple_local" {
                    guard !localOnlyMeetings.contains(meeting) else {
                        throw DesktopError(message: "本场已切换为仅本机模式，禁止向云端发送实时音频。")
                    }
                    command["route_ids"] = readinessDevices.filter { $0.key == "inputDeviceID" || $0.key == "outputDeviceID" }
                    var speech = try await speechSession(meeting: meeting, epoch: epoch, kind: "live", sources: sources)
                    command["lease_expires_uptime"] = speech.removeValue(forKey: "lease_expires_uptime")
                    command["speech"] = speech
                }
                await QwenASRClient.shared.shutdown()
                // Quit may have been cancelled while selection was in flight.
                // Recheck after the final suspension, before sending Start.
                guard liveStartIsCurrent(startingGeneration), try await selectedMeeting() == meeting,
                      liveStartIsCurrent(startingGeneration) else {
                    throw DesktopError(message: "会议已变化，未开始收听。")
                }
                try verifySpeechSelection(expectedSpeech, provider: speechLiveProvider)
                if provider != "apple_local", provider != "qwen_local", issuedRoute != liveInput.revision(for: requestedInput) {
                    throw DesktopError(message: "音源已变化，请重新确认云端转写。")
                }
                captureGeneration += 1
                selectInput(requestedInput)
                sourceLevels = [:]; sourceFrames = [:]; transcription = [:]
                captureProblem = nil; captureProblemCode = nil; captureState = "starting"
                captureFinish = nil; captureFinishMeetingId = meeting
                activeInput = "live"; activeEpoch = epoch; activeOutbox = outbox
                activeLiveProvider = provider
                activeRecordingDirectory = URL(fileURLWithPath: directory, isDirectory: true).resolvingSymlinksInPath()
                activeMeeting = meeting; lastMeeting = meeting
                activeSpeakerSources = sources
                speakerLiveWarning = nil
                cancelSpeakerAttachment()
                let intent = pendingSpeakerIntent.flatMap { $0.meeting == meeting ? $0.enabled : nil }
                let granted = speakerReady ? Self.registeredSpeakerSession(registered, epoch: epoch) : nil
                // A toggle while registration was in flight invalidates its prebuffer decision.
                activeSpeakerSessionID = intent == nil ? granted : nil
                if let sid = activeSpeakerSessionID {
                    command["speaker_prebuffer_enabled"] = true
                    command["speaker_session_id"] = sid
                }
                status = "正在连接音频…"
                unopened = nil
                sendHelper(command)
                if let sid = activeSpeakerSessionID, let coord = speakerLocalCoordinator, let pid = helper?.processIdentifier {
                    await coord.adoptLiveSession(meetingID: meeting, epoch: epoch, sessionID: sid)
                    if activeEpoch == epoch, activeSpeakerSessionID == sid {
                        speakerAttachTask = Task { @MainActor [weak self] in
                            await self?.connectSpeakerTracks(coord, meetingID: meeting, epoch: epoch, sessionID: sid,
                                                             sources: sources, pid: pid, frames: [:])
                        }
                    } else {
                        await coord.stopLiveSession(sessionID: sid)
                    }
                } else if intent == true {
                    syncLiveSpeakerSession(meetingID: meeting, enabled: true)
                }
                processActiveOutbox(manifest, directory: outbox)
                if provider != "apple_local" && provider != "qwen_local" { renewSpeechLease(meeting: meeting, epoch: epoch, kind: "live", sources: sources) }
                monitorMeeting(meeting: meeting, epoch: epoch)
            } catch {
                if let sid = activeSpeakerSessionID, let ep = activeEpoch {
                    disconnectSpeaker(sessionID: sid, epoch: ep)
                }
                if let (manifest, outbox) = unopened {
                    // A returned error cannot prove registration didn't commit.
                    // Persist a no-device-opened record and acknowledge it idempotently.
                    let writer = CaptureEventOutbox.Writer(directory: outbox, manifest: manifest)
                    writer.seal()
                    do { try await writer.flush() }
                    catch { status = "收尾记录写入失败，请检查磁盘空间和目录权限后重试。" }
                    // If the API rejected registration, there is no epoch to close.
                    // An unavailable API leaves the journal available for replay.
                    if let current = try? await meetingSnapshot(manifest.meetingID),
                       let row = current["meeting"] as? [String: Any],
                       (row["capture_epochs"] as? [String: Any])?[manifest.epoch] == nil {
                        try? FileManager.default.removeItem(at: outbox)
                    } else { _ = try? await drainOutbox(manifest, directory: outbox) }
                }
                if let target = unopened?.0.meetingID ?? expectedMeeting {
                    captureFinish = "failed"
                    captureFinishMeetingId = target
                }
                captureProblem = error.localizedDescription
                captureProblemCode = nil
                status = error.localizedDescription
                captureState = "error"
            }
        }
    }

    private func rememberEndedMeeting(_ id: String) {
        guard knownEndedMeetings.insert(id).inserted else { return }
        knownEndedMeetingOrder.append(id)
        while knownEndedMeetings.count > Self.maxKnownEndedMeetings,
              knownEndedMeetingHead < knownEndedMeetingOrder.count {
            let evicted = knownEndedMeetingOrder[knownEndedMeetingHead]
            knownEndedMeetingHead += 1
            knownEndedMeetings.remove(evicted)
        }
        if knownEndedMeetingHead >= 512 {
            knownEndedMeetingOrder.removeFirst(knownEndedMeetingHead)
            knownEndedMeetingHead = 0
        }
    }

    private func clearKnownEndedMeetings() {
        knownEndedMeetings.removeAll(keepingCapacity: false)
        knownEndedMeetingOrder.removeAll(keepingCapacity: false)
        knownEndedMeetingHead = 0
    }

    private func isReadOnlyEndedMeeting(_ id: String) async -> Bool {
        if knownEndedMeetings.contains(id) { return true }
        guard let state = try? await meetingState(id) else { return false }
        if state == "ended" {
            rememberEndedMeeting(id)
            return true
        }
        return false
    }

    private func shouldStopCaptureForSelection(capturing meeting: String, selected: String,
                                               stateProvider: ((String) async throws -> String)? = nil) async -> Bool {
        guard selected != meeting else { return false }
        if knownEndedMeetings.contains(selected) { return false }
        let resolve = stateProvider ?? { [self] id in try await self.meetingState(id) }
        guard let selectedState = try? await resolve(selected) else { return false }
        if selectedState == "ended" {
            rememberEndedMeeting(selected)
            return false
        }
        return true
    }

    private func selectionAllowsStoppingCapture(expectedMeeting: String) async throws -> Bool {
        guard pageLoaded, isWorkbench(webView.url) else {
            throw DesktopError(message: "请等待会议页面完成连接。")
        }
        let raw = try await webView.evaluateJavaScript("document.getElementById('meeting-select')?.value || ''")
        guard let selected = raw as? String else { return false }
        if selected.isEmpty || selected == expectedMeeting { return true }
        guard validMeetingID(selected) else { return false }
        return await isReadOnlyEndedMeeting(selected)
    }

    private func monitorMeeting(meeting: String, epoch: String) {
        healthTask = Task { [weak self] in
            while !Task.isCancelled {
                do { try await Task.sleep(for: .seconds(1)) } catch { return }
                guard let self, !self.closing, self.activeEpoch == epoch else { return }
                if let selected = try? await self.selectedMeeting(),
                   await self.shouldStopCaptureForSelection(capturing: meeting, selected: selected) {
                    self.stopWithStatus("会议切换，正在保存录音和转写…"); return
                }
                if let state = try? await self.meetingState(meeting), state != "active", !Task.isCancelled {
                    self.stopWithStatus("会议已改变，正在保存录音…"); return
                }
            }
        }
    }

    @objc private func stopCapture() {
        #if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB && VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
        if let meeting=speakerQALiveCapture?.meeting { stopQALiveCapture(meeting:meeting); return }
        #endif
        stopWithStatus("正在停止…")
    }

    private func stopRequestedCapture(expectedMeeting: String) {
        guard canStop else { publishNativeState(); return }
        if activeInput == "live", activeMeeting == expectedMeeting {
            stopWithStatus("正在停止…")
            return
        }
        let generation = captureGeneration
        Task {
            do {
                guard activeMeeting == expectedMeeting,
                      try await selectionAllowsStoppingCapture(expectedMeeting: expectedMeeting) else {
                    throw DesktopError(message: "当前收听的会议已变化，请检查会议状态。")
                }
                // Ended/expired meetings must still be stoppable. The authenticated
                // local snapshot and exact binding are required in every case.
                let state = try await meetingState(expectedMeeting)
                guard ["active", "ended", "expired"].contains(state), activeMeeting == expectedMeeting,
                      try await selectionAllowsStoppingCapture(expectedMeeting: expectedMeeting) else {
                    throw DesktopError(message: "会议已切换，请等待收听安全停止。")
                }
                guard !closing, captureGeneration == generation else { return }
                stopWithStatus("正在停止…")
            } catch {
                // A failed verification never leaves an active input running.
                if !closing, activeMeeting == expectedMeeting, captureGeneration == generation { stopWithStatus("会议连接已变化，正在停止收听…") }
                else { publishNativeState() }
            }
        }
    }

    private func stopWithStatus(_ message: String) {
        #if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB && VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
        if let meeting=speakerQALiveCapture?.meeting { stopQALiveCapture(meeting:meeting); return }
        #endif
        guard !privateStateRejected, activeMeeting != nil, captureState != "stopping", captureState != "stopped" else { return }
        if activeInput == "audio_file" {
            captureState = "stopping"; status = "正在停止导入并保存已有转写…"
            fileTask?.cancel()
            Task { await fileTranscriber?.cancel() }
            return
        }
        captureFinish = nil
        healthTask?.cancel(); captureState = "stopping"; stopItem.isEnabled = false
        status = message
        if let directory = activeOutbox, let manifest = try? CaptureEventOutbox.Manifest.read(from: directory) {
            processActiveOutbox(manifest, directory: directory)
        }
        sendHelper(["command": "stop", "capture_epoch": activeEpoch ?? ""])
        speechLeaseTask?.cancel(); recheckSpeechLease = nil
        inputWatchdog?.cancel()
        if let process = helper, let directory = activeOutbox, let manifest = boundManifest(in: directory),
           manifest.helperPID == process.processIdentifier {
            inputWatchdog = Task { [weak self, weak process] in
                do { try await Task.sleep(for: .seconds(2)) } catch { return }
                guard let self, let process, self.helper === process, process.isRunning,
                      self.activeEpoch == manifest.epoch, !self.captureInputsStopped,
                      !self.closing, self.captureState == "stopping" else { return }
                self.retiringHelper = process
                try? self.helperInput?.close(); self.helperInput = nil
                do { try await Task.sleep(for: .seconds(2)) } catch { return }
                guard self.helper === process, process.isRunning, self.activeEpoch == manifest.epoch,
                      !self.captureInputsStopped, !self.closing else { return }
                // Only terminationHandler can attest to an actual process exit.
                process.terminate()
            }
        }
        stopWatchdog?.cancel()
        let watchdogTimeout = stopWatchdogTimeout
        stopWatchdog = Task { [weak self] in
            do { try await Task.sleep(for: watchdogTimeout) } catch { return }
            guard let self, self.activeMeeting != nil else { return }
            if self.captureInputsStopped, let directory = self.activeOutbox,
               let manifest = self.boundManifest(in: directory) {
                guard self.markRelease(directory, manifest, evidence: "inputs_stopped") else { return }
                self.status = "收听已停止，正在同步会议状态。"
                self.wakeOutbox()
                return
            }
            if let sid = self.activeSpeakerSessionID, let ep = self.activeEpoch {
                self.disconnectSpeaker(sessionID: sid, epoch: ep)
            }
            self.captureFinish = "failed"
            self.captureState = "error"
            self.status = "录音或转写收尾未确认。本机记录已保留；请检查磁盘空间和目录权限，再点击“重试保存”。"
            if !self.captureInputsStopped, let directory = self.activeOutbox,
               (try? CaptureEventOutbox.Seal.read(from: directory)) == nil {
                self.revokeSpeech()
                // A source that has not acknowledged Stop still needs EOF.
                // A stopped helper must remain alive to retry a disk failure.
                try? self.helperInput?.close(); self.helperInput = nil
            }
            self.publishNativeState()
        }
    }

    @objc private func checkModel() {
        sendHelper(["command": "model_status", "locale": "zh-CN"])
        Task { fileModelState = await LocalSpeechModels.status(locale: "zh-CN") }
    }

    @objc private func installModel() {
        let alert = NSAlert()
        alert.messageText = "安装 Apple 本地中文识别模型？"
        alert.informativeText = "系统可能从 Apple 下载资源。会议音频仍只在本机处理。"
        alert.addButton(withTitle: "安装"); alert.addButton(withTitle: "取消")
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        status = "正在安装中文模型…"
        fileModelState = "downloading"
        Task {
            do {
                // Apple tracks availability for each application identity.
                // File analysis runs here; live capture runs in AudioHelper.
                try await LocalSpeechModels.install(locale: "zh-CN")
                fileModelState = await LocalSpeechModels.status(locale: "zh-CN")
                status = fileModelState == "installed" ? "文件转写已就绪" : "请重新检查中文模型"
            } catch {
                fileModelState = await LocalSpeechModels.status(locale: "zh-CN")
                status = "中文模型安装失败，请检查网络后重试。"
            }
        }
        if modelState != "installed" { modelState = "downloading" }
        sendHelper(["command": "install_model", "locale": "zh-CN", "allow_download": true])
    }

    private func checkSpeakerModels() {
        Task { @MainActor [weak self] in
            let snap = await SpeakerModelManager.shared.statusSnapshot()
            guard let self else { return }
            self.speakerModelSnapshot = snap
            self.publishNativeState()
        }
    }

    private func updateSpeakerModelProgress(_ snap: SpeakerModelSnapshotStatus, force: Bool = false) {
        let statusChanged = speakerModelSnapshot?.status != snap.status
        speakerModelSnapshot = snap
        let now = ContinuousClock.now
        if force || statusChanged || speakerLastProgressPublish.duration(to: now) >= .milliseconds(120) {
            speakerLastProgressPublish = now
            publishNativeState()
        }
    }

    private func installSpeakerModels() {
        guard hostReady, !speakerMutatingModel else { return }
        let current = speakerModelSnapshot?.status
        guard current != "downloading" && current != "verifying" else { return }
        speakerMutatingModel = true
        publishNativeState()
        Task { @MainActor [weak self] in
            defer {
                self?.speakerMutatingModel = false
                self?.publishNativeState()
            }
            do {
                let finalSnap = try await SpeakerModelManager.shared.downloadAndInstall { [weak self] snap in
                    Task { @MainActor in self?.updateSpeakerModelProgress(snap) }
                }
                self?.updateSpeakerModelProgress(finalSnap, force: true)
                if let coord = self?.speakerLocalCoordinator { await coord.wake() }
            } catch {
                let snap = await SpeakerModelManager.shared.statusSnapshot()
                self?.updateSpeakerModelProgress(snap, force: true)
            }
        }
    }

    private func importCachedSpeakerModels() {
        guard hostReady, !speakerMutatingModel else { return }
        let current = speakerModelSnapshot?.status
        guard current != "downloading" && current != "verifying" else { return }
        speakerMutatingModel = true
        publishNativeState()
        Task { @MainActor [weak self] in
            defer {
                self?.speakerMutatingModel = false
                self?.publishNativeState()
            }
            do {
                let finalSnap = try await SpeakerModelManager.shared.importFromLocalCache { [weak self] snap in
                    Task { @MainActor in self?.updateSpeakerModelProgress(snap) }
                }
                self?.updateSpeakerModelProgress(finalSnap, force: true)
                if let coord = self?.speakerLocalCoordinator { await coord.wake() }
            } catch {
                let snap = await SpeakerModelManager.shared.statusSnapshot()
                self?.updateSpeakerModelProgress(snap, force: true)
            }
        }
    }

    private func cancelSpeakerModelsDownload() {
        Task { @MainActor [weak self] in
            await SpeakerModelManager.shared.cancelDownload()
            let snap = await SpeakerModelManager.shared.statusSnapshot()
            self?.updateSpeakerModelProgress(snap, force: true)
        }
    }

    private func removeSpeakerModels() {
        guard hostReady else { return }
        let current = speakerModelSnapshot?.status
        guard activeMeeting == nil, !beginningCapture, !speakerMutatingModel,
              current != "downloading", current != "verifying" else {
            showNativeError("请先停止当前会议收听或下载任务，再移除发言人模型。")
            return
        }
        let installed = isSpeakerModelsInstalled
        let alert = NSAlert()
        alert.messageText = installed ? "移除本机发言人分人与声纹模型？" : "清理未完成的发言人模型下载缓存？"
        alert.informativeText = installed
            ? "将释放约 60 MB 磁盘空间；仅移除受管模型与临时分片文件，保留目录内其他无关文件。已保存的本机声纹档案不受影响，后续可随时重新下载。"
            : "仅移除受管模型与临时分片文件，保留目录内其他无关文件。"
        alert.addButton(withTitle: installed ? "移除模型" : "清理缓存")
        alert.addButton(withTitle: "取消")
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        let postModal = speakerModelSnapshot?.status
        guard hostReady, !closing, !quitting, activeMeeting == nil, !beginningCapture, !speakerMutatingModel,
              postModal != "downloading", postModal != "verifying" else {
            showNativeError("任务状态已变化，请确认没有正在进行的收听或下载后再试。")
            return
        }
        speakerMutatingModel = true
        publishNativeState()
        Task { @MainActor [weak self] in
            guard let self else { return }
            defer {
                self.speakerMutatingModel = false
                self.publishNativeState()
            }
            if let coord = self.speakerLocalCoordinator { await coord.stopForModelRemoval() }
            do {
                let snap = try await SpeakerModelManager.shared.removeModels()
                self.speakerModelSnapshot = snap
                self.publishNativeState()
            } catch {
                self.speakerModelSnapshot = await SpeakerModelManager.shared.statusSnapshot()
                self.publishNativeState()
                self.showNativeError(error.localizedDescription)
            }
        }
    }

    private func checkQwenModel() {
        Task { @MainActor [weak self] in
            let snap = await QwenModelManager.shared.statusSnapshot()
            guard let self else { return }
            self.qwenModelSnapshot = snap
            self.publishNativeState()
        }
    }

    private func updateQwenProgress(_ snap: QwenModelSnapshotStatus, force: Bool = false) {
        let statusChanged = qwenModelSnapshot?.status != snap.status
        qwenModelSnapshot = snap
        let now = ContinuousClock.now
        if force || statusChanged || qwenLastProgressPublish.duration(to: now) >= .milliseconds(120) {
            qwenLastProgressPublish = now
            publishNativeState()
        }
    }

    private func installQwenModel() {
        guard hostReady, activeMeeting == nil, !beginningCapture, fileTask == nil,
              !qwenVerifyRunning, !qwenMutatingModel, speechTestID == nil else { return }
        let current = qwenModelSnapshot?.status
        guard current != "downloading" && current != "verifying" else { return }
        qwenMutatingModel = true
        qwenProbeResult = nil
        interruptRelisten()
        publishNativeState()
        Task { @MainActor [weak self] in
            defer {
                self?.qwenMutatingModel = false
                self?.publishNativeState()
            }
            await QwenASRClient.shared.shutdown()
            do {
                let finalSnap = try await QwenModelManager.shared.downloadAndInstall { [weak self] snap in
                    Task { @MainActor in self?.updateQwenProgress(snap) }
                }
                self?.updateQwenProgress(finalSnap, force: true)
            } catch let err as QwenModelError where err == .cancelled {
                let snap = await QwenModelManager.shared.statusSnapshot()
                self?.updateQwenProgress(snap, force: true)
            } catch {
                let snap = await QwenModelManager.shared.statusSnapshot()
                self?.updateQwenProgress(snap, force: true)
            }
        }
    }

    private func importCachedQwenModel() {
        guard hostReady, activeMeeting == nil, !beginningCapture, fileTask == nil,
              !qwenVerifyRunning, !qwenMutatingModel, speechTestID == nil else { return }
        let current = qwenModelSnapshot?.status
        guard current != "downloading" && current != "verifying" else { return }
        qwenMutatingModel = true
        qwenProbeResult = nil
        interruptRelisten()
        publishNativeState()
        Task { @MainActor [weak self] in
            defer {
                self?.qwenMutatingModel = false
                self?.publishNativeState()
            }
            await QwenASRClient.shared.shutdown()
            do {
                let finalSnap = try await QwenModelManager.shared.importFromLocalCache { [weak self] snap in
                    Task { @MainActor in self?.updateQwenProgress(snap) }
                }
                self?.updateQwenProgress(finalSnap, force: true)
            } catch {
                let snap = await QwenModelManager.shared.statusSnapshot()
                self?.updateQwenProgress(snap, force: true)
            }
        }
    }

    private func cancelQwenDownload() {
        Task { @MainActor [weak self] in
            await QwenModelManager.shared.cancelDownload()
            let snap = await QwenModelManager.shared.statusSnapshot()
            self?.updateQwenProgress(snap, force: true)
        }
    }

    private func resolveProbeSampleURL() -> URL? {
        let fm = FileManager.default
        var candidates: [URL] = []
        if let res = Bundle.main.resourceURL {
            candidates.append(res.appendingPathComponent("ZSJHAudioHelper.app/Contents/Resources/speech-probe-zh-CN.wav"))
            candidates.append(res.appendingPathComponent("speech-probe-zh-CN.wav"))
        }
        if let direct = Bundle.main.url(forResource: "speech-probe-zh-CN", withExtension: "wav") {
            candidates.append(direct)
        }
        if let exec = Bundle.main.executableURL {
            var cursor = exec.deletingLastPathComponent()
            for _ in 0..<5 {
                candidates.append(cursor.appendingPathComponent("build/ZSJHAudioHelper.app/Contents/Resources/speech-probe-zh-CN.wav"))
                candidates.append(cursor.appendingPathComponent("Resources/speech-probe-zh-CN.wav"))
                cursor.deleteLastPathComponent()
            }
        }
        return candidates.first { fm.isReadableFile(atPath: $0.path) }
    }

    private func verifyQwenModel() {
        guard hostReady, !qwenVerifyRunning, !qwenMutatingModel, speechTestID == nil, isQwenInstalled,
              activeMeeting == nil, !beginningCapture, fileTask == nil else { return }
        guard let sampleURL = resolveProbeSampleURL() else {
            qwenProbeResult = ["status": "failed", "error": "未找到内置语音测试样本，请检查安装包。"]
            publishNativeState()
            return
        }
        interruptRelisten()
        qwenVerifyRunning = true
        qwenProbeResult = nil
        publishNativeState()
        Task { @MainActor [weak self] in
            defer {
                self?.qwenVerifyRunning = false
                self?.publishNativeState()
            }
            do {
                let resp = try await QwenASRClient.shared.probe(sampleURL: sampleURL)
                await QwenASRClient.shared.shutdownIfIdle()
                let trimmed = resp.text.trimmingCharacters(in: .whitespacesAndNewlines)
                let passed = !trimmed.isEmpty && (trimmed.contains("语音转写") || trimmed.contains("完整识别") || trimmed.count >= 6)
                self?.qwenProbeResult = [
                    "status": passed ? "passed" : "failed",
                    "elapsedMS": resp.elapsedMS,
                    "peakMemoryMB": resp.peakMemoryMB,
                    "text": trimmed,
                    "error": passed ? NSNull() : "样本转写结果不完整",
                ]
            } catch {
                await QwenASRClient.shared.shutdownIfIdle()
                self?.qwenProbeResult = [
                    "status": "failed",
                    "error": error.localizedDescription,
                ]
            }
        }
    }

    private func removeQwenModel() {
        guard hostReady else { return }
        let current = qwenModelSnapshot?.status
        guard activeMeeting == nil, !beginningCapture, fileTask == nil,
              !qwenVerifyRunning, !qwenMutatingModel, speechTestID == nil,
              current != "downloading", current != "verifying" else {
            showNativeError("当前有正在运行的转写、下载或自检任务，请先停止后再移除模型。")
            return
        }
        let installed = isQwenInstalled
        let alert = NSAlert()
        alert.messageText = installed ? "移除 Qwen3-ASR 模型？" : "清理未完成的模型下载缓存？"
        alert.informativeText = installed
            ? "将释放约 2.47 GB 磁盘空间；仅移除受管模型与临时分片文件，保留目录内其他无关文件。若默认转写方式正在使用该模型，将自动切回 Apple 中文识别；后续可随时重新下载或导入。"
            : "仅移除受管模型与临时分片文件，保留目录内其他无关文件。"
        alert.addButton(withTitle: installed ? "移除模型" : "清理缓存")
        alert.addButton(withTitle: "取消")
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        let postModal = qwenModelSnapshot?.status
        guard hostReady, !closing, !quitting, activeMeeting == nil, !beginningCapture, fileTask == nil,
              !qwenVerifyRunning, !qwenMutatingModel, speechTestID == nil,
              postModal != "downloading", postModal != "verifying" else {
            showNativeError("任务状态已变化，请确认没有正在进行的转写或下载后再试。")
            return
        }
        qwenMutatingModel = true
        publishNativeState()
        interruptRelisten()
        Task { @MainActor [weak self] in
            guard let self else { return }
            defer {
                self.qwenMutatingModel = false
                self.publishNativeState()
            }
            await QwenASRClient.shared.shutdown()
            do {
                let snap = try await QwenModelManager.shared.removeModel()
                self.qwenProbeResult = nil
                self.qwenModelSnapshot = snap
                if self.speechLiveProvider == "qwen_local" || self.speechFileProvider == "qwen_local" {
                    let revertedLive = self.speechLiveProvider == "qwen_local" ? "apple_local" : self.speechLiveProvider
                    let revertedFile = self.speechFileProvider == "qwen_local" ? "apple_local" : self.speechFileProvider
                    if let payload = try? JSONSerialization.data(withJSONObject: [
                        "revision": self.speechRevision,
                        "live_provider": revertedLive,
                        "file_provider": revertedFile,
                        "fallback_to_apple": self.speechFallbackToApple,
                    ]) {
                        _ = try? await self.request("/live/v2/settings/speech", body: payload, method: "PUT", owner: true)
                        try? await self.refreshSpeechConfiguration()
                        self.notifySpeechSettingsChanged()
                    }
                }
                self.publishNativeState()
            } catch {
                let snap = await QwenModelManager.shared.statusSnapshot()
                self.qwenModelSnapshot = snap
                self.publishNativeState()
                self.showNativeError(error.localizedDescription)
            }
        }
    }

    private static func registeredSpeakerSession(_ registration: [String: Any], epoch: String) -> String? {
        guard registration["capture_epoch"] as? String == epoch,
              let config = registration["speaker_live"] as? [String: Any], config["enabled"] as? Bool == true,
              let sid = config["live_session_id"] as? String,
              AudioCore.isValidSpeakerSessionID(sid) else { return nil }
        return sid
    }

    private func enqueueLiveSegmentClassification(_ dispatch: PendingLiveClassifyDispatch) {
        if pendingLiveClassifyQueue.count >= Self.maxPendingLiveClassifyQueue {
            pendingLiveClassifyQueue.removeFirst(pendingLiveClassifyQueue.count - Self.maxPendingLiveClassifyQueue + 1)
        }
        pendingLiveClassifyQueue.append(dispatch)
        guard liveClassifyDrainTask == nil else { return }
        liveClassifyDrainTask = Task { @MainActor [weak self] in
            while let self, !Task.isCancelled, !self.pendingLiveClassifyQueue.isEmpty {
                let item = self.pendingLiveClassifyQueue.removeFirst()
                await item.coord.classifyLiveSegment(
                    meetingID: item.meetingID, epoch: item.epoch, sessionID: item.sessionID,
                    source: item.source, segmentID: item.segmentID, startMS: item.startMS, endMS: item.endMS,
                    revision: item.revision, acousticRevision: item.acousticRevision
                )
            }
            // Cancellation already detached this task. A new session may now
            // own the drain while the previous request finishes its await.
            if !Task.isCancelled { self?.liveClassifyDrainTask = nil }
        }
    }

    private func cancelSpeakerAttachment(preserveLiveClassifications: Bool = false) {
        speakerAttachTask?.cancel()
        speakerAttachTask = nil
        speakerReconnectTask?.cancel()
        speakerReconnectTask = nil
        activeSpeakerTargets = []
        speakerReconnectCount = 0
        attachedSpeakerSources = []
        if !preserveLiveClassifications {
            pendingLiveClassifyQueue.removeAll()
            liveClassifyDrainTask?.cancel()
            liveClassifyDrainTask = nil
        }
        if let pending = pendingSpeakerArm {
            pendingSpeakerArm = nil
            pending.continuation.resume(returning: nil)
        }
    }

    private func disconnectSpeaker(sessionID: String, epoch: String, warn: Bool = false) {
        guard activeEpoch == epoch, activeSpeakerSessionID == sessionID else { return }
        activeSpeakerSessionID = nil
        cancelSpeakerAttachment()
        if warn { speakerLiveWarning = "实时分人暂不可用，录音和转写继续。" }
        sendHelper(["command": "speaker_stop", "capture_epoch": epoch, "speaker_session_id": sessionID])
        if let coord = speakerLocalCoordinator {
            Task { await coord.stopLiveSession(sessionID: sessionID) }
        }
        publishNativeState()
    }

    private func syncLiveSpeakerSession(meetingID: String, enabled: Bool) {
        guard let coord = speakerLocalCoordinator else { return }
        Task { await coord.wake() }
        if beginningCapture && activeMeeting == nil {
            pendingSpeakerIntent = (meetingID, enabled)
        }
        guard speakerQA == nil, activeMeeting == meetingID, let epoch = activeEpoch,
              activeInput == "live", captureState == "listening" || captureState == "starting" else { return }
        speakerLiveWarning = nil
        if let current = activeSpeakerSessionID {
            if enabled { return }
            disconnectSpeaker(sessionID: current, epoch: epoch)
        }
        cancelSpeakerAttachment()
        guard enabled, isSpeakerModelsInstalled, coord.workerAvailable(), let pid = helper?.processIdentifier else {
            publishNativeState()
            return
        }
        let sources = activeSpeakerSources
        speakerAttachTask = Task { @MainActor [weak self] in
            guard let self, let sid = await coord.enableDuringCapture(meetingID: meetingID, epoch: epoch) else { return }
            guard !Task.isCancelled, self.activeMeeting == meetingID, self.activeEpoch == epoch,
                  self.captureState == "starting" || self.captureState == "listening" else {
                await coord.stopLiveSession(sessionID: sid)
                return
            }
            self.activeSpeakerSessionID = sid
            guard let frames = await self.requestHelperSpeakerArm(meetingID: meetingID, epoch: epoch, sessionID: sid),
                  Set(frames.keys) == Set(sources.map(\.rawValue)), !Task.isCancelled,
                  await coord.recordBoundary(meetingID: meetingID, epoch: epoch, sessionID: sid, frames: frames) else {
                self.disconnectSpeaker(sessionID: sid, epoch: epoch, warn: true)
                return
            }
            await self.connectSpeakerTracks(coord, meetingID: meetingID, epoch: epoch, sessionID: sid,
                                            sources: sources, pid: pid, frames: frames)
        }
    }

    private func connectSpeakerTracks(_ coord: SpeakerLocalCoordinator, meetingID: String, epoch: String,
                                      sessionID: String, sources: [AudioSourceKind], pid: Int32,
                                      frames: [String: UInt64]) async {
        let targets = await coord.attachLiveSession(meetingID: meetingID, epoch: epoch, sessionID: sessionID,
                                                   sources: sources, helperPID: pid, authorizedStartFrames: frames)
        guard !Task.isCancelled, activeMeeting == meetingID, activeEpoch == epoch,
              activeSpeakerSessionID == sessionID else { return }
        let expected = Set(sources)
        guard !expected.isEmpty, Set(targets.map(\.source)) == expected else {
            disconnectSpeaker(sessionID: sessionID, epoch: epoch, warn: true)
            return
        }
        if await attachSpeakerTargets(targets, meetingID: meetingID, epoch: epoch, sessionID: sessionID) {
            activeSpeakerTargets = targets
            speakerReconnectCount = 0
            await coord.acknowledgeLiveTracks(sessionID: sessionID, sources: expected)
        }
    }

    private func attachSpeakerTargets(_ targets: [SpeakerLiveTrackTarget], meetingID: String,
                                      epoch: String, sessionID: String) async -> Bool {
        let expected = Set(targets.map(\.source))
        for _ in 0..<3 {
            let missing = targets.filter { !attachedSpeakerSources.contains($0.source) }
            if !missing.isEmpty {
                sendHelper([
                    "command": "speaker_attach", "meeting_id": meetingID, "capture_epoch": epoch,
                    "speaker_session_id": sessionID,
                    "speaker_tracks": missing.map { [
                        "source": $0.source.rawValue, "socket_path": $0.socketPath, "worker_pid": $0.workerPID,
                    ] as [String: Any] },
                ])
            }
            // Permission dialogs may outlast connection retries. Only count time after the inputs start.
            var deadline: ContinuousClock.Instant?
            while !Task.isCancelled, activeEpoch == epoch, activeMeeting == meetingID,
                  activeSpeakerSessionID == sessionID {
                if attachedSpeakerSources == expected {
                    return true
                }
                if captureState != "starting" {
                    if captureState != "listening" { return false }
                    if deadline == nil { deadline = ContinuousClock.now.advanced(by: speakerAttachTimeout) }
                    if let deadline, ContinuousClock.now >= deadline { break }
                }
                do { try await Task.sleep(for: speakerAttachPollInterval) } catch { return false }
            }
            guard !Task.isCancelled, activeEpoch == epoch, activeMeeting == meetingID,
                  activeSpeakerSessionID == sessionID else { return false }
        }
        disconnectSpeaker(sessionID: sessionID, epoch: epoch, warn: true)
        return false
    }

    private func requestHelperSpeakerArm(meetingID: String, epoch: String, sessionID: String) async -> [String: UInt64]? {
        if let prev = pendingSpeakerArm {
            pendingSpeakerArm = nil
            prev.continuation.resume(returning: nil)
        }
        return await withCheckedContinuation { cont in
            pendingSpeakerArm = (sessionID, cont)
            sendHelper([
                "command": "speaker_arm",
                "meeting_id": meetingID,
                "capture_epoch": epoch,
                "speaker_session_id": sessionID,
            ])
            Task { @MainActor [weak self] in
                try? await Task.sleep(for: .seconds(2))
                guard let self, let pending = self.pendingSpeakerArm, pending.sessionID == sessionID else { return }
                self.pendingSpeakerArm = nil
                pending.continuation.resume(returning: nil)
            }
        }
    }

    private func audioLine(_ data: Data) {
        guard !closing, let event = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let type = event["type"] as? String else { return }
        if type == "capture.cloud_resumed" {
            guard let token = event["route_token"] as? String, token == cloudRouteToken,
                  let epoch = event["capture_epoch"] as? String, epoch == activeEpoch,
                  let meeting = activeMeeting, captureState == "listening" else { return }
            cloudRouteToken = nil; routeRequiresConsent = false
            renewSpeechLease(meeting: meeting, epoch: epoch, kind: "live", sources: liveInput.input.sources)
            publishNativeState()
            return
        }
        if type == "capture.route" {
            guard let epoch = event["capture_epoch"] as? String, epoch == activeEpoch,
                  captureState == "listening" || captureState == "starting",
                  let source = event["source"] as? String,
                  let state = event["state"] as? String else { return }
            if state == "running" || state == "standby" {
                routeStates.removeValue(forKey: source)
            } else if state == "waiting" || state == "reconnecting" {
                routeStates[source] = state
                sourceLevels[source] = 0
            }
            if event["cloud"] as? Bool == true, state == "reconnecting" || state == "consent" {
                routeRequiresConsent = true
                cloudRouteToken = event["route_token"] as? String
                liveInput.invalidateRoute()
                revokeSpeech()
            }
            status = routeStates.isEmpty ? "正在收听" : "正在切换音频设备"
            return
        }
        if type == "readiness.devices" {
            if let devices = event["devices"] as? [String: String] { updateReadinessDevices(devices) }
            return
        }
        if type == "readiness.probe" {
            if let token = event["test_id"] as? String, let result = event["result"] as? [String: Any] {
                receiveReadiness(token: token, result: result)
            }
            return
        }
        if type == "speech.probe" { finishSpeechProbe(event); return }
        if type == "speech.local_only_resumed" {
            // B4 & M-R1: Enforce identical strict `pendingCloudResumeContext` + `resume_request_id` correlation
            // for BOTH `cloud_audio_resumed == true` AND `cloud_audio_resumed == false`.
            // Whenever `pendingCloudResumeContext == nil`, `resume_request_id` is empty/mismatched, or
            // `meeting_id` / `capture_epoch` mismatches active state, drop and ignore the receipt!
            guard let mid = event["meeting_id"] as? String,
                  let epoch = event["capture_epoch"] as? String,
                  let helperCloudResumed = event["cloud_audio_resumed"] as? Bool,
                  let ctx = pendingCloudResumeContext,
                  let eventReqID = event["resume_request_id"] as? String,
                  !eventReqID.isEmpty,
                  ctx.requestID == eventReqID,
                  ctx.meetingID == mid,
                  ctx.captureEpoch == epoch,
                  mid == activeMeeting,
                  epoch == activeEpoch else {
                return
            }
            let bufferCleared = (event["buffer_cleared"] as? Bool) ?? true
            if helperCloudResumed {
                cloudResumeWatchdog?.cancel()
                cloudResumeWatchdog = nil
                pendingCloudResumeContext = nil
                localOnlyMeetings.remove(mid)
                if activeInput == "live" {
                    activeLiveProvider = ctx.provider
                }
                renewSpeechLease(meeting: mid, epoch: epoch, kind: "live", sources: ctx.sources)
                let confirmed = Self.makeLocalOnlySwitchState(
                    meetingID: mid,
                    captureEpoch: epoch,
                    state: "normal",
                    label: "常规模式",
                    cloudStopped: false,
                    bufferCleared: bufferCleared,
                    fallbackProvider: nil,
                    reason: nil
                )
                localOnlySwitchState = confirmed
                dispatchLocalOnlyReceiptDOMEvent(confirmed)
                publishNativeState()
                notifyWorkbenchMeetingDirty(mid)
            } else {
                failPendingCloudResume(
                    meetingID: mid,
                    captureEpoch: epoch,
                    expectedEpoch: epoch,
                    fallbackProvider: ctx.fallbackProvider,
                    bufferCleared: bufferCleared,
                    reason: "helper_cloud_resume_rejected",
                    requestID: ctx.requestID
                )
            }
            return
        }
        if type == "speech.local_only_receipt" {
            if let mid = event["meeting_id"] as? String,
               let epoch = event["capture_epoch"] as? String,
               let cloudStopped = event["cloud_stopped"] as? Bool,
               let bufferCleared = event["buffer_cleared"] as? Bool,
               let fallback = event["fallback_provider"] as? String {
                let resolvedMid = mid.isEmpty ? (activeMeeting ?? "") : mid
                if !resolvedMid.isEmpty {
                    handleLocalOnlyReceipt(
                        LocalOnlySwitchReceipt(
                            meetingID: resolvedMid,
                            captureEpoch: epoch,
                            cloudStopped: cloudStopped,
                            bufferCleared: bufferCleared,
                            fallbackProvider: fallback
                        ),
                        fromHelperPipe: true
                    )
                }
            }
            return
        }
        if type == "speaker.armed" || type == "speaker.attached" {
            guard let sid = event["speaker_session_id"] as? String, sid == activeSpeakerSessionID,
                  let mid = event["meeting_id"] as? String, mid == activeMeeting,
                  let epoch = event["capture_epoch"] as? String, epoch == activeEpoch else { return }
            if type == "speaker.attached" {
                guard let names = event["sources"] as? [String] else { return }
                let sources = Set(names.compactMap(AudioSourceKind.init(rawValue:)))
                guard sources.count == names.count, sources.isSubset(of: Set(activeSpeakerSources)) else { return }
                attachedSpeakerSources = sources
                if !activeSpeakerTargets.isEmpty, captureState == "listening",
                   speakerAttachTask == nil, speakerReconnectTask == nil,
                   sources.count < activeSpeakerTargets.count {
                    let targets = activeSpeakerTargets
                    if speakerReconnectCount >= 3 {
                        disconnectSpeaker(sessionID: sid, epoch: epoch, warn: true)
                    } else {
                        speakerReconnectCount += 1
                        speakerReconnectTask = Task { @MainActor [weak self] in
                            defer { self?.speakerReconnectTask = nil }
                            try? await Task.sleep(for: .milliseconds(200))
                            guard let self, !Task.isCancelled, self.activeMeeting == mid,
                                  self.activeEpoch == epoch, self.activeSpeakerSessionID == sid,
                                  self.captureState == "listening" else { return }
                            _ = await self.attachSpeakerTargets(targets, meetingID: mid, epoch: epoch, sessionID: sid)
                        }
                    }
                }
            } else if let pending = pendingSpeakerArm, pending.sessionID == sid {
                pendingSpeakerArm = nil
                guard let raw = event["authorized_start_frames"] as? [String: NSNumber],
                      raw.values.allSatisfy({ $0.int64Value >= 0 && $0.doubleValue == Double($0.uint64Value) }) else {
                    pending.continuation.resume(returning: nil)
                    return
                }
                pending.continuation.resume(returning: raw.mapValues { $0.uint64Value })
            }
            return
        }
        let meeting = event["meeting_id"] as? String ?? ""
        if type == "audio.error", event["code"] as? String == "model_install_failed" {
            // A failed download emits no model_status event. Clear the optimistic
            // downloading state so Settings can offer a retry without restarting.
            modelState = "unknown"
            checkModel()
            showNativeError("实时转写的中文模型安装失败，请检查网络后在设置中重试。")
            return
        }
        if type == "audio.model_status" {
            let state = event["state"] as? String ?? "unknown"
            let names = ["installed": "未在收听", "downloadable": "请先安装中文识别模型", "downloading": "正在下载中文模型…", "unsupported": "此设备不支持本地中文识别"]
            modelItem.title = state == "installed" ? "中文模型：已安装（重新检查）" : "检查中文模型"
            modelState = state
            if activeMeeting == nil { status = names[state] ?? "中文模型状态未知" }
            return // Model diagnostics never belong to a meeting, even after stop.
        }
        // The helper owns live devices only. Its delayed control events must
        // never change a file import's binding or progress.
        guard activeInput != "audio_file" else { return }
        if meeting.isEmpty {
            if type == "audio.error" {
                let message = "音频组件：" + (event["code"] as? String ?? "错误")
                if activeMeeting != nil { captureProblem = message; stopWithStatus(message + " · 正在停止收听…") }
                else { status = message }
            }
            return
        }
        guard meeting == activeMeeting, event["capture_epoch"] as? String == activeEpoch else { return }
        if CaptureEventOutbox.reportsRecordingFailure(type: type, state: event["state"] as? String, code: event["code"] as? String) {
            activeRecordingFailed = true
        }
        // The outbox delivers authoritative events. A delayed pipe message
        // from a previous epoch never changes a newer capture's state.
        if type == "transcript.interim", captureState == "listening",
           let stream = event["stream_id"] as? String, let segment = event["segment_id"] as? String {
            let key = stream + ":" + segment
            if pendingInterims[key] != nil || pendingInterims.count < 24 {
                pendingInterims[key] = (meeting, data)
                pumpInterims()
            }
        } else if type != "audio.level" {
            wakeOutbox()
        }
        switch type {
        case "audio.status" where event["state"] as? String == "running":
            // The core reports running only after every selected source starts.
            if captureState != "stopping" { captureState = "listening"; status = "正在收听" }
        case "audio.level":
            if let source = event["source"] as? String, liveInput.input.sources.map(\.rawValue).contains(source) {
                sourceLevels[source] = (event["rms"] as? NSNumber)?.floatValue ?? 0
                sourceFrames[source] = (event["frames_received"] as? NSNumber)?.uint64Value ?? 0
                publishNativeState()
            }
        case "audio.stopped":
            // A stream stops before the final control status. Keep the binding
            // until the latter so its tail cannot race a new capture.
            status = "正在保存转写…"
        case "audio.status" where event["state"] as? String == "stopping":
            // AudioCore halts every input before reporting stopping. Model
            // finalization and journal delivery may still be in progress.
            captureInputsStopped = true
            if captureStoppedAt == nil { captureStoppedAt = .now }
            healthTask?.cancel(); captureState = "stopping"
        case "audio.status" where event["state"] as? String == "stopped":
            captureInputsStopped = true
            if captureStoppedAt == nil { captureStoppedAt = .now }
            healthTask?.cancel(); captureState = "stopping"
        case "asr.status", "asr.gap", "asr.error":
            if let source = event["source"] as? String {
                var value = transcription[source] ?? [:]
                if type != "asr.gap" {
                    value["state"] = event["state"] as? String ?? event["status"] as? String ?? (type == "asr.error" ? "error" : "unknown")
                    value["code"] = event["code"] as? String
                    value["detail"] = event["detail"] as? String
                }
                if let provider = event["provider"] as? String { value["provider"] = provider }
                transcription[source] = value
                publishNativeState()
            }
        case "audio.gap", "audio.error":
            let code = event["code"] as? String ?? type
            if type == "audio.gap", code == "route_interrupted" { return }
            let messages = ["microphone_denied": "麦克风权限未开启。请打开系统设置，允许真实交互使用麦克风后重试。",
                            "system_audio_denied": "系统音频权限未开启。请在系统设置允许真实交互录制系统音频后重试。",
                            "system_sleep": "系统休眠已暂停本轮收听，唤醒后可点击「继续收听」开启新一轮记录。",
                            "device_changed": "音频设备已切换，收听已停止。请确认系统输入设备后重新开始。",
                            "capture_overflow": "音频采集缓冲积压导致收听中断，请重新开始收听。",
                            "recording_failed": "本机录音写入失败，收听已停止，请检查磁盘空间与目录权限。",
                            "outbox_seal_failed": "录音已停止，但收尾记录写入失败。请检查磁盘空间和会议目录权限；本机文件已保留。",
                            "capture_failed": "音源启动失败。请检查麦克风是否可用、系统输入设备及录音权限后重试。"]
            captureProblemCode = code
            captureProblem = messages[code] ?? "收听意外中断，请检查音源和系统权限后重试。"
            if code == "outbox_seal_failed" {
                if captureInputsStopped, let directory = activeOutbox, let manifest = boundManifest(in: directory) {
                    markRelease(directory, manifest, evidence: "inputs_stopped")
                    wakeOutbox()
                    return
                }
                // The inputs have already stopped. Sending Stop here would
                // reset the helper's bounded seal attempts after a watchdog
                // error; only the user's explicit save retry may do that.
                healthTask?.cancel(); stopWatchdog?.cancel()
                captureFinish = "failed"; captureFinishMeetingId = meeting
                captureState = "error"; status = captureProblem! + " 修复后点击“重试保存”。"
            } else if activeMeeting != nil { stopWithStatus("收听出现问题，正在停止…") }
            else { captureState = "error"; status = captureProblem! }
            publishNativeState()
        default: break
        }
    }

    private var outboxRoot: URL { stateDirectory.appendingPathComponent("capture-outbox", isDirectory: true) }

    private func pumpInterims() {
        guard !postingInterims, captureState == "listening" else { return }
        postingInterims = true
        Task {
            defer { postingInterims = false }
            while captureState == "listening", let key = pendingInterims.keys.first,
                  let (meeting, data) = pendingInterims.removeValue(forKey: key), meeting == activeMeeting {
                // A final may already have reached the backend. Superseded or
                // unavailable interim text never blocks durable delivery.
                _ = try? await postAudio(meeting, data)
            }
        }
    }

    private func resolvedInterruptionProblem(code: String?, finishState: String) -> String? {
        switch code {
        case "system_sleep":
            switch finishState {
            case "complete", "with_gaps":
                return "系统休眠已暂停本轮收听，休眠前可用录音已保存。唤醒后可点击「继续收听」开启新一轮记录。"
            case "no_audio":
                return "系统休眠已暂停本轮收听，本轮尚未录到有效音频。唤醒后可点击「继续收听」开启新一轮记录。"
            case "failed":
                return "系统休眠已暂停本轮收听，录音保存尚未确认，请检查磁盘与会议目录。"
            default:
                return nil
            }
        case "device_changed":
            switch finishState {
            case "complete", "with_gaps":
                return "音频设备已切换，收听已停止，前段可用录音已保存。请确认系统输入设备后重新开始。"
            case "no_audio":
                return "音频设备已切换，收听已停止，本轮尚未录到有效音频。请确认系统输入设备后重新开始。"
            case "failed":
                return "音频设备已切换，收听已停止，录音保存尚未确认，请检查磁盘与会议目录。"
            default:
                return nil
            }
        case "capture_overflow":
            switch finishState {
            case "complete", "with_gaps":
                return "音频采集缓冲积压导致收听中断，前段可用录音已保存，请重新开始收听。"
            case "no_audio":
                return "音频采集缓冲积压导致收听中断，本轮尚未录到有效音频，请重新开始收听。"
            case "failed":
                return "音频采集缓冲积压导致收听中断，录音保存尚未确认，请检查磁盘与会议目录。"
            default:
                return nil
            }
        default:
            return nil
        }
    }

    private func makeLiveClassifyDispatch(
        manifest: CaptureEventOutbox.Manifest,
        sessionID: String?,
        eventData: Data,
        canonicalID: String?,
        revision: Int?,
        acousticRevision: Int?,
        needsClassification: Bool,
        startMS: Int?,
        endMS: Int?
    ) -> PendingLiveClassifyDispatch? {
        guard let coord = speakerLocalCoordinator,
              let sessionID, sessionID == activeSpeakerSessionID,
              manifest.meetingID == activeMeeting, manifest.epoch == activeEpoch,
              needsClassification,
              let revision, let acousticRevision,
              let canonicalID, !canonicalID.isEmpty,
              let sMS = startMS, let eMS = endMS, eMS > sMS,
              let obj = try? JSONSerialization.jsonObject(with: eventData) as? [String: Any],
              let srcRaw = obj["source"] as? String,
              let src = AudioSourceKind(rawValue: srcRaw),
              src == .microphone || src == .system else {
            return nil
        }
        return PendingLiveClassifyDispatch(
            coord: coord, meetingID: manifest.meetingID, epoch: manifest.epoch, sessionID: sessionID,
            source: src, segmentID: canonicalID, startMS: sMS, endMS: eMS,
            revision: revision, acousticRevision: acousticRevision
        )
    }

    private func drainSingleOutboxRecord(
        _ record: URL,
        preloadedData: Data? = nil,
        manifest: CaptureEventOutbox.Manifest
    ) async throws {
        try Task.checkCancellation()
        let data = try preloadedData ?? Data(contentsOf: record)
        let sessionID = activeSpeakerSessionID
        let audioResp = try await postAudio(manifest.meetingID, data)
        let classifyDispatch = makeLiveClassifyDispatch(
            manifest: manifest,
            sessionID: sessionID,
            eventData: data,
            canonicalID: audioResp?["canonical_segment_id"] as? String,
            revision: audioResp?["current_revision"] as? Int,
            acousticRevision: audioResp?["acoustic_revision"] as? Int,
            needsClassification: (audioResp?["needs_acoustic_classification"] as? Bool) == true,
            startMS: audioResp?["audio_start_ms"] as? Int,
            endMS: audioResp?["audio_end_ms"] as? Int
        )
        try Task.checkCancellation()
        try FileManager.default.removeItem(at: record)
        if let classifyDispatch {
            enqueueLiveSegmentClassification(classifyDispatch)
        }
    }

    private func boundManifest(in directory: URL) -> CaptureEventOutbox.Manifest? {
        guard !privateStateRejected,
              let meeting = activeMeeting, !meeting.isEmpty,
              let epoch = activeEpoch, !epoch.isEmpty,
              directory.lastPathComponent == epoch,
              let manifest = try? CaptureEventOutbox.Manifest.read(from: directory),
              manifest.meetingID == meeting, manifest.epoch == epoch else { return nil }
        return manifest
    }

    @discardableResult
    private func markRelease(_ directory: URL, _ manifest: CaptureEventOutbox.Manifest, evidence: String) -> Bool {
        // A durable marker is separate from the seal. It can never certify a
        // recording, nor does a timeout by itself produce one.
        do {
            try Data("\(manifest.epoch) \(evidence)".utf8).write(
                to: directory.appendingPathComponent("released"), options: .atomic)
            return true
        } catch {
            if activeEpoch == manifest.epoch {
                captureFinish = "failed"; captureState = "error"
                status = "收听已停止，无法保存恢复记录。请检查磁盘后重试。"
            }
            return false
        }
    }

    private func releaseEvidence(_ manifest: CaptureEventOutbox.Manifest, in directory: URL) -> String? {
        guard let data = try? Data(contentsOf: directory.appendingPathComponent("released")) else { return nil }
        return ["helper_exited", "inputs_stopped"].first { data == Data("\(manifest.epoch) \($0)".utf8) }
    }

    // A fast relaunch may scan while the previous helper is still sealing.
    // Observe exit only. A fresh scan must still validate the journal and both PIDs.
    private func observeRetiringHelper(_ pid: pid_t, manifest: CaptureEventOutbox.Manifest) {
        let epoch = manifest.epoch
        guard retiringHelpers[epoch] == nil else { return }
        let source = DispatchSource.makeProcessSource(identifier: pid, eventMask: .exit, queue: .main)
        retiringHelpers[epoch] = source
        source.setEventHandler { [weak self] in
            Task { @MainActor in
                guard let self else { return }
                self.retiringHelpers.removeValue(forKey: epoch)?.cancel()
                guard !self.closing, !self.bridgeFailed else { return }
                self.replaySavedCaptures(only: manifest.meetingID, epoch: epoch)
            }
        }
        source.resume()
    }

    private func previousOwnerExited(_ manifest: CaptureEventOutbox.Manifest) -> Bool {
        if let owner = manifest.ownerPID, let child = manifest.helperPID {
            guard owner > 0, child > 0, kill(owner, 0) == -1, errno == ESRCH else { return false }
            if kill(child, 0) == 0 { observeRetiringHelper(child, manifest: manifest) }
            return kill(child, 0) == -1 && errno == ESRCH
        }
        // Legacy captures have no PID. Only adopt one if the current host
        // and its idle helper are the sole instances. Unknown means wait.
        guard let id = Bundle.main.bundleIdentifier, let helper, helper.isRunning,
              NSRunningApplication.runningApplications(withBundleIdentifier: id)
                .allSatisfy({ $0.processIdentifier == getpid() }) else { return false }
        let check = Process(), pipe = Pipe()
        check.executableURL = URL(fileURLWithPath: "/usr/bin/pgrep")
        check.arguments = ["-u", String(getuid()), "-x", "AudioHelper"]
        check.standardOutput = pipe; check.standardError = FileHandle.nullDevice
        do { try check.run() } catch { return false }
        let output = pipe.fileHandleForReading.readDataToEndOfFile()
        check.waitUntilExit()
        return check.terminationStatus == 0 &&
            String(decoding: output, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines) == String(helper.processIdentifier)
    }

    private func fulfillEndRequest(_ manifest: CaptureEventOutbox.Manifest, directory: URL) async throws {
        let intent = directory.appendingPathComponent("end.request")
        guard (try? Data(contentsOf: intent)) == Data(manifest.epoch.utf8) else { return }
        let body = try JSONSerialization.data(withJSONObject: ["action": "end", "capture_epoch": manifest.epoch])
        _ = try await request("/live/v2/meetings/\(manifest.meetingID)/controls", body: body)
        try Task.checkCancellation()
        try? FileManager.default.removeItem(at: intent)
    }

    private func releaseCapture(_ manifest: CaptureEventOutbox.Manifest, evidence: String) async throws -> String {
        let body = try JSONSerialization.data(withJSONObject: ["capture_epoch": manifest.epoch,
            "sources": manifest.sources.map(\.rawValue), "evidence": evidence])
        let data: Data
        do {
            data = try await request("/internal/live/v2/meetings/\(manifest.meetingID)/capture/release",
                                     body: body, speech: true)
        } catch let refusal as HTTPFailure where (400..<500).contains(refusal.status) {
            try Task.checkCancellation()
            if activeEpoch == manifest.epoch { activeCaptureFinishRejected = true }
            throw refusal
        }
        try Task.checkCancellation()
        guard let reply = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let state = reply["state"] as? String,
              ["pending_review", "with_gaps", "complete", "no_audio"].contains(state) else {
            throw DesktopError(message: "录音交接尚未确认。")
        }
        return state
    }

    private func drainOutbox(_ manifest: CaptureEventOutbox.Manifest, directory: URL) async throws -> String? {
        do {
            return try await deliverCapture(manifest, directory: directory)
        } catch let refusal as HTTPFailure where [400, 409, 422].contains(refusal.status) {
            // An invalid old event must not trap an already stopped meeting.
            // Preserve the entire undelivered suffix for local investigation.
            try Task.checkCancellation()
            let evidence = releaseEvidence(manifest, in: directory)
            let seal = try? CaptureEventOutbox.Seal.read(from: directory)
            guard !privateStateRejected, evidence != nil || seal != nil else { throw refusal }
            let result = try await releaseCapture(manifest, evidence: evidence ?? "inputs_stopped")
            try await fulfillEndRequest(manifest, directory: directory)
            return result
        }
    }

    private func deliverCapture(_ manifest: CaptureEventOutbox.Manifest, directory: URL) async throws -> String? {
        guard !privateStateRejected else { throw DesktopError(message: Self.privateStateError) }
        try Task.checkCancellation()
        let pendingRecords = try CaptureEventOutbox.pending(in: directory)
        if pendingRecords.count <= 1 || audioBatchEndpointUnsupported {
            for record in pendingRecords {
                try await drainSingleOutboxRecord(record, manifest: manifest)
            }
        } else {
            // Stream bounded windows (<=64 items & <=512 KB in RAM at a time) so huge
            // outboxes replay cleanly on constrained devices without holding all files in memory.
            let maxEvents = CaptureEventOutbox.defaultMaxBatchEvents
            let maxBytes = CaptureEventOutbox.defaultMaxBatchBytes
            var cursor = 0
            while cursor < pendingRecords.count {
                try Task.checkCancellation()
                if audioBatchEndpointUnsupported {
                    try await drainSingleOutboxRecord(pendingRecords[cursor], manifest: manifest)
                    cursor += 1
                    continue
                }
                var window: [CaptureEventOutbox.QueuedRecord] = []
                window.reserveCapacity(min(maxEvents, pendingRecords.count - cursor))
                var windowBytes = 13
                while cursor < pendingRecords.count && window.count < maxEvents {
                    let recordURL = pendingRecords[cursor]
                    let data = try Data(contentsOf: recordURL)
                    let added = data.count + (window.isEmpty ? 0 : 1)
                    if !window.isEmpty && windowBytes + added > maxBytes {
                        break
                    }
                    window.append(CaptureEventOutbox.QueuedRecord(url: recordURL, meetingID: manifest.meetingID, data: data))
                    windowBytes += added
                    cursor += 1
                }
                let batches = CaptureEventOutbox.planBatches(window, maxEvents: maxEvents, maxBytes: maxBytes)
                for batch in batches {
                    try Task.checkCancellation()
                    if batch.records.count == 1 || audioBatchEndpointUnsupported {
                        for item in batch.records {
                            try await drainSingleOutboxRecord(item.url, preloadedData: item.data, manifest: manifest)
                        }
                        continue
                    }
                    guard let batchBody = CaptureEventOutbox.encodeBatchBody(batch.records.map(\.data)) else {
                        for item in batch.records {
                            try await drainSingleOutboxRecord(item.url, preloadedData: item.data, manifest: manifest)
                        }
                        continue
                    }
                    let sessionID = activeSpeakerSessionID
                    let respData: Data
                    do {
                        respData = try await request("/internal/live/v2/meetings/\(batch.meetingID)/audio-events/batch", body: batchBody)
                    } catch let failure as HTTPFailure where failure.status == 405 {
                        audioBatchEndpointUnsupported = true
                        for item in batch.records {
                            try await drainSingleOutboxRecord(item.url, preloadedData: item.data, manifest: manifest)
                        }
                        continue
                    } catch let failure as HTTPFailure where failure.status == 404 {
                        // Do not latch on 404 until single-record /audio-events succeeds for record 0;
                        // a deleted meeting returns 404 on both endpoints and must not permanently disable batching.
                        if let first = batch.records.first {
                            try await drainSingleOutboxRecord(first.url, preloadedData: first.data, manifest: manifest)
                            audioBatchEndpointUnsupported = true
                            for item in batch.records.dropFirst() {
                                try await drainSingleOutboxRecord(item.url, preloadedData: item.data, manifest: manifest)
                            }
                        }
                        continue
                    } catch let failure as HTTPFailure where failure.status == 400 && !CaptureEventOutbox.hasItemLevelBatchFailure(failure.body) {
                        // Envelope-level 400 with no failed_index (e.g. a corrupt JSON record poisoned the batch array):
                        // fall back to single-record drain for this batch so valid records 0..<k still commit, without latching.
                        for item in batch.records {
                            try await drainSingleOutboxRecord(item.url, preloadedData: item.data, manifest: manifest)
                        }
                        continue
                    }
                    try Task.checkCancellation()
                    guard let outcome = CaptureEventOutbox.parseBatchResponse(
                        respData, expectedMaxCount: batch.records.count, records: batch.records
                    ) else {
                        throw DesktopError(message: "会议服务返回了无效的批量音频响应。")
                    }
                    if outcome.acceptedCount > 0 {
                        notifyWorkbenchMeetingDirty(batch.meetingID)
                    }
                    for idx in 0..<outcome.acceptedCount {
                        let item = batch.records[idx]
                        let meta = outcome.items[idx]
                        let dispatch = makeLiveClassifyDispatch(
                            manifest: manifest,
                            sessionID: sessionID,
                            eventData: item.data,
                            canonicalID: meta.canonicalSegmentID,
                            revision: meta.currentRevision,
                            acousticRevision: meta.acousticRevision,
                            needsClassification: meta.needsAcousticClassification,
                            startMS: meta.audioStartMS,
                            endMS: meta.audioEndMS
                        )
                        try Task.checkCancellation()
                        try FileManager.default.removeItem(at: item.url)
                        if let dispatch {
                            enqueueLiveSegmentClassification(dispatch)
                        }
                    }
                    if outcome.failedIndex != nil || outcome.acceptedCount < batch.records.count {
                        throw HTTPFailure(status: outcome.errorStatus ?? 500)
                    }
                }
            }
        }
        guard FileManager.default.fileExists(atPath: directory.appendingPathComponent("seal.json").path) else {
            guard let evidence = releaseEvidence(manifest, in: directory) else { return nil }
            let result = try await releaseCapture(manifest, evidence: evidence)
            try await fulfillEndRequest(manifest, directory: directory)
            return result
        }
        let seal = try CaptureEventOutbox.Seal.read(from: directory)
        guard try CaptureEventOutbox.pendingCount(in: directory) == 0 else { return nil }
        let finishingSession = (activeMeeting == manifest.meetingID && activeEpoch == manifest.epoch)
            ? activeSpeakerSessionID : nil
        let body = try JSONSerialization.data(withJSONObject: ["capture_epoch": manifest.epoch,
            "saved": seal.saved, "no_audio": seal.saved && !seal.hadAudio])
        let data = try await request("/live/v2/meetings/\(manifest.meetingID)/capture/finish", body: body, speech: true)
        try Task.checkCancellation()
        let value = try JSONSerialization.jsonObject(with: data) as? [String: Any]
        guard var result = value?["state"] as? String, ["complete", "with_gaps", "failed", "no_audio", "pending_review"].contains(result) else {
            throw DesktopError(message: "会议服务未确认收尾结果。")
        }
        if result == "failed" {
            if let released = try? await releaseCapture(manifest, evidence: "sealed") {
                result = released
            }
            try Task.checkCancellation()
        }
        if result != "failed" {
            try await fulfillEndRequest(manifest, directory: directory)
            if result != "pending_review" { try? FileManager.default.removeItem(at: directory) }
        }
        if activeMeeting == manifest.meetingID, activeEpoch == manifest.epoch, activeSpeakerSessionID == finishingSession {
            let gracefulFinish = (result == "complete" || result == "with_gaps")
            let pendingForSession: [PendingLiveClassifyDispatch]
            let activeDrainTask: Task<Void, Never>?
            if gracefulFinish, let sid = finishingSession {
                pendingForSession = pendingLiveClassifyQueue.filter { $0.sessionID == sid }
                pendingLiveClassifyQueue.removeAll { $0.sessionID == sid }
                activeDrainTask = liveClassifyDrainTask
            } else {
                pendingForSession = []
                activeDrainTask = nil
            }
            cancelSpeakerAttachment(preserveLiveClassifications: gracefulFinish)
            activeSpeakerSessionID = nil
            speakerLiveWarning = nil
            if let coord = speakerLocalCoordinator, let sid = finishingSession {
                Task {
                    if gracefulFinish {
                        await activeDrainTask?.value
                        for item in pendingForSession {
                            await item.coord.classifyLiveSegment(
                                meetingID: item.meetingID, epoch: item.epoch, sessionID: item.sessionID,
                                source: item.source, segmentID: item.segmentID, startMS: item.startMS, endMS: item.endMS,
                                revision: item.revision, acousticRevision: item.acousticRevision
                            )
                        }
                        await coord.finishLiveSession(sessionID: sid)
                    } else {
                        await coord.stopLiveSession(sessionID: sid)
                    }
                }
            }
        }
        return result
    }

    private func wakeOutbox() {
        if let cont = outboxWakeContinuation {
            outboxWakeContinuation = nil
            outboxWakeWaitID = nil
            cont.resume()
        } else {
            outboxWakePending = true
        }
    }

    private func waitForOutboxWake(timeout: Duration) async {
        if outboxWakePending {
            outboxWakePending = false
            return
        }
        let waitID = UUID()
        var timeoutTask: Task<Void, Never>?
        defer { timeoutTask?.cancel() }
        await withTaskCancellationHandler {
            await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
                if outboxWakePending {
                    outboxWakePending = false
                    continuation.resume()
                    return
                }
                if let stale = outboxWakeContinuation {
                    outboxWakeContinuation = nil
                    outboxWakeWaitID = nil
                    stale.resume()
                }
                outboxWakeContinuation = continuation
                outboxWakeWaitID = waitID
                timeoutTask = Task { @MainActor [weak self] in
                    try? await Task.sleep(for: timeout)
                    guard let self, !Task.isCancelled, self.outboxWakeWaitID == waitID else { return }
                    let c = self.outboxWakeContinuation
                    self.outboxWakeContinuation = nil
                    self.outboxWakeWaitID = nil
                    c?.resume()
                }
            }
        } onCancel: {
            Task { @MainActor [weak self] in
                guard let self, self.outboxWakeWaitID == waitID else { return }
                let c = self.outboxWakeContinuation
                self.outboxWakeContinuation = nil
                self.outboxWakeWaitID = nil
                c?.resume()
            }
        }
    }

    private func processActiveOutbox(_ manifest: CaptureEventOutbox.Manifest, directory: URL) {
        outboxTask?.cancel()
        outboxWakePending = false
        outboxTask = Task {
            let dirFD = Darwin.open(directory.path, O_EVTONLY)
            var fsWatcher: (any DispatchSourceFileSystemObject)?
            if dirFD >= 0 {
                let source = DispatchSource.makeFileSystemObjectSource(
                    fileDescriptor: dirFD,
                    eventMask: [.write, .extend, .rename],
                    queue: .main
                )
                source.setEventHandler { [weak self] in
                    Task { @MainActor [weak self] in self?.wakeOutbox() }
                }
                source.setCancelHandler {
                    Darwin.close(dirFD)
                }
                source.resume()
                fsWatcher = source
            }
            defer { fsWatcher?.cancel() }
            var delayed = false
            while !Task.isCancelled, !closing, activeEpoch == manifest.epoch {
                do {
                    if let result = try await drainOutbox(manifest, directory: directory) {
                        guard activeEpoch == manifest.epoch else { return }
                        inputWatchdog?.cancel(); stopWatchdog?.cancel(); healthTask?.cancel(); revokeSpeech()
                        if result == "pending_review", let sid = activeSpeakerSessionID {
                            disconnectSpeaker(sessionID: sid, epoch: manifest.epoch)
                        }
                        if let updatedProblem = resolvedInterruptionProblem(code: captureProblemCode, finishState: result) {
                            captureProblem = updatedProblem
                        }
                        captureFinish = result; captureFinishMeetingId = manifest.meetingID
                        if result == "failed" {
                            // An actual rejection is different from a lost reply.
                            activeCaptureFinishRejected = true
                            captureState = "error"
                            status = "部分录音尚未确认保存。本机记录已保留；请检查磁盘和目录后，再点击“重试保存”。"
                            return
                        }
                        pendingInterims.removeAll(); activeOutbox = nil; activeEpoch = nil; activeMeeting = nil
                        captureState = result == "failed" ? "error" : "stopped"
                        switch result {
                        case "pending_review":
                            pendingReviewEpoch = manifest.epoch
                            captureProblem = nil; captureProblemCode = nil
                            status = "收听已停止，部分录音待核验。"
                            if !quitting, !privateStateRejected, helper?.isRunning == true {
                                replaySavedCaptures(only: manifest.meetingID)
                            }
                        case "complete": status = captureProblem.map { "收听已停止 · " + $0 } ?? "录音和转写已保存"
                        case "with_gaps": status = captureProblem.map { "收听已停止 · " + $0 } ?? "已保存可用录音。请查看各音源的录音和转写状态。"
                        case "no_audio": status = captureProblem.map { "收听已停止 · " + $0 } ?? "本轮未录到有效音频"
                        default: status = "收尾保存失败。已保留本机记录，会议仍在进行中。"
                        }
                        return
                    }
                    if delayed, captureState == "listening" { status = "正在收听" }
                    delayed = false
                } catch {
                    if !Task.isCancelled, activeEpoch == manifest.epoch, activeCaptureFinishRejected {
                        captureFinish = "failed"; captureState = "error"
                        status = "本机服务未接受录音交接，请保留应用并重试保存。"
                        return
                    }
                    if !delayed, captureState == "listening" { status = "录音继续，转写等待保存…" }
                    if captureState == "stopping" || captureState == "error" {
                        status = "录音已停止，收尾保存尚未确认。请检查磁盘空间、目录权限和本机服务；正在重试。"
                    }
                    delayed = true
                }
                if delayed {
                    do { try await Task.sleep(for: .seconds(1)) } catch { return }
                } else {
                    await waitForOutboxWake(timeout: .milliseconds(200))
                }
            }
        }
    }

    private func replaySavedCaptures(only meeting: String? = nil, epoch: String? = nil) {
        guard !privateStateRejected else { return }
        // Only a full sweep can replace pending work. A single-meeting
        // retry must preserve one-shot helper exits from other meetings.
        let preceding = replayTask
        if meeting == nil && epoch == nil { preceding?.cancel() }
        replayTask = Task {
            await preceding?.value
            guard !Task.isCancelled, !closing, !privateStateRejected else { return }
            guard let directories = try? FileManager.default.contentsOfDirectory(at: outboxRoot, includingPropertiesForKeys: nil) else { return }
            for directory in directories {
                guard !Task.isCancelled else { return }
                // All enumeration entries share outboxRoot; URL directory/trailing-slash
                // spelling must not give two delivery tasks ownership of one epoch.
                if directory.lastPathComponent == activeOutbox?.lastPathComponent { continue }
                guard let manifest = try? CaptureEventOutbox.Manifest.read(from: directory), validMeetingID(manifest.meetingID),
                      UUID(uuidString: manifest.epoch) != nil, directory.lastPathComponent == manifest.epoch else { continue }
                if let meeting, manifest.meetingID != meeting { continue }
                if let epoch, manifest.epoch != epoch { continue }
                let differentOwner = manifest.ownerPID.map { $0 != getpid() } ?? false
                if (!beginningCapture || differentOwner), (try? CaptureEventOutbox.Seal.read(from: directory)) == nil,
                   releaseEvidence(manifest, in: directory) == nil, previousOwnerExited(manifest) {
                    markRelease(directory, manifest, evidence: "helper_exited")
                }
                do {
                    if var result = try await drainOutbox(manifest, directory: directory) {
                        // Once released, the backend refuses all further events
                        // for this epoch. Review the original even if a rejected
                        // suffix is still in the journal.
                        if result == "pending_review" {
                            let body = try JSONSerialization.data(withJSONObject: ["capture_epoch": manifest.epoch,
                                "saved": false, "no_audio": false])
                            let data = try await request("/live/v2/meetings/\(manifest.meetingID)/capture/finish",
                                                         body: body, speech: true)
                            try Task.checkCancellation()
                            let reply = try JSONSerialization.jsonObject(with: data) as? [String: Any]
                            result = reply?["state"] as? String ?? result
                        }
                        notifyWorkbenchMeetingDirty(manifest.meetingID)
                        guard ["complete", "with_gaps", "no_audio"].contains(result) else { continue }
                        if activeMeeting == nil, !beginningCapture, pendingReviewEpoch == manifest.epoch,
                           captureFinishMeetingId == manifest.meetingID, captureFinish == "pending_review" {
                            pendingReviewEpoch = nil
                            captureFinish = result
                            status = result == "no_audio" ? "本轮未录到有效音频" : "已核验可用录音。"
                        }
                        if FileManager.default.fileExists(atPath: directory.path) {
                            if try CaptureEventOutbox.pendingCount(in: directory) == 0 {
                                try FileManager.default.removeItem(at: directory)
                            } else {
                                // Keep refused records locally, outside UUID replay.
                                let archive = outboxRoot.appendingPathComponent("reviewed-" + manifest.epoch)
                                try FileManager.default.moveItem(at: directory, to: archive)
                            }
                        }
                    }
                } catch { continue }
            }
        }
    }

    private func failBridge(_ cause: String) {
        guard !closing else { return }
        // Helper EOF is expected after a configuration refusal. Do not replace
        // the useful repair instruction with a generic process-exit message.
        let message = privateStateRejected ? Self.privateStateError : cause
        recoveryMessage = message
        diagnosticsCopied = false
        bridgeFailed = true; healthTask?.cancel(); stopWatchdog?.cancel()
        cancelReadiness(reason: "unavailable")
        cancelSpeakerAttachment()
        if let coord = speakerLocalCoordinator, let sid = activeSpeakerSessionID {
            activeSpeakerSessionID = nil
            Task { await coord.stopLiveSession(sessionID: sid) }
        }
        if helper?.isRunning == true {
            // EOF synchronously releases the capture inputs in AudioHelper.
            try? helperInput?.close(); helperInput = nil
            let process = helper
            let ownsLiveCapture = activeInput == "live" && activeOutbox != nil
            // EOF makes the helper stop, flush and seal before exiting by itself.
            // A timer cannot attest that its active recording is safe to kill.
            if !ownsLiveCapture {
                Task { try? await Task.sleep(for: .seconds(6)); if process?.isRunning == true { process?.terminate() } }
            }
        }
        revokeSpeech()
        pendingInterims.removeAll()
        if activeOutbox != nil {
            captureFinish = "failed"; captureFinishMeetingId = activeMeeting
            // The helper may have sealed the outbox before it exited; retain
            // the binding for the delivery task to finish or retry on restart.
        } else { activeMeeting = nil }
        captureState = "error"
        status = message; stopItem.isEnabled = false; startItem.isEnabled = false
        // Only the initial startup task can offer a retry while it owns the
        // backend handshake. A parallel helper failure is reported on return.
        if !pageLoaded, !initialStartupInProgress { showStartupFailure(message) }
    }

    func windowWillClose(_ notification: Notification) {
        cancelReadiness()
        stopTranscriptPlayback()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        window?.makeKeyAndOrderFront(nil)
        sender.activate(ignoringOtherApps: true)
        return true
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        // Invalidate a pending Start even if AppKit must cancel this quit.
        if beginningCapture && activeMeeting == nil { captureGeneration += 1 }
        if let originalSaveTask {
            // A normal quit must not strand an in-progress temporary copy.
            // A visible picker can be canceled with its ordinary Cancel button.
            if window?.attachedSheet == nil { originalSaveTask.cancel() }
            restoreQuitWindow(Self.originalSaveNotice)
            return .terminateCancel
        }
        guard activeMeeting != nil || beginningCapture else { return .terminateNow }
        guard !quitting else { return .terminateLater }
        // A confirmed failure already rules out a durable handoff.
        if activeCaptureHasConfirmedFailure {
            cancelUnconfirmedQuit()
            return .terminateCancel
        }
        quitting = true
        let meeting = activeMeeting
        stopWithStatus("正在保存录音和转写后退出…")
        Task {
            let safe = await finishRequestedQuit(meeting: meeting, deadline: .now.advanced(by: .seconds(10)))
            sender.reply(toApplicationShouldTerminate: safe)
        }
        return .terminateLater
    }

    private struct CaptureQuitSnapshot {
        let manifest: CaptureEventOutbox.Manifest?
        let sealFileExists: Bool
        let decodedSeal: CaptureEventOutbox.Seal?
        let endRequestMatchesEpoch: Bool
        let release: String?
        let confirmedFailure: Bool

        func hasDurableEndHandoff(inputsStopped: Bool) -> Bool {
            guard !confirmedFailure, inputsStopped, manifest != nil, endRequestMatchesEpoch else {
                return false
            }
            return release != nil || decodedSeal != nil
        }

        func replayableRecordings(in directory: URL?) -> CaptureEventOutbox.Seal.LocalRecordingResult? {
            guard let directory, let manifest, let decodedSeal else { return nil }
            return decodedSeal.replayableRecordings(for: manifest, in: directory)
        }
    }

    var testOnQuitSnapshotEvaluated: ((Int) -> Void)?
    private var quitSnapshotEvalCount = 0

    private func readActiveCaptureQuitSnapshot() -> CaptureQuitSnapshot {
        let liveActive = activeInput == "live" && activeMeeting != nil
        let directory = activeOutbox
        let manifest = directory.flatMap { boundManifest(in: $0) }
        var sealFileExists = false
        var decodedSeal: CaptureEventOutbox.Seal?
        var endRequestMatchesEpoch = false
        var release: String?
        if let directory, let manifest {
            // Reverse causal read order: check end.request and release first,
            // then inspect/decode seal.json so any seal written before release
            // becomes visible is guaranteed to be observed in this snapshot.
            endRequestMatchesEpoch =
                (try? Data(contentsOf: directory.appendingPathComponent("end.request"))) == Data(manifest.epoch.utf8)
            release = releaseEvidence(manifest, in: directory)
            let sealURL = directory.appendingPathComponent("seal.json")
            sealFileExists = (try? FileManager.default.attributesOfItem(atPath: sealURL.path)) != nil
            if sealFileExists {
                decodedSeal = try? CaptureEventOutbox.Seal.read(from: directory)
            }
        }
        var confirmedFailure = false
        if liveActive {
            if activeRecordingFailed || activeCaptureFinishRejected {
                confirmedFailure = true
            } else if captureProblemCode == "outbox_seal_failed", captureFinish == "failed" {
                confirmedFailure = true
            } else if sealFileExists && decodedSeal == nil {
                confirmedFailure = true
            } else if let manifest, let decodedSeal, decodedSeal.reportsRecordingFailure(for: manifest) {
                confirmedFailure = true
            }
        }
        if let hook = testOnQuitSnapshotEvaluated {
            quitSnapshotEvalCount += 1
            hook(quitSnapshotEvalCount)
        }
        return CaptureQuitSnapshot(
            manifest: manifest,
            sealFileExists: sealFileExists,
            decodedSeal: decodedSeal,
            endRequestMatchesEpoch: endRequestMatchesEpoch,
            release: release,
            confirmedFailure: confirmedFailure
        )
    }

    private var hasDurableEndHandoff: Bool {
        readActiveCaptureQuitSnapshot().hasDurableEndHandoff(inputsStopped: captureInputsStopped)
    }

    private func finishRequestedQuit(meeting: String?, deadline: ContinuousClock.Instant) async -> Bool {
        while (activeMeeting != nil || beginningCapture) && ContinuousClock.now < deadline {
            if readActiveCaptureQuitSnapshot().confirmedFailure { break }
            try? await Task.sleep(for: .milliseconds(100))
        }
        if beginningCapture || fileTask != nil || (activeMeeting != nil && activeInput == "audio_file") {
            cancelUnconfirmedQuit()
            return false
        }
        if activeInput == "live", activeMeeting != nil {
            let finalSnapshot = readActiveCaptureQuitSnapshot()
            if finalSnapshot.confirmedFailure {
                cancelUnconfirmedQuit()
                return false
            }
            if finalSnapshot.hasDurableEndHandoff(inputsStopped: captureInputsStopped) {
                if finalSnapshot.decodedSeal == nil {
                    // Recheck even if helper is no longer running: it may have
                    // written a failing/corrupt seal.json right before exiting.
                    let recheck = readActiveCaptureQuitSnapshot()
                    if recheck.confirmedFailure || !recheck.hasDurableEndHandoff(inputsStopped: captureInputsStopped) {
                        cancelUnconfirmedQuit()
                        return false
                    }
                }
                return true
            }
            guard let result = finalSnapshot.replayableRecordings(in: activeRecordingDirectory) else {
                cancelUnconfirmedQuit()
                return false
            }
            // Keep delivery unconfirmed. Replay on next launch still has to
            // register the actual sources and any gaps before End is allowed.
            switch result {
            case .allSourcesRecorded:
                status = "本机录音已保留。未确认的收尾记录将在重开后尝试补交。"
            case .availableAudioOnly:
                status = "仅保留本机可用录音，本轮录音不完整。未确认的收尾记录将在重开后尝试补交。"
            case .noAudio:
                status = "本轮没有录到音频。未确认的收尾记录将在重开后尝试补交。"
            }
        }
        if let meeting, activeMeeting == nil, activeInput == "live", captureFinishMeetingId == meeting,
           ["complete", "with_gaps", "no_audio"].contains(captureFinish ?? ""), (try? await meetingState(meeting)) == "active" {
            let data = try? JSONSerialization.data(withJSONObject: ["action": "end"])
            if let data { _ = try? await request("/live/v2/meetings/\(meeting)/controls", body: data) }
        }
        return true
    }

    private func cancelUnconfirmedQuit() {
        quitting = false
        if activeInput == "live", !captureInputsStopped, captureState == "listening" || captureState == "starting" {
            stopWithStatus("正在停止收听…")
        }
        if fileTask != nil || (activeMeeting != nil && activeInput == "audio_file") {
            restoreQuitWindow("未能退出，请查看音频导入进度")
        } else if activeMeeting != nil {
            restoreQuitWindow("未能退出，录音收尾尚未确认，请查看会议状态")
        } else {
            restoreQuitWindow("未能退出，正在取消准备，请稍后再退出")
        }
    }

    private static let originalSaveNotice = "未能退出，请先完成或取消录音另存"

    private func restoreQuitWindow(_ notice: String) {
        // The last window may have been closed while the capture continued.
        // Keep the recording error and its retry action intact, even if the
        // web view is unavailable or displaying another meeting.
        if let window {
            window.subtitle = notice
            if window.isMiniaturized { window.deminiaturize(nil) }
            window.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
        }
        publishNativeState()
    }

    private var activeCaptureHasConfirmedFailure: Bool {
        readActiveCaptureQuitSnapshot().confirmedFailure
    }

    private var replayableActiveRecordings: CaptureEventOutbox.Seal.LocalRecordingResult? {
        readActiveCaptureQuitSnapshot().replayableRecordings(in: activeRecordingDirectory)
    }

    func applicationWillTerminate(_ notification: Notification) {
        cancelReadiness()
        stopTranscriptPlayback()
        closing = true; healthTask?.cancel(); stopWatchdog?.cancel(); inputWatchdog?.cancel()
        completeReady(CancellationError())
        teardownSpeakerLocalCoordinator()
        #if VERA_SPEAKER_QA
        speakerCleanupTask?.cancel(); speakerCleanupTask = nil
        speakerCleanupToken = nil
        #endif
        #if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB
        speakerQAVaultTask?.cancel(); speakerQAVaultTask = nil
        speakerQAVaultToken = nil
        #endif
        #if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB && VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
        speakerQALiveMatch?.cancel(); speakerQALiveMatch=nil
        speakerQALiveCapture?.revoke()
        speakerQALiveToken=nil; speakerQALiveVault=nil
        #endif
        relistenTimer?.invalidate()
        interruptRelisten()
        workbenchConnectionTimeout?.cancel()
        recordingStatusTimer?.invalidate(); replayTask?.cancel()
        for source in retiringHelpers.values { source.cancel() }
        retiringHelpers.removeAll()
        updateTask?.cancel(); updateReadinessTask?.cancel()
        outboxTask?.cancel(); speechLeaseTask?.cancel(); fileLease?.revoke()
        cancelAudioSelectionWork()
        fileTask?.cancel()
        if speakerQA == nil {
            QwenASRClient.shared.terminateProcessSynchronously()
            Task { await QwenASRClient.shared.shutdown() }
        }
        webView?.configuration.userContentController.removeScriptMessageHandler(forName: "workbench")
        for record in exports.values {
            record.download.cancel(nil)
            if let staging = record.temporaryDirectory { try? FileManager.default.removeItem(at: staging) }
        }
        exports.removeAll()
        try? helperInput?.close(); helperInput = nil
        if helper?.isRunning == true { helper?.terminate() }
        if backend?.isRunning == true { backend?.terminate() }
        VeraChildProcessRegistry.terminateDirectManagedChildrenSynchronously(names: ["SpeakerWorker", "ZSJHQwenASR"])
        VeraChildProcessRegistry.cleanupStaleLiveSocketDirectories()
        session.invalidateAndCancel()
        resumeSession.invalidateAndCancel()
        originalSaveSession.invalidateAndCancel()
        ownerToken = ""; agentToken = ""; speechToken = ""
    }
}

@main
struct DesktopHostMain {
    @MainActor static func main() {
        signal(SIGPIPE, SIG_IGN)
        let qaBundle = Bundle.main.bundleIdentifier == SpeakerQAWorkspace.identifier
        let speakerQA: SpeakerQAWorkspace?
        #if VERA_SPEAKER_QA
        let qaArguments = Array(CommandLine.arguments.dropFirst())
        guard qaBundle, qaArguments.isEmpty || qaArguments == ["--speaker-cleanup-only"],
              let workspace = try? SpeakerQAWorkspace.validated(
                root:Bundle.main.object(forInfoDictionaryKey:"VeraQAWorkspace") as? String,
                revision:Bundle.main.object(forInfoDictionaryKey:"ZSJHSourceRevision") as? String,
                cleanupOnly:!qaArguments.isEmpty) else {
            FileHandle.standardError.write(Data("Vera QA workspace rejected.\n".utf8))
            exit(78)
        }
        speakerQA = workspace
        #else
        guard !qaBundle, !CommandLine.arguments.contains("--speaker-cleanup-only") else { exit(78) }
        speakerQA = nil
        if CommandLine.arguments.count == 3, CommandLine.arguments[1] == "--install-update" {
            exit(VeraUpdateInstallPlan.runHelper(planURL: URL(fileURLWithPath: CommandLine.arguments[2])))
        }
        #endif
        let app = NSApplication.shared
        let delegate = DesktopController(speakerQA:speakerQA)
        app.setActivationPolicy(.regular)
        app.delegate = delegate
        withExtendedLifetime(delegate) { app.run() }
    }
}

#if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB && VERA_SPEAKER_MATCH_QA && VERA_SPEAKER_LIVE_MATCH_QA
@MainActor
private extension DesktopController {
    func speakerQALiveMeetingID() -> String? {
        guard let qa=speakerQA,let revision=Bundle.main.object(forInfoDictionaryKey:"ZSJHSourceRevision") as? String else { return nil }
        let path=qa.root.appendingPathComponent("fixture-receipt.json").path
        let fd=open(path,O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        guard fd >= 0 else { return nil }
        defer { close(fd) }
        var st=stat()
        guard fstat(fd,&st) == 0,st.st_mode & S_IFMT == S_IFREG,st.st_uid == geteuid(),
              st.st_nlink == 1,st.st_mode & 0o777 == 0o600,(1...4096).contains(st.st_size),
              let data=try? FileHandle(fileDescriptor:fd,closeOnDealloc:false).read(upToCount:Int(st.st_size)+1),
              data.count == Int(st.st_size),
              let receipt=(try? JSONSerialization.jsonObject(with:data)) as? [String:Any],
              receipt["revision"] as? String == revision,
              let id=(receipt["cases"] as? [String:String])?["match_live"],validMeetingID(id) else { return nil }
        return id
    }

    func qaLiveObject(_ path:String,body:[String:Any]?=nil,owner:Bool=false,attribution:Bool=false,speech:Bool=false) async throws -> [String:Any] {
        let bytes=try body.map { try JSONSerialization.data(withJSONObject:$0) }
        let data:Data
        if attribution {
            guard !owner,!speech,let token=speakerQALiveToken,let bytes,
                  path.hasPrefix("/internal/live/v2/meetings/"),
                  path.hasSuffix("/speaker-attribution/session") || path.hasSuffix("/speaker-attribution/window"),
                  let url=URL(string:"http://127.0.0.1:\(port)\(path)") else { throw SpeakerVaultError.unauthorized }
            var privateRequest=URLRequest(url:url)
            privateRequest.httpMethod="POST"
            privateRequest.setValue("Bearer " + agentToken,forHTTPHeaderField:"Authorization")
            privateRequest.setValue(token,forHTTPHeaderField:"X-Vera-Speaker-Token")
            privateRequest.setValue("application/json",forHTTPHeaderField:"Content-Type")
            privateRequest.httpBody=bytes
            let (response,metadata)=try await session.data(for:privateRequest)
            guard let status=(metadata as? HTTPURLResponse)?.statusCode,status == 200 else { throw SpeakerVaultError.unauthorized }
            data=response
        } else {
            data=try await request(path,body:bytes,owner:owner,speech:speech)
        }
        guard let value=try JSONSerialization.jsonObject(with:data) as? [String:Any] else {
            throw SpeakerVaultError.unavailable
        }
        return value
    }

    func startQALiveCapture(meeting:String) {
        guard canStart,!closing,let qa=speakerQA,meeting == speakerQALiveMeetingID(),
              let vault=speakerQALiveVault,let token=speakerQAVaultToken else { return }
        beginningCapture=true
        captureState="starting"; status="正在打开隔离数字输入…"; publishNativeState()
        let run=UUID()
        speakerQALiveSequence=run
        Task { [weak self] in
            guard let self else { return }
            defer { beginningCapture=false; publishNativeState() }
            var openedEpoch:String?
            do {
                let root="/live/v2/meetings/"+meeting
                let snapshot=try await meetingSnapshot(meeting)
                guard let row=snapshot["meeting"] as? [String:Any],row["data_scope"] as? String == "synthetic",
                      row["state"] as? String == "active",let leaf=row["directory"] as? String,
                      !leaf.isEmpty,!leaf.hasPrefix("."),!leaf.contains("/"),
                      row["output_root"] as? String == qa.output.path else { throw SpeakerVaultError.unauthorized }
                let permission=try? await qaLiveObject(root + "/speaker-live-match/permission",owner:true)
                let attribution=try? await qaLiveObject(root + "/speaker-attribution/view",body:["refs":[]],owner:true)
                let use=permission?["state"] as? String == "live_match" ? permission?["use_version"] as? UInt64 : nil
                let auth=attribution?["authorization_version"] as? UInt64 ?? 0
                guard !closing,!quitting,speakerQALiveSequence == run else { throw CancellationError() }
                let epoch=UUID().uuidString
                let internalRoot="/internal"+root
                try await refreshSpeechConfiguration()
                guard !closing, !quitting, speakerQALiveSequence == run else { throw CancellationError() }
                let ready=try await qaLiveObject(internalRoot + "/recordings",
                    body:["recording_id":epoch,"sources":["microphone"],"settings_revision":speechRevision],speech:true)
                openedEpoch=epoch
                let path=qa.output.appendingPathComponent(leaf,isDirectory:true)
                guard ready["recording_directory"] as? String == path.path, path.deletingLastPathComponent().path == qa.output.path,
                      !closing,!quitting,speakerQALiveSequence == run else { throw SpeakerVaultError.unsafeDirectory }
                let capture=try SpeakerQALiveDigitalCapture(meeting:meeting,epoch:epoch,directory:path,signal:.reference)
                var attributionLease:String?
                if use != nil,auth > 0 {
                    let value=try? await qaLiveObject(internalRoot + "/speaker-attribution/session",body:[
                        "capture_epoch":epoch,"stream_id":capture.stream,"source":"microphone","authorization_version":auth],
                        attribution:true)
                    attributionLease=value?["lease"] as? String
                }
                guard !closing,!quitting,speakerQALiveSequence == run else { throw CancellationError() }
                speakerQALiveCapture=capture; speakerQALiveEvents=[]
                speakerQALiveSawRecording=false; speakerQALiveEventFailure=false
                activeMeeting=meeting; activeEpoch=epoch; activeInput="live"; activeRecordingDirectory=path
                captureFinishMeetingId=meeting; captureFinish=nil; lastMeeting=meeting
                try await capture.start { [weak self, weak capture] event in
                    guard let self, let capture, speakerQALiveCapture === capture else { return }
                    if event.type == "audio.level" { return }
                    if speakerQALiveEvents.count < 128 { speakerQALiveEvents.append(event) }
                    else { speakerQALiveEventFailure=true }
                    if event.type == "audio.recording" && event.state == "saved" { speakerQALiveSawRecording=true }
                    if event.type == "audio.status",event.state == "stopped",captureState != "stopping" {
                        Task { [weak self] in self?.stopQALiveCapture(meeting:meeting) }
                    }
                }
                openedEpoch=nil
                captureState="listening"; status="隔离数字输入正在收听（未启用麦克风或转写）"
                let bridge=try SpeakerVaultLabBridge(port:port,agent:agentToken,token:token)
                speakerQALiveMatch=Task { [weak self,weak capture] in
                    guard let self,let capture else { return }
                    if let attributionLease,let use {
                        do { try await runQALiveMatch(capture,bridge:bridge,vault:vault,auth:auth,use:use,attributionLease:attributionLease) }
                        catch { capture.revoke() /* failure/late input never enables broader processing */ }
                    }
                    // Keep ordinary recording metadata independent of optional
                    // inference, even if permission/model/narrow scope fails.
                    while !Task.isCancelled, speakerQALiveCapture === capture, captureState == "listening" {
                        try? await flushQALiveEvents(capture)
                        do { try await Task.sleep(for:.milliseconds(200)) } catch { return }
                    }
                }
            } catch {
                if let capture=speakerQALiveCapture { capture.revoke(); await capture.stop() }
                speakerQALiveCapture=nil;activeMeeting=nil;activeEpoch=nil
                if let openedEpoch {
                    _=try? await qaLiveObject("/live/v2/meetings/"+meeting+"/capture/finish",
                                             body:["capture_epoch":openedEpoch,"saved":false],speech:true)
                }
                captureState="error";status="未能打开本机隔离数字输入。"
                captureFinishMeetingId=meeting;captureFinish="failed"
            }
        }
    }

    func flushQALiveEvents(_ capture:SpeakerQALiveDigitalCapture) async throws {
        while speakerQALiveDraining { try await Task.sleep(for:.milliseconds(10)) }
        speakerQALiveDraining=true
        defer { speakerQALiveDraining=false }
        let path="/internal/live/v2/meetings/"+capture.meeting+"/audio-events"
        while speakerQALiveCapture === capture, let event=speakerQALiveEvents.first {
            _=try await request(path,body:JSONEncoder().encode(event))
            speakerQALiveEvents.removeFirst()
        }
    }

    func stopQALiveCapture(meeting:String) {
        guard let capture=speakerQALiveCapture,capture.meeting == meeting,captureState != "stopping" else { return }
        capture.revoke()
        speakerQALiveMatch?.cancel();speakerQALiveMatch=nil
        speakerQALiveSequence=UUID()
        captureState="stopping";status="正在停止隔离数字输入并保存原轨…";publishNativeState()
        Task { [weak self] in
            guard let self else { return }
            await capture.stop()
            var saved=speakerQALiveSawRecording && !speakerQALiveEventFailure
            do { try await flushQALiveEvents(capture) }
            catch { saved=false }
            do {
                _=try await qaLiveObject("/live/v2/meetings/"+meeting+"/capture/finish",
                                         body:["capture_epoch":capture.epoch,"saved":saved],speech:true)
            } catch { saved=false }
            guard speakerQALiveCapture === capture else { return }
            speakerQALiveCapture=nil;activeMeeting=nil;activeEpoch=nil;activeRecordingDirectory=nil
            captureFinishMeetingId=meeting;captureFinish=saved ? "complete" : "failed"
            captureState=saved ? "stopped" : "error";status=saved ? "隔离数字原轨已保存。" : "隔离录音未能确认保存。"
            publishNativeState()
        }
    }

    func runQALiveMatch(_ capture:SpeakerQALiveDigitalCapture,bridge:SpeakerVaultLabBridge,vault:SpeakerQAVaultCoordinator,
                        auth:UInt64,use:UInt64,attributionLease:String) async throws {
        let meeting=capture.meeting
        let start=ContinuousClock.now
        while speakerQALiveCapture === capture, (capture.originalFrame ?? 0) == 0,
              !Task.isCancelled,ContinuousClock.now < start + .seconds(1) {
            try await Task.sleep(for:.milliseconds(10))
        }
        guard speakerQALiveCapture === capture, let first=capture.futureFrame() else { throw SpeakerVaultError.unauthorized }
        let loan=try await bridge.claimLive(meeting:meeting,epoch:capture.epoch,stream:capture.stream,first:first,authorization:auth)
        guard loan.useVersion == use,speakerQALiveCapture === capture else { throw SpeakerVaultError.unauthorized }
        let scope=try await vault.liveCaptureScope(meeting:meeting,loan:loan,deadline:start + .seconds(loan.ttlSeconds))
        try capture.arm(scope,proposedFirst:first)
        var nextCheck=ContinuousClock.now
        var cut:SpeakerQALiveDigitalCapture.Cut?
        while !Task.isCancelled,capture.isCapturing(scope),scope.expires > .now {
            if ContinuousClock.now >= nextCheck {
                try await flushQALiveEvents(capture)
                _=try await bridge.currentLive(meeting:meeting,loan:loan)
                nextCheck=ContinuousClock.now + .milliseconds(350)
            }
            cut=try capture.next(scope)
            if cut != nil { break }
            try await Task.sleep(for:.milliseconds(10))
        }
        guard let cut,capture.isCapturing(scope),!Task.isCancelled else { throw SpeakerVaultError.unavailable }
        // The fixture marks a digital clock anchor, not a purported utterance.
        // It is created from this exact recorder's counter and regular stream.
        guard let annotation=capture.anchor(cut,scope:scope),let segment=annotation.segmentID,
              let firstMS=annotation.audioStartMS,let lastMS=annotation.audioEndMS else { throw SpeakerVaultError.unavailable }
        speakerQALiveEvents.append(annotation)
        try await flushQALiveEvents(capture)
        _=try await qaLiveObject("/internal/live/v2/meetings/"+meeting+"/speaker-attribution/window",body:[
            "capture_epoch":capture.epoch,"stream_id":capture.stream,"source":"microphone","authorization_version":auth,
            "lease":attributionLease,"window_number":1,"start_ms":firstMS,"end_ms":lastMS,
            "intervals":[["quality":"speech","anonymous_group":"g1","start_ms":firstMS,"end_ms":lastMS]]
        ],attribution:true)
        _=try await bridge.currentLive(meeting:meeting,loan:loan)
        guard capture.isCapturing(scope),!Task.isCancelled else { throw SpeakerVaultError.unavailable }
        let result=(try? await vault.scoreLive(cut,scope:scope,loan:loan)) ?? nil
        _=try await bridge.currentLive(meeting:meeting,loan:loan)
        guard speakerQALiveCapture === capture,!Task.isCancelled,capture.finish(cut,scope:scope),
              capture.isCapturing(scope) else { throw SpeakerVaultError.unauthorized }
        defer { capture.revoke() }
        let ref=SpeakerVaultLabBridge.LiveReference(segmentID:capture.epoch+":"+capture.stream+":"+segment,revision:1)
        _=try await bridge.completeLive(meeting:meeting,loan:loan,profile:result,reference:result == nil ? nil : ref)
    }
}
#endif
