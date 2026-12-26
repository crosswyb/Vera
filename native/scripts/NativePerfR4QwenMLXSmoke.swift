@testable import AudioCore
import Darwin
import Foundation

// Offline CLT-runnable smoke verifying 50WH R4 AudioCore optimizations:
// - QwenRingBuffer16k memcpy append (zero-error vs scalar reference across wrap/truncation/oversized/concurrency + speedup)
// - QwenTempWAV direct open(O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW, 0600) (strict 0600, non-overwrite, symlink rejection,
//   read-only permission error, thrown-error & Task cancellation cleanup + speedup)

@main
struct NativePerfR4QwenMLXSmoke {
    private static func require(_ cond: Bool, _ msg: String) throws {
        if !cond {
            throw NSError(domain: "NativePerfR4QwenMLXSmoke", code: 1, userInfo: [NSLocalizedDescriptionKey: msg])
        }
    }

    private static func scalarAppend(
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

    private static func scalarSlice(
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

    private static func elapsedMS(_ duration: Duration) -> Double {
        Double(duration.components.seconds) * 1000.0 + Double(duration.components.attoseconds) / 1e15
    }

    static func main() async throws {
        // 1. QwenRingBuffer16k exact equivalence across wraparound, truncation, oversized blocks, and reset
        var ring = QwenRingBuffer16k(seconds: 10, rate: 100) // capacity = 1000
        let cap = ring.capacity
        var refStorage: [Int16] = []
        var refCursor = 0
        var refTotal = 0

        ring.append([])
        try require(ring.totalSamples == 0 && ring.slice(startSample: 0, endSample: 10) == nil, "empty append")

        let chunkSizes = [1, 37, 662, 300, 1, 999, 513, 1000, 17, 2543, 400, 750, 1000, 128]
        var seq: Int32 = 1
        for size in chunkSizes {
            var block = [Int16](repeating: 0, count: size)
            for i in 0..<size {
                block[i] = Int16(truncatingIfNeeded: (seq &* 31 &+ Int32(i)) ^ 0x2A55)
                seq &+= 1
            }
            ring.append(block)
            scalarAppend(storage: &refStorage, writeCursor: &refCursor, totalSamples: &refTotal, capacity: cap, samples: block)
            try require(ring.totalSamples == refTotal, "totalSamples mismatch")
            let earliest = max(0, refTotal - cap)
            for (s, e) in [(earliest, refTotal), (earliest - 20, refTotal + 20), (max(earliest, refTotal - 199), refTotal), (earliest, min(refTotal, earliest + 77))] {
                let got = ring.slice(startSample: s, endSample: e)
                let exp = scalarSlice(storage: refStorage, writeCursor: refCursor, totalSamples: refTotal, capacity: cap, startSample: s, endSample: e)
                try require(got == exp, "ring slice mismatch at size=\(size) range=\(s)..<\(e)")
            }
        }
        ring.reset()
        try require(ring.totalSamples == 0, "reset totalSamples")

        // 2. High-concurrency ring append stress
        final class LockedRing: @unchecked Sendable {
            private let lock = NSLock()
            private var ring = QwenRingBuffer16k(seconds: 45, rate: SpeechPCM.rate)
            func append(_ block: [Int16]) { lock.lock(); ring.append(block); lock.unlock() }
            func total() -> Int { lock.lock(); defer { lock.unlock() }; return ring.totalSamples }
        }
        let shared = LockedRing()
        await withTaskGroup(of: Void.self) { group in
            for w in 0..<8 {
                group.addTask {
                    let frame = [Int16](repeating: Int16(w + 1), count: 1600)
                    for _ in 0..<100 { shared.append(frame) }
                }
            }
        }
        try require(shared.total() == 8 * 100 * 1600, "concurrent ring total mismatch")

        // 3. QwenRingBuffer16k Before (scalar) vs After (memcpy) micro-benchmark (16kHz 100ms chunks x 5000 = 8M samples)
        let benchChunk = (0..<1600).map { Int16(($0 * 17) % 30000 - 15000) }
        var benchRing = QwenRingBuffer16k(seconds: 45, rate: SpeechPCM.rate)
        var bStorage: [Int16] = []
        var bCursor = 0
        var bTotal = 0
        let clock = ContinuousClock()
        let tScalarStart = clock.now
        for _ in 0..<5_000 {
            scalarAppend(storage: &bStorage, writeCursor: &bCursor, totalSamples: &bTotal, capacity: benchRing.capacity, samples: benchChunk)
        }
        let scalarMS = elapsedMS(clock.now - tScalarStart)

        let tMemcpyStart = clock.now
        for _ in 0..<5_000 {
            benchRing.append(benchChunk)
        }
        let memcpyMS = elapsedMS(clock.now - tMemcpyStart)
        try require(benchRing.totalSamples == bTotal, "bench totalSamples mismatch")
        try require(
            benchRing.slice(startSample: bTotal - 10_000, endSample: bTotal) ==
            scalarSlice(storage: bStorage, writeCursor: bCursor, totalSamples: bTotal, capacity: benchRing.capacity, startSample: bTotal - 10_000, endSample: bTotal),
            "bench tail mismatch"
        )

        // 4. QwenTempWAV strict 0600, O_EXCL non-overwrite, O_NOFOLLOW symlink, RO permission failure, error & cancel cleanup
        let fm = FileManager.default
        let wavSamples = (0..<32_000).map { Int16(($0 * 29) % 32000 - 16000) } // 2s PCM
        let expectedWAV = SpeechPCM.wav(wavSamples)

        var capturedPath = ""
        let (perm, gotData) = try await QwenTempWAV.withTempWAV(wavSamples) { url -> (Int, Data) in
            capturedPath = url.path
            let attrs = try fm.attributesOfItem(atPath: url.path)
            return ((attrs[.posixPermissions] as? NSNumber)?.intValue ?? 0, try Data(contentsOf: url))
        }
        try require((perm & 0o777) == 0o600, "QwenTempWAV mode expected 0600, got \(String(perm, radix: 8))")
        try require(gotData == expectedWAV, "QwenTempWAV bytes mismatch")
        try require(!fm.fileExists(atPath: capturedPath), "QwenTempWAV leaked file on normal return")

        let sandbox = fm.temporaryDirectory.appendingPathComponent("qwen-r4-smoke-\(UUID().uuidString)", isDirectory: true)
        try fm.createDirectory(at: sandbox, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        defer { try? fm.removeItem(at: sandbox) }

        let existing = sandbox.appendingPathComponent("existing.wav")
        let sentinel = Data("sentinel-bytes".utf8)
        try QwenTempWAV.writeExclusive0600(sentinel, to: existing)
        var gotEExist = false
        do { try QwenTempWAV.writeExclusive0600(expectedWAV, to: existing) } catch let e as POSIXError where e.code == .EEXIST { gotEExist = true }
        try require(gotEExist, "writeExclusive0600 did not throw EEXIST on existing file")
        try require(try Data(contentsOf: existing) == sentinel, "existing file mutated")

        let link = sandbox.appendingPathComponent("symlink.wav")
        try fm.createSymbolicLink(at: link, withDestinationURL: existing)
        var rejectedLink = false
        do { try QwenTempWAV.writeExclusive0600(expectedWAV, to: link) } catch is POSIXError { rejectedLink = true }
        try require(rejectedLink, "writeExclusive0600 did not reject symlink")

        let roDir = sandbox.appendingPathComponent("ro", isDirectory: true)
        try fm.createDirectory(at: roDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o500])
        defer { _ = Darwin.chmod(roDir.path, 0o700) }
        if Darwin.geteuid() != 0 {
            var rejectedRO = false
            do { try QwenTempWAV.writeExclusive0600(expectedWAV, to: roDir.appendingPathComponent("x.wav")) } catch let e as POSIXError where e.code == .EACCES { rejectedRO = true }
            try require(rejectedRO, "writeExclusive0600 did not throw EACCES in read-only dir")
        }

        // Thrown error & Task cancellation cleanup
        struct Boom: Error {}
        var errPath = ""
        do {
            _ = try await QwenTempWAV.withTempWAV(wavSamples) { url -> Int in
                errPath = url.path
                throw Boom()
            }
        } catch is Boom {}
        try require(!errPath.isEmpty && !fm.fileExists(atPath: errPath), "QwenTempWAV leaked on thrown error")

        var cancelPath = ""
        let cTask = Task<Void, Error> {
            try await QwenTempWAV.withTempWAV(wavSamples) { url in
                cancelPath = url.path
                try await Task.sleep(for: .seconds(5))
            }
        }
        try await Task.sleep(for: .milliseconds(30))
        cTask.cancel()
        var sawCancel = false
        do { try await cTask.value } catch is CancellationError { sawCancel = true }
        try require(sawCancel && !cancelPath.isEmpty && !fm.fileExists(atPath: cancelPath), "QwenTempWAV leaked on cancel")

        // 5. QwenTempWAV Before (.atomic + chmod) vs After (writeExclusive0600) benchmark (100 slices of 2s PCM)
        let benchDir = sandbox.appendingPathComponent("bench", isDirectory: true)
        try fm.createDirectory(at: benchDir, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        let iterations = 100

        let tAtomicStart = clock.now
        for i in 0..<iterations {
            let u = benchDir.appendingPathComponent("a-\(i).wav")
            try expectedWAV.write(to: u, options: .atomic)
            _ = Darwin.chmod(u.path, 0o600)
            try fm.removeItem(at: u)
        }
        let atomicMS = elapsedMS(clock.now - tAtomicStart)

        let tDirectStart = clock.now
        for i in 0..<iterations {
            let u = benchDir.appendingPathComponent("d-\(i).wav")
            try QwenTempWAV.writeExclusive0600(expectedWAV, to: u)
            try fm.removeItem(at: u)
        }
        let directMS = elapsedMS(clock.now - tDirectStart)

        let ringSpeedup = scalarMS / max(0.001, memcpyMS)
        let wavSpeedup = atomicMS / max(0.001, directMS)
        print(String(
            format: "NativePerfR4QwenMLXSmoke PASS | RingBuffer16k: scalar=%.2fms memcpy=%.2fms (%.2fx) | TempWAV(100x2s): atomic+chmod=%.2fms open_excl_0600=%.2fms (%.2fx)",
            scalarMS, memcpyMS, ringSpeedup, atomicMS, directMS, wavSpeedup
        ))
    }
}
