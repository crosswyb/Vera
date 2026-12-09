// swift-tools-version: 6.1
import PackageDescription

let package = Package(
    name: "ZSJHQwenASR",
    platforms: [.macOS("26.0")],
    products: [
        .executable(name: "ZSJHQwenASR", targets: ["ZSJHQwenASR"]),
    ],
    dependencies: [
        .package(url: "https://github.com/ml-explore/mlx-swift.git", exact: "0.33.1", traits: []),
    ],
    targets: [
        .executableTarget(
            name: "ZSJHQwenASR",
            dependencies: [
                .product(name: "MLX", package: "mlx-swift"),
                .product(name: "MLXNN", package: "mlx-swift"),
                .product(name: "MLXFast", package: "mlx-swift"),
                .product(name: "MLXFFT", package: "mlx-swift"),
            ],
            linkerSettings: [
                .linkedFramework("AVFoundation"),
                .linkedFramework("CoreMedia"),
                .linkedFramework("Metal"),
                .linkedFramework("Accelerate"),
            ]
        ),
    ],
    swiftLanguageModes: [.v5]
)
