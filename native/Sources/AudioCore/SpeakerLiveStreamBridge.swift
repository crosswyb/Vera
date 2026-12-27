import AVFoundation
import Darwin
import Foundation

/// Bounded, non-blocking local Unix-domain socket transport for streaming 16 kHz mono
/// Float32 PCM from AudioHelper to SpeakerWorker during live meetings.
/// Capture never waits on this channel: overflow or disconnect drops frames silently.
public enum SpeakerLiveSocket {
    public static let magic: UInt32 = 0x5653_504B // "VSPK"
    public static let maxPacketSamples: Int = 16_000
    public static let socketBufferBytes: Int32 = 262_144

    public static func configureBuffers(fd: Int32) {
        var size = socketBufferBytes
        let len = socklen_t(MemoryLayout<Int32>.size)
        _ = setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &size, len)
        _ = setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &size, len)
    }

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
        configureBuffers(fd: fd)
        let rc = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard rc == 0, Darwin.listen(fd, 4) == 0 else {
            close(fd)
            throw NSError(domain: "SpeakerLiveSocket", code: 3)
        }
        _ = chmod(path, 0o600)
        return fd
    }

    public static func connect(path: String, expectedPID: pid_t, timeoutMs: Int = 3000,
                               whileActive: () -> Bool = { true }) -> Int32? {
        guard var addr = try? makeAddress(path) else { return nil }
        let deadline = ContinuousClock.now + .milliseconds(timeoutMs)
        while ContinuousClock.now < deadline && whileActive() {
            let fd = socket(AF_UNIX, SOCK_STREAM, 0)
            guard fd >= 0 else { return nil }
            _ = fcntl(fd, F_SETFD, FD_CLOEXEC)
            let flags = fcntl(fd, F_GETFL, 0)
            guard flags >= 0, fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0 else {
                close(fd)
                return nil
            }
            var nosig: Int32 = 1
            _ = setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &nosig, socklen_t(MemoryLayout<Int32>.size))
            configureBuffers(fd: fd)
            let rc = withUnsafePointer(to: &addr) { ptr in
                ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                    Darwin.connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
                }
            }
            if rc == 0 {
                if whileActive(), verifyPeer(fd: fd, expectedPID: expectedPID) {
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
                    if retries > 25 { return false }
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

/// The capture callback and grant changes share a clock and lock. The main
/// recorder always receives the complete packet, including pre-grant samples.
public final class ConsentGatedSpeakerRelay: @unchecked Sendable {
    public static let maxBufferedSamples = 240_000 // 15 seconds @ 16 kHz mono

    struct CapturePacket {
        let buffer: AVAudioPCMBuffer
        let sequence: UInt64
        let inputStartFrame: UInt64
        let callbackNs: UInt64
        let bufferStartNs: UInt64?
        let sessionID: String?
        let armGeneration: UInt64
    }

    private struct Grant: Equatable {
        let sessionID: String
        let generation: UInt64
        let minSequence: UInt64
        let inputFloor: UInt64
        let recordingFloor: UInt64
        let sourceRate: Double
        let authorizedNs: UInt64
        let floor16k: UInt64
    }

    private struct BufferedChunk {
        let startFrame: UInt64
        var samples: [Float]
    }

    private let queue = DispatchQueue(label: "com.zsjh.speaker.live.relay", qos: .utility)
    private let connections = DispatchQueue(label: "com.zsjh.speaker.live.connect", qos: .utility)
    private let lock = NSLock()
    private let clock: () -> UInt64
    private var latestSequence: UInt64 = 0
    private var inputFrames: UInt64 = 0
    private var lastInputRate: Double = 0
    private var armGeneration: UInt64 = 0
    private var grant: Grant?
    // Returning to the same path and PID must not revive an earlier attempt.
    private final class Endpoint: Sendable {
        let target: SpeakerLiveTrackTarget
        let disconnected: @Sendable () -> Void
        init(_ target: SpeakerLiveTrackTarget, disconnected: @escaping @Sendable () -> Void) {
            self.target = target
            self.disconnected = disconnected
        }
    }
    private var requestedTarget: Endpoint?
    private var attachedTarget: Endpoint?
    private var onDisconnectHandler: (@Sendable (String) -> Void)?
    private var closed = false
    private var pendingCount = 0
    private let maxPending = 16

    // Only accessed on queue. Connection attempts never block conversion.
    private var fd: Int32 = -1
    private var converter = PCMConverter()
    private let targetFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 16_000, channels: 1, interleaved: false)!
    private var previousEnd: UInt64?
    private var previousEnd16k: UInt64 = 0
    private var convertedThrough16k: UInt64 = 0
    private var emittedFrames16k: UInt64 = 0
    private var bufferedChunks: [BufferedChunk] = []
    private var bufferedSamples = 0

    public convenience init() {
        self.init(clock: { DispatchTime.now().uptimeNanoseconds })
    }

    init(clock: @escaping () -> UInt64) {
        self.clock = clock
    }

    public func setOnDisconnect(_ handler: (@Sendable (String) -> Void)?) {
        lock.withLock { onDisconnectHandler = handler }
    }

    public var isArmed: Bool { currentSessionID != nil }

    public var currentSessionID: String? {
        lock.withLock { grant?.sessionID }
    }

    func isAttached(sessionID: String) -> Bool {
        lock.withLock { grant?.sessionID == sessionID && attachedTarget != nil }
    }

    func hasQueuedInput(after consumedInputFrames: UInt64) -> Bool {
        lock.withLock { inputFrames > consumedInputFrames }
    }

    func capturePacket(_ buffer: AVAudioPCMBuffer, bufferStartNs: UInt64?, usesDeviceClock: Bool,
                       callbackNs: UInt64? = nil) -> CapturePacket {
        lock.withLock {
            let now = clock()
            let captured = callbackNs ?? now
            let validClock = captured > 0 && captured <= now
            // Queueing cannot make a future device timestamp or unfinished
            // buffer valid. Only the recording clock may fall back to delivery.
            let validStart = bufferStartNs.flatMap { validClock && $0 > 0 && $0 <= captured ? $0 : nil }
            latestSequence += 1
            let start = inputFrames
            inputFrames += UInt64(buffer.frameLength)
            lastInputRate = buffer.format.sampleRate
            // A callback timestamp cannot prove when a device captured its input.
            // Untimed digital sources are driven by explicit frame position instead.
            let eligible = !usesDeviceClock || validStart.map { startNs in
                if let grant, captured < grant.authorizedNs { return false }
                // The last sample must already exist at callback time.
                return Double(captured - startNs) * buffer.format.sampleRate >= (Double(buffer.frameLength) - 1) * 1_000_000_000
            } == true
            return CapturePacket(buffer: buffer, sequence: latestSequence, inputStartFrame: start,
                                 callbackNs: validClock ? captured : now, bufferStartNs: validStart,
                                 sessionID: eligible ? grant?.sessionID : nil, armGeneration: armGeneration)
        }
    }

    /// The recording may already contain aligned silence. Add only real frames
    /// still waiting in the capture queue to its current recording cursor.
    @discardableResult
    public func arm(sessionID: String, authorizedStartFrameSourceRate: UInt64,
                    sourceSampleRate: Double, consumedInputFrames: UInt64? = nil) -> UInt64 {
        lock.withLock {
            guard !closed, AudioCore.isValidSpeakerSessionID(sessionID) else { return 0 }
            let consumed = min(consumedInputFrames ?? inputFrames, inputFrames)
            let floor = authorizedStartFrameSourceRate + (inputFrames - consumed)
            let rate = consumedInputFrames != nil && lastInputRate > 0 ? lastInputRate : sourceSampleRate
            guard rate.isFinite, rate > 0 else { return 0 }
            armGeneration += 1
            let current = Grant(sessionID: sessionID, generation: armGeneration,
                                minSequence: latestSequence + 1, inputFloor: inputFrames,
                                recordingFloor: floor, sourceRate: rate, authorizedNs: clock(),
                                floor16k: Self.frame16k(floor, rate: rate))
            grant = current
            scheduleReset()
            return current.floor16k
        }
    }

    /// Enqueue the reset while holding the grant lock, before any new work can
    /// be scheduled. Neither a stale revoke nor an old same-ID arm can clear it.
    private func scheduleReset() {
        requestedTarget = nil
        attachedTarget = nil
        pendingCount = 0
        let generation = armGeneration
        let session = grant?.sessionID
        queue.async { [self] in
            guard lock.withLock({ armGeneration == generation && grant?.sessionID == session }) else { return }
            zeroAndReleaseBuffer()
            converter = PCMConverter()
            previousEnd = nil
            previousEnd16k = 0
            convertedThrough16k = 0
            emittedFrames16k = 0
            if fd >= 0 {
                Darwin.close(fd)
                fd = -1
            }
        }
    }

    @discardableResult
    public func attach(sessionID: String, target: SpeakerLiveTrackTarget,
                       disconnected: @escaping @Sendable () -> Void = {},
                       completion: @escaping @Sendable (Bool) -> Void = { _ in }) -> Bool {
        let active = lock.withLock { () -> (Grant, Endpoint)? in
            guard let grant, grant.sessionID == sessionID else { return nil }
            if let requestedTarget, requestedTarget.target == target { return (grant, requestedTarget) }
            let endpoint = Endpoint(target, disconnected: disconnected)
            requestedTarget = endpoint
            if attachedTarget != nil {
                attachedTarget = nil
                // Invalidate writes immediately. Only the PCM queue owns the descriptor.
                queue.async { [self] in
                    if fd >= 0 { Darwin.close(fd); fd = -1 }
                }
            }
            return (grant, endpoint)
        }
        guard let (current, endpoint) = active, target.workerPID > 1, !target.socketPath.isEmpty else {
            completion(false)
            return false
        }
        connections.async { [self] in
            func stillRequested() -> Bool {
                lock.withLock { grant == current && requestedTarget === endpoint }
            }
            guard stillRequested() else { completion(false); return }
            if let existing = lock.withLock({ attachedTarget }) {
                completion(existing === endpoint && stillRequested())
                return
            }
            let connection = SpeakerLiveSocket.connect(path: target.socketPath, expectedPID: target.workerPID,
                                                       timeoutMs: 300, whileActive: stillRequested)
            guard let connection else { completion(false); return }
            let success = queue.sync {
                guard stillRequested() else {
                    Darwin.close(connection)
                    return false
                }
                for chunk in bufferedChunks {
                    guard chunk.startFrame >= current.floor16k,
                          sendSamples(fd: connection, startFrame: chunk.startFrame,
                                      samples: chunk.samples, grant: current, target: endpoint,
                                      maxRetries: 250) else {
                        Darwin.close(connection)
                        return false
                    }
                }
                let installed = lock.withLock {
                    guard grant == current, requestedTarget === endpoint else { Darwin.close(connection); return false }
                    fd = connection
                    attachedTarget = endpoint
                    return true
                }
                if installed, isCurrent(current) { zeroAndReleaseBuffer() }
                return installed
            }
            completion(success && stillRequested())
        }
        return true
    }

    func enqueue(_ packet: CapturePacket, startFrameSourceRate: UInt64) {
        enqueue(packet.buffer, startFrameSourceRate: startFrameSourceRate,
                sourceSampleRate: packet.buffer.format.sampleRate, packet: packet)
    }

    public func enqueue(_ buffer: AVAudioPCMBuffer, startFrameSourceRate: UInt64, sourceSampleRate: Double) {
        enqueue(buffer, startFrameSourceRate: startFrameSourceRate, sourceSampleRate: sourceSampleRate, packet: nil)
    }

    private func enqueue(_ buffer: AVAudioPCMBuffer, startFrameSourceRate: UInt64,
                         sourceSampleRate: Double, packet: CapturePacket?) {
        guard buffer.frameLength > 0, sourceSampleRate > 0, sourceSampleRate.isFinite,
              buffer.format.sampleRate == sourceSampleRate, buffer.format.commonFormat == .pcmFormatFloat32,
              let current = lock.withLock({ grant }) else { return }
        let count = UInt64(buffer.frameLength)
        let floor = sourceSampleRate == current.sourceRate ? current.recordingFloor :
            UInt64((Double(current.recordingFloor) * sourceSampleRate / current.sourceRate).rounded(.up))
        var skip = floor > startFrameSourceRate ? floor - startFrameSourceRate : 0
        if let packet {
            guard packet.sessionID == current.sessionID, packet.armGeneration == current.generation,
                  packet.sequence >= current.minSequence, packet.inputStartFrame >= current.inputFloor else { return }
            if let startNs = packet.bufferStartNs, startNs < current.authorizedNs {
                let frames = Double(current.authorizedNs - startNs) * sourceSampleRate / 1_000_000_000
                skip = max(skip, UInt64(min(Double(count), frames.rounded(.up))))
            }
        }
        guard skip < count, startFrameSourceRate <= UInt64.max - count else { return }
        let admitted = lock.withLock {
            guard grant == current, pendingCount < maxPending else { return false }
            pendingCount += 1
            return true
        }
        guard admitted else { return }
        // Copy just the authorized suffix. No old sample may reach the filter,
        // even if its output would later be cropped to the correct frame range.
        guard let copy = Self.copySuffix(buffer, skip: Int(skip)) else {
            decrementPending(current)
            return
        }
        let start = startFrameSourceRate + skip
        queue.async { [self] in
            defer { decrementPending(current) }
            guard isCurrent(current) else { return }
            processBuffer(copy, start: start, grant: current)
        }
    }

    private static func copySuffix(_ buffer: AVAudioPCMBuffer, skip: Int) -> AVAudioPCMBuffer? {
        let remaining = buffer.frameLength - AVAudioFrameCount(skip)
        guard let copy = AVAudioPCMBuffer(pcmFormat: buffer.format, frameCapacity: remaining) else { return nil }
        copy.frameLength = remaining
        let stride = Int(buffer.format.streamDescription.pointee.mBytesPerFrame)
        let offset = skip * stride
        let bytes = Int(remaining) * stride
        let source = UnsafeMutableAudioBufferListPointer(buffer.mutableAudioBufferList)
        let destination = UnsafeMutableAudioBufferListPointer(copy.mutableAudioBufferList)
        guard stride > 0, !source.isEmpty, source.count == destination.count else { return nil }
        for (from, to) in zip(source, destination) {
            guard let src = from.mData, let dst = to.mData,
                  Int(from.mDataByteSize) >= offset + bytes, Int(to.mDataByteSize) >= bytes else { return nil }
            memcpy(dst, src.advanced(by: offset), bytes)
        }
        return copy
    }

    public func revoke(sessionID: String? = nil) {
        lock.withLock {
            if let sessionID, grant?.sessionID != sessionID { return }
            guard grant != nil else { return }
            armGeneration += 1
            grant = nil
            scheduleReset()
        }
    }

    /// Only graceful capture completion drains authorized PCM. Zero-length VSPK
    /// marks a true end of input, distinct from a reconnectable socket EOF.
    func finish() async {
        guard let current = lock.withLock({ grant }) else { close(); return }
        await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
            queue.async { [self] in
                defer {
                    close()
                    continuation.resume()
                }
                guard isCurrent(current), fd >= 0 else { return }
                try? converter.drain { output in
                    self.consume(output, end16k: self.previousEnd16k, grant: current)
                }
                guard fd >= 0, let target = lock.withLock({ attachedTarget }) else { return }
                let marker = SpeakerLiveSocket.encodePacket(startFrame: emittedFrames16k, samples: [])
                _ = writeAllNonBlocking(fd: fd, data: marker, grant: current, target: target)
            }
            // A stalled side channel must not hold up capture completion.
            DispatchQueue.global().asyncAfter(deadline: .now() + .milliseconds(200)) { [weak self] in
                self?.close()
            }
        }
    }

    public func close() {
        lock.withLock {
            guard !closed else { return }
            closed = true
            armGeneration += 1
            grant = nil
            scheduleReset()
        }
    }

    public func syncBufferedSummaryForTesting() -> (armed: Bool, sampleCount: Int, minStartFrame: UInt64?) {
        queue.sync { (isArmed, bufferedSamples, bufferedChunks.first?.startFrame) }
    }

    private func isCurrent(_ expected: Grant) -> Bool {
        lock.withLock { grant == expected }
    }

    private func decrementPending(_ expected: Grant) {
        lock.withLock {
            if grant == expected { pendingCount -= 1 }
        }
    }

    private func zeroAndReleaseBuffer() {
        for i in bufferedChunks.indices {
            bufferedChunks[i].samples.withUnsafeMutableBytes { raw in
                if let base = raw.baseAddress { memset(base, 0, raw.count) }
            }
        }
        bufferedChunks.removeAll(keepingCapacity: false)
        bufferedSamples = 0
    }

    private static func frame16k(_ frame: UInt64, rate: Double) -> UInt64 {
        UInt64((Double(frame) * 16_000 / rate).rounded(.up))
    }

    private func processBuffer(_ buffer: AVAudioPCMBuffer, start: UInt64, grant current: Grant) {
        let rate = buffer.format.sampleRate
        let end = start + UInt64(buffer.frameLength)
        let start16k = Self.frame16k(start, rate: rate)
        let end16k = Self.frame16k(end, rate: rate)
        guard end16k > max(current.floor16k, emittedFrames16k), isCurrent(current) else { return }
        // A streaming converter can hold the end of one packet until it sees
        // the next one. Timestamp its output on the *contiguous input run*.
        // End the run before a gap or overlap so no filter history crosses it.
        if previousEnd != start {
            if let previousEnd {
                let previousEnd16k = Self.frame16k(previousEnd, rate: rate)
                try? converter.drain { output in
                    consume(output, end16k: previousEnd16k, grant: current)
                }
            }
            converter = PCMConverter()
            convertedThrough16k = start16k
        }
        guard isCurrent(current) else { return }
        previousEnd = end
        previousEnd16k = end16k
        guard let converted = converter.convert(buffer, to: targetFormat, allowEmpty: true) else {
            previousEnd = nil
            return
        }
        consume(converted, end16k: end16k, grant: current)
    }

    private func consume(_ converted: AVAudioPCMBuffer, end16k: UInt64, grant current: Grant) {
        guard isCurrent(current), let channel = converted.floatChannelData?[0] else { return }
        let start16k = convertedThrough16k
        let upper = min(end16k, start16k + UInt64(converted.frameLength))
        convertedThrough16k = upper
        let lower = max(start16k, current.floor16k, emittedFrames16k)
        guard lower < upper else { return }
        let offset = Int(lower - start16k)
        let samples = Array(UnsafeBufferPointer(start: channel.advanced(by: offset), count: Int(upper - lower)))
        emittedFrames16k = upper
        if fd >= 0, let target = lock.withLock({ attachedTarget }) {
            if sendSamples(fd: fd, startFrame: lower, samples: samples, grant: current, target: target) {
                return
            }
            Darwin.close(fd)
            fd = -1
            let (notify, notifyHandler): (Bool, (@Sendable (String) -> Void)?) = lock.withLock {
                guard grant == current, attachedTarget === target else { return (false, nil) }
                attachedTarget = nil
                return (true, onDisconnectHandler)
            }
            if notify {
                target.disconnected()
                if let notifyHandler {
                    let sid = current.sessionID
                    DispatchQueue.global(qos: .utility).async { notifyHandler(sid) }
                }
            }
        }
        // A retry can safely replay this chunk. The worker trims duplicate frames.
        if isCurrent(current) {
            bufferedChunks.append(BufferedChunk(startFrame: lower, samples: samples))
            bufferedSamples += samples.count
            while bufferedSamples > Self.maxBufferedSamples {
                var oldest = bufferedChunks.removeFirst()
                bufferedSamples -= oldest.samples.count
                oldest.samples.withUnsafeMutableBytes { raw in
                    if let base = raw.baseAddress { memset(base, 0, raw.count) }
                }
            }
        }
    }

    private func sendSamples(fd: Int32, startFrame: UInt64, samples: [Float], grant current: Grant,
                             target: Endpoint, maxRetries: Int = 25) -> Bool {
        var offset = 0
        while offset < samples.count {
            guard isCurrent(current) else { return false }
            let end = min(offset + SpeakerLiveSocket.maxPacketSamples, samples.count)
            let chunk = Array(samples[offset..<end])
            let packet = SpeakerLiveSocket.encodePacket(startFrame: startFrame + UInt64(offset), samples: chunk)
            guard writeAllNonBlocking(fd: fd, data: packet, grant: current, target: target,
                                      maxRetries: maxRetries) else { return false }
            offset = end
        }
        return true
    }

    private func writeAllNonBlocking(fd: Int32, data: Data, grant current: Grant,
                                     target: Endpoint, maxRetries: Int = 25) -> Bool {
        data.withUnsafeBytes { raw -> Bool in
            guard let base = raw.baseAddress else { return true }
            var sent = 0
            var retries = 0
            while sent < data.count {
                // Only the nonblocking write is atomic with revoke. Never hold
                // the capture lock while waiting for the peer to make room.
                let n: Int? = lock.withLock {
                    guard grant == current, requestedTarget === target else { return nil }
                    return Darwin.write(fd, base.advanced(by: sent), data.count - sent)
                }
                guard let n else { return false }
                if n > 0 {
                    sent += n
                    retries = 0
                } else if n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK) {
                    retries += 1
                    if retries > maxRetries { return false }
                    usleep(2000)
                } else {
                    return false
                }
            }
            return true
        }
    }

    deinit {
        zeroAndReleaseBuffer()
        if fd >= 0 { Darwin.close(fd) }
    }
}
