---
title: "feat: Vera Real-Time Pipeline Leap (DashScope + DeepSeek First)"
type: feat
status: active
date: 2026-12-04
---

# feat: Vera Real-Time Pipeline Leap (DashScope + DeepSeek First)

## Overview

本方案围绕百炼（DashScope）实时语音转写与 DeepSeek 文本推理/搜索主链路，对 Vera 实时会议管线进行全链路升级，同步开放渐进式实时短答预览（“放开看看效果”），确保从采音到可发言结论的端到端延迟与内容质量实现数量级跃升。

## Core Pillars & Milestones

- **M0（基线尺子）**：冻结离线可复现评测集（速度、转录精修、问题识别、回答质量）并跑出 build 68 基线指标（`tools/eval_realtime_pipeline.py`）。
- **M1（极速管线与流式重构）**：
  - 修复 `live/model_stream.py` 逐字节 `iter_content(chunk_size=1)` 读流瓶颈，改为 `raw.read1(4096)` 零缓冲直读并降低 `emit` 节流间隔（`0.15s`）。
  - 为 `SearchHTTP` 增加持久 `ModelSessions` HTTP Keep-Alive 连接池及 10 分钟 TTL 内存缓存。
  - 将 `WorkbenchRuntime._run()` 从 250ms 盲轮询升级为 `wake_event` 事件驱动立即唤醒，降低默认防抖至 `0.35s`，物理隔离实时与后台模型并发槽位，消除 `choose_search` 冗余往返。
  - 引入正文噪声剥离 `clean_source_text` 与纯 Python BM25 + 多样性证据压缩 `select_relevant_quotes`（56k → ~6.5k 字符），并在活跃实时会议开放单次流式首答草稿预览及并行推测性快速参考。
- **M2（百炼实时转录与声学增强）**：
  - Swift `AudioCore` 新增 `AudioSignalProcessor`（基于 `Accelerate`/`vDSP`），实现自适应噪声底噪估计、谱带通/能量 VAD 以及系统播音到麦克风的回声串音门控/抑制（不污染本地无损录音）。
  - 支持 DashScope 热词表（`vocabulary_id`）及 `business_memory` 术语自动同步编排。
  - 新增 `live/transcript_refiner.py`：会中异步 Pass-2 精修，结合前后句与授权术语表对同音专词、中英混杂与标点做带确定性护栏的精确修订。
- **M3（问题识别精度跃升）**：
  - `grounding_quote_id` 升级为短序号 `q1, q2...`（完全兼容旧版 `u-<16hex>` 与原话兜底）。
  - 新增滚动会议状态摘要 `rolling_state`、语义 Top-K 历史问题去重、轻量前置语义门控（triage）、`business_memory` 生产级术语与规则上下文注入（严格脱敏外发检索词），以及会中自答自动收敛（`answered_in_meeting`）。
- **M4（回答内容质量与多源融合）**：
  - 并行多路互补检索（精准中文 + 英文技术/官方词 + 标准号/官方域名优先）与信源权威度重排，不足时自动二跳补搜。
  - 统一融合本场转写、已授权 `business_memory` 与网页权威原文，输出可直接开口复述的结论、冲突条件及 `follow_up_questions` 追问建议。

## Verification Protocol

1. 全量 Python 单元测试：`.venv-live/bin/python -m unittest discover -s tests`
2. 原生 Swift 构建与烟雾测试：`native/scripts/smoke.sh`、`test-cloud-asr.sh`、`test-capture-finish.sh`、`test-realtime-asr.sh`
3. 基线对比评测：`.venv-live/bin/python tools/eval_realtime_pipeline.py`
4. 桌面应用打包、隐私校验与真实 GUI 验收：`tools/build_workbench_backend.sh`、`native/scripts/build-desktop.sh`、`cua-driver`
