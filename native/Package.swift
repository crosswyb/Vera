// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "ZSJHAudio",
    platforms: [.macOS("26.0")],
    products: [
        .library(name: "AudioCore", targets: ["AudioCore"]),
        .executable(name: "AudioHelper", targets: ["AudioHelper"]),
        .executable(name: "DesktopHost", targets: ["DesktopHost"]),
        .executable(name: "SpeakerWorker", targets: ["SpeakerWorker"]),
    ],
    targets: [
        .target(name: "AudioCore", exclude: ["Resources"]),
        .executableTarget(name: "AudioHelper", dependencies: ["AudioCore"]),
        .executableTarget(name: "DesktopHost", dependencies: ["AudioCore"]),
        .executableTarget(name: "SpeakerWorker", dependencies: ["AudioCore"]),
        .testTarget(name: "AudioCoreTests", dependencies: ["AudioCore"]),
    ],
    swiftLanguageModes: [.v5]
)
