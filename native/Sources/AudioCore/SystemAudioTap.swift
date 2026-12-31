// Adapted from Cicada SystemAudioTap.swift at 31574edbd43486eb5c4b958f82b503a63bb4697d.
// Copyright 2026 Cicada contributors. Licensed under Apache-2.0; see third_party/cicada.
import AVFoundation
import Accelerate
import AudioToolbox
import CoreAudio
import CoreMedia
import Darwin
import Dispatch
import Synchronization

// MARK: - Lock-Free SPSC Float Ring for CoreAudio RT Callback

/// Pre-allocated lock-free Single-Producer Single-Consumer (SPSC) float ring that decouples
/// CoreAudio's real-time IOProc thread from Swift heap allocations, locks, and AsyncStream.yield.
///
/// Memory invariant:
/// - Total pre-allocated RAM stays bounded (default ~1.08 MB <= 2 MB):
///   262,144 mono Float32 samples (1.0 MB, 5.46s @ 48 kHz) + 512 packet slots (16 KB)
///   + 8,192 stereo scratch frames (64 KB).
/// - Ownership invariant: the off-RT consumer copies every packet out of ring storage into a
///   freshly allocated, independently owned `AVAudioPCMBuffer` BEFORE advancing read cursors,
///   guaranteeing zero buffer aliasing with long-lived downstream retainers (`LiveCaptureRecognition.tail`).
internal final class SystemAudioTapRing: @unchecked Sendable {
    static let defaultSampleCapacity = 262_144 // 2^18 floats = 1.0 MB (5.46s @ 48 kHz)
    static let defaultPacketCapacity = 512     // 2^9 packets = 16 KB
    static let defaultScratchCapacity: UInt32 = 8_192 // 8,192 stereo frames = 64 KB
    private static let oversizedFrameSentinel: Int32 = -10874
    private static let overflowSentinel: Int32 = Int32.min

    struct PacketMeta {
        var sampleStart: UInt64 = 0
        var frameCount: UInt32 = 0
        var hasHostTime: UInt8 = 0
        var _pad0: UInt8 = 0
        var _pad1: UInt16 = 0
        var hostTime: UInt64 = 0
        var callbackHostTime: UInt64 = 0
    }

    let sampleCapacity: Int
    let packetCapacity: Int
    let scratchCapacity: UInt32
    let channelCount: UInt32
    private let sampleMask: UInt64
    private let packetMask: UInt64
    private let monoFormat: AVAudioFormat

    // Pre-allocated raw storage (freed only in deinit after RT stop + consumer stop).
    private let samples: UnsafeMutablePointer<Float>
    private let meta: UnsafeMutablePointer<PacketMeta>
    private let scratchLeft: UnsafeMutablePointer<Float>
    private let scratchRight: UnsafeMutablePointer<Float>
    private let scratchBufferList: UnsafeMutablePointer<AudioBufferList>
    private let scratchBufferListWordCount: Int

    // Lock-free SPSC atomic cursors and counters.
    private let sampleWriteCursor = Atomic<UInt64>(0)
    private let sampleReadCursor = Atomic<UInt64>(0)
    private let packetWriteCursor = Atomic<UInt64>(0)
    private let packetReadCursor = Atomic<UInt64>(0)
    // Reading frees storage before delivery. Retain a separate completion
    // cursor so the watchdog also sees a packet inside onBuffer.
    private let deliveredPacketCursor = Atomic<UInt64>(0)
    private let consumerSignaled = Atomic<UInt32>(0)
    private let droppedPackets = Atomic<UInt64>(0)
    private let droppedFrames = Atomic<UInt64>(0)
    private let pendingFailureCode = Atomic<Int32>(0)
    private let stopped = Atomic<UInt32>(0)
    private var reportedFailure = false
    private var boundAudioUnit: AudioUnit?

    // Dedicated off-RT consumer queue (.userInteractive) + lock-free coalescing DispatchSource wakeup.
    private let consumerQueueKey = DispatchSpecificKey<UInt8>()
    private let consumerQueue: DispatchQueue
    private let wakeSource: (any DispatchSourceUserDataAdd)?
    private let onBuffer: (AVAudioPCMBuffer, AudioCaptureTiming) -> Void
    private let onFailure: (String) -> Void

    var droppedPacketCount: UInt64 { droppedPackets.load(ordering: .relaxed) }
    var droppedFrameCount: UInt64 { droppedFrames.load(ordering: .relaxed) }
    var hasPendingAudio: Bool {
        let delivered = deliveredPacketCursor.load(ordering: .acquiring)
        return packetWriteCursor.load(ordering: .acquiring) != delivered
    }

    var estimatedMemoryBytes: Int {
        sampleCapacity * MemoryLayout<Float>.stride
            + packetCapacity * MemoryLayout<PacketMeta>.stride
            + Int(scratchCapacity) * 2 * MemoryLayout<Float>.stride
            + scratchBufferListWordCount * MemoryLayout<UInt64>.stride
    }

    init(
        monoFormat: AVAudioFormat,
        channelCount: UInt32 = 2,
        sampleCapacity: Int = defaultSampleCapacity,
        packetCapacity: Int = defaultPacketCapacity,
        scratchCapacity: UInt32 = defaultScratchCapacity,
        autoStartConsumer: Bool = true,
        onBuffer: @escaping (AVAudioPCMBuffer, AudioCaptureTiming) -> Void,
        onFailure: @escaping (String) -> Void
    ) {
        precondition(sampleCapacity > 0 && (sampleCapacity & (sampleCapacity - 1)) == 0,
                     "sampleCapacity must be a power of 2")
        precondition(packetCapacity > 0 && (packetCapacity & (packetCapacity - 1)) == 0,
                     "packetCapacity must be a power of 2")
        self.monoFormat = monoFormat
        self.channelCount = max(1, channelCount)
        self.sampleCapacity = sampleCapacity
        self.packetCapacity = packetCapacity
        self.scratchCapacity = max(512, scratchCapacity)
        self.sampleMask = UInt64(sampleCapacity - 1)
        self.packetMask = UInt64(packetCapacity - 1)
        self.onBuffer = onBuffer
        self.onFailure = onFailure

        self.samples = UnsafeMutablePointer<Float>.allocate(capacity: sampleCapacity)
        self.samples.initialize(repeating: 0, count: sampleCapacity)
        self.meta = UnsafeMutablePointer<PacketMeta>.allocate(capacity: packetCapacity)
        self.meta.initialize(repeating: PacketMeta(), count: packetCapacity)
        let cap = Int(self.scratchCapacity)
        self.scratchLeft = UnsafeMutablePointer<Float>.allocate(capacity: cap)
        self.scratchLeft.initialize(repeating: 0, count: cap)
        self.scratchRight = UnsafeMutablePointer<Float>.allocate(capacity: cap)
        self.scratchRight.initialize(repeating: 0, count: cap)

        let listByteSize = MemoryLayout<AudioBufferList>.size + MemoryLayout<AudioBuffer>.stride
        let wordCount = (listByteSize + MemoryLayout<UInt64>.stride - 1) / MemoryLayout<UInt64>.stride
        self.scratchBufferListWordCount = wordCount
        let rawList = UnsafeMutablePointer<UInt64>.allocate(capacity: wordCount)
        rawList.initialize(repeating: 0, count: wordCount)
        self.scratchBufferList = UnsafeMutableRawPointer(rawList).assumingMemoryBound(to: AudioBufferList.self)

        let queue = DispatchQueue(label: "com.zsjh.audiocore.tap.consumer", qos: .userInteractive)
        queue.setSpecific(key: consumerQueueKey, value: 1)
        self.consumerQueue = queue

        if autoStartConsumer {
            let source = DispatchSource.makeUserDataAddSource(queue: queue)
            self.wakeSource = source
            source.setEventHandler { [weak self] in
                self?.consumeLoop()
            }
            source.resume()
        } else {
            self.wakeSource = nil
        }
    }

    deinit {
        samples.deinitialize(count: sampleCapacity)
        samples.deallocate()
        meta.deinitialize(count: packetCapacity)
        meta.deallocate()
        scratchLeft.deinitialize(count: Int(scratchCapacity))
        scratchLeft.deallocate()
        scratchRight.deinitialize(count: Int(scratchCapacity))
        scratchRight.deallocate()
        let rawList = UnsafeMutableRawPointer(scratchBufferList).assumingMemoryBound(to: UInt64.self)
        rawList.deinitialize(count: scratchBufferListWordCount)
        rawList.deallocate()
    }

    @inline(__always)
    private func notifyConsumerFromRT() {
        if consumerSignaled.exchange(1, ordering: .sequentiallyConsistent) == 0 {
            wakeSource?.add(data: 1)
        }
    }

    @inline(__always)
    private func recordFailureFromRT(_ code: Int32) {
        _ = pendingFailureCode.compareExchange(expected: 0, desired: code, ordering: .sequentiallyConsistent)
        notifyConsumerFromRT()
    }

    func bindAudioUnit(_ unit: AudioUnit) {
        boundAudioUnit = unit
    }

    @inline(__always)
    func renderBoundUnitFromRT(timestamp: UnsafePointer<AudioTimeStamp>, bus: UInt32, frames: UInt32) -> OSStatus {
        guard let unit = boundAudioUnit else { return noErr }
        return renderFromRT(unit: unit, timestamp: timestamp, bus: bus, frames: frames)
    }

    /// Real-time CoreAudio IOProc entry point: zero heap allocations, zero locks, zero ObjC calls,
    /// zero AsyncStream.yield.
    @inline(__always)
    func renderFromRT(unit: AudioUnit, timestamp: UnsafePointer<AudioTimeStamp>, bus: UInt32, frames: UInt32) -> OSStatus {
        guard stopped.load(ordering: .relaxed) == 0 else { return noErr }
        guard frames > 0 else { return noErr }
        guard frames <= scratchCapacity else {
            recordFailureFromRT(Self.oversizedFrameSentinel)
            return noErr
        }

        let byteSize = frames &* UInt32(MemoryLayout<Float>.stride)
        let listPtr = UnsafeMutableAudioBufferListPointer(scratchBufferList)
        scratchBufferList.pointee.mNumberBuffers = channelCount >= 2 ? 2 : 1
        listPtr[0].mNumberChannels = 1
        listPtr[0].mDataByteSize = byteSize
        listPtr[0].mData = UnsafeMutableRawPointer(scratchLeft)
        if channelCount >= 2 {
            listPtr[1].mNumberChannels = 1
            listPtr[1].mDataByteSize = byteSize
            listPtr[1].mData = UnsafeMutableRawPointer(scratchRight)
        }

        var flags = AudioUnitRenderActionFlags()
        let status = AudioUnitRender(unit, &flags, timestamp, bus, frames, scratchBufferList)
        guard status == noErr else {
            recordFailureFromRT(status)
            return status
        }

        let ts = timestamp.pointee
        let hasHostTime = ts.mFlags.contains(.hostTimeValid)
        _ = pushFromRT(
            left: scratchLeft,
            right: channelCount >= 2 ? scratchRight : nil,
            channelCount: channelCount,
            frames: frames,
            hasHostTime: hasHostTime,
            hostTime: hasHostTime ? ts.mHostTime : 0
        )
        return noErr
    }

    /// Lock-free SPSC publish + in-place stereo-to-mono `vDSP_vasm` downmix directly into ring storage.
    @discardableResult
    @inline(__always)
    func pushFromRT(
        left: UnsafePointer<Float>,
        right: UnsafePointer<Float>?,
        channelCount: UInt32,
        frames: UInt32,
        hasHostTime: Bool,
        hostTime: UInt64,
        callbackHostTime: UInt64 = mach_absolute_time()
    ) -> Bool {
        guard frames > 0 else { return true }
        guard stopped.load(ordering: .relaxed) == 0 else { return false }

        let pktW = packetWriteCursor.load(ordering: .relaxed)
        let pktR = packetReadCursor.load(ordering: .acquiring)
        let sampW = sampleWriteCursor.load(ordering: .relaxed)
        let sampR = sampleReadCursor.load(ordering: .acquiring)
        let n = UInt64(frames)

        if (pktW &- pktR) >= UInt64(packetCapacity) || (sampW &- sampR) &+ n > UInt64(sampleCapacity) {
            _ = droppedPackets.wrappingAdd(1, ordering: .relaxed)
            _ = droppedFrames.wrappingAdd(n, ordering: .relaxed)
            recordFailureFromRT(Self.overflowSentinel)
            return false
        }

        let startIdx = Int(sampW & sampleMask)
        let count = Int(frames)
        let first = min(count, sampleCapacity - startIdx)
        let second = count - first

        if channelCount >= 2, let right {
            var half: Float = 0.5
            vDSP_vasm(left, 1, right, 1, &half, samples.advanced(by: startIdx), 1, vDSP_Length(first))
            if second > 0 {
                vDSP_vasm(left.advanced(by: first), 1, right.advanced(by: first), 1, &half, samples, 1, vDSP_Length(second))
            }
        } else {
            Darwin.memcpy(samples.advanced(by: startIdx), left, first * MemoryLayout<Float>.stride)
            if second > 0 {
                Darwin.memcpy(samples, left.advanced(by: first), second * MemoryLayout<Float>.stride)
            }
        }

        let slot = Int(pktW & packetMask)
        meta[slot] = PacketMeta(
            sampleStart: sampW,
            frameCount: frames,
            hasHostTime: hasHostTime ? 1 : 0,
            hostTime: hasHostTime ? hostTime : 0,
            callbackHostTime: callbackHostTime
        )

        sampleWriteCursor.store(sampW &+ n, ordering: .relaxed)
        packetWriteCursor.store(pktW &+ 1, ordering: .sequentiallyConsistent)
        notifyConsumerFromRT()
        return true
    }

    private func consumeLoop() {
        while stopped.load(ordering: .acquiring) == 0 {
            _ = drainAvailable()
            consumerSignaled.store(0, ordering: .sequentiallyConsistent)
            let pktW = packetWriteCursor.load(ordering: .sequentiallyConsistent)
            let pktR = packetReadCursor.load(ordering: .relaxed)
            let fail = pendingFailureCode.load(ordering: .sequentiallyConsistent)
            if pktW == pktR && (fail == 0 || reportedFailure) {
                break
            }
            if stopped.load(ordering: .acquiring) != 0 {
                break
            }
            _ = consumerSignaled.exchange(1, ordering: .sequentiallyConsistent)
        }
    }

    /// Drains all currently published packets into freshly owned `AVAudioPCMBuffer` instances.
    /// Zero aliasing: ring samples are copied out before read cursors advance.
    @discardableResult
    func drainAvailable() -> Int {
        drainAvailable(finishing: false)
    }

    private func drainAvailable(finishing: Bool) -> Int {
        var delivered = 0
        let pktW = packetWriteCursor.load(ordering: .acquiring)
        var pktR = packetReadCursor.load(ordering: .relaxed)
        while pktR != pktW && (finishing || stopped.load(ordering: .acquiring) == 0) {
            let m = meta[Int(pktR & packetMask)]
            let count = Int(m.frameCount)
            let nextSampleRead = m.sampleStart &+ UInt64(m.frameCount)

            guard let mono = AVAudioPCMBuffer(pcmFormat: monoFormat, frameCapacity: m.frameCount),
                  let dst = mono.floatChannelData else {
                sampleReadCursor.store(nextSampleRead, ordering: .releasing)
                pktR &+= 1
                packetReadCursor.store(pktR, ordering: .releasing)
                if !reportedFailure {
                    reportedFailure = true
                    onFailure("Cannot allocate mono system capture buffer.")
                }
                continue
            }

            mono.frameLength = m.frameCount
            let startIdx = Int(m.sampleStart & sampleMask)
            let first = min(count, sampleCapacity - startIdx)
            let second = count - first
            Darwin.memcpy(dst[0], samples.advanced(by: startIdx), first * MemoryLayout<Float>.stride)
            if second > 0 {
                Darwin.memcpy(dst[0].advanced(by: first), samples, second * MemoryLayout<Float>.stride)
            }

            // Advance SPSC read cursors only AFTER copying samples into the owned AVAudioPCMBuffer.
            sampleReadCursor.store(nextSampleRead, ordering: .releasing)
            pktR &+= 1
            packetReadCursor.store(pktR, ordering: .releasing)

            let hostTime: UInt64? = m.hasHostTime != 0 ? m.hostTime : nil
            onBuffer(mono, .init(firstSampleHostTime: hostTime, callbackHostTime: m.callbackHostTime))
            delivered += 1
        }
        deliveredPacketCursor.store(packetReadCursor.load(ordering: .relaxed), ordering: .releasing)
        // Surface pressure off the render thread, after the accepted prefix.
        let failCode = pendingFailureCode.load(ordering: .acquiring)
        if failCode != 0 && !reportedFailure {
            reportedFailure = true
            if failCode == Self.overflowSentinel {
                onFailure(AudioCoreError.inputOverflow.localizedDescription)
            } else if failCode == Self.oversizedFrameSentinel {
                onFailure("Cannot allocate system capture buffer.")
            } else {
                onFailure("AudioUnitRender failed (\(failCode)).")
            }
        }
        return delivered
    }

    /// Stops consumer draining safely and waits for any in-flight off-RT delivery to complete.
    /// Caller MUST stop the CoreAudio AudioUnit BEFORE calling `stopAndWait()`.
    func stopAndWait() {
        let firstStop = stopped.exchange(1, ordering: .sequentiallyConsistent) == 0
        wakeSource?.cancel()
        // The producer is already stopped. Join the current consumer before
        // draining its remaining packets, while the input stream is still open.
        if DispatchQueue.getSpecific(key: consumerQueueKey) == nil {
            consumerQueue.sync { _ = drainAvailable(finishing: true) }
        } else if firstStop {
            _ = drainAvailable(finishing: true)
        }
    }
}

// MARK: - System audio tap

/// Captures the audio that is currently going to the default output device.
/// This uses Core Audio process taps, so it only needs the "System Audio
/// Recording" privacy grant and never asks for Screen Recording.
/// Silence does not establish permission denial. No private permission APIs are used.
final class SystemAudioTap: TimestampedAudioSource {
    /// Diagnostic probes can select only their synthetic playback process.
    var includedProcessID: pid_t?
    /// Called on the ring's serial consumer queue.
    var onAudio: ((AVAudioPCMBuffer) -> Void)?
    var onTimedAudio: ((AVAudioPCMBuffer, AudioCaptureTiming) -> Void)?
    /// Called on the main queue when the output device changes its sample rate. A Bluetooth headset
    /// drops to 16 or 24 kHz when a meeting opens its mic: the tap's format no longer matches and it
    /// hears nothing, so it must start again.
    var onRateChange: (() -> Void)?
    var onFailure: ((String) -> Void)?
    var onDiagnostic: ((String) -> Void)?
    var alignsToWallClock: Bool { true }
    var hasPendingAudio: Bool { ring?.hasPendingAudio ?? false }
    private var rateListener: (device: AudioObjectID, block: AudioObjectPropertyListenerBlock)?
    private var outputListener: AudioObjectPropertyListenerBlock?
    private static let outputAddress = AudioObjectPropertyAddress(
        mSelector: kAudioHardwarePropertyDefaultOutputDevice,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain
    )
    private static let rateAddress = AudioObjectPropertyAddress(
        mSelector: kAudioDevicePropertyNominalSampleRate,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain
    )

    private var audioUnit: AudioUnit?
    private var tapID = AudioObjectID(kAudioObjectUnknown)
    private var aggregateID = AudioObjectID(kAudioObjectUnknown)
    private var clientFormat: AVAudioFormat?
    private var monoFormat: AVAudioFormat?
    private var ring: SystemAudioTapRing?

    static func defaultOutputDevice() -> AudioObjectID? {
        var device = AudioObjectID(kAudioObjectUnknown)
        var size = UInt32(MemoryLayout<AudioObjectID>.size)
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultOutputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let status = AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size, &device)
        if status != noErr || device == kAudioObjectUnknown { return nil }
        return device
    }

    private static func sampleRate(_ device: AudioObjectID) -> Float64? {
        var rate: Float64 = 0
        var size = UInt32(MemoryLayout<Float64>.size)
        var addr = rateAddress
        let status = AudioObjectGetPropertyData(device, &addr, 0, nil, &size, &rate)
        return status == noErr && rate > 0 ? rate : nil
    }

    static func ownProcessObject() -> AudioObjectID? {
        processObject(for: getpid())
    }

    static func processObject(for processID: pid_t) -> AudioObjectID? {
        var pid = processID
        var obj = AudioObjectID(kAudioObjectUnknown)
        var size = UInt32(MemoryLayout<AudioObjectID>.size)
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyTranslatePIDToProcessObject,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let status = AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr,
                                                UInt32(MemoryLayout<pid_t>.size), &pid, &size, &obj)
        return status == noErr && obj != kAudioObjectUnknown ? obj : nil
    }

    /// How many input channels a device has: a headset, AirPods or a virtual machine's sound
    /// device has a microphone on the same device as its speakers.
    static func inputChannels(_ device: AudioObjectID) -> Int {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreamConfiguration,
            mScope: kAudioObjectPropertyScopeInput,
            mElement: kAudioObjectPropertyElementMain
        )
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(device, &addr, 0, nil, &size) == noErr, size > 0 else { return 0 }
        let raw = UnsafeMutableRawPointer.allocate(byteCount: Int(size), alignment: MemoryLayout<AudioBufferList>.alignment)
        defer { raw.deallocate() }
        guard AudioObjectGetPropertyData(device, &addr, 0, nil, &size, raw) == noErr else { return 0 }
        let list = UnsafeMutableAudioBufferListPointer(raw.assumingMemoryBound(to: AudioBufferList.self))
        return list.reduce(0) { $0 + Int($1.mNumberChannels) }
    }

    private static func defaultOutputUID() -> String? {
        guard let device = defaultOutputDevice() else { return nil }
        var uid: CFString = "" as CFString
        var size = UInt32(MemoryLayout<CFString>.size)
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyDeviceUID,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let status = withUnsafeMutablePointer(to: &uid) { ptr in
            AudioObjectGetPropertyData(device, &addr, 0, nil, &size, ptr)
        }
        if status != noErr { return nil }
        return uid as String
    }

    private func fail(_ code: Int, _ message: String) -> any Error {
        stop()
        if code == Int(kAudioDevicePermissionsError) { return AudioCoreError.systemAudioDenied }
        return NSError(domain: "ZSJHAudio", code: code, userInfo: [NSLocalizedDescriptionKey: message])
    }

    func start() throws {
        try start(setup: nil)
    }

    func start(setup: ((Bool) -> Void)?) throws {
        stop()

        // Core Audio may block synchronously awaiting permission. Disarm
        // before starting IO, including when setup throws and is retried.
        setup?(true)
        var configuring = true
        defer { if configuring { setup?(false) } }

        // Exclude this host only. This does not establish future AI playback-loop safety.
        let desc: CATapDescription
        if let includedProcessID {
            guard let process = Self.processObject(for: includedProcessID) else {
                throw fail(-4, "Synthetic playback process is not an active Core Audio process.")
            }
            desc = CATapDescription(stereoMixdownOfProcesses: [process])
        } else {
            desc = CATapDescription(stereoGlobalTapButExcludeProcesses: Self.ownProcessObject().map { [$0] } ?? [])
        }
        desc.name = "ZSJH AudioCore"
        desc.isPrivate = true

        var tap = AudioObjectID(kAudioObjectUnknown)
        var status = AudioHardwareCreateProcessTap(desc, &tap)
        guard status == noErr else { throw fail(Int(status), "Cannot create system audio tap (\(status)).") }
        tapID = tap

        guard let outputUID = Self.defaultOutputUID() else { throw fail(-1, "No default output device.") }

        let aggregateUID = "com.zsjh.audiocore.\(UUID().uuidString)"
        let aggregate: [String: Any] = [
            kAudioAggregateDeviceNameKey: "ZSJH Audio Tap",
            kAudioAggregateDeviceUIDKey: aggregateUID,
            kAudioAggregateDeviceMainSubDeviceKey: outputUID,
            kAudioAggregateDeviceIsPrivateKey: true,
            kAudioAggregateDeviceIsStackedKey: false,
            kAudioAggregateDeviceTapAutoStartKey: true,
            kAudioAggregateDeviceSubDeviceListKey: [[kAudioSubDeviceUIDKey: outputUID]],
            kAudioAggregateDeviceTapListKey: [[
                kAudioSubTapUIDKey: desc.uuid.uuidString,
                kAudioSubTapDriftCompensationKey: true,
            ]],
        ]
        var aggregateID = AudioObjectID(kAudioObjectUnknown)
        status = AudioHardwareCreateAggregateDevice(aggregate as CFDictionary, &aggregateID)
        guard status == noErr else { throw fail(Int(status), "Cannot create aggregate audio device (\(status)).") }
        self.aggregateID = aggregateID

        var component = AudioComponentDescription(
            componentType: kAudioUnitType_Output,
            componentSubType: kAudioUnitSubType_HALOutput,
            componentManufacturer: kAudioUnitManufacturer_Apple,
            componentFlags: 0,
            componentFlagsMask: 0
        )
        guard let found = AudioComponentFindNext(nil, &component) else { throw fail(-2, "HAL audio component unavailable.") }
        var unit: AudioUnit?
        status = AudioComponentInstanceNew(found, &unit)
        guard status == noErr, let unit else { throw fail(Int(status), "Cannot create audio unit (\(status)).") }
        audioUnit = unit

        var disableOutput: UInt32 = 0
        status = AudioUnitSetProperty(unit, kAudioOutputUnitProperty_EnableIO, kAudioUnitScope_Output, 0,
                                      &disableOutput, UInt32(MemoryLayout<UInt32>.size))
        guard status == noErr else { throw fail(Int(status), "Cannot disable audio output (\(status)).") }
        var enableInput: UInt32 = 1
        status = AudioUnitSetProperty(unit, kAudioOutputUnitProperty_EnableIO, kAudioUnitScope_Input, 1,
                                      &enableInput, UInt32(MemoryLayout<UInt32>.size))
        guard status == noErr else { throw fail(Int(status), "Cannot enable tap input (\(status)).") }

        var device = aggregateID
        status = AudioUnitSetProperty(unit, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global, 0,
                                      &device, UInt32(MemoryLayout<AudioObjectID>.size))
        guard status == noErr else { throw fail(Int(status), "Cannot attach aggregate audio device (\(status)).") }

        // Two rates. The unit can't convert on its input side, so the client format takes the rate
        // the unit reports, or every render fails with -10863. But the samples come at the
        // aggregate's rate, which the output device sets: a headset in a call runs it at 16 kHz while
        // the unit still says 48, and read as 48 kHz those samples are a third of the speed and
        // nothing is recognized. AudioRouter resamples from the aggregate's rate.
        var hardware = AudioStreamBasicDescription()
        var hardwareSize = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        let read = AudioUnitGetProperty(unit, kAudioUnitProperty_StreamFormat, kAudioUnitScope_Input, 1,
                                        &hardware, &hardwareSize)
        let sampleRate = read == noErr && hardware.mSampleRate > 0 ? hardware.mSampleRate : 48_000
        let samplesRate = Self.sampleRate(aggregateID) ?? sampleRate
        onDiagnostic?("Audio unit \(Int(sampleRate)) Hz; captured samples \(Int(samplesRate)) Hz.")
        var asbd = AudioStreamBasicDescription(
            mSampleRate: sampleRate,
            mFormatID: kAudioFormatLinearPCM,
            mFormatFlags: kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked | kAudioFormatFlagIsNonInterleaved,
            mBytesPerPacket: 4,
            mFramesPerPacket: 1,
            mBytesPerFrame: 4,
            mChannelsPerFrame: 2,
            mBitsPerChannel: 32,
            mReserved: 0
        )
        guard let clientFormat = AVAudioFormat(streamDescription: &asbd) else { throw fail(-3, "Invalid capture format.") }
        guard let monoFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: samplesRate, channels: 1, interleaved: false) else {
            throw fail(-3, "Invalid mono capture format.")
        }
        self.clientFormat = clientFormat
        self.monoFormat = monoFormat

        var maxFramesPerSlice: UInt32 = 4096
        var maxFramesSize = UInt32(MemoryLayout<UInt32>.size)
        _ = AudioUnitGetProperty(unit, kAudioUnitProperty_MaximumFramesPerSlice, kAudioUnitScope_Global, 0,
                                 &maxFramesPerSlice, &maxFramesSize)
        let scratchCap = max(SystemAudioTapRing.defaultScratchCapacity, maxFramesPerSlice)
        let activeRing = SystemAudioTapRing(
            monoFormat: monoFormat,
            channelCount: asbd.mChannelsPerFrame,
            scratchCapacity: scratchCap,
            onBuffer: { [weak self] buffer, timing in
                self?.deliver(buffer, timing: timing)
            },
            onFailure: { [weak self] message in
                // A disconnected output can fail rendering before Core Audio
                // delivers its default-device notification.
                if message.hasPrefix("AudioUnitRender failed") { self?.onRateChange?() }
                else { self?.onFailure?(message) }
            }
        )
        self.ring = activeRing

        status = AudioUnitSetProperty(unit, kAudioUnitProperty_StreamFormat, kAudioUnitScope_Output, 1,
                                      &asbd, UInt32(MemoryLayout<AudioStreamBasicDescription>.size))
        guard status == noErr else { throw fail(Int(status), "Cannot configure audio format (\(status)).") }

        // The aggregate's inputs are the output device's own inputs first, then the tap. When the
        // output device has a microphone (a headset, AirPods, a virtual machine's sound device),
        // the first two channels are that microphone, not what the Mac plays: skip past them.
        let mics = Self.defaultOutputDevice().map(Self.inputChannels) ?? 0
        if mics > 0 {
            var map: [Int32] = [Int32(mics), Int32(mics + 1)]
            status = AudioUnitSetProperty(unit, kAudioOutputUnitProperty_ChannelMap, kAudioUnitScope_Output, 1,
                                          &map, UInt32(MemoryLayout<Int32>.size * map.count))
            guard status == noErr else { throw fail(Int(status), "Cannot map system tap channels (\(status)).") }
        }

        // RT callback holds an unretained pointer directly to `activeRing` (guaranteed alive
        // until after `AudioOutputUnitStop` + `AudioComponentInstanceDispose` complete in `stop()`),
        // eliminating even Swift ARC retain/release traffic on the CoreAudio RT thread.
        activeRing.bindAudioUnit(unit)
        var callback = AURenderCallbackStruct(
            inputProc: { refCon, _, timestamp, bus, frames, _ in
                let ring = Unmanaged<SystemAudioTapRing>.fromOpaque(refCon).takeUnretainedValue()
                return ring.renderBoundUnitFromRT(timestamp: timestamp, bus: bus, frames: frames)
            },
            inputProcRefCon: Unmanaged.passUnretained(activeRing).toOpaque()
        )
        status = AudioUnitSetProperty(unit, kAudioOutputUnitProperty_SetInputCallback, kAudioUnitScope_Global, 0,
                                      &callback, UInt32(MemoryLayout<AURenderCallbackStruct>.size))
        guard status == noErr else { throw fail(Int(status), "Cannot configure audio callback (\(status)).") }

        status = AudioUnitInitialize(unit)
        guard status == noErr else { throw fail(Int(status), "Cannot initialize audio unit (\(status)).") }
        setup?(false)
        configuring = false
        status = AudioOutputUnitStart(unit)
        guard status == noErr else { throw fail(Int(status), "Cannot start audio capture (\(status)).") }

        if let output = Self.defaultOutputDevice() {
            let was = Self.sampleRate(output) ?? 0
            let block: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
                guard let self, let now = Self.sampleRate(output), now != was else { return }
                self.onRateChange?()
            }
            var addr = Self.rateAddress
            if AudioObjectAddPropertyListenerBlock(output, &addr, .main, block) == noErr {
                rateListener = (output, block)
            }
        }
        let outputBlock: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            if Self.defaultOutputUID() != outputUID { self?.onRateChange?() }
        }
        var outputAddress = Self.outputAddress
        if AudioObjectAddPropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject), &outputAddress, .main, outputBlock) == noErr {
            outputListener = outputBlock
        }
    }

    var droppedFrameCount: UInt64 { ring?.droppedFrameCount ?? 0 }

    func stop() {
        if let outputListener {
            var address = Self.outputAddress
            AudioObjectRemovePropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject), &address, .main, outputListener)
        }
        outputListener = nil
        if let (device, block) = rateListener {
            var addr = Self.rateAddress
            AudioObjectRemovePropertyListenerBlock(device, &addr, .main, block)
        }
        rateListener = nil
        if let unit = audioUnit {
            AudioOutputUnitStop(unit)
            AudioUnitUninitialize(unit)
            AudioComponentInstanceDispose(unit)
        }
        audioUnit = nil
        if aggregateID != kAudioObjectUnknown {
            AudioHardwareDestroyAggregateDevice(aggregateID)
        }
        aggregateID = kAudioObjectUnknown
        if tapID != kAudioObjectUnknown {
            AudioHardwareDestroyProcessTap(tapID)
        }
        tapID = kAudioObjectUnknown
        if let activeRing = ring {
            activeRing.stopAndWait()
            ring = nil
        }
        clientFormat = nil
        monoFormat = nil
    }

    deinit { stop() }
}
