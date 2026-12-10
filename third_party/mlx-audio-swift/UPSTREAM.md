# mlx-audio-swift extraction record

- Upstream: https://github.com/Blaizzy/mlx-audio-swift
- Fixed revision: `ea001a1087a813abd1d73d7267fb9f807bddb319`.
- Inspected and extracted: 2026-12-09.
- Upstream license: MIT; verbatim license retained in `LICENSE`.
- This folder contains provenance and license, not a full copy of `mlx-audio-swift`.

| Upstream source | SHA-256 of inspected original | Adapted destination |
|---|---|---|
| `Sources/MLXAudioCore/DSP.swift` | `42cbc9077ceb460fbfe970a955328900af7e3bc1d900dc5ccb79c104c14f9d35` | Whisper Slaney Mel filterbank + STFT only, `native/QwenASR/Sources/ZSJHQwenASR/MelSpectrogram.swift` |
| `Sources/MLXAudioSTT/Models/Qwen3ASR/Qwen3ASRConfig.swift` | `c7501f50667203f84d6ff635d961be4ad9ec995b8e88b3fcc2e0b10f5bf1c391` | Config types only, `native/QwenASR/Sources/ZSJHQwenASR/Qwen3ASRModel.swift` |
| `Sources/MLXAudioSTT/Models/Qwen3ASR/Qwen3ASR.swift` | `0fd54f3a16018dd80a6e4a5a7175cfb65dec30207c038992664c0fc1ef807fb9` | `Qwen3ASRModel` encoder/decoder inference only (ForcedAligner, Hub downloader, and `swift-transformers` excluded), `native/QwenASR/Sources/ZSJHQwenASR/Qwen3ASRModel.swift` |
| `LICENSE` | `fd330bb5d9adf9e65bfe4d8f6f90c808a4196ef5c98aad018a3344256fcb2374` | `third_party/mlx-audio-swift/LICENSE` |

Adapted files carry an adaptation notice. Only the 128-bin Whisper Mel frontend and `Qwen3-ASR` audio tower + Qwen3 text decoder graph are retained. Upstream `swift-transformers`, `swift-huggingface`, `swift-jinja`, Hub network downloading, disk-mutating `tokenizer.json` synthesis, ForcedAligner, TTS/VAD/STS targets, and other STT architectures are excluded. Byte-level BPE tokenization (`QwenBPETokenizer.swift`), `AVAssetReader` 16 kHz mono decoding (`AudioLoader.swift`), CJK-aware chunk joining, and NDJSON stdio IPC (`main.swift`) are first-party implementations.

Model weights (`mlx-community/Qwen3-ASR-1.7B-8bit`, Apache-2.0) are never bundled in the repository or `.app` archive; they are downloaded on explicit user action into `Application Support` and verified against SHA-256 digests.
