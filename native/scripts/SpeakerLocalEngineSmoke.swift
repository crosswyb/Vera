import Foundation
import AudioCore

@main
struct SpeakerLocalEngineSmoke {
    static func main() throws {
        // 1. Verify pinned CoreML manifest integrity (exact byte counts & sha256 hex length)
        precondition(SpeakerModelManifest.files.count == 15, "manifest must pin all 15 CoreML files")
        precondition(SpeakerModelManifest.totalBytes == 59_872_965, "pinned total bytes mismatch: \(SpeakerModelManifest.totalBytes)")
        for file in SpeakerModelManifest.files {
            precondition(file.sha256.count == 64, "invalid sha256 length for \(file.localPath)")
            precondition(file.bytes > 0, "invalid byte count for \(file.localPath)")
            precondition(!file.localPath.contains(".."), "path traversal in manifest")
        }

        // 2. Verify production local suggestion matcher (default SpeakerMatcher() stays fail-closed,
        // verified by test-speaker-matcher.sh; here verify local suggestion thresholds & rules)
        precondition(SpeakerMatcher.localSuggestionFloor == 0.62, "unexpected localSuggestionFloor")
        precondition(SpeakerMatcher.localSuggestionMargin == 0.08, "unexpected localSuggestionMargin")

        func vec256(_ c0: Float, _ c1: Float, _ c2: Float = 0) -> [Float] {
            var v = [Float](repeating: 0, count: 256)
            v[0] = c0
            v[1] = c1
            v[2] = c2
            return v
        }

        let unitA = vec256(1, 0)
        let unitB = vec256(0, 1)
        let nearA = vec256(0.92, 0.39) // cosine with unitA = 0.92 >= 0.62, margin vs B = 0.53 >= 0.08
        let ambiguousAB = vec256(0.71, 0.70) // margin = 0.01 < 0.08 -> must stay nil!
        let weakA = vec256(0.55, 0.0, 0.835) // cosine = 0.55 < 0.62 -> must stay nil!

        let templates: [String: [[Float]]] = [
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": [unitA],
            "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb": [unitB],
        ]

        // Wrong-dimension query must fail closed
        precondition(SpeakerMatcher.matchLocalEmbedding(queries: [[1, 0, 0, 0]], templatesByProfile: templates) == nil, "wrong dim must be nil")

        guard let strong = SpeakerMatcher.matchLocalEmbedding(queries: [nearA], templatesByProfile: templates) else {
            fatalError("Expected strong local suggestion for nearA")
        }
        precondition(strong.profileID == "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "wrong profile matched")
        precondition(strong.confidenceBand == "high", "expected high confidence band for 0.92")

        let rejected = SpeakerMatcher.matchLocalEmbedding(
            queries: [nearA],
            templatesByProfile: templates,
            rejectedProfileIDs: ["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]
        )
        precondition(rejected == nil, "rejected profile must not be suggested again")

        let amb = SpeakerMatcher.matchLocalEmbedding(queries: [ambiguousAB], templatesByProfile: templates)
        precondition(amb == nil, "ambiguous margin must stay anonymous")

        let weak = SpeakerMatcher.matchLocalEmbedding(queries: [weakA], templatesByProfile: templates)
        precondition(weak == nil, "below-floor similarity must stay anonymous")

        print("SpeakerLocalEngineSmoke: manifest + matcher checks passed")
    }
}
