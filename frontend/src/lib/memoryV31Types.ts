export interface LocalOnlySwitchNativeState {
  meetingId: string
  captureEpoch: string
  state: 'stopping_external' | 'local_only' | 'pending_verification' | 'normal' | string
  label: string
  cloudStopped: boolean
  bufferCleared: boolean
  fallbackProvider: 'qwen_local' | 'apple_local' | 'local_asr_unavailable' | string | null
  reason: string | null
}

export interface LocalOnlyStatusResponse {
  active: boolean
  state: 'normal' | 'stopping_external' | 'local_only' | 'pending_verification' | string
  ui_label?: string
  verified?: boolean
  authorization_generation?: number
  expected_capture_epoch?: string | null
  verification_reason?: string | null
  receipt?: Record<string, unknown> | null
  restricted_segment_count?: number
  restricted_segment_ids?: string[]
  post_meeting_restricted_locked?: boolean
  has_resumed_from_local_only?: boolean
  resume_gen?: number
  text_model_resume_gen?: number | null
  cloud_audio_resume_gen?: number | null
  text_model_resumed?: boolean
  cloud_audio_resumed?: boolean
  channels_enabled?: Record<string, boolean>
  text_model_sendable_segment_ids?: string[]
  cloud_audio_sendable_segment_ids?: string[]
  last_restored_outbound_summary?: string | null
  switched_at?: number | null
  verified_at?: number | null
  restored_at?: number | null
}

export interface BusinessMemoryCapabilities {
  in_meeting_local?: boolean
  in_meeting_model?: boolean
  live_reminder?: boolean
  post_meeting_extract?: boolean
  post_meeting_delta?: boolean
  history_catalog?: boolean
  local_timeline?: boolean
  ask_evolution?: boolean
  pause_new_learning?: boolean
}

export interface RecipientIdentityInfo {
  recipient_id?: string | null
  name?: string | null
  interface?: string | null
  base_url?: string | null
  endpoint?: string | null
}

export interface ContinuitySourceRef {
  meeting_id?: string
  meeting_title?: string
  meeting_date?: string
  segment_id?: string
  quote?: string
  occurred_at?: string | number | null
  time_trusted?: boolean
  source_deleted?: boolean
  page?: number | string | null
  doc_title?: string | null
  [key: string]: unknown
}

export interface PreMeetingSummaryPayload {
  lines: string[]
  source_refs?: ContinuitySourceRef[]
  status?: string
  status_label?: string
  issue_id?: string | null
  [key: string]: unknown
}

export interface ActiveInMeetingReminder {
  id: string
  reminder_id?: string
  issue_id?: string
  aspect_key?: string
  scope?: string
  active_version?: string | number
  alert_kind?: string
  title?: string
  headline?: string
  body?: string
  summary?: string
  status_label?: string
  trigger_segment_id?: string | null
  source_refs?: ContinuitySourceRef[]
  created_at?: number
  [key: string]: unknown
}

export interface PendingUndoRecord {
  operation_id?: string
  undo_token: string
  expires_at?: number
  remaining_seconds?: number
  label?: string
  issue_id?: string
  target_id?: string
  [key: string]: unknown
}

export interface PrivateContinuityDeltaItem {
  issue_id: string
  subject?: string
  aspect_key?: string
  scope?: string
  status?: string
  badge?: string
  is_backfill?: boolean
  source_invalidated?: boolean
  previous?: string | null
  previous_quotes?: ContinuitySourceRef[]
  current?: string | null
  current_quotes?: ContinuitySourceRef[]
  unconfirmed?: string | null
  [key: string]: unknown
}

export interface MeetingContinuityPayload {
  meeting_id: string
  display_shared?: boolean
  consent_mode?: 'legacy' | 'enabled' | 'revoked' | string
  initiative_id?: string | null
  initiative?: string | null
  pre_meeting_summary?: PreMeetingSummaryPayload | null
  active_reminders?: ActiveInMeetingReminder[]
  pending_undo?: PendingUndoRecord | null
  private_delta?: PrivateContinuityDeltaItem[]
  event_seq?: number
  [key: string]: unknown
}

export interface IssueTimelineEntry {
  id: string
  fact_id?: string
  version?: number
  modality?: 'proposed' | 'confirmed' | 'qualified' | 'progress' | string
  relation?: string | null
  scope?: string
  value?: string
  text?: string
  reason?: string | null
  owner_note?: string | null
  occurred_at?: string | null
  effective_from?: string | null
  effective_to?: string | null
  time_source?: string | null
  time_trusted?: boolean
  is_backfill?: boolean
  validity_status?: string
  validity_label?: string
  source_invalidated?: boolean
  origin?: 'learned' | 'manual' | 'corrected' | string
  qualifiers?: Array<{ role?: string; text?: string; [key: string]: unknown }>
  source_refs?: ContinuitySourceRef[]
  [key: string]: unknown
}

export interface BusinessMemoryIssueRecord {
  issue_id: string
  subject?: string
  aspect_key?: string
  scope?: string
  status: string
  status_label: string
  source_invalidated?: boolean
  pinned?: boolean
  current_summary?: string
  current_value?: string
  auto_expand_history?: boolean
  matched_version_ids?: string[]
  timeline: IssueTimelineEntry[]
  [key: string]: unknown
}

export interface BusinessMemoryIssueGroup {
  initiative_id: string
  initiative: string
  issue_count: number
  issues: BusinessMemoryIssueRecord[]
}

export interface MemoryRecoveryItem {
  job_id: string
  meeting_id?: string
  meeting_title?: string
  status?: string
  dispatch_state?: string
  category:
    | 'outcome_unknown'
    | 'completed'
    | 'not_sent'
    | 'endpoint_changed'
    | 'quota_exceeded'
    | 'missing_source'
    | 'offline'
    | string
  state_label: string
  error?: string | null
  recipient_id?: string | null
  allowed_actions?: string[]
  updated_at?: number
}

export interface MemoryCleanupRecord {
  cleanup_id?: string
  id?: string
  issue_id?: string
  target_id?: string
  status: 'cleaning' | 'cleaned' | 'failed' | string
  status_label?: string
  remaining_count?: number
  updated_at?: number
  [key: string]: unknown
}

export interface BusinessMemoryIssuesResponse {
  consent_mode?: 'legacy' | 'enabled' | 'revoked' | string
  cross_meeting_assist?: boolean
  optin_dismissed_keep_old?: boolean
  capabilities?: BusinessMemoryCapabilities
  recipient_identity?: RecipientIdentityInfo | null
  groups: BusinessMemoryIssueGroup[]
  other_entries?: Array<Record<string, unknown>>
  recovery_items?: MemoryRecoveryItem[]
  cleanups?: MemoryCleanupRecord[]
  [key: string]: unknown
}

export interface MemoryCorrectionPayload {
  action: 'ignore' | 'wrong_link' | 'undo_correction' | 'edit' | 'pin' | 'revoke' | 'forget' | 'relink'
  target_id?: string
  issue_id?: string
  aspect_key?: string
  scope?: string
  meeting_id?: string
  segment_id?: string
  reminder_id?: string
  alert_kind?: string
  feature_key?: string
  undo_token?: string
  expected_version?: number
  value?: string
  owner_note?: string
  pinned?: boolean
  reason?: string
}

export interface MemoryCorrectionResponse {
  ok?: boolean
  action?: string
  operation_id?: string
  undo_token?: string | null
  undo_expires_at?: number | null
  cleanup?: MemoryCleanupRecord | null
  cleanup_status?: string | null
  message?: string
  [key: string]: unknown
}

export interface MinutesSyncMemoryCorrectionPayload {
  issue_id?: string
  subject?: string
  aspect_key?: string
  scope?: string
  baseline_text?: string
  edited_text: string
  anchor_segment_id?: string
  dry_run?: boolean
}

export interface MinutesSyncMemoryCorrectionResponse {
  substantive_change: boolean
  synced: boolean
  fact_id?: string | null
  issue_id?: string | null
  diff?: {
    before?: string | null
    after?: string | null
    aspect_key?: string | null
    scope?: string | null
    [key: string]: unknown
  } | null
  message?: string
}
