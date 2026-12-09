---
title: "fix: Qwen3 本地双遍精转状态围栏、断句攒批、动态热词归一与索引去重"
type: fix
status: active
date: 2026-12-09
---

# fix: Qwen3 本地双遍精转状态围栏、断句攒批、动态热词归一与索引去重

## Overview

围绕 `feat/qwen3-local-asr` 分支本地双遍语音识别（Apple `SpeechTranscriber` 第一遍上屏 + Qwen3-ASR 1.7B 第二遍声学精修）在长时实战会议中暴露的四类系统性问题（`V-22` 在途查证 `409` 僵尸租约、`V-23/V-26` 无标点半句硬切与单段空跑、`V-24` 大写缩写拆字与型号中文数字、`V-25` 索引文件重复落盘），在不增加上屏延迟、不破坏既有单测与历史记忆隔离红线的前提下完成闭环修复与验证。

## Locked Decisions & Non-Goals

1. **严守记忆隔离红线（Non-Goal）**：不放开 `quality_only=True` 的评测态历史学习条目进入实时 ASR 热词或实时查证上下文。
2. **屏幕快切与下游攒批解耦**：Apple 第一遍保留句末标点快切以维持低延迟上屏，移除文字停滞假静音硬切；Coordinator 攒够语义成句再发车，且攒批门控仅在实时采音开启且 `debounce_seconds > 0` 时生效，保证全量 `debounce_seconds=0` 单测零回归。
3. **保留索引历史快照契约**：遵守既有 `index-{seq:08d}.md` 实质变更留档契约，仅在渲染内容哈希未变化且目标文件在盘时幂等跳过写盘。

## Implementation Units

### U1 (`V-22`): 双遍精转依赖同步、租约释放兜底与孤儿回收（P0）

- **Target Files**: `live/workbench.py`, `live/workbench_runtime.py`
- **Key Invariants & Edge Cases**:
  - `_refresh_transcript_dependents(..., automatic=True)` 在自动精转升级片段 `revision` 时，同步推进在途及已有问题的 `transcript_dependencies` 版本号（与 `source_refs`、`anchor_ref` 对齐）；手动更正或片段撤回（`automatic=False`）仍严格递增 `generation` 并使在途结果失效。
  - `_valid_work()`、`progress("model_dispatch_check")`、`validate_memory_research_request()` 与 `finish()` 统一校验数据库中最新持久化的 `q["source_refs"] + q.get("transcript_dependencies", [])`，解决线程内存快照 `work["question"]` 停留在旧 `revision=1` 导致的误杀 `409`；`finish()` 校验 `meeting_evidence` 时允许自动精转后引文仍精确命中的片段对齐当前 `revision`。
  - `fail()` 遇到 `_valid_work` 抛 `409` 时，检查数据库中该题是否仍处于 `state == "running"` 且 `lease_id / version / generation` 仍归属当前工作线程：若仍归属当前租约，绝不静默吞掉导致永久 `running` 僵尸记录；若 `source_refs` 仍为有效 `transcript.final`，自动清理租约退回 `queued` 重试至多 1 次（`asr_drift_retries < 1`），超限转为 `outcome_unknown`；若依据片段已撤回或存在分歧则转为 `needs_review`。
  - `WorkbenchRuntime._tick()` 跟踪由本实例提交的研究租约集合 `_claimed_research_leases`，自动回收工作线程已退出但数据库仍滞留 `running` 的孤儿租约。
- **Test Scenarios**:
  - 在途研究 `claim()` 拍入紧邻 `pending_refinement (rev=1)` 背景段后，Qwen 第二遍在 `finish()` 前将其升级为 `rev=2`，研究正常完成落盘，不触发 `409`、不残留 `running`。
  - 在途研究引用的原话文本被自动精转改写导致 `meeting_evidence` 引文不匹配抛 `409` 时，`fail()` 将任务安全退回 `queued` 重跑一次并收敛（超限落 `outcome_unknown`），队列绝不因 `len(running) >= 2` 堵死。
  - 依据片段在途被撤回（`transcript.retracted`）或人工取消时，围栏照常拦截且不残留 `running`。

### U2 (`V-23 & V-26`): 消除无标点半句硬切与 Coordinator 语义成句攒批（P0）

- **Target Files**: `native/Sources/AudioCore/LiveCaptureRecognition.swift`, `live/workbench.py`
- **Key Invariants & Edge Cases**:
  - **采集侧（Swift）**：抽出可单测纯函数 `shouldFinalizeQwenDualPass(...)`。句末标点仅保留 `。！？；.!?;`（`0.38s` 快切）；移除 `，、,` 快切与 `!voiced && textUnchangedSeconds >= 0.48s` 文字停滞强切；无句末标点真实静音阈值调至 `0.85s`；`elapsed >= 7.0s` 呼吸切分仅在真实静音（`>= 0.32s`）或逗号伴随静音（`>= 0.18s`）时触发；保留 `11.0s` 最大未定稿兜底。
  - **协调侧（Python）**：
    1. `audio()` 收到临时片段（`transcript.interim`）的撤回（`transcript.retracted`）时不将 `coordinator_state` 置为 `pending`；仅对已定稿片段（`transcript.final`）的撤回保留游标推进唤醒（空批次不调模型、0 token），兼容既有游标契约。
    2. 实时采音且双遍模式防抖开启（`dual_pass_live and capture_open and debounce > 0`）时启用语义成句攒批：就绪未读文本不足 `55` 字且末尾无句末标点（或虽有句末标点但非问号且不足 `28` 字）且未满实时批次段数上限时，自最新片段到达最多等待 `coalesce_seconds`（默认 `2.2s`），自首条未读片段到达最多等待 `max_coalesce_seconds`（默认 `3.5s`）必发车；以 `?` / `？` 结尾的短问句、停录或 `debounce_seconds == 0` 时立即放行。
    3. 保持单遍 `COORDINATOR_BATCH_SEGMENTS = 4` 与 `COORDINATOR_CONTEXT_SEGMENTS = 6` 兼容既有契约，双遍实时模式启用 `COORDINATOR_REALTIME_BATCH_SEGMENTS = 10` 及前序 `450` 字上下文保底（上限 `18` 段 / `3000` 字）。
- **Test Scenarios**:
  - Swift `CoreSmoke` 验证：句末标点 `0.38s` 定稿、无标点文字停滞 `0.55s` 但无真实长静音不定稿、无标点真实静音 `0.85s` 定稿、`>= 7.0s` 逗号微顿定稿、`11.0s` 上限定稿。
  - Python 单测验证：临时片段 `transcript.retracted` 不唤醒 Coordinator，已定稿撤回仅本地推进游标；`debounce_seconds=0.65` 下上半句主语与下半句 15 字无主残句在 `2.2s` 窗口内合并同批进入 `is_new=True` 及 `quote_options()`，短问句直接放行，超 `2.2s` 静音或超 `3.5s` 总时长自动发车；既有 `debounce_seconds=0` 单测全部保持通过。

### U3 (`V-24`): Apple 第一遍缩写动态锚定与双端确定性归一（P1）

- **Target Files**: `native/Sources/AudioCore/LiveCaptureRecognition.swift`, `native/Sources/AudioCore/QwenASRClient.swift`, `live/transcript_refiner.py`, `live/workbench.py`, `live/transcript_relisten.py`
- **Key Invariants & Edge Cases**:
  - 在 `COMMON_TECH_HOTWORDS` 补充通用算力型号（`H20`、`L20`、`H200`、`A100`），不写入单场特定业务专名；严格保持 `collect_speech_hotwords` 默认 `limit=40, max_bytes=400` 及 `quality_only` 排除契约不变。
  - `LiveCaptureRecognition` 单段送 Qwen 第二遍精转时，通过 `mergedSegmentHotwords(base:applePass1Text:limit:maxUTF8Bytes:)` 提取当前段 Apple 第一遍已识别出的英文大写缩写与字母数字型号词条（仅提取 `<= 16` 字符独立词条，严禁拼入整句自然语言），动态前置并入当次请求 `hotwords`（上限 40 条且 UTF-8 `<= 400` 字节）。
  - 在 Swift `QwenASRClient` 与 Python `transcript_refiner` / `workbench` / `transcript_relisten` 实现口径一致的确定性归一：
    - 合并连续 2 个及以上孤立全大写单字母空格序列（如 `A I` → `AI`、`C N P` → `CNP`），不触碰正常大小写混合英文单词（如 `A Mac`）。
    - “1–3 位大写字母型号前缀 + 中文数字”仅当转换后词条命中 Apple 第一遍原文或当前会议有效 `hotwords` 白名单（大小写不敏感）时才归一为阿拉伯数字（如 `H 二零` / `H 二十` → `H20`、`L 二零` → `L20`），彻底防止误改 `Q三四季度`、`B 二三线城市`、`给 A 二十多人`、`第 C 一二节`、`OK 一二三四` 等自然语言表达。
- **Test Scenarios**:
  - Swift `CoreSmoke` 与 Python 单测同步覆盖：白名单内型号精确归一，无白名单及自然中文数字短语 100% 保持原样；动态热词提取同时遵守 40 条与 400 字节上限且无整句污染。

### U4 (`V-25`): 会议目录索引按内容哈希幂等去重（P2）

- **Target Files**: `live/workbench.py`
- **Key Invariants & Edge Cases**:
  - `publish_index()` 计算待写 Markdown 的 `digest(content)`，当 `index_state == "saved"`、`index_hash == digest(content)` 且当前 `index_path` 文件在磁盘存在时，直接跳过写盘与 `_save`。
  - `audio()` 在自动双遍精转覆盖（`is_pass2_upgrade`）且未导致任何在途/已完成问题被标记为 `superseded` / `needs_review` 时，不触发 `refresh_index`。
  - 当问题新建、编辑、完成、文档 `basis_stale` 变化或录音文件状态变化导致索引正文实质改变时，照常生成新 `index-{seq:08d}.md` 并保留旧快照。
- **Test Scenarios**:
  - 显式重复调用 `publish_index()` 且内容未变化时不新增 `index-*.md` 文件；新增或编辑问题导致实质变更时照常生成新序号索引并保留旧文件（`test_live_workbench.py` 既有契约 100% 通过）。

### U5 (Round-2 Review Remediation): 租约重排边界收紧、相邻依赖对齐与 `_research` 线上 409 贯通（P0）

- **Target Files**: `live/workbench.py`, `live/workbench_runtime.py`
- **Key Invariants & Edge Cases**:
  - 移除 `claim()` 中对相邻 `pending_refinement` 片段的 `transcript_dependencies` 过滤，恢复全量记录 `context + related`，确保外部/混合查证引用相邻待精修片段时，自动精转能同步推进其依赖版本并由 `finish()` 对齐 `meeting_evidence` 版本号。
  - `_release_stale_running_lease` 默认 `allow_requeue=False`：仅当明确为 `code == "context_invalid"` 时允许至多 1 次退回 `queued` 重跑；`reap_orphan_research_leases`（工作线程异常退出、结果未知）与 `fail(..., "outcome_unknown")` 撞上 409 时严禁重放付费任务，直接清理租约并落 `outcome_unknown`；`budget_exhausted` / `research_unavailable` 等明确失败码撞上 409 时直接清理租约并落 `failed`。
  - `WorkbenchRuntime._research` 显式捕获 `LiveError`：`404` 静默退出，`409` 调用 `wb.fail(actor, work, "context_invalid")`（不经 `describe_failure` 误标为外部 HTTP 409，也不持久化异常原文）。
- **Test Scenarios**:
  - 外部查证题引用紧邻 `pending_refinement` 片段，Pass-2 精修不改所引字面后 `finish()` 一次成功落盘。
  - 走真实 `WorkbenchRuntime._research` 执行路径：Pass-2 改写引文字面触发 `finish()` 409 后自动退回 `queued` 重跑 1 次并成功收敛。
  - 首次运行的孤儿租约被 `reap_orphan_research_leases` 回收，或 `fail(..., "outcome_unknown")` 遇 409 时，直接进 `outcome_unknown`，绝不退回 `queued`。

### U6 (Round-2 Review Remediation): 白名单锚定型号数字归一与热词字节上限对齐（P1）

- **Target Files**: `live/transcript_refiner.py`, `live/workbench.py`, `live/transcript_relisten.py`, `native/Sources/AudioCore/QwenASRClient.swift`, `native/Sources/AudioCore/LiveCaptureRecognition.swift`
- **Key Invariants & Edge Cases**:
  - 从全局默认 `COMMON_TECH_HOTWORDS` 中移除单场业务专名，仅保留通用技术/算力型号词条。
  - Swift `QwenASRClient.mergedSegmentHotwords` 补齐与 Python `collect_speech_hotwords` 一致的 `400` 字节 UTF-8 上限（按 `"、"` 分隔符计字节）。
  - Python `normalize_qwen_transcript` 与 Swift `QwenASRClient.normalizeTranscript` 统一收紧：孤立大写单字母空格折叠保持不变，但“字母前缀 + 中文数字”仅在转换结果（大小写不敏感）命中当前段 Apple 第一遍原文（`reference_texts` / `referenceText`）或当前有效 `hotwords` 白名单时才执行替换；无白名单命中时原样保留自然语言表达。
- **Test Scenarios**:
  - `Q三四季度`、`B 二三线城市`、`给 A 二十多人`、`第 C 一二节`、`OK 一二三四` 在双端均 100% 保持原样不被改写；当 `H20`、`L20`、`NVL72` 出现在 Pass-1 原文或热词表时，`H 二零`、`L 二十`、`N V L 七二` 精确归一。

### U7 (Round-2 Review Remediation): 短问句零额外攒批放行与原生队列原子性加固（P1）

- **Target Files**: `live/workbench.py`, `native/Sources/AudioCore/QwenASRClient.swift`, `native/scripts/CoreSmoke.swift`
- **Key Invariants & Edge Cases**:
  - `coordinator_work()` 在 `dual_pass_live` 语义攒批门控中，凡去尾包裹符后以 `?` 或 `？` 结尾的片段直接视为 `sentence_ready = True`，不受 `28` 字句长门槛限制，避免短问句多等 `2.2s`。
  - 说明撤回契约边界：撤回临时 `transcript.interim` 片段不唤醒 Coordinator；撤回已定稿 `transcript.final` 片段唤醒本地游标推进（空批次不调大模型、0 token），兼容既有游标推进单测契约。
  - `QwenASRClient.transcribe` 将 `.liveRefinement` 积压淘汰检查与 `sequence` 分配移入 `withCheckedThrowingContinuation` 同步闭包内，消除 `withTaskCancellationHandler` 挂起点导致的并发重入漏淘汰竞态；`CoreSmoke.swift` 通过首个任务就绪信号文件、`0.5s` 首任务窗口与顺序入队消除并行高负载下的冒烟测试抖动。
- **Test Scenarios**:
  - 10 字短问句（如 `"H20 显存多大？"`）过 `0.65s` 防抖后无需等待 `2.2s` 立即由 `coordinator_work()` 放行。
  - 全量门禁 `verify_meeting_workbench.py --native` 连续多轮满载运行 `native_framework_free_smoke` 100% 稳定通过。

## Automatic Confidence Check

### U8 (Round-3 Review Remediation): 精准区分 409 子码、惰性热词求值与前端文案对齐（P1）

- **Target Files**: `live/workbench.py`, `live/workbench_runtime.py`, `live/transcript_refiner.py`, `live/transcript_relisten.py`, `static/workbench.js`, `native/Sources/AudioCore/QwenASRClient.swift`, `native/scripts/CoreSmoke.swift`
- **Key Invariants & Edge Cases**:
  - `WorkbenchRuntime._research` 仅当 `LiveError(409)` 携带 `exc.details.get("code") == "source_revision_stale"` 时才映射为 `"context_invalid"` 允许重排 1 次；模型编造引文或伪造未来版本号（`quote_not_in_transcript` / `invalid_segment_revision`）直接映射为 `"invalid_evidence_or_contract"`，单次调用即落 `failed`，严禁多付一次模型费用；当真实精修漂移用尽 1 次重试后落 `state="failed", stage="context_invalid"`（并在 `static/workbench.js` 补齐中文阶段文案），不误标为 `outcome_unknown`。
  - `normalize_qwen_transcript` 先用 `_MODEL_CN_DIGITS_RE` / `_MODEL_CN_CARDINAL_RE` 做 $O(\text{len})$ 正则预检，未命中中文数字型号候选时零数据库/业务记忆查询立即返回；支持零参 callable 惰性获取 `hotwords` 与 `reference_texts`，并保留 `"方案 A B"` 等连续选项双字母空格。
  - `finish_relisten` 仅在 `audio_retranscription.provider == "qwen_local"` 时调用归一；`CoreSmoke.swift` 通过 `QwenASRClient.queuedJobCount` 队列计数屏障替代固定毫秒等待。

### U9–U11 (Round-4 Audit Remediation): 会中引文上下文围栏、本地诊断隔离与原生引擎/镜像头一致性（P1/P2）

- **Target Files**: `live/workbench.py`, `live/output_validation.py`, `live/failure_diagnostics.py`, `live/workbench_runtime.py`, `live/transcript_relisten.py`, `live/workbench_api.py`, `static/workbench.js`, `native/Sources/DesktopHost/DesktopHost.swift`, `native/Sources/AudioCore/QwenModelManager.swift`, `native/Sources/AudioCore/FileTranscription.swift`
- **Key Invariants & Edge Cases**:
  - `finish()` 严格限定 `meeting_evidence` 所引 `segment_id` 必须位于本题输入上下文 `claimed_dep_revs`（否则抛 `segment_not_in_context` → `invalid_evidence_or_contract`），且对未漂移的 `revision == min_rev` 片段校验定稿与非分歧状态（`invalid_segment_state`），杜绝跨上下文旧片段或撤回片段穿透进 `_refs()` 误报 `source_revision_stale` 多跑一次付费模型调用。
  - `describe_failure()` 优先拦截内部 `LiveError`，按结构化 `exc.details["code"]` 或 `service: "local"` 生成有界诊断（不回显原始异常文本，也不将本地 `404/403/400/409` 误标为外部上游 `http_error`）；`_research` 的 `409` 分支向 `wb.fail(..., details=details)` 持久化 `error_details`，防止 `snapshot()` 误覆写为 `legacy_incomplete`。
  - 原生与前端重转写优先尊重用户显式配置且已就绪的本机文件引擎；复听（`claim_relisten` / `finish_relisten`）显式同步实际执行 `provider`；`QwenModelManager` 在流式写盘前校验响应头 `Content-Range` / `Content-Length` 与 `spec.bytes` 一致；`FileTranscription.cancel()` 传播取消至在途 `QwenASRClient` 子任务。

- **Assumptions Verified**: 已逐行核对 `workbench.py`、`output_validation.py`、`failure_diagnostics.py`、`workbench_runtime.py`、`static/workbench.js`、`transcript_refiner.py`、`transcript_relisten.py`、`DesktopHost.swift`、`QwenModelManager.swift`、`FileTranscription.swift` 及既有单测契约。
- **Privacy & Packaging Gate**: 计划、代码与单测全部采用合成示例，通过全量 `verify_meeting_workbench.py --native`、`release_privacy.py` 源码及 `.app` 包级隐私扫描后重编本地测试包 `native/build/真实交互.app`（不覆盖系统 `/Applications` 目录，不触发正式发布）。
