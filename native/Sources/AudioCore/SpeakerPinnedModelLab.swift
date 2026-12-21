#if VERA_SPEAKER_WORKER_LAB || VERA_SPEAKER_VAULT_LAB
import CoreML
import CryptoKit
import Darwin
import Foundation

/// Explicitly compiled local QA only. Exact allowlist of known, converted
/// model files is a prerequisite to opening a compiled CoreML bundle.
public enum SpeakerPinnedModelLab {
    public enum Rejection: Error { case unavailable, unapproved }
    public static func load(_ url: URL, files allowed:[String:(Int64,String)]) throws -> MLModel {
        var root = stat()
        guard url.pathExtension == "mlmodelc", lstat(url.path,&root) == 0,
              root.st_mode & S_IFMT == S_IFDIR, root.st_mode & 0o077 == 0, root.st_uid == geteuid(),
              let files = FileManager.default.enumerator(at:url, includingPropertiesForKeys:nil) else {
            throw Rejection.unavailable
        }
        var seen: Set<String> = []
        for case let item as URL in files {
            let local = String(item.path.dropFirst(url.path.count+1))
            var info = stat()
            guard lstat(item.path,&info) == 0, info.st_uid == geteuid(), info.st_mode & 0o022 == 0 else {
                throw Rejection.unapproved
            }
            if info.st_mode & S_IFMT == S_IFDIR && ["analytics","weights"].contains(local) { continue }
            guard info.st_mode & S_IFMT == S_IFREG, info.st_nlink == 1,
                  let (size,expected) = allowed[local], info.st_size == size else { throw Rejection.unapproved }
            let fd = open(item.path,O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
            guard fd >= 0 else { throw Rejection.unapproved }
            let handle = FileHandle(fileDescriptor:fd,closeOnDealloc:true)
            defer { try? handle.close() }
            var digest = SHA256()
            var read: Int64 = 0
            while let slice = try handle.read(upToCount:1_048_576), !slice.isEmpty {
                read += Int64(slice.count)
                guard read <= size else { throw Rejection.unapproved }
                digest.update(data:slice)
            }
            guard read == size, digest.finalize().map({ String(format:"%02x",$0) }).joined() == expected else {
                throw Rejection.unapproved
            }
            seen.insert(local)
        }
        guard seen == Set(allowed.keys) else { throw Rejection.unapproved }
        let config = MLModelConfiguration()
        config.computeUnits = .cpuOnly
        return try MLModel(contentsOf:url,configuration:config)
    }
}
#endif
