---
title: "feat: Vera build 70 Eval Fixes (V-01 ~ V-06)"
type: feat
status: active
date: 2026-12-06
---

# feat: Vera build 70 Eval Fixes (V-01 ~ V-06)

## Overview

基于 `20261206-v0.2.0-build69-1201石化大模型重放评测.md` 与 `version-ledger.md` 实战复盘账本，在保住 build 69 时效红利（P50 `< 10s`、`0` 篇查证分析失败、专名听写增强）的前提下，系统修复台账全部 6 项退化与遗留问题（`V-01` ~ `V-06`）。

## Milestones & Fixes

- **V-01（P0 并发隔离）**：`refiner_work` 与 `apply_transcript_refinements` 在 `coordinator_state == "running"` 时互斥让路不丢游标，根治 `HTTP 409 context_invalid` 踩踏；新增 `is_substantive_refinement` 区分纯标点润色与实质修改，活跃期自动润色不再刷爆 `summary.generation` 或粗暴 `superseded` 已有自动问题。
- **V-02（P0 纪要与思考分级）**：`detection`/`routing`/`refiner`/`collect` 维持 `thinking="disabled"` 保延迟，会后 `summary`（`SUMMARY_ROLE`）与 `memory_phase="review"` 解耦启用 `thinking="enabled"` 与充足 token 预算；`overview_needs_review` 放宽至 `120–360` 字；`SUMMARY_REVIEW_SYSTEM` 禁止删除模型对比与前置顺序决定并校准实体一致性。
- **V-03（P0 抓题召回恢复）**：`triage_detection` 补全最近 3 条 `preceding_context`、`active_topic` 与 `memory_glossary`，对长句或含疑问/对比/型号/标准信号的批次直通 `decisions`；实时默认 `debounce_seconds` 回调至 `0.65s`；密集对比讨论段动态提升 `action_limit` 至 `8`。
- **V-04（P0 误报拦截与半开放对比）**：`COORDINATOR_SYSTEM` 明确拦截现场指屏找入口、同批/邻接已当场答出或拍板事项、纯内部口头闲问；半开放技术方案对比要求标为 `mixed` 并在 `needs_internal_records` 避免一刀切掐断方法论补搜；禁把未核实 ASR 型号名脑补替换为相近名。
- **V-05（P1 搜索净化与首答控长）**：`build_search_queries` 禁对 `<=3` 字符孤立缩写裸拼 `official docs` 并附带领域消歧；扩充高/低权威域名并惩戒零词项重叠污染源（如 `investor.gm.com`）；`select_relevant_quotes` 取消低分源保底强塞；`TextModel.answer` 校验限制完整 `short_answer <= 200` 字（兼容旧库历史记录读取）。
- **V-06（P1 滚动状态净化与热词冷启动）**：`_update_rolling_state` 移除裸“就是”匹配并过滤中文口语停用词；`_collect_hotwords` 与 `extract_glossary_terms` 解除空记忆短路，纳入活跃记忆 `subject`、项目偏好词表、会议标题词及高频 AI 基础热词；`LEARNING_SYSTEM` 防同音错词固化入记忆。

## Verification Protocol

1. 单元测试：`tests/test_build70_eval_fixes.py` + 全量 Python `unittest discover -s tests` + Swift 冒烟脚本
2. 隐私审计：`.venv-live/bin/python tools/release_privacy.py --source-root . --git-ref HEAD`
3. 隔离真实样本回放：只读 1201/build 69 转录到 `/tmp` 临时库跑真 Key 验证 `V-01~V-06` 指标
4. 测试包构建与启动：`tools/build_workbench_backend.sh` → `native/scripts/build-desktop.sh` → `probe_desktop_backend.py` → 启动本地 `native/build/真实交互.app`
