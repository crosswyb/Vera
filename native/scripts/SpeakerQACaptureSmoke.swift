#if VERA_SPEAKER_QA && VERA_SPEAKER_WORKER_LAB
import Foundation

@main enum SpeakerQACaptureSmoke {
    @MainActor static func main() async throws {
        guard CommandLine.arguments.count == 4 else { throw NSError(domain:"fixture-arguments",code:1) }
        let root = URL(fileURLWithPath:CommandLine.arguments[1],isDirectory:true)
        let worker = URL(fileURLWithPath:CommandLine.arguments[2])
        let model = URL(fileURLWithPath:CommandLine.arguments[3],isDirectory:true)
        let result = try await SpeakerQACaptureHarness.run(root:root,worker:worker,model:model)
        let missing = try await SpeakerQACaptureHarness.run(root:root,worker:nil,model:nil)
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys]
        for report in [result,missing] {
            print(String(decoding:try encoder.encode(report),as:UTF8.self))
            guard report.baselineFrames == 19_200, report.activeFrames == 19_200,
                  report.withdrawnFrames == 19_200, report.identicalTail,
                  report.recordingEvents == [1,1,1], report.noIdentityOutput,
                  report.noMicrophoneRequested, report.windowsAfterWithdrawal == 0 else {
                throw NSError(domain:"capture-lineage",code:1)
            }
        }
        guard result.modelMode == "pinned_coreml", result.finalFrame == 19_200,
              result.windowsBeforeStop == 15, result.authorizedTailWindows == 9,
              result.windowsBeforeWithdrawal > 0, missing.finalFrame == nil,
              missing.modelMode == "model_unavailable" else {
            throw NSError(domain:"worker-tail-or-withdrawal",code:1)
        }
        print("PASS: same native capture as QA menu, sealed original audio, scoped CoreML tail, atomic withdrawal, unavailable model fallback.")
    }
}
#endif
