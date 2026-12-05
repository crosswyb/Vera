# 会议问题识别事故与数据库回滚

2026-11-21 的录音导入中，同批问题出现无法定位的引文，随后的一部分已保存发言停止识别。实时路径也复现了阻塞。修复的历史方案及审批见[原实施方案](https://github.com/crosswyb/Vera/blob/5d4745dbdb519e5437a1dfa95e18291b8ab0d4e8/docs/question-detection-recovery-plan.md)。build 40、41 的复验和 build 42 的安装分别见[恢复验收](verification/2026-11-21-question-detection-recovery.md)、[审核修复](verification/2026-11-21-question-detection-review-repairs.md)和[安装记录](verification/2026-11-21-scroll-repair-build42.md)。

## 降级

降级前先使用 [检测数据库回滚工具](../tools/prepare_detection_rollback.py)导出暂停的副本。保留新版原库，旧程序仅接管导出的副本。使用工具的 `--help` 查看参数，核对副本里的未确认范围和旧程序的待扫位置，再由操作者明确恢复。

事故发生前的旧记录仅保存已提交的扫描位置。恢复时沿用已保存的问题和查证结果，以检查点之后的转写为重放范围。历史引文错误码只可用于诊断。

用[恢复回归测试](../tests/test_detection_recovery.py)检查事务、重复回调、饱和续扫、版本和权限隔离以及回滚导出。人工标注样本用于评估漏题与引文支持程度，历史实机验收状态见上述日期化记录。
