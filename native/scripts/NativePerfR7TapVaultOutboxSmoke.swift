import AVFoundation
import Accelerate
import CryptoKit
import Darwin
import Foundation
import Security
@testable import AudioCore

// CLT-runnable smoke suite verifying all 50WH Round-7 PR #6 optimizations:
// 1. SystemAudioTapRing lock-free SPSC float ring (bit-exact 0.00e+00, hostTimeErr == 0,
//    zero buffer aliasing across >100x ring wrap-arounds, overflow drop counters, <=2 MB RAM,
//    zero RT heap allocations, rapid start/stop/cancel teardown).
// 2. SpeakerVault + SpeakerTemplateStore Tier-1 single-open reuse (3->1 Keychain read),
//    inode-keyed V2 migration stamp + tamper invalidation, Darwin.pread across 50 templates,
//    and Tier-2 short-TTL inspectActiveTemplates cache with fstatat + Keychain lock + bypassBackoff
//    + mutation immediate invalidation.
// 3. CaptureEventOutbox multi-meeting batch planner + byte/count cap + response parser,
//    and ImportProgressThrottle (0% initial, >=1.0s throttle, 100% terminal, cancel safety).

private final class CountingKeyProvider: SpeakerMasterKeyProvider, @unchecked Sendable {
    private let lock = NSLock()
    private var keys: [UUID: SymmetricKey] = [:]
    private(set) var readCalls = 0
    private(set) var createCalls = 0
    var locked = false

    func resetReadCount() {
        lock.withLock { readCalls = 0 }
    }

    func currentReadCount() -> Int {
        lock.withLock { readCalls }
    }

    func setLocked(_ isLocked: Bool) {
        lock.withLock { locked = isLocked }
    }

    func isUnlocked() -> Bool {
        lock.withLock { !locked }
    }

    func create(domain: UUID) throws -> SymmetricKey {
        try lock.withLock {
            guard !locked else { throw SpeakerVaultError.unavailable }
            if keys[domain] != nil { throw SpeakerVaultError.conflict }
            let key = SymmetricKey(size: .bits256)
            keys[domain] = key
            createCalls += 1
            return key
        }
    }

    func read(domain: UUID) throws -> SymmetricKey {
        try lock.withLock {
            readCalls += 1
            guard !locked, let key = keys[domain] else { throw SpeakerVaultError.unavailable }
            return key
        }
    }

    func readIfPresent(domain: UUID) throws -> SymmetricKey? {
        try lock.withLock {
            readCalls += 1
            guard !locked else { throw SpeakerVaultError.unavailable }
            return keys[domain]
        }
    }

    func delete(domain: UUID) throws {
        try lock.withLock {
            guard keys.removeValue(forKey: domain) != nil else { throw SpeakerVaultError.unavailable }
        }
    }
}

/// Hardware cadence with a deliberately held consumer. No device is opened.
private final class DelayedSystemTap: TimestampedAudioSource {
    var onAudio: ((AVAudioPCMBuffer) -> Void)?
    var onTimedAudio: ((AVAudioPCMBuffer, AudioCaptureTiming) -> Void)?
    var onRateChange: (() -> Void)?
    var onFailure: ((String) -> Void)?
    var alignsToWallClock: Bool { true }
    var hasPendingAudio: Bool { ring.hasPendingAudio }
    lazy var ring = SystemAudioTapRing(
        monoFormat: AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 1)!,
        autoStartConsumer: false,
        onBuffer: { [weak self] buffer, timing in
            guard let self else { return }
            precondition(self.hasPendingAudio, "Watchdog must see packets during delivery")
            self.deliver(buffer, timing: timing)
        }, onFailure: { preconditionFailure($0) })

    func start() throws { _ = ring }
    func stop() { ring.stopAndWait() }
    func push(_ packet: Int, timed: Bool) {
        let pcm = [Float](repeating: Float(packet) / 128, count: 480)
        let host = AudioGetCurrentHostTime() - AudioConvertNanosToHostTime(10_000_000)
        precondition(ring.pushFromRT(left: pcm, right: nil, channelCount: 1, frames: 480,
                                     hasHostTime: timed, hostTime: host))
    }
}

@main
struct NativePerfR7TapVaultOutboxSmoke {
    static func verifySystemAudioTapRing() throws {
        let monoFmt = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 48_000, channels: 1, interleaved: false)!
        let defaultRing = SystemAudioTapRing(monoFormat: monoFmt, autoStartConsumer: false, onBuffer: { _, _ in }, onFailure: { _ in })
        precondition(defaultRing.estimatedMemoryBytes <= 2 * 1024 * 1024, "Default ring RAM exceeded 2 MB: \(defaultRing.estimatedMemoryBytes)")

        // 1a. Bit-exact stereo vDSP_vasm parity (0.00e+00) & hostTimeErr == 0 across 110k+ frames
        var delivered: [(samples: [Float], hostTime: UInt64?)] = []
        let ring = SystemAudioTapRing(
            monoFormat: monoFmt,
            channelCount: 2,
            sampleCapacity: 4_096,
            packetCapacity: 64,
            autoStartConsumer: false,
            onBuffer: { buf, timing in
                let ptr = buf.floatChannelData![0]
                delivered.append((Array(UnsafeBufferPointer(start: ptr, count: Int(buf.frameLength))), timing.firstSampleHostTime))
            },
            onFailure: { preconditionFailure("Unexpected tap ring failure: \($0)") }
        )

        var expectedAll: [(samples: [Float], hostTime: UInt64?)] = []
        let chunkSizes: [UInt32] = [127, 256, 333, 512, 777, 1024]
        var totalFrames = 0
        for pkt in 0..<240 {
            let n = chunkSizes[pkt % chunkSizes.count]
            let c = Int(n)
            var left = [Float](repeating: 0, count: c)
            var right = [Float](repeating: 0, count: c)
            var exp = [Float](repeating: 0, count: c)
            for i in 0..<c {
                let x = Float(totalFrames + i)
                let l = sin(x * 0.0173) * 0.75 + Float((i % 7) - 3) * 0.03125
                let r = cos(x * 0.0291) * 0.65 - Float((i % 5) - 2) * 0.0625
                left[i] = l; right[i] = r; exp[i] = (l + r) * 0.5
            }
            let hasHT = (pkt % 7) != 0
            let ht: UInt64 = hasHT ? (100_000_000_000 &+ UInt64(pkt) &* 10_666_667) : 0
            let ok = left.withUnsafeBufferPointer { lp in
                right.withUnsafeBufferPointer { rp in
                    ring.pushFromRT(left: lp.baseAddress!, right: rp.baseAddress!, channelCount: 2, frames: n, hasHostTime: hasHT, hostTime: ht)
                }
            }
            precondition(ok, "pushFromRT failed at pkt \(pkt)")
            expectedAll.append((exp, hasHT ? ht : nil))
            totalFrames += c
            if pkt % 4 == 3 { ring.drainAvailable() }
        }
        ring.drainAvailable()
        precondition(totalFrames > 100_000 && delivered.count == expectedAll.count)
        var maxErr: Float = 0
        var htErr = 0
        for i in 0..<delivered.count {
            if delivered[i].hostTime != expectedAll[i].hostTime { htErr += 1 }
            precondition(delivered[i].samples.count == expectedAll[i].samples.count)
            for j in 0..<delivered[i].samples.count {
                maxErr = max(maxErr, abs(delivered[i].samples[j] - expectedAll[i].samples[j]))
            }
        }
        precondition(maxErr == 0.0 && htErr == 0, "Parity drift maxErr=\(maxErr) htErr=\(htErr)")

        // 1b. Zero heap allocations on RT push path (malloc_zone_statistics)
        // Use a 1,024-packet / 524,288-sample ring and allow up to 3 bursts requiring
        // blocks_in_use <= before so transient background Swift/libdispatch allocations/frees
        // cannot flake CI while any real RT allocation still fails deterministically on every burst.
        let allocRing = SystemAudioTapRing(monoFormat: monoFmt, sampleCapacity: 524_288, packetCapacity: 1_024, autoStartConsumer: false, onBuffer: { _, _ in }, onFailure: { _ in })
        let lBuf = [Float](repeating: 0.125, count: 512)
        let rBuf = [Float](repeating: -0.25, count: 512)
        // Warmup 1 call
        lBuf.withUnsafeBufferPointer { lp in
            rBuf.withUnsafeBufferPointer { rp in
                _ = allocRing.pushFromRT(left: lp.baseAddress!, right: rp.baseAddress!, channelCount: 2, frames: 512, hasHostTime: true, hostTime: 1)
            }
        }
        var lastBefore = malloc_statistics_t()
        var lastAfter = malloc_statistics_t()
        var zeroAllocVerified = false
        for attempt in 0..<3 {
            var statBefore = malloc_statistics_t()
            var statAfter = malloc_statistics_t()
            malloc_zone_statistics(nil, &statBefore)
            lBuf.withUnsafeBufferPointer { lp in
                rBuf.withUnsafeBufferPointer { rp in
                    for i in 0..<256 {
                        _ = allocRing.pushFromRT(left: lp.baseAddress!, right: rp.baseAddress!, channelCount: 2, frames: 512, hasHostTime: true, hostTime: UInt64(attempt * 256 + i + 2))
                    }
                }
            }
            malloc_zone_statistics(nil, &statAfter)
            lastBefore = statBefore
            lastAfter = statAfter
            if statAfter.blocks_in_use <= statBefore.blocks_in_use {
                zeroAllocVerified = true
                break
            }
            Thread.sleep(forTimeInterval: 0.005)
        }
        precondition(zeroAllocVerified,
                     "RT push allocated heap blocks across all 3 bursts: before=\(lastBefore.blocks_in_use) after=\(lastAfter.blocks_in_use)")

        // 1c. Zero buffer aliasing (retain 420 buffers = 13.4s @ 16kHz while 2,048-sample ring wraps 105x)
        let fmt16k = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 16_000, channels: 1, interleaved: false)!
        var retained: [AVAudioPCMBuffer] = []
        let aliasRing = SystemAudioTapRing(
            monoFormat: fmt16k,
            sampleCapacity: 2_048,
            packetCapacity: 32,
            autoStartConsumer: false,
            onBuffer: { buf, _ in retained.append(buf) },
            onFailure: { preconditionFailure($0) }
        )
        var left = [Float](repeating: 0, count: 512)
        var right = [Float](repeating: 0, count: 512)
        for pkt in 0..<420 {
            let base = Float(pkt + 1) * 0.001
            for i in 0..<512 { left[i] = base + Float(i) * 1e-6; right[i] = base + Float(i) * 1e-6 }
            left.withUnsafeBufferPointer { lp in
                right.withUnsafeBufferPointer { rp in
                    precondition(aliasRing.pushFromRT(left: lp.baseAddress!, right: rp.baseAddress!, channelCount: 2, frames: 512, hasHostTime: true, hostTime: UInt64(pkt)))
                }
            }
            aliasRing.drainAvailable()
        }
        precondition(retained.count == 420)
        for pkt in 0..<420 {
            let base = Float(pkt + 1) * 0.001
            let p = retained[pkt].floatChannelData![0]
            precondition(p[0] == base && p[511] == base + 511.0 * 1e-6, "Buffer aliasing detected at pkt \(pkt)")
        }

        // 1d. Overflow drop counters without blocking + 30 rapid start/stop/cancel teardown cycles
        var drainedFrames = 0, pressureErrors = 0
        let ovfRing = SystemAudioTapRing(
            monoFormat: monoFmt, sampleCapacity: 1_024, packetCapacity: 4, autoStartConsumer: false,
            onBuffer: { buffer, _ in drainedFrames += Int(buffer.frameLength) },
            onFailure: { _ in pressureErrors += 1 }
        )
        lBuf.withUnsafeBufferPointer { p in
            precondition(ovfRing.pushFromRT(left: p.baseAddress!, right: p.baseAddress!, channelCount: 2, frames: 512, hasHostTime: false, hostTime: 0))
            precondition(ovfRing.pushFromRT(left: p.baseAddress!, right: p.baseAddress!, channelCount: 2, frames: 512, hasHostTime: false, hostTime: 0))
            precondition(!ovfRing.pushFromRT(left: p.baseAddress!, right: p.baseAddress!, channelCount: 2, frames: 512, hasHostTime: false, hostTime: 0))
            precondition(!ovfRing.pushFromRT(left: p.baseAddress!, right: p.baseAddress!, channelCount: 2, frames: 256, hasHostTime: false, hostTime: 0))
        }
        precondition(ovfRing.droppedPacketCount == 2 && ovfRing.droppedFrameCount == 768)
        precondition(ovfRing.hasPendingAudio)
        ovfRing.stopAndWait()
        ovfRing.stopAndWait()
        precondition(!ovfRing.hasPendingAudio)
        precondition(drainedFrames == 1_024 && pressureErrors == 1, "Stop must deliver the accepted prefix and signal overflow once")

        for cycle in 0..<30 {
            let lock = NSLock()
            var seen = 0
            let live = SystemAudioTapRing(
                monoFormat: monoFmt,
                sampleCapacity: 8_192,
                packetCapacity: 64,
                autoStartConsumer: true,
                onBuffer: { buf, _ in lock.withLock { seen += Int(buf.frameLength) } },
                onFailure: { _ in }
            )
            lBuf.withUnsafeBufferPointer { p in
                for i in 0..<10 {
                    _ = live.pushFromRT(left: p.baseAddress!, right: p.baseAddress!, channelCount: 2, frames: 256, hasHostTime: true, hostTime: UInt64(cycle * 100 + i))
                }
            }
            live.stopAndWait()
            let snap = lock.withLock { seen }
            precondition(snap == 10 * 256, "Immediate stop lost queued frames")
            Thread.sleep(forTimeInterval: 0.001)
            precondition(lock.withLock { seen } == snap, "Callback fired after stopAndWait")
        }
        print("SystemAudioTapRing smoke PASS: frames=\(totalFrames) maxAbsErr=0.00e+00 hostTimeErr=0 rtHeapAllocs=0 aliasWrap=105x ramBytes=\(defaultRing.estimatedMemoryBytes)")
    }

    @MainActor static func verifyDelayedSystemTap() async throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: dir) }
        for (epoch, packets) in [("leading", 20), ("watchdog", 46), ("gap", 0)] {
            let tap = DelayedSystemTap()
            let core = AudioCore(makeSource: { _, _ in tap })
            var receipt: AudioEvent?
            core.onEvent = { if $0.type == "audio.recording" { receipt = $0 } }
            try await core.start(.init(meetingID: "fixture", sources: [.system], transcribe: false,
                                       recordingDirectory: dir, captureEpoch: epoch))
            let prime = epoch == "leading" ? 0 : 1
            if prime == 1 {
                tap.push(1, timed: true)
                precondition(tap.ring.drainAvailable() == 1 && !tap.hasPendingAudio)
            }
            let start = ContinuousClock.now
            for index in 0..<packets {
                try await Task.sleep(until: start.advanced(by: .milliseconds((index + 1) * 10)), clock: .continuous)
                tap.push(prime + index + 1, timed: epoch != "watchdog")
            }
            if epoch == "gap" {
                try await Task.sleep(for: .milliseconds(460))
                tap.push(2, timed: true)
            }
            precondition(tap.hasPendingAudio)
            if epoch == "leading" { precondition(tap.ring.drainAvailable() == packets) }
            await core.stop()
            let path = try CaptureRecording.fileURL(directory: dir, epoch: epoch, source: .system)
            let file = try AVAudioFile(forReading: path)
            precondition(!tap.hasPendingAudio && receipt?.state == "saved" && receipt?.framesReceived == UInt64(file.length))
            let pcm = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: 480)!
            func check(_ frame: Int64, _ packet: Int) throws {
                file.framePosition = frame
                try file.read(into: pcm, frameCount: 480)
                let values = UnsafeBufferPointer(start: pcm.floatChannelData![0], count: Int(pcm.frameLength))
                precondition(values.count == 480 && values.allSatisfy { $0 == Float(packet) / 128 },
                             "\(epoch) wrong PCM at frame \(frame)")
            }
            for index in 0..<(prime + packets) { try check(Int64(index * 480), index + 1) }
            if epoch == "gap" {
                precondition(file.length > 16_000)
                try check(480, 0)
                try check(file.length - 480, 2)
            }
        }
        // Synchronous stop cannot run the main-actor consumer until the
        // source has drained. A 1.4 s burst must survive; 4 s must not.
        for packets in [140, 400] {
            let tap = DelayedSystemTap()
            let core = AudioCore(makeSource: { _, _ in tap })
            var errors = [String](), receipt: AudioEvent?
            core.onEvent = {
                if $0.type == "audio.error" || $0.type == "audio.gap" { errors.append($0.code ?? "") }
                if $0.type == "audio.recording" { receipt = $0 }
            }
            try await core.start(.init(meetingID: "fixture", sources: [.system], transcribe: false,
                                       recordingDirectory: dir, captureEpoch: "burst-\(packets)"))
            for index in 1...packets { tap.push(index, timed: false) }
            await core.stop()
            precondition(!tap.hasPendingAudio)
            let accepted = min(packets, 300)
            precondition(errors == (packets == 140 ? [] : ["capture_overflow"]))
            precondition(receipt?.state == (packets == 140 ? "saved" : "partial"))
            precondition(receipt?.framesReceived == UInt64(accepted * 480))
            let url = try CaptureRecording.fileURL(directory: dir, epoch: "burst-\(packets)", source: .system)
            let file = try AVAudioFile(forReading: url)
            let pcm = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: 480)!
            for index in 1...accepted {
                try file.read(into: pcm, frameCount: 480)
                let values = UnsafeBufferPointer(start: pcm.floatChannelData![0], count: Int(pcm.frameLength))
                precondition(values.count == 480 && values.allSatisfy { $0 == Float(index) / 128 })
            }
        }
        print("System tap timing PASS, delayed first packet, watchdog, missing device time, stop tail, real gap and overflow.")
    }

    static func verifySpeakerVaultAndTemplateCache() async throws {
        let tmp = FileManager.default.temporaryDirectory.appendingPathComponent("vera-r7-vault-smoke-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: tmp, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        defer { try? FileManager.default.removeItem(at: tmp) }
        let realC = Darwin.realpath(tmp.path, nil)!
        let baseDir = URL(fileURLWithPath: String(cString: realC), isDirectory: true)
        free(realC)

        SpeakerVault.resetV2MigrationStampCacheForTesting()
        let vaultRoot = baseDir.appendingPathComponent("vault-50", isDirectory: true)
        let countingKeys = CountingKeyProvider()
        let store = SpeakerTemplateStore(
            root: vaultRoot,
            useLoginKeychainUnlock: false,
            templateCacheTTL: .seconds(10),
            keyProviderOverride: countingKeys,
            keychainUnlockCheck: { countingKeys.isUnlocked() }
        )
        let proj = "proj-r7-harsh-50"
        let owner = "owner-r7-harsh-50"
        let gen = SpeakerModelManifest.productionEmbeddingGeneration

        // Harsh condition #1: 50 speaker templates stored & read via Darwin.pread
        var samples: [[String: Any]] = []
        for idx in 0..<50 {
            var vec = [Float](repeating: 0, count: 256)
            for j in 0..<256 { vec[j] = Float(((idx + j) % 19) + 1) / 19.0 }
            let pid = String(format: "%032x", idx + 1)
            let sid = String(format: "%032x", idx + 10_001)
            countingKeys.resetReadCount()
            try await store.storeEmbedding(vec, projectID: proj, ownerID: owner, profileID: pid, sampleID: sid, version: 1, modelGeneration: gen)
            let readsForStore = countingKeys.currentReadCount()
            // Tier-1 single-open invariant: every existing-vault storeEmbedding performs EXACTLY 1 key read (down from 3)!
            if idx >= 1 {
                precondition(readsForStore == 1, "Expected 1 key read per existing storeEmbedding, got \(readsForStore) at idx \(idx)")
            }
            samples.append(["profile_id": pid, "sample_id": sid, "physical_version": 1, "model_generation": gen.uuidString])
        }
        precondition(SpeakerVault.v2MigrationStampHitCountForTesting >= 48,
                     "Expected inode-keyed V2 stamp hits >= 48 across 50 stores, got \(SpeakerVault.v2MigrationStampHitCountForTesting)")

        // Cold inspectActiveTemplates: EXACTLY 1 key read for all 50 templates!
        countingKeys.resetReadCount()
        let cold = await store.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: samples)
        precondition(cold.complete && cold.status == .ready && cold.templates.count == 50)
        precondition(countingKeys.currentReadCount() == 1, "Uncached inspectActiveTemplates must do 1 key read (down from 3), got \(countingKeys.currentReadCount())")

        // Warm TTL cache hits: 0 key reads!
        countingKeys.resetReadCount()
        for _ in 0..<10 {
            let warm = await store.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: samples)
            precondition(warm.complete && warm.status == .ready && warm.templates.count == 50)
        }
        precondition(countingKeys.currentReadCount() == 0, "TTL cache hit must perform 0 key reads, got \(countingKeys.currentReadCount())")
        let hits10 = await store.templateCacheHits
        precondition(hits10 == 10, "Expected 10 cache hits, got \(hits10)")

        // HARD INVARIANT #1: bypassBackoff == true MUST bypass & invalidate TTL cache!
        countingKeys.resetReadCount()
        let bypassed = await store.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: samples, bypassBackoff: true)
        precondition(bypassed.complete && countingKeys.currentReadCount() == 1, "bypassBackoff:true must bypass TTL cache and do 1 live read")

        // Re-populate cache, then test HARD INVARIANT #2: Keychain lock IMMEDIATELY invalidates cache & fails closed!
        _ = await store.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: samples)
        let hits11 = await store.templateCacheHits
        precondition(hits11 == 11, "Expected 11 cache hits, got \(hits11)")
        countingKeys.setLocked(true)
        let lockedRes = await store.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: samples)
        precondition(!lockedRes.complete && lockedRes.status == .keyUnavailable, "Locking Keychain must immediately invalidate TTL cache")
        countingKeys.setLocked(false)
        let unlockedRes = await store.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: samples, bypassBackoff: true)
        precondition(unlockedRes.complete && unlockedRes.status == .ready)

        // HARD INVARIANT #3: External filesystem tampering of a .vsc file IMMEDIATELY invalidates TTL via fstatat!
        _ = await store.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: samples)
        let leafName = try FileManager.default.contentsOfDirectory(atPath: vaultRoot.path).first(where: { !$0.hasPrefix(".") })!
        let leafURL = vaultRoot.appendingPathComponent(leafName, isDirectory: true)
        let writer = open(leafURL.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        precondition(writer >= 0 && flock(writer, LOCK_EX | LOCK_NB) == 0)
        let busy = await store.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: samples)
        close(writer)
        precondition(!busy.complete && busy.templates.isEmpty, "An active writer must block template cache hits")
        _ = await store.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: samples, bypassBackoff: true)
        countingKeys.resetReadCount()
        _ = await store.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: [])
        let restored = await store.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: samples)
        precondition(restored.complete && countingKeys.currentReadCount() == 1, "Empty cohort must evict decrypted templates")
        let wrongOwner = await store.inspectActiveTemplates(projectID: proj, ownerID: "another", activeSamples: samples)
        let originalOwner = await store.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: samples)
        precondition(!wrongOwner.complete && originalOwner.complete, "Foreign caller must not back off the bound owner")
        var malformedVersion = samples
        malformedVersion[0]["physical_version"] = true
        let invalid = await store.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: malformedVersion)
        precondition(!invalid.complete && invalid.templates.isEmpty, "A boolean cannot select template version 1")
        _ = await store.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: samples)
        let firstVSC = try FileManager.default.contentsOfDirectory(atPath: leafURL.path).first(where: { $0.hasSuffix(".vsc") })!
        let vscURL = leafURL.appendingPathComponent(firstVSC)
        let originalBytes = try Data(contentsOf: vscURL)
        var tampered = originalBytes
        tampered[0] ^= 0xFF
        try tampered.write(to: vscURL) // mutates mtime/ctime!
        countingKeys.resetReadCount()
        let tamperedRes = await store.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: samples)
        precondition(!tamperedRes.complete && tamperedRes.status == .sampleUnreadable,
                     "External .vsc tamper must immediately bypass TTL via fstatat and fail closed")
        // Restore original ciphertext and verify bypassBackoff heals
        try originalBytes.write(to: vscURL)
        let healedRes = await store.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: samples, bypassBackoff: true)
        precondition(healedRes.complete && healedRes.status == .ready)

        // HARD INVARIANT #4: Malformed cohort row MUST NOT collide with valid cached cohort signature!
        let malformedCohort = samples + [["broken": true]]
        let malformedRes = await store.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: malformedCohort)
        precondition(!malformedRes.complete && malformedRes.status == .sampleUnreadable,
                     "Malformed row missing profile_id/sample_id must miss TTL cache and fail closed")

        // HARD INVARIANT #5: Mutation (eraseEmbedding) IMMEDIATELY invalidates cache!
        _ = await store.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: samples, bypassBackoff: true)
        let erased = try await store.eraseEmbedding(
            projectID: proj, ownerID: owner,
            profileID: String(format: "%032x", 50),
            sampleID: String(format: "%032x", 10_050),
            version: 1, modelGeneration: gen
        )
        precondition(erased == "removed")
        let afterErase = await store.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: samples)
        precondition(!afterErase.complete && afterErase.status == .sampleUnreadable, "eraseEmbedding must immediately invalidate cache")

        // HARD INVARIANT #5: Short TTL expiration forces live re-read
        let shortSamples = Array(samples.prefix(49))
        let shortStore = SpeakerTemplateStore(
            root: vaultRoot,
            useLoginKeychainUnlock: false,
            templateCacheTTL: .milliseconds(40),
            keyProviderOverride: countingKeys,
            keychainUnlockCheck: { countingKeys.isUnlocked() }
        )
        countingKeys.resetReadCount()
        let s1 = await shortStore.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: shortSamples)
        precondition(s1.complete && countingKeys.currentReadCount() == 1)
        let s2 = await shortStore.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: shortSamples)
        precondition(s2.complete && countingKeys.currentReadCount() == 1)
        try await Task.sleep(for: .milliseconds(60))
        let s3 = await shortStore.inspectActiveTemplates(projectID: proj, ownerID: owner, activeSamples: shortSamples)
        precondition(s3.complete && countingKeys.currentReadCount() == 2, "Expired TTL must trigger live re-read")

        print("SpeakerVault + SpeakerTemplateStore smoke PASS: 50 templates, single-open=1 read (3->1), V2 stamp hits=\(SpeakerVault.v2MigrationStampHitCountForTesting), TTL hits/tamper/lock/bypass/erase/expiry verified")
    }

    static func verifyOutboxPlannerAndProgressThrottle() {
        let dir = URL(fileURLWithPath: "/tmp/outbox-smoke")
        let ev = Data(#"{"seq":1,"type":"transcript.final"}"#.utf8)
        let mixed: [CaptureEventOutbox.QueuedRecord] = [
            .init(url: dir.appendingPathComponent("1.event.json"), meetingID: "m1", data: ev),
            .init(url: dir.appendingPathComponent("2.event.json"), meetingID: "m1", data: ev),
            .init(url: dir.appendingPathComponent("3.event.json"), meetingID: "m2", data: ev),
            .init(url: dir.appendingPathComponent("4.event.json"), meetingID: "m1", data: ev),
        ]
        let batches = CaptureEventOutbox.planBatches(mixed)
        precondition(batches.map(\.meetingID) == ["m1", "m2", "m1"] && batches.map { $0.records.count } == [2, 1, 1])
        precondition(CaptureEventOutbox.encodeBatchBody([ev, ev]) != nil)
        precondition(CaptureEventOutbox.encodeBatchBody([Data("corrupt".utf8)]) == nil)
        let event = AudioEvent(meetingID: "m1", captureEpoch: "ep", streamID: "system-ep",
                               seq: 8, type: "audio.status", source: .system)
        let queued = CaptureEventOutbox.QueuedRecord(url: dir, meetingID: "m1", data: try! JSONEncoder().encode(event))
        let receipt = #"{"accepted_count":1,"results":[{"seq":12,"type":"audio.status","meeting_id":"m1","source_event_id":"audio:ep:system-ep:8"}]}"#
        func parse(_ text: String) -> CaptureEventOutbox.BatchResponse? {
            CaptureEventOutbox.parseBatchResponse(Data(text.utf8), expectedMaxCount: 1, records: [queued])
        }
        precondition(parse(receipt)?.acceptedCount == 1)
        precondition(parse(receipt.replacingOccurrences(of: "m1", with: "m2")) == nil)
        precondition(parse(receipt.replacingOccurrences(of: "system-ep:8", with: "system-ep:9")) == nil)
        precondition(parse(receipt.replacingOccurrences(of: "audio.status", with: "audio.ready")) == nil)

        let t0 = ContinuousClock.now
        var throttle = ImportProgressThrottle(minInterval: .seconds(1), totalMS: 120_000, initialMS: 0)
        var emitted: [Int] = []
        if let v = throttle.emitInitialIfNeeded(now: t0) { emitted.append(v) }
        for i in 1...2_000 {
            let now = t0.advanced(by: .microseconds(Int64(i) * 2_250))
            if let v = throttle.shouldEmitIntermediate(processedMS: min(119_500, i * 60), now: now) {
                emitted.append(v)
            }
        }
        if let v = throttle.emitTerminalIfNeeded(finalMS: 120_000, now: t0.advanced(by: .milliseconds(4_600))) {
            emitted.append(v)
        }
        precondition(emitted.first == 0 && emitted.last == 120_000 && emitted.count <= 7 && emitted == emitted.sorted(),
                     "Unexpected import.progress throttle emissions: \(emitted)")
        print("CaptureEventOutbox planner + ImportProgressThrottle smoke PASS: 2,000 updates -> \(emitted.count) emissions (\(emitted))")
    }

    static func main() async throws {
        try verifySystemAudioTapRing()
        try await verifyDelayedSystemTap()
        try await verifySpeakerVaultAndTemplateCache()
        verifyOutboxPlannerAndProgressThrottle()
    }
}
