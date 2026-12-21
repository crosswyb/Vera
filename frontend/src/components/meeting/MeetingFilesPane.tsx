import { TranscriptReadingActions, type ReadingAction } from './TranscriptReadingActions'
import { LocalMeetingMaterials, type LocalApi } from './LocalMeetingMaterials'
import { useState } from 'react'
import {
  AudioLines,
  Download,
  FileAudio,
  FileText,
  FolderOpen,
  MessageSquarePlus,
  Pencil,
  Play,
  RefreshCw,
} from 'lucide-react'
import { MarkdownView } from '../common/MarkdownView'
import { SummaryAction } from './SummaryAction'
import type { CapabilitiesInfo, MeetingRecord } from '../../lib/types'
import {
  formatBytes,
  meetingDurationText,
  SPEECH_SOURCE_LABELS,
  summaryPresentation,
} from '../../lib/format'

export interface MeetingFilesPaneProps {
  namedReading?: React.ReactNode
  localApi?: LocalApi
  meeting: MeetingRecord
  capabilities?: CapabilitiesInfo
  onOpenPermissions?: () => void
  onOpenSettings?: () => void
  isOwner: boolean
  nativeAvailable: boolean
  previewKind: 'transcript' | 'summary' | null
  previewTitle: string
  previewContent: string | null
  previewLoading: boolean
  previewFailed?: boolean
  onOpenFolder: () => void
  onOpenPreview: (kind: 'transcript' | 'summary') => Promise<void>
  onClosePreview: () => void
  onDownloadTranscript: () => Promise<void>
  onTranscriptReading?: ReadingAction
  readingEvidenceReady?: boolean
  onRetryArchive: () => Promise<void>
  onRegenerateSummary: (regenerate: boolean) => Promise<void>
  onMergeAudio: () => Promise<void>
  onOpenRecording: (fileId: string) => void
  onRetranscribeRecording: (fileId: string) => void
  onOpenSummaryRevision: () => void
  onOpenSummaryFeedback: () => void
}

export function MeetingFilesPane({
  namedReading,
  localApi,
  meeting,
  capabilities,
  onOpenPermissions,
  onOpenSettings,
  isOwner,
  nativeAvailable,
  previewKind,
  previewTitle,
  previewContent,
  previewLoading,
  previewFailed,
  onOpenFolder,
  onOpenPreview,
  onClosePreview,
  onDownloadTranscript,
  onTranscriptReading,
  readingEvidenceReady,
  onRetryArchive,
  onRegenerateSummary,
  onMergeAudio,
  onOpenRecording,
  onRetranscribeRecording,
  onOpenSummaryRevision,
  onOpenSummaryFeedback,
}: MeetingFilesPaneProps) {
  const [merging, setMerging] = useState(false)
  const [retryingArchive, setRetryingArchive] = useState(false)

  const recordings = meeting.recordings ?? []
  const savedRecordings = recordings.filter((r) => ['saved', 'partial'].includes(r.state || ''))
  const merged = meeting.merged_audio
  const canTriggerMerge =
    isOwner &&
    merged?.state !== 'saved' &&
    merged?.state !== 'merging' &&
    (merged?.can_merge || savedRecordings.length >= 2)
  const summary = summaryPresentation(meeting, capabilities)
  const archiveError = meeting.archive_error || (isOwner && meeting.state === 'ended' && (
    meeting.base_files?.summary?.state === 'save_failed' ? '纪要文件未写入，请检查文件夹权限和可用空间。'
      : meeting.index_state === 'save_failed' ? '会议索引未写入，请检查文件夹权限和可用空间。' : ''
  ))

  const handleMerge = async () => {
    setMerging(true)
    try {
      await onMergeAudio()
    } catch {
      // Parent displays toast feedback
    } finally {
      setMerging(false)
    }
  }

  const handleRetryArchive = async () => {
    setRetryingArchive(true)
    try {
      await onRetryArchive()
    } catch {
      // Parent displays toast feedback
    } finally {
      setRetryingArchive(false)
    }
  }

  return (
    <section
      id="meeting-files-panel"
      aria-labelledby="meeting-files-heading"
      className="h-full min-h-0 overflow-y-auto vera-scroll px-5 py-4 space-y-4 bg-[var(--surface)]"
    >
      {/* Header */}
      <div className="flex items-center justify-between gap-3">
        <div>
          <h2 id="meeting-files-heading" className="text-[15px] font-semibold text-[var(--text)]">
            会议文件与纪要
          </h2>
          <p className="text-[12.5px] text-[var(--muted)] mt-0.5">
            {meeting.archive_state || '转写、纪要、录音与查证文档会自动归档到本场会议文件夹。'}
          </p>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          {archiveError && (
            <button
              type="button"
              disabled={retryingArchive}
              onClick={() => void handleRetryArchive()}
              className="mac-btn-danger !h-[30px] !px-3 text-[12px]"
            >
              <RefreshCw className="w-3.5 h-3.5" />
              重试保存
            </button>
          )}
          <button
            id="open-files-folder"
            type="button"
            disabled={!nativeAvailable}
            onClick={onOpenFolder}
            className="mac-btn-secondary !h-[30px] !px-3 text-[12px]"
          >
            <FolderOpen className="w-3.5 h-3.5" />
            打开文件夹
          </button>
        </div>
      </div>

      {archiveError && (
        <div className="rounded-xl border border-[var(--danger-line)] bg-[var(--danger-bg)] px-3.5 py-2.5 text-[12.5px] text-[var(--danger)]">
          {archiveError}
        </div>
      )}

      {localApi && isOwner && (
        <LocalMeetingMaterials key={meeting.id} api={localApi} meetingId={meeting.id} />
      )}

      {/* Primary document cards: Summary & Full Transcript */}
      <div className="grid grid-cols-[repeat(auto-fit,minmax(240px,1fr))] gap-3">
        {/* Summary card */}
        <div className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-4 space-y-2.5">
          <div className="flex items-start justify-between gap-2">
            <div className="flex items-center gap-2 shrink-0">
              <FileText className="w-4 h-4 text-[var(--accent)] shrink-0" />
              <span className="text-[14px] font-semibold text-[var(--text)] whitespace-nowrap">会议纪要</span>
            </div>
            <span className="text-[11.5px] text-[var(--muted)] text-right">
              {summary.label}
            </span>
          </div>
          {summary.message && (
            <p className="text-[12px] text-[var(--danger)] bg-[var(--danger-bg)] rounded-lg px-2.5 py-1.5">
              {summary.message}
            </p>
          )}
          <div className="flex flex-wrap gap-2 pt-1">
            <button
              type="button"
              aria-pressed={previewKind === 'summary' && !previewFailed}
              disabled={previewKind === 'summary' && !previewFailed}
              onClick={() => void onOpenPreview('summary')}
              className="mac-btn-primary !h-[28px] !px-3 text-[12px]"
            >
              阅读纪要
            </button>
            {isOwner && (
              <button
                id="summary-revision-open"
                type="button"
                onClick={onOpenSummaryRevision}
                className="mac-btn-secondary !h-[28px] !px-3 text-[12px]"
              >
                <Pencil className="w-3 h-3" />
                修订纪要
              </button>
            )}
            {isOwner && (
              <button
                id="summary-memory-feedback"
                type="button"
                onClick={onOpenSummaryFeedback}
                className="mac-btn-secondary !h-[28px] !px-3 text-[12px]"
              >
                <MessageSquarePlus className="w-3 h-3" />
                反馈写法
              </button>
            )}
            {isOwner && (
              <SummaryAction
                key={summary.confirmationKey ?? meeting.id}
                action={summary.action}
                confirmUncertain={summary.confirmationKey !== null}
                onOpenSettings={onOpenSettings}
                onOpenPermissions={onOpenPermissions}
                onGenerate={onRegenerateSummary}
              />
            )}
          </div>
        </div>

        {/* Transcript card */}
        <div className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-4 space-y-2.5">
          <div className="flex items-start justify-between gap-2">
            <div className="flex items-center gap-2 shrink-0">
              <FileText className="w-4 h-4 text-[var(--muted)] shrink-0" />
              <span className="text-[14px] font-semibold text-[var(--text)] whitespace-nowrap">完整转写</span>
            </div>
            <span className="text-[11.5px] text-[var(--muted)] whitespace-nowrap shrink-0">Markdown</span>
          </div>
          {isOwner && meeting.transcript_reading && onTranscriptReading && (
            <TranscriptReadingActions key={meeting.id} reading={meeting.transcript_reading}
              nativeAvailable={nativeAvailable} onAction={onTranscriptReading} evidenceReady={readingEvidenceReady} />
          )}
          {namedReading}
          <p className="text-[12.5px] text-[var(--muted)]">
            原始转写含时间戳、音源标记及已保存的原话更正。
          </p>
          <div className="flex flex-wrap gap-2 pt-1">
            <button
              type="button"
              aria-pressed={previewKind === 'transcript' && !previewFailed}
              disabled={previewKind === 'transcript' && !previewFailed}
              onClick={() => void onOpenPreview('transcript')}
              className="mac-btn-secondary !h-[28px] !px-3 text-[12px]"
            >
              在线预览
            </button>
            <button
              id="download-transcript"
              type="button"
              onClick={() => void onDownloadTranscript()}
              className="mac-btn-secondary !h-[28px] !px-3 text-[12px]"
            >
              <Download className="w-3 h-3" />
              导出完整转写 .md
            </button>
          </div>
        </div>
      </div>

      {/* Merged audio & track recordings */}
      {(merged || recordings.length > 0) && (
        <div className="rounded-[14px] border border-[var(--line)] bg-[var(--raised)] shadow-[0_1px_2px_rgba(15,23,42,0.035)] dark:shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] p-4 space-y-3">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <AudioLines className="w-4 h-4 text-[var(--accent)]" />
              <h3 className="text-[13.5px] font-semibold text-[var(--text)]">会议录音</h3>
            </div>
            {canTriggerMerge && (
              <button
                type="button"
                disabled={merging}
                onClick={() => void handleMerge()}
                className="mac-btn-primary !h-[28px] !px-3 text-[12px]"
              >
                {merging ? '正在合成…' : '合成完整音频'}
              </button>
            )}
          </div>

          {merged && (
            <div className="flex items-center justify-between gap-3 rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3.5 py-2.5">
              <div className="min-w-0">
                <div className="text-[13px] font-medium text-[var(--text)]">完整会议音频（M4A）</div>
                <div className="text-[12px] text-[var(--muted)] mono-num">
                  {[
                    merged.state === 'saved'
                      ? '已合成'
                      : merged.state === 'merging'
                        ? '正在合成…'
                        : merged.error || merged.state || '待合成',
                    merged.duration_ms ? meetingDurationText(Math.round(merged.duration_ms / 1000)) : '',
                    merged.bytes ? formatBytes(merged.bytes) : '',
                  ]
                    .filter(Boolean)
                    .join(' · ')}
                </div>
                {Boolean(merged.alignment_warning) && (
                  <p className="text-[11.5px] text-[var(--warning)] mt-0.5">
                    历史分轨时长存在差异，播放时请注意声画/人声对齐。
                  </p>
                )}
              </div>
              {merged.state === 'saved' && nativeAvailable && (
                <button
                  type="button"
                  onClick={() => onOpenRecording('merged')}
                  className="mac-btn-primary !h-[28px] !px-3 text-[12px] shrink-0"
                >
                  <Play className="w-3 h-3" />
                  打开播放
                </button>
              )}
            </div>
          )}

          {recordings.length > 0 && (
            <div className="space-y-2">
              {recordings.map((rec) => {
                const playable = ['saved', 'partial'].includes(rec.state || '')
                const sourceName =
                  rec.source
                    ? SPEECH_SOURCE_LABELS[rec.source] || rec.source
                    : (rec.sources || []).map((s) => SPEECH_SOURCE_LABELS[s] || s).join('＋') || '录音轨'
                return (
                  <div
                    key={rec.id}
                    className="flex items-center justify-between gap-3 rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3.5 py-2.5"
                  >
                    <div className="flex items-center gap-2.5 min-w-0">
                      <FileAudio className="w-4 h-4 text-[var(--muted)] shrink-0" />
                      <div className="min-w-0">
                        <div className="text-[13px] font-medium text-[var(--text)] truncate">
                          {sourceName}
                        </div>
                        <div className="text-[11.5px] text-[var(--muted)] mono-num">
                          {[
                            rec.state === 'saved'
                              ? '已保存'
                              : rec.state === 'partial'
                                ? '部分保存'
                                : rec.error || rec.state || '处理中',
                            rec.duration_ms
                              ? meetingDurationText(Math.round(rec.duration_ms / 1000))
                              : '',
                            rec.bytes ? formatBytes(rec.bytes) : '',
                          ]
                            .filter(Boolean)
                            .join(' · ')}
                        </div>
                      </div>
                    </div>
                    <div className="flex items-center gap-1.5 shrink-0">
                      {playable && nativeAvailable && (
                        <>
                          <button
                            type="button"
                            onClick={() => onOpenRecording(rec.id)}
                            className="mac-btn-secondary !h-[28px] !px-2.5 text-[12px]"
                          >
                            <Play className="w-3 h-3" />
                            播放
                          </button>
                          <button
                            type="button"
                            onClick={() => onRetranscribeRecording(rec.id)}
                            className="mac-btn-secondary !h-[28px] !px-2.5 text-[12px]"
                          >
                            重新转写
                          </button>
                        </>
                      )}
                    </div>
                  </div>
                )
              })}
            </div>
          )}
        </div>
      )}

      {/* Inline File Preview */}
      {previewKind && (
        <div
          id="meeting-file-preview"
          className="rounded-2xl border border-[var(--border)] bg-[var(--surface)] overflow-hidden"
        >
          <div className="px-4 py-3 border-b border-[var(--line)] bg-[var(--panel)]/65 flex items-center justify-between gap-2">
            <h3 className="text-[13.5px] font-semibold text-[var(--text)]">{previewTitle}</h3>
            <div className="flex items-center gap-2">
              {previewKind === 'summary' && isOwner && (
                <>
                  <button
                    type="button"
                    onClick={onOpenSummaryRevision}
                    className="text-[12px] font-medium text-[var(--accent-ink)] hover:underline"
                  >
                    修订纪要
                  </button>
                  <button
                    type="button"
                    onClick={onOpenSummaryFeedback}
                    className="text-[12px] text-[var(--body-ink)] hover:underline"
                  >
                    反馈写法
                  </button>
                </>
              )}
              <button
                type="button"
                onClick={onClosePreview}
                className="text-[12px] text-[var(--muted)] hover:text-[var(--text)]"
              >
                收起预览
              </button>
            </div>
          </div>
          <div className="p-5">
            {previewLoading ? (
              <p className="text-[13px] text-[var(--muted)]">正在加载内容…</p>
            ) : previewFailed ? (
              <div role="alert" className="flex items-center justify-between gap-3 text-[13px]">
                <span className="text-[var(--danger)]">文件读取失败</span>
                <button
                  type="button"
                  className="mac-btn-secondary"
                  onClick={() => void onOpenPreview(previewKind)}
                >
                  重新读取
                </button>
              </div>
            ) : previewContent ? (
              <MarkdownView content={previewContent} generatedHeading={{
                titles: previewKind === 'summary'
                  ? [meeting.title, meeting.summary?.visible_title] : [meeting.title],
                suffix: previewKind === 'summary' ? ' · 会议纪要' : ' · 全量转录',
              }} />
            ) : (
              <p className="text-[13px] text-[var(--muted)]">暂无可展示的文件内容。</p>
            )}
          </div>
        </div>
      )}
    </section>
  )
}
