# EGM Goldfish Review Report: Build 77 稳定性收敛与云端热词隐私隔离方案

* Target Document: `docs/plans/2026-12-12-001-fix-build77-stability-and-consent-plan.md`
* Reviewers: `egm-comprehension`, `egm-zoom-out`, `egm-design`, `egm-implementation-readiness`, `egm-codebase-details` (Zero-Context Subagents via `agy v1.5.28`)
* Status: resolved
* Date: 2026-12-12

## 1. Comprehension Check (Verbatim Paraphrases)

### What this proposes

本方案针对 Vera `0.2.3 build 76` 复现出的 7 项稳定性、隐私边界与工程门禁缺陷进行一次性收敛（不新增业务功能）。具体包括：将阿里云百炼云端实时转写的热词同步物理隔离为仅上传用户显式配置的常驻热词（`speech.custom_hotwords`）并在上传确认框中明确披露，同时收紧外发文字模型二次校对对业务记忆的 `realtime` 开关校验；在前端 `App.tsx` 中以 `meetingId` 和摘要版本指纹封装单场会议视图缓存、隔离历史分页游标并统一路由切换逻辑，根治跨会议串台、纪要停留占位文本与长会议翻页重复/漏页问题；修复业务记忆暂停态在设置页卸载消失及英文状态泄漏的问题；将 Mac 系统休眠等 `audio.gap` 控制事件持久化进断档记录并关联 `partial` 录音，在原生与前端补齐中文提示及唤醒后手动「继续收听」横幅（不自动静默复录），并勘误 `release-build76.md`；最后在 GitHub Actions 与本地校验脚本中补齐前端依赖安装、类型检查、Vitest 回归与构建产物一致性门禁。

### How the existing system works, per this document

Vera 是一款运行在 Apple Silicon Mac 上的桌面会议工作台，由三层组成：原生宿主与采音层（Swift `DesktopHost` 内嵌 `WKWebView` 及独立采音进程 `ZSJHAudioHelper` / `AudioCore`）、监听本机 `127.0.0.1` 随机端口的 Python Flask + SQLite 后端（`Workbench`），以及静态托管在 `static/app/` 的 React 19 + TypeScript 单页前端。前端通过 URL Hash 管理路由，以自适应轮询（320ms / 1s / 5s）拉取 `/live/v2/meetings/<id>/snapshot` 同步会议状态，但单场会议的快照、历史转写片段、纪要正文与文件预览目前分散存放在 `App.tsx` 顶层且缺少 `meetingId` 归属标记，导致浏览器后退切换或后台轮询时出现跨会议串台与分页游标覆写。在语音转写与校对链路中，本机离线引擎（`qwen_local` / `Qwen3-ASR`）、阿里云百炼云端实时转写（`dashscope`）以及外发文字模型二次校对均共用 `collect_speech_hotwords`，且仅检查 `business_memory.enabled` 未校验 `realtime` 开关。此外，Mac 休眠时 `AudioCore` 会发出 `stream_id="control-<epoch>"` 的 `audio.gap` 控制事件并保存 `partial` 录音，但后端 `Workbench.audio` 仅将 `asr.*` 事件写入轮次断档 `epoch['gaps']`，导致休眠断档丢失，且持续集成工作流未安装前端依赖从而静默跳过了前端类型检查与测试。

## 2. Consolidated Findings & `egm-resolve` Dispositions

### Blockers

1. **[Blocker] `tests/test_build70_eval_fixes.py` 直接调用 `wb._collect_hotwords` 断言本机冷启动热词（`codebase-details #1`）**
   - **Finding**: `U1` 将 `SpeechWorkbench._collect_hotwords` 收敛为仅返回 `speech.custom_hotwords`，会导致既有单测 `test_v06_rolling_state_filters_filler_and_cold_start_hotwords_populated` 在空 `custom_hotwords` 下断言标题词与通用技术词失败，且该文件未列入 `Target Files`。
   - **Disposition (`PROPOSE FIX`)**: 将 `tests/test_build70_eval_fixes.py` 加入 `Target Files`（`U1`），将该单测的本机冷启动热词断言迁移至 `collect_speech_hotwords(wb, db, meeting)`，并同步断言云端 `wb._collect_hotwords(db, meeting) == []`。

2. **[Blocker] `frontend/src/lib/types.ts` 缺少 `speech.providers[string].vocabulary_id` 声明（`impl-readiness #1`, `codebase-details #2`）**
   - **Finding**: `U1` 在 `speechConsent.ts` 读取 `speech?.providers?.dashscope?.vocabulary_id`，但 `ServiceSettingsResponse` 未声明 `vocabulary_id?: string`，会导致 `pnpm --dir frontend run typecheck` 编译报错。
   - **Disposition (`PROPOSE FIX`)**: 将 `frontend/src/lib/types.ts` 归属扩展为 `U1, U2, U4`，为 `ServiceSettingsResponse['speech']['providers'][string]` 增加 `vocabulary_id?: string`，并为 `SpeechAuthorizationInfo` 补齐 `state?: 'authorized' | 'revoked' | string` 与 `custom_hotwords?: string[]`。

3. **[Blocker] `navigateTo` 与异步 `hashchange` 竞态清空 `MaterialsView` 跨会定位问题与 `TranscriptSourceDialog` 原话定位（`impl-readiness #2`, `comprehension #1`）**
   - **Finding**: 若 `applyParsedRoute` 无条件执行 `setSelectedQuestionId(parsed.questionId)`，而 `MaterialsView.onOpenInMeeting` 仍写不带 `?question=` 的 `#meeting/<mid>` 再调 `setSelectedQuestionId(qid)`，异步到达的 `hashchange` 会把刚选中的问题重置为 `null`；同理 `TranscriptSourceDialog.onLocate` 跨会定位也会被异步 `hashchange` 重置。
   - **Disposition (`PROPOSE FIX`)**: 明确 `navigateTo` 的统一契约——扩展可选参数 `{ skipSwitchCheck?: boolean; questionId?: string | null; meetingTab?: MeetingTabKey; preserveScrollFocus?: boolean }`，在 `navigateTo` 内同步更新 `activeMeetingIdRef.current = idOrSub` 并将 `?question=` / `?view=` 直接编码进 `window.location.hash`；`MaterialsView.onOpenInMeeting` 通过 `navigateTo('meeting', mid, { questionId: qid })` 一步跳转，`TranscriptSourceDialog.onLocate` 因 `activeMeetingIdRef.current` 已同步指向目标会议，`hashchange` 不会覆盖其 `followLatest(false)` 与 `focusedSegmentId(sid)`。

### Majors

4. **[Major] 跨轮次新增常驻热词绕过重授权风险及前端 `speech_authorization.state` 字段核对（`design #1`）**
   - **Finding**: 用户以 0 个常驻热词授权开启百炼实时会议，暂停或休眠后在设置页新增常驻热词，回到同一场会议点击「继续收听」时，前后端未将常驻热词列表纳入已授权范围比对，会直接放行旧授权并静默上传新增热词；此外后端持久化字段为 `state: 'authorized'`，前端需兼容读取 `state === 'authorized'`。
   - **Disposition (`PROPOSE FIX`)**: 在后端 `SpeechWorkbench.speech_authorize` 与 `_configured_speech` 中记录并校验已授权的 `custom_hotwords` 快照（仅针对无固定 `vocabulary_id` 的 `dashscope` 实时会话，其他场景为空列表 `[]` 以兼容旧记录）；前端 `handleStartListening` 与 `MeetingView` 同时兼容 `state === 'authorized'`，并校验 `provider`、`destination`、`sources` 与 `custom_hotwords` 完全一致才免弹窗续录。

5. **[Major] 热词分层术语不一致及 `memory_preferences` / 内部字段未定义（`comprehension #2, #3`, `zoom-out #4`）**
   - **Finding**: 架构图写了 `_collect_cloud_hotwords` 且文件清单误写“四层”；未显式定义 `data_scope`、`permissions.model`、`COMMON_TECH_HOTWORDS` 及 `memory_preferences` 在外发文字模型中的授权语义。
   - **Disposition (`PROPOSE FIX`)**: 全文统一为“三层热词与术语数据流物理分级”及既有方法名 `SpeechWorkbench._collect_hotwords`；明确补齐 `data_scope`（`real` 正式会议 vs `synthetic` 本地合成演示会议）、`permissions.model`（本场允许将文本发往已配置文字模型）、`COMMON_TECH_HOTWORDS`（内置公开通用技术词表）和 `memory_preferences`（面向已获 `permissions.model` 授权文字模型的术语/写法偏好规则，不发往云端语音词表）的边界定义。

6. **[Major] `Alternatives Considered` 归因规范与备选方案覆盖度（`design #2`, `zoom-out #2`, `comprehension #6`）**
   - **Finding**: 否决理由直接写“用户明确拍板”而无公开 issue/PR 链接，违反 `feature-spec-standard.md` 的 Alternatives Rule；且缺少对 `React key={activeMeetingId}` 组件边界重挂载、纪要刷新策略及 CI 静态产物校验的备选权衡；`Goals` 前向引用了未定义的“方案 A”。
   - **Disposition (`PROPOSE FIX` & `CONTEST` on full `App.tsx` subtree refactor)**: 移除 `Goals` 中的前向编号与 `Alternatives Considered` 中的无链接人员归因，全部改写为纯粹的技术、隐私与改动面权衡；同时新增对 `<MeetingWorkspace key={activeMeetingId}>` 的对比说明（由于顶栏 `TopBar` 与 16 个顶层弹窗共享 `activeSnapshot` 及页内搜索结果，仅给 `<MeetingView>` 加 `key` 无法隔离顶栏与弹窗状态，而在热修复中重构整棵状态树超出最小变更边界，因此采用 `meetingId` 结构化状态封装）。

7. **[Major] 长会议滑动窗口中间断层、历史页修订同步与纪要拉取异常/并发防重（`design #3, #5`, `impl-readiness #4`）**
   - **Finding**: 进行中长会议关闭 `followLatest` 停留期间若新增超过 120 条发言，尾部窗口滑走会造成 `olderPage` 与最新 `snapshot.segments` 之间出现断层；`loadSummaryMarkdown` 未规定请求序号防乱序、`catch` 写入空缓存防死循环，以及 `SummaryRevisionDialog.onSaved` 并发重复请求。
   - **Disposition (`PROPOSE FIX`)**: 在 `U2` 中明确：（1）当同一会议处于历史翻页态（`olderPage?.meetingId === activeMeetingId`）且收到新 `snapshot` 时，自动将上一帧 `snapshot` 滑出新尾部窗口的已确认片段并入 `olderPage.segments`，并在 `transcript_page.revision_epoch` 递增时应用 `transcript_page.changes` 修订；（2）`loadSummaryMarkdown` 使用单调请求序号 `summaryReqSeqRef` 防止慢响应乱序覆盖，在 `catch` 分支写入空字符串缓存防止 `useEffect` 死循环，并在 `SummaryRevisionDialog.onSaved` 中仅置 `setSummaryCache(null)` + `loadSnapshot` 由 `useEffect` 单次拉取。

8. **[Major] `m["capture"]["interrupted_code"]` 生命周期与整包覆写确定性契约（`zoom-out #1`, `design #4`, `impl-readiness #5`, `comprehension #4`）**
   - **Finding**: `zoom-out` 建议直接从末轮 `capture_epochs` 派生中断码；`design` 与 `impl-readiness` 指出 `Workbench.audio` 会整字典覆写 `m["capture"]`，且 `U4` 清除条件含有模糊的“或”分支及未写全 3 类中断横幅文案。
   - **Disposition (`CONTEST` removing `interrupted_code`, `PROPOSE FIX` on deterministic state transitions)**: 保留 `m["capture"]["interrupted_code"]` 而非从历史 `capture_epochs` 派生，因为应用重启执行 `wb.recover()` 时会将 `m["capture"]` 重置为 `{"status": "disconnected"}`，从而自然清理跨天旧会话的休眠横幅，避免历史轮次断档在重启后误弹。同时彻底消除“或”分支：明确在 `Workbench.audio` 覆写 `m["capture"]` 时显式透传同轮次 `interrupted_code`，在 `audio.ready` / `audio.status(running|listening|recording)`、`MeetingArchive.start_recording`、`Workbench.control('end')` 与 `Workbench.recover()` 时确定性清除，并补齐 3 类中断码的确切中文横幅文案与 `startButtonLabel` 优先级。

9. **[Major] CI 重复运行 Vitest 与 `Target Files` 漏列 `static/app/*` 构建产物（`zoom-out #3`, `impl-readiness #3`）**
   - **Finding**: GitHub Actions 独立步骤运行 `pnpm --dir frontend test` 后，`verify_meeting_workbench.py` 内的 `test_workbench_frontend_contract.py` 又会通过子进程再跑一遍 Vitest；且 `Target Files` 未列出需重新构建提交的 `static/app/workbench.js` 与 `static/app/workbench.css`。
   - **Disposition (`PROPOSE FIX`)**: 将 `static/app/workbench.js` 与 `static/app/workbench.css` 纳入 `Target Files`；在 GitHub Actions 运行 `verify_meeting_workbench.py` 时传入 `VERA_SKIP_VITEST_SUBPROCESS=1` 避免在 CI 中重复跑第二遍 Vitest（同时保留本地单跑 `verify_meeting_workbench.py` 时自动覆盖 Vitest 的便利性，并在 `CI=true` 且未显式跳过时强制要求前端依赖存在）。

### Nits

10. **[Nit] 移除本机个人路径、校准源码行号引用、兜底未知学习状态并将 `ce-compound` 移出代码变更表（`comprehension #5, #7`, `zoom-out #5, #6`, `impl-readiness #6`）**
    - **Disposition (`PROPOSE FIX`)**: 将本机绝对路径改为通用虚拟环境命令说明（消除隐私门禁个人路径风险）；校准 `AudioSettingsTab.tsx` 说明段落位置并减少脆弱的精确行号耦合；为 `LEARNING_JOB_STATUS_LABELS` 增加未知状态中文兜底 `'处理中'`；将 `ce-compound` 经验沉淀文档移出代码实现白名单表，作为验证通过后的独立归档步骤。
