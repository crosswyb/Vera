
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
        print("live window: 70%/80% coverage, 100% overlap, partial-mask gate, maskEpoch reset PASS")
    }
}

@main
private struct SpeakerWindowSmoke {
    static func main() throws {
        let models = URL(fileURLWithPath: CommandLine.arguments[1])
        let state = try LiveAudioState(lseend: ProductionLSEEND(modelDir: models))
        state.verifyCoveragePrecedesOverlap()
    }
}
