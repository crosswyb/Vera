export * from './memoryV31Types'
import type {
  BusinessMemoryCapabilities,
  LocalOnlyStatusResponse as BaseLocalOnlyStatusResponse,
  LocalOnlySwitchNativeState as BaseLocalOnlySwitchNativeState,
  MeetingContinuityPayload,
  RecipientIdentityInfo,
} from './memoryV31Types'

export interface CloudSpeechTargetInfo {
  provider?: string
  destination?: string
  settings_revision?: number
  capture_epoch?: string
  sources?: string[]
}

export interface ResumeLocalOnlyOptions {
  resumeTextModel: boolean
  resumeCloudAudio: boolean
  captureEpoch?: string
  speechProvider?: string
  speechDestination?: string
  speechSettingsRevision?: number
  speechSources?: string[]
}

export interface LocalOnlySwitchNativeState
  extends Omit<BaseLocalOnlySwitchNativeState, 'state'> {
  state:
    | 'stopping_external'
    | 'local_only'
    | 'pending_verification'
    | 'resuming_cloud'
    | 'normal'
    | string
}

export interface LocalOnlyStatusResponse extends BaseLocalOnlyStatusResponse {
  cloud_speech_target?: CloudSpeechTargetInfo | null
}

export type RouteKind = 'meetings' | 'materials' | 'meeting' | 'vera' | 'guide' | 'settings'
export type SettingsTabKey = 'start' | 'audio' | 'ai' | 'memory' | 'speaker' | 'obsidian' | 'feishu' | 'general' | 'output'
export type MeetingTabKey = 'transcript' | 'summary' | 'questions' | 'files'
export type DetailTabKey = 'answer' | 'sources' | 'document'
export type ThemePreference = 'system' | 'light' | 'dark'
export type LayoutPreference = 'a' | 'b'
export type DensityPreference = 'comfortable' | 'compact'
export type AudioSourceKind = 'system' | 'microphone' | 'both'

export interface MemberInfo {
  id?: string
  name?: string
  role: 'owner' | 'member' | 'agent' | string
}

export interface ModelConsent {
  fetch_url?: string
  recipient_id: string
  name: string
  base_url: string
}

export interface PostMinutesChoice {
  enabled: boolean
  version: string
  recipient: string | null
}

export interface MeetingDefaultsInfo {
  post_minutes?: PostMinutesChoice & {
    configured: boolean
    suggested: boolean
    changed: boolean
    name: string
    base_url: string
    updated_at?: number | null
  }
  configured?: boolean
  audio_source?: AudioSourceKind
  model: boolean
  search: boolean
  auto_search: boolean
  auto_summary?: boolean
  model_recipient?: string | null
  search_recipient?: string | null
  model_recipient_changed?: boolean
  search_recipient_changed?: boolean
  updated_at?: number | null
}

export interface CapabilitiesInfo {
  minutes_v2?: boolean
  meeting_defaults?: MeetingDefaultsInfo
  model_consent?: ModelConsent
  search_consent?: ModelConsent
  reasoning?: boolean
  search?: boolean
  model_enabled?: boolean
  search_enabled?: boolean
  speech_provider?: string
  speech_file_provider?: string
  feishu?: boolean
  business_memory?: boolean
  speaker_attribution_version?: number
  speaker_attribution_review?: boolean
  speaker_profiles_review?: boolean
  speaker_live_match_create?:boolean
  speaker_live_match_review?:boolean
  speaker_live_match_enrollment?:boolean
  speaker_match_review?: boolean
  speaker_audit_binding_review?: boolean
  speaker_cleanup_available?: boolean
  speaker_confirmed_evidence_review?: boolean
  speaker_local_available?: boolean
  speaker_local_enabled?: boolean
  memory_learning_quality_trial?: boolean
  topics_enabled?: boolean
  topic_ask_enabled?: boolean
  [key: string]: unknown
}

export interface RecordingInfo {
  recovery_pending?: boolean
  id: string
  path?: string
  state?: string
  archive_state?: string
  archive_error?: string
  archive_error_code?: string
  source?: string
  sources?: string[]
  capture_epoch?: string
  epoch?: string
  duration_ms?: number
  bytes?: number
  created_at?: number
  updated_at?: number
  error?: string
  [key: string]: unknown
}

export type MeetingRecording = RecordingInfo

export interface MergedAudioInfo {
  state?: string
  path?: string
  duration_ms?: number
  bytes?: number
  error?: string
  can_merge?: boolean
  [key: string]: unknown
}

export interface AudioImportInfo {
  audio_digest?: string
  import_id?: string
  file_name?: string
  provider?: 'apple_local' | 'qwen_local' | 'dashscope' | 'deepseek' | string
  duration_ms?: number
  bytes?: number
  state?: 'processing' | 'completed' | 'failed' | 'cancelled' | 'interrupted' | string
  progress?: number
  processed_ms?: number
  failed_at_ms?: number
  resume_from_ms?: number
  resume_count?: number
  transcript_path?: string
  transcript_state?: string
  original_path?: string
  original_state?: string
  error?: string
  last_error?: string
  can_resume?: boolean
  [key: string]: unknown
}

export interface SummaryTermCorrectionRecord {
  question_id: string
  version: number
  original_title: string
  confirmed_title: string
  source_refs?: TranscriptReference[]
}

export interface SummaryStatusInfo {
  error_details?: { code?: string } | null
  minutes_v2_revision?: number
  minutes_v2_requested?: boolean
  legacy_revisions?: boolean
  has_result?: boolean
  minutes_mode?: 'draft' | 'verify'
  document_revision?: number
  document_epoch?: number
  state?: string
  generation?: number
  path?: string
  error?: string
  error_code?: string
  failure_reason?: string
  updated_at?: number
  version?: string
  visible_hash?: string
  visible_title?: string
  latest_fingerprint?: string
  term_corrections?: SummaryTermCorrectionRecord[]
  [key: string]: unknown
}

export interface SpeechAuthorizationInfo {
  settings_revision?: number
  source_revision?: number
  audio_digest?: string
  state?: 'authorized' | 'revoked' | string
  authorized?: boolean
  provider?: string
  kind?: string
  sources?: string[]
  custom_hotwords?: string[]
  vocabulary_destination?: string
  revision?: number
  destination?: string
  revoked?: boolean
  version?: number
  [key: string]: unknown
}

export interface MeetingPermissions {
  updated_at?: number
  model_recipient?: string
  model_recipient_changed?: boolean
  search_recipient?: string
  search_recipient_changed?: boolean
  model: boolean
  search: boolean
  auto_search: boolean
  auto_summary?: boolean
}

export type TranscriptReading =
  | { state: 'ready'; filename: string; version: number; segment_count: number }
  | { state: 'pending' | 'empty' }
  | { state: 'save_failed'; failure?: 'original' | 'html' | 'content' }

export interface BaseFileRecord {
  path?: string
  state?: string
  hash?: string
  updated_at?: number
  error?: string
}

export interface CaptureStatusInfo {
  state?: string
  status?: string
  source?: string
  code?: string
  interrupted_code?: string
  interrupted_epoch?: string
  level?: number
  updated_at?: number
}

export interface CaptureEpochInfo {
  state?: 'recording' | 'complete' | 'with_gaps' | 'no_audio' | 'failed' | string
  sources?: string[]
  provider?: string
  started_at?: number
  finished_at?: number
  gaps?: Array<{
    source?: string
    start_ms?: number | null
    end_ms?: number | null
    code?: string
  }>
  [key: string]: unknown
}

export interface DetectionFailure {
  code?: string
  http_status?: number
  provider_code?: string
}

export interface DetectionRetry {
  state?: string
  attempts?: number
  max_attempts?: number
}

export interface SceneGateState {
  mode: 'work' | 'listen' | 'user_override_work' | string
  segment_id?: string | null
  revision?: number | null
  quote_id?: string | null
  checked_event_seq?: number
  silenced_from_event_seq?: number | null
  checked_at?: number
  overridden_at?: number
}

export interface ClaimAuditSummary {
  state:
    | 'idle'
    | 'pending'
    | 'running'
    | 'completed'
    | 'failed'
    | 'permission_revoked'
    | 'outcome_unknown'
    | 'cancelled'
    | string
  generation: number
  doc_generation?: number
  run_generation?: number
  fingerprint?: string | null
  basis_stale?: boolean
  p0_count?: number
  p1_count?: number
  unresolved_p0_count?: number
  updated_at?: number | null
  error_details?: {
    stage?: string
    code?: string
    label?: string
    suggestion?: string
    message?: string
  } | null
}

export interface ClaimAuditSourceRef {
  segment_id: string
  revision: number
  audio_start_ms?: number | null
  occurred_at?: number | null
  quote: string
  segment_stale?: boolean
}

export interface ClaimAuditNumberWarning {
  value: string
  reason: string
}

export interface ClaimAuditItem {
  local_speaker_evidence?:{state:'bound_locally'|'needs_review';binding_version:number}
  id: string
  tier: 'P0' | 'P1'
  title: string
  impact: string
  route: 'internal' | 'clarify' | 'public' | 'mixed'
  needed_evidence: string
  origins: string[]
  source_refs: ClaimAuditSourceRef[]
  number_warnings?: ClaimAuditNumberWarning[]
  disposition: 'open' | 'ack' | 'dismissed' | 'promoted'
  promoted_question_id?: string | null
  updated_at?: number
}

export interface ClaimAuditDocument extends ClaimAuditSummary {
  meeting_id: string
  project_id?: string
  truncated_scope_note?: string | null
  items: ClaimAuditItem[]
}

export interface AuditPromoteContext {
  itemId: string
  generation: number
  route: ClaimAuditItem['route']
  sourceRefs: ClaimAuditSourceRef[]
  initialTitle: string
}

export interface MeetingRecord {
  post_minutes_enabled?: boolean
  mode?: string
  id: string
  title: string
  state: 'active' | 'ended' | string
  data_scope?: 'real' | 'synthetic' | string
  input_kind?: 'live' | 'audio_file' | string
  created_at?: number
  updated_at?: number
  ended_at?: number
  paused?: boolean
  research_paused?: boolean
  permissions?: MeetingPermissions
  occurred_at?: string | null
  time_source?: string | null
  time_trusted?: boolean
  time_precision?: string | null
  display_shared?: boolean
  local_only?: LocalOnlyStatusResponse | null
  continuity?: MeetingContinuityPayload | null
  recordings?: RecordingInfo[]
  capture_epochs?: Record<string, CaptureEpochInfo>
  merged_audio?: MergedAudioInfo
  audio_import?: AudioImportInfo
  audio_retranscription?: AudioImportInfo
  summary?: SummaryStatusInfo
  summary_state?: string
  scene_gate?: SceneGateState | null
  claim_audit?: ClaimAuditSummary | null
  base_files?: Record<string, BaseFileRecord>
  transcript_reading?: TranscriptReading
  capture?: CaptureStatusInfo
  speech_authorization?: SpeechAuthorizationInfo
  coordinator_error?: string | null
  coordinator_error_message?: string | null
  coordinator_error_details?: DetectionFailure | null
  coordinator_state?: string | null
  coordinator_retry?: DetectionRetry | null
  detection_service_error?: DetectionFailure | null
  detection_service_retry?: DetectionRetry | null
  archive_state?: string
  archive_error?: string
  transcript_path?: string
  summary_path?: string
  directory?: string
  output_directory?: string
  document_count?: number
  question_count?: number
  file_count?: number
  duration_ms?: number
  [key: string]: unknown
}

export interface MaterialItem {
  id: string
  meeting_id: string
  meeting_title?: string
  meeting_state?: string
  meeting_input_kind?: string
  question_id?: string
  title: string
  state?: string
  path?: string
  created_at?: number
  updated_at?: number
  kind?: string
  [key: string]: unknown
}

export type FeishuPendingStatus = 'ok' | 'unknown'

export interface FeishuPendingJob {
  job_id: string
  state: 'awaiting' | 'unknown' | string
  version: number
  generation: number
}

export type FeishuConfirmationStatus =
  | 'none'
  | 'self_needs_confirmation'
  | 'system_cannot_send'

export interface FeishuNeedsConfirmation {
  status: FeishuConfirmationStatus
  self_needs_confirmation: boolean
  system_cannot_send: boolean
}

export interface HomeResponse {
  member: MemberInfo
  project?: {
    name?: string
    output_root?: string
    retention_days?: number
    [key: string]: unknown
  }
  meetings: MeetingRecord[]
  deletion_status?: MeetingRecord[]
  materials: MaterialItem[]
  capabilities: CapabilitiesInfo
  feishu_needs_confirmation?: FeishuNeedsConfirmation
  update_readiness?: { can_install: boolean; reason: string }
  server_time?: number
}

export interface TranscriptSegment {
  meeting_id?: string
  id?: string
  segment_id?: string
  type?: string
  revision?: number
  event_seq?: number
  transcript_order?: number
  source: 'system' | 'microphone' | 'manual' | 'file' | string
  provider?: 'apple_local' | 'qwen_local' | 'dashscope' | 'deepseek' | string
  text: string
  raw_asr_text?: string
  occurred_at?: string | number
  received_at?: string | number
  first_received_at?: number
  audio_start_ms?: number
  audio_end_ms?: number
  recording_id?: string
  interim?: boolean
  retracted?: boolean
  corrected?: boolean
  transcript_disputed?: boolean
  asr_state?: 'pending_refinement' | 'refined' | 'fallback_unrefined' | string
  asr_refined?: boolean
  code?: string
  speaker?: string
  [key: string]: unknown
}

export interface ClaimItem {
  text: string
  source_id: string
  quote: string
}

export interface SourceItem {
  id?: string
  source_id?: string
  title?: string
  url?: string
  domain?: string
  snippet?: string
  quote?: string
  excerpt?: string
  published_at?: string
  [key: string]: unknown
}

export interface AnswerBrief {
  short_answer: string
  key_points?: Array<{ text: string; kind?: string; claim_indices?: number[] }>
  caveat?: string
  follow_up_questions?: string[]
}

export interface ResearchProgressInfo {
  phase?: string
  title?: string
  status_title?: string
  query?: string
  wait_reason?: string
  started_at?: number
  finished_at?: number
  elapsed_ms?: number
  draft_text?: string
  draft_label?: string
  brief_caveat?: string
  brief_sources?: Array<string | { title?: string; url?: string }>
  events?: Array<{ at?: number; text?: string; message?: string; stage?: string }>
  sources?: SourceItem[]
  thinking?: string
  model_detail?: string
  [key: string]: unknown
}

export interface QuestionFailureInfo {
  heading?: string
  label?: string
  error?: string
  message?: string
  code?: string
  category?: string
  service?: string
  stage?: string
  suggestion?: string
  note?: string
  facts?: Record<string, string | number | boolean>
  actions?: Array<{ action: string; label: string }>
  [key: string]: unknown
}

export interface UsedMemoryItem {
  id?: string
  entry_id?: string
  key?: string
  subject?: string
  text: string
  kind?: string
  version?: number
  scope?: string
  [key: string]: unknown
}

export interface TranscriptReference {
  segment_id: string
  revision?: number
  meeting_id?: string
  quote?: string
}

export interface QuestionResultPayload {
  answer?: string
  short_answer?: string
  brief?: AnswerBrief
  claims?: ClaimItem[]
  uncertainty?: string[]
  analysis?: Array<{ layout: string; items: Array<{ text: string; claim_indices?: number[] }> }>
  evidence_status?: string
  sources?: SourceItem[]
  original_evidence?: { url?: string; label?: string; title?: string; quote?: string; [key: string]: unknown }
  meeting_evidence?: Array<{ segment_id: string; revision?: number; quote: string }>
  meeting_resolution?: string
  [key: string]: unknown
}

export interface SummaryTermCorrectionInfo {
  enabled: boolean
  from_title?: string
  confirmed_title?: string
  version?: number
  confirmed_at?: number
}

export interface QuestionRecord {
  meeting_id?: string
  generation?: number
  basis_stale?: boolean
  anchor_ref?: TranscriptReference | null
  id: string
  version: number
  title: string
  original_title?: string
  summary_term_correction?: SummaryTermCorrectionInfo | null
  state: string
  stage?: string
  origin?: 'manual' | 'coordinator' | string
  manual_requested?: boolean
  priority?: number
  request_kind?: 'explicit' | 'inferred' | string
  initial_request_kind?: 'explicit' | 'inferred' | string
  defer_research?: boolean
  feishu_review_required?: boolean
  evidence_status?: string
  trigger_text?: string
  trigger_quote?: string
  source_refs?: TranscriptReference[]
  public_query?: string
  web_search_requested?: boolean
  created_at?: number
  updated_at?: number
  started_at?: number
  finished_at?: number
  result?: QuestionResultPayload | null
  answer?: string
  short_answer?: string
  brief?: AnswerBrief
  claims?: ClaimItem[]
  uncertainty?: string[]
  analysis?: Array<{ layout: string; items: Array<{ text: string; claim_indices?: number[] }> }>
  sources?: SourceItem[]
  memory_used?: UsedMemoryItem[]
  used_memory?: UsedMemoryItem[]
  progress?: ResearchProgressInfo
  error_details?: QuestionFailureInfo | null
  failure?: QuestionFailureInfo
  error?: string
  artifact_id?: string | null
  document_id?: string
  document_path?: string
  document_state?: string
  original_url?: string
  original_label?: string
  meeting_evidence?: Array<{ segment_id: string; revision?: number; quote: string }>
  meeting_resolution?: string
  [key: string]: unknown
}

export interface DocumentRecord {
  id: string
  question_id?: string
  title?: string
  state?: string
  path?: string
  content?: string
  updated_at?: number
  [key: string]: unknown
}

export interface DetectionTaskIssue {
  field?: string
  code?: string
  message?: string
}

export interface DetectionTaskRecord {
  id: string
  kind?: string
  state: string
  attempts?: number
  issues?: DetectionTaskIssue[]
  source_refs?: Array<{ segment_id: string; revision?: number }>
  summary?: string
  reason?: string
  proposal_title?: string
  proposal_titles?: string[]
  question_id?: string
  question_title?: string
  segment_id?: string
  audio_start_ms?: number
  audio_end_ms?: number
  created_at?: number
  [key: string]: unknown
}

export interface SpeechGapCause {
  provider?: string | null
  code?: string | null
  detail?: string | null
}

export interface SpeechGapRecord {
  id?: string
  capture_epoch?: string
  epoch_state?: string
  recording_state?: string
  source?: string
  provider?: string
  reason?: string
  code?: string
  detail?: string
  causes?: Array<string | SpeechGapCause>
  recording_id?: string
  start_ms?: number
  end_ms?: number
  audio_start_ms?: number
  audio_end_ms?: number
  occurred_at?: string | number
  [key: string]: unknown
}

export interface ActivityRecord {
  id?: string
  at?: number
  timestamp?: number
  kind?: string
  title?: string
  message?: string
  detail?: string
  [key: string]: unknown
}

export interface MeetingSnapshot {
  server_time?: number
  meeting: MeetingRecord
  segments: TranscriptSegment[]
  transcript_page?: {
    has_more?: boolean
    next_before?: number | null
    revision_epoch?: number
    changes?: TranscriptSegment[]
    retracted_ids?: string[]
  }
  segment_count?: number
  questions: QuestionRecord[]
  documents: DocumentRecord[]
  detection_tasks?: DetectionTaskRecord[]
  automation_progress?:
    | string
    | {
        label?: string
        detail?: string
        processed?: number
        total?: number
        pending?: number
        pending_characters?: number
        strategy?: string
        recovering?: number
        needs_review?: number
        dismissed?: number
        complete?: boolean
        held_questions?: number
      }
  activity?: ActivityRecord[]
  speech_gaps?: SpeechGapRecord[]
  counts?: {
    segments?: number
    questions?: number
    documents?: number
    [key: string]: number | undefined
  }
  capabilities?: CapabilitiesInfo
  continuity?: MeetingContinuityPayload | null
  feishu_pending_status?: FeishuPendingStatus
  feishu_pending_by_question?: Record<string, FeishuPendingJob[]>
  output_directory?: string
}

export interface SnapshotDeltaCursor {
  basis?: string
  boot: string
  ext: number
  since_seq: number
  since_ev_seq?: number
  db_seg_count: number
  q_ver: string
  d_ver: string
  m_ver: string
  interim_seq: number
  rev_epoch: number
  retracted_count: number
  seg_reset_ver: number
  role: string
}

export interface SnapshotDeltaPayload {
  delta: boolean
  delta_cursor?: SnapshotDeltaCursor
  server_time?: number
  meeting?: MeetingRecord
  capture_patch?: { updated_at: number; level: number }
  segments?: TranscriptSegment[]
  segments_append?: TranscriptSegment[]
  interims?: TranscriptSegment[]
  interims_replace?: boolean
  segment_count?: number
  transcript_page?: MeetingSnapshot['transcript_page']
  transcript_page_patch?: {
    has_more?: boolean
    next_before?: number | null
    revision_epoch?: number
  }
  questions?: QuestionRecord[]
  documents?: DocumentRecord[]
  detection_tasks?: DetectionTaskRecord[]
  automation_progress?: MeetingSnapshot['automation_progress']
  automation_progress_patch?: {
    processed: number
    pending: number
    pending_characters: number
    all_processed: boolean
  }
  activity?: ActivityRecord[]
  activity_append?: ActivityRecord[]
  speech_gaps?: SpeechGapRecord[]
  counts?: MeetingSnapshot['counts']
  capabilities?: CapabilitiesInfo
  continuity?: MeetingContinuityPayload | null
  feishu_pending_status?: FeishuPendingStatus
  feishu_pending_by_question?: Record<string, FeishuPendingJob[]>
  output_directory?: string
}

export interface MeetingSearchResult {
  segments: TranscriptSegment[]
  questions: QuestionRecord[]
  more_segments: boolean
  more_questions: boolean
  segment_total: number
  question_total: number
  segment_offset: number
  question_offset: number
}

export interface SummaryPointItem {
  anchor: string
  section: string
  text: string
  revision: number
  current_text?: string
  original_text?: string
  stale?: boolean
}

export interface SummaryRevisionRecord {
  anchor: string
  revision: number
  text: string
  original_text?: string
  summary_version?: string
  section?: string
  current_basis?: boolean
  stale?: boolean
}

export interface SummaryRevisionsResponse {
  history_only?: boolean
  summary_version?: string
  points: SummaryPointItem[]
  revisions: SummaryRevisionRecord[]
}

export interface TranscriptSourceDetail {
  segment_id?: string
  title?: string
  text: string
  revision: number
  source?: string
  occurred_at?: string | number
  received_at?: string | number
  recording_id?: string | null
  playback_via?: 'merged_audio'
  audio_unavailable_reason?: string
  audio_start_ms?: number
  audio_end_ms?: number
  can_correct?: boolean
  transcript_disputed?: boolean
  meeting_title?: string
}

export interface NativeUpdatePayload {
  state?: string
  available?: boolean
  currentVersion?: string
  currentBuild?: number
  latestVersion?: string
  notes?: string
  error?: string
  failureStage?: string
  downloadedBytes?: number
  totalBytes?: number
  downloadProgress?: number
  installBlockedReason?: string
  checkedAt?: number | string
}

export interface NativeAudioFileInfo {
  id: string
  name: string
  durationMS: number
  bytes: number
  digest: string
}

export interface NativeQwenProbeInfo {
  status?: 'passed' | 'failed' | string
  elapsedMS?: number
  peakMemoryMB?: number
  text?: string
  error?: string | null
}

export interface NativeQwenModelInfo {
  status?:
    | 'unknown'
    | 'not_installed'
    | 'downloading'
    | 'verifying'
    | 'installed'
    | 'error'
    | 'unsupported'
    | string
  supportedArchitecture?: boolean
  downloadedBytes?: number
  totalBytes?: number
  speedBytesPerSec?: number
  activeSourceLabel?: string | null
  hasLocalCache?: boolean
  lowMemoryWarning?: boolean
  freeDiskBytes?: number
  errorMessage?: string | null
  verifyingProbe?: boolean
  probe?: NativeQwenProbeInfo | null
}

export interface NativeSpeakerModelsInfo {
  status?:
    | 'unknown'
    | 'not_installed'
    | 'downloading'
    | 'verifying'
    | 'installed'
    | 'error'
    | 'unsupported'
    | string
  supportedArchitecture?: boolean
  downloadedBytes?: number
  totalBytes?: number
  speedBytesPerSec?: number
  activeSourceLabel?: string | null
  hasLocalCache?: boolean
  freeDiskBytes?: number
  errorMessage?: string | null
}

export interface NativeSpeakerMemoryInfo {
  liveWarning?: string | null
  protocolVersion?: number
  diarizationAvailable?: boolean
  voiceProfilesAvailable?: boolean
  mode?: string
  reason?: string
}

export interface SpeakerLocalSettings {
  enabled: boolean
  auto_enable_new_meetings: boolean
  live_suggestions_enabled: boolean
  version: number
}

export interface SpeakerLocalProfileSample {
  sample_id: string
  meeting_id: string
  meeting_title: string
  segment_id: string
  segment_text_preview: string
  start_ms: number
  end_ms: number
  voiced_ms: number
  state: 'waiting_vault' | 'active' | 'failed' | 'cleanup_pending' | 'removed' | string
  expires_at: number
  error?: string | null
}

export interface SpeakerLocalProfile {
  profile_id: string
  display_name: string
  state: 'active' | 'paused' | 'forgotten' | string
  version: number
  active_samples: number
  pending_samples: number
  failed_samples: number
  cleanup_pending_samples: number
  source_meeting_count: number
  next_expiry?: number | null
  samples: SpeakerLocalProfileSample[]
}

export interface SpeakerLocalProfilesResponse {
  profiles: SpeakerLocalProfile[]
  vault_warning?: string | null
}

export interface SpeakerLocalGroup {
  group_id: string
  group_number: number
  label_display: string
  has_group_label?: boolean
  confirmed: boolean
  profile_id?: string | null
  suggested_profile_id?: string | null
  suggested_name?: string | null
  confidence_band?: 'high' | 'medium' | string
  legacy_review_name?: string | null
  legacy_review_profile_id?: string | null
  segment_count: number
  confirmed_count?: number
  tentative_count?: number
  legacy_review_count?: number
  group_state_token?: string
}

export interface SpeakerLocalSegmentInfo {
  quality: 'speech' | 'overlap' | 'unresolved' | string
  group?: string | null
  group_number?: number | null
  state:
    | 'confirmed'
    | 'suggested'
    | 'tentative_group'
    | 'legacy_review'
    | 'anonymous'
    | 'overlap'
    | 'unresolved'
    | string
  display_name?: string | null
  profile_id?: string | null
  suggested_profile_id?: string | null
  suggested_name?: string | null
  confidence_band?: 'high' | 'medium' | string
  tentative_display_name?: string | null
  tentative_profile_id?: string | null
  legacy_review_scope?: 'segment' | 'group'
  legacy_review_name?: string | null
  legacy_review_profile_id?: string | null
  voiced_ms: number
  voice_range?: [number, number] | null
  voice_supported?: boolean
  voice_example?: { token: string; text: string; start_ms: number; end_ms: number; name?: string | null; profile_id?: string | null }
  voice_scope?: { token: string; count: number; name: string; profile_id?: string | null }
  can_enroll: boolean
  segment_state_token?: string
  group_state_token?: string
}

export interface SpeakerLocalAnalysisJob {
  job_id?: string
  state: 'idle' | 'queued' | 'running' | 'completed' | 'failed' | string
  updated_at?: number
  error?: string | null
}

export interface SpeakerLocalMeetingView {
  voice_registered?: string[]
  voice_notice?: string
  voice_pending?: { sample_id: string; profile_id: string; name: string; message: string }[]
  schema_version?: number
  feature_enabled: boolean
  enabled: boolean
  match_enabled: boolean
  version: number
  can_analyze: boolean
  history_consent_required?: boolean
  consent_token?: string
  tentative_state_token?: string | null
  analysis: SpeakerLocalAnalysisJob
  groups: SpeakerLocalGroup[]
  segments: Record<string, SpeakerLocalSegmentInfo>
  can_undo: boolean
  active_profile_count: number
  suggestions_stale?: boolean
  vault_warning?: string | null
}

export interface SpeakerLocalNamedExportResponse {
  filename: string
  content: string
}

export interface ReadinessProbe {
  requestId: string
  status: 'running' | 'recognizing' | 'signal' | 'silent' | 'noFrames' | 'denied' | 'restricted'
    | 'passed' | 'noText' | 'failed' | 'cancelled'
  level?: number
  text?: string
  reason?: string
}

export interface NativeState {
  readinessProbe?: ReadinessProbe | null
  readinessBusy?: boolean
  systemAudioGeneration?: number
  inputDevice?: string
  outputDevice?: string
  inputDeviceID?: string
  outputDeviceID?: string
  microphonePermission?: 'authorized' | 'notDetermined' | 'denied' | 'restricted'
  speakerLiveQA?: {enabled: boolean; availableMeetingId: string}
  ready?: boolean
  captureState?: 'idle' | 'starting' | 'listening' | 'stopping' | 'stopped' | 'importing' | 'error' | string
  status?: string
  recoveryState?: 'ready' | 'retrying' | 'failed' | string
  recoveryMessage?: string | null
  diagnosticsCopied?: boolean
  canReloadWorkbench?: boolean
  canReconnectBackend?: boolean
  themePreference?: ThemePreference
  layoutPreference?: LayoutPreference
  densityPreference?: DensityPreference
  updates?: NativeUpdatePayload
  meetingId?: string | null
  lastMeetingId?: string | null
  modelState?: string
  fileModelState?: string
  qwenModel?: NativeQwenModelInfo | null
  speakerModels?: NativeSpeakerModelsInfo | null
  speakerMemory?: NativeSpeakerMemoryInfo | null
  speechLiveProvider?: string
  captureProvider?: string | null
  speechFileProvider?: string
  captureFinish?: string | null
  captureFinishMeetingId?: string | null
  captureEpoch?: string | null
  speechTestError?: string | null
  transcription?: Record<string, Record<string, string>>
  canStart?: boolean
  canStop?: boolean
  canSelectSource?: boolean
  canImport?: boolean
  inputKind?: 'live' | 'audio_file' | string
  audioSelectionRequestId?: string
  audioFileError?: string
  audioSource?: AudioSourceKind
  audioSourceRevision?: number
  sourceLevels?: Record<string, number>
  sourceFrames?: Record<string, number>
  captureProblem?: string | null
  captureProblemCode?: string | null
  routeStates?: Partial<Record<'system' | 'microphone', 'reconnecting' | 'waiting'>>
  routeRequiresConsent?: boolean
  backgroundRecording?: {
    meetingId: string
    captureState: string
    status: string
    elapsed: string
  } | null
  audioFile?: NativeAudioFileInfo | null
  localOnlySwitch?: LocalOnlySwitchNativeState | null
}

export interface ModelProfileOption {
  id?: string
  name?: string
  base_url?: string
  model?: string
  api_key_configured?: boolean
  [key: string]: unknown
}

export type SearchProvider = 'deepseek' | 'tavily' | 'keenable' | 'exa' | 'firecrawl' | 'jina' | 'perplexity'

export interface ServiceSettingsResponse {
  warning?: string
  search_addresses?: Record<string, string>
  revision: number
  editable?: boolean
  keep_original_caf?: boolean
  model?: {
    enabled?: boolean
    provider?: string
    name?: string
    model?: string
    base_url?: string
    api_key_configured?: boolean
    detection_mode?: string
    reasoning_effort?: string
    max_tokens?: number | null
    token_parameter?: string
    timeout_seconds?: number
    json_mode?: boolean
    thinking?: 'disabled' | 'enabled' | boolean
    [key: string]: unknown
  }
  model_profiles?: ModelProfileOption[]
  search?: {
    enabled?: boolean
    provider?: SearchProvider | (string & {})
    base_url?: string
    use_model_key?: boolean
    shared_key?: boolean
    api_key_configured?: boolean
    effective_key_configured?: boolean
    [key: string]: unknown
  }
  speech?: {
    revision?: number
    lease_revisions?: Record<string, Record<string, number>>
    live_provider?: string
    file_provider?: string
    fallback_to_apple?: boolean
    custom_hotwords?: string[]
    providers?: Record<string, {
      base_url?: string
      live_model?: string
      file_model?: string
      vocabulary_id?: string
      api_key_configured?: boolean
      destinations?: Record<string, string>
    }>
    verification?: Record<string, Record<string, {
      status?: string
      text?: string
      error?: string
      model?: string
      duration_ms?: number
      tested_at?: number
    }>>
  }
  meeting_defaults?: MeetingDefaultsInfo
  capabilities?: CapabilitiesInfo
}

export interface AskModelProfile {
  id: string
  name: string
  version: string | number
  efforts?: string[]
  default_effort?: string
}

export interface AskPendingAnswer {
  turn_id: string
  status: 'working' | 'ready'
}

export interface AskSessionDetail {
  session_id: string
  meeting_id?: string | null
  turns?: AskTurn[]
  pending_answer?: AskPendingAnswer
}

export interface AskSessionSummary {
  session_id: string
  meeting_id?: string | null
  title?: string
  updated_at?: number
  created_at?: number
  pending_answer?: AskPendingAnswer['status']
}

export interface AskCitation {
  kind?: string
  meeting_id?: string
  title?: string
  meeting_title?: string
  date?: string
  created_at?: number
  segment_id?: string
  revision?: number
  source?: string
  occurred_at?: string | number
  received_at?: string | number
  audio_start_ms?: number
  audio_end_ms?: number
  anchor?: string
  text?: string
  quote?: string
  label?: string
  transcript_disputed?: boolean
  [key: string]: unknown
}

export interface AskCoverageMeeting {
  meeting_id: string
  title: string
  date?: string
  created_at?: number
}

export interface AskRecipientInfo {
  recipient_id?: string
  id?: string
  name?: string
  label?: string
  base_url?: string
  endpoint?: string
}

export interface AskTurn {
  private_speaker_read?:boolean
  speaker_view_stamp?:string
  turn_id: string
  id?: string
  question?: string
  status?: 'answered' | 'choose' | 'approve' | 'local' | 'forgotten' | 'cancelled' | string
  state?: string
  answer?: string
  answer_literals?: [number, number][]
  uncertainty?: string[]
  authorization_scope_label?: string | null
  memory_basis?: { id: string; version: string | number; text: string; scope: string; effective_on: string }[]
  citations?: AskCitation[]
  candidates?: Array<{ meeting_id: string; title: string; date?: string; reason?: string }>
  coverage?: AskCoverageMeeting[] | { label?: string; detail?: string; meetings?: AskCoverageMeeting[] }
  meetings?: AskCoverageMeeting[]
  topic?: string
  can_use_available?: boolean
  meeting_id?: string | null
  scope_explicit?: boolean
  approval_id?: string
  recipient?: string | AskRecipientInfo
  excerpts?: Array<{ meeting_id?: string; meeting_title?: string; title?: string; text: string }>
  source_meeting_id?: string
  created_at?: number
  [key: string]: unknown
}

export interface MemoryPreferenceRule {
  id: string
  kind: 'style' | 'alias' | 'term' | string
  key?: string
  value?: string
  label?: string
  style?: string
}

export interface MemoryPreferenceCandidate {
  id: string
  kind?: string
  key?: string
  value?: string
  label?: string
  count?: number
  reason?: string
}

export interface MemoryStyleGroup {
  key: string
  label: string
  options?: Array<{ value: string; label: string }>
  value?: string
  id?: string
}

export interface MemoryPreferencesResponse {
  styles: MemoryStyleGroup[]
  rules: MemoryPreferenceRule[]
  candidates: MemoryPreferenceCandidate[]
}

export interface BusinessMemoryEntry {
  artifact_notice?: string
  id: string
  kind: 'term' | 'rule' | 'verification' | string
  subject: string
  key: string
  text: string
  scope?: string
  aliases?: string[]
  effective_on?: string | null
  pinned?: boolean
  origin?: 'learned' | 'manual' | 'corrected' | string
  status?: string
  version?: number
  meeting_id?: string | null
  source_meeting_id?: string
  source_meeting_title?: string
  source_segment_id?: string
  source_anchor?: string
  sources?: Array<{
    meeting_id?: string
    title?: string
    meeting_title?: string
    segment_id?: string
    summary_anchor?: string
    revision?: number
    occurred_at?: string | number
    audio_start_ms?: number
    [key: string]: unknown
  }>
  updated_at?: number
  [key: string]: unknown
}

export interface BusinessMemorySnapshot {
  artifact_ask_available?: boolean
  artifact_authorized?: boolean
  enabled: boolean
  cross_meeting_assist?: boolean
  consent_mode?: 'legacy' | 'enabled' | 'revoked' | string
  optin_dismissed_keep_old?: boolean
  capabilities?: BusinessMemoryCapabilities
  recipient_identity?: RecipientIdentityInfo | null
  realtime?: boolean
  history?: boolean
  recipient_match?: boolean
  reauth_candidate_ids?: string[]
  learning_consent?: boolean
  learning_paused?: boolean
  quality_trial?: boolean
  archive_sources_allowed?: boolean
  recipient?: AskRecipientInfo
  model_enabled?: boolean
  updated_at?: number
  entries?: BusinessMemoryEntry[]
  managed_entries?: BusinessMemoryEntry[]
  sources?: Array<{
    meeting_id: string
    title: string
    count?: number
    excluded?: boolean
    requires_source_authorization?: boolean
    eligible?: boolean
    words?: number
    transcript_chars?: number
    status?: string
    state?: string
    paused_by_user?: boolean
    error?: string | null
    partial?: boolean
    review_pending?: number
    review_completed?: number
    created_at?: number
  }>
  meetings?: Array<{ meeting_id: string; title: string; excluded?: boolean; requires_source_authorization?: boolean; status?: string; created_at?: number; words?: number; transcript_chars?: number }>
  jobs?: Array<{ id: string; meeting_id?: string; meeting_title?: string; status?: string; state?: string; paused_by_user?: boolean; error?: string; created_at?: number; retryable?: boolean; partial?: boolean }>
  progress?: {
    active?: boolean
    paused?: boolean
    interrupted?: boolean
    phase?: string
    message?: string
    current?: number
    total?: number
    meeting_title?: string
  } | null
  overview?: {
    topics?: Array<{ title?: string; summary?: string; entries?: BusinessMemoryEntry[] }>
    meetings?: Array<{ meeting_id: string; title: string; entry_count?: number }>
  }
}

export interface FeishuPreview {
  fingerprint: string
  title: string
  body: string
  message: string
  account: string
  folder: string
  folder_token: string
  chat: string
  chat_id: string
}

export interface FeishuPending {
  items: Array<{ id: string; title: string }>
  more: boolean
}

export type FeishuReceiptState = 'unknown' | 'received' | 'stopped' | 'failed'

export interface FeishuSettingsPayload {
  deleted_receipts?: Array<{
    id: string
    deleted_at: number
    expires_at: number
    closed_at?: number
    document: FeishuReceiptState
    message: FeishuReceiptState
  }>
  pending: FeishuPending
  settings: {
    revision: number
    enabled: boolean
    needs_confirmation?: boolean
    confirmation?: FeishuNeedsConfirmation
    folder_token?: string
    folder_name?: string
    chat_id?: string
    chat_name?: string
  }
  jobs: Array<{
    id: string
    title?: string
    state: string
    state_label?: string
    stage?: string
    error?: string
    url?: string
    retryable?: boolean
    approvals?: Array<{
      kind: 'auto' | 'manual' | 'retry' | 'unrecorded'
      stage: 'document' | 'message'
      at?: number
      actor?: string
    }>
  }>
}

export interface FeishuStatusPayload {
  installed?: boolean
  authorized?: boolean
  user_name?: string
  configured?: boolean
  message?: string
  version?: string
}
