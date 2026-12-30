import Accelerate
import AVFoundation
import Foundation

/// Adaptive spectral/energy Voice Activity Detector (VAD) + noise-floor tracker.
/// Uses Accelerate (vDSP) so it runs in sub-millisecond time without external deps.
final class AdaptiveSpeechVAD {
    private var noiseFloor: Float
    private let baseFloor: Float
    private var hangoverFrames = 0
    private let hangoverLimit = 6

    init(source: AudioSourceKind) {
        self.baseFloor = source == .system ? 0.003 : 0.006
        self.noiseFloor = self.baseFloor
    }

    struct Assessment {
        let rms: Float
        let speechBandRMS: Float
        let noiseFloor: Float
        let isSpeech: Bool
    }

    func process(_ buffer: AVAudioPCMBuffer) -> Assessment {
        let count = Int(buffer.frameLength)
        guard count > 0, let channelData = buffer.floatChannelData else {
            return Assessment(rms: 0, speechBandRMS: 0, noiseFloor: noiseFloor, isSpeech: false)
        }
        let samples = channelData[0]
        var rms: Float = 0
        vDSP_rmsqv(samples, 1, &rms, vDSP_Length(count))

        // Estimate speech-band activity via first-order pre-emphasis energy (reduces <150Hz hum/rumble)
        // and zero-crossing sanity check (filters pure DC / ultra-high hiss).
        var diffSqSum: Float = 0
        var zeroCrossings = 0
        if count > 1 {
            var prev = samples[0]
            for i in 1..<count {
                let cur = samples[i]
                let d = cur - 0.92 * prev
                diffSqSum += d * d
                if (cur >= 0 && prev < 0) || (cur < 0 && prev >= 0) {
                    zeroCrossings += 1
                }
                prev = cur
            }
        }
        let speechBandRMS = count > 1 ? sqrtf(diffSqSum / Float(count - 1)) : rms
        let zcr = count > 1 ? Float(zeroCrossings) / Float(count - 1) : 0

        // Asymmetric noise floor adaptation: tracks down fast, tracks up slowly.
        if rms < noiseFloor {
            noiseFloor = max(baseFloor * 0.5, 0.85 * noiseFloor + 0.15 * rms)
        } else if rms < noiseFloor * 2.2 {
            noiseFloor = min(0.05, 0.985 * noiseFloor + 0.015 * rms)
        }

        let dynamicThreshold = max(baseFloor, noiseFloor * 2.1)
        let zcrSane = zcr > 0.002 && zcr < 0.65
        let activeNow = (rms > dynamicThreshold || speechBandRMS > dynamicThreshold * 0.85) && zcrSane

        if activeNow {
            hangoverFrames = hangoverLimit
        } else if hangoverFrames > 0 {
            hangoverFrames -= 1
        }
        return Assessment(rms: rms, speechBandRMS: speechBandRMS, noiseFloor: noiseFloor, isSpeech: activeNow || hangoverFrames > 0)
    }
}

/// Shared cross-track acoustic echo-bleed gate between SystemAudioTap and MicrophoneSource.
/// Never alters the lossless recording stream; only attenuates speaker bleed fed to ASR.
final class EchoBleedTracker: @unchecked Sendable {
    private struct Sample {
        let timestampNs: UInt64
        let rms: Float
    }

    private let lock = NSLock()
    private var systemHistory: [Sample] = []
    private let echoWindowNs: UInt64 = 260_000_000  // 260 ms acoustic room bleed tail
    private let minLeadNs: UInt64 = 4_000_000       // 4 ms minimum propagation

    func resetPlayback() {
        lock.withLock { systemHistory.removeAll(keepingCapacity: true) }
    }

    func recordSystemPlayback(rms: Float, timestampNs: UInt64 = DispatchTime.now().uptimeNanoseconds) {
        lock.lock()
        systemHistory.append(Sample(timestampNs: timestampNs, rms: rms))
        let cutoff = timestampNs > 400_000_000 ? timestampNs - 400_000_000 : 0
        if let idx = systemHistory.firstIndex(where: { $0.timestampNs >= cutoff }), idx > 0 {
            systemHistory.removeFirst(idx)
        } else if systemHistory.count > 128 {
            systemHistory.removeFirst(systemHistory.count - 128)
        }
        lock.unlock()
    }

    func recentSystemRMS(at timestampNs: UInt64 = DispatchTime.now().uptimeNanoseconds) -> Float {
        lock.lock()
        defer { lock.unlock() }
        let minTime = timestampNs > echoWindowNs ? timestampNs - echoWindowNs : 0
        let maxTime = timestampNs > minLeadNs ? timestampNs - minLeadNs : timestampNs
        var peak: Float = 0
        for sample in systemHistory where sample.timestampNs >= minTime && sample.timestampNs <= maxTime {
            if sample.rms > peak { peak = sample.rms }
        }
        return peak
    }

    /// Evaluates whether a microphone buffer is dominated by speaker bleed from system playback.
    /// Returns a softly attenuated buffer for ASR when bleed is detected, preserving double-talk.
    func filterMicrophoneForASR(
        _ buffer: AVAudioPCMBuffer,
        micRMS: Float,
        noiseFloor: Float,
        vadSpeech: Bool,
        timestampNs: UInt64 = DispatchTime.now().uptimeNanoseconds
    ) -> (buffer: AVAudioPCMBuffer, voiced: Bool, suppressed: Bool) {
        let sysRMS = recentSystemRMS(at: timestampNs)
        // Only suppress when system audio is clearly audible and mic signal is lower than
        // plausible echo coupling (with double-talk protection when mic exceeds near-end surge).
        let isBleedDominated = sysRMS > 0.015
            && micRMS < sysRMS * 0.55
            && micRMS < max(noiseFloor * 6.0, sysRMS * 0.35)
        guard isBleedDominated else {
            return (buffer, vadSpeech, false)
        }
        guard let copy = Self.attenuatedCopy(of: buffer, gain: 0.06) else {
            return (buffer, false, true)
        }
        return (copy, false, true)
    }

    static func attenuatedCopy(of buffer: AVAudioPCMBuffer, gain: Float) -> AVAudioPCMBuffer? {
        guard let copy = AVAudioPCMBuffer(pcmFormat: buffer.format, frameCapacity: buffer.frameLength),
              let srcChannels = buffer.floatChannelData,
              let dstChannels = copy.floatChannelData else { return nil }
        copy.frameLength = buffer.frameLength
        let count = vDSP_Length(buffer.frameLength)
        var g = gain
        let channelCount = Int(buffer.format.channelCount)
        for ch in 0..<channelCount {
            vDSP_vsmul(srcChannels[ch], 1, &g, dstChannels[ch], 1, count)
        }
        return copy
    }
}
