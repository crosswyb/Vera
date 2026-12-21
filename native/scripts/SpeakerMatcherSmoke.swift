// All samples are literal coordinates in a made-up 3D space. No audio/device,
// enrolled person, actual weights, keychain, database or network calls.
import Foundation

private typealias M = SpeakerMatcher
private struct Fixture {
    let vault = SpeakerVaultScope(project: UUID(), owner: UUID(), domain: UUID())
    let grant = UUID(), group = UUID(), profile = UUID(), rival = UUID()
    let encoder: M.Encoder
    init() {
        #if VERA_SPEAKER_MATCH_FIXTURE
        encoder = M.syntheticEncoder
        #else
        encoder = .init(generation: UUID(), family: "none", weightsDigest: "none",
                        preprocessingDigest: "none", dimension: 3, inputRate: 16000)
        #endif
    }
    func ticket(scene: M.Environment = .roomMic, model: M.Encoder? = nil,
                epoch: String = "r1", revision: UInt64 = 1, library: UInt64 = 1,
                lineage: UUID? = nil, grantVersion: UInt64 = 1, vaultScope: SpeakerVaultScope? = nil) -> M.Ticket {
        .init(scope: .init(vault: vaultScope ?? vault, meeting: "synthetic", stream: "single-mic", epoch: epoch,
                           track: .microphone, grantID: grant, grantVersion: grantVersion, sourceRate: 16000,
                           allowedFrames: 0..<320_000),
              lineage: lineage ?? group, evidenceVersion: revision, libraryVersion: library,
              encoder: model ?? encoder, scene: scene)
    }
    func window(_ ticket: M.Ticket, _ values: [Float] = [1, 0, 0], start: UInt64 = 0,
                turn: UUID = UUID(), voiced: UInt64 = 64_000, span: UInt64 = 64_000,
                quality: M.Quality = .cleanSingleVoice) -> M.Window {
        .init(ticket: ticket, turn: turn, frames: start..<start + span, voicedFrames: voiced, quality: quality, embedding: values)
    }
    func sample(_ id: UUID, source: UUID = UUID(), version: UInt64 = 1, until: TimeInterval = 600,
                model: M.Encoder? = nil, scope: SpeakerVaultScope? = nil, scene: M.Environment = .roomMic,
                enrollment: M.Enrollment = .authorized(grantVersion: 1)) -> M.Sample {
        .init(ref: .init(scope: scope ?? vault, profile: id, source: source,
                         modelGeneration: (model ?? encoder).generation, version: version),
              enrollment: enrollment, encoder: model ?? encoder, scene: scene, expires: Date(timeIntervalSinceNow: until))
    }
    func state(_ ticket: M.Ticket, _ samples: [M.Sample]) -> M.Snapshot {
        .init(ticket: ticket, recognitionAllowed: true, leaseEnd: .now.advanced(by: .seconds(60)),
              grantEnd: Date(timeIntervalSinceNow: 600), samples: samples)
    }
}

@main
private struct SpeakerMatcherSmoke {
    static func main() { checkDecisions() }

    nonisolated private static func checkDecisions() {
        let f = Fixture()
        let ticket = f.ticket()
        let one = f.sample(f.profile), two = f.sample(f.rival)
        let first = f.window(ticket)
        let second = f.window(ticket, start: 80_000)
        let normal = f.state(ticket, [one, two])
        var checked = 0
        func expect(_ got: M.Decision, _ wanted: M.Decision, _ label: String) {
            guard got == wanted else { fatalError("Failed synthetic decision: " + label) }
            checked += 1
        }
        var reads = 0
        func neverRead(_: SpeakerSampleVersion) -> [Float]? { reads += 1; return nil }
        let disabled = M()
        expect(disabled.decide(ticket, windows: [first, second], current: { normal }, read: neverRead),
               .anonymous(.unavailable), "shipping always off")
        precondition(reads == 0)
        #if VERA_SPEAKER_MATCH_FIXTURE
        let matcher = M.synthetic(g3: true), suggestOnly = M.synthetic()
        func standard(_ ref: SpeakerSampleVersion) -> [Float]? {
            if ref.profile == f.profile { return [3, 0, 0] }
            if ref.profile == f.rival { return [0, 7, 0] }
            return nil
        }
        func run(_ state: M.Snapshot, _ windows: [M.Window], _ engine: M = matcher,
                 read: (SpeakerSampleVersion) -> [Float]? = standard) -> M.Decision {
            engine.decide(state.ticket, windows: windows, current: { state }, read: read)
        }
        expect(run(normal, []), .anonymous(.insufficient), "first phrase not ready")
        expect(run(f.state(ticket, []), [first]), .anonymous(.insufficient), "empty library")
        expect(run(normal, [first]), .suggestion(f.profile), "strong first turn not automatic")
        expect(run(normal, [second, first]), .automatic(f.profile), "two disjoint turns; source order")
        expect(run(normal, [first, second], suggestOnly), .suggestion(f.profile), "G2 does not open G3")
        expect(run(normal, [first], M.synthetic(g2: false, g3: true), read: neverRead),
               .anonymous(.unavailable), "G3 cannot skip G2")
        let singleton = f.state(ticket, [one])
        expect(run(singleton, [first], M.synthetic(singletonCalibrated: false), read: neverRead),
               .anonymous(.incompatible), "singleton needs open-set calibration")
        expect(run(singleton, [f.window(ticket, [0, 0, 1])]), .anonymous(.insufficient), "one profile but absent")
        expect(run(singleton, [f.window(ticket, [0.86, 0.51, 0]), f.window(ticket, [0.86, 0.51, 0], start: 80_000)]),
               .suggestion(f.profile), "absolute automatic threshold even when alone")
        expect(run(normal, [f.window(ticket, [0.8, 0.6, 0])]), .anonymous(.insufficient), "below absolute floor")
        expect(run(normal, [first], read: { _ in [1, 0, 0] }), .anonymous(.ambiguous), "different people; equal vectors")
        expect(run(normal, [first], read: { $0.profile == f.profile ? [1,0,0] : [0.95,0.31,0] }),
               .anonymous(.ambiguous), "plausible absent nearest rival")
        expect(run(normal, [first, second], read: { $0.profile == f.profile ? [1,0,0] : [0.85,0.53,0] }),
               .suggestion(f.profile), "suggestion margin lower than automatic margin")
        expect(run(normal, [first, f.window(ticket, [0, 1, 0], start: 85_000)]),
               .needsReview, "two distinct voice turns merged by grouper")
        let badConditions: [M.Quality] = [.overlap, .bleed, .shortResponse, .playback, .missingEvidence]
        for quality in badConditions {
            expect(run(normal, [f.window(ticket, quality: quality)], read: neverRead),
                   .anonymous(.insufficient), "quality rejects without reads; not an erase command")
        }
        expect(run(normal, [f.window(ticket, voiced: 8_000)], read: neverRead), .anonymous(.insufficient), "mostly silence")
        expect(run(normal, [f.window(ticket, voiced: 32_000), f.window(ticket, start: 80_000, voiced: 32_000)]),
               .suggestion(f.profile), "eight wall seconds but four voiced seconds")
        expect(run(normal, [first, first], read: neverRead), .anonymous(.insufficient), "same source repeated")
        expect(run(normal, [first, f.window(ticket, start: 62_000)], read: neverRead),
               .anonymous(.insufficient), "sliding windows overlap")
        expect(run(normal, [first, f.window(ticket, start: 80_000, turn: first.turn)], read: neverRead),
               .anonymous(.insufficient), "two disjoint chunks of one turn")
        expect(run(normal, [f.window(ticket, start: 300_000)], read: neverRead), .anonymous(.unavailable), "past grant frames")
        for old in [f.ticket(epoch: "r0"), f.ticket(revision: 2), f.ticket(library: 2), f.ticket(grantVersion: 2)] {
            expect(run(normal, [f.window(old)], read: neverRead), .anonymous(.unavailable), "old worker ticket")
        }
        let cross = SpeakerVaultScope(project: UUID(), owner: f.vault.owner, domain: f.vault.domain)
        let foreign = f.state(ticket, [f.sample(f.rival, scope: cross)])
        expect(run(foreign, [first], read: neverRead), .anonymous(.unavailable), "wrong tenant")
        expect(run(f.state(ticket, [f.sample(f.profile, until: -1)]), [first], read: neverRead),
               .anonymous(.unavailable), "expired sample")
        for status in [M.Enrollment.pending, .withdrawn, .insufficientEvidence, .authorized(grantVersion: 0)] {
            expect(run(f.state(ticket, [f.sample(f.profile, enrollment: status)]), [first], read: neverRead),
                   .anonymous(.unavailable), "persisted but ineligible samples are not enrollments")
        }
        let staleSameShape = M.Encoder(generation: f.encoder.generation, family: f.encoder.family,
                                       weightsDigest: f.encoder.weightsDigest, preprocessingDigest: "different",
                                       dimension: 3, inputRate: 16000)
        expect(run(f.state(ticket, [f.sample(f.profile, model: staleSameShape)]), [first], read: neverRead),
               .anonymous(.incompatible), "same dimension and generation are not equivalent preprocessing")
        let wrongModel = f.ticket(model: staleSameShape)
        expect(run(f.state(wrongModel, [one]), [f.window(wrongModel)], read: neverRead),
               .anonymous(.incompatible), "thresholds bound to exact manifest")
        for scene in [M.Environment.remoteMix, .dualTrack, .unknown] {
            let other = f.ticket(scene: scene)
            expect(run(f.state(other, [one]), [f.window(other)], read: neverRead),
                   .anonymous(.incompatible), "uncalibrated scene")
        }
        expect(run(f.state(ticket, [f.sample(f.profile, scene: .remoteMix)]), [first], read: neverRead),
               .anonymous(.incompatible), "no enrollment from a comparable scene")
        let cohort = (0..<9).map { _ in f.sample(UUID()) }
        expect(run(f.state(ticket, cohort), [first], read: neverRead), .anonymous(.incompatible), "gallery exceeds calibrated size")
        expect(run(f.state(ticket, [one, one]), [first], read: neverRead), .anonymous(.incompatible), "duplicated source version")
        var many = (0..<5).map { _ in f.sample(f.rival) }
        many.append(one)
        expect(run(f.state(ticket, many), [first]), .suggestion(f.profile), "five rival templates get one vote")
        expect(run(normal, [f.window(ticket, [.nan, 0, 0])], read: neverRead), .anonymous(.insufficient), "invalid query")
        expect(run(normal, [first], read: { _ in [0, 0, 0] }), .anonymous(.unavailable), "corrupt gallery not dropped")
        expect(run(normal, [first], read: { _ in nil }), .anonymous(.unavailable), "unreadable competitor not dropped")

        var rejected = normal
        rejected.rejected = [.init(profile: f.profile, lineage: f.group, frames: 1000..<32_000)]
        expect(run(rejected, [second]), .anonymous(.rejected), "same lineage not suggested again")
        let renumbered = f.ticket(lineage: UUID())
        rejected.ticket = renumbered
        expect(run(rejected, [f.window(renumbered)]), .anonymous(.rejected), "renumbered overlap anchored to source")
        var disputed = normal
        disputed.priorAutomatic = f.profile
        expect(run(disputed, [f.window(ticket, [0,1,0])]), .needsReview, "never switch prior automatic A directly to B")
        disputed.needsReview = true
        expect(run(disputed, [first], read: neverRead), .needsReview, "unresolved correction stops rematching")
        var occupied = normal
        occupied.otherAssignments = [.init(profile: f.profile, lineage: UUID(), frames: 32_000..<48_000)]
        expect(run(occupied, [first]), .needsReview, "overlapping groups cannot claim one person")
        expect(run(occupied, [second]), .suggestion(f.profile), "disjoint groups may be the same person")
        var locked = normal
        locked.recognitionAllowed = false
        locked.locked = true
        expect(run(locked, [first], read: neverRead), .retainManual, "explicit owner annotation independent of acoustic grant")
        expect(matcher.decide(ticket, windows: [first], current: { nil }, read: neverRead),
               .anonymous(.unavailable), "no owner visibility, not even manual")
        var revoked = normal
        revoked.recognitionAllowed = false
        expect(run(revoked, [first], read: neverRead), .anonymous(.unavailable), "revoked before read")
        for wallClock in [false, true] {
            var expired = normal
            if wallClock { expired.grantEnd = Date(timeIntervalSinceNow: -1) }
            else { expired.leaseEnd = .now.advanced(by: .seconds(-1)) }
            expect(run(expired, [first], read: neverRead), .anonymous(.unavailable), "wall or monotonic expiry")
        }
        var live: M.Snapshot? = normal
        let afterRevocation = matcher.decide(ticket, windows: [first], current: { live }, read: { ref in
            live = nil
            return standard(ref)
        })
        expect(afterRevocation, .anonymous(.unavailable), "revoked during lookup")
        live = singleton
        expect(matcher.decide(ticket, windows: [first], current: { live }, read: { ref in
            live = locked
            return standard(ref)
        }), .retainManual, "late task respects concurrent manual confirmation")
        live = singleton
        expect(matcher.decide(ticket, windows: [first], current: { live }, read: { ref in
            live?.ticket = f.ticket(library: 2)
            return standard(ref)
        }), .anonymous(.unavailable), "new library generation during last read")
        let restarted = M.synthetic(g3: true)
        expect(run(singleton, [first, second], restarted), .automatic(f.profile), "fresh host with same approved snapshot")
        expect(run(foreign, [first], restarted, read: neverRead), .anonymous(.unavailable), "fresh host cannot reuse old verdict")
        precondition(reads == 0, "an early rejection unexpectedly opened a sample")
        #endif
        print("speaker matcher: \(checked) checks passed")
    }
}
