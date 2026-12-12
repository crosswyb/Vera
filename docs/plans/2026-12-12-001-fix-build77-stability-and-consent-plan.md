# Vera Build 77 稳定性收敛与云端热词隐私隔离方案

* Author: crosswyb
* Status: Approved (EGM Goldfish Resolved)
* Date: 2026-12-12
* Branch: `fix/build77-stability-audit`
* Base Commit: `bd762b3` (`0.2.3 build 76`)
* Goldfish Review: `docs/plans/2026-12-12-001-goldfish-review-report.md`

## Overview

Vera（真实交互）是一款运行在 Apple Silicon Mac 上的桌面会议工作台，由三层组件构成：原生宿主与采音层（Swift `DesktopHost` 内嵌 `WKWebView` 与独立采音进程 `ZSJHAudioHelper` / `AudioCore`）、本机回环后端服务（Python Flask + SQLite `Workbench`，监听 `127.0.0.1` 随机端口并持久化会议转写、查证问题、会议纪要与业务记忆）以及单页前端工作台（React 19 + TypeScript，构建产物静态托管于 `static/app/workbench.js` 与 `static/app/workbench.css`）。前端通过 URL Hash（如 `#meeting/<id>?view=summary`）管理路由，并以自适应轮询（320ms / 1s / 5s）拉取 `/live/v2/meetings/<id>/snapshot` 同步单场会议状态。

在会议数据范围（`data_scope`）与权限模型上，Vera 区分正式会议（`data_scope="real"`，真实麦克风/系统采音或导入音频）与本地合成演示会议（`data_scope="synthetic"`，仅播放内置示例文本、禁止上传外部音频或读取私人记忆）。每场正式会议拥有独立的文字模型与联网查证授权（`permissions.model` / `permissions.search`），而全局设置包含三类词条来源：用户在语音设置页显式维护的本机常驻专名热词（`speech.custom_hotwords`）、面向已获文字模型授权（`permissions.model=True`）的输出与术语写法偏好规则（`memory_preferences` 中的 `alias`/`term` 规则）、以及具备独立总开关（`enabled`）与会中实时介入开关（`realtime`）的跨会议业务记忆库（`business_memory`），另有代码内置的公开通用技术词表（`COMMON_TECH_HOTWORDS`，如 `DeepSeek`、`Claude`、`CPT`）。

针对 `0.2.3 build 76` 的全链路复现审核暴露出 7 项影响结果可信度与隐私边界的缺陷：前端存在跨会议浏览器后退内容串台、纪要生成完成后正文停留在等待占位文本、长会议翻看历史发言被后台轮询重置游标导致重复与漏页、业务记忆学习暂停后恢复按钮卸载消失 4 类状态一致性问题；后端与授权弹窗存在未获实时记忆授权即将业务记忆专名及术语偏好同步至阿里云百炼云端语音热词表、以及 Mac 系统休眠发出的 `audio.gap` 控制事件未持久化进轮次断档记录导致休眠断档丢失 2 类边界问题；持续集成工作流则缺少前端依赖安装、类型检查与构建产物一致性校验。

本方案在不新增业务功能的前提下一次性收敛上述 7 项问题：将云端语音识别词表物理收敛为仅同步用户显式填写的本机常驻热词（`speech.custom_hotwords`），在上传确认框明确披露并纳入跨轮次重授权校验；在前端以当前路由 `activeMeetingId` 与文件版本指纹为锚点统一收口单场视图缓存与历史分页游标；补齐记忆学习暂停态与系统休眠断档持久化及唤醒后手动继续收听提醒；并在 GitHub Actions 中强制执行前端 TypeScript 类型检查、Vitest 回归测试与生产构建一致性门禁。

## The Problem

1. **浏览器历史导航切会引发跨会议内容串台（严重）**：`frontend/src/App.tsx` 存在两套不对称的路由更新路径。点击界面跳转调用 `navigateTo` 时手工清空了 `summaryContent`、`olderSegments` 等局部状态，但未同步隔离旧场次的 `snapshot`；通过浏览器后退/前进触发 `hashchange` 回调 `onHash` 时，既未清空上一场会议的 `summaryContent` 与 `olderSegments`，又因 `if (parsed.meetingTab !== 'transcript')` 判断漏重置默认标签页，导致甲会标题下直接展示乙会纪要正文，或将甲会已加载的 120 条历史发言混入乙会转写流。
2. **业务记忆与术语规则在未明确授权下进入云端语音词表（严重）**：当实时转写选用阿里云百炼（`dashscope`）且未预设固定 `vocabulary_id` 时，`SpeechWorkbench.speech_session`（`live/speech_workbench.py`）调用通用函数 `collect_speech_hotwords` 向百炼 `create_vocabulary` 接口同步热词。`collect_speech_hotwords`（`live/transcript_refiner.py`）仅检查 `business_memory` 的 `enabled` 开关，未校验 `realtime` 开关，也未区分本机离线引擎（`qwen_local`）与外部云端语音服务，致使 `realtime=False` 时用户手动录入的业务记忆专名、术语偏好规则（`memory_preferences`）、会议标题分词及 `COMMON_TECH_HOTWORDS` 均被发送至云端词表接口；同时，外发文字模型二次校对的 `extract_glossary_terms` 在读取 `business_memory` 时也未校验 `realtime` 开关；开会前的云端上传确认框仅告知上传音频源，未披露常驻热词同步行为，且会议中途修改常驻热词后继续收听不会触发重授权。
3. **会议纪要生成完成后页面持续停留于等待占位文本（日常使用）**：纪要生成期间打开「会议纪要」页，后端 `/files/summary` 返回状态文件 `03-会议纪要-状态.md`（内容为 `"AI 总结正在等待生成。"`），使前端 `summaryContent` 变为非 `null` 字符串。因 `App.tsx` 仅在 `summaryContent === null` 时触发加载，后续 `snapshot` 轮询检测到 `summary.state === 'completed'` 及 `base_files.summary.hash` 变更时不会重新拉取纪要文件，必须整页刷新才能看到正式纪要。
4. **长会议翻看历史转写重复加载且遗漏最早发言（日常使用）**：超过 120 条发言的会议中，点击「加载更早发言」会将分页游标 `nextBefore` 推进至更早的 `event_seq`；但下一次后台 `loadSnapshot` 轮询会无条件用快照尾部 120 条窗口的 `transcript_page.next_before` 覆盖 `nextBefore`，导致再次翻页重复请求同一批数据；加之 `olderSegments` 前插合并未做内部按 ID 去重，界面出现成倍重复发言且最早的片段无法抵达。
5. **暂停业务记忆学习后进度栏与「继续」按钮消失（日常使用）**：点击暂停排队中的学习任务后，后端 `BusinessMemory.control_learning` 将源任务状态保存为 `status="paused"` 并置 `learning_paused=True`；但 `MemorySettingsTab.tsx` 派生 `sourceJobs` 与 `activeSourceJob` 时白名单漏列 `'paused'`，导致 `derivedProgress` 变为 `null`，进度卡片、继续按钮及学习记录折叠区全部卸载，同时学习记录列表直接渲染未本地化的英文状态值。
6. **系统休眠中断事件漏落盘且 `release-build76.md` 表述失实（工程与产品交付）**：提交 `9d2b627` 的英文说明 `wake detection retry` 实为在 `detection_recovery.py` 中调用 `_notify_work()` 唤醒后台问题识别重试线程，`docs/release-build76.md` 将其误译为“系统唤醒检测重试并自动挂载休眠断档录音片段”。同时，Mac 休眠时 `AudioCore.swift` 发出控制流事件 `type="audio.gap", code="system_sleep", stream_id="control-<epoch>"` 并保存 `partial` 录音，但后端 `Workbench.audio` 仅将 `asr.*` 事件送入 `_apply_speech_event` 写入 `epoch['gaps']`，导致 `audio.gap` 未写入断档列表、`speech_gaps` 为空；此外 `DesktopHost.swift` 与 `format.ts` 缺少 `system_sleep` 中文映射，直接向界面暴露原始英文枚举 `system_sleep`，且唤醒后收尾完成时缺少明确的休眠暂停说明与手动继续收听入口。
7. **持续集成未执行前端类型检查与测试且脚本扫描路径失效（工程与产品交付）**：`.github/workflows/workbench-checks.yml` 未安装 `pnpm` 与 `frontend/node_modules`，`tests/test_workbench_frontend_contract.py` 在找不到 `pnpm` 时调用 `skipTest` 静默跳过前端 Vitest；`tools/verify_meeting_workbench.py` 仍在扫描已废弃的 `static/*.js`（匹配 0 个文件），未检查实际生产包 `static/app/workbench.js`。

## Goals

- **物理隔离云端语音热词边界并闭环知情同意**：云端 `dashscope` 实时转写仅在正式会议配置了 `speech.custom_hotwords` 时同步该常驻热词列表，绝不向云端语音词表同步业务记忆、术语偏好规则、会议标题分词或内置通用词表；在云端上传确认框明确披露同步的常驻热词数量，且会议中途新增或变更常驻热词后继续收听必须重新确认授权；外发文字模型二次校对（`extract_glossary_terms`）仅在 `business_memory.enabled` 且 `realtime=True` 时读取业务记忆条目。
- **单场会议前端状态按 `meetingId` 强隔离与版本化驱动**：无论通过侧边栏点击、资料库跨会跳转、`hashchange`、`popstate` 还是原生事件切换会议，均不发生跨会议纪要、转写、文件预览或搜索结果串台；纪要内容随 `summary` 状态与 `base_files.summary.hash` 变化自动防乱序重拉；历史分页游标与快照尾部轮询解耦、无缝衔接滑出尾部窗口的发言并按发言唯一键去重。
- **记忆学习暂停可恢复且状态全中文化**：`MemorySettingsTab` 将 `'paused'` 纳入活跃与历史学习任务展示，保留「继续」与「立即停止」控制项，并将学习记录状态全部映射为规范中文（含未知状态中文兜底）。
- **系统休眠断档可追溯且杜绝静默复录**：系统休眠、设备切换、缓冲溢出等 `audio.gap` 事件持久化写入 `epoch['gaps']` 并在 `_speech_gaps` 中关联已保存的 `partial`/`saved` 录音；补齐 `DesktopHost.swift` 与前端 `SPEECH_GAP_REASONS` 中文文案；系统唤醒后绝不自动静默开启采音，而是在进行中会议顶部展示明确的中断原因横幅与「继续收听」手动触发按钮；勘误 `docs/release-build76.md`。
- **补齐 CI 与本地离线验证门禁**：GitHub Actions 显式安装 `pnpm` 依赖并单次清晰执行 `typecheck`、Vitest（含新增跨状态回归用例）与 `vite build` 产物零漂移检查；`CI=true` 环境下禁止静默跳过前端契约校验；修复 `verify_meeting_workbench.py` 对 `static/app/*.js` 的语法检查。

## Non-Goals

- 不改变 `quality_only=True` 评测态记忆的既有隔离红线（自动学习产出的 `quality_only` 条目继续禁止进入任何实时转写热词或实时查证）。
- 不修改本机离线 `Qwen3-ASR`（`qwen_local`）的双通道声学精修时序、并发槽位或离线业务记忆热词偏置能力（本机离线处理不涉及数据出境，保持既有 `enabled=True` 即可为本机 `qwen_local` 提供非 `quality_only` 热词的契约）。
- 不实现 Mac 系统休眠唤醒后的自动后台恢复录音或自动弹窗打断。
- 不引入第三方前端路由或全局状态管理库（如 `react-router`、`zustand`、`redux`），也不在本次稳定性修复中重构 `App.tsx` 的顶栏与 16 个全局弹窗组件树层级。

## Critical User Journeys (CUJs)

### CUJ 1: 浏览器前进/后退与跨会定位零串台
- **Given** 甲会有 301 条发言且用户已加载过 1 页历史发言，乙会仅有 1 条发言且已生成会议纪要与查证材料。
- **When** 用户从甲会进入乙会并切换到「会议纪要」标签页，随后点击浏览器「后退」返回 `#meeting/<甲会ID>`，再点击「前进」回到乙会；或从「材料库」点击乙会某条查证问题跳转到会议内定位该问题。
- **Then** 返回甲会时标签页精确恢复为该历史条目的视图，绝不显示乙会纪要；前进到乙会时仅渲染乙会自身的 1 条发言，绝不混入甲会的 120 条历史发言；从材料库跳转进入会议时目标查证问题保持选中不被 `hashchange` 清空。

### CUJ 2: 云端实时转写仅同步常驻热词并闭环知情授权
- **Given** 用户开启了业务记忆（`enabled=True, realtime=False`），手动录入了 3 条业务记忆专名与 1 条术语写法偏好，同时在「语音转写」设置中配置了 2 个本机常驻热词（`custom_hotwords`），并将实时转写设为阿里云百炼（`dashscope`）。
- **When** 用户新建正式会议点击确认框启动收听；随后暂停收听，前往设置页新增第 3 个常驻热词，返回该会议点击「继续收听」。
- **Then** 首次确认框明确提示“同时同步已配置的 2 个常驻热词用于本场云端识别（不含业务记忆）”，后端向百炼 `create_vocabulary` 发送的词表仅包含这 2 个常驻热词（业务记忆、术语偏好、标题分词与内置技术词均不上传；若常驻热词为 0 个则不发起词表请求）；中途新增第 3 个常驻热词后点击「继续收听」时，前后端均判定授权范围已变化并重新弹出披露“3 个常驻热词”的确认框。

### CUJ 3: 纪要生成期间停留页面自动刷新正式正文
- **Given** 会议刚结束，后端正在生成 AI 纪要（`summary.state` 为 `pending` 或 `running`），用户提前切到「会议纪要」页看到 `"AI 总结正在等待生成。"`。
- **When** 后端完成纪要生成并将 `03-会议纪要.md` 落盘，下一轮 `snapshot` 轮询返回 `summary.state === 'completed'` 与新的 `base_files.summary.hash`。
- **Then** 前端自动重新拉取 `/files/summary` 并将正文更新为正式会议纪要，且不受在途旧请求乱序返回干扰，无需手动刷新页面。

### CUJ 4: 长会议跨轮询连续翻看最早历史发言且无滑动窗口断层
- **Given** 一场会议包含 301 条已确认发言，首次打开显示最新 120 条（第 182 至 301 条）。
- **When** 用户点击一次「加载更早发言」（加载第 62 至 181 条），期间后台 `snapshot` 持续自动同步（甚至在活跃会议中继续产生新发言），用户再次点击「加载更早发言」。
- **Then** 第二次翻页使用历史分页专属游标请求 `before=<第62条event_seq>`，成功加载最早的 61 条发言（第 1 至 61 条），滑出快照尾部 120 条窗口的中间片段也被无缝衔接保留，页面展示全部唯一发言无重复、无中间断层，「加载更早发言」按钮随之收起。

### CUJ 5: 记忆学习暂停后原地继续与休眠中断手动续录
- **Given** 场景 A 中某场已结束会议处于业务记忆学习排队/运行态；场景 B 中一场正式实时会议正在收听麦克风与电脑声音时 Mac 进入系统休眠。
- **When** 场景 A 用户点击「暂停」并刷新页面；场景 B Mac 休眠前主动停录封存 `partial` 录音，唤醒后用户查看该会议页面。
- **Then** 场景 A 页面保留学习状态卡片（显示“学习已暂停：<会议名>”）及可点击的「继续」「立即停止」按钮，学习记录显示中文状态“已暂停”；场景 B 页面顶部显示中文提示“系统休眠已暂停本轮收听，休眠前可用录音已自动保存；如需继续记录请手动开启新一轮收听。”与一键「继续收听」按钮，断档折叠栏列出系统休眠原因及「打开原录音」入口，且麦克风不会在未经点击时自动重开。

## Technical Plan (Architecture)

```mermaid
flowchart TD
  subgraph Frontend["React Workbench (App.tsx / MeetingView / MemorySettingsTab)"]
    Hash["Unified Route & Hash Sync (navigateTo + hashchange/popstate)"]
    ScopedState["Meeting-Scoped View State (keyed by activeMeetingId)"]
    Pager["Independent Older Transcript Cursor + Sliding-Tail Continuity"]
    SumCache["Versioned Summary Cache (keyed by meetingId + revisionKey + reqSeq)"]
    ConsentUI["CloudUploadConsentBox & SpeechConsentDialog (custom_hotwords scope)"]
    GapUI["Sleep/Device Interruption Banner (Manual Resume) + Localized Gaps"]
  end

  subgraph Backend["Local Python Workbench (127.0.0.1)"]
    CloudVocab["SpeechWorkbench._collect_hotwords (custom_hotwords ONLY + scope check)"]
    LocalHotwords["collect_speech_hotwords (qwen_local offline + realtime-gated LLM refiner)"]
    GapStore["Workbench.audio & SpeechWorkbench._speech_gaps (asr.gap + audio.gap -> recording_id)"]
  end

  subgraph Native["Swift DesktopHost & AudioCore"]
    SleepObs["NSWorkspace.willSleepNotification -> audio.gap(system_sleep) + partial CAF"]
    HostMsg["DesktopHost Localized captureProblem & Stopped Interruption State"]
  end

  Hash --> ScopedState
  ScopedState --> Pager
  ScopedState --> SumCache
  ConsentUI --> CloudVocab
  SleepObs --> HostMsg
  SleepObs --> GapStore
  GapStore --> GapUI
```

### 核心架构边界

1. **三层热词与术语数据流物理分级**：
   - **云端语音识别层（`SpeechWorkbench._collect_hotwords` -> `DashScopeVocabularySync`）**：仅在 `data_scope == "real"` 且未配置固定 `vocabulary_id` 时读取 `provider_settings.current.speech.custom_hotwords`。列表非空时同步至云端词表并纳入 `speech_authorization` 授权范围校验；为空时零词表请求。
   - **外发文字模型二次校对层（`extract_glossary_terms` -> `Workbench.refiner_work`）**：仅在会议已开启 `permissions.model`（允许将转写发往文字模型）的前提下运行。可读取 `custom_hotwords`、面向文字模型的 `memory_preferences`（`alias`/`term` 规则）、已随转写外发的会议标题词及 `COMMON_TECH_HOTWORDS`，但读取 `business_memory` 时必须同时满足 `config.get("enabled")` 与 `config.get("realtime")`（且排除 `quality_only`）。
   - **本机离线语音识别层（`collect_speech_hotwords` -> `qwen_local`）**：音频与热词全程留在本机进程内存，保持 `config.get("enabled")` 且非 `quality_only` 即可为 `Qwen3-ASR` 提供热词偏置。
2. **前端单场会议状态归属与滑动窗口连续性模型**：
   - 将 `App.tsx` 顶层跨组件共享的单场会议缓存（`snapshot`、`olderPage`、`summaryCache`、`filePreview`、`meetingSearch`）统一封装为携带 `meetingId` 的结构化对象，渲染期通过 `state?.meetingId === activeMeetingId` 同步派生，切会同一渲染帧旧场次数据立即失效。
   - 历史分页游标由 `olderPage` 独立持有，不被 `loadSnapshot` 的尾部窗口游标覆写；当处于历史翻页态且新快照到达时，自动将上一帧快照尾部滑出的发言并入 `olderPage.segments` 并响应 `transcript_page.changes` 修订，杜绝长会议进行中阅读历史时的中间断层。
3. **原生采音控制断档（`audio.gap`）持久化与单会话中断状态机**：
   - `Workbench.audio` 接收 `audio.gap` 时，对 `stream_id="control-<epoch>"` 控制流事件扇出至 `epoch['sources']`，以精确四键结构 `{'source', 'start_ms', 'end_ms', 'code'}` 去重写入 `epoch['gaps']`，由 `SpeechWorkbench._speech_gaps` 动态关联 `audio.gap` / `audio.error` 详情与 `(epoch, source)` 对应的 `saved`/`partial` 录音 `recording_id`。
   - `m["capture"]["interrupted_code"]` 遵循显式状态机：收到非空 `code` 的 `audio.gap` 时置位；同轮次后续 `audio.stopped` / `audio.status(stopped)` 整包更新 `m["capture"]` 时透传保留；在新一轮 `MeetingArchive.start_recording`、收到 `audio.ready` / `audio.status(running|listening|recording)`、结束会议 `control('end')` 或应用重启 `recover()` 时确定性清除。

## Alternatives Considered

1. **云端语音热词同步策略：按 `realtime=True` 动态附带业务记忆专名**
   - *优点*：未手动沉淀常驻热词时，开启实时记忆即可让云端百炼获得历史业务术语偏置。
   - *缺点*：业务记忆授权原本面向用户选定的文字模型服务商，跨通道复用到另一家云端语音服务商的持久化词表接口会使授权矩阵高度耦合，用户难以预期具体上传的词条集合。
   - *取舍结论*：不采用。云端语音词表严格限制为仅同步用户显式维护的 `speech.custom_hotwords`（配合记忆页已有的“一键沉淀到常驻热词”显式操作），实现清晰的物理边界与最小惊讶原则。
2. **系统休眠唤醒恢复策略：监听 `NSWorkspace.didWakeNotification` 自动重启采音或全局弹窗**
   - *优点*：短暂合盖休眠后无需点击即可无缝续录。
   - *缺点*：用户合盖离开会议室到私密场所开盖时，后台自动重开麦克风或云端音频上传存在严重的静默采音隐私风险；非会议场景下自动弹出模态窗口也会造成强打扰。
   - *取舍结论*：不采用。休眠前安全封存 `partial` 录音并持久化 `system_sleep` 断档，唤醒后仅在当前进行中会议页面顶部展示醒目的状态横幅与手动「继续收听」入口。
3. **前端切会隔离方式：仅在 `onHash` 补写 `setState(null)` vs 抽离 `<MeetingWorkspace key={activeMeetingId}>` 子树重挂载 vs `meetingId` 结构化状态围栏**
   - *仅在 `onHash` 补写重置*：无法消除异步 `loadSnapshot` 在途期间旧 `snapshot` 与新 `activeMeetingId` 同帧错位渲染的竞态，且每次新增状态易漏改。
   - *抽离 `<MeetingWorkspace key={activeMeetingId}>` 重挂载*：React 原生 `key` 边界虽适合纯局部状态，但当前 `TopBar`（位于 `<main>` 之外）与 16 个顶层弹窗直接消费 `activeSnapshot`、`meetingSearchResult` 及问题/原话定位回调，若仅给 `<MeetingView>` 加 `key` 仍无法隔离顶栏与弹窗状态，全量搬迁顶栏与 16 个弹窗则超出稳定性修复的最小改动边界。
   - *取舍结论*：采用携带 `meetingId` 的结构化状态围栏配合统一路由同步函数，在保持现有组件树稳定的前提下从数据结构上根除跨场次串台。
4. **纪要完成自动刷新策略：依赖 HTTP ETag 轮询 `/files/summary` vs 基于快照摘要版本键按需重拉**
   - *定时轮询 `/files/summary`*：在停留纪要页期间增加额外高频文件读取请求。
   - *取舍结论*：直接复用已有 `/snapshot` 轮询返回的 `summary.state`、`summary.generation` 与 `base_files.summary.hash/path` 合成确定性 `revisionKey`，仅在版本键变化时单次请求 `/files/summary`。
5. **CI 构建产物策略：CI 构建期动态生成前端包而不入库 vs 源码与 `static/app/*` 同库提交并校验零漂移**
   - *仅在 CI 动态构建*：本地纯 Python 开发或直接运行 `live_api.py` / 原生宿主测试脚本将缺少开箱即用的静态前端资源。
   - *取舍结论*：保持 `static/app/*` 随前端源码同步构建入库，并在 CI 中通过 `pnpm --dir frontend run build && git diff --exit-code -- static/app` 强制阻断源码与产物脱节，同时通过环境变量避免 Python 契约测试重复拉起第二遍 Vitest。

## Risks and Mitigations

- **云端授权签名与存量授权记录兼容性风险**：修改 `SpeechUploadScope.signature` 可能改变 0 热词场景的既有签名；旧会议记录的 `speech_authorization` 不含 `custom_hotwords` 字段。缓解措施：前端仅在 `customHotwordCount > 0` 时向 `signature` 注入 `customHotwords` 字段；后端校验 `scope.get('custom_hotwords', []) == current_cloud_hotwords`，存量 0 热词记录默认匹配 `[]` 无缝兼容，一旦新增常驻热词则安全触发 409 与前端重授权弹窗。
- **控制流 `audio.gap` 音源归属与持久化字段契约风险**：`AudioCore.controlEvent` 固定携带 `source=.system`，且既有测试严格断言 `epoch['gaps']` 元素键集合等于 `{'source', 'start_ms', 'end_ms', 'code'}`。缓解措施：后端识别 `control-<epoch>` 控制流事件后按 `epoch['sources']` 扇出写入严格四键字典，诊断详情与 `recording_id` 全部在 `_speech_gaps` 查询期动态拼装。
- **同会议异步纪要慢响应乱序与失败死循环风险**：`pending` 状态的慢请求晚于 `completed` 快请求返回会覆盖正式正文；请求异常若不写入当前版本键缓存会导致 `useEffect` 无限重试。缓解措施：引入单调递增 `summaryReqSeqRef` 丢弃过期响应，并在 `catch` 分支写入当前 `(meetingId, revisionKey)` 的空内容缓存。
- **SQLite 事务内外部词表同步耗时与降级边界**：`speech_session` 在配置了常驻热词的首次百炼实时会话中会调用 `DashScopeVocabularySync.sync`（连接 2s / 读取 3s 超时，同词表指纹进程内缓存 1 小时，网络异常时安全降级为空 `vocabulary_id` 不阻断主转写链路）；0 常驻热词时完全跳过网络调用。
- **CI 构建确定性风险**：`git diff --exit-code -- static/app` 要求 CI 与本地使用锁定的 `pnpm-lock.yaml`（`--frozen-lockfile`）与 Node 22 / pnpm 10 环境，确保 Vite 打包输出一致。

## Detailed Implementation Plan

### Target Files to Create or Modify

| 操作 | 仓库相对路径 | 所属单元 | 变更职责摘要 |
| :--- | :--- | :--- | :--- |
| Modify | `live/transcript_refiner.py` | `U1` | 为 `collect_speech_hotwords` 增加 `require_realtime_memory: bool = False`；`extract_glossary_terms` 传入 `require_realtime_memory=True` 校验业务记忆 `realtime` 开关 |
| Modify | `live/speech_workbench.py` | `U1`, `U4` | `_collect_hotwords` 收敛为仅读取正式会议 `speech.custom_hotwords`；`speech_authorize` 与 `_configured_speech` 绑定校验 `custom_hotwords`；`_speech_gaps` 兼容 `audio.gap` / `audio.error` 并关联 `recording_id` |
| Modify | `frontend/src/lib/types.ts` | `U1`, `U2`, `U4` | 为 `ServiceSettingsResponse` 补充 `vocabulary_id?: string`；为 `SpeechAuthorizationInfo` 补充 `state` 与 `custom_hotwords`；为 `MeetingRecord` 补充 `base_files` 与 `capture` |
| Modify | `frontend/src/lib/speechConsent.ts` | `U1` | `SpeechUploadScope` 增加 `customHotwords`、`customHotwordCount` 与 `hotwordDisclosure`，生成常驻热词同步披露与签名锚点 |
| Modify | `frontend/src/components/dialogs/MeetingDialogs.tsx` | `U1` | 在 `CloudUploadConsentBox` 与 `SpeechConsentDialog` 渲染常驻热词同步披露提示 |
| Modify | `frontend/src/components/settings/AudioSettingsTab.tsx` | `U1` | 更新常驻热词说明文案，明确云端实时识别仅同步此处词条且不上传业务记忆 |
| Modify | `frontend/src/App.tsx` | `U1`, `U2` | `handleStartListening` 校验 `state === 'authorized'` 及 `custom_hotwords` 变更重授权；以 `meetingId` 封装单场缓存状态；统一路由同步；版本键+请求序号驱动纪要刷新；独立历史翻页游标并衔接滑动窗口去重 |
| Modify | `frontend/src/components/settings/MemorySettingsTab.tsx` | `U3` | 活跃与历史源任务纳入 `'paused'`；暂停态保留进度卡片与「继续」「立即停止」按钮；学习记录状态全中文化并设中文兜底 |
| Modify | `live/workbench.py` | `U4` | `Workbench.audio` 将 `audio.gap` 按控制流/单轨去重写入 `epoch['gaps']`，并按确定性状态机维护 `m['capture']['interrupted_code']` |
| Modify | `live/meeting_archive.py` | `U4` | `start_recording` 开启新一轮采音时清除上一轮遗留的 `m['capture']['interrupted_code']` |
| Modify | `native/Sources/DesktopHost/DesktopHost.swift` | `U4` | 补齐 `system_sleep`、`capture_overflow`、`recording_failed` 中文错误提示并移除未知错误码原始英文拼接 |
| Modify | `frontend/src/lib/format.ts` | `U4` | 在 `SPEECH_GAP_REASONS` 中补齐系统休眠与设备采集相关断档中文映射 |
| Modify | `frontend/src/components/meeting/MeetingView.tsx` | `U1`, `U4` | 兼容 `speechAuth.state === 'authorized'` 提示栏；为休眠/设备切换暂停的进行中实时会议渲染顶部中文恢复横幅与手动「继续收听」入口 |
| Modify | `docs/release-build76.md` | `U4` | 勘误误译的“系统唤醒检测重试”表述，如实描述后台问题识别补偿唤醒与断档原录音挂载 |
| Modify | `.github/workflows/workbench-checks.yml` | `U5` | 接入 `pnpm/action-setup@v4`，执行 `install --frozen-lockfile`、`typecheck`、`test` 与 `build` 零漂移检查，并以 `CI=true` + `VERA_SKIP_VITEST_SUBPROCESS=1` 运行后端与原生门禁 |
| Modify | `tools/verify_meeting_workbench.py` | `U5` | 将 JS 语法检查扫描路径从 `static/*.js` 更新为 `static/app/*.js` |
| Modify | `tests/test_workbench_frontend_contract.py` | `U5` | 支持 `VERA_SKIP_VITEST_SUBPROCESS=1` 避免 CI 重复跑 Vitest；未设置跳过且 `CI=true` 时缺少前端环境直接断言失败 |
| Modify | `tests/test_build70_eval_fixes.py` | `U1` | 将本机冷启动热词断言对齐至 `collect_speech_hotwords`，并断言空常驻热词下云端 `wb._collect_hotwords` 返回 `[]` |
| Modify | `tests/test_speech_sessions.py` | `U1`, `U4` | 新增云端百炼仅同步 `custom_hotwords`、中途改热词强制重授权、以及 `audio.gap(system_sleep)` 落盘挂载 `partial` 录音回归测试 |
| Modify | `tests/test_realtime_pipeline_m2.py` | `U1` | 新增正式会议 `extract_glossary_terms` 对 `business_memory.realtime` 开关的隔离契约测试 |
| Modify | `frontend/src/__tests__/workbench.test.ts` | `U1` | 新增 `computeSpeechUploadScope` 对常驻热词同步披露与签名变更检测的单测 |
| Modify | `frontend/src/__tests__/components.test.tsx` | `U1`, `U2`, `U3`, `U4` | 新增跨会 `hashchange` 零串台、材料库跨会定位问题、纪要 `pending -> completed` 自动刷新、301 条长会议跨轮询与滑动窗口连续翻页、记忆学习暂停恢复及休眠中断横幅回归测试 |
| Modify | `static/app/workbench.js` | `U1`–`U4` | `pnpm --dir frontend run build` 生成的前端生产 JS 包 |
| Modify | `static/app/workbench.css` | `U1`–`U4` | `pnpm --dir frontend run build` 生成的前端生产 CSS 包 |

### Bounded Implementation Units

#### `U1`: 云端语音热词物理隔离、跨轮次授权绑定与上传知情披露
- **范围与不变量**：
  1. `live/speech_workbench.py`：
     - 新增辅助方法 `_cloud_hotwords_for_scope(self, settings, provider, kind)`：仅当 `provider == 'dashscope' and kind == 'live' and not settings.speech.providers.dashscope.vocabulary_id` 时返回 `list(settings.speech.custom_hotwords)`，其余情况返回 `[]`。
     - 将 `_collect_hotwords(self, db, meeting)` 收敛为：当 `meeting.get("data_scope") == "real"` 且 `getattr(self, "provider_settings", None) is not None` 时返回 `self._cloud_hotwords_for_scope(self.provider_settings.current, 'dashscope', 'live')`，否则返回 `[]`。
     - 在 `speech_authorize` 中将 `'custom_hotwords': self._cloud_hotwords_for_scope(settings, value.provider, kind)` 写入 `scope` 并纳入幂等比对键元组 `('state', 'provider', 'kind', 'destination', 'sources', 'custom_hotwords')`；在 `_configured_speech` 中增加 `scope.get('custom_hotwords', []) == self._cloud_hotwords_for_scope(settings, provider, kind)` 校验，不匹配时抛出 409 `'请主持人确认本场音频上传服务和音源'`。
  2. `live/transcript_refiner.py`：
     - `collect_speech_hotwords(wb, db, meeting, *, limit=40, max_bytes=400, require_realtime_memory=False)` 读取 `wb.business_memory` 时，条件收紧为 `if config.get("enabled") and (not require_realtime_memory or config.get("realtime")):`；`extract_glossary_terms(wb, db, meeting)` 显式传入 `require_realtime_memory=True`；所有本机 `qwen_local` 调用点保持默认 `require_realtime_memory=False`。
  3. `frontend/src/lib/types.ts`、`speechConsent.ts`、`MeetingDialogs.tsx`、`AudioSettingsTab.tsx`、`App.tsx`、`MeetingView.tsx`：
     - 在 `types.ts` 补齐 `vocabulary_id?: string`、`SpeechAuthorizationInfo.state` 与 `SpeechAuthorizationInfo.custom_hotwords`。
     - `SpeechUploadScope` 新增 `customHotwords: string[]`、`customHotwordCount: number` 与 `hotwordDisclosure: string`。当 `provider === 'dashscope' && kind === 'live' && !speech?.providers?.dashscope?.vocabulary_id` 时提取 `custom_hotwords`，非空时生成 `hotwordDisclosure = \`同时同步已配置的 \${customHotwordCount} 个常驻热词用于本场云端识别（不含业务记忆）。\`` 并在 `signature` JSON 中附加 `customHotwords: customHotwordCount`（为 0 时不附加该键以兼容既有签名单测）。
     - 在 `CloudUploadConsentBox` 与 `SpeechConsentDialog` 渲染非空 `scope.hotwordDisclosure`；更新 `AudioSettingsTab.tsx` 常驻热词说明文案。
     - 在 `App.tsx` 的 `handleStartListening`（及 `handleContinueImport`、`MeetingView.tsx` 授权状态条）中统一用 `const isSpeechAuthorized = speechAuth?.state === 'authorized' || Boolean(speechAuth?.authorized && !speechAuth?.revoked)` 判断授权有效态，并在 `handleStartListening` 中同时校验 `speechAuth?.provider === scope.provider`、`(!scope.destination || !speechAuth?.destination || speechAuth.destination === scope.destination)`、音源覆盖以及 `JSON.stringify(speechAuth?.custom_hotwords ?? []) === JSON.stringify(scope.customHotwords)`。
  4. `tests/test_build70_eval_fixes.py`：将本机冷启动热词断言更新为调用 `collect_speech_hotwords(wb, db, meeting)`，并断言空 `custom_hotwords` 下 `wb._collect_hotwords(db, meeting) == []`。
- **测试场景**：
  - 正式会议开启 `business_memory (enabled=True, realtime=False)` 并配置业务记忆 `SecretProjA`、偏好规则 `SecretTermB`、标题 `"机密项目C评审"`：`custom_hotwords = ()` 时 `DashScopeVocabularySync.sync` 零调用；`custom_hotwords = ("海若", "Vera")` 时仅上传 `["Vera", "海若"]`；中途修改 `custom_hotwords = ("海若", "Vera", "新专名")` 后未重授权直接开启下一轮 `recordings` 返回 HTTP 409，重调 `speech-authorization` 后放行。
  - `extract_glossary_terms` 在正式会议 `realtime=False` 时不含 `SecretProjA`、`realtime=True` 时包含 `SecretProjA`；本机 `qwen_local` 在 `enabled=True, realtime=False` 时继续获得 `SecretProjA`。

#### `U2`: `App.tsx` 单场会议视图状态隔离、纪要版本驱动刷新与历史翻页连续性修复
- **范围与不变量**：
  1. **快照与附属缓存按 `meetingId` 强隔离**：
     - 派生 `activeSnapshot = snapshot?.meeting.id === activeMeetingId ? snapshot : null`，所有向 `TopBar`、`MeetingView`、轮询加速与全部弹窗传递的当前会议数据均读取 `activeSnapshot`。
     - 将文件预览与本场搜索结果分别封装为 `filePreview: { meetingId: string; kind: 'transcript' | 'summary'; content: string | null } | null` 与 `meetingSearch: { meetingId: string; result: MeetingSearchResult } | null`，仅当 `meetingId === activeMeetingId` 时向子组件暴露。
  2. **版本键 + 单调请求序号驱动纪要自动刷新**：
     - 状态改为 `summaryCache: { meetingId: string; revisionKey: string; content: string } | null` 与 `summaryReqSeqRef = useRef(0)`。
     - `computeSummaryRevisionKey(meeting)` 拼接 `${meeting.summary?.state || meeting.summary_state || ''}:${meeting.summary?.generation ?? ''}:${meeting.base_files?.summary?.hash || ''}:${meeting.base_files?.summary?.path || ''}`（`activeSnapshot` 未就绪时为 `'pending-snapshot'`）。
     - 当 `route === 'meeting' && meetingTab === 'summary' && activeMeetingId` 且 `(!summaryCache || summaryCache.meetingId !== activeMeetingId || summaryCache.revisionKey !== currentSummaryRevisionKey)` 时调用 `loadSummaryMarkdown(activeMeetingId, currentSummaryRevisionKey)`：内部递增 `seq = ++summaryReqSeqRef.current`，成功或 `catch` 失败时均仅在 `summaryReqSeqRef.current === seq && activeMeetingIdRef.current === targetMid` 成立时写入 `{ meetingId: targetMid, revisionKey, content }`（`catch` 写入 `content: ''` 避免死循环）。`SummaryRevisionDialog.onSaved` 仅调用 `setSummaryCache(null)` 与 `void loadSnapshot(activeMeetingId, false)`，不再重复并发调用 `loadSummaryMarkdown`。
  3. **独立历史分页游标、去重与滑动窗口无缝衔接**：
     - 状态改为 `olderPage: { meetingId: string; segments: TranscriptSegment[]; nextBefore: number | null; hasMore: boolean; revisionEpoch: number } | null`。
     - `loadSnapshot` 不再覆写历史分页游标；当收到同一会议的新快照 `data` 且当前存在 `olderPage?.meetingId === mid` 时，将上一帧 `prevSnapshot`（同会议）中不在新 `data.segments` 内的已确认发言自动并入 `olderPage.segments`（消除活跃长会议超过 120 条新发言滑出尾部窗口造成的中间断层），并同步更新同 ID 片段的最新修订文本。
     - 点击 `onLoadOlderSegments` 时以 `effectiveNextBefore = activeOlderPage ? activeOlderPage.nextBefore : (activeSnapshot?.transcript_page?.next_before ?? null)` 请求 `/segments?before=...`，按 `seg.segment_id || seg.id` 保序去重（同 ID 保留更高 `revision`），在 `visibleSegments` 中同样以 `activeSnapshot.segments` 最新修订覆盖同 ID 片段且零重复。
  4. **统一路由更新契约**：
     - 提取 `applyParsedRoute(parsed)` 绑定至 `hashchange` 与 `popstate`。当 `parsed.route === 'meeting'` 时无条件同步 `setMeetingTab(parsed.meetingTab)`、`setDetailTab(parsed.detailTab)`、`setSelectedQuestionId(parsed.questionId)`；仅当 `parsed.meetingId !== activeMeetingIdRef.current` 时更新 `activeMeetingIdRef.current = parsed.meetingId` 并重置 `followLatest(true)`、`focusedSegmentId(null)`、`olderPage(null)`、`filePreview(null)`、`meetingSearch(null)`、`fullSearchOpen(false)`、`meetingSearchOpen(false)`。
     - `navigateTo(nextRoute, idOrSub, opts?: { skipSwitchCheck?: boolean; questionId?: string | null; meetingTab?: MeetingTabKey; preserveScrollFocus?: boolean })` 在跳转会议时同步更新 `activeMeetingIdRef.current = idOrSub`，按 `opts` 设置初始 `meetingTab` / `selectedQuestionId`（当 `!opts?.preserveScrollFocus` 时重置滚动焦点），并将 `?view=` / `?question=` 一并写入 `window.location.hash`；`MaterialsView.onOpenInMeeting` 改为调用 `navigateTo('meeting', mid, { questionId: qid })`；会议内 `onMeetingTabChange(tab)` 使用 `window.history.replaceState` 同步当前历史栈 URL 的 `?view=` 参数。
- **测试场景**：
  - 跨会议 `hashchange` 后退/前进零串台，以及从 `MaterialsView` 点击打开某场会议特定查证问题后 `selectedQuestionId` 保持选中。
  - 纪要页 `pending`（等待占位文本）轮询变为 `completed`（新 hash）时自动刷新为正式纪要正文。
  - 301 条长会议跨后台快照轮询连续两次加载更早发言抵达第 1 条且总计 301 条零重复，以及活跃会议尾部窗口滑动时中间发言零断层。

#### `U3`: `MemorySettingsTab.tsx` 暂停学习状态恢复与状态枚举本地化
- **范围与不变量**：
  1. `sourceJobs` 状态过滤列表加入 `'paused'`；`activeSourceJob` 在无 `running`/`processing`/`queued` 任务时回退匹配 `'paused'`（或 `snap?.learning_paused` 下的排队项）。
  2. 当任务处于暂停态时，`derivedProgress` 输出 `{ active: true, paused: true, interrupted: false, phase: '已暂停', message: \`学习已暂停：\${activeSourceJob.title}\`, ... }`，保留进度卡片与「继续」（`resume`）、「立即停止」（`stop`）按钮；既有轮询 `useEffect` 已含 `!derivedProgress.paused` 守卫，暂停期间不会空转轮询。
  3. 新增 `LEARNING_JOB_STATUS_LABELS` 中文映射表，未知非空状态统一兜底为 `'处理中'`，杜绝渲染原始英文枚举。
- **测试场景**：
  - 点击「暂停」并模拟重挂载刷新后，“学习已暂停：<会议名>”、「继续」、「立即停止」与学习记录中的“已暂停”始终可见，点击「继续」发送 `action: 'resume'` 恢复学习。

#### `U4`: 系统休眠断档持久化、中文提示、手动续录横幅与版本说明勘误
- **范围与不变量**：
  1. `live/workbench.py` 与 `live/meeting_archive.py`：
     - `Workbench.audio` 处理 `value.type == "audio.gap"` 且 `epoch is not None` 时：控制流 `stream_id == "control-" + value.capture_epoch` 展开至 `list(epoch.get("sources") or ())`，单轨事件取 `[value.source]`，去重追加四键字典 `{"source": src, "start_ms": value.audio_start_ms, "end_ms": value.audio_end_ms, "code": value.code}` 至 `epoch["gaps"]` 及 `m["transcription"][src]["gaps"]`。
     - 覆写 `m["capture"]` 前先读取 `prev_interrupted = (m.get("capture") or {}).get("interrupted_code")`：若 `value.type == "audio.gap" and value.code` 则 `next_interrupted = value.code`；若 `value.type == "audio.ready"` 或 `(value.type == "audio.status" and (value.state or value.status) in {"running", "listening", "recording"})` 则 `next_interrupted = None`；其余事件保留 `prev_interrupted`。当 `next_interrupted` 非空时写入 `m["capture"]["interrupted_code"] = next_interrupted`。同时在 `MeetingArchive.start_recording` 中执行 `if isinstance(m.get("capture"), dict): m["capture"].pop("interrupted_code", None)`。
  2. `live/speech_workbench.py`：
     - `_speech_gaps` 事件 SQL 纳入 `'audio.error'` 与 `'audio.gap'`；对 `control-<epoch>` 事件扇出至该轮次所有已登记 `(capture_epoch, src)` 绑定，填充诊断原因并通过既有 `recording_by_binding` 自动关联 `saved` 或 `partial` 录音 `recording_id`。
  3. `native/Sources/DesktopHost/DesktopHost.swift`：
     - 为 `system_sleep`、`capture_overflow`、`recording_failed` 补齐规范中文提示，未知错误码兜底改为纯中文提示，彻底移除 `(\(code))` 原始英文暴露。
  4. `frontend/src/lib/format.ts` 与 `frontend/src/components/meeting/MeetingView.tsx`：
     - `SPEECH_GAP_REASONS` 补齐 `system_sleep`、`device_changed`、`capture_overflow`、`capture_failed`、`recording_failed` 中文原因。
     - `MeetingView.tsx` 定义精确横幅文案表 `CAPTURE_INTERRUPTED_BANNERS`：
       - `system_sleep`: `'系统休眠已暂停本轮收听，休眠前可用录音已自动保存；如需继续记录请手动开启新一轮收听。'`
       - `device_changed`: `'音频输入或输出设备发生变化，本轮收听已自动暂停并保存前段录音；确认音源后可点击「继续收听」。'`
       - `capture_overflow`: `'音频采集缓冲积压导致本轮收听中断，前段可用录音已保存；请点击「继续收听」开启新一轮记录。'`
     - 当 `!isAudioFileMeeting && !isEnded && !isSynthetic && !isListeningThis && !isStartingThis && !showLiveNativeError` 且 `interruptedBannerText` 存在时，渲染 `id="capture-interrupted-banner"` 提醒横幅与右侧「继续收听」按钮；顶栏 `startButtonLabel` 在 `isStartingThis`、`needsAppleSetup`、`needsQwenSetup` 均不成立的最终默认分支中，若有 `interruptedBannerText` 则显示 `'继续收听'`，否则显示 `'开始收听'`。
  5. `docs/release-build76.md`：修正误译的“系统唤醒检测重试”描述。
- **测试场景**：
  - 后端单测覆盖纯麦克风单轨与双轨会议收到 `control-run-1` 的 `audio.gap(system_sleep)` + `partial` 录音 + `audio.status(stopped)` + `capture/finish`：验证 `state == 'with_gaps'`、`stored_gap` 严格四键、`speech_gaps` 关联 `recording_id`、`capture.interrupted_code == 'system_sleep'`，且 `start_recording('run-2')` 后 `interrupted_code` 清除。
  - 前端组件测试验证 `interrupted_code = 'system_sleep'` 时展示中文恢复横幅与「继续收听」按钮、零英文错误码泄漏、且不自动调用 `onStartListening`。

#### `U5`: CI 前端全门禁接入与离线校验脚本修复
- **范围与不变量**：
  1. `.github/workflows/workbench-checks.yml`：接入 `pnpm/action-setup@v4`（`version: 10`）与 Node 22 pnpm 缓存；依次运行 `pnpm --dir frontend install --frozen-lockfile`、`pnpm --dir frontend run typecheck`、`pnpm --dir frontend test`、`pnpm --dir frontend run build` 及 `git diff --exit-code -- static/app`；随后以 `CI=true VERA_SKIP_VITEST_SUBPROCESS=1` 运行 `python tools/verify_meeting_workbench.py --native`，消除 Vitest 重复执行。
  2. `tests/test_workbench_frontend_contract.py`：当 `os.environ.get("VERA_SKIP_VITEST_SUBPROCESS") == "1"` 时直接返回避免 CI 重复执行；未设置该变量且 `CI=true` 时，若缺少 `pnpm` 或 `frontend/node_modules` 直接 `self.fail(...)` 阻断静默跳过。
  3. `tools/verify_meeting_workbench.py`：将 JS 语法扫描目标从 `(ROOT / "static").glob("*.js")` 更新为 `(ROOT / "static/app").glob("*.js")`。

### Verification Plan

1. **前端类型、单测与生产包同步**：执行 `pnpm --dir frontend run typecheck`、`pnpm --dir frontend test`、`pnpm --dir frontend run build`，并确认 `git diff --exit-code -- static/app` 在构建后无未暂存漂移。
2. **后端、契约与原生全量回归**：使用仓库 Python 3.12 虚拟环境（`.venv-live/bin/python`）执行 `CI=true python tools/verify_meeting_workbench.py --native` 与隐私门禁 `python tools/release_privacy.py --source-root . --git-ref HEAD`。
3. **本机隔离测试包与桌面自动化实测**：在当前特性分支工作树内构建测试版 `Vera.app`，绑定独立临时测试目录启动，通过桌面 UI 自动化驱动逐项实测跨会议历史导航、长会议连续翻页、纪要完成自动刷新、记忆学习暂停恢复、云端常驻热词知情披露框及休眠中断手动续录横幅；全部通过后沉淀 `docs/solutions/` 复盘笔记，并将测试版 `Vera.app` 保持在前台运行供用户直接试用验收。
