---
title: Vera 会后记忆议题级重构与问答价值先行验证方案
type: refactor
status: active
date: 2026-12-02
origin: docs/plans/2026-11-29-001-fix-vera-memory-evidence-and-recall-plan.md
---

# Vera 会后记忆议题级重构与问答价值先行验证方案

## Overview

本方案用于突破 Vera 会后记忆在真实会议上的质量瓶颈。现有试行管线（`QUALITY_REVISION=10`, `REVIEW_PIPELINE=8`）虽然工程底座、权限边界与隔离评测框架已就绪，但在最近五场真实会议回放中，完整命中率长期停留在 1/15～3/15，单场模型请求却膨胀到近百次（5 场 470～481 次、约 10 MB 输入）。

本方案不再沿着“局部修补正则 + 放宽单项特例”的路径继续微调，而是实施四项结构性重构：
1. **价值先行验证**：先用人工冻结的高质量目标作为理想记忆（Oracle）跑通「档案直查 vs 记忆辅助」真实问答配对，验证记忆层的净收益边界。
2. **议题级收敛（Topic-Centric）**：停用强制三类补扫，将“50 条孤立单句候选逐条复核”改为“每场 3～8 个核心议题跨段聚合 + 少次强推理综合”。
3. **护栏与语义解耦**：保留零误杀的确定性程序硬护栏，拆除高误杀的字面启发式正则，将跨段语义核验交回独立强模型复核。
4. **评测口径与代码卫生收口**：修正评测中将“非冻结但真实有用的条目”强制判为噪音的精确率偏差，并隔离清理 `live/business_memory.py` 中膨胀的新旧耦合路径。

## Problem Frame

基于 [上一轮修正与验证计划](2026-11-29-001-fix-vera-memory-evidence-and-recall-plan.md) 及 2026-11-28 至 2026-12-01 的六轮真实回放证据，核心问题已从“工程可用性”收敛为四个结构性矛盾：

| 现象 | 实测证据（最近五场全量回放） | 代码级根因 |
| --- | --- | --- |
| 保废话、杀干货 | 产出 38～48 条记忆，但冻结核心目标仅完整命中 1/15～3/15 | `live/business_memory.py` 的 40% 字符 bigram 字面重合硬门槛、决定/核验方法的 `nearby <= 3` 段硬距离墙、机械 `bool(_NEGATED)` 与过宽 `_TEMPORAL_SCOPE` 拦截，精准误杀需要跨段抽象的决定与核验方法 |
| 请求爆炸与噪音放大 | 5 场（783～1,071 段）耗费 470～481 次请求，单场近百次 | `live/workbench_runtime.py` 的 `can_rescan` 强制在每个批次凑齐 `term/rule/verification` 三类，制造大量低价值候选并触发逐条串行复核 |
| 复杂决定碎片化 | 同一决定的范围、接入方式、撤回条件被拆成多条，无一条独立完整 | 逐候选复核窗口仅覆盖单点周围 `±3` 段及少量正则命中的末尾句，同一议题分散在全会的讨论彼此不可见 |
| 推理能力与任务错配 | 480 次请求全部运行在关闭思考的轻量模型上 | 复杂跨段语义综合被硬塞进单次无思考调用，同时还要暗合十余条下游字面正则 |
| 产品收益假设未验证 | 真实「档案直查 vs 记忆辅助」配对至今 0 次运行 | 流程强依赖自动抽取先达到 70% 门槛才启动问答收益测试，缺少前置止损与方向校准 |
| 评测精确率口径失真 | 长会哪怕命中全部冻结目标，顺带产出有用知识也会跌破 90% 门槛 | `tools/evaluate_memory_learning_quality.py` 要求 `outcome == "correct"` 必须绑定冻结 `expectation` ID，导致高质量非冻结条目被迫归入 `irrelevant` 拖累分母 |

## Requirements Trace

继承并推进 [原计划](2026-11-29-001-fix-vera-memory-evidence-and-recall-plan.md) 的 R1–R5，并补充本轮架构收敛的工程与效率要求：

- **R1（高价值召回与完整性）**：完整保留定案的对象、适用范围、前提条件、否定项、先后顺序和核验闭环；零严重错误（提案变定案、顺序颠倒、错对象、例外泛化、漏关键条件）。（see origin: `docs/plans/2026-11-29-001-fix-vera-memory-evidence-and-recall-plan.md`）
- **R2（问答净收益可证）**：在正式开放记忆试用前，先通过理想记忆（Oracle）配对验证记忆辅助相对档案直查的真实收益题型与边界，再以自动提炼结果复验。（see origin: `docs/plans/2026-11-29-001-fix-vera-memory-evidence-and-recall-plan.md`）
- **R3（成本与延迟可控）**：将单场会后学习的模型请求数从当前 ~90–100 次压降至可接受量级（目标短会 ≤ 8 次、长会 ≤ 18 次），为复核阶段启用更强推理能力腾出预算。
- **R4（护栏零误杀且零幻觉）**：保留引用存在性、原文定位、数字/单位/设备型号不篡改、凭据过滤、权限/快照/撤权/遗忘边界；消除高误杀的字面重合率与机械布尔否定拦截。
- **R5（可观测与公正评测）**：评测口径拆分为“冻结目标召回率”与“全部输出真实有效率”，显式追踪议题发现、跨段聚证、强推理复核与硬护栏拦截四个阶段的流失分布。
- **R6（不破坏现有产品边界）**：个人使用形态、Vera 一级问答入口、已定记忆页面、既有授权/排除/遗忘/人工纠正语义保持不变；两条实时记忆实验继续保持关闭。（see origin: `docs/plans/2026-11-29-001-fix-vera-memory-evidence-and-recall-plan.md`）

## Scope Boundaries

- **不改变实时链路**：实时转写、实时问题发现、实时公开资料查证和两条关闭中的实时记忆实验不在本次改造范围内。
- **不引入新存储引擎**：继续复用本地 SQLite、现有租约与快照机制，不引入向量数据库、图数据库或外部索引服务。
- **不新增页面形态**：沿用已确认的「设置 → 记忆」简报首页、可搜索列表、按会查看、详情溯源和纪要单段修订入口。
- **不替用户放宽权限**：所有外部模型调用仍须遵守每场会议的授权版本、接收方绑定、撤权即时停发与派发结果未知保护。

### Deferred to Separate Tasks

- **跨会综合主题写入与长期演进**：待单场议题级提炼通过独立留出集门槛后，另立任务评估跨会合并与主题演进策略。
- **正式发布与安装包替换**：本方案仅在隔离环境与试行开关（`memory_learning_quality_trial`）内验证；合入 `main` 与正式发版由独立授权流程处理。

## Context & Research

### Relevant Code and Patterns

- `live/business_memory.py`（2,377 行）：承载 `BusinessMemory` 状态机、`_claim_summary` / `_claim_review` / `_review_segments` / `_finish_quality` / `_publish_quality`、`_learning_refs`、`_claim_evidence_problem` 以及新旧两套版本隔离（`quality_only`、`QUALITY_REVISION=10`）。
- `live/memory_learning_quality.py`：定义 `REVIEW_SYSTEM`、`REVIEW_PIPELINE`、`surface_conflict`、`missing_prerequisite`、`reversed_steps`、`contains_credential_instruction` 与复核契约。
- `live/workbench_runtime.py`：承载 `LEARNING_SYSTEM`、`can_rescan` 补扫机制、`summary_seed`、`learning_nominations`、`reviewed_learning` 与 `_learn` 后台执行器；`TextModel.call` 已支持 `BACKGROUND_MODEL_SLOTS` 并发槽位与 `ModelService.payload` 的参数路由。
- `live/provider_settings.py`：`ModelService.payload` 已支持按任务类型区分 `fast`（关闭思考）与常规推理（遵循 `thinking` / `reasoning_effort` 与自适应 `max_tokens`），是复核阶段启用强推理的天然接缝。
- `live/meeting_ask.py` 与 `tools/replay_memory_ask.py`：已实现隔离库上的配对回放（`archive` vs `memory`），支持按 `as_of` 时间点冻结、脱敏会议标签、线索权限复查与逐轮预算统计。
- `tools/evaluate_memory_learning_quality.py`：已实现数据集冻结、授权预检、盲评打包、评分和门槛判定；当前 `score()` 中 `useful_grounded` 仅计入绑定冻结 `expectation` 的条目。

### Institutional Learnings & External References

- **QMSum（会议先定位后作答）**：在长会议中先按议题定位相关讨论段，再基于该议题的完整片段集合生成结论，显著优于孤立切片抽取（已在 `docs/plans/2026-11-28-002-feat-vera-memory-learning-quality-plan.md` 中确立为参照）。
- **LongMemEval（知识更新与拒答）**：要求将后段改口、生效时点和证据不足时的拒答一并纳入评估，避免“为凑召回而放水”（已沉淀为本仓库 `CRITICAL` 阻断项设计）。
- **Anthropic Agent Memory 研究**：指出原始记录用于校正笔记、空闲后台整理可减轻实时负担，以及过度限定模型“每批只能/必须记某几类”反而削弱强模型表现——这直接解释了 `can_rescan` 强制凑三类为何适得其反（见 `docs/plans/2026-11-28-001-feat-vera-memory-evolution-plan.md`）。

## Key Technical Decisions

| 决策项 | 当前做法 | 改造决策 | 理由与取舍 |
| --- | --- | --- | --- |
| 问答收益验证顺序 | 先磨自动抽取到 70%，再测问答 | 先用冻结目标做 Oracle 理想记忆配对，再测自动提炼 | 尽早证伪或证实记忆层对问答的真实增益，避免在错误粒度上继续沉没成本 |
| 收集阶段补扫策略 | 每批不足三类即触发 `can_rescan` 二次补扫 | 取消强制按类别补扫；仅保留空结果异常诊断，不再强迫凑数 | 消除 50% 无效收集请求与大量硬凑的琐碎候选 |
| 复核粒度与上下文 | 50 条单句候选逐条孤立复核，窗口仅 `±3` 段 | 改为“议题簇”级复核：每场收敛 3～8 个议题，按时间顺序汇集全会相关段一次综合 | 解决跨段条件、后段改口与碎片化问题，同时把单场请求压降 5–10 倍 |
| 复核模型推理档位 | 全链路使用关闭思考的 Flash | 收集阶段保持轻量快速；议题复核阶段允许启用 `thinking` / 更高 `reasoning_effort`（受既有超时与字节上限保护） | 次数降一个数量级后，总延迟与成本反而下降，且跨段语义综合能力显著提升 |
| 程序校验与语义校验分工 | 40% bigram 重合 + 3 段距离墙 + 机械否定布尔比对 | 保留硬护栏（原文定位/数字/单位/设备/凭据/权限），拆除上述三项高误杀字面启发式，由强模型复核 + 显式反例检查承担语义把关 | 避免“写得越像规范总结越容易被字面规则枪毙”的逆向筛选 |
| 评测精确率口径 | 仅冻结目标命中才算 `useful_grounded` | 拆分为“冻结目标召回率（`target_recall`）”与“全量输出有效率（`output_precision`）”，非冻结但经盲评确认为有用且有据的条目记为 `bonus_useful` | 消除长会议因顺带记下其他真实有效知识而被误判不达标的统计偏差 |

## Open Questions

### Resolved During Planning

- **是否需要修改 SQLite 表结构或前端页面？**：不需要。议题级复核仍产出符合 `LearnedMemory` 与 `details` 契约的条目，写入现有 `wb_business_memory_entry` 与 `wb_business_memory_job`，前端简报和按会查看无需改版。
- **拆除字面正则后，如何防幻觉和防提案变定案？**：通过两层兜底——硬护栏继续锁死“原文 ID 存在、偏移一致、数字/单位/设备型号不篡改、不含凭据”；语义层改由开启思考的议题级复核显式输出“支持证据、潜在反例/后段改口检查结论、适用条件”，并接受独立留出集零严重错误门槛检验。

### Deferred to Implementation

- **议题聚类阈值与单议题上下文字符上限**：单场议题上限（建议 8～12 个）和单议题复核窗口上限（现有 `REVIEW_INPUT_CHARS=12000` 是否需要放宽至 18,000～24,000 字）需在 5 场开发回归上实测延迟与 429/超时表现后确定。
- **复核阶段开启思考的兼容参数细节**：不同 OpenAI 兼容网关（如 OpenCode Go）对 `thinking` 与 `reasoning_effort` 的透传行为需在实施时针对已配置接收方核实。
- **旧版（rev 3）代码拆除时机**：本方案先在 `QUALITY_REVISION` / `REVIEW_PIPELINE` 隔离边界内完成重构与模块拆分，彻底下线 rev 3 留待新管线通过独立留出验收后决策。

## High-Level Technical Design

> *This illustrates the intended approach and is directional guidance for review, not implementation specification. The implementing agent should treat it as context, not code to reproduce.*

```mermaid
flowchart TB
  A[已结束会议定稿档案] --> B[阶段一：议题骨架提取]
  A1[当前有效纪要与人工修订] --> B
  A2[获准已有查证依据] --> B
  B --> C[轻量转写扫描：补齐纪要遗漏议题与跨段锚点]
  C --> D[本地议题归并：收敛为 3-8 个议题簇]
  D --> E[按议题装配全会时间序上下文窗口]
  E --> F[阶段二：强推理议题级综合复核]
  F --> G[阶段三：确定性程序硬护栏]
  G -->|通过| H[原子发布至隔离试行记忆视图]
  G -->|可修复字段错误| F
  G -->|硬护栏拒收或议题失败| I[留痕诊断与单议题可恢复]
  H --> J[记忆简报与问答本地线索]
```

**议题级复核契约方向（Directional Sketch）：**
- 输入：单个议题簇的标题/对象线索 + 按会议讨论时间顺序排列的跨段原话（含初始提案、中段限制、后段改口与人工纪要修订，带统一证据编号）。
- 输出：该议题下 0～3 条最终确认的记忆条目（`term` / `rule` / `verification`），每条显式包含：核心结论、适用范围、必要前提、可选细节（各带独立证据编号）、以及模型自查字段（是否发现后段改口、是否仍处于提案/未定状态）。
- 硬护栏仅验证：引用编号合法与原文一致、主体/数字/单位/设备型号不篡改、无凭据泄露、无未解指代、授权/快照未失效。

## Implementation Units

2026 年 12 月 2 日实施记录见[议题管线验证](../verification/2026-12-02-vera-memory-topic-pipeline-eval.md)。合成流程已覆盖议题提炼、出处与授权变更。真实五场回放已暴露议题未收敛和复核请求过多的问题。各单元继续以本节的验证条件作为勾选依据。

实施验证见 [候选验证记录](../verification/2026-12-02-vera-memory-topic-pipeline-eval.md)。工项的复选框以其验收条件为准。收集、综合、独立证据审查和出处保护已经接入试行管线，真实五场回放用于核实议题收敛、关键内容召回与请求数。

各工项的依赖与并行关系如下：

```mermaid
flowchart TB
  U1[Unit 1: 基线收口与评测口径修正] --> U2[Unit 2: Oracle 理想记忆问答验证]
  U1 --> U3[Unit 3: 停用强制补扫与议题聚类收集]
  U3 --> U4[Unit 4: 议题级跨段复核与强推理配置]
  U4 --> U5[Unit 5: 分离硬护栏与拆除高误杀正则]
  U2 --> U6[Unit 6: 模块瘦身、开发回归与独立留出验收]
  U5 --> U6
```

---

- [x] **Unit 1: 冻结现状基线与修正评测精确率口径**

**Goal:** 收口当前工作树状态为可复现基线，并修正离线评分工具把“非冻结但真实有用且有据的条目”强行算作噪音的统计偏差，同时增加单场请求数与输入字节预算诊断。

**Requirements:** R5

**Dependencies:** None

**Files:**
- Modify: `tools/evaluate_memory_learning_quality.py`
- Test: `tests/test_memory_learning_quality_eval.py`

**Approach:**
- 在 `EntryJudgment` 与 `score()` 中区分三类正向/负向产出：命中冻结目标的 `correct`、未列入冻结清单但盲评确认为准确且有完整依据的 `bonus_useful`（或等价标记），以及真正的 `wrong` / `irrelevant`。
- 明确拆出两项独立门禁指标：`target_recall`（命中冻结目标数 / 冻结目标总数，门槛沿用总计 ≥ 70%、每类 ≥ 60%）与 `output_precision`（`(useful_grounded + bonus_useful_grounded) / entries`，门槛 ≥ 90%），同时保留旧字段用于历史报告对照。
- 在评分报告中增加每场平均请求数与输入字节汇总，便于直接对比重构前后的调用效率。

**Patterns to follow:**
- `tools/evaluate_memory_learning_quality.py` 中现有 `Fraction` 精确比例判定与 `CRITICAL` 阻断项校验。

**Test scenarios:**
- Happy path: 一场会议冻结 3 项应记目标，模型完整命中 3 项并额外产出 2 条经盲评确认为准确有据的非冻结条目 -> `target_recall = 3/3 (100%)`、`output_precision = 5/5 (100%)`，不再被误判为 60% 失败。
- Edge case: 模型命中 3/3 冻结目标，但额外产出 2 条无用废话（`irrelevant`）-> `output_precision = 3/5 (60%) < 90%`，门禁依然严格拦截。
- Error path: 标为 `bonus_useful` 的条目若附带 `CRITICAL` 问题或 `complete_evidence=False` -> 评分校验直接拒绝非法打分，防止放水。
- Integration: 合成数据集端到端运行冻结、盲评打包与评分，确认脱敏报告包含分项分子/分母及单场请求统计。

**Verification:**
- `tests/test_memory_learning_quality_eval.py` 全通过，新旧指标口径清晰可核验，且无法通过把错误条目改标 `bonus_useful` 绕过零严重错误门槛。

---

- [ ] **Unit 2: 理想记忆（Oracle）问答配对验证**

**Goal:** 在修改自动抽取算法前，将已人工冻结的高质量记忆直接写入隔离库，跑通真实「档案直查 vs 理想记忆辅助」配对回放，量化记忆层对「问 Vera」的实际增益边界。

**Requirements:** R2, R6

**Dependencies:** Unit 1（可与 Unit 3 并行推进）

**Files:**
- Modify: `tools/replay_memory_ask.py`
- Modify: `tools/evaluate_memory_learning_quality.py`
- Test: `tests/test_memory_learning_quality_product_replay.py`
- Create: `docs/verification/2026-12-02-vera-memory-oracle-ask-paired.md`（实施完成并脱敏后填写）

**Approach:**
- 在隔离回放驱动中支持将冻结数据集的理想目标以已审核、带原始证据锚点的记忆条目形式加载到临时隔离库（仅限离线评测工具，不进入生产运行时路径）。
- 严格复用现有 `replay_ask_pair` 的同模型、同预算、同授权预检、同 `as_of` 时间点与双臂（`archive` vs `memory`）配对流程。
- 按题型（单会定案、跨会查找、术语别名、多轮追问、无依据拒答）输出逐题增益与退步表，据此明确哪些记忆类型和细节对问答确有价值，反哺 Unit 4 的提示与输出结构。

**Patterns to follow:**
- `tools/replay_memory_ask.py` 中的 `ReplayTurn` 权限/时间点/摘要指纹校验与脱敏标签机制。

**Test scenarios:**
- Happy path: 合成隔离库注入理想术语别名与跨会决定后，`memory` 臂通过本地线索定位到正确原话并答对，而 `archive` 臂因简称未命中漏检 -> 配对报告准确记录净增益。
- Edge case: 理想记忆指向 `as_of` 之后的会议或被撤权的来源 -> `ReplayTurn.hint_source` 严格拦截，不得突破回放时点或权限边界。
- Error path: 理想记忆与冻结数据集指纹不一致或缺少真实授权记录 -> `preflight_ask` 在发出任何模型请求前中止。
- Integration: 完整运行合成双臂配对并生成脱敏评分报告，确认对已答对题目零退步检查生效。

**Verification:**
- 合成配对测试全通过；真实获批样本跑完后形成脱敏报告，明确回答“记忆在哪些题型有效、哪些题型无增益”，作为后续选型和裁剪依据。

---

- [ ] **Unit 3: 停用强制三类补扫并重构为议题聚类收集**

**Goal:** 消除 `can_rescan` 强制凑齐三类造成的请求翻倍与候选噪音，将收集阶段改为“纪要骨架优先 + 低噪音转写补漏 + 本地议题归并”，每场会议收敛出有界数量的核心议题簇。

**Requirements:** R1, R3, R6

**Dependencies:** Unit 1

**Files:**
- Modify: `live/workbench_runtime.py`
- Modify: `live/business_memory.py`
- Modify: `live/memory_learning_quality.py`
- Test: `tests/test_memory_learning_quality_runtime.py`
- Test: `tests/test_business_memory_runtime.py`

**Approach:**
- 移除 `live/workbench_runtime.py` 中 `parse_collection` 对缺少 `term`/`rule`/`verification` 强抛 `OutputValidationError` 的二次补扫机制（`LEARNING_RESCAN_HINTS` 与 `partial_rescan` 分支）；收集批次一次返回即可，零条是合法结果。
- 简化收集阶段目标：不再要求收集阶段写出完整规范条目，而是围绕“纪要议题/决定/查证线索 + 转写批扫描”产出轻量的议题线索（对象/主题名、候选类别、相关原话锚点集合）。
- 在 `live/business_memory.py` 的收集收尾阶段引入确定性的本地议题归并：按规范化对象名、别名重叠、时间邻近与纪要锚点重合，将分散在不同批次的同主题线索合并为 3～12 个议题簇（`topics`），保留各簇全部命中的 `segment_ids`、`evidence_anchors` 和 `manual_anchors`，避免同一议题生成 10 个重复候选。
- 保持原有租约、快照、活动会议让位与单批次失败记录机制不变。

**Execution note:** 先补齐针对“去补扫后零条合法”与“跨批次同议题合并”的特征测试，再修改收集与归并路径。

**Patterns to follow:**
- `live/business_memory.py` 现有 `_claim_summary`、`_finish_quality` 的事务边界与脱敏诊断计数结构。

**Test scenarios:**
- Happy path: 长会议中同一对象在开场、中段、结尾三个批次被提及 -> 收集阶段仅每批 1 次请求，归并后形成 1 个包含全部三处锚点的议题簇，而非 3 个孤立候选。
- Happy path: 仅包含日常进度的转写批次返回空列表 -> 直接成功推进游标，不再触发二次补扫请求。
- Edge case: 两个同名但不同项目的独立议题（如不同“XX项目”）-> 归并逻辑拒绝错误合并，保持两个独立议题簇。
- Edge case: 会议没有自动纪要或纪要生成失败 -> 独立转写扫描仍能正常产生议题簇并进入复核。
- Error path: 某批次收集返回无效 JSON 或限流 -> 仅记录该批次失败并保留已收集线索，不静默标记为成功零条。

**Verification:**
- 收集阶段请求数严格与转写批次数（加纪要骨架）成线性关系，不再出现强制 2x 补扫；多段长会议候选/议题簇数量从 45–67 条收敛至有界个位数到十余个。

---

- [ ] **Unit 4: 议题级跨段综合复核与强推理配置**

**Goal:** 将逐候选孤立复核升级为按议题簇一次性跨段综合复核，并在后台复核通道支持启用模型推理能力（`thinking` / `reasoning_effort`），使模型能够通览同一议题的全会演变并输出完整决定与核验方法。

**Requirements:** R1, R3, R6

**Dependencies:** Unit 3

**Files:**
- Modify: `live/business_memory.py`
- Modify: `live/memory_learning_quality.py`
- Modify: `live/workbench_runtime.py`
- Modify: `live/provider_settings.py`
- Test: `tests/test_memory_learning_quality_runtime.py`
- Test: `tests/test_business_memory_lifecycle.py`

**Approach:**
- 重构 `_review_segments` 为议题级窗口装配：以议题簇内全部命中片段为锚点，按讨论时间顺序合并其前后邻段、相关人工纪要修订以及后段改口/拍板句，形成覆盖该议题完整讨论脉络的有界上下文（按需调整有界上限，防止长会议溢出）。
- 更新 `REVIEW_SYSTEM` 与复核输出契约：单个议题允许输出 0～3 条最终确认的记忆条目（例如同一议题同时明确了 1 个术语、1 项决定和 1 套核验方法），每条自带公共结论 `text`、可选 `details` 以及独立证据编号；明确要求把同一决定的范围、接入方式、撤回条件和执行前提合并进同一条结论，禁止拆碎。
- 在 `live/provider_settings.py` 与 `live/workbench_runtime.py` 中为议题复核阶段提供独立的推理路由参数（收集阶段继续走 `fast`/关闭思考，议题复核阶段尊重模型强推理能力或可配置 `review_thinking` 开关），同时严格遵守 `BACKGROUND_MODEL_SLOTS`、超时、流式字节上限与活动会议让位。
- 保留单议题级失败恢复：某一议题复核失败或结果未知时，继续处理其他独立议题，并对失败议题按既有部分发布与单点重试机制保护。

**Patterns to follow:**
- `live/provider_settings.py` 中 `ModelService.payload` 对 `detection`/`routing`/`summary` 的差异化参数路由；`live/business_memory.py` 中 `_publish_quality` 的按主题阻塞与原子替换逻辑。

**Test scenarios:**
- Happy path: 同一议题的前段提出初步范围、中段补充前提条件、后段最终拍板接入与撤回方式 -> 议题级复核在单次调用内看到全部时间序片段，合并产出 1 条完整决定而非 3 条残缺碎片。
- Happy path: 同一议题中先给出“1 万～3 万条”初始目标，后段明确改为“按 3 万条顶格” -> 复核仅发布最终定案，不并列保留陈旧初始目标。
- Edge case: 议题内同时存在明确采用的核验步骤和讨论过的备选路径 -> 复核仅引用已采用步骤，拒绝把备选混入结论。
- Error path: 5 个议题中第 2 个议题复核超时返回 `outcome_unknown` -> 其余 4 个独立议题可正常完成并受保护，第 2 个议题留在待恢复列表且不自动重复付费。
- Integration: 验证收集调用使用快速模式、议题复核调用携带预期推理参数，且在活动会议开始时仍立即让位暂停。

**Verification:**
- 单场复核请求数等于议题簇数（3～12 次），彻底告别单场 50–100 次孤立复核；跨段条件合并与后段改口在合成回归中 100% 稳定通过。

---

- [ ] **Unit 5: 分离程序硬护栏与拆除高误杀字面正则**

**Goal:** 清理系统性误杀高质量总结的字面启发式规则，建立清晰的“确定性硬护栏 + 强模型语义复核”两层分工。

**Requirements:** R1, R4, R6

**Dependencies:** Unit 4

**Files:**
- Modify: `live/business_memory.py`
- Modify: `live/memory_learning_quality.py`
- Modify: `live/workbench_runtime.py`
- Test: `tests/test_memory_learning_quality_runtime.py`
- Test: `tests/test_business_memory_lifecycle.py`

**Approach:**
- **明确保留的确定性硬护栏**（零误杀、必须保留）：
  - `quote_not_in_source`（引用编号存在、原文偏移与内容哈希逐字匹配）
  - `quantity_mismatch`（数字、测量单位、比较符号、带型号的设备数量不得篡改或跨对象混用）
  - `project_mismatch`（明确命名不同“XX项目”时拒绝）
  - `credential_instruction`（访问凭据、密码规则与索取话术过滤）
  - `unresolved_reference`（明显的“我方/咱们/这件事”未解指代拦截）
  - `effective_date_not_supported`、遗忘墓碑、授权/快照/人工覆盖优先。
- **拆除或重构的三类高误杀字面启发式**：
  - 移除 `_claim_evidence_problem` 中 40% 字符 bigram 字面重合硬门槛（`claim_wording_mismatch`），允许模型用规范、精炼的语言概括多句口语，只要每条引文通过引用合法性与对象相关性核对。
  - 放宽 `_learning_refs` 中 `nearby <= 3` 段的硬距离限制：在议题级复核（`allow_summary=True`）下，允许同一议题内多段（1～4 段）互补原话共同支撑 `term`、`rule` 和 `verification`，不再要求每段远距离引文各自独立支撑整条结论（同时在复核阶段要求模型显式确认各段属于同一定案而非不同轮次方案）。
  - 移除 `bool(_NEGATED.search(claim)) != bool(_NEGATED.search(statement))` 的机械布尔否定比对，以及过宽的 `missing_prerequisite` / `_TEMPORAL_SCOPE` 表面正则拦截；保留 `reversed_steps` 仅针对显式“先 A 再 B / 先 B 再 A”反向步骤的高置信拦截，并允许 `scope` 做最小限度的同义归整而非强制逐字子串。
- 保留脱敏的阶段拒绝诊断，确保后续任何拦截都能准确区分“模型语义拒收”与“硬护栏拒收”。

**Execution note:** 同步更新既有测试中把旧高误杀正则当作预期拒绝的用例，并新增“等价改写/跨段决定/带口语垫词原话不被误杀”与“真实错误（数字篡改/顺序颠倒/凭据泄露/提案当定案）仍被拦截”的双向回归。

**Patterns to follow:**
- `live/memory_learning_quality.py` 的结构化反例提示与 `live/business_memory.py` 的 `_learning_refs` 诊断返回约定。

**Test scenarios:**
- Happy path: 原话口语表达“只允许测试过了之后才能发版”，模型规范总结为“未通过测试不得发布上线” -> 不再触发 `negation_mismatch` 或 `claim_wording_mismatch`，顺利通过硬护栏。
- Happy path: 某项核心决定在会议第 15 段定范围、第 48 段定接入方式、第 82 段定撤回条件 -> 议题级复核同时引用这三段，不再触发 `distant_evidence` 误杀。
- Edge case: 原话包含“目前先按这个方案走，后续再看”，但确实已在会上拍板作为现行做法 -> 模型如实保留条件后通过，不再被 `_TEMPORAL_SCOPE` 一刀切拦截；若模型漏写“现阶段/先”条件则由复核自查拦截。
- Error path: 模型把“3 万条”篡改为“5 万条”、把“先校验再归档”写成“先归档再校验”、或泄露密码规则 -> 依然被硬护栏 100% 确定性拦截。
- Integration: 对历史 10 项曾被旧规则误拒 8 项的真实/合成标定探针重跑硬护栏检查，确认误拒率显著下降且零安全边界回归。

**Verification:**
- 硬护栏对真实规范总结零误杀，同时对数值篡改、凭据泄露、原文伪造、步骤倒置和权限越界保持 100% 拦截。

---

- [ ] **Unit 6: 新旧管线边界清理、开发回归与独立留出验收**

**Goal:** 拆分 `live/business_memory.py` 中过度膨胀的试行质量管线辅助逻辑，先在既有 5 场开发回归上验证请求数与覆盖率跃升，再在未参与调参的新留出集上完成完整盲评与真实问答配对验收。

**Requirements:** R1, R2, R3, R4, R5, R6

**Dependencies:** Unit 2, Unit 5

**Files:**
- Modify: `live/business_memory.py`
- Modify: `live/memory_learning_quality.py`
- Modify: `tools/evaluate_memory_learning_quality.py`
- Modify: `tools/verify_meeting_workbench.py`
- Create: `docs/verification/2026-12-02-vera-memory-topic-pipeline-eval.md`（验收后脱敏填写）
- Test: `tests/test_memory_learning_quality_runtime.py`, `tests/test_memory_learning_quality_eval.py`, `tests/test_memory_read_model.py`

**Approach:**
- 将议题聚类、议题级复核上下文装配与质量试行诊断逻辑下沉到 `live/memory_learning_quality.py`（或同级私有模块），使 `live/business_memory.py` 聚焦于 SQLite 持久化、授权/租约/快照与读模型接口，控制单文件复杂度，不破坏任何既有公开方法签名。
- 第一步在已冻结的 5 场开发回归上运行完整提炼，核对三项核心工程与质量信号：单场请求数是否压降至目标区间、目标覆盖率是否显著跃升、严重错误是否为 0。
- 第二步在**未参与调参的新留出集**（至少 5 场独立会议，术语/决定/核验方法每类 ≥ 5 项）运行正式盲评（旧版 vs 新简明 A vs 新详细 B），并按 Unit 2 的发现运行真实「档案直查 vs 记忆辅助」配对。
- 只有全部门槛通过，才在隔离原生 App 上执行完整合成与隔离流程验收并决定是否开放本地试用。

**Patterns to follow:**
- `docs/plans/2026-11-29-001-fix-vera-memory-evidence-and-recall-plan.md` 中的脱敏验证记录格式与 `tools/verify_meeting_workbench.py` 离线工程门禁。

**Test scenarios:**
- Happy path: 重构拆文件后，全套既有记忆、问答、归档与前端契约测试零回归。
- Edge case: 旧库中已有 rev 3 与早期 rev 10（`REVIEW_PIPELINE=8`）数据升级到新 `REVIEW_PIPELINE` -> 未复核旧自动条目保持隔离、人工条目与固定状态完整保留、无自动外发。
- Error path: 独立留出集出现任一 `CRITICAL` 严重错误、场次未完成或指标未达标 -> 评分工具强制判定 `selectable=false`，阻断开放试用。
- Integration: 隔离原生 App 跑通「会后学习 → 记忆首页 → 单条出处 → 按会查看 → 转写修订重学 → 全局问答与续问」，并确认两条实时实验仍保持关闭。

**Verification:**
- 全量离线工程检查通过；开发回归单场请求数下降 ≥ 70%；独立留出集达到下节全部验收门槛后形成脱敏报告。

## System-Wide Impact

```mermaid
flowchart TB
  BM[live/business_memory.py\n状态机与持久化] <--> MLQ[live/memory_learning_quality.py\n议题聚类、复核与硬护栏]
  BM <--> WR[live/workbench_runtime.py\n后台调度与模型调用]
  WR --> PS[live/provider_settings.py\n收集快速/复核强推理路由]
  BM --> MRM[live/memory_read_model.py\n记忆简报读模型]
  BM --> MA[live/meeting_ask.py\n问答本地线索]
  MA --> RMA[tools/replay_memory_ask.py\nOracle 与真实问答配对]
  BM --> EMLQ[tools/evaluate_memory_learning_quality.py\n离线盲评与双指标门禁]
```

- **Interaction graph**：仅影响会后异步学习调度、离线评测工具与隔离问答回放；不改动实时音频采集、实时转写、实时查证与飞书同步路径。
- **Error propagation**：单议题复核超时或返回 `outcome_unknown` 时，仅挂起该议题并按主题阻塞冲突覆盖，不中断其余独立议题，也不自动重复发起付费请求。
- **State lifecycle risks**：`REVIEW_PIPELINE` 版本号递增后，需确保旧管线（pipeline 8）的在途/失败任务能平滑识别为过期并在显式重试时按新议题流重建，避免残留旧 `candidates` 字段污染新状态。
- **API surface parity**：后端 HTTP API（`/live/v2/memory/*`）与前端 `static/workbench-memory.js` 保持契约兼容；若学习进度显示“已完成 X 个议题 / 还有 Y 个待复核”，沿用既有 `review_completed` / `review_pending` 字段语义。
- **Unchanged invariants**：每场会议授权版本、接收方指纹、排除、撤权、遗忘墓碑、人工新增/纠正优先、以及两条实时记忆实验默认关闭均保持严格不变。

## Alternative Approaches Considered

| 备选方案 | 为何不采用 |
| --- | --- |
| 继续给现有字面正则打补丁（如按类别逐条放宽 `linked_definition`） | 最近 4 轮实测已证明边际收益为负（4/15 → 3/15 → 2/15 → 1/15），正则规则互相冲突且无法解决单场近百次请求和碎片化问题 |
| 直接把整场会议全量转写一次性发给超大上下文模型 | 469 段以上长会容易超出 `REVIEW_INPUT_CHARS`、触发限流/超时，且单次失败代价高、难以做单议题级恢复与精确溯源 |
| 引入本地 Embedding / 向量数据库做跨段聚类 | 引入新依赖与打包体积（PyInstaller onedir），且单场会议内通过“纪要骨架 + 对象/别名/时间锚点”即可完成高确定性本地归并，无需重型基础设施 |

## Success Metrics

| 维度 | 目标门槛 |
| --- | --- |
| Oracle 问答验证（Unit 2） | 明确产出各题型净增益表；至少验证 1 类以上真实高价值题型（如术语别名或跨会决定）在理想记忆下显著优于档案直查 |
| 调用效率（Unit 3–4） | 5 场全量会议总请求数从 470～481 次降至 ≤ 80 次（单场平均 ≤ 16 次），总输入字节下降 ≥ 50% |
| 记忆质量（Unit 6 独立留出） | 独立留出 ≥ 5 场；`target_recall` 总计 ≥ 70%、每类 ≥ 60%；`output_precision` ≥ 90%；严重错误 = 0；全部场次完成 |
| 真实问答辅助（Unit 6 独立留出） | ≥ 20 题双臂配对；辅助组至少新增 2 题正确且引用充分，直查原本正确题目零退步，零未授权引用 |

## Risks & Dependencies

| Risk | Likelihood | Impact | Mitigation |
| --- | --- | --- | --- |
| 拆除字面正则后，模型出现轻度编造或提案当定案 | Med | High | 保留全部确定性硬护栏（原文/数字/单位/凭据）；在议题复核中启用强推理并强制输出反例自查；以独立留出零严重错误为硬门禁 |
| 复核开启思考后单次响应耗时变长或触发网关超时 | Med | Med | 单场调用次数已压降 5–10 倍，单议题输入保持有界；沿用流式读取、可配置超时与 `outcome_unknown` 不重发保护 |
| 议题归并过宽把两个不同主题错合并 | Low | Med | 明确命名不同项目的对象拒绝合并；归并只扩大复核视野，不强行压成 1 条记忆（单议题允许输出 0～3 条独立条目） |
| Oracle 问答验证发现部分记忆类型对问答无增益 | Med | Low | 这正是前置验证的价值——及时裁剪低价值类型，把工程与模型预算集中在真正产生问答和阅读收益的类型上 |

## Phased Delivery

### Phase 1：止损与校准（Unit 1 + Unit 2）
先修评测口径并跑通 Oracle 理想记忆问答配对，在不动核心业务代码的前提下确认“记什么真正有用”以及“怎么评才公平”。

### Phase 2：议题级管线与护栏重构（Unit 3 → Unit 4 → Unit 5）
停用强制补扫 → 改为议题聚类 → 升级议题级强推理复核 → 拆除高误杀字面正则，同步完成合成与开发回归验证。

### Phase 3：收口与独立验收（Unit 6）
拆分 `live/business_memory.py` 试行逻辑、在未参与调参的新留出集完成三版盲评与真实问答配对，达标后再评估隔离 App 试用。

## Sources & References

- **Origin document:** [docs/plans/2026-11-29-001-fix-vera-memory-evidence-and-recall-plan.md](2026-11-29-001-fix-vera-memory-evidence-and-recall-plan.md)
- **Prior plans:** [docs/plans/2026-11-28-002-feat-vera-memory-learning-quality-plan.md](2026-11-28-002-feat-vera-memory-learning-quality-plan.md), [docs/plans/2026-11-28-001-feat-vera-memory-evolution-plan.md](2026-11-28-001-feat-vera-memory-evolution-plan.md)
- **Verification evidence:** [docs/verification/2026-12-01-vera-memory-prerequisite-replay.md](../verification/2026-12-01-vera-memory-prerequisite-replay.md), [docs/verification/2026-11-30-vera-memory-recent-five-unlimited.md](../verification/2026-11-30-vera-memory-recent-five-unlimited.md), [docs/verification/2026-11-28-vera-memory-learning-quality-real-blind.md](../verification/2026-11-28-vera-memory-learning-quality-real-blind.md)
- **Core code:** `live/business_memory.py`, `live/memory_learning_quality.py`, `live/workbench_runtime.py`, `live/provider_settings.py`, `live/meeting_ask.py`, `tools/evaluate_memory_learning_quality.py`, `tools/replay_memory_ask.py`
