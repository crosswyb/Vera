import Darwin
import Foundation

public enum AudioSourceKind: String, Codable, CaseIterable, Sendable {
    case system
    case microphone
    case file
}

/// Live input choices deliberately exclude file import and unknown values.
public enum LiveAudioInput: String, CaseIterable, Sendable {
    case system, microphone, both

    public var sources: [AudioSourceKind] {
        switch self {
        case .system: return [.system]
        case .microphone: return [.microphone]
        case .both: return [.system, .microphone]
        }
    }
}

/// Wire format v1. Audio content never appears in this event stream.
public struct AudioEvent: Codable, Sendable {
    public let protocolVersion: Int
    public let meetingID: String
    public let captureEpoch: String
    public let streamID: String
    public let seq: Int
    public let type: String
    public let source: AudioSourceKind
    public let occurredAt: String
    public var segmentID: String?
    public var revision: Int?
    public var supersedesRevision: Int?
    public var audioStartMS: Int?
    public var audioEndMS: Int?
    public var text: String?
    public var state: String?
    public var provider: String?
    public var code: String?
    public var detail: String?
    public var rms: Float?
    public var framesReceived: UInt64?
    public var nonSilentFrames: UInt64?
    public var sampleRate: Double?
    public var authorizationGeneration: Int?
    public var captureStartedAt: Double?
    public var captureEndedAt: Double?

    enum CodingKeys: String, CodingKey {
        case protocolVersion = "protocol_version", meetingID = "meeting_id"
        case captureEpoch = "capture_epoch", streamID = "stream_id"
        case segmentID = "segment_id", supersedesRevision = "supersedes_revision"
        case audioStartMS = "audio_start_ms", audioEndMS = "audio_end_ms"
        case occurredAt = "occurred_at", framesReceived = "frames_received"
        case nonSilentFrames = "non_silent_frames", sampleRate = "sample_rate"
        case authorizationGeneration = "authorization_generation"
        case captureStartedAt = "capture_started_at", captureEndedAt = "capture_ended_at"
        case seq, type, source, revision, text, state, provider, code, detail, rms
    }

    public init(meetingID: String, captureEpoch: String, streamID: String,
                seq: Int, type: String, source: AudioSourceKind, now: Date = Date()) {
        self.protocolVersion = 1
        self.meetingID = meetingID
        self.captureEpoch = captureEpoch
        self.streamID = streamID
        self.seq = seq
        self.type = type
        self.source = source
        self.occurredAt = Self.formatISO8601UTC(now)
    }

    /// Formats a `Date` as UTC `YYYY-MM-DDTHH:MM:SSZ`, byte-for-byte identical to
    /// `ISO8601DateFormatter().string(from:)` without per-event ICU formatter allocation.
    public static func formatISO8601UTC(_ date: Date) -> String {
        let raw = date.timeIntervalSince1970
        guard raw.isFinite else { return ISO8601DateFormatter().string(from: date) }
        // Match Foundation ISO8601DateFormatter (ICU UDate millisecond rounding before second floor).
        let floored = floor((raw * 1000.0).rounded(.toNearestOrEven) / 1000.0)
        // Before the 1582-10-15 Gregorian cutover, Foundation and gmtime_r
        // use different calendars. Keep the original formatter for those dates.
        guard floored >= -12_219_292_800.0 && floored <= 253_402_300_799.0 else {
            return ISO8601DateFormatter().string(from: date)
        }
        var t = time_t(floored)
        var utc = tm()
        guard gmtime_r(&t, &utc) != nil else {
            return ISO8601DateFormatter().string(from: date)
        }
        let year = Int(utc.tm_year) + 1900
        let month = Int(utc.tm_mon) + 1
        let day = Int(utc.tm_mday)
        let hour = Int(utc.tm_hour)
        let minute = Int(utc.tm_min)
        let second = Int(utc.tm_sec)
        guard (0...9999).contains(year) else {
            return ISO8601DateFormatter().string(from: date)
        }
        return String(unsafeUninitializedCapacity: 20) { buf in
            buf[0] = UInt8(48 + (year / 1000) % 10)
            buf[1] = UInt8(48 + (year / 100) % 10)
            buf[2] = UInt8(48 + (year / 10) % 10)
            buf[3] = UInt8(48 + year % 10)
            buf[4] = 45 // '-'
            buf[5] = UInt8(48 + month / 10)
            buf[6] = UInt8(48 + month % 10)
            buf[7] = 45 // '-'
            buf[8] = UInt8(48 + day / 10)
            buf[9] = UInt8(48 + day % 10)
            buf[10] = 84 // 'T'
            buf[11] = UInt8(48 + hour / 10)
            buf[12] = UInt8(48 + hour % 10)
            buf[13] = 58 // ':'
            buf[14] = UInt8(48 + minute / 10)
            buf[15] = UInt8(48 + minute % 10)
            buf[16] = 58 // ':'
            buf[17] = UInt8(48 + second / 10)
            buf[18] = UInt8(48 + second % 10)
            buf[19] = 90 // 'Z'
            return 20
        }
    }
}

public struct SpeakerLiveTrackTarget: Codable, Equatable, Sendable {
    public let source: AudioSourceKind
    public let socketPath: String
    public let workerPID: Int32
    enum CodingKeys: String, CodingKey {
        case source
        case socketPath = "socket_path"
        case workerPID = "worker_pid"
    }
    public init(source: AudioSourceKind, socketPath: String, workerPID: Int32) {
        self.source = source
        self.socketPath = socketPath
        self.workerPID = workerPID
    }
}

public struct AudioConfig: Equatable, Sendable {
    public let meetingID: String
    public let sources: [AudioSourceKind]
    public let locale: String
    public let transcribe: Bool
    public let includedProcessID: Int32?
    public let recordingDirectory: URL?
    public let captureEpoch: String?
    public let speakerLiveTargets: [SpeakerLiveTrackTarget]
    public let speakerPrebufferEnabled: Bool
    public let speakerSessionID: String?
    public let authorizationGeneration: Int?
    public init(meetingID: String, sources: [AudioSourceKind] = [.system], locale: String = "zh-CN",
                transcribe: Bool = true, includedProcessID: Int32? = nil,
                recordingDirectory: URL? = nil, captureEpoch: String? = nil,
                speakerLiveTargets: [SpeakerLiveTrackTarget] = [],
                speakerPrebufferEnabled: Bool = false,
                speakerSessionID: String? = nil,
                authorizationGeneration: Int? = nil) {
        self.meetingID = meetingID
        self.sources = sources
        self.locale = locale
        self.transcribe = transcribe
        self.includedProcessID = includedProcessID
        self.recordingDirectory = recordingDirectory
        self.captureEpoch = captureEpoch
        self.speakerLiveTargets = speakerLiveTargets
        self.speakerPrebufferEnabled = speakerPrebufferEnabled
        self.speakerSessionID = speakerSessionID
        self.authorizationGeneration = authorizationGeneration
    }
}

public enum AudioCoreError: Error, LocalizedError {
    case invalidConfig(String), alreadyRunning, modelUnavailable(String), microphoneDenied, systemAudioDenied
    case unsupportedMachine, conversionFailed, inputOverflow, outputOverflow

    public var errorDescription: String? {
        switch self {
        case .invalidConfig(let reason): return reason
        case .alreadyRunning: return "Stop the current meeting before starting another configuration."
        case .modelUnavailable(let state): return "Local speech model is \(state). Use model_status; model installation is explicit."
        case .microphoneDenied: return "Allow microphone access for ZSJH Audio Helper in System Settings."
        case .systemAudioDenied: return "Allow system audio recording for ZSJH Audio Helper in System Settings."
        case .unsupportedMachine: return "AudioCore requires Apple Silicon and macOS 26 or later."
        case .conversionFailed: return "Could not convert captured audio to the local speech format."
        case .inputOverflow: return "Audio input buffer exhausted; capture stopped instead of silently dropping audio."
        case .outputOverflow: return "Speech result buffer exhausted; capture stopped instead of losing transcript revisions."
        }
    }
}
