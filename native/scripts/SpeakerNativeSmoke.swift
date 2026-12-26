@testable import AudioCore
import AVFoundation
import CryptoKit
import Darwin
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
    var readCount = 0
    func create(domain: UUID) throws -> SymmetricKey {
        guard !locked, values[domain] == nil else { throw SpeakerVaultError.conflict }
        created += 1
        let key = SymmetricKey(size: .bits256)
        values[domain] = key
        return key
    }
    func read(domain: UUID) throws -> SymmetricKey {
        readCount += 1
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
        let a = SpeakerSampleVersion(scope:scope, profile:UUID(), source:UUID(), modelGeneration:UUID(), version:1)
        let b = SpeakerSampleVersion(scope:scope, profile:a.profile, source:UUID(), modelGeneration:a.modelGeneration, version:2)
        let interruption = SpeakerSampleVersion(scope:scope, profile:a.profile, source:UUID(), modelGeneration:a.modelGeneration, version:3)
        let neverWritten = SpeakerSampleVersion(scope:scope, profile:a.profile, source:UUID(), modelGeneration:a.modelGeneration, version:4)
        let unknown = SpeakerSampleVersion(scope:scope, profile:a.profile, source:UUID(), modelGeneration:a.modelGeneration, version:5)
        let record = Data("fixture sample - not a real voice".utf8)
        var active: [SpeakerSampleVersion] = []
        var staged = [a,b,interruption,neverWritten]
        var erased: [SpeakerSampleVersion] = []
        var canPublish = true
        var syncAttempts = 0
        var syncSucceeds = true
        let ledger: (SpeakerSampleVersion, SpeakerVaultUse) -> Bool = { ref, action in
            switch action {
            case .read: return active.contains(ref)
            case .stage:
                guard staged.contains(ref) else { return false }
                if ref == interruption {
                    let current = canPublish
                    canPublish = false
                    return current
                }
                return true
            case .erase: return erased.contains(ref)
            }
        }
        var ownerPresent = true
        func open(_ s: SpeakerVaultScope = scope, _ mode: SpeakerVault.OpenMode = .use) throws -> SpeakerVault {
            try SpeakerVault(parent:parent, scope:s, mode:mode, keys:keys,
                ownerSessionActive:{ ownerPresent }, synchronizeDirectory:{ fd in
                    syncAttempts += 1
                    return syncSucceeds ? fsync(fd) : -1
                }, mayUse:ledger)
        }
        try rejects("reading non-existent vault must not create keys") { _ = try open() }
        var vault: SpeakerVault? = try open(scope,.create)
        ownerPresent = false
        try rejects("locked owner session cannot use open handle") { try vault!.stage(record,as:a) }
        ownerPresent = true
        try vault!.recordClaimIntent(neverWritten)
        try vault!.recordClaimIntent(neverWritten)
        try vault!.stage(record,as:a)
        try rejects("staged != committed") { _ = try vault!.read(a) }
        try rejects("no overwrite of existing object") { try vault!.stage(Data([1]),as:a) }
        staged.removeAll { $0 == a }; active.append(a)
        try check(try vault!.read(a) == record, "authenticated round trip")
        try vault!.stage(Data([9,8,7]),as:b)
        try rejects("ledger withdrawn after writing transfer but before final rename") {
            try vault!.stage(Data([4,5,6]),as:interruption)
        }
        vault!.invalidate()
        try rejects("invalidated handle cannot later decrypt") { _ = try vault!.read(a) }
        vault = nil
        var domainDir = parent.appendingPathComponent([scope.owner,scope.project,scope.domain].map(\.uuidString).joined(separator:"."))
        let blobs = try FileManager.default.contentsOfDirectory(at:domainDir,includingPropertiesForKeys:nil)
        let finalFiles = blobs.filter { $0.pathExtension == "vsc" }
        let pending = try requireOne(blobs.filter { $0.pathExtension == "pending" })
        try check(finalFiles.count == 2, "only the completed generations are published")
        for file in finalFiles + [pending] {
            try check(try Data(contentsOf:file).range(of:record) == nil, "no plaintext at rest")
        }
        let unrelated = domainDir.appendingPathComponent("." + UUID().uuidString + ".pending")
        try Data([1,2,3]).write(to:unrelated)
        // Model interruption after the inode was durably registered but
        // before a complete encrypted payload reached disk.
        let truncated = try FileHandle(forWritingTo:pending)
        try truncated.truncate(atOffset:5)
        try truncated.close()
        let unknownName = [unknown.profile.uuidString,unknown.source.uuidString,unknown.modelGeneration.uuidString,
                           String(unknown.version),"pending"].joined(separator:".")
        let unknownFile = domainDir.appendingPathComponent(unknownName)
        try Data().write(to:unknownFile)
        let otherProject = SpeakerVaultScope(project:UUID(),owner:scope.owner,domain:scope.domain)
        let otherOwner = SpeakerVaultScope(project:scope.project,owner:UUID(),domain:scope.domain)
        for other in [otherProject,otherOwner] {
            try rejects("another scope cannot open the domain") { _ = try open(other) }
        }
        var backup = URLResourceValues()
        backup.isExcludedFromBackup = false
        try domainDir.setResourceValues(backup)
        _ = domainDir.path.withCString { pathPtr in
            removexattr(pathPtr, "com.apple.metadata:com_apple_backup_excludeItem", XATTR_NOFOLLOW)
        }
        domainDir.removeAllCachedResourceValues()
        try check(
            domainDir.path.withCString { pathPtr in
                getxattr(pathPtr, "com.apple.metadata:com_apple_backup_excludeItem", nil, 0, 0, XATTR_NOFOLLOW)
            } < 0,
            "backup exclusion xattr must be cleared before negative reopen test"
        )
        try rejects("normal reopen rejects missing backup exclusion") { _ = try open() }
        let readsBeforeInvalidBackup = keys.readCount
        let invalidFlag = try PropertyListSerialization.data(fromPropertyList: "unrelated", format: .binary, options: 0)
        let wroteInvalid = invalidFlag.withUnsafeBytes { raw in
            setxattr(domainDir.path, "com.apple.metadata:com_apple_backup_excludeItem",
                     raw.baseAddress, raw.count, 0, XATTR_NOFOLLOW)
        }
        try check(wroteInvalid == 0, "install invalid backup exclusion marker")
        try rejects("normal reopen rejects wrong backup exclusion") { _ = try open() }
        try check(keys.readCount == readsBeforeInvalidBackup, "backup exclusion checked before key access")
        _ = removexattr(domainDir.path, "com.apple.metadata:com_apple_backup_excludeItem", XATTR_NOFOLLOW)
        domainDir.removeAllCachedResourceValues()
        backup.isExcludedFromBackup = true
        try domainDir.setResourceValues(backup)
        domainDir.removeAllCachedResourceValues()
        keys.locked = true
        try rejects("locked") { _ = try open() }
        try rejects("existing domain cannot recreated when locked") { _ = try open(scope,.create) }
        keys.locked = false
        let saved = keys.values.removeValue(forKey:scope.domain)!
        try rejects("missing key cannot open for use") { _ = try open() }
        try check(keys.created == 1, "no automatic re-key")

        // An authorized owner can finish local deletion even when no key can
        // be loaded. This also covers a normal restart after a partial write.
        staged.removeAll { $0 == interruption || $0 == neverWritten }
        erased.append(interruption)
        erased += [neverWritten,unknown]
        active.removeAll { $0 == a }; erased.append(a)
        let priorReads = keys.readCount
        keys.locked = true
        vault = try open(scope,.cleanup)
        try rejects("cleanup handle cannot decrypt") { _ = try vault!.read(a) }
        try rejects("unrelated sample cannot be erased") { try vault!.erase(b) }
        try rejects("absent without explicit attestation is not a cleanup receipt") { try vault!.erase(neverWritten) }
        try check(try vault!.hasClaimIntent(neverWritten),"reopened host can prove before-claim intent without the key")
        try check(try !vault!.hasClaimIntent(unknown),"file name alone isn't a recorded intent")
        try check(try vault!.erase(neverWritten,attestUnallocated:true) == .unallocated,"no-write is distinct from deleted")
        try rejects("unregistered exact-name placeholder isn't a trusted allocation") {
            _ = try vault!.erase(unknown,attestUnallocated:true)
        }
        try check(FileManager.default.fileExists(atPath:unknownFile.path),"unknown placeholder was not modified")
        try check(try vault!.erase(interruption,attestUnallocated:true) == .removed,"registered truncated file erased without decrypting")
        syncSucceeds = false
        try rejects("unlink without durable sync can't acknowledge cleanup") { try vault!.erase(a) }
        let beforeRetry = syncAttempts
        syncSucceeds = true
        try vault!.erase(a); try vault!.erase(a)
        try check(syncAttempts == beforeRetry+2, "already absent still rechecks durable synchronization")
        try check(keys.readCount == priorReads, "cleanup never touches key provider")
        try check(!FileManager.default.fileExists(atPath:pending.path), "registered interrupted file was removed")
        try check(FileManager.default.fileExists(atPath:unrelated.path), "unregistered file was untouched")
        vault = nil
        keys.locked = false
        keys.values[scope.domain] = saved
        vault = try open()
        try check(try vault!.hasPublishedStage(b), "published stage is recoverable after lost acknowledgement")
        try vault!.verifyPublishedStage(b)
        try rejects("reconciliation is not activation") { _ = try vault!.read(b) }
        staged.removeAll(); active.append(b)
        try check(try vault!.read(b) == Data([9,8,7]), "surviving source restored after reopen")
        let otherEncoder = SpeakerSampleVersion(scope:scope,profile:b.profile,source:b.source,
                                                 modelGeneration:UUID(),version:b.version)
        active.append(otherEncoder)
        try rejects("another encoder cannot reuse prior sample") { _ = try vault!.read(otherEncoder) }
        try rejects("revoked sample cannot return") { _ = try vault!.read(a) }
        vault = nil
        active.removeAll(); erased.append(b)
        vault = try open(scope,.cleanup)
        let leaf = try requireOne(FileManager.default.contentsOfDirectory(at:domainDir,includingPropertiesForKeys:nil)
            .filter { $0.pathExtension == "vsc" })
        let savedFile = domainDir.appendingPathComponent("holder")
        try FileManager.default.moveItem(at:leaf,to:savedFile)
        try FileManager.default.createSymbolicLink(at:leaf,withDestinationURL:savedFile)
        try rejects("don't follow foreign files") { try vault!.erase(b) }
        try FileManager.default.removeItem(at:leaf)
        try FileManager.default.moveItem(at:savedFile,to:leaf)
        try vault!.erase(b)
        vault = nil

        // Validate the pin against an ordinary synthetic file only. This
        // check deliberately never calls an actual Security/Keychain API.
        let pinFile = parent.appendingPathComponent("pin-file")
        let retained = parent.appendingPathComponent("previous-pin-file")
        try Data([1]).write(to:pinFile)
        let target = try SpeakerKeychainTarget(path:pinFile.path)
        try target.verify()
        try FileManager.default.moveItem(at:pinFile,to:retained)
        try Data([2]).write(to:pinFile)
        try rejects("replacement keychain target cannot satisfy old identity") { try target.verify() }
    }

    private static func requireOne<T>(_ values: [T]) throws -> T {
        guard values.count == 1, let value = values.first else { throw SmokeError.failed("expected one managed object") }
        return value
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
            for _ in 0..<10 { device.onAudio?(chunk) }
            for _ in 0..<60 { await Task.yield() }
            try await Task.sleep(for:.milliseconds(35))
            if enabled {
                try check(side.droppedWindows > 0, "stalled side loses only its windows")
                core.revokeSpeakerProcessing()
                try check(side.grant == nil && side.next(for:g) == nil, "active revoke closes the side feed")
            }
            for _ in 0..<10 { device.onAudio?(chunk) }
            for _ in 0..<60 { await Task.yield() }
            try await Task.sleep(for:.milliseconds(35))
            let beforeStop = ContinuousClock.now
            await core.stop()
            let elapsed = ContinuousClock.now - beforeStop
            try check(core.state == "stopped" && elapsed < .seconds(2), "stop never waits for side consumer")
            let url = try CaptureRecording.fileURL(directory: parent, epoch: epoch, source: .system)
            try check(CaptureRecording.hasReadableFrames(at: url, frames:6400, sampleRate:16_000), "original recording exactly intact")
            try check(events.filter { $0.type == "audio.recording" && $0.state == "saved" }.count == 1, "unmodified recording event")
            try check(events.allSatisfy { !$0.type.contains("speaker") }, "no acoustic payload on event path")
            if enabled {
                try check(side.grant == nil && side.next(for:g) == nil, "stop cannot revive old grant")
            }
        }
    }
}
