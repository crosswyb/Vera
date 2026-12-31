"""Register v2 routes under the existing authentication/Origin boundary."""

import inspect
import os
import secrets
import threading
import time
from collections import OrderedDict
from typing import Literal

from flask import Response, g, jsonify, render_template, request
from pydantic import Field, ValidationError
from werkzeug.exceptions import RequestEntityTooLarge

from live.artifact_writer import digest
from live.reference_parser import MAX_FILE_BYTES
from live.deletion_originals import DeletedOriginals
from live.meeting_ask import AskRequest, HistoryGrant, MeetingAsk
from live.model_budget import ModelBudget
from live.model_transport import ModelRequestError
from live.provider_settings import ProviderSettings, SettingsUpdate
from live.readiness import register_readiness
from live.speech_settings import LOCAL_SPEECH_PROVIDERS, SpeechSettingsUpdate, SpeechTestRequest, SpeechTestResult, SpeechTests
from live.speaker_attribution import LOCAL_CLIENTS, register_speaker_attribution
from live.store import LiveError, encode, match_if_none_match, require
from live.workbench import Workbench
from live.workbench_contracts import (AudioEvent, AudioImport, AudioImportFinish, BusinessMemoryCapabilitiesUpdate,
    CaptureFinish, CaptureRelease, ClaimAuditItemAction,
    ClaimAuditPromoteRequest, ClaimAuditRunRequest, Contract, DeleteMeeting,
    EditQuestion, LocalOnlyResumeRequest, MeetingControl, MeetingDefaultsUpdate, MeetingPermissions,
    MeetingPermissionsUpdate, MeetingTimeUpdate, MemoryCorrectionRequest, MemoryJobRecoverRequest,
    MinutesSyncMemoryCorrectionRequest, NewMeeting, NewQuestion,
    QuestionAction, RecordingStart,
    RenameMeeting, SceneGateOverride, SpeechAuthorization, SpeechSessionRequest, SummaryRetry, SummaryRevisionEdit,
    SummaryRevisionVersion, Utterance, AudioImportResume, TranscriptCorrection)


class EvidenceRead(Contract):
    version: int = Field(ge=1)
    generation: int = Field(ge=1)
    state: str = Field(min_length=1, max_length=64)
    kind: Literal["meeting_evidence", "source_refs"]
    index: int = Field(ge=0)
    segment_id: str = Field(min_length=1, max_length=240)
    revision: int = Field(ge=1)
    transcript_epoch: int = Field(ge=0)


class OriginalSaveTicket(Contract):
    ticket: str = Field(pattern=r"^[a-f0-9]{64}$")


class OriginalSaveCommit(OriginalSaveTicket):
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class OriginalSaveTransfer(OriginalSaveTicket):
    destination: str = Field(min_length=1, max_length=4096)


class AskSessionStart(Contract):
    meeting_id: str | None = Field(default=None, min_length=1, max_length=120)


class BusinessMemoryConsent(Contract):
    recipient_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    enabled: bool
    artifact_contract: Literal[1] | None = None
    realtime: bool | None = None
    history: bool | None = None
    learn_completed: bool | None = None
    learn_future: bool | None = None
    allow_history_questions: bool | None = None
    allow_archive_sources: bool | None = None
    cross_meeting_assist: bool | None = None
    keep_legacy_scope: bool | None = None
    capabilities: BusinessMemoryCapabilitiesUpdate | None = None
    assist_scopes: dict[str, bool] | None = None


class BusinessMemoryBackfill(Contract):
    recipient_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    meeting_ids: list[str] = Field(min_length=1, max_length=100)


class BusinessMemoryNewBackfill(BusinessMemoryBackfill):
    allow_archive_sources: Literal[True] | None = None


class BusinessMemoryLearningControl(Contract):
    recipient_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    action: Literal["pause", "resume", "stop"]


class MeetingLearningRetry(Contract):
    confirm_resend: bool
    retry_token: str = Field(pattern=r"^[a-f0-9]{64}$")


class BusinessMemoryExclusion(Contract):
    excluded: bool


class BusinessMemoryAction(Contract):
    action: str
    meeting_id: str | None = Field(default=None, min_length=1, max_length=120)
    question_id: str | None = Field(default=None, min_length=1, max_length=120)
    expected_version: int | None = Field(default=None, ge=1)


class TranscriptRelistenResult(Contract):
    lease: str = Field(pattern=r"^[a-f0-9]{32}$")
    text: str = Field(max_length=5000)
    provider: Literal["apple_local", "qwen_local"] | None = Field(default=None)


class LocalOnlySwitchRequest(Contract):
    capture_epoch: str | None = Field(default=None, min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_-]+$")
    reason: str | None = Field(default=None, max_length=120)


class LocalOnlyStopReceipt(Contract):
    meeting_id: str = Field(min_length=1, max_length=120)
    capture_epoch: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_-]+$")
    cloud_stopped: bool
    buffer_cleared: bool
    fallback_provider: Literal["qwen_local", "apple_local", "local_asr_unavailable"]


class LocalOnlyVerifyTimeout(Contract):
    capture_epoch: str | None = Field(default=None, min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_-]+$")
    reason: str = Field(default="native_receipt_timeout", min_length=1, max_length=120)


class LocalOnlyPostMeetingScope(Contract):
    allow_restricted_segments: bool
    model_recipient: str = Field(pattern=r"^[a-f0-9]{64}$")


def resolve_minutes_v2_enabled(env=None, *, testing: bool = False) -> bool:
    source = os.environ if env is None else env
    raw = source.get("VERA_MINUTES_V2")
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() not in {"0", "false", "no"}
    return not bool(testing)


def register_workbench(app, store):
    def enabled(key):
        return os.getenv(key, "false").lower() in {"1", "true", "yes"}

    settings = ProviderSettings(app.config.get("WORKBENCH_SETTINGS_PATH"))
    caps = {**settings.current.capabilities(), "settings_editable": settings.path is not None,
            "model_meeting_ids": list(filter(None, os.getenv("ZSJH_WB_MODEL_MEETING_IDS", "").split(","))),
            "search_meeting_ids": list(filter(None, os.getenv("ZSJH_WB_SEARCH_MEETING_IDS", "").split(","))),
            "audio_enabled": enabled("ZSJH_WB_AUDIO_APPROVED"), "retention_days": None,
            "model_request_limit": ModelBudget.parse_limit(os.getenv("ZSJH_WB_MODEL_REQUEST_LIMIT") or os.getenv("ZSJH_LIVE_MODEL_REQUEST_LIMIT", "6")),
            "search_request_limit": ModelBudget.parse_limit(os.getenv("ZSJH_WB_SEARCH_REQUEST_LIMIT", "10")),
            "research_slots": 2, "native_audio_status": "development_build", "tencent_voice_status": "not_verified",
            "topics_enabled": False, "topic_ask_enabled": False,
            "minutes_v2": resolve_minutes_v2_enabled(testing=bool(app.config.get("TESTING", False)))}
    caps.update(app.config.get("WORKBENCH_CAPABILITIES", {}))
    root = app.config.get("WORKBENCH_ROOT") or os.getenv("ZSJH_WB_OUTPUT_ROOT") or store.path.parent / "workbench-meetings"
    wb = Workbench(store, root, caps)
    wb.provider_settings = settings
    ask = MeetingAsk(wb, settings)
    wb.meeting_ask = ask
    ask.sync_recipient()
    app.extensions["meeting_ask"] = ask
    from live.feishu_api import register_feishu
    register_feishu(app, wb)
    from live.minutes_service import register_minutes
    project_minutes = register_minutes(app, wb)
    if caps.get("minutes_v2"):
        from live.obsidian_api import register_obsidian
        register_obsidian(app, wb, project_minutes)
    app.extensions["workbench"] = wb
    app.extensions["workbench_settings"] = settings
    probe_slot = threading.BoundedSemaphore(1)
    speech_tests = SpeechTests()
    speech_token = app.config.get("WORKBENCH_SPEECH_TOKEN")

    def require_native_speech():
        presented = request.headers.get('X-ZSJH-Speech-Token', '')
        require(speech_token and secrets.compare_digest(presented.encode(), speech_token.encode()),
                "只允许本机桌面语音组件访问", 403)

    def speech_test_owner(test_id, native=False):
        if native:
            require_native_speech()
            if g.member['role'] == 'owner':
                return speech_tests.find(test_id, g.member['id'])
            require(g.member['role'] == 'agent', '只允许本机桌面语音组件访问', 403)
            speech_tests.prune()
            job = speech_tests.jobs.get(test_id)
            require(job is not None and job['project_id'] == g.member['project_id'], '测试不存在或已过期', 404)
            return job
        settings_owner()
        return speech_tests.find(test_id, g.member['id'])

    def settings_owner():
        require(g.member["role"] == "owner", "只有工作区主持人可以配置服务", 403)

    @app.get("/live/v2/storage")
    def workbench_storage():
        return jsonify(wb.storage(g.member))

    @app.put("/live/v2/storage")
    def workbench_save_storage():
        return jsonify(wb.set_storage(g.member, request.get_json(silent=True)))

    @app.get("/live/v2/settings")
    def workbench_settings():
        settings_owner()
        with settings.lock:
            defaults = ask.project_meeting_defaults(g.member["project_id"], g.member["id"])
            return jsonify(**settings.public(), meeting_defaults=defaults,
                           capabilities={**settings.current.capabilities(), "meeting_defaults": defaults})

    @app.post("/live/v2/settings/speech/tests")
    def workbench_start_speech_test():
        settings_owner()
        require(speech_token, "请在桌面应用中测试云端语音转写", 409)
        with settings.lock:
            result = speech_tests.start(settings.current, body(SpeechTestRequest), g.member['id'])
            speech_tests.jobs[result['test_id']]['project_id'] = g.member['project_id']
            return jsonify(result), 201

    @app.get("/live/v2/settings/speech/tests/<test_id>")
    def workbench_get_speech_test(test_id):
        with settings.lock:
            return jsonify(speech_tests.public(speech_test_owner(test_id)))

    @app.delete("/live/v2/settings/speech/tests/<test_id>")
    def workbench_delete_speech_test(test_id):
        with settings.lock:
            speech_test_owner(test_id)
            speech_tests.jobs.pop(test_id)
        return jsonify(cancelled=True)

    @app.post("/live/v2/settings/speech/tests/<test_id>/session")
    def workbench_claim_speech_test(test_id):
        with settings.lock:
            return jsonify(speech_tests.claim(speech_test_owner(test_id, native=True)))

    @app.post("/live/v2/settings/speech/tests/<test_id>/result")
    def workbench_finish_speech_test(test_id):
        with settings.lock:
            return jsonify(speech_tests.finish(speech_test_owner(test_id, native=True), body(SpeechTestResult)))

    @app.put("/live/v2/settings/speech")
    def workbench_save_speech():
        settings_owner()
        with settings.lock:
            candidate = speech_tests.save(settings.current, body(SpeechSettingsUpdate), g.member['id'])
            settings.commit(candidate)
            caps.update(candidate.capabilities())
            defaults = ask.project_meeting_defaults(g.member["project_id"], g.member["id"])
            return jsonify(**settings.public(), meeting_defaults=defaults,
                           capabilities={**candidate.capabilities(), "meeting_defaults": defaults})

    @app.put("/live/v2/settings/post-minutes")
    def workbench_save_post_minutes():
        from live import post_minutes
        from live.workbench_contracts import PostMinutesChoice
        settings_owner()
        choice = body(PostMinutesChoice)
        with settings.lock:
            with store.transaction() as db:
                post_minutes.save(wb, db, g.member, choice)
            return jsonify(meeting_defaults=ask.project_meeting_defaults(g.member["project_id"], g.member["id"]))

    @app.put("/live/v2/settings/meeting-defaults")
    def workbench_save_meeting_defaults():
        settings_owner()
        return jsonify(meeting_defaults=ask.save_meeting_defaults(g.member, body(MeetingDefaultsUpdate)))

    @app.put("/live/v2/settings/archive")
    def workbench_save_archive():
        settings_owner()
        value = request.get_json(silent=True)
        require(isinstance(value, dict) and set(value) == {"revision", "keep_original_caf"}
                and type(value["revision"]) is int and type(value["keep_original_caf"]) is bool,
                "归档设置参数无效", 400)
        with settings.lock:
            require(value["revision"] == settings.current.revision, "设置已更新，请重新载入后再试。", 409)
            candidate = settings.current.model_copy(update={"revision": value["revision"] + 1,
                                                           "keep_original_caf": value["keep_original_caf"]})
            settings.commit(candidate)
            caps["settings_revision"] = candidate.revision
            return jsonify(revision=candidate.revision, keep_original_caf=candidate.keep_original_caf)

    @app.put("/live/v2/settings")
    def workbench_save_settings():
        settings_owner()
        update = body(SettingsUpdate)
        # Prepare before committing, then swap the pair in one scheduler lock.
        # Audio ingestion and the running task's immutable clients are untouched.
        with settings.lock:
            candidate = settings.preview(update)
            runtime = getattr(wb, "runtime", None)
            services = runtime.prepare_configuration(candidate) if runtime else None
            try:
                settings.commit(candidate)
            except Exception:
                if runtime:
                    runtime.retire_configuration(services)
                raise
            if runtime:
                runtime.install_configuration(services, candidate.capabilities())
            else:
                caps.update(candidate.capabilities())
            ask.sync_recipient()
            defaults = ask.project_meeting_defaults(g.member["project_id"], g.member["id"])
            return jsonify(**settings.public(), meeting_defaults=defaults,
                           capabilities={**dict(caps), "meeting_defaults": defaults})

    @app.post("/live/v2/settings/test/<kind>")
    def workbench_test_settings(kind):
        settings_owner()
        require(kind in {"model", "search"}, "未知服务", 404)
        candidate = settings.preview(body(SettingsUpdate))
        require(probe_slot.acquire(blocking=False), "连接测试正在进行，请稍候。", 409)
        from live.workbench_runtime import OutcomeUnknown, TextModel
        from live.source_reader import SearchOutcomeUnknown, build_search_client, read_sources
        started = time.monotonic()
        service = None
        try:
            if kind == "model":
                require(candidate.model.configured, "请先填写 BaseURL、模型名称和 APIKey；本机免密服务可留空密钥。", 400)
                service = TextModel(ModelBudget(limit=os.getenv("ZSJH_WB_MODEL_REQUEST_LIMIT")), candidate.model)
                result = service.call('This is a synthetic connection test. Return only JSON: {"ok":true}.', {"test": "synthetic"})
                require(isinstance(result, dict) and result.get("ok") is True, "模型已响应，但未返回预期 JSON；请检查模型与输出参数。", 400)
                return jsonify(ok=True, message="模型已连接，JSON 回答正常。", elapsed_ms=round((time.monotonic() - started) * 1000))
            key = candidate.search.key(candidate.model)
            require(bool(key), "请填写搜索服务的 APIKey。", 400)
            budget = ModelBudget(path=os.getenv("ZSJH_WB_SEARCH_USAGE_DB", ".zsjh/workbench-search-usage.sqlite3"),
                                 limit=os.getenv("ZSJH_WB_SEARCH_REQUEST_LIMIT", "10"))
            service = build_search_client(candidate.search.provider, key, budget, candidate.search.base_url)

            def still_approved():
                # Testing an unsaved draft authorizes this fixed synthetic probe
                # only. A concurrent settings change invalidates remaining POSTs.
                with settings.lock:
                    require(settings.current.revision == candidate.revision - 1, "设置已变更，请重新测试搜索连接。", 409)

            results = service.search("Python official documentation", before_dispatch=still_approved)
            sources = read_sources(results)
            warning = "" if sources else "已连通搜索接口，但未取得可引用原文；请检查服务商状态、额度或内容覆盖。"
            return jsonify(ok=True, message=warning or f"搜索已连接，返回 {len(results)} 条结果、{len(sources)} 份可引用资料。",
                           warning=warning, result_count=len(results), source_count=len(sources),
                           elapsed_ms=round((time.monotonic() - started) * 1000))
        except LiveError:
            raise
        except Exception as exc:
            from live.failure_diagnostics import describe_failure
            from live.output_validation import failure_message
            details = describe_failure(exc, "detecting" if kind == "model" else "searching", "model" if kind == "model" else "search")
            status = getattr(exc, "status", None)
            if status is None and str(exc).startswith("search HTTP "):
                try:
                    status = int(str(exc).rsplit(" ", 1)[1])
                except ValueError:
                    pass
            if isinstance(exc, ModelRequestError):
                message = exc.public_message()
            elif status:
                message = f"服务返回 HTTP {status}，请检查地址、密钥和模型权限。"
            elif isinstance(exc, ValueError) and ("接口地址" in str(exc) or "搜索凭据" in str(exc)):
                message = str(exc)
            else:
                message = ("请求结果未知，请检查网络后手动重试。" if isinstance(exc, (OutcomeUnknown, SearchOutcomeUnknown)) else
                    "调用次数已达当前配置上限。" if isinstance(exc, RuntimeError) and "limit reached" in str(exc) else
                    "服务未返回预期格式，请检查接口类型与高级参数。")
            if isinstance(exc, (OutcomeUnknown, SearchOutcomeUnknown)):
                message = failure_message(details) + " " + details.get("suggestion", "")
            return jsonify(ok=False, message=message, error_details=details, elapsed_ms=round((time.monotonic() - started) * 1000))
        finally:
            try:
                if service is not None:
                    service.close()
                    service.budget.close()
            finally:
                probe_slot.release()

    def body(contract, **invalid_body_details):
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise LiveError("请求必须是 JSON 对象", **invalid_body_details)
        return contract.model_validate(data)
    register_readiness(app, wb, body)
    register_speaker_attribution(app, wb, body)
    from live.speaker_cleanup import register_speaker_cleanup
    from live.speaker_local import register_speaker_local

    register_speaker_cleanup(app, wb, body)
    register_speaker_local(app, wb, body)

    def question_write_body(contract):
        # Keep this strictly outside wb.edit/action. A later index export may
        # fail even when the question change itself has already committed.
        try:
            return body(contract, write_status="not_applied")
        except RequestEntityTooLarge as exc:
            raise LiveError(exc.description, 413, write_status="not_applied") from exc
        except ValidationError as exc:
            raise LiveError("字段或动作不符合实时契约", 400, write_status="not_applied") from exc

    @app.get("/live/v2/settings/memory")
    def workbench_memory():
        return jsonify(wb.memory_preferences.list(g.member))

    @app.post("/live/v2/settings/memory")
    def workbench_add_memory():
        return jsonify(wb.memory_preferences.create(g.member, request.get_json(silent=True))), 201

    @app.patch("/live/v2/settings/memory/<rule_id>")
    def workbench_edit_memory(rule_id):
        return jsonify(wb.memory_preferences.update(g.member, rule_id, request.get_json(silent=True)))

    @app.delete("/live/v2/settings/memory/<rule_id>")
    def workbench_delete_memory(rule_id):
        require(request.get_json(silent=True) == {}, "删除只接收偏好编号", 400)
        return jsonify(wb.memory_preferences.delete(g.member, rule_id))

    @app.post("/live/v2/settings/memory/candidates/<candidate_id>")
    def workbench_resolve_memory(candidate_id):
        value = request.get_json(silent=True)
        require(isinstance(value, dict) and set(value) == {"action"} and
                value["action"] in ("confirm", "ignore"), "请选择确认或忽略", 400)
        return jsonify(wb.memory_preferences.resolve(g.member, candidate_id, value["action"]))

    @app.get("/live/v2/settings/memory/history")
    def workbench_memory_history():
        return jsonify(ask.history_settings(g.member))

    @app.put("/live/v2/settings/memory/history/<mid>")
    def workbench_save_memory_history(mid):
        return jsonify(ask.set_history_grant(g.member, mid, body(HistoryGrant)))

    def memory_recipient(expected=None, *, enabled=False):
        recipient = ask.current_recipient()
        require(expected is None or recipient["recipient_id"] == expected, "模型接收方已变更，请重新确认用途", 409)
        if enabled:
            require(settings.current.model.enabled and settings.current.model.configured,
                    "请先配置并启用文字模型", 409)
        return recipient

    @app.get("/live/v2/meetings/<mid>/memory-learning")
    def workbench_meeting_learning(mid):
        settings_owner()
        with settings.lock:
            return jsonify(wb.business_memory.meeting_learning(g.member, mid))

    @app.post("/live/v2/meetings/<mid>/memory-learning/retry")
    def workbench_retry_meeting_learning(mid):
        settings_owner()
        value = body(MeetingLearningRetry)
        require(value.confirm_resend, "请先确认本次重新发送的范围和接收方", 400)
        with settings.lock:
            return jsonify(wb.business_memory.retry_meeting_learning(g.member, mid, value.retry_token))

    def recipient_identity_payload(recipient):
        target = wb.business_memory._learning_target(recipient, settings.current.model) if recipient else None
        return {
            "recipient_id": (recipient or {}).get("recipient_id", ""),
            "name": (target or {}).get("recipient_name") or (recipient or {}).get("name") or "当前模型",
            "interface": (target or {}).get("recipient_interface") or "",
        }

    @app.get("/live/v2/settings/business-memory")
    def workbench_business_memory():
        settings_owner()
        with settings.lock:
            is_get = request.method == "GET"
            if is_get:
                store.sync_external_version()
            recipient = memory_recipient()
            ver_before = None
            etag_before = None
            if is_get:
                from live.artifact_writer import digest
                from live.business_memory import _today
                from live.store import encode

                ver_before = wb._home_version
                ask_available = wb.business_memory._artifact_ask_available()
                evo_enabled = wb.business_memory._memory_evolution_enabled()
                rec_sig = digest(encode(recipient))[:12]
                etag_before = (
                    f'"bm:{wb.boot_id}:{ver_before}:{g.member["project_id"]}:{g.member["id"]}:'
                    f'{settings.current.revision}:{rec_sig}:{int(bool(caps["model_enabled"]))}:'
                    f'{int(bool(wb.business_memory._quality_trial()))}:'
                    f'{int(bool(ask_available))}:{int(bool(evo_enabled))}:{_today()}"'
                )
                if (matched := match_if_none_match(request.headers.get("If-None-Match"), etag_before)):
                    return "", 304, {"ETag": matched, "Cache-Control": "no-store"}
            raw_body, value_ask_available = wb.business_memory.settings_json(
                g.member,
                recipient["recipient_id"],
                extra_fields={
                    "recipient": recipient,
                    "recipient_identity": recipient_identity_payload(recipient),
                    "model_enabled": bool(caps["model_enabled"]),
                },
            )
            response = Response(raw_body, mimetype="application/json")
            if is_get and etag_before:
                store.sync_external_version()
                if (wb._home_version == ver_before
                        and value_ask_available == ask_available
                        and wb.business_memory._artifact_ask_available() == ask_available
                        and wb.business_memory._memory_evolution_enabled() == evo_enabled):
                    response.headers["ETag"] = etag_before
            return response

    @app.put("/live/v2/settings/business-memory")
    def workbench_save_business_memory():
        settings_owner()
        value = body(BusinessMemoryConsent)
        with settings.lock:
            recipient = memory_recipient(value.recipient_id, enabled=value.enabled)
            require(value.enabled or value.allow_history_questions is None,
                    "关闭记忆时不改变往期问答授权", 400)
            cap_dict = value.capabilities.model_dump(exclude_none=True) if value.capabilities is not None else None
            with store.transaction() as db:
                if value.allow_history_questions is not None:
                    ask.set_history_default(db, g.member, recipient["recipient_id"], value.allow_history_questions)
                wb.business_memory.configure(g.member, recipient["recipient_id"], value.enabled,
                                             realtime=value.realtime, history=value.history,
                                             learn_completed=value.learn_completed,
                                             learn_future=value.learn_future,
                                             allow_archive_sources=value.allow_archive_sources,
                                             connection=db, artifact_contract=value.artifact_contract,
                                             cross_meeting_assist=value.cross_meeting_assist,
                                             assist_scopes=value.assist_scopes,
                                             capabilities=cap_dict,
                                             keep_legacy_scope=value.keep_legacy_scope,
                                             include_view=False)
            return workbench_business_memory()

    @app.get("/live/v2/settings/business-memory/issues")
    def workbench_business_memory_issues():
        settings_owner()
        display_shared = (request.args.get("display_shared") or "").strip().lower() in {"1", "true", "yes"}
        query = request.args.get("q") if "q" in request.args else request.args.get("query", "")
        initiative_id = request.args.get("initiative_id") or None
        with settings.lock:
            recipient = memory_recipient()
            payload = wb.business_memory.issues_timeline(
                g.member,
                recipient["recipient_id"],
                query=query or "",
                initiative_id=initiative_id,
                display_shared=display_shared,
            )
            if not display_shared:
                payload["recipient_identity"] = recipient_identity_payload(recipient)
        return jsonify(payload), 200, {"Cache-Control": "no-store"}

    @app.post("/live/v2/business-memory/corrections")
    @app.post("/live/v2/settings/business-memory/corrections")
    def workbench_business_memory_corrections():
        settings_owner()
        req = body(MemoryCorrectionRequest)
        return jsonify(wb.business_memory.apply_memory_correction(g.member, req))

    @app.get("/live/v2/business-memory/cleanups")
    @app.get("/live/v2/settings/business-memory/cleanups")
    def workbench_business_memory_cleanups():
        settings_owner()
        verify_flag = (request.args.get("verify") or "").strip().lower() in {"1", "true", "yes"}
        return jsonify(wb.business_memory.list_cleanups(g.member, verify=verify_flag)), 200, {"Cache-Control": "no-store"}

    @app.post("/live/v2/business-memory/cleanups/verify")
    def workbench_verify_business_memory_cleanups():
        settings_owner()
        raw = request.get_json(silent=True) or {}
        require(isinstance(raw, dict) and set(raw) <= {"cleanup_id"}, "核实清理参数无效", 400)
        return jsonify(wb.business_memory.verify_cleanups(g.member, cleanup_id=raw.get("cleanup_id")))

    @app.post("/live/v2/settings/business-memory/jobs/<path:job_id>/recover")
    def workbench_recover_business_memory_job(job_id):
        settings_owner()
        value = body(MemoryJobRecoverRequest)
        with settings.lock:
            recipient = memory_recipient(value.recipient_id)
            return jsonify(wb.business_memory.recover_memory_job(
                g.member,
                job_id,
                value.action,
                recipient_id=recipient["recipient_id"],
                confirm_resend=value.confirm_resend,
            ))

    @app.post("/live/v2/settings/business-memory/backfill")
    def workbench_backfill_memory():
        settings_owner()
        value = body(BusinessMemoryNewBackfill)
        with settings.lock:
            recipient = memory_recipient(value.recipient_id, enabled=True)
            wb.business_memory.backfill(g.member, recipient["recipient_id"], value.meeting_ids,
                                       allow_archive_sources=value.allow_archive_sources is True,
                                       include_view=False)
            return workbench_business_memory()

    @app.post("/live/v2/settings/business-memory/recheck")
    def workbench_recheck_memory():
        settings_owner()
        # Older settings UIs had no per-meeting receipt; never treat the old
        # action as consent to send material again.
        raise LiveError("请打开本场学习状态，核对接收方和资料范围后确认重试", 409)

    @app.post("/live/v2/settings/business-memory/learning")
    def workbench_control_business_memory_learning():
        settings_owner()
        value = body(BusinessMemoryLearningControl)
        with settings.lock:
            recipient = memory_recipient(value.recipient_id, enabled=True)
            wb.business_memory.control_learning(g.member, recipient["recipient_id"], value.action,
                                                include_view=False)
            return workbench_business_memory()

    @app.put("/live/v2/settings/business-memory/meetings/<mid>")
    def workbench_exclude_memory_meeting(mid):
        settings_owner()
        wb.business_memory.exclude(g.member, mid, body(BusinessMemoryExclusion).excluded)
        return workbench_business_memory()

    @app.post("/live/v2/settings/business-memory/entries")
    def workbench_add_business_memory():
        settings_owner()
        wb.business_memory.edit(g.member, request.get_json(silent=True))
        return workbench_business_memory(), 201

    @app.patch("/live/v2/settings/business-memory/entries/<entry_id>")
    def workbench_edit_business_memory(entry_id):
        settings_owner()
        wb.business_memory.edit(g.member, request.get_json(silent=True), entry_id)
        return workbench_business_memory()

    @app.post("/live/v2/settings/business-memory/entries/<entry_id>/action")
    def workbench_act_on_business_memory(entry_id):
        settings_owner()
        value = body(BusinessMemoryAction)
        wb.business_memory.action(g.member, entry_id, value.action, value.meeting_id,
                                  expected_version=value.expected_version, question_id=value.question_id)
        return workbench_business_memory()

    @app.get("/live/v2/ask/sessions")
    def workbench_ask_sessions():
        return jsonify(ask.list_sessions(g.member))

    @app.get("/live/v2/ask/models")
    def workbench_ask_models():
        return jsonify(ask.model_catalog(g.member))

    @app.post("/live/v2/ask/session")
    def workbench_start_global_ask():
        return jsonify(ask.create_session(g.member, body(AskSessionStart).meeting_id, durable=True)), 201

    @app.get("/live/v2/ask/session/<sid>")
    def workbench_open_ask(sid):
        return jsonify(ask.get_session(g.member, sid))

    @app.delete("/live/v2/ask/session/<sid>")
    def workbench_clear_global_ask(sid):
        require(request.get_json(silent=True) == {}, "清空问答只接收会话编号", 400)
        return jsonify(ask.clear_session(g.member, None, sid, any_scope=True))

    @app.post("/live/v2/ask")
    def workbench_global_ask():
        req = body(AskRequest)
        candidate_mids = [
            m for m in (getattr(req, "meeting_id", None), getattr(req, "scope_meeting_id", None)) if m
        ]
        if getattr(req, "session_id", None):
            try:
                sess = ask.get_session(g.member, req.session_id)
                for key in ("meeting_id", "scope_meeting_id"):
                    if sess.get(key) and sess[key] not in candidate_mids:
                        candidate_mids.append(sess[key])
            except LiveError:
                pass
        if candidate_mids:
            with store.read_transaction() as rdb:
                for target_mid in candidate_mids:
                    target_meeting = wb._meeting(rdb, g.member, target_mid)
                    require(
                        not wb._is_meeting_local_only_active(target_meeting),
                        "本场处于仅本机模式，已停止向外部模型发送问答请求",
                        409,
                    )
                    require(
                        not wb._has_unapproved_local_only_segments(target_meeting),
                        "本场包含仅本机期间的受限片段，外发问答须另行明确选择处理范围",
                        409,
                    )
        return jsonify(ask.ask(g.member, None, req, any_scope=True,
                               speaker_read_allowed=request.remote_addr in LOCAL_CLIENTS))

    @app.post("/live/v2/meetings/<mid>/ask/session")
    def workbench_start_ask(mid):
        require(request.get_json(silent=True) == {}, "创建问答不接收额外参数", 400)
        return jsonify(ask.create_session(g.member, mid)), 201

    @app.post("/live/v2/meetings/<mid>/ask/workspace-session")
    def workbench_start_meeting_workspace_ask(mid):
        require(request.get_json(silent=True) == {}, "本场问答从会议详情发起", 400)
        return jsonify(ask.create_session(g.member, mid, durable=True, meeting_entry=True)), 201

    @app.delete("/live/v2/meetings/<mid>/ask/session/<sid>")
    def workbench_clear_ask(mid, sid):
        require(request.get_json(silent=True) == {}, "清空问答只接收会话编号", 400)
        return jsonify(ask.clear_session(g.member, mid, sid))

    @app.post("/live/v2/meetings/<mid>/ask")
    def workbench_ask(mid):
        with store.read_transaction() as rdb:
            target_meeting = wb._meeting(rdb, g.member, mid)
            require(
                not wb._is_meeting_local_only_active(target_meeting),
                "本场处于仅本机模式，已停止向外部模型发送问答请求",
                409,
            )
            require(
                not wb._has_unapproved_local_only_segments(target_meeting),
                "本场包含仅本机期间的受限片段，外发问答须另行明确选择处理范围",
                409,
            )
        return jsonify(ask.ask(g.member, mid, body(AskRequest),
                               speaker_read_allowed=request.remote_addr in LOCAL_CLIENTS))

    @app.post("/live/v2/meetings/<mid>/memory-feedback")
    def workbench_memory_feedback(mid):
        value = request.get_json(silent=True)
        require(isinstance(value, dict), "反馈必须是 JSON 对象", 400)
        if value.get("surface") == "answer":
            session_id, turn_id = value.pop("session_id", None), value.pop("turn_id", None)
            source_meeting_id = value.pop("source_meeting_id", None)
            require(isinstance(session_id, str) and isinstance(turn_id, str)
                    and len(session_id) == len(turn_id) == 32, "请在已显示的回答上提交写法反馈", 400)
            require(source_meeting_id is None or isinstance(source_meeting_id, str)
                    and 0 < len(source_meeting_id) <= 120, "反馈来源格式无效", 400)
            mid = ask.check_feedback(g.member, mid, session_id, turn_id, source_meeting_id)
        return jsonify(wb.memory_preferences.feedback(g.member, mid, value))

    @app.get("/workbench")
    def workbench_page():
        return render_template("workbench.html")

    def _verified_etag(etag_before, scope, mid=None):
        try:
            etag_after = wb.state_etag(g.member, scope, mid)
        except LiveError:
            return None
        return etag_before if etag_after == etag_before else None

    home_json_cache_lock = threading.Lock()
    home_json_cache = OrderedDict()
    home_json_cache_version = wb._home_page_version
    HOME_JSON_CACHE_MAXSIZE = 16

    def _clear_home_json_cache(external=False):
        nonlocal home_json_cache_version
        with home_json_cache_lock:
            if external or home_json_cache_version != wb._home_page_version:
                home_json_cache.clear()
                home_json_cache_version = wb._home_page_version

    store.add_invalidation_listener(_clear_home_json_cache)

    @app.get("/live/v2/home")
    def workbench_home():
        profiles = getattr(wb, "speaker_profiles", None)
        local_owner = request.remote_addr in LOCAL_CLIENTS and g.member["role"] == "owner"
        review = bool(local_owner and profiles and profiles.can_review(g.member))
        cleanup = getattr(wb, "speaker_cleanup", None)
        cleanup_available = bool(local_owner and cleanup and cleanup.owner_available(g.member))
        speaker_local = getattr(wb, "speaker_local", None)
        speaker_local_available = bool(local_owner and speaker_local is not None)
        speaker_local_enabled = speaker_local.is_enabled() if speaker_local_available else False
        extra_tag = ""
        if local_owner:
            extra_tag = f":lo1:sl{int(speaker_local_available)}{int(speaker_local_enabled)}:cl{int(cleanup_available)}"
        etag_base = wb.state_etag(g.member, "home")
        etag_before = f'{etag_base[:-1]}{extra_tag}"' if extra_tag and etag_base.endswith('"') else etag_base
        if not review:
            if (matched := match_if_none_match(request.headers.get("If-None-Match"), etag_before)):
                return "", 304, {"ETag": matched, "Cache-Control": "no-store"}
        # The home ETag already tracks public capabilities, role, member and
        # page version. Transcript-only commits must not evict these bytes.
        home_ver = wb._home_page_version
        cache_key = (g.member["project_id"], etag_before, review)
        with home_json_cache_lock:
            cached_bytes = home_json_cache.get(cache_key)
            if cached_bytes is not None:
                home_json_cache.move_to_end(cache_key)
        if cached_bytes is not None and _verified_etag(etag_base, "home"):
            response = Response(cached_bytes, status=200, mimetype="application/json")
            response.headers["Cache-Control"] = "no-store"
            if not review:
                response.headers["ETag"] = etag_before
            return response
        payload = wb.home(g.member, copy=False)
        if review:
            payload["capabilities"]["speaker_profiles_review"] = True
        if cleanup_available:
            payload["capabilities"]["speaker_cleanup_available"] = True
        if speaker_local_available:
            payload["capabilities"]["speaker_local_available"] = True
            payload["capabilities"]["speaker_local_enabled"] = speaker_local_enabled
        response = jsonify(payload)
        response.headers["Cache-Control"] = "no-store"
        if _verified_etag(etag_base, "home"):
            raw_bytes = response.get_data()
            with home_json_cache_lock:
                if wb._home_page_version == home_ver:
                    home_json_cache[cache_key] = raw_bytes
                    home_json_cache.move_to_end(cache_key)
                    while len(home_json_cache) > HOME_JSON_CACHE_MAXSIZE:
                        home_json_cache.popitem(last=False)
            if not review:
                response.headers["ETag"] = etag_before
        return response

    @app.get("/live/v2/update-readiness")
    def workbench_update_readiness():
        return jsonify(wb.update_readiness(g.member))

    @app.post("/live/v2/meetings")
    def workbench_create():
        value = body(NewMeeting)
        if value.permissions is None:
            value.permissions = MeetingPermissions()  # No implicit consent from older clients.
        created = wb.create(g.member, value, require_recipient=True)
        return jsonify(wb._redact_meeting_for_role(created, g.member["role"])), 201

    @app.patch("/live/v2/meetings/<mid>")
    def workbench_rename(mid):
        return jsonify(wb.rename_meeting(g.member, mid, body(RenameMeeting).title))

    @app.get("/live/v2/meetings/<mid>/deletion")
    def workbench_deletion_preview(mid):
        return jsonify(wb.deletion_preview(g.member, mid))

    @app.delete("/live/v2/meetings/<mid>")
    def workbench_delete(mid):
        return jsonify(wb.delete_meeting(g.member, mid, body(DeleteMeeting).confirmation))

    originals = DeletedOriginals(wb)

    def require_native_original_save():
        require(request.remote_addr in {"127.0.0.1", "::1"}, "仅允许本机桌面另存。", 403)
        require_native_speech()
        require(g.member["role"] == "owner", "仅工作区主持人可另存。", 403)

    @app.post("/live/v2/meetings/<mid>/deletion-originals")
    def workbench_list_deletion_originals(mid):
        require_native_original_save()
        return jsonify(items=originals.list(g.member, mid))

    @app.post("/live/v2/meetings/<mid>/deletion-originals/transfer")
    def workbench_transfer_deletion_original(mid):
        require_native_original_save()
        value = body(OriginalSaveTransfer)
        chunks, close, size = originals.open_for_transfer(g.member, mid, value.ticket, value.destination)
        response = Response(chunks, mimetype="application/octet-stream")
        response.content_length = size
        response.call_on_close(close)
        return response

    @app.post("/live/v2/meetings/<mid>/deletion-originals/commit")
    def workbench_commit_deletion_original(mid):
        require_native_original_save()
        value = body(OriginalSaveCommit)
        originals.authorize_publication(g.member, mid, value.ticket, value.sha256)
        return jsonify(authorized=True)

    def _cursor_basis(mid, cursor, tag_id):
        # A cursor belongs to one rendered baseline. Never combine a stale
        # cursor with another response's ETag, even for the same meeting.
        fingerprint = digest(encode([mid, g.member["id"], cursor, tag_id]))[:24]
        return f"{tag_id}.{fingerprint}"

    @app.get("/live/v2/meetings/<mid>/continuity")
    def workbench_meeting_continuity(mid):
        require(request.remote_addr in LOCAL_CLIENTS and g.member["role"] == "owner", "仅工作区主持人在本机可查看跨会连续性信息", 403)
        display_shared = (request.args.get("display_shared") or "").strip().lower() in {"1", "true", "yes"}
        return jsonify(wb.business_memory.meeting_continuity(
            g.member, mid, display_shared=display_shared,
        )), 200, {"Cache-Control": "no-store"}

    @app.post("/live/v2/meetings/<mid>/display-shared")
    def workbench_meeting_display_shared(mid):
        require(request.remote_addr in LOCAL_CLIENTS and g.member["role"] == "owner", "仅工作区主持人在本机可切换共享展示模式", 403)
        raw = request.get_json(silent=True)
        require(
            isinstance(raw, dict) and isinstance(raw.get("display_shared"), bool),
            "请提供布尔值 display_shared",
            400,
        )
        return jsonify(wb.set_meeting_display_shared(g.member, mid, raw["display_shared"]))

    @app.post("/live/v2/meetings/<mid>/original-date")
    def workbench_meeting_original_date(mid):
        require(g.member["role"] == "owner", "仅工作区主持人可修订原始会议日期", 403)
        req = body(MeetingTimeUpdate)
        updated_meeting = wb.update_meeting_time(g.member, mid, req)
        return jsonify(
            meeting=updated_meeting,
            continuity=wb.business_memory.meeting_continuity(g.member, mid),
        )

    @app.post("/live/v2/meetings/<mid>/minutes/sync-memory-correction")
    def workbench_minutes_sync_memory_correction(mid):
        require(request.remote_addr in LOCAL_CLIENTS and g.member["role"] == "owner", "仅工作区主持人在本机可同步纪要修订至记忆", 403)
        req = body(MinutesSyncMemoryCorrectionRequest)
        return jsonify(wb.business_memory.sync_minutes_correction(g.member, mid, req))

    @app.get("/live/v2/meetings/<mid>/snapshot")
    def workbench_snapshot(mid):
        # This QA-only capability has a different authority boundary from the
        # ordinary snapshot and must not be copied into a cacheable response.
        passive_poll = request.headers.get("X-Vera-Snapshot-Poll") == "1"
        delta_mode = request.args.get("delta") == "1"
        display_shared = (request.args.get("display_shared") or "").strip().lower() in {"1", "true", "yes"}
        speaker_qa = app.extensions.get("speaker_attribution_synthetic")
        local_owner = request.remote_addr in LOCAL_CLIENTS and g.member["role"] == "owner"
        speaker_version = speaker_qa.review_version(g.member, mid) if local_owner and speaker_qa else None
        cleanup = getattr(wb, "speaker_cleanup", None)
        cleanup_available = bool(local_owner and cleanup and cleanup.meeting_available(g.member, mid))
        speaker_local = getattr(wb, "speaker_local", None)
        speaker_local_available = bool(local_owner and speaker_local is not None)
        speaker_local_enabled = speaker_local.is_enabled() if speaker_local_available else False
        if speaker_version is not None:
            payload = wb.snapshot(
                g.member, mid, include_document_content=False, flush_archive=not passive_poll,
                display_shared=display_shared,
            )
            if cleanup_available:
                payload["capabilities"]["speaker_cleanup_available"] = True
            if speaker_local_available:
                payload["capabilities"]["speaker_local_available"] = True
                payload["capabilities"]["speaker_local_enabled"] = speaker_local_enabled
            payload["capabilities"].update(speaker_attribution_review=True, speaker_attribution_version=speaker_version)
            if app.extensions.get("speaker_confirmed_evidence_synthetic"):
                payload["capabilities"]["speaker_confirmed_evidence_review"] = True
            if getattr(wb, "speaker_audit_binding", None):
                payload["capabilities"]["speaker_audit_binding_review"] = True
            if (comparison := app.extensions.get("speaker_match_qa")) and comparison.can_review(g.member, mid):
                payload["capabilities"]["speaker_match_review"] = True
            live_match = app.extensions.get("speaker_live_match_qa")
            if live_match:
                target = app.config.get("WORKBENCH_SPEAKER_LIVE_MEETING")
                if target == mid and live_match.can_review(g.member, mid):
                    payload["capabilities"]["speaker_live_match_review"] = True
                if live_match.can_enroll(g.member, mid):
                    payload["capabilities"]["speaker_live_match_enrollment"] = True
            if isinstance(payload.get("meeting"), dict) and "continuity" in payload["meeting"]:
                payload["continuity"] = payload["meeting"]["continuity"]
            if delta_mode:
                payload = {**payload, "delta": False}
            return jsonify(payload), 200, {"Cache-Control": "no-store"}
        extra_tag = ""
        if local_owner:
            extra_tag = f":lo1:sl{int(speaker_local_available)}{int(speaker_local_enabled)}:cl{int(cleanup_available)}"
        if display_shared:
            extra_tag += ":ds1"
        delta_cursor = None
        cursor_valid_for_304 = not delta_mode
        if delta_mode:
            int_fields = ("ext", "since_seq", "db_seg_count", "rev_epoch", "retracted_count", "seg_reset_ver")
            str_fields = ("boot", "q_ver", "d_ver", "m_ver", "role")
            parsed = {}
            ok = True
            for k in int_fields:
                v = request.args.get(k, type=int)
                if v is None:
                    ok = False
                    break
                parsed[k] = v
            if ok:
                for k in str_fields:
                    v = request.args.get(k)
                    if not v:
                        ok = False
                        break
                    parsed[k] = v
            if ok:
                parsed["interim_seq"] = request.args.get("interim_seq", default=0, type=int) or 0
                ev_seq = request.args.get("since_ev_seq", type=int)
                if ev_seq is not None:
                    parsed["since_ev_seq"] = ev_seq
                basis = request.args.get("basis", "")
                tag_id = basis.partition(".")[0]
                # Only one cached representation can be the delta baseline.
                # A list naming different versions must request a full reset.
                validators = {digest(tag.removesuffix("-gzip"))[:24]
                              for tag in request.if_none_match.as_set(include_weak=True)}
                if (parsed["boot"] == wb.boot_id and parsed["role"] == g.member["role"]
                        and basis == _cursor_basis(mid, parsed, tag_id)
                        and (not request.headers.get("If-None-Match") or validators == {tag_id})):
                    delta_cursor = parsed
                    cursor_valid_for_304 = True
        etag_base = wb.state_etag(g.member, "snapshot", mid)
        etag_non_poll = f'{etag_base[:-1]}{extra_tag}"' if extra_tag and etag_base.endswith('"') else etag_base
        if passive_poll:
            extra_tag += ":poll1"
        etag_before = f'{etag_base[:-1]}{extra_tag}"' if extra_tag and etag_base.endswith('"') else etag_base
        if cursor_valid_for_304:
            inm = request.headers.get("If-None-Match")
            matched = match_if_none_match(inm, etag_before)
            if not matched and passive_poll:
                matched = match_if_none_match(inm, etag_non_poll)
            if matched:
                return "", 304, {"ETag": matched, "Cache-Control": "no-store"}
        caps_tag = f"lo1:sl{int(speaker_local_available)}{int(speaker_local_enabled)}:cl{int(cleanup_available)}" if local_owner else ""
        if display_shared:
            caps_tag = f"{caps_tag}:ds1" if caps_tag else "ds1"
        if delta_mode:
            payload = wb.snapshot_delta(
                g.member, mid, include_document_content=False, flush_archive=not passive_poll,
                cursor=delta_cursor, extra_caps_sig=caps_tag, display_shared=display_shared,
            )
            cursor_out = payload.get("delta_cursor")
        else:
            cursor_out = {}
            payload = wb.snapshot(
                g.member, mid, include_document_content=False, flush_archive=not passive_poll,
                cursor_out=cursor_out, extra_caps_sig=caps_tag, display_shared=display_shared,
            )
        if isinstance(payload.get("meeting"), dict) and "continuity" in payload["meeting"]:
            payload["continuity"] = payload["meeting"]["continuity"]
        if isinstance(payload.get("capabilities"), dict):
            if cleanup_available:
                payload["capabilities"]["speaker_cleanup_available"] = True
            if speaker_local_available:
                payload["capabilities"]["speaker_local_available"] = True
                payload["capabilities"]["speaker_local_enabled"] = speaker_local_enabled
        # A concurrent writer can advance the counters after SQLite pins the
        # reader. In that case neither a validator nor a cursor can be reused.
        verified = (payload.get("feishu_pending_status") != "unknown"
                    and _verified_etag(etag_base, "snapshot", mid))
        if not verified:
            payload.pop("delta_cursor", None)
            return jsonify(payload)
        if cursor_out:
            cursor_out["basis"] = _cursor_basis(mid, cursor_out, digest(etag_before.strip('"'))[:24])
        response = jsonify(payload)
        if cursor_out:
            response.headers["X-Vera-Delta-Cursor"] = wb.encode_delta_cursor(cursor_out)
        response.headers["ETag"] = etag_before
        return response

    @app.get("/internal/live/v2/meetings/<mid>/capture-state")
    def workbench_capture_state(mid):
        with store.read_transaction() as db:
            m = wb._meeting(db, g.member, mid)
        return jsonify(id=m["id"], state=m["state"])

    @app.get("/live/v2/meetings/<mid>/segments")
    def workbench_earlier_segments(mid):
        before = request.args.get('before', type=int)
        after = request.args.get('after', type=int) if 'after' in request.args else 0
        require(before is not None and 0 < before <= 2**63 - 1
                and after is not None and 0 <= after < before, '发言分页位置无效', 400)
        return jsonify(wb.earlier_segments(g.member, mid, before, after=after))

    @app.get("/live/v2/meetings/<mid>/search")
    def workbench_search_meeting(mid):
        segment_offset = request.args.get('segment_offset', default=0, type=int)
        question_offset = request.args.get('question_offset', default=0, type=int)
        require(segment_offset is not None and question_offset is not None,
                '搜索分页位置无效', 400)
        return jsonify(wb.search_meeting(g.member, mid, request.args.get('q', ''),
                                          segment_offset, question_offset))

    @app.post("/live/v2/meetings/<mid>/utterances")
    def workbench_utterance(mid):
        return jsonify(wb.utterance(g.member, mid, body(Utterance), interactive=True))

    @app.post("/internal/live/v2/meetings/<mid>/audio-events")
    def workbench_audio(mid):
        require(caps.get("audio_enabled"), "本机采音接入尚未启用", 409)
        return jsonify(wb.audio(g.member, mid, body(AudioEvent)))

    @app.post("/internal/live/v2/meetings/<mid>/audio-events/batch")
    def workbench_audio_batch(mid):
        require(caps.get("audio_enabled"), "本机采音接入尚未启用", 409)
        payload, status = wb.audio_batch(g.member, mid, request.get_json(silent=True))
        return jsonify(payload), status

    @app.post("/internal/live/v2/meetings/<mid>/audio-import")
    def workbench_import(mid):
        require(caps.get("audio_enabled"), "本机音频接入尚未启用", 409)
        value = body(AudioImport)
        if value.settings_revision is not None or value.provider != "apple_local":
            require_native_speech()
        return jsonify(wb.begin_import(g.member, mid, value))

    @app.post("/internal/live/v2/meetings/<mid>/audio-import/resume")
    def workbench_import_resume(mid):
        require(caps.get("audio_enabled"), "本机音频接入尚未启用", 409)
        require_native_speech()
        return jsonify(wb.resume_import(g.member, mid, body(AudioImportResume)))

    @app.get("/live/v2/audio-source/<fingerprint>")
    def workbench_audio_source(fingerprint):
        return jsonify(wb.audio_source(g.member, fingerprint))

    @app.post("/internal/live/v2/meetings/<mid>/audio-import/retranscribe")
    def workbench_retranscribe(mid):
        require_native_speech()
        require(caps.get("audio_enabled"), "本机音频接入尚未启用", 409)
        return jsonify(wb.begin_retranscription(g.member, mid, body(AudioImport)))

    @app.post("/internal/live/v2/transcript-relisten/claim")
    def workbench_claim_relisten():
        from live.transcript_relisten import claim_relisten
        require_native_speech()
        require(caps.get("audio_enabled"), "本机音频接入尚未启用", 409)
        require(request.get_json(silent=True) == {}, "请求不接收额外参数", 400)
        return jsonify(claim_relisten(wb, g.member))

    @app.post("/internal/live/v2/meetings/<mid>/transcript-relisten/finish")
    def workbench_finish_relisten(mid):
        from live.transcript_relisten import finish_relisten
        require_native_speech()
        require(caps.get("audio_enabled"), "本机音频接入尚未启用", 409)
        value = body(TranscriptRelistenResult)
        return jsonify(finish_relisten(wb, g.member, mid, value.lease, value.text, provider=value.provider))

    @app.post("/internal/live/v2/meetings/<mid>/recordings")
    def workbench_recording(mid):
        require(caps.get("audio_enabled"), "本机音频接入尚未启用", 409)
        value = body(RecordingStart)
        if value.speaker_ready or value.settings_revision is not None or value.provider != "apple_local":
            require_native_speech()
        return jsonify(wb.start_recording(g.member, mid, value))

    @app.put("/live/v2/meetings/<mid>/speech-authorization")
    def workbench_speech_authorize(mid):
        return jsonify(wb.speech_authorize(g.member, mid, body(SpeechAuthorization)))

    @app.get("/live/v2/meetings/<mid>/local-only")
    def workbench_get_local_only(mid):
        return jsonify(wb.local_only_status(g.member, mid))

    @app.post("/live/v2/meetings/<mid>/local-only")
    def workbench_switch_local_only(mid):
        raw = request.get_json(silent=True)
        value = LocalOnlySwitchRequest() if raw is None else body(LocalOnlySwitchRequest)
        return jsonify(wb.switch_to_local_only(
            g.member, mid, capture_epoch=value.capture_epoch, reason=value.reason,
        ))

    @app.post("/live/v2/meetings/<mid>/local-only/receipt")
    def workbench_local_only_receipt(mid):
        require_native_speech()
        return jsonify(wb.record_local_only_receipt(g.member, mid, body(LocalOnlyStopReceipt)))

    @app.post("/live/v2/meetings/<mid>/local-only/verify-timeout")
    def workbench_local_only_verify_timeout(mid):
        raw = request.get_json(silent=True)
        value = LocalOnlyVerifyTimeout() if raw is None else body(LocalOnlyVerifyTimeout)
        return jsonify(wb.mark_local_only_unverified(
            g.member, mid, capture_epoch=value.capture_epoch, reason=value.reason,
        ))

    @app.post("/live/v2/meetings/<mid>/local-only/post-meeting-scope")
    def workbench_local_only_post_meeting_scope(mid):
        value = body(LocalOnlyPostMeetingScope)
        return jsonify(wb.authorize_local_only_post_meeting_scope(
            g.member,
            mid,
            allow_restricted_segments=value.allow_restricted_segments,
            model_recipient=value.model_recipient,
        ))

    @app.post("/live/v2/meetings/<mid>/local-only/resume")
    def workbench_local_only_resume(mid):
        raw = request.get_json(silent=True)
        value = LocalOnlyResumeRequest() if raw is None else body(LocalOnlyResumeRequest)
        speech_target = getattr(wb, "speech", wb)
        fn = getattr(speech_target, "resume_local_only", None)
        require(callable(fn), "当前构建尚未启用仅本机分通道恢复接口", 501)
        params = list(inspect.signature(fn).parameters.values())
        kwargs = {
            "resume_text_model": value.resume_text_model,
            "resume_cloud_audio": value.resume_cloud_audio,
        }
        param_names = {p.name for p in params}
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        for opt_field in (
            "capture_epoch",
            "model_recipient",
            "speech_provider",
            "speech_destination",
            "speech_settings_revision",
            "speech_sources",
        ):
            opt_val = getattr(value, opt_field, None)
            if opt_val is not None and (opt_field in param_names or has_varkw):
                kwargs[opt_field] = opt_val
        if params and params[0].name in {"principal", "actor", "member"}:
            result = fn(g.member, mid, **kwargs)
        else:
            if "actor" in param_names or has_varkw:
                kwargs["actor"] = g.member
            elif "principal" in param_names:
                kwargs["principal"] = g.member
            result = fn(mid, **kwargs)
        return jsonify(result)

    @app.post("/live/v2/meetings/<mid>/speech-session")
    @app.post("/live/v2/meetings/<mid>/speech-session/lease", defaults={'renew': True})
    def workbench_speech_session(mid, renew=False):
        require_native_speech()
        return jsonify(wb.speech_session(g.member, mid, body(SpeechSessionRequest), renew=renew))

    @app.post("/internal/live/v2/meetings/<mid>/capture/release")
    def workbench_capture_release(mid):
        require_native_speech()
        return jsonify(wb.capture_release(g.member, mid, body(CaptureRelease)))

    @app.post("/live/v2/meetings/<mid>/capture/finish")
    def workbench_capture_finish(mid):
        require_native_speech()
        return jsonify(wb.capture_finish(g.member, mid, body(CaptureFinish)))

    @app.post("/internal/live/v2/meetings/<mid>/audio-import/finish")
    def workbench_import_finish(mid):
        return jsonify(wb.finish_import(g.member, mid, body(AudioImportFinish)))

    @app.get("/live/v2/meetings/<mid>/transcript")
    def workbench_transcript(mid):
        etag_before = wb.transcript_etag(g.member, mid)
        if (matched := match_if_none_match(request.headers.get("If-None-Match"), etag_before)):
            return "", 304, {"ETag": matched, "Cache-Control": "no-store"}
        payload = wb.transcript(g.member, mid)
        response = jsonify(payload)
        response.headers["Cache-Control"] = "no-store"
        try:
            etag_after = wb.transcript_etag(g.member, mid)
        except LiveError:
            etag_after = None
        if etag_after == etag_before:
            response.headers["ETag"] = etag_before
        return response

    @app.route("/live/v2/meetings/<mid>/transcript/<sid>", methods=["GET", "PUT"])
    def workbench_transcript_source(mid, sid):
        if request.method == "PUT":
            return jsonify(wb.correct_transcript(g.member, mid, sid, body(TranscriptCorrection)))
        return jsonify(wb.transcript_source(g.member, mid, sid))

    @app.get("/live/v2/meetings/<mid>/references")
    def workbench_list_references(mid):
        return jsonify(references=wb.local_materials.list_for_meeting(g.member, mid))

    @app.post("/live/v2/meetings/<mid>/references")
    def workbench_attach_reference(mid):
        require(g.member["role"] == "owner")
        uploaded = request.files.get("file")
        require(uploaded is not None and uploaded.filename, "请选择要添加的文件", 400)
        return jsonify(wb.local_materials.attach(g.member, mid, uploaded.filename,
                                                 uploaded.stream.read(MAX_FILE_BYTES + 1))), 201

    @app.post("/live/v2/meetings/<mid>/references/search")
    def workbench_search_references(mid):
        payload = request.get_json(silent=True)
        require(isinstance(payload, dict) and set(payload) == {"query"}, "请只提供检索词", 400)
        return jsonify(wb.local_materials.search(g.member, mid, payload["query"]))

    @app.get("/live/v2/meetings/<mid>/references/<doc_id>/chunks/<chunk_id>")
    def workbench_locate_reference(mid, doc_id, chunk_id):
        return jsonify(wb.local_materials.locate(g.member, mid, doc_id, chunk_id))

    @app.delete("/live/v2/meetings/<mid>/references/<doc_id>")
    def workbench_delete_reference(mid, doc_id):
        require(request.get_json(silent=True) == {}, "移除资料不接受额外参数", 400)
        return jsonify(wb.local_materials.delete(g.member, mid, doc_id))

    @app.get("/live/v2/meetings/<mid>/files/<kind>")
    def workbench_meeting_file(mid, kind):
        if kind == "summary":
            payload, etag, not_modified = wb.meeting_file_summary_with_etag(
                g.member, mid, if_none_match=request.headers.get("If-None-Match"),
                local_document=request.remote_addr in LOCAL_CLIENTS,
            )
            if not_modified:
                return "", 304, {"ETag": etag, "Cache-Control": "no-store"}
            response = jsonify(payload)
            response.headers["Cache-Control"] = "no-store"
            if etag:
                response.headers["ETag"] = etag
            return response
        return jsonify(wb.meeting_file(g.member, mid, kind))

    @app.post("/live/v2/meetings/<mid>/files/retry")
    def workbench_retry_archive(mid):
        require(request.get_json(silent=True) == {}, "请求不接收额外参数", 400)
        return jsonify(wb.retry_archive(g.member, mid))

    @app.post("/live/v2/meetings/<mid>/files/retry-transcript")
    def workbench_retry_original_for_reading(mid):
        require(request.get_json(silent=True) == {}, "重试原始转写不接收额外参数", 400)
        return jsonify(wb.retry_original_for_reading(g.member, mid))

    @app.get("/live/v2/meetings/<mid>/transcript-reading")
    def workbench_verify_transcript_reading(mid):
        return jsonify(wb.verify_transcript_reading(g.member, mid))

    @app.post("/live/v2/meetings/<mid>/transcript-reading/retry")
    def workbench_retry_transcript_reading(mid):
        require(request.get_json(silent=True) == {}, "重试阅读版不接收额外参数", 400)
        return jsonify(wb.retry_transcript_reading(g.member, mid))

    @app.post("/live/v2/meetings/<mid>/files/merge-audio")
    def workbench_merge_audio(mid):
        require(request.get_json(silent=True) == {}, "请求不接收额外参数", 400)
        return jsonify(wb.request_merged_audio(g.member, mid))

    @app.post("/live/v2/meetings/<mid>/summary")
    def workbench_summary(mid):
        return jsonify(wb.retry_summary(g.member, mid, regenerate=body(SummaryRetry).regenerate))

    @app.get("/live/v2/meetings/<mid>/summary-revisions")
    def workbench_summary_revisions(mid):
        return jsonify(wb.summary_revisions(g.member, mid))

    @app.route("/live/v2/meetings/<mid>/summary-revisions/<anchor>", methods=["GET", "PUT", "DELETE"])
    def workbench_summary_revision(mid, anchor):
        if request.method == "PUT":
            return jsonify(wb.edit_summary_revision(g.member, mid, anchor, body(SummaryRevisionEdit)))
        if request.method == "DELETE":
            return jsonify(wb.edit_summary_revision(g.member, mid, anchor, body(SummaryRevisionVersion), withdraw=True))
        revision = request.args.get("revision", type=int)
        require(revision is not None and revision > 0, "缺少有效的纪要修订版本", 400)
        return jsonify(wb.get_summary_revision(g.member, mid, anchor, revision))

    @app.post("/live/v2/meetings/<mid>/permissions")
    def workbench_permissions(mid):
        value = body(MeetingPermissionsUpdate)
        updated = wb.permissions(g.member, mid, value, require_recipient=True, audio_digest=value.audio_digest)
        return jsonify(wb._redact_meeting_for_role(updated, g.member["role"]))

    @app.post("/live/v2/meetings/<mid>/questions")
    def workbench_question(mid):
        return jsonify(wb.question(g.member, mid, body(NewQuestion), interactive=True)), 201

    @app.post("/live/v2/meetings/<mid>/questions/<qid>/evidence")
    def workbench_question_evidence(mid, qid):
        return jsonify(wb.question_evidence(g.member, mid, qid, body(EvidenceRead)))

    @app.patch("/live/v2/questions/<qid>")
    def workbench_edit(qid):
        return jsonify(wb.edit(g.member, qid, question_write_body(EditQuestion), interactive=True))

    @app.post("/live/v2/questions/<qid>/actions")
    def workbench_action(qid):
        return jsonify(wb.action(g.member, qid, question_write_body(QuestionAction), interactive=True))

    @app.post("/live/v2/meetings/<mid>/controls")
    def workbench_controls(mid):
        command = body(MeetingControl)
        return jsonify(wb.control(g.member, mid, command.action, capture_epoch=command.capture_epoch))

    @app.post('/live/v2/meetings/<mid>/detection-tasks/<tid>/retry')
    def workbench_retry_detection_task(mid, tid):
        return jsonify(wb.retry_detection_task(g.member, mid, tid))

    @app.post('/live/v2/meetings/<mid>/detection-tasks/<tid>/dismiss')
    def workbench_dismiss_detection_task(mid, tid):
        require(request.get_json(silent=True) == {}, '忽略识别项不接收额外参数', 400)
        return jsonify(wb.dismiss_detection_task(g.member, mid, tid))

    @app.post("/live/v2/meetings/<mid>/demo")
    def workbench_demo(mid):
        require(request.get_json(silent=True) == {}, "演示不接收额外参数", 400)
        return jsonify(wb.demo(g.member, mid))

    @app.get("/live/v2/meetings/<mid>/claim-audit")
    def workbench_get_claim_audit(mid):
        payload, etag, not_modified = wb.get_claim_audit_with_etag(
            g.member, mid, if_none_match=request.headers.get("If-None-Match")
        )
        if not_modified:
            return "", 304, {"ETag": etag, "Cache-Control": "no-store"}
        response = jsonify(payload)
        if etag:
            response.headers["ETag"] = etag
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.route("/live/v2/meetings/<mid>/claim-audit/items/<item_id>/speaker-binding", methods=["GET", "POST"])
    def workbench_claim_audit_speaker_binding(mid, item_id):
        from live.speaker_audit_binding import AuditBindingRequest

        service = getattr(wb, "speaker_audit_binding", None)
        require(service and request.remote_addr in LOCAL_CLIENTS and g.member["role"] == "owner"
                and 0 < len(item_id) <= 200, "本场发言人标注不可用", 404)
        result = (service.bind(g.member, mid, item_id, body(AuditBindingRequest)) if request.method == "POST"
                  else service.details(g.member, mid, item_id))
        return jsonify(result), 200, {"Cache-Control": "no-store"}

    @app.post("/live/v2/meetings/<mid>/claim-audit/run")
    def workbench_run_claim_audit(mid):
        req = body(ClaimAuditRunRequest)
        return jsonify(wb.run_claim_audit(g.member, mid, confirm_replace=req.confirm_replace)), 202

    @app.post("/live/v2/meetings/<mid>/claim-audit/items/<item_id>/action")
    def workbench_claim_audit_item_action(mid, item_id):
        req = body(ClaimAuditItemAction)
        return jsonify(wb.claim_audit_item_action(g.member, mid, item_id, req.action, req.expected_generation,
                                                  expected_speaker_binding_version=req.expected_speaker_binding_version))

    @app.post("/live/v2/meetings/<mid>/claim-audit/items/<item_id>/promote")
    def workbench_claim_audit_item_promote(mid, item_id):
        req = body(ClaimAuditPromoteRequest)
        payload, status = wb.promote_claim_audit_item(g.member, mid, item_id, req)
        return jsonify(payload), status

    @app.post("/live/v2/meetings/<mid>/scene-gate/override")
    def workbench_override_scene_gate(mid):
        body(SceneGateOverride)
        return jsonify(wb.override_scene_gate(g.member, mid))

    @app.get("/live/v2/artifacts/<did>")
    def workbench_artifact(did):
        return jsonify(wb.artifact(g.member, did))

    return wb
