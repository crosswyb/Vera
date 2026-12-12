# Vera Build 77 复审收尾：状态诚实性、长会议断层补拉与云端知情授权对齐方案

* Author: crosswyb
* Status: Approved (EGM Goldfish Resolved — see `docs/plans/2026-12-12-002-goldfish-review-report.md`)
* Date: 2026-12-12
* Branch: `fix/build77-stability-audit`
* Base Commit: `bd762b3` (`0.2.3 build 76`, building on round-1 stability plan `docs/plans/2026-12-12-001-fix-build77-stability-and-consent-plan.md`)

## Overview

Vera（真实交互）是一款运行在 Apple Silicon Mac 上的桌面会议工作台，由三层架构组成：
1. **原生宿主与采音层**（Swift 桌面宿主、独立采音子进程 `ZSJHAudioHelper` 与本地事件发件箱）：托管内嵌 WebView，管理实时麦克风/系统声音采集、发件箱离线封存投递，以及本机离线语音识别（`Qwen3-ASR` / Apple 本地识别）或云端流式语音识别会话。
2. **本机回环后端层**（Python Flask + SQLite 单写入者事务）：监听 `127.0.0.1` 随机端口，持久化会议档案、发言片段与派生检索索引（主键采用 `<meeting_id>:<segment_id>` 编码）、采音轮次（`capture_epochs`）与录音文件状态（`recordings`）、本场云端语音授权范围（`speech_authorization`）、会议纪要与跨会议业务记忆。其中，会议级事件序号 `event_seq` 由单场会议全局递增计数器分配（采音状态、问题变更、正式发言与撤回事件共享同一稀疏序列），而正式发言还带有展示顺序号 `transcript_order`。
3. **单页前端工作台**（React 19 + TypeScript，构建产物静态托管于 `static/app/`）：通过 URL Hash 切换页面，并以自适应轮询（320ms / 1s / 5s）拉取会议快照同步最新尾部 120 条非撤回发言与各项状态。

在 `fix/build77-stability-audit` 分支完成第一轮跨会议防串台、云端常驻热词物理隔离（仅向阿里云百炼上传用户在语音设置中专门填写的 `speech.custom_hotwords`，绝不混入业务记忆、个人偏好词、会议标题词或通用词表）及 CI 前端门禁修复后，复审指出了剩余 5 项状态诚实性与契约边界缺口（3 项 P1、2 项 P2）：
1. **采音中断提示未与真实录音落盘结果对齐（P1）**：刚开启收听尚未录到任何有效音频帧即进入 Mac 系统休眠，或磁盘异常导致录音封存失败时，原生宿主与前端横幅/断档列表仍静态展示“休眠前可用录音已自动保存”。
2. **长会议后台暂停轮询跨过 120 条新发言出现中间断层，且撤回发言残留于历史分页缓存（P1）**：前端开启历史翻页后仅靠相邻两帧快照的差集衔接滑出 120 条尾部窗口的片段；若窗口隐藏期间新增发言超过整个 120 条尾部窗口，两帧快照出现序号断层导致中间片段漏载；同时后端将双通道精修中被替代的旧片段标记为撤回（`transcript.retracted`）从尾部窗口移除时，前端误将其当作滑出片段塞进历史缓存，或无法同步清理已在历史缓存中的撤回片段。
3. **云端语音知情同意披露与音源缩减重授权未完全闭环（P1）**：常驻热词非空且未绑定预设远端 `vocabulary_id`（即需向百炼热词定制接口同步词表）时，同意框未披露热词定制接口地址，且该地址未纳入前后端授权校验范围；会中实时收听或录音文件断点续传触发的独立二次确认弹窗缺少必选勾选框；会中将音源从双音源缩减为单音源时，前后端按子集包含免弹窗放行，未按音源集合变更重新确认。
4. **会议纪要文件接口瞬时失败写入空缓存导致停留“尚未生成”（P2）**：纪要正文接口偶发 HTTP 503 或读写超时时，前端写入空内容缓存阻断重试，并将读取失败误渲染为“会议纪要尚未生成”。
5. **业务记忆因系统策略自动暂停时渲染点击无效的「继续」按钮（P2）**：用户关闭整个业务记忆或关闭“自动学习后续已结束的会议”触发系统自动暂停在途学习任务后，后端拒绝通过普通「继续」指令静默恢复非用户手动暂停的任务，但前端未区分暂停来源，渲染出点击无响应的「继续」按钮。

本方案一次性收敛上述 5 项问题，并补齐后端、前端与原生宿主自动化回归测试。

## Architecture & Core Invariants

1. **中断轮次确定性绑定、单轨优先判定与四态诚实映射（`U1`）**：
   - 后端在记录采音中断码时同步记录该中断事件所属的采音轮次标识 `capture.interrupted_epoch`，并在构建断档列表 `_speech_gaps` 时为每条断档直接注入所属轮次状态 `epoch_state` 与对应音源录音状态 `recording_state`。
   - 原生宿主 `drainOutbox` 原样保留后端返回的全部四种结算结果（`complete`、`with_gaps`、`no_audio`、`failed`），仅在结算完成后通过 `resolvedInterruptionProblem` 输出真实落盘状态；`applicationShouldTerminate` 退出自动收尾白名单同步纳入 `"no_audio"`。
   - 前端 `resolveInterruptedCaptureSaveState` 优先检查 `targetEpoch?.state === 'failed'`（防止封存失败时子音轨残留 `recording` 状态导致横幅卡在 `saving`），并仅在 `nativeState?.captureFinishMeetingId === meeting.id` 且目标轮次尚未落盘成功时采纳宿主错误态；单条断档通过 `sleepRecordingMessage(track, epoch, recordingId)` 严格执行“单音轨终态优先于整轮状态”，准确反映双音源一存一空的非对称落盘结果。

2. **部分覆盖撤回索引、纯函数窗口推进与持久化缺口队列补拉（`U2`）**：
   - **撤回集合输出**：在派生索引表 `wb_segment_meta` 上建立 `WHERE type='transcript.retracted'` 部分覆盖索引 `idx_wb_seg_meta_retracted`，使每次快照以 $O(K)$ 直接输出本场全部撤回片段 `retracted_ids`，兼容既有三键 `changes` 契约。
   - **纯函数窗口推进与持久化缺口队列**：前端以 `TranscriptHistory { meetingId, segments, nextBefore, hasMore, gaps }` 将手动向上翻页游标 `nextBefore` 与待补齐区间队列 `gaps: TranscriptGap[]` 解耦。纯函数 `advanceTranscriptWindow(history, previous, current)` 严格基于原始事件序号连续性（`before > after + 1`）入队缺口（兼容旧发言原位修订后移至新 `event_seq`、上一窗口全部撤回及首次翻页请求在途等并发场景），由独立受 `AbortController` 管控的队列消费器按分页顺序排空（超单页上限 `1200` 条时将剩余半段压回队首，绝不覆写 `nextBefore`），瞬态失败 1 秒后自动重试一次，连续失败 2 次在顶栏暴露可点击的「历史发言未补齐，重试补齐发言」入口。

3. **云端语音与热词双端点授权一致性及纯谓词复用（`U3`）**：
   - 当阿里云百炼配置了常驻热词且无预设固定 `vocabulary_id` 时，`SpeechSettings.public()`、`computeSpeechUploadScope` 与后端 `speech_authorization` 统一纳入规范化后的百炼热词定制接口 URL（`/api/v1/services/audio/asr/customization`）。
   - `speechConsent.ts` 封装与后端 `SpeechWorkbench._configured_speech` 1:1 对齐的纯谓词 `matchesAuthorizedSpeechScope(speechAuth, scope)`（同时校验 `state`、`provider`、`kind`、`destination`、排序去重后 `sources` 严格相等、`custom_hotwords` 与 `vocabulary_destination`），由 `App.tsx` 的 `handleStartListening` 与 `handleContinueImport` 统一调用。独立 `SpeechConsentDialog` 统一复用带必选复选框的 `CloudUploadConsentBox`，覆盖实时收听与文件续传两种模式。

4. **最小原始值门控的纪要错误自愈与业务记忆暂停归因（`U4`, `U5`）**：
   - 纪要读取错误态按 `(会议 ID, 纪要修订键)` 派生读取并配合 `summaryInFlightRef` 单飞锁；自动重试副作用仅依赖布尔原始量 `hasActiveSnapshot = Boolean(activeSnapshot)`（防止 1 秒高频后台轮询刷新快照对象引用而清零 1.5 秒重试定时器），仅在未产出纪要且接口返回 404 时视为空状态，其余读取异常渲染 `#summary-load-error` 与「重试读取」按钮。
   - `MemorySettingsTab` 的 `canResumePausedJob(job, snap)` 对齐后端 `live/business_memory.py` 状态机：当 `snap?.enabled` 为真且 `typeof job.paused_by_user === 'boolean'` 时直接返回 `job.paused_by_user`（支持未开启自动学习新会议的用户恢复其手动暂停的往期补学任务，同时隐藏系统自动暂停任务上的无效「继续」按钮），并通过 `formatLearningError` 本地化内部任务错误码。

## Target Files Modified

| 操作 | 仓库相对路径 | 所属单元 | 变更职责摘要 |
| :--- | :--- | :--- | :--- |
| Modify | `live/workbench.py` | `U1`, `U2` | 同步维护 `capture.interrupted_epoch`；快照输出 `transcript_page.retracted_ids`；`earlier_segments` 支持可选 `after` 开区间有界补拉 |
| Modify | `live/meeting_archive.py` | `U1` | `start_recording` 启动新一轮采音时一并清理 `capture.interrupted_epoch` |
| Modify | `live/speech_workbench.py` | `U1`, `U3` | `_speech_gaps` 附带 `epoch_state` 与 `recording_state`；`speech_authorize` 与 `_configured_speech` 校验 `vocabulary_destination` 与 `sources` 集合严格相等 |
| Modify | `live/store.py` | `U2` | 为 `wb_segment_meta` 新增部分覆盖索引 `idx_wb_seg_meta_retracted` |
| Modify | `live/workbench_api.py` | `U2` | `GET /live/v2/meetings/<mid>/segments` 解析并校验可选查询参数 `after` |
| Modify | `live/speech_settings.py` | `U3` | `SpeechSettings.public()` 为 `dashscope` 输出 `destinations.vocabulary` |
| Modify | `native/Sources/DesktopHost/DesktopHost.swift` | `U1` | `drainOutbox` 保留 `"no_audio"`；封存前后分离中断文案；`applicationShouldTerminate` 纳入 `"no_audio"` |
| Modify | `frontend/src/lib/types.ts` | `U1`–`U5` | 补齐中断轮次、断档落盘状态、撤回列表、词表端点及业务记忆 `paused_by_user` 类型定义 |
| Modify | `frontend/src/lib/format.ts` | `U1` | `SPEECH_GAP_REASONS.system_sleep` 更新为中性文案 |
| Modify | `frontend/src/components/meeting/MeetingView.tsx` | `U1`, `U2`, `U4` | 单轨优先的休眠保存提示与失败优先的轮次横幅；顶栏断层补齐手动重试按钮；`#summary-load-error` 错误卡片 |
| Modify | `frontend/src/lib/speechConsent.ts` | `U3` | 计算 `hotwordDestination` 并抽取前后端对称的 `matchesAuthorizedSpeechScope` 纯函数 |
| Modify | `frontend/src/components/dialogs/MeetingDialogs.tsx` | `U3` | `CloudUploadConsentBox` 披露词表定制 URL；`SpeechConsentDialog` 接入必选勾选框并适配实时/文件双文案 |
| Modify | `frontend/src/App.tsx` | `U2`, `U3`, `U4` | `advanceTranscriptWindow` 纯函数与 `TranscriptGap[]` 队列排空；统一调用 `matchesAuthorizedSpeechScope`；`hasActiveSnapshot` 防饿死纪要 503 自动重试 |
| Modify | `frontend/src/components/settings/MemorySettingsTab.tsx` | `U5` | `canResumePausedJob` 对齐后端手动补学与系统自动暂停语义，`formatLearningError` 本地化内部错误码 |
| Modify | `native/scripts/CaptureFinishSmoke.swift` | `U6` | 原生休眠封存前后状态诚实性冒烟测试 |
| Modify | `tests/test_speech_sessions.py` & `tests/test_workbench_transcript_history.py` | `U6` | 双切单 409 重授权、词表地址披露、多轮休眠归属及开区间补拉与撤回列表契约单测 |
| Modify | `frontend/src/__tests__/workbench.test.ts` & `components.test.tsx` | `U6` | 正交对抗矩阵单测覆盖断层队列 6 场景、纪要 503 轮询开闭、双音源非对称休眠、记忆暂停与实时/文件云端重确认 |
| Modify | `static/app/workbench.js` & `static/app/workbench.css` | `U1`–`U6` | 前端生产构建产物同步 |

## Verification Gates

1. `pnpm --dir frontend run typecheck`
2. `pnpm --dir frontend test`
3. `pnpm --dir frontend run build && git diff --exit-code -- static/app`
4. `CI=true python tools/verify_meeting_workbench.py --native`
5. `python tools/release_privacy.py --source-root . --git-ref HEAD`
6. `git diff --check`
