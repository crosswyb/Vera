import { TranscriptReadingActions, type ReadingAction } from './TranscriptReadingActions'
import { LocalMeetingMaterials, type LocalApi } from './LocalMeetingMaterials'
import { memo, useCallback, useLayoutEffect, useMemo, useRef, useState } from 'react'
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
import { VaultMeetingTools } from './VaultMeetingTools'
import { useVirtualWindow } from '../../hooks/useVirtualWindow'
import { postNative } from '../../lib/nativeBridge'
import type { CapabilitiesInfo, MeetingRecord, MergedAudioInfo, RecordingInfo } from '../../lib/types'
import {
  formatBytes,
  meetingDurationText,
  SPEECH_SOURCE_LABELS,
  summaryPresentation,
} from '../../lib/format'

const RAW_ENUM_RE = /^[a-z0-9_:-]+$/i

const MERGED_AUDIO_STATE_LABELS: Record<string, string> = {
  pending: '等待合成…',
  merging: '正在合成…',
  saved: '已合成',
  failed: '合成未完成',
}

const RECORDING_STATE_LABELS: Record<string, string> = {
  recording: '正在录音…',
  copying: '正在导入…',
  saved: '已保存',
  partial: '部分保存',
  missing: '未录到有效音频',
  failed: '录音保存未完成',
}

const RECORDING_ARCHIVE_STATE_LABELS: Record<string, string> = {
  pending: '等待归档转码…',
  converting: '正在转码 M4A…',
  cleanup: '正在整理归档…',
  saved: '已归档 M4A',
  failed: '归档转码未完成',
  cleanup_failed: '原始音频清理未完成',
}

function localizedMessage(text: string | undefined, fallback: string): string {
  const trimmed = text?.trim()
  if (!trimmed || RAW_ENUM_RE.test(trimmed)) return fallback
  return trimmed
}

function mergedAudioStatusText(merged: MergedAudioInfo): string {
  if (merged.state === 'saved') return '已合成'
  if (merged.state === 'merging') return '正在合成…'
  if (merged.state === 'pending') return '等待合成…'
  if (merged.error) return localizedMessage(merged.error, '合成未完成')
  if (merged.state && MERGED_AUDIO_STATE_LABELS[merged.state]) {
    return MERGED_AUDIO_STATE_LABELS[merged.state]
  }
  return '待合成'
}

function recordingStatusText(rec: RecordingInfo, meetingEnded: boolean): string {
  if (rec.recovery_pending) return '录音待核验'
  if (rec.state === 'recording' || rec.state === 'copying' || rec.state === 'missing') {
    return RECORDING_STATE_LABELS[rec.state]
  }
  if (rec.state === 'failed') {
    return localizedMessage(rec.error, RECORDING_STATE_LABELS.failed)
  }
  if (rec.archive_state === 'failed' || rec.archive_state === 'cleanup_failed') {
    return localizedMessage(
      rec.archive_error,
      RECORDING_ARCHIVE_STATE_LABELS[rec.archive_state],
    )
  }
  if (rec.archive_state === 'converting' || rec.archive_state === 'cleanup') {
    return RECORDING_ARCHIVE_STATE_LABELS[rec.archive_state]
  }
  if (meetingEnded && rec.archive_state === 'pending' && (rec.state === 'saved' || rec.state === 'partial')) {
    return RECORDING_ARCHIVE_STATE_LABELS.pending
  }
  if (rec.state === 'saved') return RECORDING_STATE_LABELS.saved
  if (rec.state === 'partial') return RECORDING_STATE_LABELS.partial
  if (rec.error) return localizedMessage(rec.error, '处理未完成')
  if (rec.state && RECORDING_STATE_LABELS[rec.state]) {
    return RECORDING_STATE_LABELS[rec.state]
  }
  return '处理中'
}

function resolveArchiveError(
  meeting: MeetingRecord,
  recordings: RecordingInfo[],
  merged: MergedAudioInfo | undefined,
  isOwner: boolean,
): string {
  if (meeting.archive_error?.trim() && !RAW_ENUM_RE.test(meeting.archive_error.trim())) {
    return meeting.archive_error.trim()
  }
  if (!isOwner || meeting.state !== 'ended') return ''
  const failedTrack = recordings.find(
    (r) =>
      r.archive_state === 'failed' ||
      r.archive_state === 'cleanup_failed' ||
      Boolean(r.archive_error?.trim()),
  )
  if (failedTrack) {
    return localizedMessage(
      failedTrack.archive_error,
      failedTrack.archive_state === 'cleanup_failed'
        ? '录音已转码保存，但原始音频清理未完成，请重试保存。'
        : '录音归档转码未完成，请检查文件夹权限和可用空间后重试。',
    )
  }
  if (merged?.state === 'failed') {
    return localizedMessage(
      merged.error,
      '完整会议音频合成未完成，请检查文件夹权限和可用空间后重试。',
    )
  }
  if (meeting.base_files?.minutes_document?.state === 'outdated') {
    return '会议已改名。重试保存会按新标题另存本机副本，原文件会保留。'
  }
  if (['pending', 'save_failed'].includes(meeting.base_files?.minutes_document?.state ?? '')) {
    return '最新纪要保存在 Vera 中，尚未写入会议文件夹。请检查目录权限和可用空间。'
  }
  if (meeting.base_files?.summary?.state === 'save_failed' && !meeting.summary?.document_revision) {
    return '纪要文件未写入，请检查文件夹权限和可用空间。'
  }
  if (meeting.base_files?.minutes_v2?.state === 'save_failed' && !meeting.summary?.document_revision) {
    return '新版纪要文件未写入，请检查文件夹权限和可用空间。'
  }
  if (meeting.base_files?.transcript?.state === 'save_failed') {
    return '转写文件未写入，请检查文件夹权限和可用空间。'
  }
  if (meeting.index_state === 'save_failed') {
    return '会议索引未写入，请检查文件夹权限和可用空间。'
  }
  return ''
}

export interface MeetingFilesPaneProps {
  hasTranscript?: boolean
  namedReading?: React.ReactNode
  localApi?: LocalApi
  meeting: MeetingRecord
  capabilities?: CapabilitiesInfo
  onOpenPermissions?: () => void
  onOpenObsidianSettings?: () => void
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
  onReadDocument?: () => void
}

const RECORDINGS_VIRTUAL_THRESHOLD = 40
const EMPTY_RECORDINGS: RecordingInfo[] = []

export const MeetingFilesPane = memo(function MeetingFilesPane({
  namedReading,
  hasTranscript,
  localApi,
  meeting,
  capabilities,
  onOpenPermissions,
  onOpenSettings,
  onOpenObsidianSettings,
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
  onReadDocument,
}: MeetingFilesPaneProps) {
  const [merging, setMerging] = useState(false)
  const [retryingArchive, setRetryingArchive] = useState(false)
  const panelScrollRef = useRef<HTMLElement | null>(null)
  const recordingsListRef = useRef<HTMLDivElement | null>(null)

  const recordings = meeting.recordings ?? EMPTY_RECORDINGS
  const meetingEnded = meeting.state === 'ended'
  const merged = meeting.merged_audio

  const { playableLiveCount, hasActiveTrackCapture, recordingItems } = useMemo(() => {
    let playableCount = 0
    let activeCapture = false
    const items = new Array<{
      rec: RecordingInfo
      playable: boolean
      sourceName: string
      metaText: string
    }>(recordings.length)
    for (let i = 0; i < recordings.length; i++) {
      const rec = recordings[i]
      const state = rec.state || ''
      const playable = state === 'saved' || state === 'partial'
      if (playable && (!rec.source || rec.source === 'system' || rec.source === 'microphone')) {
        playableCount += 1
      }
      if (state === 'recording' || state === 'copying') {
        activeCapture = true
      }
      const sourceName = rec.source
        ? SPEECH_SOURCE_LABELS[rec.source] || rec.source
        : (rec.sources || []).map((s) => SPEECH_SOURCE_LABELS[s] || s).join('＋') || '录音轨'
      const parts: string[] = [recordingStatusText(rec, meetingEnded)]
      if (rec.duration_ms) parts.push(meetingDurationText(Math.round(rec.duration_ms / 1000)))
      if (rec.bytes) parts.push(formatBytes(rec.bytes))
      items[i] = {
        rec,
        playable,
        sourceName,
        metaText: parts.join(' · '),
      }
    }
    return {
      playableLiveCount: playableCount,
      hasActiveTrackCapture: activeCapture,
      recordingItems: items,
    }
  }, [recordings, meetingEnded])

  const getRecordingKey = useCallback(
    (idx: number) => recordingItems[idx]?.rec.id ?? String(idx),
    [recordingItems],
  )

  const recordingsVirtual = useVirtualWindow({
    count: recordingItems.length,
    estimateSize: 60,
    itemGap: 8,
    scrollRef: panelScrollRef,
    listRef: recordingsListRef,
    overscan: 8,
    threshold: RECORDINGS_VIRTUAL_THRESHOLD,
    resetKey: meeting.id,
    resetScroll: false,
    getItemKey: getRecordingKey,
  })

  const bindRecordingsScroll = recordingsVirtual.scrollRef
  useLayoutEffect(() => {
    if (recordingsVirtual.isVirtualized && panelScrollRef.current) {
      bindRecordingsScroll(panelScrollRef.current)
    }
  }, [recordingsVirtual.isVirtualized, bindRecordingsScroll])

  const pendingReview = recordings.some(rec => rec.recovery_pending)
  const canTriggerMerge =
    !pendingReview &&
    isOwner &&
    meetingEnded &&
    meeting.input_kind !== 'audio_file' &&
    !hasActiveTrackCapture &&
    merged?.state !== 'saved' &&
    merged?.state !== 'merging' &&
    merged?.state !== 'pending' &&
    playableLiveCount >= 2
  const summary = useMemo(() => summaryPresentation(meeting, capabilities), [meeting, capabilities])
  const documentState = meeting.base_files?.minutes_document?.state
  const documentLabel = !onReadDocument ? summary.label
    : meeting.summary?.basis_stale ? '转写已更新'
    : meeting.summary?.document_revision
      ? (documentState === 'saved' ? '已写入本机会议文件夹' : '已保存在 Vera')
      : meeting.summary?.minutes_v2_revision ? '已保存的核对结果'
      : meeting.summary?.has_result ? '已保留原纪要'
      : ['pending', 'running'].includes(meeting.summary?.state ?? '') ? '正在整理'
      : meeting.summary?.state === 'failed' ? '本次整理未完成' : '尚未生成'
  const archiveError = useMemo(
    () => resolveArchiveError(meeting, recordings, merged, isOwner),
    [meeting, recordings, merged, isOwner],
  )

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
      ref={panelScrollRef}
      id="meeting-files-panel"
      aria-labelledby="meeting-files-heading"
      data-glass-skip=""
      className="h-full min-h-0 overflow-y-auto vera-scroll px-5 py-4 space-y-4 bg-[var(--surface)]"
    >
      {/* Header */}
      <div className="flex items-center justify-between gap-3">
        <div>
          <h2 id="meeting-files-heading" className="text-[15px] font-semibold text-[var(--text)]">
            会议文件与纪要
          </h2>
          <p className="text-[12.5px] text-[var(--muted)] mt-0.5">
            {onReadDocument ? '在本机查看会议文件和保存状态。' : localizedMessage(
              meeting.archive_state,
              '转写、纪要、录音与查证文档会自动归档到本场会议文件夹。',
            )}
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
        <LocalMeetingMaterials
          key={meeting.id}
          api={localApi}
          meetingId={meeting.id}
          scrollContainerRef={panelScrollRef}
        />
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
              {documentLabel}
            </span>
          </div>
          {!onReadDocument && summary.message && (
            <p className="text-[12px] text-[var(--danger)] bg-[var(--danger-bg)] rounded-lg px-2.5 py-1.5">
              {summary.message}
            </p>
          )}
          <div className="flex flex-wrap gap-2 pt-1">
            <button
              type="button"
              aria-pressed={onReadDocument ? undefined : previewKind === 'summary' && !previewFailed}
              disabled={!onReadDocument && previewKind === 'summary' && !previewFailed}
              onClick={onReadDocument ?? (() => void onOpenPreview('summary'))}
              className="mac-btn-primary !h-[28px] !px-3 text-[12px]"
            >
              阅读纪要
            </button>
            {isOwner && onReadDocument && meeting.summary?.legacy_revisions && (
              <button type="button" onClick={onOpenSummaryRevision}
                className="mac-btn-secondary !h-[28px] !px-3 text-[12px]">旧版人工修订</button>
            )}
            {isOwner && !onReadDocument && (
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
            {isOwner && !onReadDocument && (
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
            {isOwner && !onReadDocument && (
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
            {pendingReview && nativeAvailable && isOwner && (
              <button type="button" className="mac-btn-secondary" onClick={() => postNative({action: 'retryRecordingReview', meetingId: meeting.id})}>
                重试核验
              </button>
            )}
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
                    mergedAudioStatusText(merged),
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

          {recordingItems.length > 0 && (
            <div ref={recordingsListRef} className="flex flex-col">
              {recordingsVirtual.paddingTop > 0 && (
                <div aria-hidden="true" className="shrink-0" style={{ height: recordingsVirtual.paddingTop }} />
              )}
              {(recordingsVirtual.isVirtualized
                ? recordingItems.slice(recordingsVirtual.startIndex, recordingsVirtual.endIndex)
                : recordingItems
              ).map((item, offset) => {
                const absIdx = recordingsVirtual.isVirtualized
                  ? recordingsVirtual.startIndex + offset
                  : offset
                const { rec, playable, sourceName, metaText } = item
                return (
                  <div
                    key={rec.id}
                    className={`${absIdx < recordingItems.length - 1 ? 'mb-2 ' : ''}flex items-center justify-between gap-3 rounded-xl border border-[var(--line)] bg-[var(--surface)] px-3.5 py-2.5`}
                  >
                    <div className="flex items-center gap-2.5 min-w-0">
                      <FileAudio className="w-4 h-4 text-[var(--muted)] shrink-0" />
                      <div className="min-w-0">
                        <div className="text-[13px] font-medium text-[var(--text)] truncate">
                          {sourceName}
                        </div>
                        <div className="text-[11.5px] text-[var(--muted)] mono-num">
                          {metaText}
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
              {recordingsVirtual.paddingBottom > 0 && (
                <div aria-hidden="true" className="shrink-0" style={{ height: recordingsVirtual.paddingBottom }} />
              )}
            </div>
          )}
        </div>
      )}

      {isOwner && localApi && meetingEnded && meeting.mode !== 'demo' && nativeAvailable && capabilities?.minutes_v2 && (
        <VaultMeetingTools api={localApi} meetingId={meeting.id} onSettings={onOpenObsidianSettings}
          hasTranscript={hasTranscript} hasNamedReading={!!namedReading} />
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
              {previewKind === 'summary' && isOwner && !onReadDocument && (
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
              <MarkdownView
                content={previewContent}
                scrollContainerRef={panelScrollRef}
                generatedHeading={{
                  titles: previewKind === 'summary'
                    ? [meeting.title, meeting.summary?.visible_title] : [meeting.title],
                  suffix: previewKind === 'summary' ? ' · 会议纪要' : ' · 全量转录',
                }}
              />
            ) : (
              <p className="text-[13px] text-[var(--muted)]">暂无可展示的文件内容。</p>
            )}
          </div>
        </div>
      )}
    </section>
  )
})
