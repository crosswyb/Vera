"""Small v2 contracts. No table rows, tool execution, or permission actions."""

from typing import Annotated, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_core import PydanticCustomError


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class MeetingPermissions(Contract):
    model: bool = False
    model_recipient: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$", exclude=True)
    search: bool = False
    search_recipient: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$", exclude=True)
    auto_search: bool = False
    auto_summary: bool | None = None


class MeetingDefaultsUpdate(Contract):
    audio_source: Literal["system", "microphone", "both"] = "both"
    model: bool = False
    model_recipient: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    search: bool = False
    search_recipient: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    auto_search: bool = False
    auto_summary: bool | None = None


class MeetingPermissionsUpdate(MeetingPermissions):
    audio_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$", exclude=True)


def has_consent_receipt(meeting):
    """Older examples could have a preselected grant and recipient without showing either destination."""
    if meeting.get("mode") == "demo":
        return False
    return meeting.get("data_scope") == "real" or (
        meeting.get("data_scope") == "synthetic"
        and (meeting.get("permissions") or {}).get("example_consent_version") == 1
    )


class NewMeeting(Contract):
    title: str = Field(min_length=1, max_length=120)
    data_scope: Literal["synthetic", "real"] = "real"
    input_kind: Literal["live", "audio_file"] = "live"
    permissions: MeetingPermissions | None = None
    audio_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$", exclude=True)
    save_as_default: bool = Field(default=False, exclude=True)
    audio_source: Literal["system", "microphone", "both"] = Field(default="both", exclude=True)


class RenameMeeting(Contract):
    title: str = Field(min_length=1, max_length=120)


class DeleteMeeting(Contract):
    confirmation: str = Field(min_length=1, max_length=120)


class SpeechAuthorization(Contract):
    source_revision: int | None = Field(default=None, strict=True, ge=0, le=2**53 - 1)
    audio_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    revoke: bool = False
    provider: Literal["dashscope", "deepseek"] | None = None
    kind: Literal["live", "file"] | None = None
    sources: list[Literal["system", "microphone", "file"]] = Field(default_factory=list, max_length=2)
    revision: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def scope(self):
        if self.revoke:
            if self.model_fields_set != {"revoke"}:
                raise ValueError("revocation takes no scope")
        else:
            allowed = {"file"} if self.kind == "file" else {"system", "microphone"}
            if (self.kind is None or self.provider is None or self.revision is None or not self.sources
                    or (self.kind == 'file' and self.source_revision is not None)
                    or not set(self.sources) <= allowed or len(set(self.sources)) != len(self.sources)):
                raise ValueError("invalid speech scope")
        return self


class SpeechSessionRequest(Contract):
    source_revision: int | None = Field(default=None, strict=True, ge=0, le=2**53 - 1)
    kind: Literal["live", "file"]
    task_id: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_-]+$")
    sources: list[Literal["system", "microphone", "file"]] = Field(min_length=1, max_length=2)


class CaptureRelease(Contract):
    capture_epoch: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_-]+$")
    sources: list[Literal["system", "microphone"]] = Field(min_length=1, max_length=2)
    evidence: Literal["sealed", "helper_exited", "inputs_stopped"]


class CaptureFinish(Contract):
    capture_epoch: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_-]+$")
    saved: bool
    no_audio: bool = False

    @model_validator(mode="after")
    def empty_capture_is_sealed(self):
        if self.no_audio and not self.saved:
            raise ValueError("an empty capture must be successfully sealed")
        return self


class AudioImport(Contract):
    import_id: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_-]+$")
    file_name: str = Field(min_length=1, max_length=255)
    duration_ms: int = Field(gt=0, le=21600000)
    bytes: int = Field(gt=0, le=2000000000)
    provider: Literal["apple_local", "qwen_local", "dashscope", "deepseek"] = "apple_local"
    settings_revision: int | None = Field(default=None, ge=0)
    audio_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class AudioImportFinish(Contract):
    import_id: str = Field(min_length=1, max_length=120)
    state: Literal["completed", "cancelled", "failed"]
    error: str = Field(default="", max_length=300)


class AudioImportResume(Contract):
    import_id: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_-]+$")


class TranscriptCorrection(Contract):
    expected_revision: int = Field(ge=1)
    text: str = Field(min_length=1, max_length=5000)


class RecordingStart(Contract):
    source_revision: int | None = Field(default=None, strict=True, ge=0, le=2**53 - 1)
    speaker_ready: bool = False
    recording_id: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_-]+$")
    sources: list[Literal["system", "microphone"]] = Field(min_length=1, max_length=2)
    provider: Literal["apple_local", "qwen_local", "dashscope", "deepseek"] = "apple_local"
    settings_revision: int | None = Field(default=None, ge=0)


class SourceRef(Contract):
    segment_id: str = Field(min_length=1, max_length=240)
    revision: int = Field(ge=1)


class Utterance(Contract):
    text: str = Field(min_length=1, max_length=5000)
    segment_id: str = Field(default="", max_length=120)
    revision: int = Field(default=1, ge=1)
    event_id: str = Field(default="", max_length=120)


class NewQuestion(Contract):
    title: str = Field(min_length=1, max_length=300)
    source_refs: list[SourceRef] = Field(default_factory=list, max_length=12)
    public_query: str = Field(default="", max_length=128)
    web_search_requested: bool = False


class EditQuestion(Contract):
    expected_version: int = Field(ge=1)
    title: str = Field(min_length=1, max_length=300)
    public_query: str = Field(default="", max_length=128)
    web_search_requested: bool = False
    apply_terms_to_summary: bool = False


class QuestionAction(Contract):
    expected_version: int = Field(ge=1)
    action: Literal["cancel", "retry", "prioritize", "approve"]
    public_query: str = Field(default="", max_length=128)
    web_search_requested: bool = False


class MeetingControl(Contract):
    action: Literal["pause_research", "resume_research", "retry_coordinator", "end"]
    capture_epoch: str | None = Field(default=None, min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_-]+$")


class AudioEvent(Contract):
    protocol_version: Literal[1] = 1
    meeting_id: str = Field(min_length=1, max_length=120)
    capture_epoch: str = Field(min_length=1, max_length=120)
    stream_id: str = Field(min_length=1, max_length=120)
    seq: int = Field(ge=1)
    type: Literal["transcript.interim", "transcript.final", "transcript.retracted",
                  "audio.ready", "audio.paused", "audio.stopped", "audio.gap",
                  "audio.error", "audio.level", "audio.status", "audio.recording", "audio.model_status", "model.status", "import.progress",
                  "asr.status", "asr.error", "asr.gap"]
    source: Literal["system", "microphone", "file"]
    provider: Literal["apple_local", "qwen_local", "dashscope", "deepseek"] | None = None
    occurred_at: str = Field(min_length=1, max_length=64)
    segment_id: str | None = Field(default=None, max_length=120)
    revision: int | None = Field(default=None, ge=1)
    supersedes_revision: int | None = Field(default=None, ge=1)
    audio_start_ms: int | None = Field(default=None, ge=0)
    audio_end_ms: int | None = Field(default=None, ge=0)
    text: str | None = Field(default=None, max_length=5000)
    # Accept events still queued by older local transcript test builds.
    paragraph_breaks: list[int] | None = Field(default=None, max_length=64)
    level: float | None = Field(default=None, ge=0, le=1)
    status: str | None = Field(default=None, max_length=100)
    code: str | None = Field(default=None, max_length=100)
    message: str | None = Field(default=None, max_length=500)
    state: str | None = Field(default=None, max_length=100)
    detail: str | None = Field(default=None, max_length=500)
    rms: float | None = Field(default=None, ge=0)
    frames_received: int | None = Field(default=None, ge=0)
    non_silent_frames: int | None = Field(default=None, ge=0)
    sample_rate: float | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def transcript(self):
        if self.type == "audio.gap" and self.code == "route_interrupted":
            if (self.audio_start_ms is None or self.audio_end_ms is None
                    or not self.audio_start_ms <= self.audio_end_ms <= 2**53 - 1):
                raise ValueError("invalid source interruption interval")
        if self.paragraph_breaks is not None and (
                self.type != "transcript.final" or self.source == "file" or not self.text
                or self.paragraph_breaks != sorted(set(self.paragraph_breaks))
                or any(offset < 0 or offset >= len(self.text) for offset in self.paragraph_breaks)):
            raise ValueError("invalid live transcript paragraph offsets")
        if self.supersedes_revision is not None and (
                not self.type.startswith("transcript.") or self.revision is None
                or self.supersedes_revision >= self.revision):
            raise ValueError("invalid supersedes_revision")
        if self.type.startswith("transcript."):
            if not self.segment_id or self.revision is None or self.text is None:
                raise ValueError("transcript requires segment, revision and text")
            if self.type != "transcript.retracted" and not self.text.strip():
                raise ValueError("empty transcript must be retracted")
            if self.audio_start_ms is None or self.audio_end_ms is None or self.audio_end_ms < self.audio_start_ms:
                raise ValueError("invalid audio interval")
        if self.type == "asr.gap" and (self.audio_start_ms is None or self.audio_end_ms is None
                                       or self.audio_end_ms < self.audio_start_ms):
            raise ValueError("asr.gap requires an audio interval")
        return self


class OriginalTarget(Contract):
    kind: Literal["standard", "policy", "definition"]
    identifier: str = Field(default="", max_length=160)
    section: str = Field(default="", max_length=40)
    issuer: str = Field(default="", max_length=80)


class QuestionDecision(Contract):
    kind: Literal["create_question", "candidate", "revise_question", "cancel_candidate", "no_action"]
    title: str = Field(default="", max_length=300)
    question_id: str = Field(default="", max_length=120)
    expected_version: int = Field(default=1, ge=1)
    source_refs: list[SourceRef] = Field(default_factory=list, max_length=12)
    public_query: str = Field(default="", max_length=128)
    scope_changed: bool = True
    recheck_meeting: bool = False
    answered_in_meeting: bool = False
    defer_research: bool = False
    evidence_need: Literal['public', 'internal', 'mixed', 'explanation'] | None = None
    grounding_quote: str = Field(default="", max_length=500)
    grounding_quote_id: str = Field(default="", max_length=120)
    external_fact: str = Field(default="", max_length=300)
    original_target: OriginalTarget | None = None


class Decisions(Contract):
    actions: list[QuestionDecision] = Field(max_length=12)


class TriageDecision(Contract):
    has_signal: bool = True
    has_in_meeting_answer: bool = False
    candidate_quote_ids: list[str] = Field(default_factory=list, max_length=12)


class SummarySourceRef(SourceRef):
    quote: str = Field(default="", max_length=160)


class SummaryPoint(Contract):
    text: str = Field(min_length=1, max_length=1200)
    source_refs: list[SummarySourceRef] = Field(min_length=1, max_length=12)


class SummaryDraftPoint(Contract):
    text: str = Field(min_length=1, max_length=1200)
    evidence_ids: list[Annotated[int, Field(ge=1)]] = Field(min_length=1, max_length=12)


SummaryItem = TypeVar("SummaryItem", SummaryPoint, SummaryDraftPoint)
SUMMARY_SECTIONS = ("topics", "decisions", "actions", "open_questions")


class SummaryBody(Contract, Generic[SummaryItem]):
    overview: str = Field(default="", max_length=2000)
    topics: list[SummaryItem] = Field(min_length=1, max_length=16)
    decisions: list[SummaryItem] = Field(default_factory=list, max_length=16)
    actions: list[SummaryItem] = Field(default_factory=list, max_length=20)
    open_questions: list[SummaryItem] = Field(default_factory=list, max_length=16)


class MeetingSummary(SummaryBody[SummaryPoint]):
    pass


class MeetingSummaryDraft(SummaryBody[SummaryDraftPoint]):
    pass


class MeetingOverview(Contract):
    overview: str = Field(min_length=1, max_length=2000)


class SummaryRetry(Contract):
    regenerate: bool = False


class SummaryRevisionVersion(Contract):
    expected_revision: int = Field(ge=1)


class RelatedSummaryRevision(Contract):
    anchor: str = Field(pattern=r"^minutes-[a-f0-9]{24}$")
    expected_revision: int = Field(ge=0)
    preview_id: str = Field(pattern=r"^[a-f0-9]{64}$")


class SummaryRevisionEdit(Contract):
    expected_revision: int = Field(ge=0)
    summary_version: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    text: str = Field(min_length=1, max_length=1200)
    preview_if_related: bool = False
    related: list[RelatedSummaryRevision] = Field(default_factory=list, max_length=36)


class Claim(Contract):
    text: str = Field(min_length=1, max_length=1000)
    source_id: str = Field(min_length=1, max_length=100)
    quote: str = Field(min_length=8, max_length=500)


class AnswerPoint(Contract):
    text: str = Field(min_length=1, max_length=140)
    kind: Literal["fact", "source_claim", "inference", "explanation"]
    claim_indices: list[Annotated[int, Field(ge=1, le=12)]] = Field(default_factory=list, max_length=3)

    @model_validator(mode="after")
    def evidence_links(self):
        if any(index < 1 or index > 12 for index in self.claim_indices) or len(set(self.claim_indices)) != len(self.claim_indices):
            raise PydanticCustomError("invalid_claim_indices", "claim indices must be unique, one-based evidence references")
        if self.kind in {"fact", "source_claim"} and not self.claim_indices:
            raise PydanticCustomError("factual_point_requires_claims", "factual key points require evidence references")
        return self


class AnswerBrief(Contract):
    short_answer: str = Field(min_length=1)
    key_points: list[AnswerPoint] = Field(min_length=1, max_length=3)
    caveat: str = Field(default="", max_length=180)
    follow_up_questions: list[str] | None = Field(default=None, max_length=3)

    @field_validator("caveat", mode="before")
    @classmethod
    def optional_caveat(cls, value):
        if value is None:
            return ""
        return value.strip() if isinstance(value, str) else value


class SearchDecision(Contract):
    route: Literal["direct", "web_search"]
    short_answer: str = ""
    answer: str = Field(default="", max_length=1800)

    @model_validator(mode="after")
    def complete_direct_answer(self):
        if self.route == "direct" and not (self.short_answer.strip() and self.answer.strip()):
            raise ValueError("direct requires short_answer and answer")
        return self


class PublicQueryDraft(Contract):
    public_query: str = Field(default="", max_length=128)


class AnalysisItem(Contract):
    text: str = Field(min_length=1, max_length=500)
    claim_indices: list[Annotated[int, Field(ge=1, le=12)]] = Field(default_factory=list, max_length=3)


class AnalysisSection(Contract):
    layout: Literal["paragraphs", "steps", "points"]
    items: list[AnalysisItem] = Field(min_length=1, max_length=8)


class MeetingReply(Contract):
    status: Literal["answered", "partial", "follow_up", "missing"]
    short_answer: str = Field(min_length=1, max_length=360)
    gap: str = Field(default="", max_length=180)
    evidence_ids: list[int] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def support_required(self):
        if self.status != "missing" and not self.evidence_ids:
            raise PydanticCustomError("missing_evidence_ids", "meeting replies require transcript evidence")
        if self.status in {"partial", "missing"} and not self.gap.strip():
            raise PydanticCustomError("missing_gap", "partial or missing replies must name the gap")
        return self


class AskArtifactReply(Contract):
    """Select finished rules, not quotations or a new historical claim."""
    card_ids: list[Annotated[int, Field(strict=True, ge=1, le=3)]] = Field(max_length=3)


class AskMeetingReply(MeetingReply):
    short_answer: str = Field(min_length=1, max_length=800)
    gap: str = Field(default="", max_length=240)
    evidence_ids: list[int] = Field(default_factory=list, max_length=8)


class MeetingEvidence(SourceRef):
    quote: str = Field(min_length=1, max_length=500)


class MemoryVerification(Contract):
    """A historical hint can select a local citation and a kind of record."""

    evidence_ids: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list, max_length=4)
    missing_record: Literal["none", "test", "approval", "measurement", "inventory", "delivery", "version", "other"] = "other"

    @model_validator(mode="after")
    def supported(self):
        if self.missing_record == "none" and not self.evidence_ids:
            raise ValueError("a complete verification needs current meeting evidence")
        return self


ResearchEvidenceStatus = Literal["supported", "mixed", "insufficient", "model_explanation"]


class ResearchContent(Contract):
    answer: str = Field(min_length=1, max_length=6000)
    uncertainty: list[str] = Field(default_factory=list, max_length=12)
    analysis: list[AnalysisSection] | None = Field(default=None, min_length=1, max_length=4)


class ResearchAnswer(ResearchContent):
    claims: list[Claim] = Field(default_factory=list, max_length=12)
    evidence_status: Literal[ResearchEvidenceStatus, "meeting_context"]
    # Older saved answers remain readable without a generated brief.
    brief: AnswerBrief | None = None
    meeting_evidence: list[MeetingEvidence] | None = Field(default=None, max_length=4)
    meeting_resolution: Literal["answered", "partial", "follow_up", "missing"] | None = None


class CitationChoice(Contract):
    text: str = Field(min_length=1, max_length=1000)
    source_id: str = Field(min_length=1, max_length=100)
    quote_id: str = Field(default="", max_length=120)
    # Accept legacy literal quotes, but resolve selections before publication.
    quote: str = Field(default="", max_length=500)


class ResearchDraft(ResearchContent):
    claims: list[CitationChoice] = Field(default_factory=list, max_length=12)
    evidence_status: ResearchEvidenceStatus
    brief: AnswerBrief


class SceneGateDecision(Contract):
    mode: Literal["work", "listen"] = "work"
    quote_id: str | None = Field(default=None, max_length=120)


class SceneGateOverride(Contract):
    pass


class ClaimAuditRunRequest(Contract):
    confirm_replace: bool = False


class ClaimAuditItemAction(Contract):
    action: Literal["ack", "dismiss"]
    expected_generation: int = Field(ge=1)
    expected_speaker_binding_version: int | None = Field(default=None, ge=1)


class ClaimAuditPromoteRequest(Contract):
    expected_generation: int = Field(ge=1)
    title: str = Field(min_length=1, max_length=300)
    public_query: str = Field(default="", max_length=128)
    web_search_requested: bool = False
