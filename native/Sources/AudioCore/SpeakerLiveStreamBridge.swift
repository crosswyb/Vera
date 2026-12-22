import AVFoundation
import Darwin
import Foundation

/// Bounded, non-blocking local Unix-domain socket transport for streaming 16 kHz mono
/// Float32 PCM from AudioHelper to SpeakerWorker during live meetings.
/// Capture never waits on this channel: overflow or disconnect drops frames silently.
public enum SpeakerLiveSocket {
    public static let magic: UInt32 = 0x5653_504B // "VSPK"
    public static let maxPacketSamples: Int = 16_000

    public static func makeAddress(_ path: String) throws -> sockaddr_un {
        var addr = sockaddr_un()
        let bytes = Array(path.utf8CString)
        guard bytes.count <= MemoryLayout.size(ofValue: addr.sun_path), !path.utf8.contains(0) else {
            throw NSError(domain: "SpeakerLiveSocket", code: 1)
        }
        addr.sun_family = sa_family_t(AF_UNIX)
        addr.sun_len = UInt8(MemoryLayout.size(ofValue: addr))
        withUnsafeMutableBytes(of: &addr.sun_path) { out in
            bytes.withUnsafeBytes { out.copyBytes(from: $0) }
        }
        return addr
    }

    public static func verifyPeer(fd: Int32, expectedPID: pid_t) -> Bool {
        var cred = xucred()
        var credLen = socklen_t(MemoryLayout<xucred>.size)
        guard getsockopt(fd, SOL_LOCAL, LOCAL_PEERCRED, &cred, &credLen) == 0,
              cred.cr_uid == geteuid() else { return false }
        if expectedPID > 0 {
            var pid: pid_t = 0
            var pidLen = socklen_t(MemoryLayout<pid_t>.size)
            guard getsockopt(fd, SOL_LOCAL, LOCAL_PEERPID, &pid, &pidLen) == 0,
                  pid == expectedPID else { return false }
        }
        return true
    }

    public static func listen(path: String) throws -> Int32 {
        var addr = try makeAddress(path)
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { throw NSError(domain: "SpeakerLiveSocket", code: 2) }
        _ = fcntl(fd, F_SETFD, FD_CLOEXEC)
        let rc = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard rc == 0, Darwin.listen(fd, 1) == 0 else {
            close(fd)
            throw NSError(domain: "SpeakerLiveSocket", code: 3)
        }
        _ = chmod(path, 0o600)
        return fd
    }

    public static func connect(path: String, expectedPID: pid_t, timeoutMs: Int = 3000) -> Int32? {
        guard var addr = try? makeAddress(path) else { return nil }
        let deadline = ContinuousClock.now + .milliseconds(timeoutMs)
        while ContinuousClock.now < deadline {
            let fd = socket(AF_UNIX, SOCK_STREAM, 0)
            guard fd >= 0 else { return nil }
            _ = fcntl(fd, F_SETFD, FD_CLOEXEC)
            var nosig: Int32 = 1
            _ = setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &nosig, socklen_t(MemoryLayout<Int32>.size))
            let rc = withUnsafePointer(to: &addr) { ptr in
                ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                    Darwin.connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
                }
            }
            if rc == 0 {
                if verifyPeer(fd: fd, expectedPID: expectedPID) {
                    return fd
                }
                close(fd)
                return nil
            }
            close(fd)
            usleep(15_000)
        }
        return nil
    }

    public static func encodePacket(startFrame: UInt64, samples: [Float]) -> Data {
        var data = Data(capacity: 16 + samples.count * 4)
        var m = magic.littleEndian
        var sf = startFrame.littleEndian
        var cnt = UInt32(samples.count).littleEndian
        withUnsafeBytes(of: &m) { data.append(contentsOf: $0) }
        withUnsafeBytes(of: &sf) { data.append(contentsOf: $0) }
        withUnsafeBytes(of: &cnt) { data.append(contentsOf: $0) }
        samples.withUnsafeBytes { data.append(contentsOf: $0) }
        return data
    }
}

/// Non-blocking AudioHelper-side sidecar that resamples live Float32 buffers to 16 kHz mono
/// and forwards them to a kernel-verified SpeakerWorker process.
public final class SpeakerLiveAudioSender: @unchecked Sendable {
    private let socketPath: String
    private let workerPID: pid_t
    private let queue = DispatchQueue(label: "com.zsjh.speaker.live.sender", qos: .utility)
    private let lock = NSLock()
    private var closed = false
    private var fd: Int32 = -1
    private var pendingCount = 0
    private let maxPending = 12
    private var converter: AVAudioConverter?
    private var lastFormat: AVAudioFormat?
    private let targetFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 16_000, channels: 1, interleaved: false)!
    private var emittedFrames16k: UInt64 = 0

    public init(socketPath: String, workerPID: pid_t) {
        self.socketPath = socketPath
        self.workerPID = workerPID
        queue.async { [weak self] in
            self?.openConnection()
        }
    }

    private func openConnection() {
        let connected = SpeakerLiveSocket.connect(path: socketPath, expectedPID: workerPID, timeoutMs: 4000)
        lock.lock()
        if closed {
            lock.unlock()
            if let connected { Darwin.close(connected) }
            return
        }
        if let connected {
            let flags = fcntl(connected, F_GETFL, 0)
            _ = fcntl(connected, F_SETFL, flags | O_NONBLOCK)
            fd = connected
        }
        lock.unlock()
    }

    /// Called from CaptureStream. Never blocks; drops oldest/excess frames if overloaded.
    public func enqueue(_ buffer: AVAudioPCMBuffer, startFrameSourceRate: UInt64, sourceSampleRate: Double) {
        guard buffer.frameLength > 0, sourceSampleRate > 0,
              buffer.format.commonFormat == .pcmFormatFloat32 else { return }
        lock.lock()
        if closed || pendingCount >= maxPending {
            lock.unlock()
            return
        }
        pendingCount += 1
        lock.unlock()

        let frameCount = buffer.frameLength
        guard let copy = AVAudioPCMBuffer(pcmFormat: buffer.format, frameCapacity: frameCount) else {
            decrementPending()
            return
        }
        copy.frameLength = frameCount
        let channels = Int(buffer.format.channelCount)
        if buffer.format.isInterleaved {
            let srcList = UnsafeMutableAudioBufferListPointer(buffer.mutableAudioBufferList)
            let dstList = UnsafeMutableAudioBufferListPointer(copy.mutableAudioBufferList)
            guard !srcList.isEmpty, !dstList.isEmpty,
                  let sData = srcList[0].mData, let dData = dstList[0].mData else {
                decrementPending()
                return
            }
            let byteCount = min(Int(srcList[0].mDataByteSize), Int(frameCount) * channels * MemoryLayout<Float>.size)
            memcpy(dData, sData, byteCount)
            dstList[0].mDataByteSize = UInt32(byteCount)
        } else if let src = buffer.floatChannelData, let dst = copy.floatChannelData {
            for c in 0..<channels {
                memcpy(dst[c], src[c], Int(frameCount) * MemoryLayout<Float>.size)
            }
        } else {
            decrementPending()
            return
        }
        let start16k = UInt64((Double(startFrameSourceRate) * 16_000.0 / sourceSampleRate).rounded())
        queue.async { [weak self] in
            guard let self else { return }
            defer { self.decrementPending() }
            self.processAndSend(copy, start16k: start16k)
        }
    }

    private func decrementPending() {
        lock.lock()
        pendingCount = max(0, pendingCount - 1)
        lock.unlock()
    }

    private func processAndSend(_ buffer: AVAudioPCMBuffer, start16k: UInt64) {
        lock.lock()
        let isClosed = closed
        let socketFD = fd
        lock.unlock()
        guard !isClosed, socketFD >= 0 else { return }

        if lastFormat == nil || lastFormat != buffer.format {
            converter = AVAudioConverter(from: buffer.format, to: targetFormat)
            lastFormat = buffer.format
        }
        guard let converter else { return }
        let ratio = 16_000.0 / buffer.format.sampleRate
        let outCap = AVAudioFrameCount(max(64, Int((Double(buffer.frameLength) * ratio).rounded(.up)) + 64))
        guard let outBuf = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: outCap) else { return }

        var fed = false
        var err: NSError?
        converter.convert(to: outBuf, error: &err) { _, status in
            if fed { status.pointee = .noDataNow; return nil }
            fed = true
            status.pointee = .haveData
            return buffer
        }
        guard err == nil, outBuf.frameLength > 0, let channel = outBuf.floatChannelData?[0] else { return }
        let samples = Array(UnsafeBufferPointer(start: channel, count: Int(outBuf.frameLength)))
        let frameStart = max(start16k, emittedFrames16k)
        emittedFrames16k = frameStart + UInt64(samples.count)

        var offset = 0
        while offset < samples.count {
            let end = min(offset + SpeakerLiveSocket.maxPacketSamples, samples.count)
            let chunk = Array(samples[offset..<end])
            let packet = SpeakerLiveSocket.encodePacket(startFrame: frameStart + UInt64(offset), samples: chunk)
            let ok = writeAllNonBlocking(fd: socketFD, data: packet)
            if !ok {
                close()
                return
            }
            offset = end
        }
    }

    private func writeAllNonBlocking(fd: Int32, data: Data) -> Bool {
        return data.withUnsafeBytes { raw -> Bool in
            guard let base = raw.baseAddress else { return true }
            var sent = 0
            var retries = 0
            while sent < data.count {
                let n = Darwin.write(fd, base.advanced(by: sent), data.count - sent)
                if n > 0 {
                    sent += n
                    retries = 0
                } else if n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK) {
                    retries += 1
                    if retries > 10 { return false }
                    usleep(2000)
                } else {
                    return false
                }
            }
            return true
        }
    }

    public func close() {
        lock.lock()
        let wasClosed = closed
        closed = true
        let socketFD = fd
        fd = -1
        lock.unlock()
        // Serialize Darwin.close on the same queue as Darwin.write to eliminate POSIX FD-reuse races.
        if !wasClosed && socketFD >= 0 {
            queue.async {
                Darwin.close(socketFD)
            }
        }
    }

    deinit {
        lock.lock()
        let socketFD = fd
        fd = -1
        closed = true
        lock.unlock()
        if socketFD >= 0 {
            Darwin.close(socketFD)
        }
    }
}

/// Consent-gated, zero-look-behind 16 kHz audio pre-buffer & live socket relay (G3).
/// - Disarmed by default: allocates zero ring-buffer memory and performs zero resampling when OFF.
/// - `arm(sessionID:authorizedStartFrameSourceRate:sourceSampleRate:)` begins bounded 15s (240k samples)
///   16 kHz buffering strictly from `authorizedStartFrame16k` forward while SpeakerWorker cold-starts.
/// - `attach(sessionID:target:)` connects to the kernel-verified SpeakerWorker socket, flushes ONLY
///   buffered frames >= `authorizedStartFrame16k`, and seamlessly switches to live non-blocking streaming.
/// - `revoke(sessionID:)` immediately zeroes and deallocates the ring buffer and closes the socket FD.
public final class ConsentGatedSpeakerRelay: @unchecked Sendable {
    public static let maxBufferedSamples = 240_000 // 15 seconds @ 16 kHz mono

    private struct BufferedChunk {
        let startFrame: UInt64
        var samples: [Float]
    }

    private let queue = DispatchQueue(label: "com.zsjh.speaker.live.relay", qos: .utility)
    private let lock = NSLock()
    private var armed = false
    private var armedSessionID: String?
    private var authorizedStartFrame16k: UInt64 = 0
    private var closed = false
    private var pendingCount = 0
    private let maxPending = 16

    // Serialized strictly on `queue`:
    private var fd: Int32 = -1
    private var activeQueueSessionID: String?
    private var converter: AVAudioConverter?
    private var lastFormat: AVAudioFormat?
    private let targetFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 16_000, channels: 1, interleaved: false)!
    private var emittedFrames16k: UInt64 = 0
    private var bufferedChunks: [BufferedChunk] = []
    private var bufferedSamples: Int = 0

    public init() {}

    public var isArmed: Bool {
        lock.lock()
        defer { lock.unlock() }
        return armed && !closed
    }

    public var currentSessionID: String? {
        lock.lock()
        defer { lock.unlock() }
        return armed && !closed ? armedSessionID : nil
    }

    /// Arm consent-gated pre-buffering strictly from the caller's current frame forward (No Look-Behind).
    @discardableResult
    public func arm(sessionID: String, authorizedStartFrameSourceRate: UInt64, sourceSampleRate: Double) -> UInt64 {
        let auth16k: UInt64
        if sourceSampleRate > 0 {
            auth16k = UInt64((Double(authorizedStartFrameSourceRate) * 16_000.0 / sourceSampleRate).rounded())
        } else {
            auth16k = 0
        }
        lock.lock()
        guard !closed else {
            lock.unlock()
            return auth16k
        }
        armed = true
        armedSessionID = sessionID
        authorizedStartFrame16k = auth16k
        lock.unlock()

        queue.async { [weak self] in
            guard let self else { return }
            self.resetQueueBuffersAndSocket()
            self.activeQueueSessionID = sessionID
            self.emittedFrames16k = auth16k
        }
        return auth16k
    }

    /// Attach a kernel-verified SpeakerWorker socket for an armed session, flushing >= authorizedStartFrame16k.
    @discardableResult
    public func attach(sessionID: String, target: SpeakerLiveTrackTarget) -> Bool {
        lock.lock()
        guard !closed, armed, armedSessionID == sessionID else {
            lock.unlock()
            return false
        }
        let authFloor = authorizedStartFrame16k
        lock.unlock()

        queue.async { [weak self] in
            guard let self else { return }
            guard self.isSessionStillArmed(sessionID) else { return }
            if self.fd >= 0 {
                Darwin.close(self.fd)
                self.fd = -1
            }
            let connected = SpeakerLiveSocket.connect(path: target.socketPath, expectedPID: target.workerPID, timeoutMs: 4000)
            guard let connected else { return }
            guard self.isSessionStillArmed(sessionID) else {
                Darwin.close(connected)
                return
            }
            let flags = fcntl(connected, F_GETFL, 0)
            _ = fcntl(connected, F_SETFL, flags | O_NONBLOCK)
            self.fd = connected

            // Flush buffered frames strictly >= authFloor before resuming live streaming.
            var writeOK = true
            for chunk in self.bufferedChunks {
                guard writeOK else { break }
                if chunk.startFrame + UInt64(chunk.samples.count) <= authFloor { continue }
                let skip = chunk.startFrame < authFloor ? Int(authFloor - chunk.startFrame) : 0
                let effStart = max(chunk.startFrame, authFloor)
                let slice = skip > 0 ? Array(chunk.samples.dropFirst(skip)) : chunk.samples
                if !self.sendSamples(fd: connected, startFrame: effStart, samples: slice) {
                    writeOK = false
                }
            }
            self.zeroAndReleaseBuffer()
            if !writeOK {
                Darwin.close(connected)
                self.fd = -1
            }
        }
        return true
    }

    /// Called from CaptureStream. Never blocks; zero allocation & zero resampling when disarmed.
    public func enqueue(_ buffer: AVAudioPCMBuffer, startFrameSourceRate: UInt64, sourceSampleRate: Double) {
        guard buffer.frameLength > 0, sourceSampleRate > 0,
              buffer.format.commonFormat == .pcmFormatFloat32 else { return }
        lock.lock()
        guard armed, !closed, pendingCount < maxPending, let sessionID = armedSessionID else {
            lock.unlock()
            return
        }
        let authFloor = authorizedStartFrame16k
        pendingCount += 1
        lock.unlock()

        let frameCount = buffer.frameLength
        guard let copy = AVAudioPCMBuffer(pcmFormat: buffer.format, frameCapacity: frameCount) else {
            decrementPending()
            return
        }
        copy.frameLength = frameCount
        let channels = Int(buffer.format.channelCount)
        if buffer.format.isInterleaved {
            let srcList = UnsafeMutableAudioBufferListPointer(buffer.mutableAudioBufferList)
            let dstList = UnsafeMutableAudioBufferListPointer(copy.mutableAudioBufferList)
            guard !srcList.isEmpty, !dstList.isEmpty,
                  let sData = srcList[0].mData, let dData = dstList[0].mData else {
                decrementPending()
                return
            }
            let byteCount = min(Int(srcList[0].mDataByteSize), Int(frameCount) * channels * MemoryLayout<Float>.size)
            memcpy(dData, sData, byteCount)
            dstList[0].mDataByteSize = UInt32(byteCount)
        } else if let src = buffer.floatChannelData, let dst = copy.floatChannelData {
            for c in 0..<channels {
                memcpy(dst[c], src[c], Int(frameCount) * MemoryLayout<Float>.size)
            }
        } else {
            decrementPending()
            return
        }
        let start16k = UInt64((Double(startFrameSourceRate) * 16_000.0 / sourceSampleRate).rounded())
        queue.async { [weak self] in
            guard let self else { return }
            defer { self.decrementPending() }
            self.processBuffer(copy, start16k: start16k, sessionID: sessionID, authFloor: authFloor)
        }
    }

    /// Immediately disarms, zeroes and deallocates any buffered PCM, and closes the live socket.
    public func revoke(sessionID: String? = nil) {
        lock.lock()
        if let sessionID, armedSessionID != sessionID {
            lock.unlock()
            return
        }
        armed = false
        armedSessionID = nil
        authorizedStartFrame16k = 0
        lock.unlock()

        queue.async { [weak self] in
            self?.resetQueueBuffersAndSocket()
        }
    }

    /// Permanently close on CaptureStream stop.
    public func close() {
        lock.lock()
        closed = true
        armed = false
        armedSessionID = nil
        authorizedStartFrame16k = 0
        lock.unlock()

        queue.async { [weak self] in
            self?.resetQueueBuffersAndSocket()
        }
    }

    /// Deterministic flush helper for unit/smoke tests to inspect buffered frame bounds after enqueue/revoke.
    public func syncBufferedSummaryForTesting() -> (armed: Bool, sampleCount: Int, minStartFrame: UInt64?) {
        var result: (Bool, Int, UInt64?) = (false, 0, nil)
        queue.sync {
            result = (self.isArmed, self.bufferedSamples, self.bufferedChunks.first?.startFrame)
        }
        return result
    }

    private func isSessionStillArmed(_ sessionID: String) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        return !closed && armed && armedSessionID == sessionID
    }

    private func decrementPending() {
        lock.lock()
        pendingCount = max(0, pendingCount - 1)
        lock.unlock()
    }

    private func zeroAndReleaseBuffer() {
        for i in 0..<bufferedChunks.count {
            let count = bufferedChunks[i].samples.count
            if count > 0 {
                bufferedChunks[i].samples.withUnsafeMutableBytes { raw in
                    if let base = raw.baseAddress {
                        memset(base, 0, raw.count)
                    }
                }
            }
        }
        bufferedChunks.removeAll(keepingCapacity: false)
        bufferedSamples = 0
    }

    private func resetQueueBuffersAndSocket() {
        zeroAndReleaseBuffer()
        activeQueueSessionID = nil
        converter = nil
        lastFormat = nil
        if fd >= 0 {
            Darwin.close(fd)
            fd = -1
        }
    }

    private func processBuffer(_ buffer: AVAudioPCMBuffer, start16k: UInt64, sessionID: String, authFloor: UInt64) {
        guard isSessionStillArmed(sessionID) else { return }
        if lastFormat == nil || lastFormat != buffer.format {
            converter = AVAudioConverter(from: buffer.format, to: targetFormat)
            lastFormat = buffer.format
        }
        guard let converter else { return }
        let ratio = 16_000.0 / buffer.format.sampleRate
        let outCap = AVAudioFrameCount(max(64, Int((Double(buffer.frameLength) * ratio).rounded(.up)) + 64))
        guard let outBuf = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: outCap) else { return }

        var fed = false
        var err: NSError?
        converter.convert(to: outBuf, error: &err) { _, status in
            if fed { status.pointee = .noDataNow; return nil }
            fed = true
            status.pointee = .haveData
            return buffer
        }
        guard err == nil, outBuf.frameLength > 0, let channel = outBuf.floatChannelData?[0] else { return }
        var samples = Array(UnsafeBufferPointer(start: channel, count: Int(outBuf.frameLength)))
        var frameStart = max(start16k, emittedFrames16k)
        // Strict No Look-Behind: drop any sample before authFloor.
        let endFrame = frameStart + UInt64(samples.count)
        if endFrame <= authFloor { return }
        if frameStart < authFloor {
            let skip = Int(authFloor - frameStart)
            samples = Array(samples.dropFirst(skip))
            frameStart = authFloor
        }
        guard !samples.isEmpty else { return }
        emittedFrames16k = frameStart + UInt64(samples.count)

        if fd >= 0 {
            if !sendSamples(fd: fd, startFrame: frameStart, samples: samples) {
                Darwin.close(fd)
                fd = -1
            }
        } else {
            bufferedChunks.append(BufferedChunk(startFrame: frameStart, samples: samples))
            bufferedSamples += samples.count
            while bufferedSamples > Self.maxBufferedSamples && !bufferedChunks.isEmpty {
                var oldest = bufferedChunks.removeFirst()
                bufferedSamples -= oldest.samples.count
                oldest.samples.withUnsafeMutableBytes { raw in
                    if let base = raw.baseAddress { memset(base, 0, raw.count) }
                }
            }
        }
    }

    private func sendSamples(fd: Int32, startFrame: UInt64, samples: [Float]) -> Bool {
        var offset = 0
        while offset < samples.count {
            let end = min(offset + SpeakerLiveSocket.maxPacketSamples, samples.count)
            let chunk = Array(samples[offset..<end])
            let packet = SpeakerLiveSocket.encodePacket(startFrame: startFrame + UInt64(offset), samples: chunk)
            if !writeAllNonBlocking(fd: fd, data: packet) {
                return false
            }
            offset = end
        }
        return true
    }

    private func writeAllNonBlocking(fd: Int32, data: Data) -> Bool {
        return data.withUnsafeBytes { raw -> Bool in
            guard let base = raw.baseAddress else { return true }
            var sent = 0
            var retries = 0
            while sent < data.count {
                let n = Darwin.write(fd, base.advanced(by: sent), data.count - sent)
                if n > 0 {
                    sent += n
                    retries = 0
                } else if n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK) {
                    retries += 1
                    if retries > 10 { return false }
                    usleep(2000)
                } else {
                    return false
                }
            }
            return true
        }
    }

    deinit {
        if fd >= 0 {
            Darwin.close(fd)
            fd = -1
        }
    }
}
