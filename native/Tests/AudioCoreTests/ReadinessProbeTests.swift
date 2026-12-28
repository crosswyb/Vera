import AVFoundation
import XCTest
@testable import AudioCore

private final class TrialSource: CapturedAudioSource {
    var onAudio: ((AVAudioPCMBuffer) -> Void)?
    var onRateChange: (() -> Void)?
    var onFailure: ((String) -> Void)?
    var started = false
    var stopped = false
    var opening: () throws -> Void = {}

    func start() throws { started = true; try opening() }
    func stop() { stopped = true }

    func send(_ amplitude: Int16) {
        let buffer = AVAudioPCMBuffer(pcmFormat: SpeechPCM().format, frameCapacity: 1600)!
        buffer.frameLength = 1600
        buffer.int16ChannelData![0].initialize(repeating: amplitude, count: 1600)
        onAudio?(buffer)
    }
}

@MainActor
final class ReadinessProbeTests: XCTestCase {
    func testPermissionNoFramesSilentDeviceChangeAndSignalAreDistinct() async throws {
        for (expected, permission) in [("denied", AVAuthorizationStatus.denied), ("restricted", .restricted)] {
            let result = await ReadinessProbe.trial(
                source: .microphone, provider: nil, sample: nil, progress: { _ in XCTFail() },
                requestAccess: { permission }, makeSource: { _ in XCTFail(); return TrialSource() },
                recognize: { _, _, _ in XCTFail(); return "" })
            XCTAssertEqual(result["status"] as? String, expected)
        }
        for expected in ["denied", "noFrames", "silent", "signal", "deviceChanged", "capture"] {
            let device = TrialSource()
            device.opening = { [unowned device] in
                switch expected {
                case "denied": throw AudioCoreError.systemAudioDenied
                case "silent": device.send(0)
                case "signal": device.send(2048)
                case "deviceChanged": device.send(2048); device.onRateChange?()
                case "capture": device.onFailure?("synthetic failure")
                default: break
                }
            }
            let result = await ReadinessProbe.trial(
                source: .system, provider: nil, sample: nil, duration: .milliseconds(1),
                progress: { event in
                    XCTAssertTrue((0...1).contains(event["level"] as? Double ?? -1))
                }, requestAccess: { XCTFail(); return .denied },
                makeSource: { kind in XCTAssertEqual(kind, .system); return device },
                recognize: { _, _, _ in XCTFail(); return "" })
            XCTAssertTrue(device.started && device.stopped)
            XCTAssertEqual((result["reason"] ?? result["status"]) as? String, expected)
            XCTAssertNil(result["text"])
        }
    }

    func testInputIsReleasedBeforeRecognitionAndSamplesNeverOpenDevices() async {
        for output in ["", "合成输入"] {
            let device = TrialSource()
            device.opening = { [unowned device] in
                for _ in 0..<55 { device.send(4096) }
            }
            let result = await ReadinessProbe.trial(
                source: .microphone, provider: "qwen_local", sample: nil, duration: .milliseconds(1),
                progress: { _ in }, requestAccess: { .authorized }, makeSource: { _ in device },
                recognize: { engine, samples, url in
                    XCTAssertEqual(engine, "qwen_local")
                    XCTAssertTrue(device.stopped)
                    XCTAssertEqual(samples?.count, 80_000)
                    XCTAssertNil(url)
                    return output
                })
            XCTAssertEqual(result["status"] as? String, output.isEmpty ? "noText" : "passed")
        }
        let url = URL(fileURLWithPath: "/synthetic/sample.wav")
        for engine in ["qwen_local", "apple_local", "cloud"] {
            let result = await ReadinessProbe.trial(
                source: nil, provider: engine, sample: url, progress: { _ in },
                requestAccess: { XCTFail(); return .denied }, makeSource: { _ in XCTFail(); return TrialSource() },
                recognize: { provider, samples, sample in
                    XCTAssertNotEqual(provider, "cloud")
                    XCTAssertNil(samples)
                    XCTAssertEqual(sample, url)
                    return "完整识别"
                })
            XCTAssertEqual(result["status"] as? String, engine == "cloud" ? "failed" : "passed")
        }
    }

    func testCancellationStopsCaptureAndDiscardsLateText() async {
        for cancelDuringRecognition in [false, true] {
            let device = TrialSource()
            device.opening = { [unowned device] in
                device.send(4096)
                if !cancelDuringRecognition { withUnsafeCurrentTask { $0?.cancel() } }
            }
            let job = Task {
                await ReadinessProbe.trial(
                    source: .system, provider: "apple_local", sample: nil, duration: .milliseconds(1),
                    progress: { _ in }, requestAccess: { XCTFail(); return .denied }, makeSource: { _ in device },
                    recognize: { _, _, _ in
                        XCTAssertTrue(cancelDuringRecognition)
                        withUnsafeCurrentTask { $0?.cancel() }
                        return "迟到的合成文字"
                    })
            }
            let result = await job.value
            XCTAssertTrue(device.stopped)
            XCTAssertEqual(result["status"] as? String, "cancelled")
            XCTAssertNil(result["text"])
        }
    }

    func testQwenProbeUsesOnlyBoundedPCMOverStdin() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: root) }
        let worker = root.appendingPathComponent("fixture")
        let script = """
        #!/usr/bin/env python3
        import base64, json, sys
        assert len(sys.argv) == 1
        for line in sys.stdin:
            request = json.loads(line)
            if request["op"] == "shutdown":
                break
            assert request["op"] == "probe_pcm"
            assert "audio_path" not in request and "items" not in request
            assert base64.b64decode(request["pcm16le_mono_16k"], validate=True) == bytes([52,18]) * 80000
            print(json.dumps({"id":request["id"],"ok":True,"text":"合成样本"}), flush=True)
        """
        try script.write(to: worker, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: worker.path)
        let client = QwenASRClient(binaryOverride: worker, modelDirectoryOverride: root)
        for count in [0, 80_001] {
            do {
                _ = try await client.probePCM(Array(repeating: 1, count: count))
                XCTFail("Invalid input reached worker")
            } catch AudioCoreError.invalidConfig { }
        }
        let text = try await client.probePCM(Array(repeating: 0x1234, count: 80_000))
        await client.shutdownIfIdle()
        XCTAssertEqual(text, "合成样本")
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: root.path), ["fixture"])
    }

    func testCancellationWithBlockedQwenInputPipe() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: root) }
        let worker = root.appendingPathComponent("fixture")
        let script = """
        #!/usr/bin/env python3
        import signal
        signal.pause()
        """
        try script.write(to: worker, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: worker.path)
        let client = QwenASRClient(binaryOverride: worker, modelDirectoryOverride: root)
        let job = Task { try await client.probePCM(Array(repeating: .max, count: 80_000)) }
        for _ in 0..<500 {
            if await client.isWorkerRunning { break }
            try await Task.sleep(for: .milliseconds(5))
        }
        let running = await client.isWorkerRunning
        job.cancel()
        XCTAssertTrue(running)
        do {
            _ = try await job.value
            XCTFail("A cancelled probe returned a transcript")
        } catch QwenASRError.cancelled { }
        await client.shutdown()
    }
}
