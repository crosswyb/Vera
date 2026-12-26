
// Compiled in the same file as LiveAudioState, never linked into SpeakerWorker.
private extension LiveAudioState {
    func verifyCoveragePrecedesOverlap() {
        ring = Array(repeating: 0.25, count: 160_000)
        rawMasks = Array(repeating: 3, count: 100)
        gapRanges = [(32_000, 80_000)]
        let missing = extractWindow(startMS: 0, endMS: 10_000)
        precondition(missing.samples == nil && missing.overlapFraction == 0 && missing.dominantSlot == nil,
                     "missing audio must remain unresolved even with 100% overlap")
        gapRanges = [(32_000, 64_000)]
        let valid = extractWindow(startMS: 0, endMS: 10_000)
        precondition(valid.samples != nil && valid.overlapFraction == 1)
        let short = extractWindow(startMS: 0, endMS: 1_499)
        precondition(short.samples == nil && short.overlapFraction == 0 && short.dominantSlot == nil)
        precondition(extractWindow(startMS: 0, endMS: 1_500).samples?.count == 24_000)

        // Incomplete LS-EEND mask coverage (<80% of window) must return unresolved instead of overlap=0!
        gapRanges = []
        rawMasks = Array(repeating: 3, count: 50) // only 5s of masks for a 10s window -> 50% < 80%
        let partialMask = extractWindow(startMS: 0, endMS: 10_000)
        precondition(partialMask.samples == nil, "incomplete mask coverage must fail closed as unresolved")
        rawMasks = []
        let noMask = extractWindow(startMS: 0, endMS: 3_000)
        precondition(noMask.samples == nil, "empty masks must fail closed as unresolved")

        // Epoch advances on >45s gap reset so callers isolate slotToGroupVotes across LS-EEND resets
        let epochBefore = noMask.maskEpoch
        maskEpoch &+= 1
        rawMasks = Array(repeating: 1, count: 100)
        let afterReset = extractWindow(startMS: 0, endMS: 3_000)
        precondition(afterReset.samples != nil && afterReset.maskEpoch == epochBefore &+ 1, "maskEpoch must propagate")

        // Verify 1:1 localMasks alignment when authorizedStartFrame clips leading audio!
        // Window [0..6000ms], authorizedStartFrame = 2s (32,000 samples) -> valid slice [2s..6s] (64,000 samples, 66.7% < 80% -> nil);
        // Window [1000..6000ms], authorizedStartFrame = 2s -> valid slice [2s..6s] (4s / 5s = 80% >= 80%)!
        // If [0..2s] had slot 0 (mask=1) and [2s..6s] had slot 1 (mask=2), aligned summary must pick dominantSlot == 1 (NOT 0)!
        ringStartFrame = 0
        authorizedStartFrame = 32_000 // 2.0s
        ring = Array(repeating: 0.15, count: 96_000) // 6.0s
        masksStartStep = 0
        rawMasks = Array(repeating: UInt16(1), count: 20) + Array(repeating: UInt16(2), count: 45)
        gapRanges = []
        let clipped = extractWindowWithStatus(startMS: 1_000, endMS: 6_000)
        precondition(clipped.samples?.count == 64_000, "expected 64000 clipped samples, got \(clipped.samples?.count ?? -1)")
        precondition(clipped.summary.dominantSlot == 1 && clipped.summary.windowMasks.count == 40,
                     "1:1 aligned masks must exclude pre-authorization [1s..2s] slot-0 masks, got slot=\(String(describing: clipped.summary.dominantSlot)) count=\(clipped.summary.windowMasks.count)")
        authorizedStartFrame = 0
        print("live window: 70%/80% coverage, 100% overlap, partial-mask gate, maskEpoch reset, 1:1 clipped alignment PASS")
    }

    static func verifyLockDecoupledPeekAndFlush() {
        let state = LiveAudioState(
            lseend: nil,
            authorizedStartFrame: 0,
            testPeekMasks: { maxSteps in Array(repeating: UInt16(1), count: min(maxSteps, 12)) },
            testFlushMasks: { Array(repeating: UInt16(1), count: 25) }
        )
        let lockHeld = DispatchSemaphore(value: 0)
        let releaseLock = DispatchSemaphore(value: 0)
        let lockReleased = DispatchSemaphore(value: 0)
        DispatchQueue.global(qos: .userInitiated).async {
            state.lseendLock.lock()
            lockHeld.signal()
            releaseLock.wait()
            state.lseendLock.unlock()
            lockReleased.signal()
        }
        precondition(lockHeld.wait(timeout: .now() + .seconds(2)) == .success, "Failed to acquire lseendLock on background thread")

        // 1. While lseendLock is contended, ingest() must not block on lseendLock and extractWindowWithStatus
        // must report masksIncomplete == true && audioIncomplete == false.
        let t0 = ContinuousClock.now
        state.ingest(startFrame: 0, samples: [Float](repeating: 0.05, count: 40_000))
        let ingestElapsed = t0.duration(to: .now)
        precondition(ingestElapsed < .milliseconds(250), "ingest() blocked on contended lseendLock: \(ingestElapsed)")

        let contended = state.extractWindowWithStatus(startMS: 0, endMS: 2_500)
        precondition(contended.samples == nil && contended.masksIncomplete && !contended.audioIncomplete,
                     "Expected masksIncomplete=true && audioIncomplete=false under lseendLock contention, got \(contended)")

        // 2. Release lseendLock: 1.5s window (15 steps, 12 peeked = 80%) succeeds via lock-outside peek,
        // while 2.5s window (25 steps, 12 peeked = 48% < 80%) stays masksIncomplete until flushTail() runs.
        releaseLock.signal()
        precondition(lockReleased.wait(timeout: .now() + .seconds(2)) == .success, "Failed to release lseendLock")

        let peekShort = state.extractWindowWithStatus(startMS: 0, endMS: 1_500)
        precondition(peekShort.samples?.count == 24_000 && !peekShort.masksIncomplete && !peekShort.audioIncomplete,
                     "1.5s window must succeed via lock-decoupled 12-step peek, got count=\(peekShort.samples?.count ?? -1)")
        let preFlushLong = state.extractWindowWithStatus(startMS: 0, endMS: 2_500)
        precondition(preFlushLong.samples == nil && preFlushLong.masksIncomplete && !preFlushLong.audioIncomplete,
                     "2.5s window before flushTail() must remain masksIncomplete=true, got \(preFlushLong)")

        // 3. flushTail() advances tail masks to 25 steps and sets inputFlushed=true -> full 40,000 samples extracted!
        state.flushTail()
        let postFlush = state.extractWindowWithStatus(startMS: 0, endMS: 2_500)
        precondition(postFlush.samples?.count == 40_000 && !postFlush.masksIncomplete && !postFlush.audioIncomplete,
                     "Expected 40,000 samples after flushTail(), got count=\(postFlush.samples?.count ?? -1) masksInc=\(postFlush.masksIncomplete)")

        // 4. When maskWorkerBusy == true, extractWindowWithStatus must skip lock-outside peek (preventing step-skipping
        // or pre-reset stale masks) and report masksIncomplete == true; once signalStop() runs, both audioIncomplete
        // and masksIncomplete must fail closed to false.
        var busyPeekInvoked = false
        let busyState = LiveAudioState(
            lseend: nil,
            authorizedStartFrame: 0,
            testPeekMasks: { _ in
                busyPeekInvoked = true
                return Array(repeating: UInt16(1), count: 12)
            }
        )
        busyState.ingest(startFrame: 0, samples: [Float](repeating: 0.05, count: 24_000))
        busyState.cond.lock()
        busyState.maskWorkerBusy = true
        busyState.cond.unlock()
        let whileBusy = busyState.extractWindowWithStatus(startMS: 0, endMS: 1_500)
        precondition(!busyPeekInvoked && whileBusy.samples == nil && whileBusy.masksIncomplete && !whileBusy.audioIncomplete,
                     "maskWorkerBusy==true must skip lock-outside peek and set masksIncomplete=true, got invoked=\(busyPeekInvoked) res=\(whileBusy)")
        busyState.cond.lock()
        busyState.maskWorkerBusy = false
        busyState.cond.unlock()
        busyState.signalStop()
        let afterStop = busyState.extractWindowWithStatus(startMS: 0, endMS: 5_000)
        precondition(afterStop.samples == nil && !afterStop.audioIncomplete && !afterStop.masksIncomplete,
                     "signalStop() must force audioIncomplete=false && masksIncomplete=false, got \(afterStop)")

        state.signalStop()
        print("live window lock-decoupled peek, maskWorkerBusy race guard, stopped status & flushTail 40,000-sample recovery PASS")

        // 5. Direct cross-boundary slice spanning rawMasks + peekedTail (zero full rawMasks CoW copy)
        let spanState = LiveAudioState(
            lseend: nil,
            authorizedStartFrame: 0,
            testPeekMasks: { maxSteps in Array(repeating: UInt16(2), count: min(maxSteps, 10)) }
        )
        spanState.ingest(startFrame: 0, samples: [Float](repeating: 0.08, count: 40_000)) // 2.5s = 25 steps
        spanState.cond.lock()
        spanState.rawMasks = Array(repeating: UInt16(1), count: 15) // first 1.5s in rawMasks, next 1.0s peeked
        spanState.cond.unlock()
        let spanRes = spanState.extractWindowWithStatus(startMS: 0, endMS: 2_500)
        precondition(spanRes.samples?.count == 40_000 && spanRes.summary.windowMasks.count == 25,
                     "Cross-boundary rawMasks+peekedTail slice failed: count=\(spanRes.summary.windowMasks.count)")
        precondition(spanRes.summary.windowMasks[0] == 1 && spanRes.summary.windowMasks[24] == 2,
                     "Cross-boundary rawMasks+peekedTail values incorrect: \(spanRes.summary.windowMasks)")
        spanState.signalStop()
        print("live window cross-boundary rawMasks+peekedTail direct slice PASS")
    }

    func verifyRealModelShortWindowsAndResidualCap() {
        for seconds in [2.0, 2.5, 3.0, 6.0] {
            let n = Int(seconds * 16_000)
            let state = LiveAudioState(lseend: lseend, authorizedStartFrame: 0)
            state.ingest(startFrame: 0, samples: [Float](repeating: 0.01, count: n))
            state.waitForWatermark(targetEndFrame16k: UInt64(n), timeoutSeconds: 2.0)
            let w = state.extractWindow(startMS: 0, endMS: Int(seconds * 1000))
            precondition(w.samples?.count == n, "expected \(n) samples for \(seconds)s window, got \(w.samples?.count ?? 0)")
            state.signalStop()
        }
        // Verify residual16k stays bounded at maxSamples (45s) when worker is stalled/unstarted.
        let capped = LiveAudioState(lseend: lseend, authorizedStartFrame: 0)
        capped.maskWorkerStarted = true // keep worker loop paused so residual16k accumulates
        let epoch0 = capped.maskEpoch
        capped.ingest(startFrame: 0, samples: [Float](repeating: 0.0, count: 50 * 16_000))
        precondition(capped.residual16k.count <= capped.maxSamples, "residual16k exceeded 45s cap: \(capped.residual16k.count)")
        precondition(capped.maskEpoch == epoch0 &+ 1 && capped.pendingLSEENDReset, "residual16k cap must advance maskEpoch and request LS-EEND reset")
        print("live window real CoreML short-window (2.0s/2.5s/3.0s/6.0s) & residual16k 45s cap PASS")
    }
}

@main
private struct SpeakerWindowSmoke {
    static func verifyOnlineClustererAndCompaction() {
        func v256(_ pairs: [(Int, Float)]) -> [Float] {
            var v = [Float](repeating: 0, count: 256)
            for (i, val) in pairs { v[i] = val }
            let norm = sqrt(v.reduce(0.0) { $0 + Double($1) * Double($1) })
            return norm > 1e-8 ? v.map { Float(Double($0) / norm) } : v
        }

        // 1. Reversible subcluster merge (>= 0.61), aged-singleton absorption (>= 0.54 / 0.06), & race-window anchor unmerge / flip.
        let cl = OnlineCosineClusterer(threshold: 0.55)
        let a1 = v256([(0, 1.0)])
        let b1 = v256([(0, 0.35), (1, 0.93675)]) // cos(a1, b1) = 0.35 < 0.55 -> g2
        let r1 = cl.assign(a1)
        let r2 = cl.assign(b1)
        precondition(r1.groupID == "g1" && r2.groupID == "g2", "initial distinct speakers must split")

        // Singleton outlier of Speaker A at cos(a1) = 0.53 (< 0.55) -> g3 at step 3,
        // sharing acoustic variance along dim 3 so once g1+g4 consolidate, cos(g3, g1_merged) = 0.615 >= 0.54!
        let aSingleton = v256([(0, 0.53), (2, 0.78511), (3, 0.32)])
        let r3 = cl.assign(aSingleton)
        precondition(r3.groupID == "g3" && r3.mergedFrom.isEmpty, "0.53 (< 0.55) must form singleton g3")

        // Split cluster g4 of Speaker A at cos = 0.45 (< 0.55) -> g4 (step 4), then bridge vector pulls g4 toward g1 >= 0.61!
        let aSplit1 = v256([(0, 0.45), (3, 0.89303)])
        let r4 = cl.assign(aSplit1)
        precondition(r4.groupID == "g4", "expected g4")
        // Second turn in g1 (step 5): g1 count becomes 2
        _ = cl.assign(a1)
        // Second turn in g4 (step 6) bridging toward a1: cos(aSplit2, aSplit1) >= 0.55, and centroid(g4) vs centroid(g1) >= 0.61!
        let aSplit2 = v256([(0, 0.82), (3, 0.57236)])
        let r6 = cl.assign(aSplit2)
        precondition(r6.groupID == "g1" && r6.mergedFrom == ["g3", "g4"],
                     "expected g4 (>=0.61 mature) AND aged singleton g3 (age=3, cos>=0.54) absorbed into g1, got \(r6)")

        // Race-window anchor unmerge: if BOTH g1 and g4 were independently user-anchored before IPC arrived, g4 detaches cleanly!
        let flipsBoth = cl.updateAnchoredGroups(["g1", "g4"])
        precondition(flipsBoth.isEmpty, "two anchored groups must detach without ownership flip")
        let checkG4 = cl.assign(aSplit1)
        precondition(checkG4.groupID == "g4", "unmerged anchored g4 must retain its own base centroid")

        // Race-window single-anchor ownership flip: unanchored root p (g1) absorbs g2, then g2 becomes anchored -> p flips into g2!
        let clFlip = OnlineCosineClusterer(threshold: 0.55)
        _ = clFlip.assign(a1) // g1
        _ = clFlip.assign(aSplit1) // g2
        _ = clFlip.assign(a1) // g1 count=2
        let mFlip = clFlip.assign(aSplit2) // g2 merges into g1
        precondition(mFlip.groupID == "g1" && mFlip.mergedFrom == ["g2"], "setup merge into unanchored g1")
        let flipsSingle = clFlip.updateAnchoredGroups(["g2"])
        precondition(flipsSingle.count == 1 && flipsSingle[0].from == "g1" && flipsSingle[0].into == "g2",
                     "single anchored child under unanchored root must flip root ownership to g2")
        let drainedNext = clFlip.assign(a1)
        precondition(drainedNext.groupID == "g2" && drainedNext.mergedFrom == ["g1"],
                     "next utterance on flipped g2 must emit merged_from=[\"g1\"], got \(drainedNext)")

        // Single mature cluster guard: when scores.count == 1 (no competing mature root), a distinct interjection
        // at cos = 0.545 (< threshold + margin = 0.61) MUST NOT be absorbed without margin!
        let clSingleGuard = OnlineCosineClusterer(threshold: 0.55)
        _ = clSingleGuard.assign(a1) // step 1: g1 (count=1)
        let guestInterject = v256([(0, 0.545), (5, 0.83844)]) // cos(a1) = 0.545 < 0.55 -> g2
        let rGuest = clSingleGuard.assign(guestInterject)
        precondition(rGuest.groupID == "g2", "0.545 (< 0.55) must split into g2")
        _ = clSingleGuard.assign(a1) // step 3: g1 (count=2)
        _ = clSingleGuard.assign(a1) // step 4: g1 (count=3)
        let rStep5 = clSingleGuard.assign(a1) // step 5: g1 (count=4), g2 age=3, scores.count==1
        precondition(rStep5.groupID == "g1" && rStep5.mergedFrom.isEmpty,
                     "single mature root must NOT swallow 0.545 singleton without competing-cluster margin, got \(rStep5)")

        // 2. 64-slot Tier-1 lossless child compaction + Tier-2 aged singleton eviction.
        let clCap = OnlineCosineClusterer(threshold: 0.55)
        for i in 0..<64 {
            let v = v256([(i, 1.0)])
            let res = clCap.assign(v)
            precondition(res.groupID == "g\(i + 1)", "fill slot \(i + 1)")
        }
        let overflow = clCap.assign(v256([(100, 1.0)]))
        precondition(overflow.groupID == "g65" && clCap.subclusters.count == 64,
                     "aged unanchored singleton must be evicted at 64 capacity")

        // 3. Length-preserving 40-sample seam taper & 10-second prefix purity gate.
        var handoff = [Float](repeating: 0.02, count: 15 * 16_000) // 15s voiced
        for i in 0..<handoff.count {
            handoff[i] = Float(0.03 * sin(Double(i) * 0.11))
        }
        // First 8s = Speaker A (slot 0, mask=1), 8..15s = Speaker B (slot 1, mask=2) -> full window B=70/150 (46.7% < 60% -> rejected);
        // Test 32s case: [0..8s Speaker A (80 steps mask=1), 8..32s Speaker B (240 steps mask=2)] -> full window B=75%, prefix [0..10s] A=80%!
        var longHandoff = [Float](repeating: 0, count: 32 * 16_000)
        for i in 0..<longHandoff.count {
            longHandoff[i] = Float(0.03 * sin(Double(i) * 0.11))
        }
        let masks32 = Array(repeating: UInt16(1), count: 80) + Array(repeating: UInt16(2), count: 240)
        let sum32 = summarizeMaskWindow(smoothedMasks: masks32, loStep: 0, hiStep: 320)
        let comp32 = compactDominantSpeech(samples16k: longHandoff[...], summary: sum32, ambientNoiseRMS: 0.0005)
        precondition(!comp32.rejectedMultiSpeaker && comp32.samples.count == 240 * 1600 && comp32.enrollEligible == false,
                     "32s [8s A + 24s B] must compact 24s exact samples for B matching while blocking enroll_eligible due to 10s prefix mismatch!")

        // Non-contiguous 20-step dominant speech (10 steps + gap + 10 steps) must preserve exact 32,000 samples (2.0s)!
        let masksGap = Array(repeating: UInt16(1), count: 10) + Array(repeating: UInt16(0), count: 5) + Array(repeating: UInt16(1), count: 10)
        let sumGap = summarizeMaskWindow(smoothedMasks: masksGap, loStep: 0, hiStep: 25)
        let compGap = compactDominantSpeech(samples16k: handoff.prefix(25 * 1600), summary: sumGap, ambientNoiseRMS: 0.0005)
        precondition(compGap.samples.count == 32_000 && compGap.enrollEligible == true,
                     "20 non-contiguous dominant steps must retain exact 32,000 samples with seam taper, got \(compGap.samples.count) elig=\(compGap.enrollEligible)")

        print("online subcluster consolidation, race-window anchor unmerge/flip, 64-cap eviction & length-preserving compaction PASS")

        // 4. SWAR bit-parallel medianSmooth bit-exact verification against reference loop across lengths 0..128 + upper bits
        func referenceMedianSmooth(_ masks: [UInt16], radius: Int = 2) -> [UInt16] {
            guard masks.count > 2 else { return masks }
            let n = masks.count
            var out = [UInt16](repeating: 0, count: n)
            for i in 0..<n {
                let lo = max(0, i - radius)
                let hi = min(n - 1, i + radius)
                let half = (hi - lo + 1) / 2
                var smoothed: UInt16 = 0
                for bit in 0..<10 {
                    let flag: UInt16 = 1 << UInt16(bit)
                    var on = 0
                    for j in lo...hi where (masks[j] & flag) != 0 { on += 1 }
                    if on > half { smoothed |= flag }
                }
                out[i] = smoothed
            }
            return out
        }
        var prng: UInt64 = 0x50574152
        for len in [0, 1, 2, 3, 4, 5, 6, 7, 8, 17, 64, 128] {
            var arr = [UInt16](repeating: 0, count: len)
            for i in 0..<len {
                prng = prng &* 6364136223846793005 &+ 1442695040888963407
                arr[i] = UInt16(truncatingIfNeeded: prng >> 48) // includes upper bits 10..15
            }
            let fast = ProductionLSEEND.medianSmooth(arr)
            let ref = referenceMedianSmooth(arr)
            precondition(fast == ref, "SWAR medianSmooth mismatch at len=\(len)")
        }

        // 5. MultiArrayFastIO.readFloats bit-exact verification on contiguous Float32 MLMultiArray
        if let arr = try? MLMultiArray(shape: [1, 256], dataType: .float32) {
            let ptr = arr.dataPointer.assumingMemoryBound(to: Float.self)
            var expected = [Float](repeating: 0, count: 256)
            for i in 0..<256 {
                let v = Float(sin(Double(i) * 0.17))
                ptr[i] = v
                expected[i] = v
            }
            let fast = MultiArrayFastIO.readFloats(arr, count: 256)
            precondition(fast == expected, "MultiArrayFastIO.readFloats bit-exact mismatch")
        }

        // 6. FloatCursorBuffer FIFO equivalence under repeated append / appendZeros / popPrefix / dropFirst / drainAll
        var q = FloatCursorBuffer()
        var refQ: [Float] = []
        for step in 0..<60 {
            let chunk = (0..<12_000).map { Float(step * 12_000 + $0) }
            q.append(chunk[...])
            refQ.append(contentsOf: chunk)
            if step % 5 == 0 {
                q.appendZeros(3_200)
                refQ.append(contentsOf: repeatElement(Float(0), count: 3_200))
            }
            let popped = q.popPrefix(16_000)
            let refPop = Array(refQ.prefix(16_000))
            refQ.removeFirst(min(16_000, refQ.count))
            precondition(popped == refPop && q.count == refQ.count, "FloatCursorBuffer pop mismatch at step \(step)")
        }
        q.dropFirst(4_800)
        refQ.removeFirst(min(4_800, refQ.count))
        precondition(q.drainAll() == refQ && q.isEmpty, "FloatCursorBuffer drainAll mismatch")

        print("50WH R2 ProductionEngine checks (SWAR maj5, MultiArrayFastIO.readFloats, FloatCursorBuffer) PASS")
    }

    static func verifyOfflineClustererParityAndSpeed() {
        func makeVec(_ components: [(Int, Float)], dim: Int = 256) -> [Float] {
            var v = [Float](repeating: 0, count: dim)
            for (i, w) in components where i < dim { v[i] = w }
            return v
        }
        // On short meetings there is no singleton post-pass. Compare the
        // cached row updates against exhaustive average-linkage after every
        // potential choice of a tied neighbor.
        func reference(_ vectors: [[Float]]) -> [Int: String] {
            let normalized = vectors.map { v in
                let norm = sqrt(v.reduce(0.0) { $0 + Double($1) * Double($1) })
                return v.map { Double($0) / norm }
            }
            var groups = vectors.indices.map { [$0] }
            while groups.count > 1 {
                var best = -2.0
                var pair = (0, 1)
                for a in groups.indices {
                    for b in (a + 1)..<groups.count {
                        var total = 0.0
                        for i in groups[a] {
                            for j in groups[b] {
                                total += zip(normalized[i], normalized[j]).reduce(0.0) { $0 + $1.0 * $1.1 }
                            }
                        }
                        let score = total / Double(groups[a].count * groups[b].count)
                        if score > best { best = score; pair = (a, b) }
                    }
                }
                if best < 0.42 { break }
                let removed = groups.remove(at: pair.1)
                groups[pair.0].append(contentsOf: removed)
            }
            groups.sort { $0.count != $1.count ? $0.count > $1.count : $0[0] < $1[0] }
            var result: [Int: String] = [:]
            for (i, group) in groups.enumerated() {
                for j in group { result[j] = "g\(i + 1)" }
            }
            return result
        }
        let clusterer = OfflineSpeakerClusterer(threshold: 0.42)
        let cases: [[[Float]]] = [
            [[1,0], [1,1], [0,1]],
            [[1,0,0], [0,1,0], [0,0,1], [1,1,0], [1,0,1], [0,1,1]],
            [[1,1,0], [1,0,1], [0,-1,1], [1,2,0], [2,1,0], [1,-2,1], [1,0,2]],
        ]
        for vectors in cases {
            for start in vectors.indices {
                let rotated = Array(vectors[start...] + vectors[..<start])
                let inputs = rotated.enumerated().map {
                    OfflineSpeakerClusterer.InputItem(origIndex: $0.offset, embedding: $0.element, voicedMS: 4_000)
                }
                precondition(clusterer.cluster(inputs) == reference(rotated), "AHC tie or row-cache regression")
            }
        }
        let malformed: [[Float]] = [[1,0], [1], [], [.nan,0], [1,0]]
        let checked = clusterer.cluster(malformed.enumerated().map {
            .init(origIndex: $0.offset, embedding: $0.element, voicedMS: 4_000)
        })
        precondition(checked == [0:"g1", 4:"g1"], "malformed embeddings must stay unresolved")
        var items: [OfflineSpeakerClusterer.InputItem] = []
        // 4 speakers x 25 segments + 2 distinct singletons = 102 segments
        for spk in 0..<4 {
            for k in 0..<25 {
                let baseDim = spk * 8
                let jitter = Float((k % 5) - 2) * 0.08
                items.append(.init(
                    origIndex: items.count,
                    embedding: makeVec([(baseDim, 1.0), (baseDim + 1, 0.25 + jitter), (baseDim + 2, 0.15)]),
                    voicedMS: 2_500 + k * 50
                ))
            }
        }
        // Exact tie-breaking pair (identical orthogonal basis vectors)
        items.append(.init(origIndex: items.count, embedding: makeVec([(90, 1.0)]), voicedMS: 4_000))
        items.append(.init(origIndex: items.count, embedding: makeVec([(91, 1.0)]), voicedMS: 4_000))
        let assigned = clusterer.cluster(items)
        // Each of the 4 speakers must map cleanly to a single cohesive group of size 25.
        for spk in 0..<4 {
            let groupSet = Set((0..<25).compactMap { assigned[spk * 25 + $0] })
            precondition(groupSet.count == 1, "speaker \(spk) fractured into \(groupSet)")
        }
        let distinctSpeakerGroups = Set((0..<4).compactMap { assigned[$0 * 25] })
        precondition(distinctSpeakerGroups.count == 4, "4 distinct speakers merged into \(distinctSpeakerGroups)")
        precondition(assigned[100] != nil && assigned[101] != nil && assigned[100] != assigned[101],
                     "distinct long guest singletons must stay separate")

        // Large-meeting scale check: 1,200 embedded segments across 8 speakers.
        var largeItems: [OfflineSpeakerClusterer.InputItem] = []
        largeItems.reserveCapacity(1_200)
        for idx in 0..<1_200 {
            let spk = idx % 8
            let base = spk * 16
            let wobble = Float((idx / 8) % 7 - 3) * 0.05
            largeItems.append(.init(
                origIndex: idx,
                embedding: makeVec([(base, 1.0), (base + 1, 0.3 + wobble), (base + 2, 0.12 - wobble)]),
                voicedMS: 2_400
            ))
        }
        let started = ContinuousClock.now
        let largeAssigned = clusterer.cluster(largeItems)
        let elapsed = started.duration(to: .now)
        let largeGroups = Set(largeAssigned.values)
        precondition(largeAssigned.count == 1_200 && largeGroups.count == 8,
                     "1200-segment 8-speaker clustering expected 8 cohesive groups, got \(largeGroups.count) across \(largeAssigned.count) items")
        precondition(elapsed < .seconds(2), "1200-segment offline AHC unexpectedly slow: \(elapsed)")
        print("offline BLAS AHC parity & 1200-segment scale (\(elapsed)) PASS")
    }

    static func verifyPass1SparseIslandPlanner() {
        // 1. Short audio (< 10s) stays on full stream (nil)
        precondition(planPass1Islands(segments: [(1_000, 3_000)], totalDurationMS: 9_000) == nil,
                     "short audio < 10s must stay on full stream")
        // 2. Empty or out-of-bounds segments -> empty island list
        precondition(planPass1Islands(segments: [], totalDurationMS: 60_000) == [],
                     "empty segments must return []")
        precondition(planPass1Islands(segments: [(70_000, 75_000)], totalDurationMS: 60_000) == [],
                     "out-of-bounds segments must return []")
        // 3. Dense track (>= 45% coverage) stays on full stream (nil)
        let denseSegs = (0..<10).map { (startMS: $0 * 10_000, endMS: $0 * 10_000 + 5_000) }
        precondition(planPass1Islands(segments: denseSegs, totalDurationMS: 100_000) == nil,
                     "dense track >= 45% must stay on full stream")
        // 4. Sparse track: two segments separated by 3.5s (<= 4s short-segment fallback window) MUST merge into 1 island,
        // while a third segment 30s later forms a distinct 2nd island.
        let sparse = planPass1Islands(
            segments: [
                (startMS: 10_000, endMS: 14_000),
                (startMS: 17_500, endMS: 19_000),
                (startMS: 60_000, endMS: 64_000),
            ],
            totalDurationMS: 180_000
        )
        precondition(
            sparse == [
                Pass1Island(startStep: 85, endStep: 200),
                Pass1Island(startStep: 585, endStep: 650),
            ],
            "unexpected sparse island plan: \(String(describing: sparse))"
        )
        // 5. Boundary clamping at start (0) and end (totalSteps)
        let clamped = planPass1Islands(
            segments: [(startMS: 200, endMS: 2_000), (startMS: 178_500, endMS: 179_800)],
            totalDurationMS: 180_000
        )
        precondition(
            clamped == [
                Pass1Island(startStep: 0, endStep: 30),
                Pass1Island(startStep: 1770, endStep: 1800),
            ],
            "unexpected boundary-clamped islands: \(String(describing: clamped))"
        )
        print("Pass-1 sparse island planner (dense guard, 6s merge / 4s fallback preservation, boundary clamping) PASS")
    }

    static func verifyOfflineClustererN5000BLASEquivalence() {
        // Exact Double reference of the N > 1500 micro-clustering compression step to verify
        // 100% deterministic equivalence of the flat Float32 vDSP_mmul + Double boundary path,
        // including adversarial values at 0.78 +/- 1e-7 and exact equal-score ties!
        let dim = 256
        var rng: UInt64 = 0x5234424C4153
        func nextSigned() -> Double {
            rng = rng &* 6364136223846793005 &+ 1442695040888963407
            return Double(Int64(bitPattern: rng) >> 11) * (1.0 / Double(1 << 52))
        }
        func makeUnit(_ raw: [Double]) -> [Float] {
            let norm = sqrt(raw.reduce(0.0) { $0 + $1 * $1 })
            return raw.map { Float($0 / norm) }
        }
        let numCenters = 1_200
        var centers: [[Double]] = []
        centers.reserveCapacity(numCenters)
        for _ in 0..<numCenters {
            var v = [Double](repeating: 0.0, count: dim)
            for d in 0..<dim { v[d] = nextSigned() }
            let norm = sqrt(v.reduce(0.0) { $0 + $1 * $1 })
            centers.append(v.map { $0 / norm })
        }
        // Build 5,000 items including adversarial exact-0.78 boundary vectors and exact ties
        var items: [OfflineSpeakerClusterer.InputItem] = []
        items.reserveCapacity(5_000)
        // Adversarial pair 0,1: orthogonal e0, e1; item 2 is exact tie (0.85, 0.85) -> ties both;
        // item 3 sits at cos(e0) = 0.7800001 (just above 0.78); item 4 sits at cos(e0) = 0.7799999 (just below 0.78).
        var e0 = [Double](repeating: 0, count: dim); e0[0] = 1.0
        var e1 = [Double](repeating: 0, count: dim); e1[1] = 1.0
        var tie01 = [Double](repeating: 0, count: dim); tie01[0] = 0.70710678; tie01[1] = 0.70710678
        var justAbove = [Double](repeating: 0, count: dim); justAbove[0] = 0.7800001; justAbove[2] = sqrt(1.0 - 0.7800001 * 0.7800001)
        var justBelow = [Double](repeating: 0, count: dim); justBelow[0] = 0.7799999; justBelow[3] = sqrt(1.0 - 0.7799999 * 0.7799999)
        let advVecs = [e0, e1, tie01, justAbove, justBelow]
        for (i, v) in advVecs.enumerated() {
            items.append(.init(origIndex: i, embedding: makeUnit(v), voicedMS: 3_000))
        }
        for i in advVecs.count..<5_000 {
            let base = centers[i % numCenters]
            var v = [Double](repeating: 0.0, count: dim)
            for d in 0..<dim { v[d] = base[d] + nextSigned() * 0.05 }
            items.append(.init(origIndex: i, embedding: makeUnit(v), voicedMS: 3_000))
        }

        // Reference exact Double micro-clustering on the same inputs (verifying micro-cluster membership bit-for-bit!)
        func refUnit(_ v: [Float]) -> [Double] {
            let d = v.map(Double.init)
            let norm = sqrt(d.reduce(0.0) { $0 + $1 * $1 })
            return norm > 1e-12 ? d.map { $0 / norm } : [Double](repeating: 0, count: d.count)
        }
        func refNorm(_ d: [Double]) -> [Double] {
            let norm = sqrt(d.reduce(0.0) { $0 + $1 * $1 })
            return norm > 1e-12 ? d.map { $0 / norm } : d
        }
        let refUnitVecs = items.map { refUnit($0.embedding) }
        var refSums: [[Double]] = []
        var refCentroids: [[Double]] = []
        var refSizes: [Int] = []
        var refMembers: [[Int]] = []
        let tRef0 = DispatchTime.now().uptimeNanoseconds
        for idx in 0..<items.count {
            let u = refUnitVecs[idx]
            var bestM: Int?
            var bestS = 0.78
            var bestOverallM: Int?
            var bestOverallS = -2.0
            for m in 0..<refCentroids.count {
                var s = 0.0
                vDSP_dotprD(refCentroids[m], 1, u, 1, &s, vDSP_Length(dim))
                if s > bestOverallS { bestOverallS = s; bestOverallM = m }
                if s >= bestS { bestS = s; bestM = m }
            }
            if let m = bestM {
                refMembers[m].append(idx)
                refSizes[m] += 1
                vDSP_vaddD(refSums[m], 1, u, 1, &refSums[m], 1, vDSP_Length(dim))
                refCentroids[m] = refNorm(refSums[m])
            } else if refCentroids.count < 1_500 {
                refMembers.append([idx])
                refSums.append(u)
                refSizes.append(1)
                refCentroids.append(u)
            } else if let m = bestOverallM {
                refMembers[m].append(idx)
                refSizes[m] += 1
                vDSP_vaddD(refSums[m], 1, u, 1, &refSums[m], 1, vDSP_Length(dim))
                refCentroids[m] = refNorm(refSums[m])
            }
        }
        let refMicroMS = Double(DispatchTime.now().uptimeNanoseconds - tRef0) / 1_000_000.0

        // Run production OfflineSpeakerClusterer (which compresses via flat Float32 vDSP_mmul + Double boundary check)
        let prodClusterer = OfflineSpeakerClusterer(threshold: 0.42)
        let tProd0 = DispatchTime.now().uptimeNanoseconds
        let prodAssigned = prodClusterer.cluster(items)
        let prodTotalMS = Double(DispatchTime.now().uptimeNanoseconds - tProd0) / 1_000_000.0
        precondition(prodAssigned.count == 5_000, "expected 5000 clustered items, got \(prodAssigned.count)")

        // Verify exact partition identity of all 5,000 items' micro-clusters against reference Double loop!
        // Setting threshold=0.999 & absorbThreshold=0.999 prevents post-micro AHC/absorption so clusters == micro-clusters.
        let microOnlyClusterer = OfflineSpeakerClusterer(
            threshold: 0.999,
            absorbThreshold: 0.999,
            distinctGuestMaxSim: 0.999,
            distinctGuestMinVoicedMS: 0,
            maxDistinctSingletonGuests: 2_000
        )
        let microAssigned = microOnlyClusterer.cluster(items)
        precondition(microAssigned.count == 5_000, "expected 5000 micro-assigned items, got \(microAssigned.count)")
        var prodPartition: [String: [Int]] = [:]
        for (origIdx, gid) in microAssigned {
            prodPartition[gid, default: []].append(origIdx)
        }
        let prodSets = Set(prodPartition.values.map { $0.sorted() })
        let refSets = Set(refMembers.map { $0.sorted() })
        precondition(prodSets == refSets, "N=5000 flat Float32 vDSP_mmul micro-cluster partition diverged from exact Double reference!")
        precondition(microAssigned[3] == microAssigned[0], "0.7800001 must merge with e0 at 0.78 micro-cluster threshold")
        precondition(microAssigned[4] != microAssigned[0], "0.7799999 must NOT merge with e0 at 0.78 micro-cluster threshold")
        print(String(format: "offline N=5000 flat Float32 vDSP_mmul + Double boundary 100%% exact partition parity PASS (refMicro=%.1fms, prodTotal=%.1fms)", refMicroMS, prodTotalMS))
    }

    static func main() throws {
        verifyOnlineClustererAndCompaction()
        LiveAudioState.verifyLockDecoupledPeekAndFlush()
        verifyOfflineClustererParityAndSpeed()
        verifyPass1SparseIslandPlanner()
        verifyOfflineClustererN5000BLASEquivalence()
        guard CommandLine.arguments.count > 1 else { return }
        let models = URL(fileURLWithPath: CommandLine.arguments[1])
        let state = try LiveAudioState(lseend: ProductionLSEEND(modelDir: models))
        state.verifyCoveragePrecedesOverlap()
        let realState = try LiveAudioState(lseend: ProductionLSEEND(modelDir: models))
        realState.verifyRealModelShortWindowsAndResidualCap()
    }
}
