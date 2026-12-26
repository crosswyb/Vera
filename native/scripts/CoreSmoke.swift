// Minimal runtime checks for Command Line Tools installations without XCTest.
// The full suite remains in Tests/AudioCoreTests and runs with swift test + Xcode.
@testable import AudioCore
import AVFoundation
import CoreMedia
import Foundation

@main
struct CoreSmoke {
    static func require(_ condition: @autoclosure () throws -> Bool, _ message: String) throws {
        if try !condition() { throw NSError(domain: "AudioCoreSmoke", code: 1, userInfo: [NSLocalizedDescriptionKey: message]) }
    }

    static func verifyResumedOutbox() async throws {
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: folder) }
        let manifest = CaptureEventOutbox.Manifest(meetingID: "meeting", epoch: "epoch", sources: [.system])
        try manifest.write(to: folder)
        func event(_ seq: Int) -> AudioEvent {
            var value = AudioEvent(meetingID: "meeting", captureEpoch: "epoch", streamID: "system",
                                   seq: seq, type: "transcript.final", source: .system)
            value.audioStartMS = (seq - 1) * 100
            value.audioEndMS = seq * 100
            value.text = "segment-\(seq)"
            return value
        }
        // A restarted writer may find non-contiguous records after partial acknowledgement.
        let legacy = try JSONEncoder().encode(event(1))
        let first = folder.appendingPathComponent("000000000001.event.json")
        try legacy.write(to: first)
        try JSONEncoder().encode(event(3)).write(to: folder.appendingPathComponent("000000000003.event.json"))
        let stale = folder.appendingPathComponent(".000000000004.event.json.tmp")
        try Data("stale".utf8).write(to: stale)
        let writer = CaptureEventOutbox.Writer(directory: folder, manifest: manifest, eventLimit: 3)
        writer.submit(event(4))
        writer.submit(event(5))
        writer.seal()
        try await writer.flush()
        let pending = try CaptureEventOutbox.pending(in: folder)
        try require(try Data(contentsOf: first) == legacy, "resumed writer overwrote an unacknowledged event")
        try require(try Data(contentsOf: stale) == Data("stale".utf8), "reused interrupted temporary file")
        try require(try CaptureEventOutbox.pendingCount(in: folder) == 4, "resumed writer's pending count")
        let events = try pending.map { try JSONDecoder().decode(AudioEvent.self, from: Data(contentsOf: $0)) }
        try require(events.compactMap(\.text) == ["segment-1", "segment-3", "segment-4"] &&
                    events.last?.type == "asr.gap" && events.last?.audioStartMS == 400, "resumed writer lost order or gap")
        try require(try CaptureEventOutbox.Seal.read(from: folder).saved, "resumed writer's seal")
        print("Resumed outbox passed, legacy events, interrupted temp, order, loss range and seal preserved.")
    }

    @MainActor static func main() async throws {
        try await verifyResumedOutbox()
        var reducer = TranscriptReducer()
        let draft = try reducer.apply(.init(text: "查一下工作", isFinal: false, startMS: 0, endMS: 700))[0]
        let final = try reducer.apply(.init(text: "查一下工作流", isFinal: true, startMS: 0, endMS: 1000))[0]
        try require(draft.segmentID == final.segmentID && final.revision == 2 && final.supersedesRevision == 1, "final identity/revision")
        try require(try reducer.apply(.init(text: "查一下工作流", isFinal: true, startMS: 0, endMS: 1000)).isEmpty, "duplicate suppression")
        let retract = try reducer.apply(.init(text: "", isFinal: true, startMS: 0, endMS: 1000))[0]
        try require(retract.type == "transcript.retracted" && retract.text == "" && retract.revision == 3, "explicit empty retraction")
        _ = try reducer.apply(.init(text: "旧范围", isFinal: false, startMS: 1000, endMS: 2000))
        let replacement = try reducer.apply(.init(text: "新范围", isFinal: true, startMS: 1500, endMS: 2500))
        try require(replacement.map(\.type) == ["transcript.retracted", "transcript.final"], "range replacement")
        var bounded = TranscriptReducer(retainedSegments: 2)
        for index in 0..<3 { _ = try bounded.apply(.init(text: "\(index)", isFinal: true, startMS: index * 1000, endMS: index * 1000 + 900)) }
        var rejected = false
        do { _ = try bounded.apply(.init(text: "旧更正", isFinal: true, startMS: 0, endMS: 900)) }
        catch TranscriptReducerError.outsideCorrectionWindow { rejected = true }
        try require(rejected, "bounded revision window fails explicitly")
        var event = AudioEvent(meetingID: "m", captureEpoch: "e", streamID: "system-e", seq: 1,
                               type: "transcript.retracted", source: .system, now: Date(timeIntervalSince1970: 0))
        event.text = ""
        let object = try JSONSerialization.jsonObject(with: JSONEncoder().encode(event)) as! [String: Any]
        try require(object["text"] as? String == "" && object["occurred_at"] as? String == "1970-01-01T00:00:00Z", "wire format / UTC")
        let core = AudioCore()
        let microphoneConfig = AudioConfig(meetingID: "mic-test", sources: LiveAudioInput.microphone.sources)
        try require(microphoneConfig.sources == [.microphone], "microphone input must never silently become system capture")
        try require(Set(LiveAudioInput.both.sources) == Set([AudioSourceKind.system, .microphone])
                    && LiveAudioInput.both.sources.count == 2 && LiveAudioInput(rawValue: "file") == nil,
                    "live choices preserve both independent streams and reject file input")
        do { try await core.start(.init(meetingID: "")); throw NSError(domain: "expected rejection", code: 1) }
        catch AudioCoreError.invalidConfig { }
        try require(core.state == "idle", "invalid config starts no device")
        var events: [AudioEvent] = []
        core.onEvent = { events.append($0) }
        await core.stop(); await core.stop()
        try require(core.state == "stopped" && !events.contains(where: { $0.type == "audio.ready" }), "stop is idempotent")
        do { try await core.start(.init(meetingID: "m", sources: [.file])); throw NSError(domain: "expected rejection", code: 1) }
        catch AudioCoreError.invalidConfig { }
        try require(core.state == "stopped", "file input never starts a live device")
        let temporary = FileManager.default.temporaryDirectory.appendingPathComponent("zsjh-file-smoke-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: temporary, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: temporary) }
        let audioURL = temporary.appendingPathComponent("中文会议.wav")
        let format = AVAudioFormat(standardFormatWithSampleRate: 16000, channels: 1)!
        try autoreleasepool {
            let file = try AVAudioFile(forWriting: audioURL, settings: format.settings)
            let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 16000)!
            buffer.frameLength = 16000
            buffer.floatChannelData![0].initialize(repeating: 0, count: 16000)
            try file.write(from: buffer)
        }
        let info = try await AudioFileInfo.inspect(audioURL)
        try require(info.name == "中文会议.wav" && info.durationMS == 1000 && info.bytes > 0, "decoded file metadata")
        let opusURL = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("Tests/Fixtures/opus-in-m4a.m4a")
        let opus = try await AudioFileInfo.inspect(opusURL)
        try require(opus.durationMS == 1000 && opus.bytes > 0, "Opus-in-M4A must be selectable with its real duration")
        let speechFormat = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16000, channels: 1, interleaved: true)!
        for url in [audioURL, opusURL] {
            let decoder = try await FileAudioDecoder.open(AVURLAsset(url: url), format: speechFormat)
            defer { decoder.cancel() }
            var frames = 0, nonSilent = false
            while let buffer = try decoder.nextBuffer() {
                try require(buffer.format.sampleRate == 16000 && buffer.format.channelCount == 1,
                            "file decoder must produce the requested speech format")
                frames += Int(buffer.frameLength)
                if let data = buffer.int16ChannelData {
                    nonSilent = nonSilent || (0..<Int(buffer.frameLength)).contains { abs(Int(data[0][$0])) > 100 }
                }
            }
            // The fixture uses 20 ms Opus packets; AVAssetReader can retain
            // codec padding in the final PCM packet. Metadata is checked above.
            let padding = url == opusURL ? 320 : 0
            try require(abs(frames - 16000) <= padding, "decoder must read through the end of WAV and Opus-in-M4A")
            if url == opusURL { try require(nonSilent, "M4A decoding must produce real PCM samples") }
        }
        for name in ["broken.m4a", "unsupported.txt"] {
            let url = temporary.appendingPathComponent(name)
            try Data("not audio".utf8).write(to: url)
            do { _ = try await AudioFileInfo.inspect(url); throw NSError(domain: "expected rejection", code: 1) }
            catch AudioCoreError.invalidConfig { }
        }

        // Offline QwenModelManager & QwenASRClient contract checks (zero network, zero external dependencies).
        try require(QwenModelManifest.files.count == 9 && QwenModelManifest.totalBytes == 2_467_856_503,
                    "Qwen3-ASR 8-bit manifest must lock all 9 files and exact byte total")
        let sampleContent = Data("synthetic-qwen-weight".utf8)
        let sampleHash = "a888029a9779dc29047e45ee17d090d7aa167794a9b6ca0b902ab05a5d48cd83"
        let fakeCacheRoot = temporary.appendingPathComponent("hf-hub", isDirectory: true)
        let blobsDir = fakeCacheRoot.appendingPathComponent("models--mlx-community--Qwen3-ASR-1.7B-8bit/blobs", isDirectory: true)
        let snapDir = fakeCacheRoot.appendingPathComponent("models--mlx-community--Qwen3-ASR-1.7B-8bit/snapshots/\(QwenModelManifest.revision)", isDirectory: true)
        try FileManager.default.createDirectory(at: blobsDir, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: snapDir, withIntermediateDirectories: true)
        let blobFile = blobsDir.appendingPathComponent("blob0")
        try sampleContent.write(to: blobFile)
        let actualSampleHash = try QwenModelManager.sha256Hex(of: blobFile)
        _ = sampleHash
        // Symlink inside snapshot just like Hugging Face Hub cache to ensure symlink resolution produces standalone files.
        try FileManager.default.createSymbolicLink(at: snapDir.appendingPathComponent("config.json"), withDestinationURL: blobFile)
        let modelStoreDir = temporary.appendingPathComponent("qwen-store", isDirectory: true)
        let testSpec = [QwenModelFileSpec(name: "config.json", bytes: Int64(sampleContent.count), sha256: actualSampleHash)]
        let manager = QwenModelManager(storageDirectory: modelStoreDir, files: testSpec, sources: [], cacheRootsOverride: [fakeCacheRoot])
        let beforeSnap = await manager.statusSnapshot()
        try require(beforeSnap.status == "not_installed" && beforeSnap.hasLocalCache, "detect local HF cache snapshot")
        let importedSnap = try await manager.importFromLocalCache()
        let isInstalledNow = await manager.isInstalled()
        try require(importedSnap.status == "installed" && isInstalledNow, "local cache import marks model installed")
        // Removing original blob must not break standalone installed copy.
        try FileManager.default.removeItem(at: blobFile)
        let verifiedNow = try await manager.verifyIntegrity(deepHash: true)
        try require(verifiedNow, "imported model is standalone and passes SHA-256")
        // Group/world-writable file or symlink in storageDirectory must fail lstat check in isInstalled().
        let installedConfigURL = modelStoreDir.appendingPathComponent("config.json")
        _ = Darwin.chmod(installedConfigURL.path, 0o666)
        let writableInstalled = await manager.isInstalled()
        try require(!writableInstalled, "world-writable file in Qwen storageDirectory must fail isInstalled()")
        _ = Darwin.chmod(installedConfigURL.path, 0o600)
        let restoredPermInstalled = await manager.isInstalled()
        try require(restoredPermInstalled, "restored 0600 file in Qwen storageDirectory must pass isInstalled()")
        let externalTarget = temporary.appendingPathComponent("external-config.json")
        try sampleContent.write(to: externalTarget)
        _ = Darwin.chmod(externalTarget.path, 0o600)
        try FileManager.default.removeItem(at: installedConfigURL)
        try FileManager.default.createSymbolicLink(at: installedConfigURL, withDestinationURL: externalTarget)
        let symlinkInstalled = await manager.isInstalled()
        try require(!symlinkInstalled, "symlink in Qwen storageDirectory must fail lstat check in isInstalled()")
        try FileManager.default.removeItem(at: installedConfigURL)
        try sampleContent.write(to: installedConfigURL)
        _ = Darwin.chmod(installedConfigURL.path, 0o600)
        // Tampering with installed file must fail deep integrity verification.
        try Data("tampered!!12345678901".utf8).write(to: modelStoreDir.appendingPathComponent("config.json"))
        var caughtTamper = false
        do { _ = try await manager.verifyIntegrity(deepHash: true) }
        catch QwenModelError.checksumMismatch { caughtTamper = true }
        try require(caughtTamper, "tampered weight file must be rejected by SHA-256 verification")
        let removedSnap = try await manager.removeModel()
        try require(removedSnap.status == "not_installed"
                    && !FileManager.default.fileExists(atPath: modelStoreDir.path),
                    "removeModel removes dedicated managed-only storageDirectory via rmdir")

        // Verify allowlist-only model removal preserves unmanaged files/subdirs and rejects symlink/dangling-symlink roots.
        let fm = FileManager.default
        let sharedQwenDir = temporary.appendingPathComponent("qwen-shared-dir", isDirectory: true)
        try fm.createDirectory(at: sharedQwenDir.appendingPathComponent("user-subdir"), withIntermediateDirectories: true)
        try Data("managed-cfg".utf8).write(to: sharedQwenDir.appendingPathComponent("config.json"))
        try Data("partial-cfg".utf8).write(to: sharedQwenDir.appendingPathComponent("config.json.part"))
        try Data("{}".utf8).write(to: sharedQwenDir.appendingPathComponent(QwenModelManifest.receiptFileName))
        try Data("keep-root-note".utf8).write(to: sharedQwenDir.appendingPathComponent("notes.txt"))
        try Data("keep-nested-note".utf8).write(to: sharedQwenDir.appendingPathComponent("user-subdir/keep.txt"))
        let sharedQwenMgr = QwenModelManager(storageDirectory: sharedQwenDir, files: testSpec, sources: [])
        _ = try await sharedQwenMgr.removeModel()
        try require(
            !fm.fileExists(atPath: sharedQwenDir.appendingPathComponent("config.json").path)
                && !fm.fileExists(atPath: sharedQwenDir.appendingPathComponent("config.json.part").path)
                && !fm.fileExists(atPath: sharedQwenDir.appendingPathComponent(QwenModelManifest.receiptFileName).path)
                && fm.fileExists(atPath: sharedQwenDir.appendingPathComponent("notes.txt").path)
                && fm.fileExists(atPath: sharedQwenDir.appendingPathComponent("user-subdir/keep.txt").path),
            "QwenModelManager.removeModel must delete only managed files while preserving unmanaged user files"
        )

        let spkTestSpecs = [
            SpeakerModelFileSpec(
                localPath: "FBank.mlmodelc/metadata.json",
                repoID: SpeakerModelManifest.community1RepoID,
                revision: SpeakerModelManifest.community1Revision,
                remotePath: "FBank.mlmodelc/metadata.json",
                bytes: 4,
                sha256: String(repeating: "a", count: 64)
            ),
            SpeakerModelFileSpec(
                localPath: "FBank.mlmodelc/weights/weight.bin",
                repoID: SpeakerModelManifest.community1RepoID,
                revision: SpeakerModelManifest.community1Revision,
                remotePath: "FBank.mlmodelc/weights/weight.bin",
                bytes: 4,
                sha256: String(repeating: "b", count: 64)
            ),
        ]
        let sharedSpkDir = temporary.appendingPathComponent("spk-shared-dir", isDirectory: true)
        try fm.createDirectory(at: sharedSpkDir.appendingPathComponent("FBank.mlmodelc/weights"), withIntermediateDirectories: true)
        try fm.createDirectory(at: sharedSpkDir.appendingPathComponent("user-subdir"), withIntermediateDirectories: true)
        try Data("meta".utf8).write(to: sharedSpkDir.appendingPathComponent("FBank.mlmodelc/metadata.json"))
        try Data("part".utf8).write(to: sharedSpkDir.appendingPathComponent("FBank.mlmodelc/weights/weight.bin.part"))
        try Data("impt".utf8).write(to: sharedSpkDir.appendingPathComponent("FBank.mlmodelc/weights/weight.bin.importing"))
        try Data("{}".utf8).write(to: sharedSpkDir.appendingPathComponent(SpeakerModelManifest.receiptFileName))
        try Data("keep-spk-note".utf8).write(to: sharedSpkDir.appendingPathComponent("notes.txt"))
        try Data("keep-spk-sub".utf8).write(to: sharedSpkDir.appendingPathComponent("user-subdir/keep.txt"))
        let sharedSpkMgr = SpeakerModelManager(storageDirectory: sharedSpkDir, files: spkTestSpecs, mirrors: [])
        _ = try await sharedSpkMgr.removeModels()
        try require(
            !fm.fileExists(atPath: sharedSpkDir.appendingPathComponent("FBank.mlmodelc").path)
                && !fm.fileExists(atPath: sharedSpkDir.appendingPathComponent(SpeakerModelManifest.receiptFileName).path)
                && fm.fileExists(atPath: sharedSpkDir.appendingPathComponent("notes.txt").path)
                && fm.fileExists(atPath: sharedSpkDir.appendingPathComponent("user-subdir/keep.txt").path),
            "SpeakerModelManager.removeModels must delete managed bundles/.part/.importing and preserve unmanaged files"
        )

        let dedicatedSpkDir = temporary.appendingPathComponent("spk-dedicated-dir", isDirectory: true)
        try fm.createDirectory(at: dedicatedSpkDir.appendingPathComponent("FBank.mlmodelc/weights"), withIntermediateDirectories: true)
        try Data("meta".utf8).write(to: dedicatedSpkDir.appendingPathComponent("FBank.mlmodelc/metadata.json"))
        try Data("wght".utf8).write(to: dedicatedSpkDir.appendingPathComponent("FBank.mlmodelc/weights/weight.bin"))
        try Data("{}".utf8).write(to: dedicatedSpkDir.appendingPathComponent(SpeakerModelManifest.receiptFileName))
        let dedicatedSpkMgr = SpeakerModelManager(storageDirectory: dedicatedSpkDir, files: spkTestSpecs, mirrors: [])
        _ = try await dedicatedSpkMgr.removeModels()
        try require(!fm.fileExists(atPath: dedicatedSpkDir.path),
                    "SpeakerModelManager.removeModels must remove empty dedicated storageDirectory")

        // Symlink root (live target + dangling target) must fail closed without touching target or unlinking symlink.
        let realTargetDir = temporary.appendingPathComponent("symlink-real-target", isDirectory: true)
        try fm.createDirectory(at: realTargetDir, withIntermediateDirectories: true)
        try Data("precious".utf8).write(to: realTargetDir.appendingPathComponent("config.json"))
        let liveSymlinkRoot = temporary.appendingPathComponent("qwen-live-symlink")
        try fm.createSymbolicLink(at: liveSymlinkRoot, withDestinationURL: realTargetDir)
        let danglingSymlinkRoot = temporary.appendingPathComponent("spk-dangling-symlink")
        try fm.createSymbolicLink(
            atPath: danglingSymlinkRoot.path,
            withDestinationPath: temporary.appendingPathComponent("nonexistent-dangling-target").path
        )
        var liveSymlinkRejected = false
        do { _ = try await QwenModelManager(storageDirectory: liveSymlinkRoot, files: testSpec, sources: []).removeModel() }
        catch QwenModelError.fileSystemFailure { liveSymlinkRejected = true }
        var linkStat = stat()
        try require(
            liveSymlinkRejected
                && Darwin.lstat(liveSymlinkRoot.path, &linkStat) == 0
                && (linkStat.st_mode & S_IFMT) == S_IFLNK
                && fm.fileExists(atPath: realTargetDir.appendingPathComponent("config.json").path),
            "QwenModelManager.removeModel must reject symlink root and leave target untouched"
        )
        var danglingSymlinkRejected = false
        do { _ = try await SpeakerModelManager(storageDirectory: danglingSymlinkRoot, files: spkTestSpecs, mirrors: []).removeModels() }
        catch SpeakerModelError.fileSystemFailure { danglingSymlinkRejected = true }
        var danglingStat = stat()
        try require(
            danglingSymlinkRejected
                && Darwin.lstat(danglingSymlinkRoot.path, &danglingStat) == 0
                && (danglingStat.st_mode & S_IFMT) == S_IFLNK,
            "SpeakerModelManager.removeModels must reject dangling symlink root via lstat"
        )

        // Managed path colliding with a user directory (e.g. config.json/nested.txt) must NOT be unlinked or recursively deleted,
        // and symlink intermediate subdirectory in removableSubdirectoriesDesc must fail closed without following symlink.
        let dirCollisionRoot = temporary.appendingPathComponent("qwen-dir-collision", isDirectory: true)
        let collidingDir = dirCollisionRoot.appendingPathComponent("config.json", isDirectory: true)
        try fm.createDirectory(at: collidingDir, withIntermediateDirectories: true)
        try Data("inside-dir".utf8).write(to: collidingDir.appendingPathComponent("nested.txt"))
        _ = try await QwenModelManager(storageDirectory: dirCollisionRoot, files: testSpec, sources: []).removeModel()
        try require(
            fm.fileExists(atPath: collidingDir.appendingPathComponent("nested.txt").path),
            "Directory at managed file path must never be recursively deleted"
        )
        let outsideEmptyDir = temporary.appendingPathComponent("outside-empty-dir", isDirectory: true)
        try fm.createDirectory(at: outsideEmptyDir, withIntermediateDirectories: true)
        let ancestorLinkRoot = temporary.appendingPathComponent("ancestor-link-root", isDirectory: true)
        try fm.createDirectory(at: ancestorLinkRoot, withIntermediateDirectories: true)
        try fm.createSymbolicLink(
            at: ancestorLinkRoot.appendingPathComponent("FBank.mlmodelc"),
            withDestinationURL: outsideEmptyDir
        )
        var ancestorSymlinkRejected = false
        do {
            try VeraWorkspaceIsolation.removeManagedModelArtifacts(
                in: ancestorLinkRoot,
                managedRelativePaths: [],
                removableSubdirectoriesDesc: ["FBank.mlmodelc/weights"]
            )
        } catch VeraManagedModelCleanupError.invalidRootDirectory {
            ancestorSymlinkRejected = true
        }
        try require(
            ancestorSymlinkRejected && fm.fileExists(atPath: outsideEmptyDir.path),
            "removeManagedModelArtifacts must reject symlink ancestors in removableSubdirectoriesDesc"
        )

        // Active import/download in progress must reject removeModel() / removeModels() with downloadInProgress.
        let bigBytes = Data(repeating: 0x5A, count: 4_194_304)
        let bigBlob = blobsDir.appendingPathComponent("bigblob")
        try bigBytes.write(to: bigBlob)
        let bigHash = try QwenModelManager.sha256Hex(of: bigBlob)
        try? fm.removeItem(at: snapDir.appendingPathComponent("config.json"))
        try fm.createSymbolicLink(at: snapDir.appendingPathComponent("big.bin"), withDestinationURL: bigBlob)
        let busySpec = [QwenModelFileSpec(name: "big.bin", bytes: Int64(bigBytes.count), sha256: bigHash)]
        let busyQwenMgr = QwenModelManager(
            storageDirectory: temporary.appendingPathComponent("qwen-busy-store", isDirectory: true),
            files: busySpec,
            sources: [],
            cacheRootsOverride: [fakeCacheRoot]
        )
        final class AtomicFlag: @unchecked Sendable {
            private let lock = NSLock()
            private var value = false
            func setTrue() { lock.lock(); value = true; lock.unlock() }
            func get() -> Bool { lock.lock(); defer { lock.unlock() }; return value }
        }
        let verifyingFlag = AtomicFlag()
        let importTask = Task {
            try await busyQwenMgr.importFromLocalCache { snap in
                if snap.status == "verifying" { verifyingFlag.setTrue() }
            }
        }
        for _ in 0..<400 where !verifyingFlag.get() {
            await Task.yield()
        }
        var rejectedBusyQwenRemove = false
        do {
            _ = try await busyQwenMgr.removeModel()
        } catch QwenModelError.downloadInProgress {
            rejectedBusyQwenRemove = true
        }
        _ = try await importTask.value
        try require(rejectedBusyQwenRemove, "QwenModelManager.removeModel must reject concurrent active operation with downloadInProgress")
        _ = try await busyQwenMgr.removeModel()

        // SpeakerModelManager must also reject removeModels() when active download/verify is in progress.
        let busySpkMgr = SpeakerModelManager(
            storageDirectory: temporary.appendingPathComponent("spk-busy-store", isDirectory: true),
            files: spkTestSpecs,
            mirrors: [SpeakerDownloadMirror(id: "closed-local", label: "合成不可达镜像", host: "http://127.0.0.1:1")]
        )
        let spkStartedFlag = AtomicFlag()
        let spkDownloadTask = Task {
            try await busySpkMgr.downloadAndInstall { snap in
                if snap.status == "downloading" || snap.status == "verifying" { spkStartedFlag.setTrue() }
            }
        }
        for _ in 0..<400 where !spkStartedFlag.get() {
            await Task.yield()
        }
        var rejectedBusySpkRemove = false
        do {
            _ = try await busySpkMgr.removeModels()
        } catch SpeakerModelError.downloadInProgress {
            rejectedBusySpkRemove = true
        }
        await busySpkMgr.cancelDownload()
        _ = try? await spkDownloadTask.value
        try require(rejectedBusySpkRemove, "SpeakerModelManager.removeModels must reject concurrent active operation with downloadInProgress")

        // Mock NDJSON worker testing priority scheduling (liveRefinement > relisten > fileChunk), backpressure, and shutdown.
        let mockWorker = temporary.appendingPathComponent("mock-qwen-worker.py")
        let firstStartedMarker = temporary.appendingPathComponent("first-started.flag")
        let cancelStartedMarker = temporary.appendingPathComponent("cancel-started.flag")
        let workerScript = """
        #!/usr/bin/env python3
        import json, pathlib, sys, time
        first_marker = pathlib.Path(\(String(reflecting: firstStartedMarker.path)))
        cancel_marker = pathlib.Path(\(String(reflecting: cancelStartedMarker.path)))
        for raw in sys.stdin:
            req = json.loads(raw)
            op = req.get("op")
            if op == "shutdown":
                print(json.dumps({"id": req.get("id"), "ok": True, "status": "shutdown"}), flush=True)
                sys.exit(0)
            hw_list = req.get("hotwords") or []
            hw = ",".join(hw_list)
            if "first" in hw_list:
                first_marker.write_text("1", encoding="utf-8")
                time.sleep(0.55)
            elif "cancel-me" in hw_list:
                cancel_marker.write_text("1", encoding="utf-8")
                time.sleep(0.55)
            else:
                time.sleep(0.03)
            print(json.dumps({"id": req.get("id"), "ok": True, "text": f"{op}:{hw}", "elapsed_ms": 30, "audio_ms": 1000, "peak_memory_mb": 128}), flush=True)
        """
        try Data(workerScript.utf8).write(to: mockWorker)
        _ = Darwin.chmod(mockWorker.path, 0o755)
        let client = QwenASRClient(binaryOverride: mockWorker, modelDirectoryOverride: temporary, idleTimeoutSeconds: 10, maxLiveBacklog: 2)
        // Fire 1 slow first job and wait for worker execution marker so subsequent jobs deterministically queue.
        let firstJob = Task {
            try await client.transcribe(.init(audioURL: audioURL, hotwords: ["first"], priority: .fileChunk))
        }
        for _ in 0..<400 {
            if FileManager.default.fileExists(atPath: firstStartedMarker.path) { break }
            try await Task.sleep(for: .milliseconds(10))
        }
        try require(FileManager.default.fileExists(atPath: firstStartedMarker.path), "first mock worker job started")
        func waitForQueuedCount(_ expected: Int) async throws {
            for _ in 0..<500 {
                if await client.queuedJobCount >= expected { return }
                await Task.yield()
                try await Task.sleep(for: .milliseconds(2))
            }
            let actual = await client.queuedJobCount
            try require(actual >= expected, "expected queuedJobCount >= \(expected), got \(actual)")
        }
        let lowJob = Task {
            try await client.transcribe(.init(audioURL: audioURL, hotwords: ["file"], priority: .fileChunk))
        }
        try await waitForQueuedCount(1)
        let midJob = Task {
            try await client.transcribe(.init(audioURL: audioURL, hotwords: ["relisten"], priority: .relisten))
        }
        try await waitForQueuedCount(2)
        let liveOld = Task {
            try await client.transcribe(.init(audioURL: audioURL, hotwords: ["live1"], priority: .liveRefinement))
        }
        try await waitForQueuedCount(3)
        let liveMid = Task {
            try await client.transcribe(.init(audioURL: audioURL, hotwords: ["live2"], priority: .liveRefinement))
        }
        try await waitForQueuedCount(4)
        // Exceeding maxLiveBacklog=2 deterministically evicts liveOld with skippedBackpressure!
        let liveNew = Task {
            try await client.transcribe(.init(audioURL: audioURL, hotwords: ["live3"], priority: .liveRefinement))
        }
        let rFirst = try await firstJob.value
        try require(rFirst.text == "transcribe:first", "first worker response")
        var evictedOldest = false
        do { _ = try await liveOld.value }
        catch QwenASRError.skippedBackpressure { evictedOldest = true }
        try require(evictedOldest, "live backlog exceeding limit evicts oldest queued live refinement")
        let rLive2 = try await liveMid.value
        let rLive3 = try await liveNew.value
        let rMid = try await midJob.value
        let rLow = try await lowJob.value
        try require(rLive2.text == "transcribe:live2" && rLive3.text == "transcribe:live3"
                    && rMid.text == "transcribe:relisten" && rLow.text == "transcribe:file",
                    "priority queue processes liveRefinement, relisten, and fileChunk without drop")
        // Verify duplicate warmup is coalesced on warm worker and in-flight offline job cancellation terminates promptly.
        try await client.warmup()
        try await client.warmup()
        let cancelTask = Task {
            try await client.transcribe(.init(audioURL: audioURL, hotwords: ["cancel-me"], priority: .fileChunk))
        }
        for _ in 0..<400 {
            if FileManager.default.fileExists(atPath: cancelStartedMarker.path) { break }
            try await Task.sleep(for: .milliseconds(10))
        }
        cancelTask.cancel()
        var cancelledCleanly = false
        do { _ = try await cancelTask.value }
        catch QwenASRError.cancelled { cancelledCleanly = true }
        catch is CancellationError { cancelledCleanly = true }
        try require(cancelledCleanly, "cancelling in-flight offline Qwen job aborts worker promptly")
        await client.shutdown()
        let runningAfterShutdown = await client.isWorkerRunning
        try require(!runningAfterShutdown, "worker exits cleanly on shutdown")

        // Dual-pass utterance finalization, dynamic Apple Pass-1 acronym hotwords, and transcript normalization.
        try require(
            QwenASRClient.shouldFinalizeDualPassUtterance(latestText: "这一句有句号。", elapsed: 1.2, silenceSeconds: 0.39),
            "terminal punctuation fast-cuts at 0.38s real silence"
        )
        try require(
            !QwenASRClient.shouldFinalizeDualPassUtterance(latestText: "传统重化工在当地工业里", elapsed: 1.5, silenceSeconds: 0.52),
            "unpunctuated mid-sentence pause under 0.85s must not chop sentence"
        )
        try require(
            !QwenASRClient.shouldFinalizeDualPassUtterance(latestText: "这里刚停在逗号，", elapsed: 2.0, silenceSeconds: 0.42),
            "comma before 7s breath window must not chop sentence at 0.38s"
        )
        try require(
            QwenASRClient.shouldFinalizeDualPassUtterance(latestText: "没有标点但已经停顿足够久", elapsed: 1.6, silenceSeconds: 0.86),
            "unpunctuated real silence >= 0.85s finalizes utterance"
        )
        try require(
            QwenASRClient.shouldFinalizeDualPassUtterance(latestText: "长句到七秒出现逗号，", elapsed: 7.2, silenceSeconds: 0.20),
            "breath split >= 7s finalizes cleanly on comma + brief silence"
        )
        try require(
            QwenASRClient.shouldFinalizeDualPassUtterance(latestText: "连续快语速无停顿兜底", elapsed: 11.1, silenceSeconds: 0.0),
            "11s hard ceiling flushes continuous speech within ring buffer"
        )

        let mergedHW = QwenASRClient.mergedSegmentHotwords(
            base: ["DeepSeek", "算力调度平台", "cluster"],
            applePass1Text: "我们对比 CLUSTER 平台在 H20、L20 和 BGE-M3 上的 GDP 表现"
        )
        try require(
            Array(mergedHW.prefix(5)) == ["CLUSTER", "H20", "L20", "BGE-M3", "GDP"]
                && mergedHW.contains("算力调度平台")
                && mergedHW.filter({ $0.lowercased() == "cluster" }).count == 1,
            "mergedSegmentHotwords prepends deduplicated Pass-1 acronyms/models without prose leakage: \(mergedHW)"
        )
        let oversizedBase = (1...35).map { "专有术语词条测试编号\($0)" }
        let cappedHW = QwenASRClient.mergedSegmentHotwords(
            base: oversizedBase,
            applePass1Text: "测试 H20 与 L20",
            limit: 40,
            maxUTF8Bytes: 400
        )
        let cappedBytes = cappedHW.joined(separator: "、").utf8.count
        try require(
            cappedBytes <= 400 && cappedHW.first == "H20",
            "mergedSegmentHotwords enforces 400-byte UTF-8 budget (\(cappedBytes) bytes)"
        )

        let normSample = QwenASRClient.normalizeTranscript(
            "部署 A I 集群与 H 二零、L 二十、H 二百、N V L 七二 节点，保留 A Mac、A 二十个节点与 A 一级",
            hotwords: ["H20", "L20", "H200"],
            referenceText: "部署 AI 集群与 NVL72 节点"
        )
        try require(
            normSample == "部署 AI 集群与 H20、L20、H200、NVL72 节点，保留 A Mac、A 二十个节点与 A 一级",
            "normalizeTranscript whitelist-grounded acronym & model normalization mismatch: \(normSample)"
        )
        for untouched in ["Q三四季度", "B 二三线城市", "给 A 二十多人", "第 C 一二节", "OK 一二三四", "对比方案 A B 与选项 B C"] {
            let actual = QwenASRClient.normalizeTranscript(
                untouched,
                hotwords: ["H20", "L20", "H200", "A100", "A20"],
                referenceText: "本场讨论 H20 与 L20 显卡参数"
            )
            try require(
                actual == untouched,
                "normalizeTranscript must never corrupt natural Chinese phrase '\(untouched)', got '\(actual)'"
            )
        }
        let ungroundedModel = QwenASRClient.normalizeTranscript("无热词上下文 H 二零 但有 G P U")
        try require(
            ungroundedModel == "无热词上下文 H 二零 但有 GPU",
            "normalizeTranscript must not convert Chinese numerals without whitelist grounding: \(ungroundedModel)"
        )

        // Mirror header Content-Range / Content-Length expected byte parsing and FileTranscription.cancel() Qwen propagation.
        try require(
            QwenModelManager.parseExpectedTotalBytes(statusCode: 206, headers: ["Content-Range": "bytes 0-0/7188"]) == 7188
                && QwenModelManager.parseExpectedTotalBytes(statusCode: 206, headers: ["content-range": "bytes 100-200/9999"]) == 9999
                && QwenModelManager.parseExpectedTotalBytes(statusCode: 200, headers: ["Content-Length": "7188"]) == 7188
                && QwenModelManager.parseExpectedTotalBytes(statusCode: 200, headers: ["Content-Length": "1024", "Content-Encoding": "gzip"]) == nil,
            "parseExpectedTotalBytes validates identity Content-Range / Content-Length and ignores compressed encodings"
        )
        try? FileManager.default.removeItem(at: cancelStartedMarker)
        let cancelClient = QwenASRClient(binaryOverride: mockWorker, modelDirectoryOverride: temporary, idleTimeoutSeconds: 10, maxLiveBacklog: 2)
        let cancelWorker = FileTranscription(qwenClient: cancelClient, qwenInstalledOverride: true)
        let cancelWorkerTask = Task { @MainActor in
            try await cancelWorker.run(
                url: audioURL,
                meetingID: "m-cancel",
                epoch: "e-cancel",
                speech: .localQwen(hotwords: ["cancel-me"], fallbackToApple: true, revision: 1),
                localWindowMS: 0..<1000
            )
        }
        for _ in 0..<400 {
            if FileManager.default.fileExists(atPath: cancelStartedMarker.path) { break }
            try await Task.sleep(for: .milliseconds(10))
        }
        try require(FileManager.default.fileExists(atPath: cancelStartedMarker.path), "FileTranscription started mock Qwen relisten job")
        await cancelWorker.cancel()
        var workerCancelled = false
        do {
            try await cancelWorkerTask.value
        } catch is CancellationError {
            workerCancelled = true
        } catch QwenASRError.cancelled {
            workerCancelled = true
        }
        try require(workerCancelled, "FileTranscription.cancel() propagates cancellation to active QwenASRClient task")
        await cancelClient.shutdown()

        // Verify QwenASRClient environment sanitization & synchronous exit termination hook.
        let sanitizedEnv = QwenASRClient.makeSanitizedWorkerEnvironment(hostEnvironment: [
            "HOME": "/tmp/synthetic-home",
            "ZSJH_MLX_SHADERS_JSON": "/tmp/shaders.json",
            "UNAPPROVED_HOST_MARKER": "dropped",
            "PATH": "/opt/custom/bin",
        ])
        try require(
            sanitizedEnv["HOME"] == "/tmp/synthetic-home"
                && sanitizedEnv["ZSJH_MLX_SHADERS_JSON"] == "/tmp/shaders.json"
                && sanitizedEnv["UNAPPROVED_HOST_MARKER"] == nil
                && sanitizedEnv["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin",
            "QwenASRClient.makeSanitizedWorkerEnvironment must strip unapproved vars and lock PATH"
        )
        let syncKillClient = QwenASRClient(binaryOverride: mockWorker, modelDirectoryOverride: temporary, idleTimeoutSeconds: 30, maxLiveBacklog: 2)
        try await syncKillClient.warmup(modelDirectory: temporary, timeoutSeconds: 5.0)
        let runningBeforeSyncKill = await syncKillClient.isWorkerRunning
        try require(runningBeforeSyncKill, "Mock Qwen worker must be running after warmup")
        syncKillClient.terminateProcessSynchronously()
        let runningAfterSyncKill = await syncKillClient.isWorkerRunning
        try require(!runningAfterSyncKill, "terminateProcessSynchronously() must synchronously reap running Qwen worker")
        await syncKillClient.shutdown()

        // Ported from AudioCoreTests (PCMConverterTests & RelistenWindowTests) so CI executes them without Xcode XCTest.
        let convInFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 48000, channels: 1, interleaved: false)!
        let convOutFormat = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16000, channels: 1, interleaved: false)!
        let convIn = AVAudioPCMBuffer(pcmFormat: convInFormat, frameCapacity: 48000)!
        convIn.frameLength = 48000
        for index in 0..<48000 { convIn.floatChannelData![0][index] = Float(sin(Double(index) * 2 * .pi * 440 / 48000)) * 0.2 }
        let convOut = try { () -> AVAudioPCMBuffer in
            guard let buf = PCMConverter().convert(convIn, to: convOutFormat) else {
                throw NSError(domain: "AudioCoreSmoke", code: 1, userInfo: [NSLocalizedDescriptionKey: "PCMConverter returned nil"])
            }
            return buf
        }()
        try require(convOut.format.sampleRate == 16000 && convOut.format.channelCount == 1
                    && convOut.frameLength > 15800 && convOut.frameLength <= 16064
                    && (0..<Int(convOut.frameLength)).contains { abs(Int(convOut.int16ChannelData![0][$0])) > 100 },
                    "PCMConverter 48kHz Float32 -> 16kHz Int16 mono conversion failed")

        let relistenDir = temporary.appendingPathComponent("relisten-window", isDirectory: true)
        try FileManager.default.createDirectory(at: relistenDir, withIntermediateDirectories: true)
        let relistenFmt = AVAudioFormat(standardFormatWithSampleRate: 48000, channels: 1)!
        let relistenBuf = AVAudioPCMBuffer(pcmFormat: relistenFmt, frameCapacity: 48000)!
        relistenBuf.frameLength = 48000
        for frame in 0..<48000 { relistenBuf.floatChannelData![0][frame] = (12000..<24000).contains(frame) ? 0.5 : 0 }
        let relistenRec = try CaptureRecording(directory: relistenDir, epoch: "window", source: .system)
        try relistenRec.append(relistenBuf)
        relistenRec.close()
        let relistenRange = CMTimeRange(start: CMTime(value: 1, timescale: 4), duration: CMTime(value: 1, timescale: 4))
        let relistenDecoder = try await FileAudioDecoder.open(AVURLAsset(url: relistenRec.url), range: relistenRange)
        defer { relistenDecoder.cancel() }
        var relistenFrames = 0
        while let samples = try relistenDecoder.nextBuffer() {
            let count = Int(samples.frameLength)
            guard let values = samples.floatChannelData else {
                throw NSError(domain: "AudioCoreSmoke", code: 1, userInfo: [NSLocalizedDescriptionKey: "RelistenWindow missing float samples"])
            }
            try require((0..<count).allSatisfy { abs(values[0][$0] - 0.5) < 0.0001 },
                        "RelistenWindow decoded outside requested interval")
            relistenFrames += count
        }
        try require(relistenFrames == 12000, "RelistenWindow expected 12000 frames, got \(relistenFrames)")

        print("AudioCore smoke: transcript, lifecycle, WAV, Opus-in-M4A, PCMConverter, RelistenWindow, QwenModelManager and QwenASRClient checks passed; no capture or external service used.")
    }
}
