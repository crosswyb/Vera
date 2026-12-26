#if VERA_SPEAKER_QA && VERA_SPEAKER_VAULT_LAB
import Darwin
import Foundation

/// Exercises the unchanged DesktopHost coordinator outside AppKit. This does
/// not stand in for clicking the same actions in the isolated product UI.
@main enum SpeakerQAVaultCoordinatorSmoke {
    struct Input: Decodable { let workspace: String; let port: Int; let agent: String; let token: String; let pollMs: Int? }
    static func main() async {
        do {
            let data = FileHandle.standardInput.readDataToEndOfFile()
            guard data.count <= 4096 else { exit(64) }
            let args = try JSONDecoder().decode(Input.self,from:data)
            let workspace = URL(fileURLWithPath:args.workspace,isDirectory:true)
            let pollInterval: Duration = args.pollMs.map { .milliseconds(max(10, min(10_000, $0))) } ?? .seconds(2)
            let worker = try SpeakerQAVaultCoordinator(workspace:workspace,
                output:workspace.appendingPathComponent("meetings",isDirectory:true),
                port:args.port,agent:args.agent,token:args.token,pollInterval:pollInterval)
            await worker.serve {
                FileHandle.standardOutput.write(Data([1]))
            }
        } catch { exit(65) }
    }
}
#endif
