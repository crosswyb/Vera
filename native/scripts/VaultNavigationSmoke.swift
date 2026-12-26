@testable import AudioCore
import Foundation

@main enum VaultNavigationSmoke {
    static func main() {
        let valid = URL(string:"vera://open/1f2c3d/s-cafe")!
        precondition(VaultNavigation(valid)?.meeting == "1f2c3d")
        precondition(VaultNavigation(valid)?.anchor == "s-cafe")
        precondition(VaultNavigation(URL(string:"vera://open/a/current")!)?.anchor == "current")
        let invalid = ["https://open/a/b", "vera://other/a/b", "vera://u@open/a/b", "vera://open:17/a/b", "vera://open/a/b#path", "vera://open/a/b?play=1", "vera://open/a/%2E%2E", "vera://open/a/%2Ftmp", "vera://open/a//b", "vera://open//b", "vera://open/a/b/c"]
        for route in invalid { precondition(VaultNavigation(URL(string:route)!) == nil) }
        for path in ["relative.md","/tmp/../private.md","/tmp/file.plugin", "/tmp/\n.md"] {
            precondition(VaultNavigation.obsidianFile(path) == nil)
        }
        let path = "/tmp/合成 空格/50% 和 # 标记.md"
        let link = VaultNavigation.obsidianFile(path)!
        precondition(URLComponents(url:link,resolvingAgainstBaseURL:false)?.queryItems == [URLQueryItem(name:"path",value:path)])
        let encodedBlock = VaultNavigation.obsidianBlock(vault:"abcdef0123456789", fileWithAnchor:"销售/附件 + 50% & A.md#^t-2", expectedBlock:"t-2")!
        precondition(encodedBlock.absoluteString.contains("%2B"))
        precondition(URLComponents(url:encodedBlock,resolvingAgainstBaseURL:false)?.queryItems?.last?.value == "销售/附件 + 50% & A.md#^t-2")
        precondition(VaultNavigation.obsidianBlock(vault:"同名库",fileWithAnchor:"p.md#^t-2",expectedBlock:"t-2")==nil)
        precondition(VaultNavigation.obsidianBlock(vault:"abcdef0123456789",fileWithAnchor:"../p.md#^t-2",expectedBlock:"t-2")==nil)
        precondition(VaultNavigation.obsidianBlock(vault:"abcdef0123456789",fileWithAnchor:"p.md#^t-2",expectedBlock:"t-3")==nil)
        print("Block route: stable ID + exact block 2, denials 3 passed.")
        print("VaultNavigation: valid routes 3, denials 15, encoded exact file 1 passed (no App launched).")
    }
}
