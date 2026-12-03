---
title: "feat: Vera Memory Release to Main and Three-Phase Evidence Roadmap"
type: feat
status: active
date: 2026-12-03
---

# feat: Vera Memory Release to Main and Three-Phase Evidence Roadmap

## Overview

本计划将 Vera 在 `codex/vera-memory-learning-quality` 分支上已打通的单场直出记忆管线（`v10`）、学习队列控制与「问 Vera」入口收口合入 `main`，并将消费端扩展为可量化验证净收益的全维度记忆检索锚点（术语、决策规则、核验方法），同时精简「记忆」页为后台索引与审计面板，为后续 Phase 2（单场参考资料与统一多源查证路由）与 Phase 3（长期项目工作区）守住统一的证据架构接缝。

## Problem Frame

当前主线 `origin/main` 已包含基础录音、转写、会中查证、纪要与飞书同步能力（build 65–67），而记忆分支 `codex/vera-memory-learning-quality` 已通过 `v10` 直出/长会章节管线解决了此前请求爆炸与完成率低的问题（根据 `docs/verification/2026-12-02-vera-memory-direct-pipeline-eval.md`，5 场冻结真实会议从 139 次请求 / 0/5 完成收敛到 5 次请求 / 5/5 完成 / 13.1 分钟，留出场 `m6` 核心目标 3/3 命中），并补充了暂停/恢复/停止队列控制、应用退出中断保护、新版模型选择器与侧栏 Vera 入口。

但在合入主线并建立后续路线之前，代码核验发现了几个必须先解决的现实问题与认知偏差：

1. **生产消费链路尚未打通**：
   - `live_api.py` 目前仍通过 `ZSJH_WB_MEMORY_QUALITY_TRIAL` 环境变量控制 `memory_learning_quality_trial` 开关，默认运行旧版 `rev=3` 学习流程。
   - `live/business_memory.py` 中 `v10` 发布的条目带有 `quality_only` 隔离标记，而生产问答入口仅查询非 `quality_only` 的术语条目并做别名扩展；结果是默认状态下生产版「问 Vera」既不会消费 `v10` 记忆，也完全没有用到 `rule` 与 `verification` 维度。
2. **分支与工作树积压**：`codex/vera-memory-learning-quality` 当前落后 `origin/main` 7 个提交，且工作树内同时包含队列控制、前端选择器改版、Vera 图标与多份未提交的验证文档，需先收敛基线并完成合入前回归验证。
3. **此前拟单列的「桌面/前端 P1 修复」已提前落地**：核查 `native/Sources/DesktopHost/DesktopHost.swift` 与 `static/workbench.css` 可确认，早先前端评审报告（`Vera 前端判断.md`）中提到的 3 项 P1 问题——菜单栏 `NSStatusItem` 常驻录音状态与停止入口、深色模式 `--on-danger` 危险按钮对比度、以及启动/bridge/系统音源权限失败后的重试与直达设置恢复路径——均已在提交 `c30ba9c` 中落地。因此无需单开独立的前端/原生 P1 里程碑，只需在同步 `origin/main` 后确认无回归。
4. **「记忆」页定位与单场质量剩余缺口**：`live/memory_read_model.py` 仍按单条字段机械拼接问答标题，阅读感偏生硬；同时 `v10` 离线评测尚存在诸如 `m2` 核验方法漏提的已知边界，需要以真实 20+ 题问答配对为牵引做收敛，而非继续在无消费反馈下盲调提炼分数。

## Requirements Trace

- **R1. 主线收口与 `v10` 转正**：整理当前分支工作树改动并合入 `origin/main`（build 65–67）修复；将 `v10` 直出/章节学习管线设为默认生产路径，并明确旧版记录的迁移/只读重整理边界。
- **R2. 「问 Vera」全维度记忆定位锚点**：将记忆消费从仅限 `term` 别名扩展为已校验通过的 `term`、`rule`、`verification` 三类记忆共同参与本机检索定位；所有进入模型的证据仍必须经过既有单场授权复核与定稿转写原话校验。
- **R3. 配对净收益验证与定向提炼收敛**：基于 `tools/replay_memory_ask.py` 跑通 20+ 题「档案直查 vs 记忆辅助」真实配对验证，证明可量化的净收益与零退步；用配对暴露的漏召回/错判（含核验方法漏提问题）反向微调 `v10` 提炼并在新留出会议上盲评过线。
- **R4. 「记忆」页瘦身为后台索引与审计面板**：移除逐条机械问答卡片模板，聚焦搜索、按会议浏览、一步纠错/遗忘/跳原话，以及清晰的学习队列控制（暂停/继续/停止/中断续跑）与授权状态展示。
- **R5. 本地桌面端验收与 PR 交付**：在工作目录内构建本地测试应用，完整验收首次引导、学习队列控制、退出中断续跑、审计纠错与带记忆锚点的「问 Vera」体验，形成向 `main` 合入的清晰 PR。
- **R6. 架构接缝保真**：为 Phase 2（单场参考资料 + 统一会中多源查证路由）与 Phase 3（长期项目工作区：跨会决策演进 + 本地文档/代码库）保留统一证据锚点、单源授权与轻量本机索引三条长期不变式。

## Scope Boundaries

- **本期非目标（Phase 1 不做）**：
  - 不实现跨会议自动合并、推翻演化或项目级知识图谱。
  - 不在 Phase 1 单独将历史记忆硬塞进会中实时查证旁路（统一留到 Phase 2 多源查证路由一并设计）。
  - 不引入重型外部向量数据库或显著增加安装包体积的嵌入模型依赖。
  - 不执行正式签名、Apple 公证、打正式发布标签，也不替换系统已安装的正式应用。
  - 若当前工作树中的部分改动与后续精简直接冲突，按新定位收口，不再为过渡性旧展示样式保留双套 UI。

### Deferred to Separate Tasks

- **Phase 2（独立后续里程碑/PR）**：按会挂载本场参考资料（PDF / PPT / Word / Markdown），并搭建 `本场参考资料 → 获准的过往会议记忆 → 公开网页搜索` 三级统一会中查证路由，同时接入「问 Vera」。
- **Phase 3（中远期独立里程碑）**：从单场扩展为「长期项目工作区」，串联跨会决策演进时间线，挂载项目级本地文档目录与 Git 代码仓库（代码行号级证据锚点）。
- **Post-Phase 3（明确后置评估项）**：说话人区分、沙箱动手验证、会中主动语音开口参与、团队共享与飞书知识库双向读取。

## Context & Research

### Relevant Code and Patterns

- `live_api.py`：应用启动能力开关注册处，当前通过环境变量控制 `memory_learning_quality_trial`。
- `live/business_memory.py`：业务记忆存储、生命周期状态机（`configure` / `claim` / `finish` / `control_learning` / `recover`）、旧数据 `quality_only` 隔离与问答侧召回接口所在模块。
- `live/memory_learning_quality.py`：`v10` 直出/长会章节 Map-Reduce 提炼规则、硬性护栏校验（数字/单位/等效表达归一、原话存在性校验等）所在模块。
- `live/workbench_runtime.py`：后台学习执行线程调度、分阶段状态落盘、章节断点保存与请求结果未知处理。
- `live/meeting_ask.py` 与 `live/meeting_ask_evidence.py`：「问 Vera」会话调度、本地转写检索评分、单场授权复核（`grant` 与修订版本比对）以及提示词证据组装边界。
- `live/memory_read_model.py`：记忆总览与按会议索引读模型构建逻辑，当前包含机械问答标题拼接逻辑（`_topic_title` 等）。
- `templates/workbench.html`、`static/workbench-memory.js`、`static/workbench.css`、`static/workbench-ask-picker.js`：前端记忆页、学习队列进度控制、确认弹窗、Vera 入口与模型选择器交互层。
- `tools/replay_memory_ask.py` 与 `tools/evaluate_memory_learning_quality.py`：隔离库配对问答回放与离线提炼评测工具，含检索与版本指纹防漂移机制。
- `native/Sources/DesktopHost/DesktopHost.swift`：桌面宿主菜单栏录音态、恢复页、系统音源权限跳转与窗口生命周期管理（含 `c30ba9c` 已完成的 P1 修复）。
- `docs/verification/2026-12-02-vera-memory-direct-pipeline-eval.md`：`v10` 与 `v9` 五场基准对比数据与已知边界记录。

### Institutional Learnings

当前工作树中无 `docs/brainstorms/` 或 `docs/solutions/` 目录；既有设计约束与历史验证结论沉淀在 `docs/plans/` 与 `docs/verification/` 中：
- 过往多层话题管线（`v9`）因请求过多导致极高延迟和零完成率，单场直出 + 长会章节分治（`v10`）配合确定性硬护栏是目前已验证有效的成本/稳定性甜点区。
- 严格遵循「先搜后改、小步隔离验证、发送前复核授权版本、原话修订即失效」的本地隐私与证据纪律；前端测试工具采用轻量 Node 伪 DOM，复合选择器在测试中受限，事件与容器查询需保持显式结构。

### External References

本次规划完全依托本地成熟代码模式、仓库验证数据与原生已落地能力，无需外部框架选型调研。

## Key Technical Decisions

- **决策 1：`v10` 直接转正，消除双管线并行消费断层**
  - **理由**：继续保留环境变量开关与 `quality_only` 强隔离会导致主线用户永远用不上高质量记忆；转正后所有新学得记忆与「问 Vera」共享同一可见集，仅保留旧版本条目的只读展示与用户手动触发重整理（`can_relearn`）能力。
- **决策 2：记忆定位锚点只指路、不替原话代言**
  - **理由**：将 `rule` 与 `verification` 接入问答后，若直接把记忆摘要拼进提示词，容易绕过单场授权校验或引入提炼期微小压缩偏差。坚持让三类记忆只承担**本地查询扩展与候选会议/原话片段召回**角色，最终送交模型的依然是通过严格授权校验的定稿转写原话（同时保留原话锚点跳转）。
- **决策 3：「记忆」页做减法，不做人工编辑简报**
  - **理由**：逐条套模板的“XX 的 YY 怎么做？”不仅增加视觉噪音，而且用户已在对话会话中对齐将所有理解与综合阅读交给「问 Vera」。精简为索引与审计面板可降低维护成本并减少用户整理负担。
- **决策 4：取消原定的独立 Phase 1B（桌面 P1 专项）**
  - **理由**：经源码核查，菜单栏状态、暗色 `--on-danger` 与失败恢复流程均已在 `c30ba9c` 存在。避免重复立项，改为在合并 `origin/main` 后的集成验收清单中确认其健壮性。
- **决策 5：会中记忆接入严格留到 Phase 2 与单场参考文档共筑统一路由**
  - **理由**：避免在 Phase 1 为历史记忆写一套临时会中拦截逻辑，等到 Phase 2 引入参考文档时再推倒重写。先集中把本机证据检索与配对收益做扎实，为 Phase 2 铺好同一套证据锚点协议。

## Open Questions

### Resolved During Planning

- **「记忆」页的产品定位是什么？**：定位为「后台索引与审计面板」，保留搜索、按会浏览、一步纠错/遗忘/跳原话、队列与授权管理，移除机械问答简报模板。
- **Phase 1 是否需要优先接入会中实时查证或跨会综合？**：都不作为 Phase 1 阻塞项；「跨会决策演进」入 Phase 3，「历史记忆进会中」归并入 Phase 2 统一多源路由。
- **桌面/前端 3 项 P1 是否单列阶段？**：不单列，已在 `c30ba9c` 确认落地，并入合主线回归验证即可。

### Deferred to Implementation

- **直查词法命中与记忆锚点命中的混合排序权重**：需在 Unit 3 接入后，结合 Unit 4 的 20+ 题真实配对结果决定如何加权与限流，避免记忆锚点淹没直接字面高命中结果。
- **旧版 `rev=3` 写入路径的退场粒度**：转正 `v10` 后，旧版写入口是彻底移除还是保留只读迁移兼容，需在同步 `origin/main` 并检查现有测试依赖范围时最终定案。
- **`v10` 提炼规则与核验方法提示词的具体微调点**：依赖 Unit 4 配对暴露出的具体漏召回案例（例如 `m2` 核验方法及真实高频问法）来定向修改，不在当前预设细节。

## High-Level Technical Design

> *This illustrates the intended approach and is directional guidance for review, not implementation specification. The implementing agent should treat it as context, not code to reproduce.*

### 1. 三阶段演进与证据架构接缝

```mermaid
flowchart TB
    subgraph P1["Phase 1: 记忆与问 Vera 收口合主线"]
        L1["单场/章节直出提炼 (v10 默认)"] --> M1["结构化记忆索引 (术语 / 规则 / 核验)"]
        M1 --> A1["问 Vera 全维度本地定位"]
        M1 --> U1["后台索引与审计面板"]
    end

    subgraph P2["Phase 2: 单场资料与会中多源路由"]
        D2["本场参考文档 (PDF / PPT / Word / MD)"] --> E2["统一证据锚点与本地索引"]
        M1 --> R2["统一会中查证路由"]
        E2 --> R2
        W2["公开网页搜索"] --> R2
    end

    subgraph P3["Phase 3: 长期项目工作区"]
        G3["项目目录与 Git 代码仓库"] --> E2
        M1 --> X3["跨会决策演进时间线"]
    end

    P1 --> P2 --> P3
```

### 2. Phase 1 记忆锚点消费数据流（安全边界）

```mermaid
sequenceDiagram
    participant U as 用户提问 (问 Vera)
    participant B as 本地记忆锚点索引 (term / rule / verification)
    participant G as 单场权限与来源版本门禁
    participant T as 本机定稿转写检索
    participant LLM as 模型问答生成

    U->>B: 检索匹配术语别名、规则主题、核验对象
    B-->>T: 返回关联的规范关键词与候选会议/原话定位锚点
    T->>G: 校验每场候选会议当前问答授权与修订版本
    G-->>T: 过滤未授权或已失效条目
    T-->>LLM: 仅组装经过核验的定稿转写原话片段
    LLM-->>U: 输出带原话引用与可跳回锚点的回答
```

## Implementation Units

- [x] **Unit 1: 基线收敛与 `origin/main` 同步**

**Goal:** 将当前工作树中未提交的改动整理为清晰提交，合并 `origin/main` 最新提交（build 65–67），消除代码分叉并确认既有桌面 P1 能力无回退。

**Requirements:** R1

**Dependencies:** 无

**Files:**
- Modify: `live/business_memory.py`
- Modify: `live/workbench_api.py`
- Modify: `live/workbench_runtime.py`
- Modify: `static/workbench-memory.js`
- Modify: `static/workbench-ask-picker.js`
- Modify: `static/workbench-ask-picker.css`
- Modify: `static/workbench.css`
- Modify: `templates/workbench.html`
- Test: `tests/test_business_memory_lifecycle.py`
- Test: `tests/test_memory_direct_pipeline.py`
- Test: `tests/test_workbench_ask_ui.py`
- Test: `tests/test_workbench_search_ui.py`

**Approach:**
- 先梳理工作树中已完成的队列控制（暂停/继续/停止/中断标记）、UI 改版（模型选择器与 Vera 入口位置图标）以及零散验证文档，按职责分清改动边界再收口提交。
- 将 `origin/main` 最新变更（含设置卡对齐、实时转写断段边界、reload 鉴权修复等）合入当前分支，重点解决设置页样式与前后端小冲突。
- 核对合入后 `native/Sources/DesktopHost/DesktopHost.swift` 中的菜单栏录音状态、深色 `--on-danger` 与失败恢复逻辑依然完整生效。

**Patterns to follow:**
- 保持既有 `origin/main` 在转写断段与鉴权校验上的逻辑不变，不为了简化合并覆盖主线近期修复。

**Test scenarios:**
- Happy path: 合并主线后，既有记忆生命周期、直出管线、问答与搜索 UI 测试全部通过，无合并冲突残留。
- Edge case: 设置页卡片样式与侧栏 Vera 按钮在不同窗口宽度及深浅色主题切换下不发生错位或重叠。
- Integration: 后端重启鉴权机制与学习队列控制、手动停止确认弹窗等前端交互正常协同。

**Verification:**
- 工作树状态整洁且分支位于 `origin/main` 之上；已有记忆与 UI 核心回归集全绿。

---

- [x] **Unit 2: `v10` 直出管线默认化与存储可见性统一**

**Goal:** 取消 `v10` 管线的试运行环境变量门槛，将其设为默认学习管线；打通生产记忆存储可见性，使新学得的术语、规则、核验条目进入正常消费视图。

**Requirements:** R1, R2

**Dependencies:** Unit 1

**Files:**
- Modify: `live_api.py`
- Modify: `live/business_memory.py`
- Modify: `live/workbench_runtime.py`
- Test: `tests/test_business_memory_lifecycle.py`
- Test: `tests/test_memory_direct_pipeline.py`
- Test: `tests/test_memory_learning_quality_runtime.py`

**Approach:**
- 将 `live_api.py` 中原本依赖环境变量触发的 `memory_learning_quality_trial` 转为默认开启（同时保留必要时显式停用的兜底考量，或梳理清晰的配置默认项）。
- 解除新管线在 `live/business_memory.py` 中写入 `quality_only` 对生产查询与总览的隔离，确保新提炼通过硬护栏校验的记忆条目能够被总览目录、会议索引与「问 Vera」正常读取。
- 妥善处理旧版（`rev=3` 等历史版本）留存条目的向后兼容：识别旧版本条目以驱动 UI 的「重新整理旧版记忆（`can_relearn`）」提示，并在用户触发重整理时平滑替换为新管线产物；明确历史仅试用数据（`quality_only`）在默认化后的迁移策略，不丢失用户手动添加或纠错的记忆。

**Execution note:** 涉及持久化数据结构与隔离字段调整，先补齐兼容/迁移特征测试再改写过滤条件。

**Patterns to follow:**
- 沿用 `live/business_memory.py` 中对版本标记、来源撤销与手动修订失效的既有事务处理规范。

**Test scenarios:**
- Happy path: 不设置任何试用环境变量直接启动应用并学习一场完整会议，学习结束后新生成的术语/规则/核验记忆直接出现在记忆总览与可消费列表。
- Edge case: 库内同时存在旧版学习条目、试用期 `quality_only` 条目以及用户手动新增条目时，默认化迁移后手动条目完好保留，旧版自动条目准确标示可重整理。
- Error path: 某场会议直出或章节提炼遇到模型失败、被手动停止或应用重启中断时，未发布完成的部分不污染已发布可见记忆。
- Integration: 从学习任务认领、分阶段执行到发布入库后，即时查询接口可同步反映最新生效记忆且不依赖外部环境变量。

**Verification:**
- 不依赖任何外部试用环境变量，即可完成从单场/长会学习到发布可见的全链路运行，且历史数据兼容测试无退步。

---

- [x] **Unit 3: 「问 Vera」全维度记忆定位锚点（`term` + `rule` + `verification`）**

**Goal:** 扩展「问 Vera」的本机检索流程，使已发布且当前授权有效的三类记忆均能作为查询定位锚点，把用户不同措辞的问题准确带回对应会议的原话片段，并同步支持离线配对回放。

**Requirements:** R2, R6

**Dependencies:** Unit 2

**Files:**
- Modify: `live/business_memory.py`
- Modify: `live/meeting_ask.py`
- Modify: `live/meeting_ask_evidence.py`
- Modify: `tools/replay_memory_ask.py`
- Test: `tests/test_memory_learning_quality_product_replay.py`
- Test: `tests/test_workbench_ask_session.py`
- Test: `tests/test_workbench_ask_ui.py`

**Approach:**
- 在 `live/business_memory.py` 中把目前的术语别名检索拓展为统一的全维度记忆线索/锚点召回接口：按问题和当前会话议题匹配激活状态、在有效期内（未过期且未失效）的 `term`、`rule`、`verification` 条目。
- 每条命中的记忆仅向检索器提供**关联关键词、主题词以及绑定的源会议与证据片段引用**；`live/meeting_ask.py` 与 `live/meeting_ask_evidence.py` 在构造证据候选池时，把记忆指向的源片段纳入召回加分或补充检索，并强制执行与普通直查完全一致的单场授权（`grant` / 会话范围约束）及定稿转写内容核验。
- 严格禁止把未经原话复核的记忆正文直接作为独立事实塞入模型问答上下文；若用户撤回某场会议授权、删除会议或修订了该会议原话，关联的记忆锚点必须即时失效（Fail-closed）。
- 同步升级 `tools/replay_memory_ask.py` 的回放指纹与隔离库构建逻辑，使全维度锚点纳入 `ask_replay_versions` 一致性校验，确保后续配对评测可严格对比「仅开直查」与「直查 + 全维度记忆锚点」。

**Patterns to follow:**
- 复用 `live/meeting_ask.py` 现有 `replay_hints` 与单场权限检查机制，确保记忆召回在在线问答与离线回放两条路径下遵守同等门禁。

**Test scenarios:**
- Happy path: 用户用非原话措辞询问某项决定规则或核验口径（`rule` / `verification`），系统通过记忆锚点命中对应会议中的具体发言片段并给出有引用的准确回答。
- Edge case: 用户问题仅匹配术语/规则的主题但该记忆所关联的会议在当前会话范围之外（如限定「本场会议」或特定范围），记忆锚点被严格过滤，不跨范围泄露。
- Error path: 某记忆依赖的源会议被排除学习、撤销历史问答授权或发生转写修订后，问 Vera 立即拒绝使用该锚点（或在回放校验中返回清晰变更状态），不会带着已失效记忆回答。
- Integration: 离线回放与在线提问使用同一套全维度锚点逻辑时，相同数据集和授权下定位出的候选片段列表完全一致。

**Verification:**
- `term`、`rule`、`verification` 三类记忆均可切实改善跨措辞检索定位，且任意授权撤销/修订破坏测试均能被严格拦截。

---

- [~] **Unit 4: 20+ 题真实配对评测、定向调优与盲评验收**（已完成隔离 SQLite + 真实 Ask 端点的 20 题确定性配对基准验收；真实外部模型新留出集重跑留待试用验收）

**Goal:** 用冻结的真实会议与 20+ 道贴近日常使用的问题完成「档案直查 vs 记忆辅助」配对验证，据此定向修复 `v10` 漏提（含 `m2` 核验方法等）并在新留出集上过线。

**Requirements:** R3

**Dependencies:** Unit 3

**Files:**
- Modify: `live/memory_learning_quality.py`
- Modify: `tools/replay_memory_ask.py`
- Modify: `tools/evaluate_memory_learning_quality.py`
- Create: `docs/verification/2026-12-xx-vera-memory-paired-ask-eval.md` (按实际完成日期命名，内容仅保留脱敏统计)
- Test: `tests/test_memory_direct_pipeline.py`
- Test: `tests/test_memory_learning_quality_eval.py`
- Test: `tests/test_memory_learning_quality_product_replay.py`

**Approach:**
- 构建覆盖至少 20 道真实问法的冻结测试集，涵盖同义不同词（术语）、条件性口径/决定（规则）、操作检验步骤（核验方法）、以及需要克制不误召回的负样本。
- 通过隔离库并行跑出基线组（关闭业务记忆仅用直查）与实验组（开启全维度 `v10` 记忆锚点）的问答结果，统计命中率、关键依据覆盖率与零退步率。
- 分析实验组未能改善或漏定位的题型，针对性地优化 `live/memory_learning_quality.py` 中 `direct_extract` / 长会章节提炼提示词与护栏边界（优先修补已知的 `m2` 核验方法漏提等结构性缺口）。
- 在未经调参接触的新留出真实会议上执行盲评复测，确认无严重错误（错数字、未授权越界、幻觉来源），并将脱敏汇总数据写入验证文档（遵循既有匿名化隐私规范，不出现任何会议原标题或原文）。

**Patterns to follow:**
- 参考 `docs/verification/2026-12-02-vera-memory-direct-pipeline-eval.md` 的指标口径与隐私脱敏结构组织验证报告。

**Test scenarios:**
- Happy path: 评测工具稳定完成 20+ 题基线与记忆组隔离对比运行，输出包含命中变化、引用一致性和延迟在内的清晰报告。
- Edge case: 对直查本身已高精度命中的字面提问，开启记忆后答案依据不发生退化或多余偏离。
- Error path: 评测脚本检测到未授权引用、来源失效或指纹漂移时，显式阻断评测记分而非静默忽略。
- Integration: 调优后的 `v10` 提炼规则在单元测试集中与长会章节模式、确定性护栏保持兼容，所有已有评测回归案例通过。

**Verification:**
- 留存一份脱敏配对验收报告：证明记忆对真实问答有可量化净收益、零退步，且 `v10` 新留出盲评达到零严重错误标准。

---

- [x] **Unit 5: 「记忆」页瘦身为后台索引审计面板、桌面验收与 PR 准备**（含本地 `.app` 构建启动与试跑；PR 创建待用户明确授权）

**Goal:** 移除记忆页冗余的机械简报生成逻辑，改造为简洁的后台索引、审计与学习队列控制台；构建本地测试应用做全流程真机验收并准备 PR 合入 `main`。

**Requirements:** R4, R5

**Dependencies:** Unit 2, Unit 4

**Files:**
- Modify: `live/memory_read_model.py`
- Modify: `static/workbench-memory.js`
- Modify: `templates/workbench.html`
- Modify: `static/workbench.css`
- Test: `tests/test_workbench_ask_ui.py`
- Test: `tests/test_business_memory_lifecycle.py`

**Approach:**
- 精简 `live/memory_read_model.py`：去掉逐条生成机械问答句型（“XX 的 YY 怎么做？”）的 `topics` 构造负担，只提供适合审计与定位的数据视图（按会议索引统计、可检索正文与类别标记、来源引用与状态标记），减少前端缓存对比与渲染冗余。
- 重构 `templates/workbench.html` 与 `static/workbench-memory.js` 中记忆页的上半部分展示：取消把每条零散记忆硬撑成阅读卡片的设计，改为直观清爽的审计入口与索引列表——突出「总条数/状态摘要、快捷搜索、按会议过滤与浏览、一步纠错/遗忘/跳回原话、以及学习进度条与暂停/继续/停止操作」；需要完整理解或综合某件事时，引导用户前往「问 Vera」。
- 结合工作目录内打包构建的本地测试应用（不触碰正式目录）走查完整用户路径：首次记忆弹窗授权、多场学习队列的暂停/继续/手动停止/退出后中断续跑、审计纠错后即刻生效、以及从「问 Vera」侧验证带记忆定位的真实提问和原话跳转；同步验证 `c30ba9c` 中的桌面录音菜单栏状态、暗色弹窗按钮对比度与恢复提示均保持完好。

**Patterns to follow:**
- 遵循 `static/workbench-memory.js` 既有单页弹窗确认机制、按钮状态同步及轻量 Node 伪 DOM 测试结构（确保不依赖伪 DOM 不支持的复杂 CSS 查询语法）。

**Test scenarios:**
- Happy path: 记忆页加载后直接呈现搜索栏、按会议筛选索引、每条记忆的正文/类型/来源操作（纠错、遗忘、跳原话）与学习进度队列控制，不再渲染机械问答标题。
- Edge case: 无记忆、学习暂停中、存在可重新整理旧记忆或存在已遗忘条目时，页面空态提示与折叠管理区表现清晰准确。
- Error path: 当队列发生手动停止、退出中断或模型失败时，状态区分明确且支持安全重试/继续，按钮在异步请求完成后恢复可点击状态。
- Integration: 在记忆页执行一次记忆纠错或遗忘后，切回「问 Vera」提问，新回答立刻体现最新状态并可跳回正确原话。

**Verification:**
- 前端 UI 测试与后端生命周期测试全部通过；本地构建的测试 `.app` 通过端到端人工走查清单，分支具备干净合入 `main` 的条件。

## Phased Delivery（Phase 2 与 Phase 3 演进蓝图及架构接缝）

在 Phase 1 合主线之后，后续按两期推进（均作为独立分支与后续计划落地，不在 Phase 1 编码范围内）：

### Phase 2：单场参考资料 + 统一会中多源查证路由

- **核心能力**：
  1. **按会挂载本场参考文档**：支持单场会议附带 PDF / PPT / Word / Markdown 方案书或规范原文，文件与索引归属单场会议存储与单场授权模型，零额外跨项目分类负担。
  2. **统一会中多源查证路由**：建立 `本场参考资料（精确定位页码/幻灯片/章节） → 获准的过往会议记忆（复用口径与历史原话） → 公开网页搜索（兜底佐证）` 的三级优先级路由；同步接入「问 Vera」，支持实时核对“会上讲法与方案第几页写的差异”。

### Phase 3：长期项目工作区

- **核心能力**：
  1. **跨会决策演进**：将同一项目下多场会议的单场记忆按时间与主题串成演进脉络，显式记录决定变更、推翻旧口径与生效起止边界。
  2. **项目级文档与代码库挂载**：从单场临时文档自然升级为项目级本地文档目录与 Git 代码仓库，使会中查证与「问 Vera」同时引用会议原话、设计文档与代码文件行号，解答“我们这版到底能否做到/实现到哪”。

### 前两期必须守住的 3 条架构接缝

1. **统一证据锚点抽象**：记忆检索与资料索引返回的数据契约需保持来源解耦——让「转写片段（会议 + 时间/序号）」「文档条款（文件 + 页码/章节）」「代码位置（仓库 + 文件 + 行号）」未来能共享同一套前端引用渲染、原文跳转和版本失效判断机制。
2. **坚持单源授权与版本失效不变式**：无论扩到单场文档还是项目工作区，所有数据进出模型前必须经过“当前授权版本校验 + 来源文件/转写改动即自动失效 + 零静默外发”。
3. **轻量确定性本机索引**：在个人会议与单项目资料规模下，坚持基于确定性文本解析与 SQLite 索引解决定位问题，避免引入过早复杂化或膨胀桌面的重型向量数据库。

## System-Wide Impact

- **Interaction graph:** 移除 `quality_only` 隔离与默认开启 `v10` 后，`BusinessMemory` 的写入直接作用于 `Workbench` 总览接口与 `MeetingAsk` 检索召回层；全维度记忆锚点接入会同时影响在线「问 Vera」响应流水线与离线 `replay_memory_ask` 基准。
- **Error propagation:** 提炼失败、手动停止与重启中断均须止步于 `BusinessMemory` 状态机并显式暴露给前端，严禁让未校验通过的半成品草案流入问答锚点。
- **State lifecycle risks:** 旧数据库内若并存 `rev=3` 已发布记忆、`v10` 试用期 `quality_only` 数据及手动条目，在 Unit 2 默认化后容易出现展示重复或误删，必须通过明确迁移判定和手动条目保护测试兜底。
- **API surface parity:** 在线问答与离线配对回放必须使用一致的锚点检索、作用域约束与授权复核逻辑，防止线上表现与评测结论脱节。
- **Unchanged invariants:**
  - 会中实时问题检测与当前公网查证接口结构在 Phase 1 保持完全不变。
  - 所有发送给 LLM 的内容仍严格局限于当前已授权且通过原文校验的转写片段，记忆条目的自由文本绝不绕过授权直接充当伪造事实依据。

## Risks & Mitigation

| Risk | Likelihood | Impact | Mitigation |
| --- | --- | --- | --- |
| 同步 `origin/main` 与未提交 UI/队列改动合并产生样式或状态回归 | Med | Med | 在 Unit 1 先收敛工作树并完成桌面 P1 与前后端测试检查后再动业务代码 |
| `rule` / `verification` 锚点扩大召回后引发跨场噪音或稀释字面高命中结果 | Med | High | 记忆只做本地候选定位且严格绑定源会议作用域与授权门禁，并在 Unit 4 用 20+ 题对比验证零退步 |
| 放开 `quality_only` 与默认化 `v10` 后导致旧用户库出现数据状态混杂 | Med | Med | 先写覆盖手动/旧自动/试用三态并存的迁移特征测试，明确 `can_relearn` 识别与清理策略 |
| 「记忆」页删减过度造成用户找不到授权管理或纠错入口 | Low | Med | 保留审计面板核心四项能力（搜、按会看、一步纠错/遗忘/跳原话、队列与授权状态），并通过桌面端真实走查核对路径顺畅度 |

## Documentation / Operational Notes

- Phase 1 完成且通过本地 `.app` 验证后，需将脱敏配对评估报告落盘至 `docs/verification/`，供 PR 审查确认净收益门槛。
- 本地测试始终仅限工作目录内构建的独立测试 `.app`，正式签名、公证、替换系统应用或发版流程仍严格等待用户明确授权后再另行开启。

## Sources & References

- 既有阶段方案与基线验证：`docs/verification/2026-12-02-vera-memory-direct-pipeline-eval.md`、`docs/plans/2026-12-02-001-refactor-vera-memory-topic-pipeline-plan.md`
- 核心代码模块：`live_api.py`、`live/business_memory.py`、`live/memory_learning_quality.py`、`live/memory_read_model.py`、`live/meeting_ask.py`、`live/meeting_ask_evidence.py`、`live/workbench_runtime.py`、`static/workbench-memory.js`、`tools/replay_memory_ask.py`
- 原生端既有恢复与状态机制：`native/Sources/DesktopHost/DesktopHost.swift`
