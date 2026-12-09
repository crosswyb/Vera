---
title: "Qwen3 本地双遍精转下的乐观租约围栏、白名单型号归一与语义成句攒批模式"
category: concurrency-and-asr
date: 2026-12-09
applies_to:
  - live/workbench.py
  - live/workbench_runtime.py
  - live/transcript_refiner.py
  - live/transcript_relisten.py
  - native/Sources/AudioCore/LiveCaptureRecognition.swift
  - native/Sources/AudioCore/QwenASRClient.swift
---

# Qwen3 本地双遍精转下的乐观租约围栏、白名单型号归一与语义成句攒批模式

## Symptom / Trigger

1. **在途查证假死堵队（`V-22`）**：双遍实时转写开启后，部分问题长时间滞留 `running / synthesizing`，达到 2 条并发上限后后续队列全部停摆，但模型账本中请求均在数秒内正常返回。
2. **句首主语丢失、短问句延迟与协调器高频空跑（`V-23 / V-26`）**：Apple `SpeechTranscriber` 开启 `.fastResults` 后大量句子在无标点虚词处被切碎，Coordinator 单段（十余字）发车导致 `quote_options()` 仅包含无主语后半句；若一刀切按 28 字门槛攒批，又会把 `"H20 显存多大？"` 等短问句多压 2.2 秒。
3. **缩写拆字、自然语言误改与重复索引（`V-24 / V-25`）**：声学第二遍模型将首轮已识对的大写缩写拆成空格单字母或中文数字型号（`A I`、`H 二零`），但无上下文正则转换会把 `Q三四季度`、`B 二三线城市`、`给 A 二十多人`、`OK 一二三四` 误改成错字；每次自动精转覆盖还会重复写出哈希相同的 `index-*.md`。

## Root Cause

1. **内存快照与数据库自动升级脱节 + `fail()` 静默吞 `409`**：`claim()` 将紧邻 `pending_refinement (rev=1)` 背景段拍入内存 `work["question"]`；0.2–0.3 秒后第二遍精转将其升为 `rev=2`，若 `_refresh_transcript_dependents(automatic=True)` 未同步 `transcript_dependencies`（或在 `claim()` 中反向过滤掉相邻段），都会导致 `_valid_work()` / `finish()` 抛 `409`，而 `fail()` 捕获 `409` 直接 `return` 使工作线程退出却未释放自身持有的 `running` 租约。
2. **错误语义混用导致未知付费任务被重放**：若把“ASR 引文漂移重排一次（`context_invalid`）”与“工作线程异常退出孤儿回收 / `outcome_unknown` / `budget_exhausted`”共用无区分的租约释放函数，会违反“持久化失败或结果未知的付费操作绝不自动重放”的铁律；同时 `WorkbenchRuntime._research` 若未显式将 `LiveError(409)` 映射为 `context_invalid`，生产路径会落入 `research_unavailable` 使重排分支沦为死代码。
3. **开放自然语言上的黑名单正则陷阱 + Swift Actor 挂起重入**：自然语言里“字母 + 中文数字”组合无穷，靠量词负向后瞻黑名单无法穷举；此外 `QwenASRClient.transcribe` 若在 `withTaskCancellationHandler` 挂起点之前检查 `queue` 积压而在挂起点之后 `queue.append`，高并发下会发生重入漏淘汰。

## Solution / Pattern

1. **双端一致围栏、单一依赖机制与重排权限显式隔离**：
   - `claim()` 全量保留 `context + related` 进入 `transcript_dependencies`（不做冗余过滤），统一由 `_refresh_transcript_dependents(automatic=True)` 推进版本并由 `finish()` 对齐引文未变的 `meeting_evidence` 版本号。
   - `_release_stale_running_lease(..., allow_requeue=False, terminal_code=...)` 默认禁止重排：**唯有** `WorkbenchRuntime._research` 捕获 `LiveError(409)` 传入 `code == "context_invalid"` 时允许至多退回 `queued` 重跑 1 次；孤儿租约回收与 `outcome_unknown` 一律直接落 `outcome_unknown`，`budget_exhausted` 等明确失败码直接落 `failed`。
2. **屏幕快切、下游攒批与短问句快放**：
   - 采集侧仅对真实句末标点（`。！？；`）走 `0.38s` 快切，无标点依赖 `0.85s` 真实静音而非文字停滞时长。
   - 协调侧仅在 `dual_pass_live and capture_open and debounce > 0` 时启用语义成句攒批（`2.2s` 窗口 / `3.5s` 上限）与前序 `450` 字上下文保底，并对 `?` / `？` 结尾的短问句直接标 `sentence_ready = True` 零额外等待放行。
   - 撤回临时 `transcript.interim` 片段不唤醒 Coordinator；撤回已定稿 `transcript.final` 片段仅本地推进 `coordinator_cursor`（空批次不调模型、0 token）。
3. **白名单锚定型号归一、热词双上限与 Actor 同步临界区**：
   - 双端合并孤立全大写单字母空格序列，但“字母 + 中文数字”**仅当转换后词条大小写不敏感命中当前段 Apple 第一遍原文或会议有效 `hotwords` 白名单时**才转换，且 `mergedSegmentHotwords` 同时执行 40 条与 400 字节 UTF-8 上限。
   - `QwenASRClient.transcribe` 将积压检查、淘汰、`sequence` 递增与 `queue.append` 全部放入 `withCheckedThrowingContinuation` 同步闭包内原子完成。
   - `publish_index()` 按渲染内容哈希幂等跳过无变化写盘，保留实质变更生成新序号快照契约。

## Prevention / Guardrail

- **线上入口端到端测试铁律**：凡修状态机异常映射，单测必须走 `WorkbenchRuntime._research` / `_coordinate` 等真实运行时入口，并进一步通过 `wb.snapshot()` 校验持久化后的用户可见诊断字段（`error` / `error_details`），严禁只测底层 `wb.fail(..., code)` 或只验 `q["stage"]` 而漏验 `snapshot()` 回退覆盖。
- **会中引文上下文封闭围栏铁律**：`finish()` 校验 `meeting_evidence` 时必须要求 `sid in claimed_dep_revs`（即模型实际看到的 `source_refs` / `transcript_dependencies` / `discussion_context` / `related_context` 集合），并对 `revision == min_rev` 的片段显式校验 `type == "transcript.final" and not transcript_disputed`；上下文以外或已撤回/分歧片段必须直接以契约错误（`segment_not_in_context` / `invalid_segment_state` → `invalid_evidence_or_contract`）拦截，严禁穿透到 `_refs()` 误报 `source_revision_stale` 浪费重查调用。
- **本地异常与外部 HTTP 错误诊断隔离铁律**：`describe_failure()` 必须优先识别内部 `LiveError`，按结构化 `exc.details["code"]` 或 `service: "local"` 生成有界诊断（绝不回显原始 `str(exc)`，也绝不把本地 `404/403/400/409` 误标成外部模型/搜索服务的 `http_error`），且 `_research` 的 `409` 分支必须向 `wb.fail(..., details=details)` 持久化 `error_details`，防止 `snapshot()` 误覆写为 `legacy_incomplete`。
- **HTTP/存储状态码子语义拆分铁律**：同一 `409` 状态码下必须按结构化 `exc.details["code"]` 严格区分“外部环境版本漂移（`source_revision_stale` → 可受控重排 1 次，耗尽落 `failed/context_invalid` 并对齐前端 `stages` 字典）”与“模型输出契约/引文造假（`quote_not_in_transcript` / `invalid_segment_revision` / `segment_not_found` / `segment_not_in_context` / `invalid_segment_state` → 直接 `failed/invalid_evidence_or_contract`，0 重放、0 租约悬挂）”，且 `_research` 不得在调用 `fail()` 前吞掉 `404` 导致子资源缺失时租约悬挂。
- **跨端引擎选择与后处理对称铁律**：重转写（`replacing == true`）必须优先尊重用户显式配置且已就绪的本机文件引擎（`apple_local` / `qwen_local`），争议片段复听（`claim_relisten` / `finish_relisten`）必须在原生端与后端之间显式同步实际执行的 `provider`，确保 `normalize_qwen_transcript` 仅作用于真实的 `qwen_local` 输出；大权重多源下载在落盘前必须先校验响应头（`Content-Range` / `Content-Length`）总字节数与清单 `spec.bytes` 一致，防止未锁 commit 的镜像分支漂移空耗带宽。
- **热路径惰性求值铁律**：跑在实时采音或批量重转写写事务内的文本归一函数，必须先做纯内存正则候选预检，命中候选后才惰性拉取业务记忆热词与历史片段，确保常规片段 $O(1)$ 零扫库。
- **付费副作用非重放铁律**：任何释放 `running` 租约的辅助函数默认 `allow_requeue=False`，重排权限必须由调用方按明确无未知付费风险的错误码白名单显式开启。
- **自然语言转写改写铁律**：凡直接改写用户转写落库文本的后处理规则，涉及语义/数字转换必须有正向上下文白名单（Pass-1 对照或热词表）锚定，禁止用无上下文全局正则黑名单硬替。
