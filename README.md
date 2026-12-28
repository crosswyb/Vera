# Vera · 真实交互

English | [简体中文](README.zh-CN.md)

In the middle of a meeting, someone asks: "Is this requirement from the national standard, or did we make it up ourselves?" Everyone remembers seeing it somewhere, nobody can name the clause, someone says "let's check that later," and the meeting moves on. Yet what that clause actually says determines whether the proposal on the table has to change.

I built Vera so the exact source text can land on the table while the discussion is still happening. Longer term, the goal is **a Jarvis that sits in meetings with you**. The name *Vera* comes from the Latin *veritas* — truth.

Today, Vera is a macOS app. It listens and transcribes live meetings, or imports existing recordings. Using surrounding context, it identifies questions worth verifying, searches for supporting material, and places a concise answer with citations next to the relevant part of the discussion. You can read results on your Mac or on your phone via Feishu / Lark. Having it request the floor and speak up in the meeting is what I want to build next.

## How It Works in a Meeting or Class

**In a design review.** Click **Start Meeting** (`开始会议`) and choose your microphone, system audio, or both. When that national-standard question comes up, Vera uses the preceding context—what system and requirement were being discussed—to frame the question. Once detected, open the verification result from the note beside the transcript: start with the one-line conclusion, then expand the full analysis, sources, and verbatim evidence as needed. For standards or policies, pay special attention to **Original Text Verification** (`原文核验`): which document was found, whether the exact clause was located, and what remains unverified. An article mentioning a standard does not carry the same evidentiary weight as the standard text itself.

**In a lecture or course.** Use system audio for online classes, or the microphone in a classroom. If the instructor contrasts "workflows" and "agents" and you want to know where that distinction originated, add the question manually so Vera tracks down the source while you keep listening. After class, open the verification document to compare the lecture with the retrieved references. Recorded classes can also be imported directly without replaying them from start to finish.

## Install and Run Your First Verification

The installer supports **Apple Silicon Macs running macOS 26 or later**. Download the `Vera-` DMG from the repository **Releases**, drag `真实交互.app` into **Applications**, and open it. The app bundles its runtime—no separate Python, Node.js, or Cicada installation is required. See [Installation & First-Time Setup](native/DISTRIBUTION.md).

1. **Prepare local transcription.** Try the offline example or choose your audio source or file. Follow the guide to check the engine and save location. You can skip model and search credentials, resume under **Settings → First Use** (`设置 → 首次使用`), or open **Run Checks** (`运行检查`) for help.
2. **Enable verification.** Open **Settings → Models & Search** (`设置 → 模型与搜索`), select a text model provider, and enter the Base URL, model name, and API key. To search the web, choose a search provider and enter its key. Test each connection, then click **Save Model & Search Settings** (`保存模型与搜索设置`).
3. **Import a short recording with a clear question.** Click **Import Audio** (`导入音频`) and pick a clip that includes a concrete question (for example, "Please check how this term was originally defined," ideally naming the term in the preceding sentence). Confirm permission to send the transcript to the text model and to search public sources. Supported formats: WAV, M4A, MP3, AIFF, CAF, FLAC (up to 2 GB and 6 hours per file).
4. **Inspect the first result.** Once the transcript appears, open **Verification Questions** (`查证问题`), select a question to read the answer, and open the sources to verify them. If a short clip does not trigger automatic detection, click **Add Verification Question** (`添加查证问题`) to test the same question manually. You can continue verifying after file transcription finishes; clicking **End Meeting** (`结束会议`) pauses unfinished verifications, which can be resumed or retried afterward.

For a live meeting, click **Start Meeting** (`开始会议`), select your audio source, and click **Create & Start Listening** (`创建并开始收听`). Grant the macOS permissions when prompted—once live transcription appears on screen, the audio-to-transcript pipeline is working.

## Updating the App

Source builds check for updates automatically on launch and every 6 hours while running. When a new version is found, it downloads and verifies in the background, then prompts you to **Install & Relaunch** or **Later**. You can also check download progress, retry failed downloads, read release notes, or resume installing a downloaded update under **Settings → General → Software Update** (`设置 → 通用 → 软件更新`). Installation is deferred while a meeting, verification, or document save is in progress. The macOS menu bar update entry remains available as well.

Published build 57 supports manual update checks from the menu bar; build 56 and earlier can be updated directly from GitHub Releases. Once all meetings, imports, and verifications finish, quit Vera, drag the new version into **Applications**, and choose **Replace**. Existing meetings and settings are stored outside the app bundle.

## Supported Services: Speech, Text Models, and Search

Live meetings and imported audio can use different transcription engines—for example, on-device Apple recognition during live meetings and a cloud engine for post-meeting recordings.

| Speech Recognition | Live Meetings | Audio Import | How to Enable |
| --- | --- | --- | --- |
| Apple Chinese Recognition | Supported | Supported | Uses macOS `SpeechTranscriber`. Check and install the Chinese model inside the app. Audio stays on-device; no API key required. |
| Qwen3-ASR | Supported | Supported | Download the model or import a local cache in speech settings. On-device, no API key required. |
| Alibaba Cloud Bailian (DashScope) | Supported | Supported | Enter your Bailian Base URL and speech API key. Defaults: `fun-asr-realtime` (live) and `qwen-audio-3.1-asr-flash` (files). Test each with the built-in sample before setting it as default. |
| DeepSeek Official ASR | Not supported | Supported | Enter your DeepSeek API key in Speech Transcription settings; available for file transcription once the test passes. |

**Text models** detect questions, analyze evidence, and generate AI meeting minutes. Vera currently supports DeepSeek and OpenAI Chat Completions–compatible endpoints. **Web search** retrieves external sources via one selected provider: DeepSeek Search, Tavily, Keenable, Exa, Firecrawl, Jina Search, or Perplexity Search. Only DeepSeek Search at the same credential scope can reuse the text model key. Keenable can also receive selected result URLs for separately billed content retrieval. Perplexity returns webpage extracts, not verified full documents. Speech, text, and search are configured independently, and third-party usage is billed to your own accounts.

New text model configurations default to **Auto** output limits and usually need no tuning: 8,192 tokens for standard generation and fast detection, 32,768 tokens for reasoning generation, and 65,536 tokens for DeepSeek official thinking mode (reasoning budgets cover both thinking and the final answer). Unrecognized compatible models fall back to conservative defaults and can be overridden in advanced settings if an endpoint imposes stricter limits. Existing custom values are preserved until you switch back to **Auto** and save.

**You control what leaves your Mac for every meeting.** When using cloud transcription, you explicitly confirm which audio sources or files are sent to which speech provider. Sending transcript text to a text model and sending search queries to a search provider are authorized separately. With automatic search enabled for the meeting, Vera screens model-generated queries locally and sends them to the approved search provider without further prompts. It may expand or retry a search. Local checks can miss private names. For sensitive topics, turn off automatic search and provide your own search terms.

## Viewing Results on Mobile Feishu / Lark

If your Mac is screen-sharing during a meeting, you can push newly generated verification results to your phone. You only need to install and initialize the official Feishu `lark-cli` on your Mac if you enable this feature.

1. Open **Settings → Feishu Sync** (`设置 → 飞书同步`), connect your account, and paste a link to a Feishu Drive folder where you have write access.
2. Choose **Sync Docs Only** (`仅同步云文档`) to save results to that folder in mobile Feishu. To receive chat notifications as well, choose **Sync Docs & Notify Group** (`同步云文档并通知群聊`), pick a group you can post to, and grant read access to members who need the docs.
3. Verify the account and destination, enable Feishu sync and save. Use **Send Test** (`发送测试`) for a synthetic document. Owners must save legacy settings again. Old jobs are not replayed.
4. Only shareable, initially explicit requests can sync automatically. This includes requests the system classifies as explicit, which can be wrong. Inferred, unclassified and model-rescoped results wait under **Pending confirmation** (`待确认`). Review the account, folder, document and optional group message, check the consent box and confirm that version, or keep it local. Edits, priority changes and research retries are not approval.
5. Disabling sync or changing recipients does not redirect old jobs or recall documents. Avoid changing CLI accounts elsewhere during delivery. Vera verifies identity before each write but cannot lock other programs.

## What You Keep After a Meeting

Each meeting has its own folder, stored by default under `~/Documents/ZSJH/Meetings/`. You can open or change this directory in **Settings → General → Meeting File Location** (`设置 → 通用 → 会议文件保存位置`); changes take effect starting with the next meeting.

| File | Contents |
| --- | --- |
| Meeting audio | Live recordings are archived as M4A by default, with an option to also keep the raw CAF file. Imported recordings keep their original format without modifying the source file. |
| `02-全量转录.md` | Full recognized transcript of the meeting—open, search, and quote independently. |
| `03-会议纪要.md` | Post-meeting summary. AI summaries require an active text model; local-only excerpts are marked as drafts. |
| Timestamp- and topic-named `.md` verification files | One standalone file per question, containing the answer, analysis, and sources. |

Meeting files are kept locally long-term. When you delete a meeting, Vera lists the local files that will be removed and asks for confirmation. Synced documents and chat messages are managed in Feishu.

Local meeting attachments are extracted and searched on-device only. PDFs are parsed inside an isolated short-lived worker process; files exceeding safety limits are rejected cleanly without leaving a partial index—split the document or export it as plain text instead. Removing an attachment immediately makes it unsearchable and unlocatable in Vera, which is separate from erasing your original source file, historical backups, or disk snapshots. For maintaining derived indexes from older releases or removed attachments, see [Local Material Index Maintenance](docs/local-material-index-maintenance.md).

## Roadmap

My goal is that one day, when a team asks in a meeting "can our current release actually do this?", Vera can deliver a grounded answer before the agenda item closes. Three directions guide this work:

- **Search your own project.** Beyond public web pages, search authorized local knowledge bases, design docs, and repositories—pointing out both what the spec says and what the code currently implements.
- **Verify hands-on.** When someone suggests "switching to approach X should make it pass," run a small reproduction or existing test and bring back the test conditions, actual outcome, and uncovered edge cases while the meeting is still underway.
- **Join the conversation.** When Vera has evidence that could change the decision, let it request the floor so participants can decide whether to hear it, ask follow-ups, or interrupt.

Meeting minutes are already here, and turning confirmed decisions into action items for the right people or systems is a natural next step. What I care about getting right first is the earlier moment: clarifying the facts while everyone is still in the room and there is still time to change course.

## Does Vera Remember Who Is Speaking?

No, not by default. Starting a recording does not enroll voiceprint profiles, and upgrading the app never retroactively learns from past meetings. Standard transcription does not automatically identify a specific person by voice or sign their name. Synthetic checks in development builds verify program contracts only; enabling cross-meeting speaker recognition for real meetings requires explicit participant consent as well as scenario- and release-specific evaluation. See [Speaker Memory: Evaluation and Enablement Criteria](docs/speaker-memory-evaluation.md).

## Building from Source

On an Apple Silicon Mac, prepare Python 3.11+ and Xcode Command Line Tools with the macOS 26 SDK. Running the full verification suite also requires Node.js for JavaScript syntax checks. From the repository root:

```sh
python3 -m venv .venv-live
.venv-live/bin/pip install -r requirements-build.txt -c requirements-build.lock
.venv-live/bin/python tools/collect_dependency_notices.py
.venv-live/bin/python tools/verify_meeting_workbench.py --native
/bin/zsh tools/build_workbench_backend.sh
/bin/zsh native/scripts/build-desktop.sh
```

Once built, launch `native/build/真实交互.app`. For DMG/ZIP packaging, code signing, and Apple notarization, see the [Release Guide](native/RELEASING.md). For audio components and the native backend, see the [Native Development Notes](native/README.md).

Thanks to the Cicada (知了) project—Vera reuses parts of its system audio capture, on-device speech recognition, and audio conversion implementation. [Adaptation Notes & Upstream](third_party/cicada/UPSTREAM.md) · [Third-Party Licenses](third_party/) · [Lucide Icon License](static/LUCIDE-LICENSE.txt)

## License

Vera's original code is licensed under the [Apache License 2.0](LICENSE). Third-party components are distributed under their respective licenses.
