# Vera 原生开发

[Swift 包](Package.swift)提供四个产品：`AudioCore`（采音与本地识别）、`AudioHelper`（JSONL 控制的 AppKit 音频宿主）、`DesktopHost`（AppKit + WKWebView 桌面工作台宿主，负责启动随包本机服务并桥接音频助手）和 `SpeakerWorker`（默认关闭、按需授权启用的本机发言人分人与声纹推理子进程）。新用户步骤见[安装与首次使用](DISTRIBUTION.md)，第三方音频来源见 [Cicada 上游记录](../third_party/cicada/UPSTREAM.md)。

支持范围：Apple Silicon，macOS 26+，单场会议，明确选择的中文音源。腾讯语音输出、虚拟麦克风和 AI 播报尚未实现。

## 音源切换与会议结束

**不能增加前端用户的使用复杂度。** 本机收听跟随所选音源的默认设备，自动恢复不弹窗、不新增设置，正常结束仍只确认一次。某一路中断时，保留另一路。持续不可用时只提供一个重连入口。云端上传遇到音源变化时先停发，沿用原有授权界面，确认前只在本机录音。

设备释放与录音核验分别确认。已释放且保留本机恢复记录的会议可以结束，未确认的轨道在会议文件中标为待核验。重试核验不会重新打开设备。设备切换间隙计入会议时间，原始录音不补写这段静音，回听和合并时按来源还原时间轴。

## 构建与验证

从仓库根目录构建随包后端与桌面开发包：

```sh
/bin/zsh tools/build_workbench_backend.sh
/bin/zsh native/scripts/build-desktop.sh
python3 native/scripts/probe_desktop_backend.py
```

开发产物为 `native/build/真实交互.app`（英文品牌与分发包使用 Vera，安装后显示“真实交互”）。单独调试音频助手时，运行 `/bin/zsh native/scripts/build-app.sh`，再启动 `native/build/ZSJHAudioHelper.app/Contents/MacOS/AudioHelper`。不要将裸 SwiftPM 二进制的权限结果当成分发 App 的验收结果。正式签名与公证见[发布流程](RELEASING.md)。

运行 `python tools/verify_meeting_workbench.py --native` 可执行离线检查（含 `smoke.sh` 的 AudioCore 契约与 CAF 原样读写检查）。完整 Xcode 环境还可运行 `swift test --package-path native`（仅有 Command Line Tools 时缺少 XCTest）。JSONL 命令见[音频助手](Sources/AudioHelper/AudioHelper.swift)，事件定义见 [AudioEvent](Sources/AudioCore/AudioEvent.swift)。

发言人记忆的原生测试只使用合成数据，检查音频旁路、撤权、匹配器和本机加密存储；不会开启普通 App 的跨会辨声、自动署名或历史录音处理。维护者可查[原生边界与复跑命令](SPEAKER-MEMORY.md)和[发言人评测与启用条件](../docs/speaker-memory-evaluation.md)。真实录音授权、最低设备和正式签名升级不能用这套测试替代。

## 本机路径与录音归档

桌面 App 使用独立用户路径，不读取项目根目录的 `.env.live`，也不随包打包个人配置、凭据、数据库或会议录音：

- 状态与访问凭据：`~/Library/Application Support/ZSJH/Workbench/`
- 可选私有服务配置：`~/Library/Application Support/ZSJH/Workbench/workbench.env`
- 会议文档与录音：`~/Documents/ZSJH/Meetings/`
- 无 `TeamIdentifier` 的本地 `ad-hoc` 开发构建在未显式指定 `VERA_WORKBENCH_STATE_DIR` / `VERA_WORKBENCH_OUTPUT_ROOT` 时，会自动重定向至 `/private/tmp/vera-unsigned-<uid>/` 隔离目录（含本机模型与声纹密钥文件隔离），不会触碰上述日常资料目录或 `login.keychain-db`。

每场基础产物为会议录音、`02-全量转录.md` 和 `03-会议纪要.md`。实时录音时，电脑声音和麦克风分轨写入原始 PCM CAF；结束会议后在本机逐轨转为 M4A（AAC，每声道 64 kbps），完整解码核验帧数、采样率和声道并登记成功后才清理 CAF（“设置 → 录音归档 → 额外保留原始 CAF 录音”从下次收听生效）。中断或转码失败时保留可用 CAF 原件并支持重试归档；外部导入文件保持原格式且不随删除会议清除。

## 运行边界与已知限制

- 音频桥接队列与识别缓冲均有界且无磁盘 spool；通道失败、积压溢出、睡眠、音频设备/采样率变化或写盘失败均报告 gap/错误并停采，需显式重新 `start`（新 epoch），不能承诺断线或停止尾部全部转写事件不丢。
- `audio.ready` 只表示采集启动，不代表授权或识别成功；持续零样本可能是静音或权限受限，以非静音样本和最终转写作为实际处理证据。
- `model_status` 检查本地模型状态，常规 `start` 不自动下载模型、不退回云识别；双路收听建议使用耳机。
- 仍需实机验收：macOS 26 与第二台 Apple Silicon、真人长会（60–120 分钟）、麦克风/双源回声、权限弹窗与撤销、蓝牙/硬件切换、系统睡眠、完整 XCTest 以及整包下真实音频与联网查证联动。

## 合成系统播放验证

```sh
python3 native/scripts/probe_synthetic.py --seconds 20
python3 native/scripts/probe_synthetic.py --capture-only --seconds 10
```

模型尚未安装且已获下载授权时，为第一条命令加上 `--install-model`；第二条命令可加 `--record` 检查 CAF 可读性。探针仅采集其启动的合成播放器，输出位于 `native/build/synthetic-probe-时间/`，不读取用户录音、不调用付费服务。
