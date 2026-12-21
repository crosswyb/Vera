import AVFoundation
import CryptoKit
import Foundation

private enum SmokeError: Error { case failed(String), expectedRefusal }

private func check(_ condition: @autoclosure () throws -> Bool, _ label: String) throws {
    if try !condition() { throw SmokeError.failed(label) }
}
private func rejects(_ label: String, _ work: () throws -> Void) throws {
    do { try work() } catch { return }
    throw SmokeError.failed(label)
}

private final class MemoryOnlyKeys: SpeakerMasterKeyProvider {
    var values: [UUID: SymmetricKey] = [:]
    var locked = false
    var created = 0
    func create(domain: UUID) throws -> SymmetricKey {
        guard !locked, values[domain] == nil else { throw SpeakerVaultError.conflict }
        created += 1
        let key = SymmetricKey(size: .bits256)
        values[domain] = key
        return key
    }
    func read(domain: UUID) throws -> SymmetricKey {
        guard !locked, let key = values[domain] else { throw SpeakerVaultError.unavailable }
        return key
    }
    func delete(domain: UUID) throws { values[domain] = nil }
}

private final class SyntheticTrack: CapturedAudioSource {
    var onAudio: ((AVAudioPCMBuffer) -> Void)?
    var onRateChange: (() -> Void)?
    var onFailure: ((String) -> Void)?
    func start() throws {}
    func stop() {}
}

@main enum SpeakerNativeSmoke {
    @MainActor static func main() async throws {
        let parent = FileManager.default.temporaryDirectory.appendingPathComponent("speaker-fixture-" + UUID().uuidString)
        try FileManager.default.createDirectory(at: parent, withIntermediateDirectories: false,
                                               attributes: [.posixPermissions: 0o700])
        defer { try? FileManager.default.removeItem(at: parent) }
        try vault(parent)
        try await feed(parent)
        print("PASS: bounded per-track grants, backpressure, original recording intact; isolated encrypted ledger, restart, revocation and unavailable key. No physical devices, formal keychain, real voices or external service used.")
    }

    static func vault(_ parent: URL) throws {
        let keys = MemoryOnlyKeys()
        let scope = SpeakerVaultScope(project: UUID(), owner: UUID(), domain: UUID())
        let a = SpeakerSampleVersion(scope: scope, profile: UUID(), source: UUID(), modelGeneration: UUID(), version: 1)
        let b = SpeakerSampleVersion(scope: scope, profile: a.profile, source: UUID(), modelGeneration: a.modelGeneration, version: 2)
        var active: [SpeakerSampleVersion] = []
        var staged = [a, b]
        var erased: [SpeakerSampleVersion] = []
        let ledger: (SpeakerSampleVersion, SpeakerVaultUse) -> Bool = { ref, action in
            switch action {
            case .read: return active.contains(ref)
            case .stage: return staged.contains(ref)
            case .erase: return erased.contains(ref)
            }
        }
        var ownerPresent = true
        func open(_ s: SpeakerVaultScope = scope, _ createNew: Bool = false) throws -> SpeakerVault {
            try SpeakerVault(parent: parent, scope: s, createNew: createNew, keys: keys, ownerSessionActive: { ownerPresent }, mayUse: ledger)
        }
        try rejects("reading non-existent vault must not create keys") { _ = try open() }
        let record = Data("fixture sample - not a real voice".utf8)
        var vault: SpeakerVault? = try open(scope, true)
        ownerPresent = false
        try rejects("locked owner session cannot use open handle") { try vault!.stage(record, as:a) }
        ownerPresent = true
        try vault!.stage(record, as: a)
        try rejects("staged != committed") { _ = try vault!.read(a) }
        try rejects("no overwrite of existing object") { try vault!.stage(Data([1]), as: a) }
        staged.removeAll { $0 == a }; active.append(a)
        try check(try vault!.read(a) == record, "authenticated round trip")
        try vault!.stage(Data([9,8,7]), as: b)
        staged.removeAll(); active.append(b)
        vault!.invalidate()
        try rejects("invalidated handle cannot later decrypt") { _ = try vault!.read(a) }
        vault = nil
        let domainDir = parent.appendingPathComponent([scope.owner, scope.project, scope.domain].map(\.uuidString).joined(separator: "."))
        let blobs = try FileManager.default.contentsOfDirectory(at: domainDir, includingPropertiesForKeys: nil)
        try check(blobs.count == 2, "no residual temporary files")
        for file in blobs {
            let ciphertext = try Data(contentsOf: file)
            try check(ciphertext.range(of: record) == nil, "no plaintext at rest")
        }
        let pending = domainDir.appendingPathComponent("." + UUID().uuidString + ".pending")
        try Data([1,2,3]).write(to: pending)
        var other = SpeakerVaultScope(project: UUID(), owner: scope.owner, domain: scope.domain)
        try rejects("different project cannot even open the domain") { _ = try open(other) }
        other = .init(project: scope.project, owner: UUID(), domain: scope.domain)
        try rejects("different owner cannot even open the domain") { _ = try open(other) }
        keys.locked = true
        try rejects("locked") { _ = try open() }
        try rejects("existing domain cannot recreated when locked") { _ = try open(scope, true) }
        keys.locked = false
        let saved = keys.values.removeValue(forKey: scope.domain)!
        try rejects("missing key") { _ = try open() }
        try check(keys.created == 1, "no automatic re-key")
        keys.values[scope.domain] = saved
        vault = try open()
        try check(try vault!.read(a) == record, "same isolated key after reopen")
        try check(!FileManager.default.fileExists(atPath:pending.path), "orphan encrypted temporary cleaned on restart")
        let otherEncoder = SpeakerSampleVersion(scope:scope, profile:a.profile, source:a.source,
                                                modelGeneration:UUID(), version:a.version)
        active.append(otherEncoder)
        try rejects("another encoder cannot reuse prior sample") { _ = try vault!.read(otherEncoder) }
        // An old backup cannot turn revoked ledger entries back on.
        active.removeAll { $0 == a }; erased.append(a)
        try rejects("revoked sample immediately unavailable") { _ = try vault!.read(a) }
        try vault!.erase(a); try vault!.erase(a)
        try check(try vault!.read(b) == Data([9,8,7]), "unrelated source intact")
        active.removeAll(); erased.append(b)
        let leaf = try FileManager.default.contentsOfDirectory(at: domainDir, includingPropertiesForKeys: nil)[0]
        let savedFile = domainDir.appendingPathComponent("holder")
        try FileManager.default.moveItem(at: leaf, to: savedFile)
        try FileManager.default.createSymbolicLink(at: leaf, withDestinationURL: savedFile)
        try rejects("don't follow foreign files") { try vault!.erase(b) }
        try FileManager.default.removeItem(at: leaf)
        try FileManager.default.moveItem(at: savedFile, to: leaf)
        try vault!.erase(b)
        vault = nil
        vault = try open()
        try rejects("erased isn't restorable") { _ = try vault!.read(b) }
    }

    @MainActor static func feed(_ parent: URL) async throws {
        let format = AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1)!
        let chunk = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 320)!
        chunk.frameLength = 320
        chunk.floatChannelData![0].initialize(repeating: 0.05, count: 320)
        var now = ContinuousClock.now
        func grant(_ epoch: String, _ frames: Range<UInt64> = 0..<100_000) -> SpeakerTrackGrant {
            .init(id: UUID(), meetingID: "fixture", captureEpoch: epoch, source: .system,
                  authorizationVersion: 1, sampleRate: 16_000, allowedFrames: frames, expires: now + .seconds(30))
        }
        let first = grant("one", 320..<2_000)
        let f = SpeakerAudioFeed(grant: first, capacity: 2, clock: { now })!
        func offer(_ start: UInt64, _ epoch: String = "one", _ kind: AudioSourceKind = .system) {
            f.offer(chunk, meetingID: "fixture", epoch: epoch, source: kind, startFrame: start, suspectedBleed: true)
        }
        offer(0); offer(319); offer(320, "old"); offer(320, "one", .microphone)
        try check(f.next(for: first) == nil, "no look-behind/cross-source/cross-epoch")
        offer(320); offer(640); offer(960); offer(960)
        try check(f.droppedWindows == 1 && f.lastGap == 320..<640, "precise overwritten range")
        try check(f.gaps(for:first)?.intervals == [320..<640], "only known authorized gaps reported")
        try check(f.next(for: grant("one")) == nil, "second grant cannot claim data")
        let received = f.next(for: first)
        try check(received?.sequence == 2 && received?.frames == 640..<960 && received?.suspectedBleed == true, "preserve clock and original-bleed flag")
        now += .seconds(2)
        try check(f.next(for: first) == nil && f.droppedWindows == 2, "expired window removed")
        offer(1280)
        now += .seconds(29)
        try check(f.next(for: first) == nil && f.grant == nil, "expired authority fenced")

        // The deployed capture lifecycle runs against a synthetic device, with
        // ordinary on/off settings. No worker drains the feed during recording.
        for enabled in [false, true] {
            let epoch = enabled ? "side-stalled" : "no-side"
            let g = grant(epoch)
            let side = SpeakerAudioFeed(grant: g, capacity: 2, clock: { now })!
            let device = SyntheticTrack()
            let core = AudioCore(makeSource: { _,_ in device },
                makeSpeakerFeed: enabled ? { _,_,_ in side } : nil)
            var events: [AudioEvent] = []
            core.onEvent = { events.append($0) }
            try await core.start(.init(meetingID: "fixture", sources: [.system], locale:"zh-CN",
                                       transcribe:false, recordingDirectory:parent,captureEpoch:epoch))
            for _ in 0..<20 { device.onAudio?(chunk) }
            for _ in 0..<60 { await Task.yield() }
            try await Task.sleep(for: .milliseconds(35))
            let beforeStop = ContinuousClock.now
            await core.stop()
            let elapsed = ContinuousClock.now - beforeStop
            try check(core.state == "stopped" && elapsed < .seconds(2), "stop never waits for side consumer")
            let url = try CaptureRecording.fileURL(directory: parent, epoch: epoch, source: .system)
            try check(CaptureRecording.hasReadableFrames(at: url, frames:6400, sampleRate:16_000), "original recording exactly intact")
            try check(events.filter { $0.type == "audio.recording" && $0.state == "saved" }.count == 1, "unmodified recording event")
            try check(events.allSatisfy { !$0.type.contains("speaker") }, "no acoustic payload on event path")
            if enabled {
                try check(side.droppedWindows > 0 && side.grant == nil && side.next(for:g) == nil, "stalled side dropped; stop invalidated old grant")
            }
        }
    }
}
