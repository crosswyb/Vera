import Darwin
import Foundation

if CommandLine.arguments.contains("--production-mode") {
    runProductionSpeakerWorker()
}
#if VERA_SPEAKER_WORKER_LAB
import AudioCore

private func poll(_ link:SpeakerPeerChannel, authority:SpeakerChannelScope) throws -> SpeakerPeerChannel.Receipt {
    while ContinuousClock.now < authority.deadline {
        if let receipt = try link.receive(for:authority.grant) { return receipt }
        usleep(250)
    }
    throw SpeakerLabError.unavailable
}

private var stage = "authorization"
private func runLocalSpeakerLab() throws {
    guard CommandLine.arguments.count == 1 else { throw SpeakerLabError.invalid }
    signal(SIGPIPE,SIG_IGN)
    let controlInput = FileHandle.standardInput
    guard isatty(controlInput.fileDescriptor) == 0 else { throw SpeakerLabError.invalid }
    var controlBytes = Data()
    while let chunk = try controlInput.read(upToCount:4_097-controlBytes.count), !chunk.isEmpty {
        controlBytes.append(chunk)
        guard controlBytes.count <= 4_096 else { throw SpeakerLabError.invalid }
    }
    let request = try JSONDecoder().decode(SpeakerWorkerLabControl.self,from:controlBytes)
    guard getppid() == request.hostPID, request.hostPID > 1 else { throw SpeakerLabError.invalid }
    let scope = try request.scope()
    let modelLocation = URL(fileURLWithPath:request.modelPath,isDirectory:true)
    let privateRoot = URL(fileURLWithPath:request.captureSocket).deletingLastPathComponent()
    guard modelLocation.deletingLastPathComponent().path == privateRoot.path,
          URL(fileURLWithPath:request.resultSocket).deletingLastPathComponent().path == privateRoot.path else {
        throw SpeakerLabError.invalid
    }
    let allowed = { getppid() == request.hostPID ? scope : nil }
    stage = "local_channel"
    let listener = try SpeakerWorkerLabSocket.listen(request.captureSocket)
    defer { close(listener); unlink(request.captureSocket) }
    let input = try SpeakerPeerChannel(ownedFD:SpeakerWorkerLabSocket.accept(listener),expectedPID:request.sourcePID,
                                       scope:scope,current:allowed)
    let output = try SpeakerPeerChannel(ownedFD:SpeakerWorkerLabSocket.connect(request.resultSocket),
                                        expectedPID:request.hostPID,scope:scope,current:allowed)
    let ready = try poll(output,authority:scope)
    try output.commit(ready,for:scope.grant) { bytes in
        guard bytes == Data([1]) else { throw SpeakerLabError.invalid }
    }
    stage = "pinned_model"
    let graph = try ApprovedDihardProbe.load(modelLocation)
    let stream = try LSEENDLabStream(model:graph)
    // Ready is a private flow signal. The audio recorder never waits for it.
    _ = try input.send(Data([2]),sequence:1,
                       frames:scope.allowedFrames.lowerBound..<(scope.allowedFrames.lowerBound+1),for:scope.grant)
    var outputNumber: UInt64 = 0
    var lastInput: UInt64 = scope.allowedFrames.lowerBound
    stage = "matching_intervals"
    while lastInput < scope.allowedFrames.upperBound {
        let frame = try poll(input,authority:scope)
        guard frame.frames.lowerBound >= lastInput else { throw SpeakerLabError.invalid }
        var samples: [Float] = []
        try input.commit(frame,for:scope.grant) { data in
            guard data.count == 3_200 else { throw SpeakerLabError.invalid }
            samples = data.withUnsafeBytes { raw in
                (0..<800).map { i in
                    Float(bitPattern:raw.loadUnaligned(fromByteOffset:4*i,as:UInt32.self).littleEndian)
                }
            }
        }
        for (range,slots) in try stream.push(samples,frames:frame.frames) {
            outputNumber += 1
            // Count plus unique grant-local slots only. No text, real name,
            // logits, raw PCM, or embedding can leave on the result socket.
            let payload = Data([UInt8(slots.count),0] + slots.map(UInt8.init))
            _ = try output.send(payload,sequence:outputNumber,frames:range,for:scope.grant)
        }
        lastInput = frame.frames.upperBound
        // Explicit lab acknowledgment paces the synthetic feeder. A future
        // live source drops expired windows instead of waiting for this.
        _ = try input.send(Data([1]),sequence:frame.sequence+1,frames:frame.frames,for:scope.grant)
    }
    // A distinct normal-close control is required. Receiving the maximum
    // consent span is not itself evidence that capture sealed successfully.
    let sealed = try poll(input,authority:scope)
    try input.commit(sealed,for:scope.grant) { bytes in
        guard bytes == Data([3]),sealed.frames.upperBound == lastInput else { throw SpeakerLabError.invalid }
    }
    for (range,slots) in try stream.finish(authorizedEnd:lastInput) {
        outputNumber += 1
        let payload = Data([UInt8(slots.count),1] + slots.map(UInt8.init))
        _ = try output.send(payload,sequence:outputNumber,frames:range,for:scope.grant)
    }
}

do { try runLocalSpeakerLab() }
catch {
    // Fixed stage code only, no model path, sound or transient values.
    let reason: String
    switch error {
    case SpeakerLabError.invalid: reason = "invalid"
    case SpeakerLabError.notPinned: reason = "unapproved"
    case SpeakerLabError.unavailable: reason = "unavailable"
    case SpeakerPeerChannel.Failure.stale: reason = "stale"
    case SpeakerPeerChannel.Failure.invalidFrame: reason = "frame"
    case SpeakerPeerChannel.Failure.wrongPeer: reason = "peer"
    case SpeakerPeerChannel.Failure.unavailable: reason = "channel"
    default: reason = "native"
    }
    FileHandle.standardError.write(Data("speaker_lab_\(stage)_\(reason)\n".utf8))
    exit(69)
}
#else
// Normal SwiftPM builds and distributed Vera cannot invoke laboratory
// inference. Build-app/build-desktop do not copy the worker or any model.
exit(78)
#endif
