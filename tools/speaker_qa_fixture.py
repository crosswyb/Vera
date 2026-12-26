#!/usr/bin/env python3
"""Development-only backend adapter for the isolated speaker acceptance app."""
from array import array
from datetime import datetime, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import time
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
MARKER = ".vera-speaker-qa-v1"
RUN_DIR = re.compile(r"^vera-speaker-app-qa-[A-Za-z0-9-]{5,64}$")
SHA = re.compile(r"^[0-9a-f]{40}$")


def fail(message):
    print("QA-ONLY: " + message, file=sys.stderr)
    raise SystemExit(os.EX_CONFIG)


def private_path(path, mode, *, directory=False):
    try:
        info = path.lstat()
    except OSError:
        return False
    return (info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == mode
            and (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1))


def arguments(raw):
    if not raw or raw[0] not in {"init", "fixture", "serve"}:
        fail("expected isolated init, fixture or serve")
    command, args = raw[0], raw[1:]
    values, standalone = {}, []
    while args:
        option, *args = args
        if option in {"--state-dir", "--output-root", "--env-file", "--port"}:
            if not args or option in values:
                fail("duplicate or missing option")
            values[option], *args = args
        elif option in {"--desktop", "--audio", "--existing-speaker-cleanup"} and option not in standalone and command == "serve":
            standalone.append(option)
        elif option in {"--match-fixture", "--live-fixture"} and not standalone and command == "fixture":
            standalone.append(option)
        else:
            fail("unsupported QA option")
    required = {"--state-dir", "--output-root", "--env-file"}
    cleanup_only = "--existing-speaker-cleanup" in standalone
    if command == "serve":
        input_mode = "--existing-speaker-cleanup" if cleanup_only else "--audio"
        if set(standalone) != {"--desktop", input_mode} or values.get("--port") != "0":
            fail("the real DesktopHost loopback handshake is required")
        required.add("--port")
    if set(values) != required:
        fail("explicit QA paths are required")
    state, output, env = [Path(values[option]) for option in ("--state-dir", "--output-root", "--env-file")]
    root = state.parent
    if not (root.parent == Path("/private/tmp") and RUN_DIR.fullmatch(root.name)
            and state == root / "state" and output == root / "meetings" and env == state / "workbench.env"
            and all(private_path(path, 0o700, directory=True) for path in (root, state, output))
            and not env.exists() and not env.is_symlink()):
        fail("refusing paths outside the private QA workspace")
    marker = root / MARKER
    if not private_path(marker, 0o600):
        fail("missing private exact-candidate marker")
    revision = marker.read_text().strip()
    if not SHA.fullmatch(revision):
        fail("invalid exact-candidate marker")
    seen = subprocess.run(["/usr/bin/git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True, check=True)
    if seen.stdout.strip() != revision:
        fail("workspace revision does not match the QA app")
    verified = subprocess.run(["/usr/bin/git", "-C", str(ROOT), "diff", "--quiet", "HEAD", "--",
                               "live", "live_api.py", "frontend", "static", "templates", "tools/speaker_qa_fixture.py"])
    if verified.returncode:
        fail("the product source/asset bundle is not clean against the QA candidate")
    for name in ("credentials.json", "workbench.sqlite3", "workbench.sqlite3-shm", "workbench.sqlite3-wal",
                 "model-usage.sqlite3", "search-usage.sqlite3", "providers.json"):
        candidate = state / name
        if os.path.lexists(candidate) and not private_path(candidate, 0o600):
            fail("an unexpected or unowned state file is present")
    if os.path.lexists(state / "providers.json"):
        fail("QA may not start with any installed provider settings")
    if command == "init" and any(state.iterdir()):
        fail("do not copy any pre-existing workspace into QA")
    return command, state, output, root, revision, "--match-fixture" in standalone or "--live-fixture" in standalone, "--live-fixture" in standalone, cleanup_only


def restrict_qa_process(state, *, codec_root=None, allow_fixture_conversion=False):
    """Use locally seeded data only. No cloud, Feishu command, or proxy process."""
    safe_keys = {"HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE"}
    allowed = {key: value for key, value in os.environ.items() if key in safe_keys}
    os.environ.clear()
    os.environ.update(allowed, PATH="/usr/bin:/bin", ZSJH_WB_MEMORY_QUALITY_TRIAL="0",
                      ZSJH_LIVE_MODEL_REQUEST_LIMIT="0", ZSJH_WB_SEARCH_REQUEST_LIMIT="0")
    os.umask(0o077)

    def deny(*args, **kwargs):
        raise PermissionError("QA backend cannot make outgoing connections or execute helpers")

    socket.socket.connect = deny
    socket.socket.connect_ex = deny
    socket.socket.sendto = deny
    lookup = socket.getaddrinfo

    def numeric_loopback(host, port, family=0, kind=0, proto=0, flags=0):
        if host != "127.0.0.1" or type(port) is not int or not 0 <= port <= 65535:
            deny()
        return lookup(host, port, family, kind, proto, flags | socket.AI_NUMERICHOST | socket.AI_NUMERICSERV)

    socket.getaddrinfo = numeric_loopback
    socket.gethostbyname = deny
    socket.gethostbyname_ex = deny
    # The usual serving process only invokes the normal CLI ACL check. For
    # the explicit match lab, allow ordinary archive encoding only in its
    # one registered synthetic meeting. The distinct seed action may create
    # that meeting's test inputs using the fixed Core Audio conversion.
    popen = subprocess.Popen
    acl_command = ["/bin/ls", "-dleq", *map(str, (state, *state.parents))]

    def in_fixture(path):
        path = Path(path)
        return (codec_root is not None and path.is_absolute()
                and path.resolve().is_relative_to(codec_root) and path.resolve() != codec_root)

    def seed_codec(args, options):
        if codec_root is None:
            return False
        if args[:2] == ["/usr/bin/afinfo", "-x"] and len(args) == 3:
            match = re.fullmatch(r"/dev/fd/([0-9]+)", args[2])
            if not match:
                return False
            fd = int(match.group(1))
            if options.get("pass_fds") != (fd,) or not stat.S_ISREG(os.fstat(fd).st_mode):
                return False
            name = os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0])
            return in_fixture(name)
        conversion = ("/usr/bin/afconvert", "-f", "caff", "-d", "LEF32")
        archive = ("/usr/bin/afconvert", "-f", "m4af", "-d", "aac@48000", "-b", "64000", "-s", "0")
        stem, paths = tuple(args[:-2]), args[-2:]
        permitted = stem == archive or (allow_fixture_conversion and stem == conversion)
        return permitted and all(in_fixture(path) for path in paths) and not options.get("pass_fds")

    def local_children_only(args, *rest, **kwargs):
        if not isinstance(args, list) or kwargs.get("shell") or kwargs.get("executable"):
            deny()
        if args == acl_command and kwargs.get("env") == {"LC_ALL": "C"}:
            return popen(args, *rest, **kwargs)
        if kwargs.get("env") is None and kwargs.get("cwd") is None and seed_codec(args, kwargs):
            return popen(args, *rest, **kwargs)
        deny()

    subprocess.Popen = local_children_only


def private_vault_handshake(command, *, include_live=False):
    empty = ("", False, "") if include_live else ("", False)
    if command != "serve" or sys.stdin.isatty():
        return empty
    # Only the exact QA native package can pass the explicit optional second
    # line. A vault-only run never activates matching, and an absent/oversize
    # message cannot silently opt into the broader laboratory route.
    raw = sys.stdin.buffer.read(128)
    if not raw:
        return empty
    pattern = rb"([A-Za-z0-9_-]{43})\n(match-qa-v1\n(?:" + rb"live-match-qa-v1:([A-Za-z0-9_-]{43})\n)?)?"
    parsed = re.fullmatch(pattern, raw)
    if parsed and parsed[3] and (not include_live or parsed[3] == parsed[1]):
        fail("invalid private vault handshake")
    if parsed is None:
        fail("invalid private vault handshake")
    result = parsed[1].decode("ascii"), bool(parsed[2])
    return (*result, (parsed[3] or b"").decode("ascii")) if include_live else result


def match_codec_directory(root, output, revision):
    receipt = root / "fixture-receipt.json"
    if not private_path(receipt, 0o600) or receipt.stat().st_size > 4096:
        fail("missing registered synthetic matching fixture")
    try:
        manifest = json.loads(receipt.read_bytes())
        case = manifest["cases"]["match_query"]
        leaf = manifest["match_query"]["directory"]
        if not (manifest["revision"] == revision and isinstance(case, str)
                and case and isinstance(leaf, str) and Path(leaf).parts == (leaf,)
                and not leaf.startswith(".") and leaf.endswith("-" + case[-8:])
                and private_path(output / leaf, 0o700, directory=True) and (output / leaf).resolve() == output / leaf):
            fail("unverified synthetic matching fixture location")
        return output / leaf
    except (KeyError, TypeError, ValueError, OSError):
        fail("unverified synthetic matching fixture location")


def configure_app(state, output, vault_token="", *, match_qa=False, live_token="", live_mid=None):
    import live_api
    original = live_api.create_app
    speaker_test_token = live_token or secrets.token_urlsafe(32)
    # The verified QA app/state/meeting tree can be restored together. Its
    # authorization checkpoint is deliberately outside that restore root.
    root = state.parent
    suffix = root.name.removeprefix("vera-speaker-app-qa-")
    authority_root = root.with_name("vera-speaker-authority-qa-" + suffix)
    reading_root = root.with_name("vera-speaker-reading-qa-" + suffix)

    def qa_app(database=None, config=None):
        if Path(database) != state / "workbench.sqlite3":
            fail("invalid isolated database request")
        extra = {**(config or {}), "WORKBENCH_ROOT": output, "WORKBENCH_SETTINGS_PATH": None,
                 "TESTING": True, "WORKBENCH_SPEAKER_ATTRIBUTION_TEST": True,
                 "WORKBENCH_SPEAKER_TEST_TOKEN": speaker_test_token, "WORKBENCH_SPEAKER_VAULT_TEST_TOKEN": vault_token,
                 "WORKBENCH_SPEAKER_MATCH_QA_TEST": bool(match_qa and vault_token),
                 "WORKBENCH_SPEAKER_LIVE_MATCH_QA_TEST": bool(match_qa and live_token and live_mid),
                 "WORKBENCH_SPEAKER_LIVE_MEETING": live_mid,
                 "WORKBENCH_SPEAKER_AUTHORITY_ROOT": authority_root, "WORKBENCH_SPEAKER_BACKUP_ROOT": root,
                 "WORKBENCH_SPEAKER_READING_ROOT": reading_root,
                 "WORKBENCH_CAPABILITIES": {"audio_enabled": True, "model_enabled": False, "search_enabled": False,
                                            "live_asr_refinement": False, "memory_live_enrichment": False,
                                            "memory_learning_quality_trial": False, "claim_audit_enabled": False}}
        app = original(database, extra)
        wb = app.extensions["workbench"]
        with wb.store.read_transaction() as db:
            if any(m.get("data_scope") != "synthetic" for m in wb.store._all(db, "wb_meeting")):
                fail("QA workspace contains a non-synthetic meeting")
        feishu = app.extensions["feishu_worker"]
        feishu.start = feishu.close = lambda: None  # this isolated worker is intentionally never started
        return app

    live_api.create_app = qa_app
    return qa_app, speaker_test_token


def seed_fixture(app, credentials, token, speech_token, root, revision, *, add_match=False, add_live=False):
    wb = app.extensions["workbench"]
    with wb.store.read_transaction() as db:
        if wb.store._all(db, "wb_meeting"):
            fail("the fixture command only accepts a fresh QA workspace")
    actors = {entry["role"]: entry["token"] for entry in credentials["members"]}
    client = app.test_client()
    owner = {"Authorization": "Bearer " + actors["owner"]}
    agent = {"Authorization": "Bearer " + actors["agent"]}
    speech = {**agent, "X-ZSJH-Speech-Token": speech_token}
    speaker = {**agent, "X-Vera-Speaker-Token": token}
    timestamp = datetime.now(timezone.utc).isoformat()

    def post(path, body, headers=owner, *, success=200):
        response = client.post(path, json=body, headers=headers)
        if response.status_code != success:
            fail(f"fixture route refused with status {response.status_code}")
        return response.json

    def run(title, *, finish, matching=False):
        new = post("/live/v2/meetings", {"title": title, "data_scope": "synthetic", "permissions": {}}, success=201)
        mid = new["id"]
        base = "/live/v2/meetings/" + mid
        service = base + "/speaker-attribution/"
        post(service + "permissions", {"expected_version": 0, "enabled": True})
        post("/internal" + base + "/recordings",
             {"recording_id": "qa-track", "sources": ["microphone"], "settings_revision": wb.provider_settings.current.revision}, speech)
        scope = {"capture_epoch": "qa-track", "stream_id": "microphone-qa-track", "source": "microphone"}
        grant = post("/internal" + service + "session", {**scope, "authorization_version": 1}, speaker)
        base_event = {**scope, "meeting_id": mid, "occurred_at": timestamp}
        texts = ["验收单能周五交吗？", "原话不是 120 万元，是 12 万元。", "我来交。",
                 "两人同时说话，这段保持待核对。"]
        for index, text in enumerate(texts):
            post("/internal" + base + "/audio-events",
                 {**base_event, "seq": index + 1, "type": "transcript.final", "revision": 1,
                  "segment_id": f"sample{index}", "audio_start_ms": index * 1000,
                  "audio_end_ms": (index + 1) * 1000, "text": text}, agent)
        quality = [{"quality": "speech", "anonymous_group": "g1", "start_ms": 0, "end_ms": 2000},
                   {"quality": "speech", "anonymous_group": "g2", "start_ms": 2000, "end_ms": 3000},
                   {"quality": "overlap", "start_ms": 3000, "end_ms": 4000}]
        post("/internal" + service + "window", {**scope, "authorization_version": 1, "lease": grant["lease"],
            "window_number": 1, "start_ms": 0, "end_ms": 4000, "intervals": quality}, speaker)
        post(base + "/utterances", {"text": "文字补充：这是独立的合成 QA 资料。"})
        with wb.store.read_transaction() as db:
            meeting = wb.store._get(db, "wb_meeting", mid)
            recording = Path(meeting["output_root"]) / meeting["recordings"][0]["path"]
        frames, duration = 64000, 4000
        if finish or matching:
            # Deterministic digital fixture: the A reference and the first B
            # query use the same signal. A different tone is a separate B cut.
            def append_window(name, text, seq, start, stop, group):
                post("/internal" + base + "/audio-events", {**base_event, "seq": seq, "type": "transcript.final",
                     "revision": 1, "segment_id": name, "audio_start_ms": start, "audio_end_ms": stop,
                     "text": text}, agent)
                post("/internal" + service + "window", {**scope, "authorization_version": 1, "lease": grant["lease"],
                     "window_number": seq-3, "start_ms": start, "end_ms": stop, "intervals": [
                         {"quality":"speech","anonymous_group":group,"start_ms":start,"end_ms":stop}]}, speaker)
                return {"segment_id":f"qa-track:microphone-qa-track:{name}","revision":1}
            if matching:
                append_window("match-same", "这四秒与已归档的合成样本使用同一个数字信号。", 5, 4000, 8000, "g3")
                append_window("match-other", "这是不同的合成声音；不应自动接收已有姓名。", 6, 8000, 12000, "g4")
                duration = 12000
            else:
                ref = append_window("aac-window", "这四秒是纯合成发言，用来核对实际归档分轨。", 5, 4000, 8000, "g3")
                review = post(service + "preview", {"action":"label","refs":[ref],"display_name":"合成归档样本"})
                post(service + "apply", {"preview_id":review["preview_id"],"operation_id":"qa-aac-confirmed-001"})
                duration = 8000
            frames = duration * 48

            def signal(i):
                if i < 4 * 48000:
                    return 0
                if i < 8 * 48000:
                    return int(6500 * math.sin(2 * math.pi * 229 * i / 48000) * (0.6 + 0.15 * math.sin(i / 3720)))
                return int((4300 * math.sin(2 * math.pi * 617 * i / 48000)
                            + 1500 * math.cos(2 * math.pi * 1121 * i / 48000)) * (0.6 + 0.25 * math.cos(i / 481)))
            with tempfile.TemporaryDirectory(prefix=".qa-signal-", dir=recording.parent) as scratch:
                original = Path(scratch) / "digital.wav"
                with wave.open(str(original), "wb") as wav:
                    wav.setparams((1, 2, 48000, 0, "NONE", ""))
                    wav.writeframes(array("h", (signal(i) for i in range(frames))).tobytes())
                subprocess.run(["/usr/bin/afconvert", "-f", "caff", "-d", "LEF32", original, recording], check=True)
        else:
            # Used for the non-archived editing case only; no vault eligibility.
            with wave.open(str(recording), "wb") as wav:
                wav.setparams((1, 2, 16000, 0, "NONE", ""))
                wav.writeframes(array("h", [0]) * frames)
        post("/internal" + base + "/audio-events",
             {**base_event, "seq": 8, "type": "audio.recording", "state": "saved",
              "frames_received": frames, "audio_end_ms": duration}, agent)
        post("/internal" + base + "/audio-events",
             {**base_event, "seq": 9, "type": "audio.status", "state": "stopped"}, agent)
        post(base + "/capture/finish", {"capture_epoch": "qa-track", "saved": True}, speech)
        if finish:
            post(base + "/controls", {"action": "end"})
            wb.archive_recording(mid, "qa-track:microphone")
            with wb.store.read_transaction() as db:
                track = wb.store._get(db, "wb_meeting", mid)["recordings"][0]
                if track.get("archive_state") != "saved" or not track.get("verified_track_archive"):
                    fail("the fixture did not get an independently verified archived track")
        return mid

    review_mid = run("合成 QA · 待复核发言人", finish=False)
    archived_mid = run("合成 QA · 已归档发言人", finish=True)
    match_mid = run("合成 QA · 待授权跨会匹配", finish=False, matching=True) if add_match else None
    with wb.store.transaction() as db:
        meeting = wb.store._get(db, "wb_meeting", archived_mid)
        if isinstance(meeting.get("transcript_reading"), dict):
            meeting["transcript_reading"]["not_before"] = 0
            wb.store._put(db, "wb_meeting", archived_mid, meeting)
    wb.publish_due_transcript_readings()
    response = client.get(f"/live/v2/meetings/{archived_mid}/transcript-reading", headers=owner)
    if response.status_code != 200 or response.json["state"] != "ready":
        fail("normal archive did not produce synthetic HTML")
    # Pre-seed two neutral cards for the real, offline A38 screen. They are
    # fixture input, not a claim that a model ran or that a person was linked.
    # QA must link a current PERSON/source and bind the card through the UI.
    from live.claim_audit import CLAIM_AUDIT_RECORD
    from live.local_files import private_write
    audit_ids = ("qa-risk-speaker-source", "qa-risk-ordinary-source")
    with wb.store.transaction() as db:
        meeting = wb.store._get(db, "wb_meeting", archived_mid)
        meeting["claim_audit"] = {"state": "completed", "generation": 1, "doc_generation": 1}
        wb.store._put(db, "wb_meeting", archived_mid, meeting)
        wb.store._put(db, CLAIM_AUDIT_RECORD, archived_mid, {"generation": 1, "items": [
            {"id": audit_ids[0], "tier": "P0", "route": "internal", "disposition": "open",
             "title": "合成 QA：可复核的人物原话（初始未关联）",
             "source_refs": [{"segment_id": "qa-track:microphone-qa-track:aac-window", "revision": 1}]},
            {"id": audit_ids[1], "tier": "P1", "route": "clarify", "disposition": "open",
             "title": "合成 QA：普通风险卡（无需人物归属）",
             "source_refs": [{"segment_id": "qa-track:microphone-qa-track:sample1", "revision": 1}]},
        ]})
    audit_base = f"/live/v2/meetings/{archived_mid}/claim-audit"
    document = client.get(audit_base, headers=owner)
    panel = client.get(f"{audit_base}/items/{audit_ids[0]}/speaker-binding", headers=owner)
    if (document.status_code != 200 or {row.get("id") for row in document.json["items"]} != set(audit_ids)
            or panel.status_code != 200 or panel.json["candidates"]):
        fail("the A38 QA archive must expose both neutral cards before any manual person binding")
    receipt = {"revision": revision, "cases": {"review": review_mid, "archived": archived_mid},
               "claim_audit_cards": list(audit_ids),
               "segments": {"review": 5, "archived": 6},
               "eligible_archive_window": {"start_ms": 4000, "end_ms": 8000, "sample_rate": 48000},
               "input": "dev-only synthetic labels / silent or digitally generated tones; not speaker inference"}
    if add_live:
        live_mid = post("/live/v2/meetings", {"title": "合成 QA · 会中数字输入", "data_scope": "synthetic",
                                              "permissions": {}}, success=201)["id"]
        post(f"/live/v2/meetings/{live_mid}/speaker-attribution/permissions", {"expected_version": 0, "enabled": True})
        receipt["cases"]["match_live"] = live_mid
        receipt["segments"]["match_live"] = 0
    if match_mid:
        with wb.store.read_transaction() as db:
            meeting = wb.store._get(db, "wb_meeting", match_mid)
        receipt["cases"]["match_query"] = match_mid
        receipt["segments"]["match_query"] = 7
        receipt["match_query"] = {"directory": meeting["directory"], "sample_rate": 48000,
            "same":{"segment_id":"qa-track:microphone-qa-track:match-same","revision":1},
            "other":{"segment_id":"qa-track:microphone-qa-track:match-other","revision":1}}
    private_write(root / "fixture-receipt.json", json.dumps(receipt, ensure_ascii=False) + "\n")
    print(json.dumps({"fixture": "ready", "cases": len(receipt["cases"]), "revision": revision}))


def main():
    command, state, output, root, revision, add_match, add_live, cleanup_only = arguments(sys.argv[1:])
    from filelock import FileLock, Timeout
    from live import workbench_cli

    if cleanup_only:
        # Do not install configure_app's TESTING routes or accept a vault
        # handshake in a maintenance launch. Keep the same no-egress adapter.
        restrict_qa_process(state)
        workbench_cli.main()
        return
    vault_token, match_qa, live_token = private_vault_handshake(command, include_live=True)
    live_mid = None
    if live_token:
        manifest = json.loads((root / "fixture-receipt.json").read_text())
        live_mid = manifest["cases"].get("match_live")
        if manifest["revision"] != revision or not live_mid or list(manifest["cases"].values()).count(live_mid) != 1:
            fail("missing dedicated live fixture")
    codec_root = output if command == "fixture" else match_codec_directory(root, output, revision) if match_qa else None
    restrict_qa_process(state, codec_root=codec_root, allow_fixture_conversion=command == "fixture")
    qa_app, speaker_token = configure_app(state, output, vault_token, match_qa=match_qa,
                                              live_token=live_token, live_mid=live_mid)
    if command in {"init", "serve"}:
        workbench_cli.main()  # standard DesktopHost init/serve and private stdout contract
        return
    if not (state / "credentials.json").exists():
        fail("run standard isolated init before fixture")
    database = state / "workbench.sqlite3"
    credentials = json.loads((state / "credentials.json").read_text())
    speech_token = secrets.token_urlsafe(32)
    try:
        with FileLock(str(database) + ".workbench-runtime.lock", timeout=0):
            app = qa_app(database, {"WORKBENCH_SPEECH_TOKEN": speech_token})
            seed_fixture(app, credentials, speaker_token, speech_token, root, revision, add_match=add_match, add_live=add_live)
            app.extensions["workbench"].store.close()
    except Timeout:
        fail("stop the isolated app before seeding its fixture")


if __name__ == "__main__":
    main()
