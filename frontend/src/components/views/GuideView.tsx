import { FileAudio2, Play, Plus, SlidersHorizontal } from 'lucide-react'

export function GuideView({
  onOpenFirstSetup,
  onStartMeeting,
  onImportAudio,
  onTryDemo,
}: {
  onOpenFirstSetup: () => void
  onStartMeeting: () => void
  onImportAudio: () => void
  onTryDemo: () => void
}) {
  return (
    <section
      id="guide-view"
      aria-labelledby="guide-title"
      className="h-full min-h-0 overflow-y-auto vera-scroll px-8 py-7 bg-[var(--settings-canvas)]"
    >
      <div className="max-w-[780px] mx-auto space-y-6">
        <header className="space-y-1.5">
          <h1 id="guide-title" className="text-[22px] font-semibold text-[var(--text)]">
            让会议中的问题，有据可查
          </h1>
          <p className="text-[14px] text-[var(--muted)]">
            首次使用，先在设置中检查本机语音转写模型。
          </p>
        </header>

        <div className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] p-5 flex flex-wrap items-center justify-between gap-4">
          <div>
            <h2 className="text-[15px] font-semibold text-[var(--text)]">首次使用</h2>
            <p className="text-[13px] text-[var(--body-ink)] mt-0.5">
              先确认 Apple 中文识别或 Qwen3-ASR 本机模型，再按需配置 AI 查证与飞书同步。
            </p>
          </div>
          <button
            type="button"
            onClick={onOpenFirstSetup}
            className="mac-btn-secondary"
          >
            <SlidersHorizontal className="w-3.5 h-3.5" />
            打开首次设置
          </button>
        </div>

        <ol className="space-y-3">
          {[
            {
              n: '1',
              title: '开始一场会议',
              body: '点击「开始会议」，输入名称并选择音源。线下讨论选「麦克风」；线上会议选「电脑声音＋麦克风」。首次使用按系统提示授权，暂停后可以切换音源。',
              note: '麦克风使用系统当前输入设备。双路收听建议戴耳机，避免外放声音被麦克风重复收录。',
            },
            {
              n: '2',
              title: '正常讨论，随时提出查证',
              body: '转写出现在「实时转写」。讨论中说「查一下工作流的定义，给一些来源」，已启用的查证服务会识别请求；也能随时在「查证问题」或底部输入栏手动提问。',
            },
            {
              n: '3',
              title: '查看资料，留下依据',
              body: '问题完成后打开参考回答、来源或 Markdown。资料会自动保存到本场会议文件夹；结束后可从「全部会议」或「全部资料」随时回看。',
            },
          ].map((step) => (
            <li
              key={step.n}
              className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-5 flex gap-4"
            >
              <span className="w-7 h-7 rounded-full bg-[var(--accent-soft)] text-[var(--accent-ink)] text-[13px] font-semibold flex items-center justify-center shrink-0 mt-0.5">
                {step.n}
              </span>
              <div className="space-y-1">
                <h2 className="text-[15px] font-semibold text-[var(--text)]">{step.title}</h2>
                <p className="text-[13.5px] text-[var(--body-ink)] leading-relaxed">{step.body}</p>
                {step.note && <p className="text-[12.5px] text-[var(--muted)]">{step.note}</p>}
              </div>
            </li>
          ))}
        </ol>

        <div className="flex flex-wrap items-center gap-2.5 pt-1">
          <button
            type="button"
            onClick={onStartMeeting}
            className="mac-btn-primary"
          >
            <Plus className="w-4 h-4" />
            <span>开始会议</span>
          </button>
          <button type="button" onClick={onImportAudio} className="mac-btn-secondary">
            <FileAudio2 className="w-4 h-4" />
            <span>导入已有音频</span>
          </button>
          <button type="button" onClick={onTryDemo} className="mac-btn-secondary">
            <Play className="w-4 h-4" />
            <span>先体验示例</span>
          </button>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <div className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-5 space-y-2">
            <h2 className="text-[14.5px] font-semibold text-[var(--text)]">已有录音？直接导入</h2>
            <p className="text-[13px] text-[var(--body-ink)] leading-relaxed">
              支持 WAV、M4A、MP3、AIFF、CAF、FLAC（单文件不超过 2 GB、6 小时）。音频在本机直接转写，无需播放；停止导入会保留已完成转写，原文件保持原样。
            </p>
          </div>
          <div className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] p-5 space-y-2">
            <h2 className="text-[15px] font-semibold text-[var(--text)]">开始前，知道这两件事</h2>
            <p className="text-[13px] text-[var(--body-ink)] leading-relaxed">
              Apple 中文识别与 Qwen3-ASR 均在本机离线处理音频；选择云端转写或联网查证时，由主持人单独确认授权。「暂停收听」只暂停采音，「结束会议」才会封存并停止新内容。
            </p>
          </div>
        </div>
      </div>
    </section>
  )
}
