import AVFoundation
import CoreAudio

protocol CapturedAudioSource: AnyObject {
    var onAudio: ((AVAudioPCMBuffer) -> Void)? { get set }
    var onRateChange: (() -> Void)? { get set }
    var onFailure: ((String) -> Void)? { get set }
    /// Real hardware capture sources run against the host monotonic clock and
    /// may pause callbacks during silence; synthetic test fixtures drive frame
    /// delivery explicitly without wall-clock padding.
    var alignsToWallClock: Bool { get }
    /// Published audio not yet handed off to the capture stream.
    var hasPendingAudio: Bool { get }
    func start() throws
    func stop()
}

extension CapturedAudioSource {
    var alignsToWallClock: Bool { false }
    var hasPendingAudio: Bool { false }
}

/// Only the device can supply the first sample time used for consent. A buffered
/// source also preserves the original callback clock for recording alignment.
struct AudioCaptureTiming {
    let firstSampleHostTime: UInt64?
    var callbackHostTime: UInt64?

    var firstSampleNs: UInt64? { firstSampleHostTime.map(AudioConvertHostTimeToNanos) }
    var callbackNs: UInt64? { callbackHostTime.map(AudioConvertHostTimeToNanos) }
}

/// Keep the original callback for untimed digital fixtures and standalone probes.
/// Hardware input must carry the first sample's host time, not the consumer's clock.
protocol TimestampedAudioSource: CapturedAudioSource {
    var onTimedAudio: ((AVAudioPCMBuffer, AudioCaptureTiming) -> Void)? { get set }
}

extension TimestampedAudioSource {
    func deliver(_ buffer: AVAudioPCMBuffer, hostTime: UInt64?) {
        deliver(buffer, timing: .init(firstSampleHostTime: hostTime))
    }

    func deliver(_ buffer: AVAudioPCMBuffer, timing: AudioCaptureTiming) {
        if let onTimedAudio {
            onTimedAudio(buffer, timing)
        } else {
            onAudio?(buffer)
        }
    }
}

/// Minimal default-input source. No device selection, voiceprints, or echo suppression.
final class MicrophoneSource: TimestampedAudioSource {
    var onAudio: ((AVAudioPCMBuffer) -> Void)?
    var onTimedAudio: ((AVAudioPCMBuffer, AudioCaptureTiming) -> Void)?
    var onRateChange: (() -> Void)?
    var onFailure: ((String) -> Void)?
    var alignsToWallClock: Bool { true }
    private let engine = AVAudioEngine()
    private var installed = false
    private var observer: NSObjectProtocol?

    func start() throws {
        stop()
        let input = engine.inputNode
        let format = input.outputFormat(forBus: 0)
        guard format.sampleRate > 0, format.channelCount > 0 else {
            throw AudioCoreError.invalidConfig("No microphone input format.")
        }
        input.installTap(onBus: 0, bufferSize: 4096, format: format) { [weak self] buffer, when in
            guard let self else { return }
            // The framework owns its buffer; copy before leaving this callback.
            guard let copy = AVAudioPCMBuffer(pcmFormat: buffer.format, frameCapacity: buffer.frameLength) else {
                self.onFailure?("Cannot allocate microphone buffer."); return
            }
            copy.frameLength = buffer.frameLength
            let source = UnsafeMutableAudioBufferListPointer(buffer.mutableAudioBufferList)
            let target = UnsafeMutableAudioBufferListPointer(copy.mutableAudioBufferList)
            for (from, to) in zip(source, target) {
                guard let src = from.mData, let dst = to.mData else { continue }
                memcpy(dst, src, min(Int(from.mDataByteSize), Int(to.mDataByteSize)))
            }
            self.deliver(copy, hostTime: when.isHostTimeValid ? when.hostTime : nil)
        }
        installed = true
        observer = NotificationCenter.default.addObserver(forName: .AVAudioEngineConfigurationChange,
                                                          object: engine, queue: .main) { [weak self] _ in
            self?.onRateChange?()
        }
        do { try engine.start() } catch { stop(); throw error }
    }

    func stop() {
        if let observer { NotificationCenter.default.removeObserver(observer) }
        observer = nil
        engine.stop()
        if installed { engine.inputNode.removeTap(onBus: 0) }
        installed = false
    }
    deinit { stop() }
}
