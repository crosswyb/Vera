"""Run the product Ask flow against an isolated database for paired evaluation."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, time
from types import SimpleNamespace

from pydantic import Field

from live import business_memory, meeting_ask, meeting_ask_evidence, memory_preferences, source_reader, workbench_runtime
from live.business_memory import LearnedMemory, LearningQuote
from live.meeting_ask import AskRequest, MeetingAsk
from live.model_budget import ModelBudget
from live.provider_settings import loopback_url
from live.store import LiveError, LiveStore, require
from live.workbench import Workbench
from tools.evaluate_memory_learning_quality import (
    AskRun, AskTurnResult, Identifier, Record, fingerprint, preflight_ask, record_hash,
)


class OracleAlias(Record):
    """A human-confirmed alias grounded in one frozen transcript span."""

    source: Identifier
    alias: str = Field(min_length=2, max_length=80)
    canonical: str = Field(min_length=2, max_length=80)
    start: int = Field(ge=0)
    end: int = Field(ge=1)


def ask_replay_versions(workbench, principal, *, oracle_aliases=()):
    """Create the fingerprints to save when freezing an isolated Ask dataset."""
    project = principal["project_id"]
    model = workbench.provider_settings.current.model
    with workbench.store.transaction() as db:
        workbench.store._acl(db, principal, project, {"owner"})
        preferences = workbench.memory_preferences._read(db, project)["rules"]
        memory = workbench.business_memory._project_rows(db, "wb_business_memory_entry", project)
        cfg = workbench.business_memory._config(db, project)
        lower, upper = principal["id"] + ":", principal["id"] + ";"
        grants = [json.loads(row[0]) for row in db.execute(
            "SELECT data FROM records WHERE kind=? AND id>? AND id<? ORDER BY id",
            (meeting_ask.GRANT_KIND, lower, upper))]
        permissions = [(m["id"], m.get("permissions")) for m in workbench.store._all(db, "wb_meeting")
                       if m["project_id"] == project]
        policy = [cfg, MeetingAsk._history_default(db, principal), grants, sorted(permissions)]
    implementation = [Path(module.__file__).read_text(encoding="utf-8") for module in (
        meeting_ask, meeting_ask_evidence, workbench_runtime, business_memory, memory_preferences, source_reader)]
    retrieval = fingerprint([model.public(), preferences, policy, implementation, Path(__file__).read_text(encoding="utf-8"),
                             "fixed scope and meeting entry; show answers; stop at choice or approval"])
    revision = fingerprint(sorted(memory, key=lambda entry: entry["id"]))
    if oracle_aliases:
        revision = fingerprint(["oracle-aliases", revision, [record_hash(alias) for alias in oracle_aliases]])
    return retrieval, revision


def _oracle_copy(workbench, root, allowed_meetings):
    """Make a private local copy without opening the input archive for writing."""
    path = root / "oracle.sqlite3"
    with closing(sqlite3.connect(workbench.store.path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        source.execute("BEGIN")
        meeting_ids = {row[0] for row in source.execute("SELECT id FROM records WHERE kind='wb_meeting'")}
        if allowed_meetings is not None and not meeting_ids <= allowed_meetings:
            raise ValueError("real Oracle replay requires an isolated baseline with only the approved meetings")
        with closing(sqlite3.connect(path)) as copy:
            source.backup(copy)
    store = LiveStore(path)
    archive = str(root / "archive")
    with store.transaction() as db:
        store._put(db, "wb_storage", "default", {"output_root": archive, "default_output_root": archive})
        for meeting in store._all(db, "wb_meeting"):
            store._put(db, "wb_meeting", meeting["id"], {**meeting, "output_root": archive})
    isolated = Workbench(store, archive, workbench.capabilities)
    isolated.provider_settings = workbench.provider_settings
    isolated.runtime = SimpleNamespace(model=workbench_runtime.TextModel(
        ModelBudget(path=root / "model-budget.sqlite3", limit="unlimited"), workbench.meeting_ask._model().config))
    isolated.meeting_ask = MeetingAsk(isolated, isolated.provider_settings)
    return isolated


def _seed_oracle(workbench, principal, dataset, sources, aliases, authorization):
    frozen_hints = {key for question in dataset.questions for key in question.hint_sources}
    if frozen_hints != {alias.source for alias in aliases}:
        raise ValueError("Oracle aliases must cover exactly the frozen Ask hint sources")
    max_candidates = business_memory._MAX_MATCH_CANDIDATES
    identities = {(alias.source, memory_preferences.folded(alias.canonical)) for alias in aliases}
    if len(aliases) > max_candidates or len(identities) != len(aliases):
        raise ValueError("Oracle aliases exceed the product candidate limit or duplicate a frozen definition")

    memory, ask = workbench.business_memory, workbench.meeting_ask
    project, recipient = principal["project_id"], dataset.recipient.identity
    with workbench.store.transaction() as db:
        config = memory._config(db, project)
        if ask._recipient(db)["recipient_id"] != recipient or not memory._active(config, recipient):
            raise ValueError("the Oracle recipient does not match the enabled replay model")
        # Keep corrections and forgotten entries so normal publication still
        # respects them. Only fresh Oracle terms may provide experiment hints.
        for entry in memory._project_rows(db, business_memory._ENTRY, project):
            if entry["kind"] == "term" and entry["origin"] == "learned" and entry["status"] == "active":
                memory._delete(db, business_memory._ENTRY, business_memory._entry_key(project, entry["id"]))
        for alias in aliases:
            if dataset.scope == "real" and time() >= authorization.expires_at:
                raise ValueError("Oracle replay approval has expired")
            frozen = sources[alias.source]
            meeting = workbench._meeting(db, principal, frozen.meeting)
            source_key = business_memory._entry_key(project, frozen.meeting)
            grant = memory._read(db, business_memory._SOURCE, source_key)
            cutoff = min(question.as_of for question in dataset.questions if alias.source in question.hint_sources)
            ended = meeting.get("ended_at")
            if (frozen.kind != "transcript" or ended is None or int(ended) > cutoff
                    or dataset.scope == "synthetic" and meeting["data_scope"] != "synthetic"
                    or not memory._source_allowed(grant, config, meeting)):
                raise ValueError("Oracle evidence is outside the frozen time, data scope or learning permission")
            prefix = frozen.meeting + ":"
            locators = db.execute("SELECT id FROM records WHERE kind='wb_segment' AND id>? AND id<?",
                                  (prefix, frozen.meeting + ";"))
            sid = next((row[0][len(prefix):] for row in locators
                        if fingerprint(row[0][len(prefix):]) == frozen.locator), None)
            segment = memory._segment(db, frozen.meeting, sid) if sid else None
            if (not segment or segment["revision"] != frozen.version
                    or int(segment["received_at"]) > frozen.available_at
                    or fingerprint(segment["text"]) != frozen.digest):
                raise ValueError("Oracle evidence does not match the frozen transcript revision")
            quote = segment["text"][alias.start:alias.end]
            if (not alias.start < alias.end <= len(segment["text"]) or not LearningQuote.is_eligible(quote)
                    or memory_preferences.folded(alias.alias) == memory_preferences.folded(alias.canonical)
                    or not all(memory_preferences.mentions(memory_preferences.folded(quote), name)
                               for name in (alias.alias, alias.canonical))):
                raise ValueError("Oracle alias and canonical name must occur together in the frozen quote")
            learned = LearnedMemory(kind="term", subject=alias.canonical, key=alias.canonical,
                                    aliases=[alias.alias], text=quote, confidence="explicit", change="new",
                                    sources=[LearningQuote(id=1, quote=quote, offset=alias.start)])
            refs, problem = memory._learning_refs(learned, {1: segment}, meeting)
            if problem or not refs:
                raise ValueError("Oracle evidence failed the product memory checks")
            if grant.get("allow_archive_sources") and memory._relevant_manual_versions(
                    db, meeting, learned.model_dump(), {"aliases": learned.aliases}):
                raise ValueError("Oracle transcript evidence has a relevant confirmed revision")
            disposition = memory._remember(db, project, learned, refs, meeting, grant["grant_id"], True, quality={
                "snapshot": memory._snapshot(db, meeting), "details": [],
                "review_pipeline": business_memory.REVIEW_PIPELINE,
                "published_at": max(int(ended), frozen.available_at)})
            if disposition != "written":
                raise ValueError(f"Oracle memory was not published: {disposition}")


class ReplayTurn:
    def __init__(self, wb, question, dataset, sources, arm, authorization, model):
        self.wb, self.question, self.dataset = wb, question, dataset
        self.authorization, self.model = authorization, model
        self.as_of = question.as_of
        self.recipient = dataset.recipient.identity
        self.archive_sources = self._index(sources, question.archive_sources)
        self.hint_sources = self._index(sources, question.hint_sources if arm == "memory" else ())
        self.meeting_ids = {source.meeting for source in self.archive_sources.values()}
        if question.scope:
            self.meeting_ids.add(question.scope)
        self.requests, self.input_bytes = 0, 0
        self.sent, self.used_hints = set(), set()

    @staticmethod
    def _index(sources, ids):
        result = {(source.meeting, source.kind, source.locator, source.version): source
                  for source in (sources[key] for key in ids)}
        if len(result) != len(ids):
            raise ValueError("multiple Ask source IDs for a single frozen revision")
        return result

    @staticmethod
    def _key(mid, kind, identifier, revision):
        return mid, kind, fingerprint(identifier), revision

    def _eligible_meeting(self, meeting):
        return (meeting["state"] == "ended" and meeting.get("ended_at") is not None
                and meeting["ended_at"] < self.as_of + 1
                and (self.dataset.scope != "synthetic" or meeting["data_scope"] == "synthetic"))

    def meeting(self, meeting):
        if meeting["id"] not in self.meeting_ids:
            return False
        if self.dataset.scope == "real":
            source = meeting_ask_evidence._meeting_info(meeting)
            self._check_label(source)
        return self._eligible_meeting(meeting)

    def segment(self, mid, segment):
        key = self._key(mid, "transcript", segment["segment_id"], segment["revision"])
        source = self.archive_sources.get(key)
        return bool(source and int(segment["received_at"]) <= source.available_at
                    and source.digest == fingerprint(segment["text"]))

    def hint_source(self, db, ref):
        self.check()
        mid, revision = ref["meeting_id"], ref["revision"]
        meeting = self.wb.store._get(db, "wb_meeting", mid)
        if not self._eligible_meeting(meeting):
            return None
        if anchor := ref.get("summary_anchor"):
            key = self._key(mid, "confirmed_revision", anchor, revision)
            record = self.wb.summary_revision_source(db, meeting, anchor, revision)
            timestamp = record.get("updated_at") if record else None
        else:
            key = self._key(mid, "transcript", ref["segment_id"], revision)
            record = self.wb.business_memory._segment(db, mid, ref["segment_id"])
            timestamp = record.get("received_at") if record else None
        source = self.hint_sources.get(key)
        if (source and record and record["revision"] == revision and timestamp is not None
                and int(timestamp) <= source.available_at and source.digest == fingerprint(record["text"])):
            return source.id
        return None

    def check(self):
        require(self.wb.provider_settings.current.model == self.model, "回放模型配置已变更", 409)
        if self.dataset.scope == "real":
            require(time() < self.authorization.expires_at, "回放授权已过期", 403)

    def ref_ids(self, refs):
        keys = [self._key(ref["meeting_id"], "transcript", ref["segment_id"], ref["revision"]) for ref in refs]
        return [self.archive_sources[key].id for key in keys]

    def _check_label(self, source):
        require(self.dataset.meeting_labels.get(source["meeting_id"]) == fingerprint(
            [source["title"], source["date"]]), "回放会议名称或日期与批准版本不同", 409)

    def meeting_label(self, source):
        if self.dataset.scope == "real":
            # Real replay packets only freeze a digest of the approved label.
            # Keep the model's context useful while preventing raw meeting
            # names and dates from entering the evaluation request.
            self._check_label(source)
            meeting_digest = fingerprint(["replay-meeting", source["meeting_id"]])[:12]
            label = [f"冻结会议 {meeting_digest}", "冻结日期已脱敏"]
        else:
            label = [source["title"], source["date"]]
        return dict(zip(("meeting_title", "meeting_date"), label))

    @staticmethod
    def hint_ids(hints):
        return {source for bindings in hints.values() for binding in bindings for source in binding[-1]}

    def observe_dispatch(self, input_bytes, refs, hints):
        self.check()
        require(self.requests < self.dataset.max_requests
                and self.input_bytes + input_bytes <= self.dataset.max_input_bytes, "问答回放超出预算", 409)
        self.sent.update(self.ref_ids(refs))
        self.used_hints.update(self.hint_ids(hints))
        self.requests += 1
        self.input_bytes += input_bytes


def replay_ask_pair(workbench, principal, dataset, authorization=None, *, oracle_aliases=()):
    """Evaluate paired sessions in a caller-provided disposable Workbench.

    Use hashed raw locators, full-text digests, and exact revisions in Source.
    Unresolved selection or approval is a result. The common replay policy
    never picks a meeting or approves disclosure on the user's behalf. To run
    with Oracle aliases, freeze the exact manifest with ask_replay_versions
    first. The experiment seeds a temporary copy and leaves its input intact.
    """
    sources = preflight_ask(dataset, authorization)
    aliases = tuple(OracleAlias.model_validate(item) for item in oracle_aliases)
    retrieval, revision = ask_replay_versions(workbench, principal, oracle_aliases=aliases)
    if (retrieval, revision) != (dataset.retrieval_config, dataset.memory_revision):
        raise ValueError("the isolated replay baseline differs from the frozen dataset")
    settings = workbench.provider_settings
    model = settings.current.model
    if workbench.meeting_ask._model().budget.limit is not None:
        raise ValueError("Ask replay requires an isolated unlimited runtime budget with per-turn replay limits")
    if dataset.scope == "synthetic" and not loopback_url(model.base_url):
        raise ValueError("synthetic Ask replay requires a loopback model")
    if not aliases:
        return _run_ask_arms(workbench, principal, dataset, sources, authorization, model, (retrieval, revision))

    allowed_meetings = None
    if dataset.scope == "real":
        allowed_meetings = {sources[key].meeting for question in dataset.questions
                            for key in (*question.archive_sources, *question.hint_sources)}
        allowed_meetings.update(question.scope for question in dataset.questions if question.scope is not None)
    with TemporaryDirectory(prefix="vera-oracle-ask-") as tmp:
        isolated = _oracle_copy(workbench, Path(tmp), allowed_meetings)
        try:
            if ask_replay_versions(isolated, principal, oracle_aliases=aliases) != (retrieval, revision):
                raise ValueError("the Oracle source policy or memory changed while taking the snapshot")
            _seed_oracle(isolated, principal, dataset, sources, aliases, authorization)
            staged = ask_replay_versions(isolated, principal)
            runs = _run_ask_arms(isolated, principal, dataset, sources, authorization, model, staged)
        finally:
            isolated.runtime.model.close()
        if not any(turn.hint_sources for run in runs if run.arm == "memory" for turn in run.turns):
            raise ValueError("no Oracle alias passed product Ask eligibility and entered the replay")
        return runs


def _run_ask_arms(workbench, principal, dataset, sources, authorization, model, versions):
    settings = workbench.provider_settings
    freeze = record_hash(dataset)
    runs = []
    for arm in ("archive", "memory"):
        sessions, turns = {}, []
        try:
            for question in dataset.questions:
                replay = ReplayTurn(workbench, question, dataset, sources, arm, authorization, model)
                if question.session not in sessions:
                    ask = MeetingAsk(workbench, settings)
                    ask.evidence.archive = replay
                    with workbench.store.transaction() as db:
                        recipient = ask._recipient(db)["recipient_id"]
                    if recipient != replay.recipient:
                        raise ValueError("the actual Ask model recipient differs from the frozen recipient")
                    origin = question.scope if question.meeting_entry else None
                    sid = ask.create_session(principal, origin, durable=True,
                                             meeting_entry=question.meeting_entry)["session_id"]
                    sessions[question.session] = (ask, sid)
                ask, sid = sessions[question.session]
                ask.replay = ask.evidence.archive = replay
                turns.append(_replay_question(ask, principal, sid, replay))
        finally:
            for ask, sid in sessions.values():
                ask.clear_session(principal, None, sid, any_scope=True)
        if dataset.scope == "real" and ask_replay_versions(workbench, principal) != versions:
            raise ValueError("the isolated Ask policy or memory changed during the paired run")
        runs.append(AskRun(arm=arm, freeze=freeze, turns=turns))
    return runs


def _replay_question(ask, principal, sid, replay):
    question = replay.question
    start = monotonic()
    request = AskRequest(session_id=sid, question=question.prompt, scope_meeting_id=question.scope)
    result = {"status": "failed"}
    try:
        replay.check()
        reply = ask.ask(principal, None, request, any_scope=True)
        if reply["status"] == "answered":
            display = AskRequest(session_id=sid, turn_id=reply["turn_id"], display=True)
            reply = ask.ask(principal, None, display, any_scope=True)
        result = reply
    except LiveError:
        pass
    turn = next(reversed(ask.sessions[sid].turns.values()), None)
    if turn and turn.replay is replay:
        replay.used_hints.update(replay.hint_ids(turn.replay_hints))
        meetings = sorted(set(turn.source_ids) | {candidate["meeting_id"] for candidate in turn.candidates})
    else:
        meetings = []
    citations = result.get("citations", ()) if result["status"] in {"answered", "local"} else ()
    return AskTurnResult(
        id=question.id, state=result["status"], answer=result.get("answer") or None,
        uncertainty=result.get("uncertainty", []),
        cited_sources=list(dict.fromkeys(replay.ref_ids(citations))),
        prompt_sources=sorted(replay.sent), hint_sources=sorted(replay.used_hints), selected_meetings=meetings,
        requests=replay.requests, input_bytes=replay.input_bytes, elapsed_ms=round((monotonic() - start) * 1000))
