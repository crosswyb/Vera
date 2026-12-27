// Adapted from Cicada AudioFiles.swift at 31574edbd43486eb5c4b958f82b503a63bb4697d.
// Copyright 2026 Cicada contributors. Licensed under Apache-2.0; see third_party/cicada.
import AVFoundation

/// Confined to one stream consumer. No conversion work happens on the audio callback.
final class PCMConverter {
    private var converter: AVAudioConverter?
    private var pendingFrames: Double = 0

    func convert(_ input: AVAudioPCMBuffer, to format: AVAudioFormat, allowEmpty: Bool = false) -> AVAudioPCMBuffer? {
        if input.format == format { return input }
        if converter == nil || converter!.inputFormat != input.format || converter!.outputFormat != format {
            converter = AVAudioConverter(from: input.format, to: format)
            pendingFrames = 0
        }
        guard let converter else { return nil }
        // Include audio retained from earlier calls. A short next buffer can
        // otherwise fill the whole destination from buffered audio alone,
        // without ever requesting this input from the callback.
        let due = pendingFrames + Double(input.frameLength) * format.sampleRate / input.format.sampleRate
        guard due.isFinite, due >= 0, due <= Double(AVAudioFrameCount.max - 64) else { return nil }
        let capacity = AVAudioFrameCount(ceil(due)) + 64
        guard let output = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: capacity) else { return nil }
        var consumed = false
        var error: NSError?
        let status = converter.convert(to: output, error: &error) { _, state in
            if consumed { state.pointee = .noDataNow; return nil }
            consumed = true; state.pointee = .haveData
            return input
        }
        guard status != .error, consumed || input.frameLength == 0 else { return nil }
        pendingFrames = max(0, due - Double(output.frameLength))
        return allowEmpty || output.frameLength > 0 ? output : nil
    }

    /// A streaming resampler can retain valid audio until it sees end-of-stream.
    func drain(_ receive: (AVAudioPCMBuffer) throws -> Void) throws {
        guard let converter else { return }
        self.converter = nil
        pendingFrames = 0
        while true {
            guard let output = AVAudioPCMBuffer(pcmFormat: converter.outputFormat, frameCapacity: 4096) else {
                throw AudioCoreError.conversionFailed
            }
            var error: NSError?
            let status = converter.convert(to: output, error: &error) { _, state in
                state.pointee = .endOfStream
                return nil
            }
            guard status != .error else { throw AudioCoreError.conversionFailed }
            if output.frameLength > 0 { try receive(output) }
            if status == .endOfStream || output.frameLength == 0 { return }
        }
    }
}
