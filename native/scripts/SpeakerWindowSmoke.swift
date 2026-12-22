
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
        print("live window: 70%/80% coverage, 100% overlap, 1499/1500 ms PASS")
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
