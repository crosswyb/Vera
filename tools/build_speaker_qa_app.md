# 发言人校对的隔离 App 验收（开发工具）

这不是正式安装包，不使用 Apple 发行签名，不向正式会议目录写入任何内容。真宿主与 React 工作区均从指定的同一提交构建，但包使用独立身份和编译标记，后端仅处理两组合成夹具。它可以验证本场校对和本机受管阅读稿，不能证明真人分人效果、实际话筒收音、正式版签名、声纹存储或发版通过。不应将此包分发给最终用户。

    python3 tools/build_speaker_qa_app.py --source /path/to/vera --commit FULL_SHA --python /path/to/prepared-venv/bin/python
    python3 tools/launch_speaker_qa_app.py /private/tmp/vera-speaker-app-qa-XXXXX
    # 仅在上一步通过且需要启动时执行
    python3 tools/launch_speaker_qa_app.py /private/tmp/vera-speaker-app-qa-XXXXX --launch

构建仅接受包含 QA 宿主防误启、合成后端以及已提交前端构建的候选；工作目录里没提交的更改不参与。它将该提交单独检出到同一随机编号的另一私有构建目录（不在宿主状态根内），在断网依赖模式重新构建并核对前端全部产物，用独立 Swift 缓存和 -DVERA_SPEAKER_QA 编译真实 DesktopHost。私有状态和夹具先初始化，工作区仍通过宿主正常的本机私密握手载入。包标识为 dev.vera.speaker-qa，build 为 0，禁止上报为 build81；正式包不包含测试启动器。不带可录音 helper，不调用正式钥匙串。私有工作区不能复制、移动或复用作正式安装。

合成验收建议：
1. 打开标为发言人校对的合成活动会，进入「实时转写 → 校对本场发言人」，核对单人可选、多人不可选、原文本身未改动。
2. 输入本场称呼，检查预览列出的具体段，确认后再撤销。换会、改权限或拒绝时不应出现旧称呼。
3. 在有归档的另一组合成会议中，为一段做人工确认，再从「会议文件」另生成受管实名稿；默认稿不变，另存出的副本不能保证撤回。本版不向 WebView 直接呈现受管 HTML。
4. 退出隔离 App 后再收集 qa-build.json 和不含令牌的结果。独立回执记下 SHA、签名标识、跑过的路径和没跑的部分。不要分享私有根内的凭据或数据库。

构建或启动失败先保留现场，不自动删除文件或改系统权限。正常布局最小宽度按桌面宿主 980px，网页模拟不能替代 Neon 的原生验收。

可选开发变体：构建时追加 `--worker-lab`，仅让隔离包编译已签入的合成采集菜单并附带同提交的专用 Worker；没有模型时，不伪报已推理。若已有与本地测试批准清单完全一致的 5 文件模型，可显式传 `--pinned-local-model /private/path/model.mlmodelc`。按每件字节数和 SHA-256 核对后仅复制到 QA 临时状态（不进入 App、不联网下载、不分发）。无论通过与否，该变体均不能证明真实人群准确率或真人授权，也不能替代 G0/G4。

**可选：隔离发言样本保管交接。** 在同一完整提交上加 `--vault-lab --pinned-local-enrollment "/绝对路径/已核 Community-1 图父目录"`。构建器只从本机复制 FBank 和 Embedding 两图的十个固定散列文件到独立验收工作区的 tmp；不取网络、不打入 App、不改正式保管。无图时不进入识别。若本提交没有专属编译门闩则拒绝。此项独立于 `--worker-lab` 的合成采集菜单。真实用户许可与发布模型许可均不由本验收代替。
