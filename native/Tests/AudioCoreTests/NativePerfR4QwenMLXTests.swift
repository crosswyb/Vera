import Darwin
import Foundation
import XCTest
@testable import AudioCore

final class NativePerfR4QwenMLXTests: XCTestCase {
    private func referenceAppend(
        storage: inout [Int16],
        writeCursor: inout Int,
        totalSamples: inout Int,
        capacity: Int,
        samples: [Int16]
    ) {
        guard !samples.isEmpty else { return }
        if storage.count != capacity {
            storage = Array(repeating: 0, count: capacity)
            writeCursor = 0
            totalSamples = 0
        }
        if samples.count >= capacity {
            for (idx, s) in samples.suffix(capacity).enumerated() {
                storage[idx] = s
            }
            writeCursor = 0
            totalSamples += samples.count
            return
        }
        let firstCount = min(samples.count, capacity - writeCursor)
        for i in 0..<firstCount {
            storage[writeCursor + i] = samples[i]
        }
        let secondCount = samples.count - firstCount
        if secondCount > 0 {
            for i in 0..<secondCount {
                storage[i] = samples[firstCount + i]
            }
        }
        writeCursor = (writeCursor + samples.count) % capacity
        totalSamples += samples.count
    }

    private func referenceSlice(
        storage: [Int16],
        writeCursor: Int,
        totalSamples: Int,
        capacity: Int,
        startSample: Int,
        endSample: Int
    ) -> [Int16]? {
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

    func testQwenRingBuffer16kMemcpyZeroErrorAcrossWraparoundTruncationAndOversizedBlocks() {
        let rate = 100
        let seconds = 10 // capacity = 1000
        var ring = QwenRingBuffer16k(seconds: seconds, rate: rate)
        let cap = ring.capacity
        XCTAssertEqual(cap, 1000)

        var refStorage: [Int16] = []
        var refCursor = 0
        var refTotal = 0

        // Empty append must be a clean no-op
        ring.append([])
        XCTAssertEqual(ring.totalSamples, 0)
        XCTAssertNil(ring.slice(startSample: 0, endSample: 10))

        // Deterministic sequence of tricky block sizes:
        // partial, wrap-exact, wrap-across, single-sample, exact-capacity, oversized (2.5x capacity)
        let chunkSizes = [1, 37, 662, 300, 1, 999, 513, 1000, 17, 2543, 400, 750, 1000, 128]
        var seq: Int32 = 1
        for size in chunkSizes {
            var block = [Int16](repeating: 0, count: size)
            for i in 0..<size {
                block[i] = Int16(truncatingIfNeeded: (seq &* 31 &+ Int32(i)) ^ 0x2A55)
                seq &+= 1
            }
            ring.append(block)
            referenceAppend(
                storage: &refStorage,
                writeCursor: &refCursor,
                totalSamples: &refTotal,
                capacity: cap,
                samples: block
            )
            XCTAssertEqual(ring.totalSamples, refTotal)

            let earliest = max(0, refTotal - cap)
            let probes: [(Int, Int)] = [
                (earliest, refTotal),
                (earliest - 50, refTotal + 50),
                (earliest + 1, max(earliest + 1, refTotal - 1)),
                (max(earliest, refTotal - 250), refTotal),
                (earliest, min(refTotal, earliest + 123)),
                (refTotal, refTotal + 10),
                (0, earliest),
            ]
            for (s, e) in probes {
                let got = ring.slice(startSample: s, endSample: e)
                let exp = referenceSlice(
                    storage: refStorage,
                    writeCursor: refCursor,
                    totalSamples: refTotal,
                    capacity: cap,
                    startSample: s,
                    endSample: e
                )
                XCTAssertEqual(got, exp, "Slice mismatch after size=\(size) range=\(s)..<\(e)")
            }
        }

        // Reset + reuse
        ring.reset()
        XCTAssertEqual(ring.totalSamples, 0)
        XCTAssertNil(ring.slice(startSample: 0, endSample: 100))
        let fresh = (0..<250).map { Int16($0 - 125) }
        ring.append(fresh)
        XCTAssertEqual(ring.totalSamples, 250)
        XCTAssertEqual(ring.slice(startSample: 0, endSample: 250), fresh)
    }

    func testQwenRingBuffer16kHighConcurrencyMultiFrameStress() async {
        final class LockedRing: @unchecked Sendable {
            private let lock = NSLock()
            private var ring = QwenRingBuffer16k(seconds: 45, rate: SpeechPCM.rate)
            private var expectedCount = 0

            func append(_ block: [Int16]) {
                lock.lock()
                ring.append(block)
                expectedCount += block.count
                lock.unlock()
            }

            func snapshot() -> (total: Int, expected: Int, tail: [Int16]?) {
                lock.lock()
                defer { lock.unlock() }
                let total = ring.totalSamples
                let tail = ring.slice(startSample: max(0, total - 1600), endSample: total)
                return (total, expectedCount, tail)
            }
        }

        let shared = LockedRing()
        let workers = 8
        let chunksPerWorker = 120
        let frameSize = 1600 // 100ms @ 16kHz -> total 1,536,000 samples (>2x 45s capacity)

        await withTaskGroup(of: Void.self) { group in
            for w in 0..<workers {
                group.addTask {
                    let payload = [Int16](repeating: Int16(w + 1), count: frameSize)
                    for _ in 0..<chunksPerWorker {
                        shared.append(payload)
                    }
                }
            }
        }

        let snap = shared.snapshot()
        XCTAssertEqual(snap.total, workers * chunksPerWorker * frameSize)
        XCTAssertEqual(snap.total, snap.expected)
        XCTAssertEqual(snap.tail?.count, 1600)
    }

    func testQwenTempWAVStrict0600NonOverwriteSymlinkErrorAndCancellationCleanup() async throws {
        let fm = FileManager.default
        let samples: [Int16] = (0..<1600).map { Int16(($0 * 131) % 32000 - 16000) }
        let expectedWAV = SpeechPCM.wav(samples)

        // 1. Strict 0600 permission, byte-exact WAV content, deterministic cleanup
        var capturedURL: URL?
        let (mode, bytes) = try await QwenTempWAV.withTempWAV(samples) { wavURL -> (Int, Data) in
            capturedURL = wavURL
            let attrs = try fm.attributesOfItem(atPath: wavURL.path)
            let perm = (attrs[.posixPermissions] as? NSNumber)?.intValue ?? 0
            let data = try Data(contentsOf: wavURL)
            return (perm, data)
        }
        XCTAssertEqual(mode & 0o777, 0o600)
        XCTAssertEqual(bytes, expectedWAV)
        XCTAssertNotNil(capturedURL)
        if let url = capturedURL {
            XCTAssertFalse(fm.fileExists(atPath: url.path), "Temp WAV must be cleaned up on normal return")
            let dirAttrs = try fm.attributesOfItem(atPath: url.deletingLastPathComponent().path)
            let dirPerm = (dirAttrs[.posixPermissions] as? NSNumber)?.intValue ?? 0
            XCTAssertEqual(dirPerm & 0o777, 0o700)
        }

        // 2. O_EXCL non-overwrite & O_NOFOLLOW symlink rejection
        let sandbox = fm.temporaryDirectory.appendingPathComponent("qwen-wav-r4-\(UUID().uuidString)", isDirectory: true)
        try fm.createDirectory(at: sandbox, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        defer { try? fm.removeItem(at: sandbox) }

        let existing = sandbox.appendingPathComponent("existing.wav")
        let sentinel = Data("sentinel-do-not-overwrite".utf8)
        try QwenTempWAV.writeExclusive0600(sentinel, to: existing)
        do {
            try QwenTempWAV.writeExclusive0600(expectedWAV, to: existing)
            XCTFail("writeExclusive0600 must refuse to overwrite an existing file")
        } catch let err as POSIXError {
            XCTAssertEqual(err.code, .EEXIST)
        }
        XCTAssertEqual(try Data(contentsOf: existing), sentinel, "Existing file must remain unmodified after EEXIST")

        let symlinkURL = sandbox.appendingPathComponent("link.wav")
        try fm.createSymbolicLink(at: symlinkURL, withDestinationURL: existing)
        do {
            try QwenTempWAV.writeExclusive0600(expectedWAV, to: symlinkURL)
            XCTFail("writeExclusive0600 must refuse symlink target")
        } catch is POSIXError {
            // Expected EEXIST / ELOOP
        }
        XCTAssertEqual(try Data(contentsOf: existing), sentinel)

        // 3. Permission error (read-only directory) fails cleanly without leaking files
        let readOnlyDir = sandbox.appendingPathComponent("ro-dir", isDirectory: true)
        try fm.createDirectory(at: readOnlyDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o500])
        defer { _ = Darwin.chmod(readOnlyDir.path, 0o700) }
        if Darwin.geteuid() != 0 {
            let blockedTarget = readOnlyDir.appendingPathComponent("blocked.wav")
            do {
                try QwenTempWAV.writeExclusive0600(expectedWAV, to: blockedTarget)
                XCTFail("writeExclusive0600 must fail in read-only directory")
            } catch let err as POSIXError {
                XCTAssertEqual(err.code, .EACCES)
            }
            XCTAssertFalse(fm.fileExists(atPath: blockedTarget.path))
        }

        // 4. Deterministic cleanup on thrown error & Task cancellation
        struct SyntheticFailure: Error {}
        var errorPath = ""
        do {
            _ = try await QwenTempWAV.withTempWAV(samples) { wavURL -> Int in
                errorPath = wavURL.path
                throw SyntheticFailure()
            }
            XCTFail("Expected SyntheticFailure")
        } catch is SyntheticFailure {
            // expected
        }
        XCTAssertFalse(errorPath.isEmpty)
        XCTAssertFalse(fm.fileExists(atPath: errorPath), "Temp WAV must be cleaned up after body throws")

        var cancelledPath = ""
        let cancelTask = Task<Void, Error> {
            try await QwenTempWAV.withTempWAV(samples) { wavURL in
                cancelledPath = wavURL.path
                try await Task.sleep(for: .seconds(5))
            }
        }
        try await Task.sleep(for: .milliseconds(30))
        cancelTask.cancel()
        do {
            try await cancelTask.value
            XCTFail("Expected CancellationError")
        } catch is CancellationError {
            // expected
        }
        XCTAssertFalse(cancelledPath.isEmpty)
        XCTAssertFalse(fm.fileExists(atPath: cancelledPath), "Temp WAV must be cleaned up on Task cancellation")
    }
}
