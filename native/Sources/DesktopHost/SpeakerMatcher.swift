// Local open-set matcher. Nothing in this file reads a microphone, persists a
// template, learns from predictions, or conforms to Codable. Run off capture.
// The host owns the ledger and serializes decisions with its projection writes.
import Foundation

struct SpeakerMatcher {
    enum Environment { case roomMic, remoteMix, dualTrack, unknown }
    enum Track { case microphone, system }
    enum Quality { case cleanSingleVoice, shortResponse, overlap, bleed, playback, missingEvidence }
    enum Unknown { case unavailable, incompatible, insufficient, ambiguous, rejected }
    enum Decision: Equatable {
        case anonymous(Unknown)
        case retainManual             // no identity needed; never overwrite the owner's lock
        case needsReview              // withdraw a disputed automatic label, don't switch names
        case suggestion(UUID)         // a local opaque profile, never a person-name string
        case automatic(UUID)          // not confirmed; never acceptable for named citations
    }

    /// An opaque generation alone, or an equal dimension, is not compatibility.
    /// The loader must verify actual offline assets against its pinned manifest;
    /// this value describes verified inputs, it does not verify files itself.
    struct Encoder: Equatable {
        let generation: UUID
        let family: String
        let weightsDigest: String
        let preprocessingDigest: String
        let dimension: Int
        let inputRate: Int
    }

    /// Includes the audio-source sample clock (NOT the encoder's resampled clock).
    struct Scope: Equatable {
        let vault: SpeakerVaultScope
        let meeting: String
        let stream: String
        let epoch: String
        let track: Track
        let grantID: UUID
        let grantVersion: UInt64
        let sourceRate: Int
        let allowedFrames: Range<UInt64>
    }

    struct Ticket: Equatable {
        let scope: Scope
        let lineage: UUID             // stable source lineage, not a mutable cluster number
        let evidenceVersion: UInt64   // group membership/revision at the time of extraction
        let libraryVersion: UInt64    // invalidate any pending comparison after a library change
        let encoder: Encoder
        let scene: Environment
    }

    struct Window {
        let ticket: Ticket
        let turn: UUID                // canonical utterance turn, NOT a sliding-window ID
        let frames: Range<UInt64>
        let voicedFrames: UInt64      // exclude silence; never count the whole wall-clock duration
        let quality: Quality
        let embedding: [Float]
    }

    /// A persisted sample is not necessarily approved to match. The host derives
    /// this state from enrollment AND a separate current source-usage grant,
    /// not from a nonempty file, an ASR permission, or a confirmed display name.
    enum Enrollment: Equatable {
        case authorized(grantVersion: UInt64)
        case pending, withdrawn, insufficientEvidence
        var eligible: Bool {
            if case .authorized(let version) = self { return version > 0 }
            return false
        }
    }

    struct Sample: Equatable {
        let ref: SpeakerSampleVersion
        let enrollment: Enrollment
        let encoder: Encoder
        let scene: Environment
        let expires: Date
    }

    struct Correction: Equatable {
        let profile: UUID
        let lineage: UUID
        let frames: Range<UInt64>     // stable source anchors survive renumbering of acoustic groups
    }

    /// Native owner/session-authenticated metadata for *this precise group*.
    /// Never supplied by a web request or a general event. nil means no read
    /// permission. Host must resolve source lineage and apply tombstones first.
    struct Snapshot: Equatable {
        var ticket: Ticket
        var locked = false
        var needsReview = false
        var recognitionAllowed = false
        var leaseEnd: ContinuousClock.Instant
        var grantEnd: Date
        var samples: [Sample]          // COMPLETE list of currently enrolled/authorized samples
        var rejected: [Correction] = []
        var otherAssignments: [Correction] = [] // same source clock, other groups only
        var priorAutomatic: UUID?
    }

    /// Blank in the shipping binary: no calibrated operating point exists. There
    /// is intentionally no runtime initializer for G2/G3 or decoder for this type.
    private struct OperatingPoint {
        let encoder: Encoder
        let scene: Environment
        let maxProfiles: Int
        let singletonCalibrated: Bool
        let suggestionFloor: Double
        let automaticFloor: Double
        let suggestionMargin: Double
        let automaticMargin: Double
        let g2: Bool
        let g3: Bool
    }
    private let point: OperatingPoint?

    init() { point = nil }

    #if VERA_SPEAKER_MATCH_FIXTURE
    // Artificial 3-dimensional vectors and toy thresholds. No claim about any
    // actual model, human, operating point or field accuracy. Not in a release.
    static let syntheticEncoder = Encoder(
        generation: UUID(uuidString: "6D39ADD9-DDC6-4A6B-85CF-C196BDE1CAE9")!,
        family: "fixture-not-a-model", weightsDigest: "fixture-weights-A",
        preprocessingDigest: "fixture-preprocessing-A", dimension: 3, inputRate: 16000
    )
    static func synthetic(g2: Bool = true, g3: Bool = false,
                          singletonCalibrated: Bool = true) -> Self {
        Self(point: OperatingPoint(encoder: syntheticEncoder, scene: .roomMic, maxProfiles: 8,
                                   singletonCalibrated: singletonCalibrated, suggestionFloor: 0.82,
                                   automaticFloor: 0.93, suggestionMargin: 0.12,
                                   automaticMargin: 0.20, g2: g2, g3: g3))
    }
    #endif

    private init(point: OperatingPoint) { self.point = point }

    #if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB && VERA_SPEAKER_MATCH_QA
    /// Checked-in QA thresholds for digital room-mic fixture signals only.
    /// No product calibration is granted by this flag. The coordinator must
    /// obtain a fresh, separate synthetic claim before reading any samples.
    static func qaArchiveEncoder(repeated: Bool) -> Encoder {
        Encoder(generation: repeated ? SpeakerSelectedEmbeddingLab.archiveRepeatedGeneration :
                    SpeakerSelectedEmbeddingLab.archiveFullGeneration,
                family: "qa-community1-offline",
                weightsDigest: "qa-community1-7eab74f3-verified-by-loader",
                preprocessingDigest: repeated ? "verified-aac-repeated-selected-window" : "verified-aac-full-window",
                dimension: 256, inputRate: 16000)
    }

    static func qaArchive(repeated: Bool) -> Self {
        Self(point: OperatingPoint(encoder: qaArchiveEncoder(repeated: repeated), scene: .roomMic,
                                  maxProfiles: 8, singletonCalibrated: true, suggestionFloor: 0.95,
                                  automaticFloor: 1.0, suggestionMargin: 0.10, automaticMargin: 0.20,
                                  g2: true, g3: false))
    }

    #if VERA_SPEAKER_LIVE_MATCH_QA
    /// Checked-in QA threshold for comparing an archived 64 kbps AAC reference
    /// template against live uncompressed 16 kHz synthetic PCM. Never auto-applies.
    static func qaLive() -> Self {
        Self(point: OperatingPoint(encoder: qaArchiveEncoder(repeated: true), scene: .roomMic,
                                  maxProfiles: 8, singletonCalibrated: true, suggestionFloor: 0.82,
                                  automaticFloor: 1.0, suggestionMargin: 0.10, automaticMargin: 0.20,
                                  g2: true, g3: false))
    }
    #endif
    #endif

    /// Synchronously invoke at the final native projection boundary. Do not queue
    /// a returned decision for later publication: rerun/revalidate if delayed.
    /// Fetch authorization both before vault access and after any reads/computation.
    /// read() must itself use the native vault's fresh authorization checks.
    func decide(_ ticket: Ticket, windows: [Window], current: () -> Snapshot?,
                read: (SpeakerSampleVersion) -> [Float]?) -> Decision {
        guard let state = current(), state.ticket == ticket else { return .anonymous(.unavailable) }
        // Manual labels have an independent read grant; nil current() never reaches here.
        if state.locked { return .retainManual }
        guard let point, point.g2, state.recognitionAllowed, isLive(state) else {
            return .anonymous(.unavailable)
        }
        if state.needsReview { return .needsReview }

        let decision = compare(ticket, windows: windows, state: state, point: point,
                               stillCurrent: { current() == state && isLive(state) }, read: read)
        guard let fresh = current(), fresh.ticket == ticket else { return .anonymous(.unavailable) }
        if fresh.locked { return .retainManual }
        guard fresh == state, isLive(fresh), fresh.samples.allSatisfy({ $0.expires > Date() }) else {
            return .anonymous(.unavailable)
        }

        if state.priorAutomatic != nil {
            switch decision {
            case .automatic(let id) where id == state.priorAutomatic: return decision
            case .suggestion(let id) where id == state.priorAutomatic: return decision
            case .anonymous(.unavailable), .anonymous(.incompatible): return decision
            default: return .needsReview
            }
        }
        return decision
    }

    private func isLive(_ state: Snapshot) -> Bool {
        state.leaseEnd > .now && state.grantEnd > Date()
    }

    private func normalized(_ vector: [Float], dimension: Int) -> [Double]? {
        guard vector.count == dimension, vector.allSatisfy({ $0.isFinite }) else { return nil }
        let values = vector.map(Double.init)
        let norm = sqrt(values.reduce(0) { $0 + $1 * $1 })
        guard norm.isFinite && norm > 0 else { return nil }
        return values.map { $0 / norm }
    }

    private func median(_ values: [Double]) -> Double {
        // Callers guarantee at least one element. Equal per-source/per-turn weight.
        let sorted = values.sorted()
        let middle = sorted.count / 2
        return sorted.count.isMultiple(of: 2) ? (sorted[middle - 1] + sorted[middle]) / 2 : sorted[middle]
    }

    private struct Ranked {
        let profile: UUID
        let score: Double
    }

    private func compare(_ ticket: Ticket, windows: [Window], state: Snapshot, point: OperatingPoint,
                         stillCurrent: () -> Bool, read: (SpeakerSampleVersion) -> [Float]?) -> Decision {
        let scope = ticket.scope
        guard ticket.encoder == point.encoder, ticket.scene == point.scene,
              ticket.scene != .unknown, !scope.meeting.isEmpty, !scope.stream.isEmpty, !scope.epoch.isEmpty,
              scope.grantVersion > 0, ticket.evidenceVersion > 0, ticket.libraryVersion > 0,
              (8000...192000).contains(scope.sourceRate), !scope.allowedFrames.isEmpty else {
            return .anonymous(.incompatible)
        }
        // Bounded exact retrieval. Never drop a runner-up to get under a budget.
        guard !windows.isEmpty, windows.count <= 16 else { return .anonymous(.insufficient) }
        let ordered = windows.sorted { $0.frames.lowerBound < $1.frames.lowerBound }
        var previousEnd = scope.allowedFrames.lowerBound
        var turns = Set<UUID>()
        var totalVoice: UInt64 = 0
        var queries: [[Double]] = []
        let rate = UInt64(scope.sourceRate)
        for window in ordered {
            guard window.ticket == ticket, !window.frames.isEmpty,
                  window.frames.lowerBound >= scope.allowedFrames.lowerBound,
                  window.frames.upperBound <= scope.allowedFrames.upperBound else { return .anonymous(.unavailable) }
            // Conservative: overlapping windows and repeated turns cannot manufacture independent votes.
            guard window.quality == .cleanSingleVoice, window.frames.lowerBound >= previousEnd,
                  turns.insert(window.turn).inserted,
                  window.voicedFrames <= window.frames.upperBound - window.frames.lowerBound,
                  window.voicedFrames >= 2 * rate, window.voicedFrames <= 60 * rate,
                  let query = normalized(window.embedding, dimension: point.encoder.dimension) else {
                return .anonymous(.insufficient)
            }
            previousEnd = window.frames.upperBound
            totalVoice += window.voicedFrames
            queries.append(query)
        }
        guard !state.samples.isEmpty else { return .anonymous(.insufficient) }
        guard state.samples.count <= point.maxProfiles * 15 else { return .anonymous(.incompatible) }
        let enrolled = Dictionary(grouping: state.samples, by: { $0.ref.profile })
        guard enrolled.count <= point.maxProfiles, enrolled.count > 1 || point.singletonCalibrated else {
            return .anonymous(.incompatible)
        }
        var scores = Array(repeating: [Ranked](), count: queries.count)
        let instant = Date()
        var earliestExpiry = state.grantEnd
        for (profile, entries) in enrolled {
            // Only authenticated, current versions may appear in the snapshot. A
            // partial/invalid cohort could conceal the true runner-up; abstain.
            guard entries.count <= 15, entries.allSatisfy({
                $0.ref.scope == scope.vault && $0.enrollment.eligible && $0.expires > instant && $0.ref.version > 0
            }) else { return .anonymous(.unavailable) }
            let representatives = entries.filter { $0.scene == ticket.scene }
            guard (1...5).contains(representatives.count),
                  Set(representatives.map { $0.ref.source }).count == representatives.count,
                  representatives.allSatisfy({ $0.encoder == ticket.encoder &&
                                                $0.ref.modelGeneration == ticket.encoder.generation }) else {
                return .anonymous(.incompatible)
            }
            var perWindow = Array(repeating: [Double](), count: queries.count)
            for sample in representatives {
                earliestExpiry = min(earliestExpiry, sample.expires)
                guard stillCurrent(), sample.expires > Date(), let raw = read(sample.ref),
                      let reference = normalized(raw, dimension: point.encoder.dimension) else {
                    return .anonymous(.unavailable)
                }
                for (i, query) in queries.enumerated() {
                    let cosine = zip(reference, query).reduce(0.0) { $0 + $1.0 * $1.1 }
                    perWindow[i].append(cosine)
                }
            }
            for i in queries.indices { scores[i].append(Ranked(profile: profile, score: median(perWindow[i]))) }
        }
        // Elect per independent turn first. A strong majority cannot make a mixed
        // speaker group safe; a different winner, tie or weak turn vetoes naming.
        var winner: UUID?
        var automatic = point.g3 && turns.count >= 2 && totalVoice >= 8 * rate
        for row in scores {
            let ranked = row.sorted { $0.score > $1.score }
            let first = ranked[0]
            if let winner, first.profile != winner { return .needsReview }
            winner = first.profile
            guard first.score >= point.suggestionFloor else { return .anonymous(.insufficient) }
            // A separately stranger-calibrated singleton still needs the absolute floor.
            if ranked.count > 1 {
                let margin = first.score - ranked[1].score
                guard margin >= point.suggestionMargin else { return .anonymous(.ambiguous) }
                automatic = automatic && margin >= point.automaticMargin
            }
            automatic = automatic && first.score >= point.automaticFloor
        }
        guard let winner, earliestExpiry > Date() else { return .anonymous(.unavailable) }
        func overlapsEvidence(_ span: Range<UInt64>) -> Bool { ordered.contains { $0.frames.overlaps(span) } }
        guard !state.rejected.contains(where: {
            $0.profile == winner && ($0.lineage == ticket.lineage || overlapsEvidence($0.frames))
        }) else { return .anonymous(.rejected) }
        if state.otherAssignments.contains(where: {
            $0.profile == winner && $0.lineage != ticket.lineage && overlapsEvidence($0.frames)
        }) { return .needsReview }
        return automatic ? .automatic(winner) : .suggestion(winner)
    }

    /// Production local suggestion-only voiceprint scoring (Community-1 WeSpeaker ResNet34, 256-dim).
    /// Calibrated to remain suggestion-only (never auto-confirms; G3 automatic labeling stays off).
    struct LocalSuggestionMatch: Equatable {
        let profileID: String
        let score: Double
        let margin: Double
        let confidenceBand: String // "high" | "medium"
    }

    static let localSuggestionFloor: Double = 0.62
    static let localSuggestionMargin: Double = 0.08

    static func matchLocalEmbedding(
        queries: [[Float]],
        templatesByProfile: [String: [[Float]]],
        rejectedProfileIDs: Set<String> = []
    ) -> LocalSuggestionMatch? {
        guard !queries.isEmpty, !templatesByProfile.isEmpty else { return nil }
        let normQueries = queries.compactMap { vec -> [Double]? in
            guard vec.count == 256, vec.allSatisfy(\.isFinite) else { return nil }
            let vals = vec.map(Double.init)
            let norm = sqrt(vals.reduce(0.0) { $0 + $1 * $1 })
            guard norm.isFinite && norm > 1e-8 else { return nil }
            return vals.map { $0 / norm }
        }
        guard !normQueries.isEmpty else { return nil }

        // Average normalized query vectors for multi-turn stability, then re-normalize.
        var avg = [Double](repeating: 0.0, count: 256)
        for q in normQueries {
            for i in 0..<256 { avg[i] += q[i] }
        }
        let avgNorm = sqrt(avg.reduce(0.0) { $0 + $1 * $1 })
        guard avgNorm.isFinite && avgNorm > 1e-8 else { return nil }
        let query = avg.map { $0 / avgNorm }

        var ranked: [(profileID: String, score: Double)] = []
        for (pid, vectors) in templatesByProfile {
            var scores: [Double] = []
            for raw in vectors {
                guard raw.count == 256, raw.allSatisfy(\.isFinite) else { continue }
                let vals = raw.map(Double.init)
                let norm = sqrt(vals.reduce(0.0) { $0 + $1 * $1 })
                guard norm.isFinite && norm > 1e-8 else { continue }
                let dot = zip(query, vals).reduce(0.0) { $0 + $1.0 * ($1.1 / norm) }
                if dot.isFinite { scores.append(dot) }
            }
            guard !scores.isEmpty else { continue }
            let sorted = scores.sorted()
            let mid = sorted.count / 2
            let med = sorted.count.isMultiple(of: 2) ? (sorted[mid - 1] + sorted[mid]) / 2.0 : sorted[mid]
            ranked.append((pid, med))
        }
        guard !ranked.isEmpty else { return nil }
        ranked.sort { $0.score > $1.score }
        let best = ranked[0]
        guard best.score >= localSuggestionFloor else { return nil }
        let margin: Double
        if ranked.count > 1 {
            margin = best.score - ranked[1].score
            guard margin >= localSuggestionMargin else { return nil }
        } else {
            margin = best.score - localSuggestionFloor
        }
        guard !rejectedProfileIDs.contains(best.profileID) else { return nil }
        let band = (best.score >= 0.74 && margin >= 0.14) ? "high" : "medium"
        return LocalSuggestionMatch(profileID: best.profileID, score: best.score, margin: margin, confidenceBand: band)
    }
}
