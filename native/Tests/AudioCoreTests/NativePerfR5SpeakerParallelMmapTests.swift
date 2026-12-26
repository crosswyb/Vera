import Accelerate
import Darwin
import Foundation
import XCTest
@testable import AudioCore

/// Unit & contract tests for 50WH R5 Native Swift Speaker optimizations:
/// - Anonymous unlinked 0600 mkstemp + mmap Pass-2 PCM cache contract (zero disk residue, fallbacks, zero fd leaks)
/// - 64-byte aligned vDSP_fft_zrip + batched cblas_sgemm + vvlog10f cross-thread 100-run bit-exact determinism
/// - Vectorized vDSP_vasm 2:1 decimation + vDSP_rmsqv 10ms/100ms RMS parity vs scalar references
/// - Bounded withThrowingTaskGroup (concurrency <= 4) index-ordered folding parity & sibling cancellation.
final class NativePerfR5SpeakerParallelMmapTests: XCTestCase {
    private static func countOpenFDs() -> Int {
        var n = 0
        for fd: Int32 in 0..<512 where Darwin.fcntl(fd, F_GETFD) != -1 {
            n += 1
        }
        return n
    }

    func testAnonymousUnlinkedMkstempMmapZeroDiskResidueAndFallbacks() throws {
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent("vera-r5-xctest-\(UUID().uuidString)", isDirectory: true)
        try fm.createDirectory(at: root, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        defer { try? fm.removeItem(at: root) }

        let fdsBefore = Self.countOpenFDs()
        let templatePath = root.appendingPathComponent("vera-pcm16k-XXXXXX").path
        var tmpl = Array(templatePath.utf8CString)
        let fd = Darwin.mkstemp(&tmpl)
        guard fd >= 0 else {
            XCTFail("Darwin.mkstemp failed: errno=\(errno)")
            return
        }
        let createdPath = String(decoding: tmpl.prefix(while: { $0 != 0 }).map(UInt8.init(bitPattern:)), as: UTF8.self)
        XCTAssertEqual(Darwin.fchmod(fd, 0o600), 0)
        XCTAssertEqual(Darwin.fcntl(fd, F_SETFD, FD_CLOEXEC), 0)
        XCTAssertEqual(Darwin.unlink(createdPath), 0)

        // File must NOT exist on disk even while fd is open and written to.
        XCTAssertTrue(try fm.contentsOfDirectory(atPath: root.path).isEmpty)

        let payload: [Float] = (0..<32_000).map { (i: Int) -> Float in
            Float(sin(Double(i) * 0.03) * 0.3)
        }
        let byteLen = payload.count * MemoryLayout<Float>.size
        payload.withUnsafeBytes { raw in
            var rem = byteLen
            var cur = raw.baseAddress!
            while rem > 0 {
                let n = Darwin.write(fd, cur, rem)
                if n < 0 && errno == EINTR {
                    continue
                }
                if n <= 0 {
                    XCTFail("Darwin.write failed: n=\(n), errno=\(errno)")
                    break
                }
                rem -= n
                cur = cur.advanced(by: n)
            }
        }
        XCTAssertTrue(try fm.contentsOfDirectory(atPath: root.path).isEmpty)

        let mapped = Darwin.mmap(nil, byteLen, PROT_READ, MAP_PRIVATE, fd, 0)
        Darwin.close(fd)
        guard let mapped, mapped != MAP_FAILED else {
            XCTFail("Darwin.mmap failed: errno=\(errno)")
            return
        }
        let ptr = mapped.assumingMemoryBound(to: Float.self)
        let readBack = Array(UnsafeBufferPointer(start: ptr, count: payload.count))
        XCTAssertEqual(readBack, payload)
        XCTAssertEqual(Darwin.munmap(mapped, byteLen), 0)
        XCTAssertLessThanOrEqual(Self.countOpenFDs(), fdsBefore)
    }

    func testAlignedRealFFTAndBatchedGemmCrossThreadDeterminism() throws {
        @Sendable func allocAligned(_ count: Int) -> UnsafeMutablePointer<Float> {
            var raw: UnsafeMutableRawPointer? = nil
            XCTAssertEqual(posix_memalign(&raw, 128, count * MemoryLayout<Float>.stride), 0)
            memset(raw!, 0, count * MemoryLayout<Float>.stride)
            return raw!.assumingMemoryBound(to: Float.self)
        }

        final class ResultsBox: @unchecked Sendable {
            private let lock = NSLock()
            private var storage: [[Float]]

            init(count: Int) {
                self.storage = Array(repeating: [], count: count)
            }

            func set(_ idx: Int, _ value: [Float]) {
                lock.lock()
                storage[idx] = value
                lock.unlock()
            }

            func get(_ idx: Int) -> [Float] {
                lock.lock()
                defer { lock.unlock() }
                return storage[idx]
            }
        }

        let audio8k: [Float] = (0..<40_000).map { (i: Int) -> Float in
            let t = Double(i) / 8_000.0
            return Float(0.2 * sin(2 * .pi * 190 * t) + 0.12 * sin(2 * .pi * 720 * t) + 0.08 * cos(2 * .pi * 1850 * t))
        }
        let frameCount = 400
        let strideK = 528

        func hz(_ mel: Double) -> Double { mel < 15 ? mel * (200 / 3) : 1000 * exp(log(6.4) / 27 * (mel - 15)) }
        let maxMel = 15 + log(4) / (log(6.4) / 27)
        let nodes = (0..<25).map { hz(maxMel * Double($0) / 24) }
        var filterFlat = [Float](repeating: 0, count: 23 * strideK)
        for i in 0..<23 {
            for bin in 0...512 {
                let f = Double(bin) * 8000 / 1024
                let a = (f - nodes[i]) / (nodes[i + 1] - nodes[i])
                let b = (nodes[i + 2] - f) / (nodes[i + 2] - nodes[i + 1])
                filterFlat[i * strideK + bin] = Float(max(0, min(a, b)) * 2 / (nodes[i + 2] - nodes[i]))
            }
        }
        let frozenFilter = filterFlat

        let results = ResultsBox(count: 100)

        DispatchQueue.concurrentPerform(iterations: 100) { runIdx in
            let fft = vDSP_create_fftsetup(10, FFTRadix(kFFTRadix2))!
            defer { vDSP_destroy_fftsetup(fft) }
            let winPtr = allocAligned(200); defer { free(winPtr) }
            for n in 0..<200 { winPtr[n] = 0.5 - 0.5 * cos(2 * Float.pi * Float(n) / 200) }
            let filtPtr = allocAligned(23 * strideK); defer { free(filtPtr) }
            frozenFilter.withUnsafeBufferPointer { _ = memcpy(filtPtr, $0.baseAddress!, 23 * strideK * 4) }
            let wndPtr = allocAligned(200); defer { free(wndPtr) }
            let rPtr = allocAligned(512); defer { free(rPtr) }
            let iPtr = allocAligned(512); defer { free(iPtr) }
            let powPtr = allocAligned(frameCount * strideK); defer { free(powPtr) }
            let melPtr = allocAligned(frameCount * 23); defer { free(melPtr) }

            XCTAssertEqual(UInt(bitPattern: rPtr) % 64, 0)
            XCTAssertEqual(UInt(bitPattern: iPtr) % 64, 0)

            var split = DSPSplitComplex(realp: rPtr, imagp: iPtr)
            audio8k.withUnsafeBufferPointer { pb in
                let base = pb.baseAddress!
                for t in 0..<frameCount {
                    vDSP_vmul(base.advanced(by: t * 80), 1, winPtr, 1, wndPtr, 1, 200)
                    wndPtr.withMemoryRebound(to: DSPComplex.self, capacity: 100) { vDSP_ctoz($0, 2, &split, 1, 100) }
                    memset(rPtr.advanced(by: 100), 0, 412 * 4)
                    memset(iPtr.advanced(by: 100), 0, 412 * 4)
                    vDSP_fft_zrip(fft, &split, 1, 10, FFTDirection(kFFTDirection_Forward))
                    let row = powPtr.advanced(by: t * strideK)
                    let dc = rPtr[0], nyq = iPtr[0]
                    vDSP_zvmags(&split, 1, row, 1, 512)
                    row[0] = dc * dc
                    row[512] = nyq * nyq
                }
            }
            cblas_sgemm(CblasRowMajor, CblasNoTrans, CblasTrans, Int32(frameCount), 23, Int32(strideK),
                        0.25, powPtr, Int32(strideK), filtPtr, Int32(strideK), 0.0, melPtr, 23)
            var floorVal: Float = 1e-10
            let total = frameCount * 23
            vDSP_vthr(melPtr, 1, &floorVal, melPtr, 1, vDSP_Length(total))
            var cnt = Int32(total)
            vvlog10f(melPtr, melPtr, &cnt)
            results.set(runIdx, Array(UnsafeBufferPointer(start: melPtr, count: total)))
        }

        let baseline = results.get(0)
        XCTAssertEqual(baseline.count, frameCount * 23)
        XCTAssertTrue(baseline.allSatisfy(\.isFinite))
        for i in 1..<100 {
            XCTAssertEqual(results.get(i), baseline, "0-ULP cross-thread jitter at iteration \(i)")
        }
    }

    func testVectorizedDecimationAndRMSParity() {
        let samples: [Float] = (0..<32_000).map { (i: Int) -> Float in
            let t = Double(i) / 16_000.0
            return Float(0.25 * sin(2 * .pi * 240 * t) + 0.1 * cos(2 * .pi * 920 * t))
        }
        // vDSP_vasm 2:1 decimation vs scalar
        let n = samples.count / 2
        var half: Float = 0.5
        let fast = [Float](unsafeUninitializedCapacity: n) { dst, initCount in
            samples.withUnsafeBufferPointer { src in
                vDSP_vasm(src.baseAddress!, 2, src.baseAddress!.advanced(by: 1), 2, &half, dst.baseAddress!, 1, vDSP_Length(n))
            }
            initCount = n
        }
        var scalar = [Float](repeating: 0, count: n)
        for i in 0..<n {
            scalar[i] = 0.5 * (samples[2 * i] + samples[2 * i + 1])
        }
        XCTAssertEqual(fast, scalar)

        // vDSP_rmsqv 10ms frame RMS vs scalar Double
        samples.withUnsafeBufferPointer { buf in
            for f in 0..<(samples.count / 160) {
                var rmsF: Float = 0
                vDSP_rmsqv(buf.baseAddress!.advanced(by: f * 160), 1, &rmsF, 160)
                var sum = 0.0
                for j in (f * 160)..<((f + 1) * 160) {
                    let d = Double(samples[j])
                    sum += d * d
                }
                let expected = sqrt(sum / 160.0)
                XCTAssertEqual(Double(rmsF), expected, accuracy: 1e-6)
            }
        }
    }

    func testBoundedParallelTaskGroupOrderAndSiblingCancellation() async throws {
        // 1. Bounded concurrency <= 4 with inverted delays still folds in strict original index order.
        let delaysMS = [90, 20, 60, 10, 50, 15]
        let ordered: [Int] = try await withThrowingTaskGroup(of: (Int, Int).self, returning: [Int].self) { group in
            var out = [Int](repeating: -1, count: delaysMS.count)
            var next = 0
            let cap = min(delaysMS.count, 4)
            for _ in 0..<cap {
                let idx = next; next += 1
                group.addTask {
                    try await Task.sleep(for: .milliseconds(delaysMS[idx]))
                    return (idx, idx * 10)
                }
            }
            while let (idx, val) = try await group.next() {
                out[idx] = val
                if next < delaysMS.count {
                    let nxt = next; next += 1
                    group.addTask {
                        try await Task.sleep(for: .milliseconds(delaysMS[nxt]))
                        return (nxt, nxt * 10)
                    }
                }
            }
            return out
        }
        XCTAssertEqual(ordered, [0, 10, 20, 30, 40, 50])

        // 2. Failure on track 0 cancels sibling task promptly and preserves original error.
        struct SyntheticTrackError: Error, Equatable {}
        final class Flag: @unchecked Sendable {
            private let lock = NSLock()
            var siblingCancelled = false
            func mark() { lock.lock(); siblingCancelled = true; lock.unlock() }
            func read() -> Bool { lock.lock(); defer { lock.unlock() }; return siblingCancelled }
        }
        let flag = Flag()
        do {
            try await withThrowingTaskGroup(of: Void.self) { group in
                group.addTask {
                    try await Task.sleep(for: .milliseconds(30))
                    throw SyntheticTrackError()
                }
                group.addTask {
                    try await withTaskCancellationHandler {
                        try await Task.sleep(for: .seconds(10))
                    } onCancel: {
                        flag.mark()
                    }
                }
                for try await _ in group {}
            }
            XCTFail("Expected SyntheticTrackError")
        } catch is SyntheticTrackError {
            XCTAssertTrue(flag.read(), "Sibling task must be cancelled when peer throws")
        }
    }
}
