import Foundation
import XCTest
@testable import AudioCore

final class VaultNavigationTests: XCTestCase {
    func testOpaqueRouteCannotCarryCommandsOrPaths() throws {
        let route = try XCTUnwrap(VaultNavigation(URL(string:"vera://open/me_abc/s-x")!))
        XCTAssertEqual(route.meeting, "me_abc")
        XCTAssertEqual(route.anchor,"s-x")
        for item in ["vera://evil/m/s", "vera://open/m/s?play=1", "vera://open/m/s#x", "vera://u@open/m/s", "vera://open:99/m/s", "vera://open/m/%2Ftmp", "vera://open/m/..", "vera://open/m/s/extra"] {
            XCTAssertNil(VaultNavigation(URL(string:item)!))
        }
    }
    func testFileOnlyAndCorrectPercentEncoding() throws {
        let path = "/tmp/合成 库/100% #一.md"
        let item = try XCTUnwrap(URLComponents(url: XCTUnwrap(VaultNavigation.obsidianFile(path)), resolvingAgainstBaseURL:false))
        XCTAssertEqual(item.scheme,"obsidian")
        XCTAssertEqual(item.host,"open")
        XCTAssertEqual(item.queryItems,[URLQueryItem(name:"path",value:path)])
        XCTAssertNil(VaultNavigation.obsidianFile("relative.md"))
        XCTAssertNil(VaultNavigation.obsidianFile("/tmp/../outside.md"))
        XCTAssertNil(VaultNavigation.obsidianFile("/tmp/file.plugin"))
    }
}
