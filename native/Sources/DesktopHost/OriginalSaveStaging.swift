import AVFoundation
import CryptoKit
import Darwin
import Foundation

private struct OriginalSaveError: LocalizedError {
    let message: String
    var errorDescription: String? { message }
}

struct DeletedOriginalChoice: Decodable, Sendable {
    let ticket: String
    let source: String
    let fileExtension: String
    let frames: AVAudioFramePosition
    let bytes: Int64

    private enum CodingKeys: String, CodingKey {
        case ticket, source, frames, bytes
        case fileExtension = "extension"
    }

    var label: String {
        switch source {
        case "system": return "电脑音频"
        case "microphone": return "麦克风"
        default: return "导入原件"
        }
    }
}

final class OriginalSaveStaging: @unchecked Sendable {
    private let directory: Int32
    private let stageDirectory: Int32
    private let parent: URL
    private let stageName: String
    private let temporaryName: String
    private let targetName: String
    private let verifiedFile: stat
    let digest: String

    private init(directory: Int32, stageDirectory: Int32, parent: URL, stageName: String,
                 temporaryName: String, targetName: String, verifiedFile: stat, digest: String) {
        self.directory = directory; self.stageDirectory = stageDirectory; self.parent = parent
        self.stageName = stageName; self.temporaryName = temporaryName; self.targetName = targetName
        self.verifiedFile = verifiedFile; self.digest = digest
    }

    private static func sameFile(_ a: stat, _ b: stat) -> Bool {
        a.st_dev == b.st_dev && a.st_ino == b.st_ino
    }

    private static func sameCheckedBytes(_ a: stat, _ b: stat) -> Bool {
        sameFile(a, b) && a.st_size == b.st_size
            && a.st_mtimespec.tv_sec == b.st_mtimespec.tv_sec && a.st_mtimespec.tv_nsec == b.st_mtimespec.tv_nsec
            && a.st_ctimespec.tv_sec == b.st_ctimespec.tv_sec && a.st_ctimespec.tv_nsec == b.st_ctimespec.tv_nsec
    }

    private static func clean(_ root: Int32, _ stage: Int32, _ directory: String, _ file: String,
                              recordedFile: stat?) {
        var opened = stat(), current = stat()
        if let recordedFile,
           fstatat(stage, file, &current, AT_SYMLINK_NOFOLLOW) == 0 && sameFile(recordedFile, current) {
            _ = unlinkat(stage, file, 0)
        }
        if fstat(stage, &opened) == 0 && fstatat(root, directory, &current, AT_SYMLINK_NOFOLLOW) == 0
            && sameFile(opened, current) {
            _ = unlinkat(root, directory, AT_REMOVEDIR)
        }
        close(stage)
    }

    deinit {
        Self.clean(directory, stageDirectory, stageName, temporaryName, recordedFile: verifiedFile)
        close(directory)
    }

    private static func stillAtParent(_ fd: Int32, _ url: URL) -> Bool {
        var opened = stat(), named = stat()
        return fstat(fd, &opened) == 0 && lstat(url.path, &named) == 0
            && named.st_mode & S_IFMT == S_IFDIR && sameFile(opened, named)
            && url.standardizedFileURL.resolvingSymlinksInPath().path == url.path
    }

    static func prepare(_ source: URL, destination: URL, choice: DeletedOriginalChoice) throws -> Self {
        let error = OriginalSaveError(message: "无法在指定位置安全另存原始录音。请选择新的文件名与本机目录。")
        let parent = destination.deletingLastPathComponent(), target = destination.lastPathComponent
        let dir = Darwin.open(parent.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard dir >= 0 else { throw error }
        var retained = false
        defer { if !retained { close(dir) } }
        var existing = stat()
        guard stillAtParent(dir, parent), fstatat(dir, target, &existing, AT_SYMLINK_NOFOLLOW) == -1,
              errno == ENOENT else { throw error }
        let folder = ".vera-original-" + UUID().uuidString
        guard mkdirat(dir, folder, 0o700) == 0 else { throw error }
        var newFolder = stat()
        guard fstatat(dir, folder, &newFolder, AT_SYMLINK_NOFOLLOW) == 0 else { throw error }
        let stage = openat(dir, folder, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        if stage < 0 {
            var remaining = stat()
            if fstatat(dir, folder, &remaining, AT_SYMLINK_NOFOLLOW) == 0 && sameFile(newFolder, remaining) {
                _ = unlinkat(dir, folder, AT_REMOVEDIR)
            }
            throw error
        }
        var ownedFolder = stat()
        guard fstat(stage, &ownedFolder) == 0, sameFile(newFolder, ownedFolder) else {
            close(stage)
            throw error
        }
        let temporary = "original." + choice.fileExtension
        var createdFile: stat?
        defer { if !retained { clean(dir, stage, folder, temporary, recordedFile: createdFile) } }
        let fd = openat(stage, temporary, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else { throw error }
        let writer = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? writer.close() }
        var created = stat()
        guard fstat(fd, &created) == 0 else { throw error }
        createdFile = created
        let reader = try FileHandle(forReadingFrom: source)
        defer { try? reader.close() }
        var bytes: Int64 = 0
        var sha = SHA256()
        while let data = try reader.read(upToCount: 1024 * 1024), !data.isEmpty {
            try Task.checkCancellation()
            bytes += Int64(data.count)
            guard bytes <= choice.bytes else { throw error }
            try writer.write(contentsOf: data)
            sha.update(data: data)
        }
        guard bytes > 0, bytes == choice.bytes, stillAtParent(dir, parent) else { throw error }
        try writer.synchronize()
        var written = stat()
        guard fstat(fd, &written) == 0 else { throw error }
        let media = try AVAudioFile(forReading: parent.appendingPathComponent(folder).appendingPathComponent(temporary))
        guard media.length > 0, choice.frames == 0 || choice.frames == media.length,
              media.processingFormat.sampleRate > 0,
              let block = AVAudioPCMBuffer(pcmFormat: media.processingFormat, frameCapacity: 8192)
        else { throw OriginalSaveError(message: "原始录音不可核实，未另存。") }
        while media.framePosition < media.length {
            try Task.checkCancellation()
            let before = media.framePosition
            try media.read(into: block, frameCount: AVAudioFrameCount(min(media.length - before, 8192)))
            guard block.frameLength > 0, media.framePosition > before else {
                throw OriginalSaveError(message: "原始录音不可核实，未另存。")
            }
        }
        var checked = stat()
        guard fstatat(stage, temporary, &checked, AT_SYMLINK_NOFOLLOW) == 0, sameCheckedBytes(written, checked)
        else { throw error }
        retained = true
        return Self(directory: dir, stageDirectory: stage, parent: parent, stageName: folder,
                    temporaryName: temporary, targetName: target, verifiedFile: checked,
                    digest: sha.finalize().map { String(format: "%02x", $0) }.joined())
    }

    func publish() throws {
        // Atomic same-volume publication; an existing name is never replaced.
        var current = stat()
        guard Self.stillAtParent(directory, parent),
              fstatat(stageDirectory, temporaryName, &current, AT_SYMLINK_NOFOLLOW) == 0,
              Self.sameCheckedBytes(verifiedFile, current),
              linkat(stageDirectory, temporaryName, directory, targetName, 0) == 0 else {
            throw OriginalSaveError(message: "另存位置已变化或已有同名文件，未写入。")
        }
    }
}

