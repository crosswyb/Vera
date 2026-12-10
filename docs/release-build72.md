# Vera 0.2.3 · build 72

- **Qwen3 本地双遍 ASR**　新增基于 Apple Silicon MLX 的 `Qwen3-ASR-1.7B-8bit` 本地语音识别引擎与双遍实时精转链路，支持会中引文上下文封闭围栏、重转写/复听引擎同步、多源模型下载字节头校验、语义成句攒批与白名单热词归一。
- **Liquid Glass 工作台前端重构**　工作台前端整体迁移至 React 19 + TypeScript + Vite 6 + Liquid Glass WebGL2 视觉引擎，完整覆盖 5 大主视图、7 个设置页、6 个会议子面板与 16 类交互弹窗，保留静阅布局 / 全景布局切换能力。
- **后端全链路性能优化**　`audio.level` 与 `model_delta` 改为内存瞬态零写库，引入读写连接池与只读事务降级、触发器派生元信息表与冷正文卸载、FTS5 跨会议检索预筛、BusinessMemory 纪元缓存，以及 Accelerate 向量化软限幅与无损 `.caf` 优先混音。
- **验证**　离线验证 907 项测试通过（1 项跳过），原生 smoke、release privacy 与前端构建检查通过；App 与 DMG 完成 Developer ID 签名、Apple 公证、票据装订与只读挂载隔离探针验证。

本版面向 Apple 芯片 Mac，要求 macOS 26 或更新版本。真实会议语义评测、60 分钟录音与睡眠恢复、第二台干净 Mac 的安装验收仍未覆盖；首次正式分发仍需完成第二台 Mac 的人工验收。
