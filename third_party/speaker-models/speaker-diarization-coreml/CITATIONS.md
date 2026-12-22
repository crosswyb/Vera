# Upstream Attribution & Academic Citations

This application downloads (at runtime, on explicit user opt-in) unmodified CoreML-converted
weights derived from the following upstream works. No model weights are distributed in this
source repository or inside the application bundle.

## 1. LS-EEND CoreML (`FluidInference/ls-eend-coreml`, MIT License)
- Original Architecture & Checkpoints: Audio-WestlakeU (`LS-EEND`: Linear-complexity Streaming End-to-End Neural Diarization)
- CoreML Conversion: Fluid Inference (`FluidInference/ls-eend-coreml`, MIT License)
- Citation:
  - Di Liang, Nian Shao, Xiaofei Li, "LS-EEND: Long-Form Streaming End-to-End Neural Diarization with Online Attractor Extraction", IEEE/ACM TASLP / arXiv:2409.12613.

## 2. Speaker Diarization Community-1 CoreML (`FluidInference/speaker-diarization-coreml`, CC-BY-4.0)
- License: Creative Commons Attribution 4.0 International (https://creativecommons.org/licenses/by/4.0/)
- Modifications: Converted to CoreML `.mlmodelc` format by Fluid Inference (`FluidInference/speaker-diarization-coreml`, pinned commit `7eab74f3463c736418d0eb10296261ae581146c9`).
- Upstream Rights Holders & Citations:
  - **pyannote**: Herve Bredin, "pyannote.audio 2.1 speaker diarization pipeline: principle, benchmark, and recipe", Interspeech 2023; Alexis Plaquet & Herve Bredin, "Powerset multi-class cross entropy loss for neural speaker diarization", Interspeech 2023.
  - **WeSpeaker**: Hongji Wang, Chengdong Liang, Shuai Wang, Zhengyang Chen, Binbin Zhang, Xu Xiang, Yanlei Deng, Yanmin Qian, "WeSpeaker: A Research and Production Oriented Speaker Embedding Learning Toolkit", ICASSP 2023.
  - **BUT Speech@FIT** (Brno University of Technology): Federico Landini et al., VBx / PLDA speaker clustering methodology.
  - **Fluid Inference**: CoreML conversion and packaging (`FluidInference/speaker-diarization-coreml`).
