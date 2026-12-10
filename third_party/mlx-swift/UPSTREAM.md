# MLX Swift dependency record

- Upstream: https://github.com/ml-explore/mlx-swift
- Fixed revision: `4838dd67987ffb10bfa75005cdf5f8766171d3e8` (release `0.33.1`).
- Upstream licenses & notices included in this directory:
  - `LICENSE` (`mlx-swift` MIT License, SHA-256 `44326a4ea062241ae6fc26ee2ec90bdc81af7eb7b9d3966181b733fa69d42057`).
  - `MLX-CORE-LICENSE` (`Source/Cmlx/mlx/LICENSE` MIT License, Copyright © 2023 Apple Inc., SHA-256 `ccfab7ccb2ea306f71531c8ca77bb55507606cd90768b1e32b8b52ab5b48cf01`).
  - `ACKNOWLEDGMENTS.md` (`PocketFFT` BSD-3-Clause, `metal-cpp` Apache-2.0, `gguf-tools` MIT, `nlohmann json` MIT; SHA-256 `f23d45af0d52ac04a82d4c28d1b65c05e482c654bd93e2b8b8e06248e21c5c43`).
- Transitive SwiftPM dependency: `apple/swift-numerics` (`1.1.1`, Apache-2.0 with Runtime Library Exception, Copyright Apple Inc. and the Swift Numerics project authors).

`mlx-swift` is compiled exclusively into the standalone on-device inference helper `native/QwenASR` (`Contents/Helpers/ZSJHQwenASR`), keeping `native/Package.swift` (`AudioCore`, `AudioHelper`, `DesktopHost`) free of external SwiftPM dependencies. Metal compute kernel sources are bundled offline in `Contents/Resources/mlx-default-shaders.json` and compiled via Apple's on-device Metal runtime compiler (`MTLDevice.makeLibrary(source:options:)`) on Apple Silicon without requiring Xcode or Command Line Tools.
