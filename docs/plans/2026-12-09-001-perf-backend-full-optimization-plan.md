---
title: "perf: Vera 后端全链路性能与并发优化（P0–P2）"
type: perf
status: active
date: 2026-12-09
---

# perf: Vera 后端全链路性能与并发优化（P0–P2）

## Overview

在 `0.2.2 · build 71` 启动恢复与空闲轮询治理基础上，针对会中高频写入、轮询边界、大载荷快照与列表投影、跨会议全文检索、双轨串音去重、流式 JSON 预览、业务记忆视图校验、外部检索连接池、飞书同步子进程及双轨混音软限幅 10 个已量化瓶颈，按 P0 → P1 → P2 分层完成全链路后端优化，保持现有 API、前端契约、隐私门禁与测试套件零回归。

## Problem Frame

随着本地历史会议规模从数十场增长至百场以上，单场重度会议包含上千条转写片段与近百个查证问题/文档，后端暴露出四类底层结构性开销：

1. **瞬态进度击穿持久化写锁**：`audio.level`（双轨每秒 2 次）与 `progress("model_delta")`（流式每 150ms 一次）直接开启 `BEGIN IMMEDIATE` + `PRAGMA synchronous=FULL` 重写整条 `wb_meeting` / `wb_question` 记录并递增全局 `write_version`，导致会中磁盘 `fsync` 密集且全局 `home` ETag 持续失效。
2. **冷热载荷同表同列耦合**：`records` 表以 `sort_keys=True` 序列化 JSON，`wb_question.result.sources[].text`（单题可达数十 KB 抓取原文）与 `wb_document.content` / `history` 排在状态字段之前，迫使 `home()`、`update_readiness()` 与 `snapshot()` 遍历大量 SQLite 溢出页并反序列化全量历史片段。
3. **后台巡检与跨会议检索线性扫描**：`claim_relisten`、`next_audio_archive`、`MeetingAskEvidence` 全局检索、`distinct_utterances` 会中重复全量比对、`model_stream` 逐块全前缀解析以及 `BusinessMemory.settings()` 写锁下的 N+1 片段校验随数据量呈 $O(N)$ 至 $O(N^2)$ 放大。
4. **外部 I/O 连接与子进程损耗**：`Researcher` 每次多词检索新建临时线程池击穿 `threading.local` 会话复用并驻留失效 `Session`；`FeishuSync` 单次归档触发多次 CLI 鉴权子进程与全表片段扫描；`workbench_audio_codec._soft_limit_slice` 在峰值超阈值时退化为 Python 逐采样循环。

## Requirements Trace

- R1. **零回归契约保证**：保持 `LiveStore.transaction()` 的 `PRAGMA synchronous=FULL` 持久化保证、前端 `snapshot` / `home` 渲染字段契约、`memory_learning_quality_trial` 实时隔离语义（`quality_only` 不注入实时 `match()`）及隐私门禁规则完全不变。
- R2. **高频瞬态内存化与连接复用（P0）**：`audio.level` 与 `model_delta` 改为内存态叠加并驱动会议级细粒度 ETag，不再触发 SQLite 写入或污染 `home` ETag；`LiveStore`、`ModelBudget`、`ArtifactWriter` 复用线程本地/受锁保护连接；`authenticate` 与 `state_etag` 基于 `write_version` 内存命中。
- R3. **只读事务降级与后台空轮询加速（P0）**：将纯读路径的 `store.transaction()` 降级为 `store.read_transaction()`；消除 `claim_relisten`、`next_audio_archive`、`detection_task_snapshot` 空任务时的写锁占用与全表扫描。
- R4. **算法复杂度收敛（P0）**：`distinct_utterances` 增加时间窗单调剪枝与预编译正则，并在 `coordinator_work` 仅在活动窗口去重；`model_stream` 锁定已闭合 `short_answer` 并在节流窗口内跳过重复 `from_json`；`workbench_audio_codec._soft_limit_slice` 使用 macOS `Accelerate` 向量化计算；`ModelSessions` 改为安全空闲池复用并优化 `SearchHTTP` 缓存锁与正文截断。
- R5. **SQLite 触发器元数据投影与冷载荷卸载（P1）**：通过 ACID 触发器维护 `wb_question_meta`、`wb_document_meta`、`wb_segment_meta`，加速 `home()`、`update_readiness()` 与 `snapshot()` 尾部片段读取；在 `finish()` 将抓取原文 `sources[].text` 卸载至冷记录 `wb_question_source_text`，并在 HTTP `/snapshot` 裁剪冷正文。
- R6. **跨会议 FTS5 预筛索引（P1）**：为 `wb_segment` 建立 `unicode61` 二元词项 FTS5 索引（触发器同步 + 启动幂等回填），在 `MeetingAskEvidence` 中预筛高相关会议/片段并严格保持 `_match()` 精排得分与未命中兜底一致。
- R7. **业务记忆只读视图缓存与飞书/混音链路收敛（P2）**：`BusinessMemory.settings()` 切换为只读事务并按版本纪元缓存条目校验与 `wb_segment_meta` 字数聚合；修复 `match()` 二元前缀字典序截断偏差；合并 `_publish_*` / `check_work` 批量读取；为 `FeishuCLI` 增加二进制路径与短期鉴权缓存；支持双轨归档在源 `.caf` 清理前直接无损混音。

## Scope Boundaries

- 不改动 HTTP 路由路径、请求参数结构与前端交互行为。
- 不修改或读写用户真实数据目录与生产数据库，所有验证均在临时目录与隔离副本中执行。
- 不改变 LLM 提示词策略、抓题阈值或查证质量评测口径。

## Context & Research

### Relevant Code and Patterns

- 存储与事务边界：`live/store.py`、`live/model_budget.py`、`live/artifact_writer.py`、`live_api.py`
- 工作台核心状态机：`live/workbench.py`、`live/workbench_api.py`、`live/detection_recovery.py`、`live/transcript_relisten.py`、`live/recording_archive.py`
- 算法与流式传输：`live/meeting_archive.py`、`live/model_stream.py`、`live/model_transport.py`、`live/source_reader.py`、`live/workbench_audio_codec.py`
- 跨会议检索与业务记忆：`live/meeting_ask.py`、`live/meeting_ask_evidence.py`、`live/business_memory.py`、`live/feishu_cli.py`、`live/feishu_sync.py`
- 既有性能回归基准：`tests/test_performance_optimizations.py`、`tests/test_workbench_research_progress.py`、`tests/test_memory_learning_quality_runtime.py`

## Key Technical Decisions

- **保留 `LiveStore` 写事务 `PRAGMA synchronous=FULL`**：持久化提交的数据安全级别不降级（符合 `tests/test_performance_optimizations.py` 既有契约）；通过线程本地连接复用与剥离 `audio.level` / `model_delta` 瞬态写库消除 98% 会中无效 `fsync`。
- **会议级瞬态序号驱动 `snapshot` ETag**：`Workbench` 维护内存态 `_ephemeral_levels`、`_ephemeral_model_deltas` 与 `_ephemeral_seq[mid]`。`state_etag("home")` 仅绑定 `store.write_version`，避免会中流式输出击穿首页 `304`；`state_etag("snapshot", mid)` 同时绑定 `store.write_version` 与 `_ephemeral_seq[mid]`，确保会中流式草稿与音量条即时刷新，且任务取消/修订/完成/失败时同步清理内存瞬态。
- **SQLite 触发器维护轻量元数据表**：`wb_question_meta`、`wb_document_meta`、`wb_segment_meta` 统一由 `records` 表上的 `AFTER INSERT / UPDATE / DELETE` 触发器在同一事务内维护，启动时对存量库幂等回填。任何直接写 `records` 的代码路径与会议删除操作均自动同步，杜绝双写漂移与残留隐私数据。
- **保留 Python `wb.snapshot()` 默认向后兼容，HTTP 层按需裁剪冷载荷**：内部调用 `wb.snapshot()` 默认保留 `documents[].content` 以兼容既有恢复单测；HTTP `GET /live/v2/meetings/<mid>/snapshot` 传入 `include_document_content=False` 裁剪文档正文与历史版本，而前端预览文档走既有 `/live/v2/artifacts/<did>` 接口。`wb_question.result.sources[].text` 在 `finish()` 落盘后卸载至 `wb_question_source_text` 冷记录。
- **严格保持 `memory_learning_quality_trial` 阶段隔离**：保留 `quality_only=True` 条目不进入 `wb_business_memory_terms` 与实时 `match()` 的隔离设计，仅修复 `match()` 对 6000 字窗口二元前缀按字典序截断导致高码位汉字丢失的问题，并在只读视图与问答召回路径做纪元级缓存加速。

## Implementation Units

- [x] **Unit 1: 存储连接池、鉴权/ETag 内存缓存与只读锁降级（P0）**

**Goal:** 消除每次事务与轮询重复建连开销，让 `authenticate` 与 `304 Not Modified` 在内存常数时间完成，并将全部纯读接口降级为 `read_transaction()`。

**Requirements:** R1, R2, R3

**Dependencies:** None

**Files:**
- Modify: `live/store.py`
- Modify: `live/model_budget.py`
- Modify: `live/artifact_writer.py`
- Modify: `live/workbench.py`
- Modify: `live/workbench_api.py`
- Modify: `live/meeting_archive.py`
- Modify: `live/meeting_ask.py`
- Modify: `live/memory_preferences.py`
- Modify: `live/meeting_storage.py`
- Modify: `live/feishu_sync.py`
- Test: `tests/test_performance_optimizations.py`

**Approach:**
- `LiveStore` 使用受锁保护的读写 SQLite 连接池复用连接（保持写连接 `PRAGMA synchronous=FULL`、读连接 `PRAGMA query_only=ON`，支持 `sqlite3.connect` 测试桩透传，提供 `close()` 并在 `compact_database` 前安全释放）；基于 `(write_version, token_hash)` 缓存已启用成员鉴权结果。
- `ModelBudget` 与 `ArtifactWriter` 启用 `WAL` + 线程安全持久连接并提供 `close()`。
- `Workbench.state_etag` 基于 `(write_version, mid)` 缓存会议存在性与项目归属校验，消除 `304` 轮询下的整条 `wb_meeting` 反序列化。
- 将 `workbench.py`、`workbench_api.py`（`memory_recipient`）、`meeting_archive.py`、`meeting_ask.py`、`memory_preferences.py`、`meeting_storage.py`、`feishu_sync.py` 中的纯读 `store.transaction()` 统一改为 `store.read_transaction()`。

**Test scenarios:**
- Happy path: 连续 `GET /live/v2/home` 与 `GET /live/v2/meetings/<mid>/snapshot` 返回 `304`，`PRAGMA synchronous` 仍为 `2 (FULL)`。
- Edge case: 成员停用或会议删除后 `write_version` 递增，鉴权缓存与 `state_etag` 立即失效并返回 `401` / `404`。
- Integration: 并发写事务进行中，只读接口通过 `read_transaction()` 无阻塞返回。

**Verification:**
- `tests/test_performance_optimizations.py` 及鉴权、归档、问答相关测试全部通过。

- [x] **Unit 2: 会中瞬态进度内存化与后台空轮询剪枝（P0）**

**Goal:** 将 `audio.level` 与 `progress("model_delta")` 转为零写库内存态叠加，并消除 `claim_relisten`、`next_audio_archive`、`detection_task_snapshot` 的空轮询扫描。

**Requirements:** R1, R2, R3

**Dependencies:** Unit 1

**Files:**
- Modify: `live/workbench.py`
- Modify: `live/transcript_relisten.py`
- Modify: `live/recording_archive.py`
- Modify: `live/detection_recovery.py`
- Test: `tests/test_workbench_research_progress.py`
- Test: `tests/test_performance_optimizations.py`

**Approach:**
- `Workbench` 增加受锁保护的内存瞬态表：
  - `audio.level` 先在只读校验（缓存会议状态/权限）后更新 `_ephemeral_levels[mid]` 并递增 `_ephemeral_seq[mid]`，不写 SQLite、不递增 `store.write_version`；在 `snapshot()` 与下次 `_save(db, m)` 时合并最新 `level` / `updated_at`。
  - `progress("model_delta")` 先在只读事务校验 `_valid_work` 围栏（任务取消、版本变化、会议结束照常抛 `LiveError(409)`），校验通过后写入 `_ephemeral_model_deltas[(qid, version, generation, lease_id)]` 并递增 `_ephemeral_seq[mid]`；`snapshot()` 读取问题时自动合并内存 `model_delta`，在 `stage` / 非 delta `progress` / `finish` / `fail` / `action` / `edit` / `recover` 时落盘或清理对应键。
- `claim_relisten` 先以 `read_transaction()` 走索引快速探测是否存在待复听争议片段，无候选时直接返回 `{}`，不占写锁。
- `next_audio_archive` 精确过滤存在待归档分轨（`"archive_state":"pending"` / `"converting"` / `"cleanup"`）的已结束会议，跳过全部 `"archive_state":"saved"` 的历史会议。
- `detection_task_snapshot` 在活跃任务为空时立即返回 `[]`，不加载全量片段与问题。

**Test scenarios:**
- Happy path: 100 次 `model_delta` 与 `audio.level` 后 `snapshot()` 准确反映最新 `draft`（截断至 1024 字，不含推理/密钥）与 `capture.level`，且 `store.write_version` 不变、`snapshot` ETag 更新、`home` ETag 保持 `304`。
- Error path: 取消、编辑问题或结束会议后，晚到的 `model_delta` 仍抛出 `LiveError` 且旧内存草稿不会泄漏到重试任务。
- Edge case: 空争议库调用 `claim_relisten` 零写锁返回 `{}`；有争议片段时正常加锁租约分配。

**Verification:**
- `tests/test_workbench_research_progress.py` 与新增瞬态不写库断言通过。

- [x] **Unit 3: 核心算法、流式解析、外部连接池与向量化软限幅优化（P0）**

**Goal:** 收敛双轨去重、SSE 流式预览、搜索连接池与音频混音软限幅的计算和网络握手开销。

**Requirements:** R1, R4

**Dependencies:** None

**Files:**
- Modify: `live/meeting_archive.py`
- Modify: `live/workbench.py`
- Modify: `live/model_stream.py`
- Modify: `live/model_transport.py`
- Modify: `live/source_reader.py`
- Modify: `live/workbench_audio_codec.py`
- Test: `tests/test_merged_meeting_audio.py`
- Test: `tests/test_performance_optimizations.py`

**Approach:**
- `distinct_utterances`：预编译清洗与限定词正则，对各 `(epoch, source)` 按 `start_ms` 维护单调上限并在反向扫描 `max_end < start` 时立即 `break`，保证与原重叠公式等价的同时将复杂度降至线性窗口；`coordinator_work` 仅对覆盖 `context + batch` 时间范围的邻近窗口执行 `distinct_utterances`。
- `model_stream.read_completion`：先判断是否满足节流或阶段切换条件再调用 `short_answer_preview`；一旦检测到 `"short_answer"` 字符串在 JSON 中已闭合（后续键值如 `"caveat"` / `"key_points"` 已出现），锁定 `draft` 不再对后续数千字节做全前缀 `from_json`。
- `ModelSessions` & `Researcher`：保持工作线程 `threading.local()` 独立会话契约，新增短命线程退出时的 `weakref` 自动回收机制防止 `Session` 泄漏，并在 `Researcher` 内复用有界检索线程池以维持跨请求 TLS Keep-Alive。
- `SearchHTTP` & `read_sources`：将 `json.loads` 移出 `_cache_lock`；在 `clean_source_text` 前对超大原始正文做安全上限预裁剪（保留足够清洗余量如 `64 KB` 后再清洗截取 `14,000` 字）。
- `workbench_audio_codec._soft_limit_slice`：在 `Accelerate.framework` 绑定 `vDSP_vclip`、`vvtanhf`、`vvcopysignf` 及基础向量加乘算子，峰值 `> 0.85` 时对整块 Float32 向量化软限幅（不可用时保底回退标量分支）。

**Test scenarios:**
- Happy path: 双轨 2000+ 片段的 `distinct_utterances` 输出与原参考实现逐条完全一致；向量化 `_soft_limit_slice` 在含峰值 `> 0.85` 正负波形上与标量公式最大误差 `< 3e-3` 且输出限幅在 `(-1.0, 1.0)`。
- Edge case: 流式 SSE 分块切在转义引号或 `short_answer` 闭合边界处时，草稿与最终解析完全正确；`ModelSessions` 在多线程并发借还与 `close()` 退役时无泄漏、无共享冲突。

**Verification:**
- 音频混音、搜索读取、流式进度与协调器去重测试全部通过。

- [x] **Unit 4: SQLite 触发器元数据表与快照/列表冷热载荷解耦（P1）**

**Goal:** 通过 SQLite 触发器维护轻量元数据表并卸载抓取原文冷数据，使 `home()`、`update_readiness()` 与 `snapshot()` 摆脱大 JSON 溢出页扫描。

**Requirements:** R1, R5

**Dependencies:** Unit 1, Unit 2

**Files:**
- Modify: `live/store.py`
- Modify: `live/workbench.py`
- Modify: `live/workbench_api.py`
- Modify: `live/meeting_storage.py`
- Modify: `live/transcript_relisten.py`
- Test: `tests/test_performance_optimizations.py`

**Approach:**
- 在 `LiveStore` 初始化中建立 `wb_question_meta`、`wb_document_meta`、`wb_segment_meta` 三张派生元数据表及对应索引（含 `idx_wb_seg_meta_seq` 与 `idx_wb_seg_meta_disputed`），配置 `records` 上的 `AFTER INSERT / UPDATE / DELETE` 触发器并在启动时幂等回填存量行。
- `Workbench.home()` 与 `update_readiness()` 改查 `wb_question_meta` 与 `wb_document_meta`。
- `Workbench.snapshot(principal, mid, *, include_document_content=True)` 利用 `wb_segment_meta` 直接计算 `segment_count`、`has_earlier`、`processed`、`pending_characters` 并只反序列化最后 `TRANSCRIPT_PAGE_SIZE` 条可见片段；HTTP `/live/v2/meetings/<mid>/snapshot` 传入 `include_document_content=False` 省略 `documents[].content` / `history` 与任何遗留 `result.sources[].text`。
- `Workbench.finish()` 在完成 `with_original_evidence` 与 `render_document` 后，将 `result.sources[].text` 存入 `wb_question_source_text` 冷记录并从 `wb_question.result.sources[]` 移除大段 `text`（会议删除时一并清理 `wb_question_source_text`）。

**Test scenarios:**
- Happy path: `home()`、`update_readiness()`、`snapshot()` 返回结构与既有契约一致；HTTP `/snapshot` 不携带文档大段 `content`，而 `/live/v2/artifacts/<did>` 与 `wb.snapshot()` Python 默认调用仍完整返回 `content`。
- Edge case: 直接对 `records` 执行更新或删除会议后，触发器自动同步删除元数据表与冷记录，零孤儿残留。

**Verification:**
- 前端契约测试、存储删除测试与性能查询计划测试全部通过。

- [x] **Unit 5: 跨会议问答 FTS5 二元词项索引加速（P1）**

**Goal:** 为 `MeetingAskEvidence` 提供毫秒级跨会议候选预筛，同时 100% 保持 `_match()` 评分、日期过滤、命名会议与权限边界不变。

**Requirements:** R1, R6

**Dependencies:** Unit 4

**Files:**
- Modify: `live/store.py`
- Modify: `live/workbench.py`
- Modify: `live/meeting_ask_evidence.py`
- Test: `tests/test_workbench_ask_session.py`
- Test: `tests/test_performance_optimizations.py`

**Approach:**
- 在 `LiveStore` 建立 `wb_segment_fts`（`FTS5(mid UNINDEXED, seg_id UNINDEXED, tokens, tokenize='unicode61')`）及状态跟踪表/触发器清理机制：片段写入/更正/重转写时同步更新 `relevance_terms(text)` 词项（含中文二元词与英文数字词），`records` 删除 `wb_segment` 时触发器同步清理 `wb_segment_fts`，启动时对未索引的 `transcript.final` 片段幂等回填。
- 在 `MeetingAskEvidence.candidates()` 与 `global_candidates()` 中：当查询具有主题词（`topical` 且非 `overview` / 纯日期全扫）时，先通过 `wb_segment_fts` `MATCH`（词项 `OR` 召回）一次性定位包含任意查询词项的会议与高相关片段集合，再对命中片段和会议标题/记忆锚点片段运行原 `_match()` 计算精确 `best` 与 `mem_boost`；若 FTS 词项为空或归档过滤回退则无缝走既有扫描，确保召回率与排序分值零偏差。

**Test scenarios:**
- Happy path: 跨多场会议全局提问与本场追问往期会议时，FTS5 预筛路径与全扫路径返回完全一致的候选会议排序与引用片段。
- Edge case: 片段手工更正、撤回或整场会议删除后，FTS5 索引即时更新且不泄露已撤回/已删除文本。

**Verification:**
- `tests/test_workbench_ask_session.py`、`tests/test_workbench_ask_ui.py` 与百场规模基准测试全部通过。

- [x] **Unit 6: 业务记忆只读视图缓存、前缀截断修复与飞书/混音链路优化（P2）**

**Goal:** 消除 `BusinessMemory.settings()` 169ms 写锁阻塞与批量学习 N+1 查询，修复 `match()` 高码位汉字二元前缀截断，收敛飞书 CLI 子进程与双轨归档二次有损转码。

**Requirements:** R1, R7

**Dependencies:** Unit 1, Unit 4

**Files:**
- Modify: `live/business_memory.py`
- Modify: `live/feishu_cli.py`
- Modify: `live/feishu_sync.py`
- Modify: `live/recording_archive.py`
- Test: `tests/test_business_memory_lifecycle.py`
- Test: `tests/test_memory_learning_quality_runtime.py`
- Test: `tests/test_feishu_cli.py`
- Test: `tests/test_merged_meeting_audio.py`

**Approach:**
- `BusinessMemory`：
  - `settings()` 改为在开启 `self.store.read_transaction()` 前预捕获 `expected_version = self.store.write_version`；在 `_view()` 内批量预取关联片段、按 `mid` 复用 `_meeting`、`_source`、`_snapshot`，并利用 `wb_segment_meta` 一次 `GROUP BY meeting_id` 聚合所有会议的 `(seg_total, transcript_chars)`；基于预捕获版本号安全缓存只读视图并在遗忘/剥离来源时主动清空。
  - `match()` 保持 `quality_only` 隔离不变，将 `sorted(_pairs(_canonical(text)))[:800]` 改为从最新上下文逆序去重提取最近 800 个二元前缀，消除 Unicode 码位排序导致的常用高码位汉字前缀丢失。
  - `ask_meeting_overview_anchors()` 先过滤包含目标 `meeting_id` 的 `entry["groups"]` 再执行 `_valid_groups`；`check_work` 与 `_publish_*` 预取本场片段与项目条目，消除逐条重复 `SELECT`。
- `FeishuCLI` & `FeishuSync`：
  - `_native_binary()` 缓存候选路径与安装前缀并在调用时重新 `resolve()` 及复核五元组 `stat()`（保持软链重指与权限/属主篡改防御），`_version()` 绑定二进制指纹免重复调起；`FeishuSync` 对紧随文档创建后的群通知阶段提供带 `_auth_epoch` 校验的 15s 鉴权复用并将发送前预检降级为 `read_transaction()`，使单次“建文档 + 发群消息”子进程数从 6 次降至 2 次；`FeishuSync._shareable()` 通过 `wb_segment_meta` 索引连接替代全表 `json_extract` 扫描。
- `RecordingArchive`：
  - 在双轨已落盘且存在无损源 `.caf` 时，允许 `merge_meeting_audio` 优先读取仍完好的无损源 `.caf`（若已归档清理则无缝回退 `.m4a`），避免不保留原 `.caf` 配置下必须先编码 `.m4a` 再解码回 PCM 混音的二次有损编码。

**Test scenarios:**
- Happy path: `test_learning_trial_leaves_active_detection_and_verification_requests_identical` 继续严格通过；`BusinessMemory.settings()` 在只读事务下返回完整视图与准确 `transcript_chars`；高码位中文实体在长上下文 `match()` 中稳定召回。
- Edge case: 飞书二进制文件权限变化或账号重新登录时立即刷新缓存；双轨存在 `.caf` 或仅存 `.m4a` 时均能正确合成 `01-完整会议音频.m4a`。

**Verification:**
- 业务记忆全套测试、飞书同步测试与双轨混音测试全部通过。

## System-Wide Impact

- **Interaction graph:** 触及 HTTP 轮询入口（`live_api.py` / `workbench_api.py`）、存储层（`store.py`）、后台调度与流式工作线程（`workbench.py` / `model_stream.py` / `source_reader.py`）、跨会议问答（`meeting_ask_evidence.py`）与业务记忆（`business_memory.py`）。
- **State lifecycle risks:** 内存态 `_ephemeral_levels` / `_ephemeral_model_deltas` 与缓存均严格受锁保护，并在状态流转、会议删除、`recover()` 时显式清理；SQLite 派生表全部由触发器在同一事务内维护，`compact_database` 与会议删除无残留。
- **Unchanged invariants:**
  - `LiveStore.transaction()` 保持 `WAL` + `PRAGMA synchronous=FULL` 及 `0600` 文件权限。
  - `quality_only=True` 学习条目绝不改变实时问题识别与实时查证模型请求负载。
  - 所有公开与归档路径遵守 `tools/release_privacy.py` 隐私门禁。

## Risks & Dependencies

| Risk | Mitigation |
|------|------------|
| 内存态 `model_delta` 在任务取消/重试交界处残留旧草稿 | 键绑定 `(qid, version, generation, lease_id)` 四元组，且每次写入前先执行只读 `_valid_work` 围栏校验；状态变更时主动清理 |
| FTS5 预筛词项切分与 `_match()` 字面匹配存在边界差异 | FTS5 仅做宽召回 `OR` 候选集收敛，精排仍 100% 调用原 `_match()`；无中文/ASCII 二元词项或特殊查询自动回退原扫描 |
| 存量数据库升级时派生表为空 | 启动事务内通过幂等 `INSERT OR IGNORE` / 差量回填一次性补齐存量记录 |
