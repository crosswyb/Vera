import CryptoKit
import Foundation
import Security
import zlib

struct VeraUpdateError: LocalizedError {
    let message: String
    var errorDescription: String? { message }
}

enum VeraUpdatePreparationFailure: LocalizedError {
    case archive(Error)
    case validation(Error)

    var errorDescription: String? {
        switch self {
        case let .archive(error), let .validation(error): return error.localizedDescription
        }
    }
}

enum VeraUpdatePreparationStage: String {
    case downloading, verifying
}

/// Only release archives from the existing official feed enter this pipeline.
enum VeraUpdatePackage {
    static var cacheDirectory: URL {
        FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("com.zsjh.workbench/Updates", isDirectory: true)
    }

    @MainActor
    static func prepare(_ release: VeraRelease, progress: @escaping (Int64, Int64) -> Void,
                        stageChanged: @MainActor (VeraUpdatePreparationStage) -> Void = { _ in },
                        cache: URL = cacheDirectory, currentApp: URL = Bundle.main.bundleURL) async throws -> URL {
        let directory = cache.appendingPathComponent(release.tag_name + "-" + release.archive.sha256.prefix(12), isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true,
                                              attributes: [.posixPermissions: 0o700])
        let archive = directory.appendingPathComponent("update.zip")
        let size = release.archive.size ?? 0
        if !FileManager.default.fileExists(atPath: archive.path) {
            stageChanged(.downloading)
            let space = try directory.resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey])
                .volumeAvailableCapacityForImportantUsage ?? 0
            guard space > size * 4 + 100_000_000 else { throw VeraUpdateError(message: "磁盘空间不足，请清理后重试。") }
            guard let url = release.archive.downloadURL else { throw VeraRelease.Failure.invalidRelease }
            try await VeraArchiveDownload.fetch(url, to: archive, expectedSize: size, progress: progress)
        }
        stageChanged(.verifying)
        // Hashing, extraction and signature checks must not block audio or the UI.
        return try await Task.detached(priority: .utility) {
            do { try verifyArchive(archive, expectedSize: size, sha256: release.archive.sha256) }
            catch {
                try? FileManager.default.removeItem(at: archive)
                throw VeraUpdatePreparationFailure.archive(error)
            }
            let payload = directory.appendingPathComponent("payload", isDirectory: true)
            do {
                if FileManager.default.fileExists(atPath: payload.path) { try FileManager.default.removeItem(at: payload) }
                try FileManager.default.createDirectory(at: payload, withIntermediateDirectories: true)
                let app = try extractArchive(archive, to: payload)
                try validate(app, build: release.build, version: String(release.tag_name.dropFirst().components(separatedBy: "-build")[0]),
                             team: signingTeam(currentApp))
                return app
            } catch {
                try? FileManager.default.removeItem(at: payload)
                throw VeraUpdatePreparationFailure.validation(error)
            }
        }.value
    }

    static func extractArchive(_ archive: URL, to payload: URL) throws -> URL {
        let input = try FileHandle(forReadingFrom: archive)
        defer { try? input.close() }
        return try DistributionZIP(input: input).extract(to: payload)
    }

    static func verifyArchive(_ archive: URL, expectedSize: Int64, sha256: String) throws {
        let attributes = try FileManager.default.attributesOfItem(atPath: archive.path)
        guard (attributes[.size] as? NSNumber)?.int64Value == expectedSize else {
            throw VeraUpdateError(message: "下载未完成或文件大小不符，请重新下载。")
        }
        let handle = try FileHandle(forReadingFrom: archive)
        defer { try? handle.close() }
        var hash = SHA256()
        while let chunk = try handle.read(upToCount: 1_048_576), !chunk.isEmpty { hash.update(data: chunk) }
        guard hash.finalize().map({ String(format: "%02x", $0) }).joined() == sha256 else {
            throw VeraUpdateError(message: "更新包校验不通过，请重新下载。")
        }
    }

    static func signingTeam(_ app: URL) throws -> String {
        var code: SecStaticCode?
        var information: CFDictionary?
        guard SecStaticCodeCreateWithPath(app as CFURL, [], &code) == errSecSuccess, let code,
              SecCodeCopySigningInformation(code, SecCSFlags(rawValue: kSecCSSigningInformation), &information) == errSecSuccess,
              let values = information as? [String: Any], let team = values[kSecCodeInfoTeamIdentifier as String] as? String,
              team.range(of: "^[A-Z0-9]{10}$", options: .regularExpression) != nil else {
            throw VeraUpdateError(message: "当前 App 没有正式签名，无法自动安装更新。")
        }
        return team
    }

    static func validate(_ app: URL, build: Int, version: String, team: String) throws {
        guard let bundle = Bundle(url: app), bundle.bundleIdentifier == "com.zsjh.workbench",
              bundle.object(forInfoDictionaryKey: "CFBundleVersion") as? String == String(build),
              bundle.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String == version else {
            throw VeraUpdateError(message: "更新包的应用身份或版本不符。")
        }
        let root = app.resolvingSymlinksInPath().path + "/"
        guard let files = FileManager.default.enumerator(at: app, includingPropertiesForKeys: [.isSymbolicLinkKey]) else {
            throw VeraUpdateError(message: "无法读取更新包。")
        }
        for case let file as URL in files {
            if try file.resourceValues(forKeys: [.isSymbolicLinkKey]).isSymbolicLink == true,
               !file.resolvingSymlinksInPath().path.hasPrefix(root) {
                throw VeraUpdateError(message: "更新包包含指向应用之外的链接。")
            }
        }
        guard team.range(of: "^[A-Z0-9]{10}$", options: .regularExpression) != nil else { throw VeraRelease.Failure.invalidRelease }
        var code: SecStaticCode?
        var requirement: SecRequirement?
        let identity = "anchor apple generic and identifier \"com.zsjh.workbench\" and certificate leaf[subject.OU] = \"\(team)\""
        let flags = SecCSFlags(rawValue: kSecCSStrictValidate | kSecCSCheckNestedCode | kSecCSCheckAllArchitectures)
        guard SecStaticCodeCreateWithPath(app as CFURL, [], &code) == errSecSuccess, let code,
              SecRequirementCreateWithString(identity as CFString, [], &requirement) == errSecSuccess,
              SecStaticCodeCheckValidity(code, flags, requirement) == errSecSuccess else {
            throw VeraUpdateError(message: "更新包签名不正确，或与当前 App 的开发者不一致。")
        }
        try run("/usr/sbin/spctl", ["--assess", "--type", "execute", app.path])
    }

    static func run(_ executable: String, _ arguments: [String]) throws {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: executable)
        process.arguments = arguments
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        try process.run()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else {
            throw VeraUpdateError(message: "更新包验证或安装未完成（\(URL(fileURLWithPath: executable).lastPathComponent)，\(process.terminationStatus)），请重试。")
        }
    }
}

/// Only the classic, single-volume ZIP subset produced by package-distribution.sh.
/// Use the same bounded directory for validation and extraction. No general archive
/// tool gets to interpret extra fields, create links or write sparse files.
private struct DistributionZIP {
    let input: FileHandle
    private let invalid = VeraUpdateError(message: "更新包格式无效或超过安全限制，已停止安装。")

    private struct Entry {
        let name: String
        let method: Int
        let compressed: Int
        let expanded: Int
        let checksum: Int
        let executable: Bool
        let offset: Int
    }

    private func read(_ count: Int, at offset: Int? = nil) throws -> Data {
        if let offset { try input.seek(toOffset: UInt64(offset)) }
        // Drain Foundation's temporary read buffers even in a long-lived utility task.
        let result = try autoreleasepool { try input.read(upToCount: count) }
        guard let bytes = result, bytes.count == count else { throw invalid }
        return bytes
    }

    func extract(to payload: URL) throws -> URL {
        let size = try input.seekToEnd()
        guard size >= 22, size <= 1_073_741_824 else { throw invalid }
        let end = try read(22, at: Int(size) - 22)
        let count = end.word(10)
        let directorySize = end.dword(12)
        let directory = end.dword(16)
        guard end.dword(0) == 0x06054b50, end.dword(4) == 0, end.word(20) == 0,
              end.word(8) == count, count <= 4_096, directorySize <= 4 * 1_024 * 1_024,
              directory + directorySize == Int(size) - 22 else { throw invalid }

        var entries: [Entry] = []
        var directories = Set<String>()
        var cursor = directory
        var total = 0
        var compressedTotal = 0
        for _ in 0..<count {
            let header = try read(46, at: cursor)
            let length = header.word(28)
            let method = header.word(10)
            let compressed = header.dword(20)
            let expanded = header.dword(24)
            cursor += 46 + length + header.word(30) + header.word(32)
            total += expanded
            compressedTotal += compressed
            guard header.dword(0) == 0x02014b50, header.word(34) == 0,
                  header.word(8) & ~0x0808 == 0, method == 8 || (method == 0 && compressed == expanded),
                  cursor <= directory + directorySize, compressedTotal <= directory,
                  expanded <= 256 * 1_024 * 1_024, total <= 512 * 1_024 * 1_024,
                  (1...1_024).contains(length),
                  let name = String(data: try read(length), encoding: .utf8),
                  !name.utf8.contains(0), !name.utf8.contains(0x5c)
            else { throw invalid }
            // Match POSIX separators byte-for-byte, independently of grapheme boundaries.
            let isDirectory = name.utf8.last == 0x2f
            let path = name.utf8.dropLast(isDirectory ? 1 : 0)
            let parts = path.split(separator: 0x2f, omittingEmptySubsequences: false).map { String(decoding: $0, as: UTF8.self) }
            guard parts.count <= 24, !parts.contains(""), !parts.contains("."), !parts.contains("..") else { throw invalid }
            // Finder metadata, the guide and the Applications link are never written.
            if parts.first == "__MACOSX" || name == "Applications" || name == "安装与首次使用.md" { continue }
            let mode = header.word(40)
            let type = mode & 0o170000
            guard parts.first == "真实交互.app", isDirectory || parts.count > 1,
                  type == 0 || type == (isDirectory ? 0o040000 : 0o100000)
            else { throw invalid }
            // Intermediate directories need not have their own ZIP records.
            var parent = ""
            for part in parts.dropLast(isDirectory ? 0 : 1) {
                parent += part + "/"
                directories.insert(parent)
                guard directories.count <= 4_096 else { throw invalid }
            }
            entries.append(Entry(name: name, method: method, compressed: compressed, expanded: expanded,
                                 checksum: header.dword(16), executable: mode & 0o111 != 0,
                                 offset: header.dword(42)))
        }
        guard cursor == directory + directorySize, !entries.isEmpty else { throw invalid }
        // Include cache hits. Leave room for filesystem overhead and other user work.
        let capacity = try payload.resourceValues(forKeys: [.volumeAvailableCapacityKey]).volumeAvailableCapacity ?? 0
        guard capacity > total + 128 * 1_024 * 1_024 else {
            throw VeraUpdateError(message: "磁盘空间不足，请清理后重试。")
        }
        for entry in entries {
            let url = payload.appendingPathComponent(entry.name)
            if entry.name.hasSuffix("/") {
                try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
                continue
            }
            let local = try read(30, at: entry.offset)
            let offset = entry.offset + 30 + local.word(26) + local.word(28)
            guard local.dword(0) == 0x04034b50, local.word(8) == entry.method,
                  local.word(26) == entry.name.utf8.count, offset + entry.compressed <= directory,
                  try read(local.word(26)) == Data(entry.name.utf8) else { throw invalid }
            try input.seek(toOffset: UInt64(offset))
            try write(entry, to: url)
        }
        return payload.appendingPathComponent("真实交互.app", isDirectory: true)
    }

    private func write(_ entry: Entry, to url: URL) throws {
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        let fd = open(url.path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, entry.executable ? 0o755 : 0o644)
        guard fd >= 0 else { throw invalid }
        let output = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        var remaining = entry.expanded
        var checksum: uLong = 0
        func emit(_ bytes: Data) throws {
            // The central directory limits the aggregate. Enforce each share on
            // actual bytes before writing, even if a header understates its size.
            guard bytes.count <= remaining else { throw invalid }
            remaining -= bytes.count
            checksum = bytes.withUnsafeBytes { crc32(checksum, $0.bindMemory(to: Bytef.self).baseAddress, uInt(bytes.count)) }
            try output.write(contentsOf: bytes)
        }

        let chunk = 64 * 1_024
        var stream = z_stream()
        let deflated = entry.method == 8
        if deflated {
            guard inflateInit2_(&stream, -MAX_WBITS, ZLIB_VERSION, Int32(MemoryLayout<z_stream>.size)) == Z_OK
            else { throw invalid }
        }
        defer { if deflated { inflateEnd(&stream) } }
        var unread = entry.compressed
        var status = Z_OK
        while unread > 0 {
            var bytes = try read(min(chunk, unread))
            unread -= bytes.count
            if !deflated {
                try emit(bytes)
                continue
            }
            try bytes.withUnsafeMutableBytes { source in
                stream.next_in = source.bindMemory(to: Bytef.self).baseAddress
                stream.avail_in = uInt(source.count)
                repeat {
                    var buffer = Data(count: chunk)
                    status = buffer.withUnsafeMutableBytes { target in
                        stream.next_out = target.bindMemory(to: Bytef.self).baseAddress
                        stream.avail_out = uInt(target.count)
                        return inflate(&stream, Z_NO_FLUSH)
                    }
                    guard status == Z_OK || status == Z_STREAM_END else { throw invalid }
                    if stream.avail_out < chunk { try emit(buffer.prefix(chunk - Int(stream.avail_out))) }
                    if status == Z_STREAM_END {
                        guard unread == 0, stream.avail_in == 0 else { throw invalid }
                        break
                    }
                } while stream.avail_in > 0 || unread == 0
            }
        }
        guard (!deflated || status == Z_STREAM_END), remaining == 0, checksum == entry.checksum else { throw invalid }
        try output.close()
    }
}

private extension Data {
    // Only used on fixed-length ZIP headers after read(_:at:) checked their exact size.
    func word(_ offset: Int) -> Int {
        withUnsafeBytes { Int(UInt16(littleEndian: $0.loadUnaligned(fromByteOffset: offset, as: UInt16.self))) }
    }

    func dword(_ offset: Int) -> Int {
        withUnsafeBytes { Int(UInt32(littleEndian: $0.loadUnaligned(fromByteOffset: offset, as: UInt32.self))) }
    }
}

final class VeraArchiveDownload: NSObject, URLSessionDownloadDelegate, @unchecked Sendable {
    let destination: URL
    let expectedSize: Int64
    let progress: (Int64, Int64) -> Void
    private let progressThrottle = VeraDownloadProgressThrottle(interval: .milliseconds(125))
    var continuation: CheckedContinuation<Void, Error>?
    var failure: Error?
    var saved = false

    init(destination: URL, expectedSize: Int64, progress: @escaping (Int64, Int64) -> Void) {
        self.destination = destination
        self.expectedSize = expectedSize
        self.progress = progress
    }

    static func fetch(_ url: URL, to destination: URL, expectedSize: Int64,
                      progress: @escaping (Int64, Int64) -> Void) async throws {
        try await VeraRelease.retryNetworkRequest {
            try await fetchOnce(url, to: destination, expectedSize: expectedSize, progress: progress)
        }
    }

    private static func fetchOnce(_ url: URL, to destination: URL, expectedSize: Int64,
                                  progress: @escaping (Int64, Int64) -> Void) async throws {
        progress(0, expectedSize)
        let delegate = VeraArchiveDownload(destination: destination, expectedSize: expectedSize, progress: progress)
        let configuration = URLSessionConfiguration.ephemeral
        configuration.timeoutIntervalForRequest = 30
        configuration.timeoutIntervalForResource = 30 * 60
        let session = URLSession(configuration: configuration, delegate: delegate, delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        try await withCheckedThrowingContinuation { continuation in
            delegate.continuation = continuation
            var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData)
            request.setValue("application/octet-stream", forHTTPHeaderField: "Accept")
            session.downloadTask(with: request).resume()
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        let url = request.url
        // GitHub release downloads redirect to their asset CDN. Never follow an arbitrary host or downgrade TLS.
        let allowed = url?.scheme == "https" && ["github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"].contains(url?.host ?? "")
        completionHandler(allowed ? request : nil)
    }

    func urlSession(_ session: URLSession, downloadTask: URLSessionDownloadTask, didWriteData bytesWritten: Int64,
                    totalBytesWritten: Int64, totalBytesExpectedToWrite: Int64) {
        if totalBytesWritten > expectedSize {
            failure = VeraUpdateError(message: "下载文件大小超出发布信息。")
            downloadTask.cancel()
            return
        }
        let clamped = min(totalBytesWritten, expectedSize)
        if progressThrottle.shouldEmit(received: clamped, total: expectedSize) {
            progress(clamped, expectedSize)
        }
    }

    func urlSession(_ session: URLSession, downloadTask: URLSessionDownloadTask, didFinishDownloadingTo location: URL) {
        do {
            guard let response = downloadTask.response as? HTTPURLResponse else { throw VeraRelease.Failure.invalidRelease }
            guard response.statusCode == 200 else { throw VeraRelease.Failure.http(response.statusCode) }
            try FileManager.default.moveItem(at: location, to: destination)
            saved = true
        } catch { failure = error }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        if let error = failure ?? error { continuation?.resume(throwing: error) }
        else if saved { continuation?.resume() }
        else { continuation?.resume(throwing: VeraUpdateError(message: "未获得完整的更新包。")) }
        continuation = nil
    }
}
