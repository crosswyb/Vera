import AVFoundation
import Foundation

/// Uncompressed native-rate PCM, written outside the realtime device callback.
/// CAF supports long recordings without WAV's 4 GB size ceiling.
final class CaptureRecording {
    let url: URL
    private var file: AVAudioFile?
    private var closed = false
    private(set) var frames: UInt64 = 0
    private(set) var sampleRate: Double = 0

    init(directory: URL, epoch: String, source: AudioSourceKind) throws {
        url = try Self.fileURL(directory: directory, epoch: epoch, source: source)
        guard !FileManager.default.fileExists(atPath: url.path) else {
            throw AudioCoreError.invalidConfig("Recording already exists; start a new recording segment.")
        }
    }

    static func fileURL(directory: URL, epoch: String, source: AudioSourceKind) throws -> URL {
        guard directory.isFileURL, directory.path.hasPrefix("/"),
              !epoch.isEmpty, epoch.allSatisfy({ $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "-" || $0 == "_") }) else {
            throw AudioCoreError.invalidConfig("Invalid recording destination.")
        }
        return directory.appendingPathComponent("01-原始音频-\(source.rawValue)-\(epoch).caf")
    }

    func append(_ buffer: AVAudioPCMBuffer) throws {
        guard !closed else { throw AudioCoreError.invalidConfig("Recording is already closed.") }
        guard buffer.frameLength > 0 else { return }
        if file == nil {
            file = try AVAudioFile(forWriting: url, settings: buffer.format.settings,
                                   commonFormat: buffer.format.commonFormat, interleaved: buffer.format.isInterleaved)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
            sampleRate = buffer.format.sampleRate
        }
        try file!.write(from: buffer)
        frames += UInt64(buffer.frameLength)
    }

    func appendSilence(frames count: UInt64, format: AVAudioFormat) throws {
        guard !closed else { throw AudioCoreError.invalidConfig("Recording is already closed.") }
        guard count > 0 else { return }
        let chunkLimit: UInt64 = 4096
        let capacity = AVAudioFrameCount(min(count, chunkLimit))
        guard let chunk = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: capacity) else {
            throw AudioCoreError.conversionFailed
        }
        chunk.frameLength = capacity
        let bufferList = UnsafeMutableAudioBufferListPointer(chunk.mutableAudioBufferList)
        for item in bufferList {
            if let data = item.mData, item.mDataByteSize > 0 {
                memset(data, 0, Int(item.mDataByteSize))
            }
        }
        var remaining = count
        while remaining > 0 {
            let batch = AVAudioFrameCount(min(remaining, chunkLimit))
            chunk.frameLength = batch
            try append(chunk)
            remaining -= UInt64(batch)
        }
    }

    func close() {
        closed = true
        file?.close()
        file = nil
    }

    /// An interrupted source may never have opened a file. A missing
    /// parent, inaccessible path or unexpected file is not an empty track.
    func confirmedEmpty() -> Bool {
        let parent = url.deletingLastPathComponent()
        var info = stat()
        return closed && frames == 0 && sampleRate == 0 &&
            lstat(parent.path, &info) == 0 && (info.st_mode & S_IFMT) == S_IFDIR &&
            access(parent.path, R_OK | X_OK) == 0 &&
            Self.isAbsent(at: url)
    }

    /// Verify the frame count and decode the tail after the writer closes.
    func hasReadableFrames() -> Bool {
        closed && Self.hasReadableFrames(at: url, frames: frames, sampleRate: sampleRate)
    }

    /// Do not treat a permission error, inaccessible parent or dangling link
    /// as proof that a zero-frame source never produced a recording file.
    static func isAbsent(at url: URL) -> Bool {
        var entry = stat()
        return lstat(url.path, &entry) == -1 && errno == ENOENT
    }

    static func hasReadableFrames(at url: URL, frames: UInt64, sampleRate: Double) -> Bool {
        guard frames > 0, sampleRate.isFinite, sampleRate > 0,
              let file = try? url.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey]),
              file.isRegularFile == true, file.isSymbolicLink == false,
              let saved = try? AVAudioFile(forReading: url),
              saved.length > 0, UInt64(saved.length) == frames,
              saved.processingFormat.sampleRate == sampleRate else { return false }
        let count = AVAudioFrameCount(min(saved.length, 4096))
        guard let buffer = AVAudioPCMBuffer(pcmFormat: saved.processingFormat, frameCapacity: count) else { return false }
        saved.framePosition = saved.length - AVAudioFramePosition(count)
        do {
            try saved.read(into: buffer, frameCount: count)
            return buffer.frameLength == count
        } catch { return false }
    }

    deinit { file?.close() }
}
