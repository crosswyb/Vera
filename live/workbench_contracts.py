"""Small v2 contracts. No table rows, tool execution, or permission actions."""

from datetime import date, datetime
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_core import PydanticCustomError


MeetingTimeSource = Literal[
    "session_clock",
    "verified_recording",
    "user_confirmed",
    "file_ctime",
    "file_mtime",
    "filename_hint",
    "import_clock",
    "media_metadata",
    "unknown",
]
MeetingTimePrecision = Literal["second", "minute", "day", "unknown"]

TRUSTED_MEETING_TIME_SOURCES = frozenset({
    "session_clock",
    "verified_recording",
    "user_confirmed",
})
UNTRUSTED_MEETING_TIME_SOURCES = frozenset({
    "file_ctime",
    "file_mtime",
    "filename_hint",
    "import_clock",
    "media_metadata",
    "unknown",
})


def parse_meeting_occurred_at(raw: str | None) -> tuple[str | None, MeetingTimePrecision]:
    """Validate an optional original meeting date/timestamp without coercing creation time."""
    if raw is None:
        return None, "unknown"
    text = raw.strip()
    if not text or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValueError("invalid occurred_at timestamp")
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        date.fromisoformat(text)
        return text, "day"
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    if "T" not in normalized and " " not in normalized:
        raise ValueError("invalid occurred_at timestamp")
    datetime.fromisoformat(normalized)
    time_part = normalized.split("T", 1)[1] if "T" in normalized else normalized.split(" ", 1)[1]
    for sep in ("+", "-"):
        if sep in time_part[1:]:
            time_part = time_part.split(sep, 1)[0]
            break
    precision: MeetingTimePrecision = "minute" if time_part.count(":") == 1 else "second"
    return text, precision


def resolve_meeting_time(
    *,
    occurred_at: str | None,
    time_source: MeetingTimeSource | None,
    time_trusted: bool | None,
    time_precision: MeetingTimePrecision | None,
    input_kind: Literal["live", "audio_file"] = "audio_file",
    default_live_iso: str | None = None,
    explicit_fields: set[str] | frozenset[str] = frozenset(),
) -> dict[str, str | bool | None]:
    """Normalize original meeting time metadata under V3.1 §03.4 / F5 fail-closed trust rules."""
    if not explicit_fields:
        if input_kind == "live":
            iso_now = default_live_iso or datetime.now().astimezone().isoformat(timespec="seconds")
            return {
                "occurred_at": iso_now,
                "time_source": "session_clock",
                "time_trusted": True,
                "time_precision": "second",
            }
        return {
            "occurred_at": None,
            "time_source": "import_clock",
            "time_trusted": False,
            "time_precision": "unknown",
        }

    parsed_at, inferred_precision = parse_meeting_occurred_at(occurred_at)
    if parsed_at is None:
        if time_trusted is True:
            raise ValueError("missing occurred_at cannot be marked trusted")
        if time_precision not in (None, "unknown"):
            raise ValueError("missing occurred_at must use unknown precision")
        resolved_source: MeetingTimeSource = (
            time_source if time_source in UNTRUSTED_MEETING_TIME_SOURCES
            else ("import_clock" if input_kind == "audio_file" and time_source is None else "unknown")
        )
        return {
            "occurred_at": None,
            "time_source": resolved_source,
            "time_trusted": False,
            "time_precision": "unknown",
        }

    resolved_precision: MeetingTimePrecision = time_precision or inferred_precision
    if resolved_precision == "unknown":
        resolved_precision = inferred_precision

    if time_source in UNTRUSTED_MEETING_TIME_SOURCES:
        if time_trusted is True:
            raise ValueError("unverified time source cannot be marked trusted")
        return {
            "occurred_at": parsed_at,
            "time_source": time_source,
            "time_trusted": False,
            "time_precision": resolved_precision,
        }

    if time_source in TRUSTED_MEETING_TIME_SOURCES:
        return {
            "occurred_at": parsed_at,
            "time_source": time_source,
            "time_trusted": True if time_trusted is None else bool(time_trusted),
            "time_precision": resolved_precision,
        }

    # time_source was omitted while occurred_at was explicitly provided.
    if time_trusted is True:
        return {
            "occurred_at": parsed_at,
            "time_source": "session_clock" if input_kind == "live" else "user_confirmed",
            "time_trusted": True,
            "time_precision": resolved_precision,
        }
    if input_kind == "live" and time_trusted is None:
        return {
            "occurred_at": parsed_at,
            "time_source": "session_clock",
            "time_trusted": True,
            "time_precision": resolved_precision,
        }
    return {
        "occurred_at": parsed_at,
        "time_source": "unknown",
        "time_trusted": False,
        "time_precision": resolved_precision,
    }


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


class PostMinutesChoice(Contract):
    enabled: bool = Field(strict=True)
    version: str = Field(pattern=r"^(initial|[a-f0-9]{32})$")
    recipient: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class NewMeeting(Contract):
    post_minutes: PostMinutesChoice | None = Field(default=None, exclude=True)
    title: str = Field(min_length=1, max_length=120)
    data_scope: Literal["synthetic", "real"] = "real"
    input_kind: Literal["live", "audio_file"] = "live"
    permissions: MeetingPermissions | None = None
    audio_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$", exclude=True)
    save_as_default: bool = Field(default=False, exclude=True)
    audio_source: Literal["system", "microphone", "both"] = Field(default="both", exclude=True)
    occurred_at: str | None = Field(default=None, max_length=64, exclude=True)
    time_source: MeetingTimeSource | None = Field(default=None, exclude=True)
    time_trusted: bool | None = Field(default=None, exclude=True)
    time_precision: MeetingTimePrecision | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def validate_original_time(self):
        time_fields = {"occurred_at", "time_source", "time_trusted", "time_precision"} & self.model_fields_set
        if time_fields:
            resolve_meeting_time(
                occurred_at=self.occurred_at,
                time_source=self.time_source,
                time_trusted=self.time_trusted,
                time_precision=self.time_precision,
                input_kind=self.input_kind,
                explicit_fields=time_fields,
            )
        return self


class MeetingTimeUpdate(Contract):
    occurred_at: str | None = Field(default=None, max_length=64)
    time_source: MeetingTimeSource | None = None
    time_trusted: bool | None = None
    time_precision: MeetingTimePrecision | None = None

    @model_validator(mode="after")
    def validate_revision(self):
        effective_source = self.time_source
        if effective_source is None and self.occurred_at is not None and self.time_trusted is not False:
            effective_source = "user_confirmed"
        resolve_meeting_time(
            occurred_at=self.occurred_at,
            time_source=effective_source,
            time_trusted=self.time_trusted,
            time_precision=self.time_precision,
            input_kind="audio_file",
            explicit_fields=self.model_fields_set or {"occurred_at"},
        )
        return self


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
    occurred_at: str | None = Field(default=None, max_length=64)
    time_source: MeetingTimeSource | None = None
    time_trusted: bool | None = None
    time_precision: MeetingTimePrecision | None = None

    @model_validator(mode="after")
    def validate_import_time(self):
        time_fields = {"occurred_at", "time_source", "time_trusted", "time_precision"} & self.model_fields_set
        if time_fields:
            resolve_meeting_time(
                occurred_at=self.occurred_at,
                time_source=self.time_source,
                time_trusted=self.time_trusted,
                time_precision=self.time_precision,
                input_kind="audio_file",
                explicit_fields=time_fields,
            )
        return self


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
    authorization_generation: int | None = Field(default=None, ge=0)
    capture_started_at: float | None = Field(default=None, ge=0)
    capture_ended_at: float | None = Field(default=None, ge=0)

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


class LocalOnlyResumeRequest(Contract):
    resume_text_model: bool = True
    resume_cloud_audio: bool = False
    capture_epoch: str | None = Field(default=None, min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_-]+$")
    model_recipient: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    speech_provider: str | None = Field(default=None, min_length=1, max_length=64)
    speech_destination: str | None = Field(default=None, min_length=1, max_length=500)
    speech_settings_revision: int | None = Field(default=None, ge=0)
    speech_sources: list[str] | None = Field(default=None, max_length=4)


class BusinessMemoryCapabilitiesUpdate(Contract):
    in_meeting_local: bool | None = None
    in_meeting_model: bool | None = None
    live_reminder: bool | None = None
    post_meeting_extract: bool | None = None
    post_meeting_delta: bool | None = None
    history_catalog: bool | None = None
    local_timeline: bool | None = None
    ask_evolution: bool | None = None
    pause_new_learning: bool | None = None


class MemoryCorrectionRequest(Contract):
    action: Literal[
        "ignore",
        "wrong_link",
        "undo_correction",
        "edit",
        "pin",
        "revoke",
        "forget",
        "relink",
    ]
    target_id: str | None = Field(default=None, min_length=1, max_length=200)
    issue_id: str | None = Field(default=None, min_length=1, max_length=200)
    aspect_key: str | None = Field(default=None, max_length=120)
    scope: str | None = Field(default=None, max_length=120)
    meeting_id: str | None = Field(default=None, min_length=1, max_length=120)
    segment_id: str | None = Field(default=None, min_length=1, max_length=240)
    reminder_id: str | None = Field(default=None, min_length=1, max_length=200)
    alert_kind: str | None = Field(default=None, max_length=80)
    feature_key: str | None = Field(default=None, max_length=160)
    undo_token: str | None = Field(default=None, min_length=1, max_length=240)
    expected_version: int | None = Field(default=None, ge=0)
    value: str | None = Field(default=None, max_length=400)
    owner_note: str | None = Field(default=None, max_length=400)
    pinned: bool | None = None
    reason: str | None = Field(default=None, max_length=240)


class MemoryJobRecoverRequest(Contract):
    action: Literal[
        "check_outcome",
        "mark_completed",
        "confirm_resend",
        "resume_unsent",
        "cancel",
    ]
    recipient_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    confirm_resend: bool = False


class MinutesSyncMemoryCorrectionRequest(Contract):
    issue_id: str | None = Field(default=None, max_length=200)
    subject: str | None = Field(default=None, max_length=120)
    aspect_key: str | None = Field(default=None, max_length=120)
    scope: str = Field(default="", max_length=120)
    baseline_text: str | None = Field(default=None, max_length=200000)
    edited_text: str = Field(min_length=1, max_length=200000)
    anchor_segment_id: str | None = Field(default=None, max_length=240)
    dry_run: bool = False
