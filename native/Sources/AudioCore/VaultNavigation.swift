import Foundation

/// Navigation only. Resolving these opaque handles still requires the authenticated backend.
public struct VaultNavigation: Equatable, Sendable {
    public let meeting: String
    public let anchor: String

    public init?(_ url: URL) {
        guard let parts = URLComponents(url: url, resolvingAgainstBaseURL: false),
              parts.scheme == "vera", parts.host == "open",
              parts.user == nil, parts.password == nil, parts.port == nil,
              parts.percentEncodedQuery == nil, parts.percentEncodedFragment == nil else { return nil }
        let raw = parts.percentEncodedPath.components(separatedBy: "/")
        guard raw.count == 3, raw[0].isEmpty,
              Self.isHandle(raw[1]), Self.isHandle(raw[2]) else { return nil }
        self.meeting = raw[1]
        self.anchor = raw[2]
    }

    public static func isHandle(_ string: String) -> Bool {
        (1...120).contains(string.utf8.count) && string.utf8.allSatisfy {
            (65...90).contains($0) || (97...122).contains($0) || (48...57).contains($0) || $0 == 45 || $0 == 95
        }
    }

    private static let unreserved = CharacterSet(charactersIn: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")

    /// A stable vault ID is verified by the owner and backend against this particular published page.
    /// Only a known, uniquely present block is returned by the backend.
    public static func obsidianBlock(vault: String, fileWithAnchor: String, expectedBlock: String) -> URL? {
        guard vault.utf8.count == 16, vault.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }), isHandle(expectedBlock),
              fileWithAnchor.hasSuffix(".md#^" + expectedBlock), !fileWithAnchor.hasPrefix("/"),
              !fileWithAnchor.contains("\\"), fileWithAnchor.components(separatedBy:"#").count == 2,
              fileWithAnchor.utf8.count < 4096,
              !fileWithAnchor.unicodeScalars.contains(where:{ CharacterSet.controlCharacters.contains($0) }),
              !fileWithAnchor.components(separatedBy:"/").contains(where:{ $0.isEmpty || $0 == "." || $0 == ".." }),
              let file = fileWithAnchor.addingPercentEncoding(withAllowedCharacters:unreserved) else { return nil }
        return URL(string:"obsidian://open?vault=" + vault + "&file=" + file)
    }

    /// A file URL is received only from server-side grant + receipt resolution.
    public static func obsidianFile(_ path: String) -> URL? {
        guard path.hasPrefix("/"), path.utf8.count <= 4096,
              !path.unicodeScalars.contains(where: { CharacterSet.controlCharacters.contains($0) }),
              !path.components(separatedBy: "/").contains(where: { $0 == ".." || $0 == "." }),
              URL(fileURLWithPath: path).pathExtension.lowercased() == "md" else { return nil }
        guard let value = path.addingPercentEncoding(withAllowedCharacters:unreserved) else { return nil }
        return URL(string:"obsidian://open?path=" + value)
    }
}
