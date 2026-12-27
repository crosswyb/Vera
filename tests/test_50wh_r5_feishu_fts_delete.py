"""50WH R5 PR D regressions & 4 harsh conditions:
1. Feishu /live/v2/feishu/status 30s TTL + singleflight coalescing + invalidation + pin_account() bypass.
2. MeetingAskEvidence high-DF bm25() storm fix + _named_meeting cold title prefilter.
3. Workbench.search_meeting() Zero-Schema DF<=250 FTS5 probe + delete_meeting() meta-index residual cleanup.
"""

import concurrent.futures
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from live.feishu_cli import FeishuCLI, FeishuError
from live.feishu_sync import FeishuSync
from live.meeting_archive import SUMMARY_REVISION_RECORD
from live.meeting_ask_evidence import (
    _TITLE_QUOTES,
    _TITLE_TOKEN,
    _MEETING_TITLE,
    _MULTI_SCOPE,
    _NAMED_INQUIRY,
    _NAMED_PREFIX,
    _NAMED_SUFFIX,
    MeetingAskEvidence,
    _named_meeting,
    _title_pattern,
)
from live.source_reader import DemoResearcher
from live.store import SQLITE_CACHE_SIZE_KIB, LiveStore, fts_segment_tokens
from live.workbench import Workbench
from live.workbench_contracts import NewMeeting, NewQuestion, Utterance
from tests.workbench_search_fixture import create_app


def _status_payload(open_id="ou_synth_1", user_name="合成用户", *, verified=True, available=True, app_id="cli_synth"):
    return {
        "brand": "feishu",
        "appId": app_id,
        "identities": {
            "user": {
                "available": available,
                "verified": verified,
                "openId": open_id,
                "userName": user_name,
            }
        },
    }


def _reference_named_meeting(question, title):
    """Exact pre-optimization reference oracle for _named_meeting()."""
    title = title.strip()
    if len(title) < 2:
        return False
    tokens = _TITLE_TOKEN.findall(title)
    if not tokens:
        return False
    pat = r"\s*".join(re.escape(tok) for tok in tokens)
    if tokens[0][0].isascii() and tokens[0][0].isalnum():
        pat = r"(?<![A-Za-z0-9])" + pat
    if tokens[-1][-1].isascii() and tokens[-1][-1].isalnum():
        pat = pat + r"(?![A-Za-z0-9])"
    compiled = re.compile(pat, re.I)
    for match in compiled.finditer(question):
        earlier = question[: match.start()]
        after_title = question[match.end() :].lstrip()
        later = after_title.lstrip("》」』”\"").lstrip()
        closer = _TITLE_QUOTES.get(earlier.rstrip()[-1:])
        if after_title[:1] in _TITLE_QUOTES.values() and closer != after_title[0]:
            continue
        quoted = bool(closer and after_title.startswith(closer))
        if quoted and _MULTI_SCOPE.search(question):
            return True
        if quoted and (later.startswith("的") or (not earlier.rstrip()[:-1].strip() and later in ("", "?", "？"))):
            return True
        if _NAMED_PREFIX.search(earlier) or _NAMED_SUFFIX.match(later):
            return True
        if (quoted or _MEETING_TITLE.search(title)) and _NAMED_INQUIRY.match(later):
            return True
    return False


class FeishuStatusCacheAndSingleflight50WHTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _make_app(self, cli):
        app = create_app(
            self.root / f"state-{id(cli)}.sqlite3",
            {
                "TESTING": True,
                "WORKBENCH_ROOT": self.root / f"meetings-{id(cli)}",
                "WORKBENCH_FEISHU_CLIENT": cli,
                "WORKBENCH_CAPABILITIES": {"model_enabled": True, "search_enabled": True, "debounce_seconds": 0},
            },
        )
        store = app.extensions["live_store"]
        members = store.seed(fixture=True)["members"]
        owner = store.authenticate(members[0]["token"])
        agent = store.authenticate(members[-1]["token"])
        headers = {"Authorization": "Bearer " + members[0]["token"]}
        return app, store, app.extensions["workbench"], owner, agent, headers

    def test_ttl_cache_refresh_bypass_and_expiry(self):
        cli = FeishuCLI()
        cli._status_cache_ttl = 0.2
        app, _, _, _, _, headers = self._make_app(cli)
        client = app.test_client()
        calls = []

        def fake_run(args, **_kwargs):
            if args == ["--version"]:
                return "lark-cli version 1.0.100"
            calls.append(tuple(args))
            return _status_payload(open_id=f"ou_{len(calls)}", user_name=f"合成用户{len(calls)}")

        with patch.object(cli, "_run", side_effect=fake_run):
            r1 = client.get("/live/v2/feishu/status", headers=headers)
            r2 = client.get("/live/v2/feishu/status", headers=headers)
            r3 = client.get("/live/v2/feishu/status", headers=headers)
            self.assertEqual((r1.status_code, r2.status_code, r3.status_code), (200, 200, 200))
            self.assertEqual(len(calls), 1)
            self.assertEqual(r1.json["user_name"], "合成用户1")
            self.assertEqual(r3.json["user_name"], "合成用户1")

            # Mutating a returned dict must never corrupt the cached copy.
            direct = cli.status(use_cache=True)
            direct["account_name"] = "已篡改"
            self.assertEqual(cli.status(use_cache=True)["account_name"], "合成用户1")
            self.assertEqual(len(calls), 1)

            # Explicit manual refresh bypasses cache and refreshes it.
            r_ref1 = client.get("/live/v2/feishu/status?refresh=1", headers=headers)
            self.assertEqual(r_ref1.status_code, 200)
            self.assertEqual(len(calls), 2)
            self.assertEqual(r_ref1.json["user_name"], "合成用户2")

            r_ref_true = client.get("/live/v2/feishu/status?refresh=true", headers=headers)
            self.assertEqual(r_ref_true.status_code, 200)
            self.assertEqual(len(calls), 3)
            self.assertEqual(r_ref_true.json["user_name"], "合成用户3")

            # Cached value now serves the refreshed state until TTL expires.
            r_cached = client.get("/live/v2/feishu/status", headers=headers)
            self.assertEqual(r_cached.json["user_name"], "合成用户3")
            self.assertEqual(len(calls), 3)

            time.sleep(0.25)
            r_expired = client.get("/live/v2/feishu/status", headers=headers)
            self.assertEqual(r_expired.json["user_name"], "合成用户4")
            self.assertEqual(len(calls), 4)

    def test_singleflight_coalesces_concurrent_slow_and_timeout_callers(self):
        # Harsh Condition #2: slow/hanging lark-cli subprocess & 4 concurrent callers.
        cli = FeishuCLI()
        app, _, _, _, _, headers = self._make_app(cli)
        calls = [0]
        entered = threading.Event()
        release = threading.Event()
        lock = threading.Lock()

        def slow_run(args, **_kwargs):
            if args == ["--version"]:
                return "lark-cli version 1.0.100"
            with lock:
                calls[0] += 1
            entered.set()
            release.wait(2.0)
            return _status_payload(user_name="并发复用用户")

        with patch.object(cli, "_run", side_effect=slow_run):
            barrier = threading.Barrier(4)

            def req():
                c = app.test_client()
                barrier.wait()
                resp = c.get("/live/v2/feishu/status", headers=headers)
                return resp.status_code, resp.json

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                futs = [pool.submit(req) for _ in range(4)]
                self.assertTrue(entered.wait(2.0))
                time.sleep(0.05)
                release.set()
                results = [f.result(timeout=5.0) for f in futs]

            self.assertEqual(calls[0], 1)
            for code, body in results:
                self.assertEqual(code, 200)
                self.assertTrue(body["authorized"])
                self.assertEqual(body["user_name"], "并发复用用户")

        # Mid-flight timeout error: 4 concurrent callers share 1 failure AND error is NOT cached!
        cli_err = FeishuCLI()
        app_err, _, _, _, _, headers_err = self._make_app(cli_err)
        err_calls = [0]

        def flaky_run(args, **_kwargs):
            if args == ["--version"]:
                return "lark-cli version 1.0.100"
            with lock:
                err_calls[0] += 1
                n = err_calls[0]
            time.sleep(0.06)
            if n == 1:
                raise FeishuError("等待飞书响应超时，请检查网络和同步状态。", "timeout")
            return _status_payload(user_name="超时恢复用户")

        with patch.object(cli_err, "_run", side_effect=flaky_run):
            barrier = threading.Barrier(4)

            def req_err():
                c = app_err.test_client()
                barrier.wait()
                resp = c.get("/live/v2/feishu/status", headers=headers_err)
                return resp.status_code, resp.json

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: req_err(), range(4)))
            self.assertEqual(err_calls[0], 1)
            for code, body in results:
                self.assertEqual(code, 200)
                self.assertFalse(body["authorized"])
                self.assertIn("超时", body["message"])

            # Next call must NOT get poisoned by the cached timeout and recovers immediately.
            recovered = app_err.test_client().get("/live/v2/feishu/status", headers=headers_err)
            self.assertEqual(err_calls[0], 2)
            self.assertTrue(recovered.json["authorized"])
            self.assertEqual(recovered.json["user_name"], "超时恢复用户")

    def test_invalidation_on_auth_flow_disconnect_auth_error_config_and_cli_change(self):
        # Harsh Condition #4: invalidation across auth_start, _finish_auth, disconnect,
        # auth error inside _run, config file update, CLI binary swap, and mid-flight race.
        cli = FeishuCLI()
        app, _, _, _, _, headers = self._make_app(cli)
        client = app.test_client()

        # 1) auth_start + _finish_auth invalidation
        gate = threading.Event()
        finished = threading.Event()
        status_calls = [0]
        user_seq = ["旧账号"]

        def auth_flow_run(args, **_kwargs):
            if args == ["--version"]:
                return "lark-cli version 1.0.100"
            if args[:2] == ["auth", "status"]:
                status_calls[0] += 1
                return _status_payload(open_id=f"ou_{status_calls[0]}", user_name=user_seq[0])
            if "--no-wait" in args:
                return {
                    "verification_url": "https://accounts.feishu.cn/device",
                    "device_code": "synthetic-code",
                    "expires_in": 60,
                }
            gate.wait(2.0)
            user_seq[0] = "新授权账号"
            return {"ok": True}

        orig_finish = cli._finish_auth

        def wrapped_finish(*args):
            try:
                orig_finish(*args)
            finally:
                finished.set()

        with (
            patch.object(cli, "_run", side_effect=auth_flow_run),
            patch.object(cli, "_finish_auth", side_effect=wrapped_finish),
        ):
            self.assertEqual(client.get("/live/v2/feishu/status", headers=headers).json["user_name"], "旧账号")
            self.assertEqual(status_calls[0], 1)
            # Cached hit
            self.assertEqual(client.get("/live/v2/feishu/status", headers=headers).json["user_name"], "旧账号")
            self.assertEqual(status_calls[0], 1)

            # auth_start invalidates cache
            start = client.post("/live/v2/feishu/auth/start", headers=headers, json={})
            self.assertEqual(start.status_code, 200)
            gate.set()
            self.assertTrue(finished.wait(3.0))

            # Post-login /status must reflect the new account (cache was invalidated).
            after = client.get("/live/v2/feishu/status", headers=headers)
            self.assertEqual(after.json["user_name"], "新授权账号")

            # Disconnect / disable via PUT /settings invalidates cache.
            settings = client.get("/live/v2/feishu/settings", headers=headers).json["settings"]
            user_seq[0] = "关闭后复检"
            put = client.put(
                "/live/v2/feishu/settings",
                headers=headers,
                json={"revision": settings["revision"], "enabled": False},
            )
            self.assertEqual(put.status_code, 200)
            calls_before = status_calls[0]
            after_disable = client.get("/live/v2/feishu/status", headers=headers)
            self.assertGreater(status_calls[0], calls_before)
            self.assertEqual(after_disable.json["user_name"], "关闭后复检")

        # 2) Authorization error inside real _run + config file change + CLI binary change
        fake_home = self.root / "fake-home"
        cfg_dir = fake_home / ".lark-cli"
        cfg_dir.mkdir(parents=True)
        cfg_file = cfg_dir / "config.json"
        cfg_file.write_text('{"mode":"a"}')
        counter_file = self.root / "stub_count.txt"
        mode_file = self.root / "stub_mode.txt"
        mode_file.write_text("ok")

        stub_code = (
            "#!" + sys.executable + "\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "if args == ['--version']:\n"
            "    print('lark-cli version 1.0.100')\n"
            "    sys.exit(0)\n"
            f"cf = Path({str(counter_file)!r})\n"
            "n = int(cf.read_text()) + 1 if cf.exists() else 1\n"
            "cf.write_text(str(n))\n"
            f"mode = Path({str(mode_file)!r}).read_text().strip()\n"
            "if args[:2] == ['drive', 'metas'] and mode == 'auth_err':\n"
            "    print(json.dumps({'ok': False, 'error': {'type': 'authentication', 'subtype': 'token_expired'}}))\n"
            "    sys.exit(1)\n"
            "print(json.dumps({'brand':'feishu','appId':'cli_synth','identities':{'user':{'available':True,'verified':True,'openId':'ou_1','userName':f'用户{n}'}}}))\n"
        )
        bin_a = self.root / "lark-cli-a"
        bin_b = self.root / "lark-cli-b"
        for b in (bin_a, bin_b):
            b.write_text(stub_code)
            b.chmod(0o700)

        cli_real = FeishuCLI()
        active_bin = [bin_a]
        with (
            patch("live.feishu_cli._native_binary", side_effect=lambda: active_bin[0]),
            patch.dict(os.environ, {"HOME": str(fake_home)}),
        ):
            s1 = cli_real.status(use_cache=True)
            s2 = cli_real.status(use_cache=True)
            self.assertEqual(s1["account_name"], "用户1")
            self.assertEqual(s2["account_name"], "用户1")
            self.assertEqual(int(counter_file.read_text()), 1)

            # Authorization error in another CLI method immediately invalidates status cache!
            mode_file.write_text("auth_err")
            with self.assertRaises(FeishuError) as ctx:
                cli_real.validate_folder("Folder987")
            self.assertEqual(ctx.exception.kind, "authorization")
            mode_file.write_text("ok")

            s3 = cli_real.status(use_cache=True)
            self.assertEqual(s3["account_name"], "用户3")  # n=2 was failed drive call, n=3 fresh status!

            # Config file update invalidates cache automatically via fingerprint!
            time.sleep(0.02)
            cfg_file.write_text('{"mode":"b","updated":true}')
            s4 = cli_real.status(use_cache=True)
            self.assertEqual(s4["account_name"], "用户4")

            # CLI binary path swap invalidates cache automatically via fingerprint!
            active_bin[0] = bin_b
            s5 = cli_real.status(use_cache=True)
            self.assertEqual(s5["account_name"], "用户5")

        # 3) Mid-flight invalidation race: stale leader must NOT populate cache after invalidation!
        cli_race = FeishuCLI()
        in_flight = threading.Event()
        proceed = threading.Event()
        race_calls = [0]

        def race_run(args, **_kwargs):
            if args == ["--version"]:
                return "lark-cli version 1.0.100"
            race_calls[0] += 1
            if race_calls[0] == 1:
                in_flight.set()
                proceed.wait(2.0)
                return _status_payload(user_name="过期飞行结果")
            return _status_payload(user_name="新飞行结果")

        with patch.object(cli_race, "_run", side_effect=race_run):
            t_res = {}

            def leader():
                t_res["first"] = cli_race.status(use_cache=True)

            t = threading.Thread(target=leader)
            t.start()
            self.assertTrue(in_flight.wait(2.0))
            cli_race.invalidate_status_cache()
            proceed.set()
            t.join(timeout=3.0)
            self.assertEqual(t_res["first"]["account_name"], "过期飞行结果")
            # Next call must NOT see the stale in-flight result in cache.
            fresh = cli_race.status(use_cache=True)
            self.assertEqual(fresh["account_name"], "新飞行结果")
            self.assertEqual(race_calls[0], 2)

    def test_security_redline_pin_account_never_uses_cached_auth_status(self):
        """HARD SECURITY REDLINE: FeishuSync.save() and process_one() inside pin_account()
        MUST bypass the 30s status cache and observe revoked/changed accounts immediately.
        """
        cli = FeishuCLI()
        app, _, wb, owner, agent, headers = self._make_app(cli)
        client = app.test_client()

        current = {"open_id": "ou_owner_a", "user_name": "原授权用户", "verified": True}
        status_calls = [0]

        def fake_run(args, **_kwargs):
            if args == ["--version"]:
                return "lark-cli version 1.0.100"
            if args[:2] == ["auth", "status"]:
                status_calls[0] += 1
                return _status_payload(
                    open_id=current["open_id"],
                    user_name=current["user_name"],
                    verified=current["verified"],
                )
            if args[:2] == ["drive", "metas"]:
                return {"data": {"metas": [{"doc_type": "folder", "doc_token": "Folder987", "title": "合成资料"}]}}
            if args[:2] == ["docs", "+create"]:
                return {
                    "data": {
                        "document": {
                            "document_id": "SynthDoc1",
                            "url": "https://demo.feishu.cn/docx/SynthDoc1",
                        }
                    }
                }
            raise AssertionError(f"Unexpected CLI args: {args}")

        with patch.object(cli, "_run", side_effect=fake_run):
            # Warm 30s cache via read-only /status
            r = client.get("/live/v2/feishu/status", headers=headers)
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.json["authorized"])
            self.assertEqual(status_calls[0], 1)

            # Even with warm cache, direct pin_account() forces uncached check (even if use_cache=True passed!)
            current["open_id"] = "ou_owner_b"
            with cli.pin_account():
                pinned_default = cli.status(verify=True)
                pinned_forced = cli.status(verify=True, use_cache=True)
            self.assertEqual(status_calls[0], 3)
            self.assertNotEqual(pinned_default["account_key"], "")
            self.assertEqual(pinned_default["account_key"], pinned_forced["account_key"])

            # Restore ou_owner_a and configure FeishuSync.save()
            current["open_id"] = "ou_owner_a"
            ss = client.get("/live/v2/feishu/settings", headers=headers).json["settings"]
            save_ok = client.put(
                "/live/v2/feishu/settings",
                headers=headers,
                json={"revision": ss["revision"], "enabled": True, "folder": "Folder987", "chat_id": ""},
            )
            self.assertEqual(save_ok.status_code, 200, save_ok.json)

            # Warm 30s cache with ou_owner_a still connected=True
            client.get("/live/v2/feishu/status", headers=headers)
            cached_calls = status_calls[0]
            self.assertEqual(client.get("/live/v2/feishu/status", headers=headers).json["authorized"], True)
            self.assertEqual(status_calls[0], cached_calls)  # proves cache IS hot!

            # Enqueue a delivery job, then switch the real CLI user behind the cache's back!
            meeting = wb.create(owner, NewMeeting(title="安全红线校验", data_scope="synthetic"))
            wb.question(owner, meeting["id"], NewQuestion(title="合成查证", public_query="synthetic"))
            work = wb.claim(agent)
            result = DemoResearcher().run(dict(work["meeting"], mode="demo"), work["question"], lambda _: None)
            wb.finish(agent, work, result)

            current["open_id"] = "ou_different_attacker"
            # process_one() runs inside pin_account() -> MUST bypass cache and FAIL delivery!
            self.assertTrue(wb.feishu_sync.process_one())
            self.assertGreater(status_calls[0], cached_calls)
            jobs = client.get("/live/v2/feishu/settings", headers=headers).json["jobs"]
            self.assertEqual(jobs[0]["state"], "failed")
            self.assertIn("账号", jobs[0]["error"])

            # Also verify save() inside pin_account() bypasses warm cache when auth is revoked!
            current["open_id"] = "ou_owner_a"
            current["verified"] = True
            client.get("/live/v2/feishu/status?refresh=1", headers=headers)
            current["verified"] = False  # revoked while cache says connected=True!
            ss2 = client.get("/live/v2/feishu/settings", headers=headers).json["settings"]
            save_blocked = client.put(
                "/live/v2/feishu/settings",
                headers=headers,
                json={"revision": ss2["revision"], "enabled": True, "folder": "Folder987", "chat_id": ""},
            )
            self.assertEqual(save_blocked.status_code, 409)


class AskEvidenceHighDFAndTitlePrefilter50WHTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_named_meeting_cold_prefilter_zero_false_negatives_and_lazy_compile(self):
        cases = [
            # (question, title)
            ("查一下 1126星澜大模型 的结论", "1126 星澜大模型"),
            ("查一下《1126 星澜大模型》说了什么", "1126 星澜大模型"),
            ("check q3 gpu review meeting", "Q3  GPU   Review"),
            ("check email meeting", "AI"),
            ("check AI meeting", "AI"),
            ("上次项目方案怎么定的？", "常规例会 0042"),
            ("回顾《v0.2.3 灰度》会议", "v0.2.3 灰度"),
            ("对比《常规例会》和《研发周会》的变化", "常规例会"),
            ("请查一下 ", "   "),
            ("请查一下 A", "A"),
            # Non-ASCII Unicode fallback cases (Greek, Turkish, Kelvin, long-s, accents, fullwidth)
            ("check σigma meeting", "ςigma"),
            ("check ςigma meeting", "ΣIGMA"),
            ("check istanbul meeting", "İstanbul"),
            ("check café review meeting", "CAFÉ REVIEW"),
            ("check kelvin meeting", "Kelvin"),
            ("check ſystem meeting", "system"),
            ("check system meeting", "ſystem"),
            ("查一下 ＡＢＣ例会 的结论", "ａｂｃ例会"),
        ]
        for q, title in cases:
            self.assertEqual(
                _named_meeting(q, title),
                _reference_named_meeting(q, title),
                f"Parity mismatch for q={q!r}, title={title!r}",
            )

        # Verify 500 cold titles skip regex compilation on non-matches AND hit lru_cache on repeat!
        _title_pattern.cache_clear()
        titles = [f"季度评审例会 {i:04d}" for i in range(500)]
        q = "上次项目进展怎么定的？"
        self.assertFalse(any(_named_meeting(q, t) for t in titles))
        # Spot-check that rejected cold titles never triggered re.compile!
        for sample in (titles[0], titles[250], titles[499]):
            matcher = _title_pattern(sample)
            self.assertIsNotNone(matcher)
            self.assertIsNone(matcher._compiled)
        # Repeat pass hits lru_cache cleanly
        hits_before = _title_pattern.cache_info().hits
        self.assertFalse(any(_named_meeting(q, t) for t in titles))
        self.assertGreaterEqual(_title_pattern.cache_info().hits - hits_before, 500)

    def test_high_df_bm25_bypass_slashes_sql_and_preserves_selective_ranking(self):
        store = LiveStore(self.root / "ask_df.sqlite3")
        wb = Workbench(store, self.root / "meetings")
        seed = store.seed(fixture=True)
        owner = store.authenticate(seed["members"][0]["token"])
        pid = owner["project_id"]
        ev = MeetingAskEvidence(wb)
        base_ts = datetime(2026, 6, 1, 10, 0).timestamp()

        mids = []
        with store.transaction() as db:
            # 30 meetings x 100 segs = 3,000 segs (>2000 high-DF threshold)
            s_rows = []
            fts_rows = []
            for i in range(30):
                mid = f"wb-df-{i:03d}"
                mids.append(mid)
                store._put(
                    db,
                    "wb_meeting",
                    mid,
                    {
                        "id": mid,
                        "project_id": pid,
                        "title": f"常规周会{i:03d}",
                        "state": "ended",
                        "mode": "work",
                        "data_scope": "synthetic",
                        "created_at": base_ts + i * 3600,
                        "updated_at": base_ts + i * 3600,
                        "coordinator_state": "idle",
                        "recordings": [],
                        "permissions": {},
                    },
                )
                for s in range(100):
                    sid = f"s-{s:03d}"
                    key = f"{mid}:{sid}"
                    if i == 5 and s == 10:
                        text = "星澜后训练 星澜后训练 星澜后训练 双阶段评测标准确认。"
                    elif i == 25 and s == 10:
                        text = "常规讨论提到一次星澜后训练指标。"
                    else:
                        text = f"第{i}场第{s}段常规讨论，涉及通用方案评审安排。"
                    raw = json.dumps(
                        {
                            "id": sid,
                            "segment_id": sid,
                            "meeting_id": mid,
                            "revision": 1,
                            "event_seq": s + 1,
                            "type": "transcript.final",
                            "text": text,
                            "audio_start_ms": s * 1000,
                            "audio_end_ms": s * 1000 + 800,
                            "source": "file",
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    s_rows.append(("wb_segment", key, raw))
                    fts_rows.append((key, mid, fts_segment_tokens(text)))
            db.executemany("INSERT INTO records VALUES(?,?,?)", s_rows)
            db.execute("DELETE FROM wb_segment_fts")
            db.execute("DELETE FROM wb_segment_fts_state")
            db.executemany("INSERT INTO wb_segment_fts_state(id, dirty) VALUES(?, 0)", [(k,) for k, _, _ in fts_rows])
            db.executemany(
                "INSERT INTO wb_segment_fts(rowid, seg_key, mid, tokens) "
                "SELECT rowid, ?, ?, ? FROM wb_segment_fts_state WHERE id=?",
                [(k, mid, tok, k) for k, mid, tok in fts_rows],
            )

        with store.read_transaction() as db:
            # 1) Selective/rare term (DF=2 <= 2000): exact bm25() ranking preserved!
            expected_bm25 = db.execute(
                'SELECT seg_key, mid FROM wb_segment_fts WHERE wb_segment_fts MATCH ? '
                'ORDER BY bm25(wb_segment_fts), rowid DESC LIMIT 20',
                ('"星澜"',),
            ).fetchall()
            got_bm25 = ev._run_fts_query(db, '"星澜"', set(mids), 20, filter_mid_in_sql=False)
            self.assertEqual([tuple(r) for r in got_bm25], [tuple(r) for r in expected_bm25])
            self.assertEqual(got_bm25[0][1], "wb-df-005")  # higher term density ranked first by bm25!

            # 2) Zero-hit term short-circuits cleanly
            self.assertEqual(ev._run_fts_query(db, '"绝无此词"', set(mids), 20), [])

            # 3) High-DF term (DF=3000 > 2000): bypasses bm25() docsize storm!
            traces = [0]

            def tr(_sql):
                traces[0] += 1

            db.set_trace_callback(tr)
            try:
                high_rows = ev._run_fts_query(db, '"常规"', set(mids), 100, filter_mid_in_sql=False)
            finally:
                db.set_trace_callback(None)
            self.assertEqual(len(high_rows), 100)
            # Without bypass, bm25() over 3,000 rows issues >6,000 docsize+content SQL traces;
            # with rowid DESC bypass, traces stay bounded ~105!
            self.assertLess(traces[0], 300)

        # 4) End-to-end global_candidates rare-term parity against linear scan
        q_rare = "星澜后训练评测标准怎么定的？"
        fts_res = ev.global_candidates(owner, q_rare)
        with patch.object(ev, "_prefilter_fts_hits", return_value=None):
            lin_res = ev.global_candidates(owner, q_rare)
        self.assertEqual(fts_res, lin_res)

    def test_mixed_df_phase2_preserves_bm25_for_medium_rare_older_meetings_and_stays_fast(self):
        """P1 regression: a mixed query combining 1 ubiquitous term (DF=3,000 in recent
        segments) + 1 medium-rare term (250 < DF <= 2,000 in older segments) MUST run
        BM25 on the DF<=2,000 subset first so older medium-rare meetings are never
        drowned out by `ORDER BY rowid DESC`, while keeping ubiquitous terms off bm25().
        """
        store = LiveStore(self.root / "ask_mixed_df.sqlite3")
        wb = Workbench(store, self.root / "meetings_mixed")
        seed = store.seed(fixture=True)
        owner = store.authenticate(seed["members"][0]["token"])
        pid = owner["project_id"]
        ev = MeetingAskEvidence(wb)
        base_ts = datetime(2026, 6, 1, 10, 0).timestamp()

        mids = []
        with store.transaction() as db:
            s_rows = []
            fts_rows = []
            # 5 older meetings x 100 segs = 500 older segments (250 < DF=500 <= 2000;
            # also > _FTS_PHASE2_LIMIT=400 so even within the medium-rare term alone,
            # the oldest meeting at rowid 1 needs BM25 IDF/TF ranking rather than rowid DESC!)
            for i in range(5):
                mid = f"wb-mix-old-{i:02d}"
                mids.append(mid)
                store._put(
                    db,
                    "wb_meeting",
                    mid,
                    {
                        "id": mid,
                        "project_id": pid,
                        "title": f"历史专题{i:02d}",
                        "state": "ended",
                        "mode": "work",
                        "data_scope": "synthetic",
                        "created_at": base_ts + i * 3600,
                        "updated_at": base_ts + i * 3600,
                        "coordinator_state": "idle",
                        "recordings": [],
                        "permissions": {},
                    },
                )
                for s in range(100):
                    sid = f"s-{s:03d}"
                    key = f"{mid}:{sid}"
                    if i == 0 and s == 0:
                        text = "星澜 星澜 星澜 架构评审最终拍板，后续按此执行。"
                    else:
                        text = f"早期专题第{i}场第{s}段记录，涉及星澜子模块细节。"
                    raw = json.dumps(
                        {
                            "id": sid,
                            "segment_id": sid,
                            "meeting_id": mid,
                            "revision": 1,
                            "event_seq": s + 1,
                            "type": "transcript.final",
                            "text": text,
                            "audio_start_ms": s * 1000,
                            "audio_end_ms": s * 1000 + 800,
                            "source": "file",
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    s_rows.append(("wb_segment", key, raw))
                    fts_rows.append((key, mid, fts_segment_tokens(text)))

            # 30 recent meetings x 100 segs = 3,000 recent segments with ubiquitous '方案' & '汇报' (DF=3,000 > 2,000)
            for i in range(30):
                mid = f"wb-mix-new-{i:02d}"
                mids.append(mid)
                store._put(
                    db,
                    "wb_meeting",
                    mid,
                    {
                        "id": mid,
                        "project_id": pid,
                        "title": f"近期例会{i:02d}",
                        "state": "ended",
                        "mode": "work",
                        "data_scope": "synthetic",
                        "created_at": base_ts + (10 + i) * 3600,
                        "updated_at": base_ts + (10 + i) * 3600,
                        "coordinator_state": "idle",
                        "recordings": [],
                        "permissions": {},
                    },
                )
                for s in range(100):
                    sid = f"s-{s:03d}"
                    key = f"{mid}:{sid}"
                    text = f"第{i}场第{s}段常规方案汇报内容，同步最新排期状态。"
                    raw = json.dumps(
                        {
                            "id": sid,
                            "segment_id": sid,
                            "meeting_id": mid,
                            "revision": 1,
                            "event_seq": s + 1,
                            "type": "transcript.final",
                            "text": text,
                            "audio_start_ms": s * 1000,
                            "audio_end_ms": s * 1000 + 800,
                            "source": "file",
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    s_rows.append(("wb_segment", key, raw))
                    fts_rows.append((key, mid, fts_segment_tokens(text)))

            db.executemany("INSERT INTO records VALUES(?,?,?)", s_rows)
            db.execute("DELETE FROM wb_segment_fts")
            db.execute("DELETE FROM wb_segment_fts_state")
            db.executemany("INSERT INTO wb_segment_fts_state(id, dirty) VALUES(?, 0)", [(k,) for k, _, _ in fts_rows])
            db.executemany(
                "INSERT INTO wb_segment_fts(rowid, seg_key, mid, tokens) "
                "SELECT rowid, ?, ?, ? FROM wb_segment_fts_state WHERE id=?",
                [(k, mid, tok, k) for k, mid, tok in fts_rows],
            )

        # 1) Mixed query: ubiquitous '方案' (DF=3,000 in 30 recent meetings) + medium-rare
        # '星澜' (DF=500 in 5 older meetings). Neither is in selective (<=250) and they
        # never co-occur, so Phase 2 MUST split them and run BM25 on '星澜' first!
        q_mixed = "方案 星澜"
        sql_traces = []
        with store._pool_lock:
            for conn in (*store._read_pool, *store._write_pool):
                conn.set_trace_callback(lambda s, b=sql_traces: b.append(s))
        try:
            got_meetings, _ = ev.global_candidates(owner, q_mixed)
        finally:
            with store._pool_lock:
                for conn in (*store._read_pool, *store._write_pool):
                    conn.set_trace_callback(None)

        got_ids = [m["meeting_id"] for m in got_meetings]
        # Older medium-rare meetings MUST win over 3,000 recent ubiquitous '方案' segments!
        self.assertTrue(got_ids)
        self.assertTrue(all(mid.startswith("wb-mix-old-") for mid in got_ids), got_ids)
        # Verify exact parity with linear scan oracle
        with patch.object(ev, "_prefilter_fts_hits", return_value=None):
            lin_meetings, _ = ev.global_candidates(owner, q_mixed)
        self.assertEqual(got_ids, [m["meeting_id"] for m in lin_meetings])

        # Verify SQLite did NOT run a bm25() docsize storm on the 3,000-row ubiquitous term!
        bm25_queries = [s for s in sql_traces if "bm25(wb_segment_fts)" in s]
        self.assertTrue(bm25_queries, "Expected BM25 query for medium-rare DF<=2000 subset")
        self.assertTrue(
            all("方案" not in s for s in bm25_queries),
            f"Ubiquitous term must not enter bm25(): {bm25_queries}",
        )
        # Total SQL traces stay well below a 3,000-row bm25() storm (>6,000 internal docsize reads)
        self.assertLess(len(sql_traces), 2500)

        # 2) Two non-common terms ('汇报' DF=3000 recent + '星澜' DF=500 older, > _FTS_PHASE2_LIMIT=400):
        # Phase 1B conj returns 0 hits -> Phase 2A runs BM25 on '星澜' alone so rowid=1
        # (wb-mix-old-00:s-000, highest TF) is STILL recalled instead of dropped by rowid DESC!
        with store.read_transaction() as db:
            prefilter_traces = []
            db.set_trace_callback(prefilter_traces.append)
            try:
                bundle = ev._prefilter_fts_hits(db, set(mids), (("星澜", "汇报"), (), (), ()))
            finally:
                db.set_trace_callback(None)
            self.assertIsNotNone(bundle)
            hits_by_mid, _, _ = bundle
            for old_i in range(5):
                self.assertIn(f"wb-mix-old-{old_i:02d}", hits_by_mid)
            self.assertIn("wb-mix-old-00:s-000", hits_by_mid["wb-mix-old-00"])
            self.assertEqual(hits_by_mid["wb-mix-old-00"][0], "wb-mix-old-00:s-000")
            bm25_prefilter = [s for s in prefilter_traces if "bm25(wb_segment_fts)" in s]
            self.assertTrue(bm25_prefilter)
            self.assertTrue(all("汇报" not in s for s in bm25_prefilter), bm25_prefilter)
            self.assertLess(len(prefilter_traces), 2000)

            # 3) Exact 400-segment medium-rare subset (4 older meetings x 100 = 400) + 3,000 recent:
            subset_mids = {m for m in mids if m != "wb-mix-old-04"}
            bundle_400 = ev._prefilter_fts_hits(db, subset_mids, (("星澜", "汇报"), (), (), ()))
            self.assertIsNotNone(bundle_400)
            hits_400, _, _ = bundle_400
            for old_i in range(4):
                self.assertIn(f"wb-mix-old-{old_i:02d}", hits_400)
            self.assertIn("wb-mix-old-00:s-000", hits_400["wb-mix-old-00"])


class WorkbenchSearchAndDelete50WHTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = LiveStore(self.root / "wb.sqlite3")
        self.wb = Workbench(self.store, self.root / "meetings")
        seed = self.store.seed(fixture=True)
        self.owner = self.store.authenticate(seed["members"][0]["token"])
        self.pid = self.owner["project_id"]

    def _oracle_search(self, mid, query):
        with self.store.read_transaction() as db:
            rows = db.execute(
                """SELECT data FROM records WHERE kind='wb_segment'
                   AND id>=? AND id<? AND json_extract(data,'$.type')='transcript.final'
                   AND instr(lower(json_extract(data,'$.text')),lower(?))>0
                   ORDER BY json_extract(data,'$.event_seq') DESC""",
                (mid + ":", mid + ";", query),
            ).fetchall()
        return [json.loads(r[0])["segment_id"] for r in rows]

    def test_search_meeting_option_a_df_probe_in_multi_meeting_db_and_low_cache(self):
        """Harsh Conditions #1 & #3: 6 meetings x 3,200 segs = 19,200 segs (> 3200*4 cliff!)
        under low cache (256KB) — verifies FTS5 stays active for DF<=250 and falls back for DF>250.
        """
        mids = []
        with self.store.transaction() as db:
            s_rows = []
            fts_rows = []
            for m_idx in range(6):
                mid = f"wb-sm-{m_idx:02d}"
                mids.append(mid)
                self.store._put(
                    db,
                    "wb_meeting",
                    mid,
                    {
                        "id": mid,
                        "project_id": self.pid,
                        "title": f"多会搜索{m_idx}",
                        "state": "ended",
                        "created_at": 1700000000 + m_idx * 100,
                        "updated_at": 1700000000 + m_idx * 100,
                        "generation": 1,
                        "recordings": [],
                        "permissions": {},
                        "directory": "",
                    },
                )
                for s in range(3200):
                    sid = f"s-{s:04d}"
                    key = f"{mid}:{sid}"
                    if m_idx == 0 and s == 1500:
                        text = "唯一命中：量子星环协议验收通过。"
                    elif m_idx == 0 and s % 100 == 0:
                        text = f"选择性命中：星桥网关第{s}次压测。"
                    else:
                        text = f"常规讨论内容第{m_idx}场第{s}段。"
                    raw = json.dumps(
                        {
                            "id": sid,
                            "segment_id": sid,
                            "meeting_id": mid,
                            "revision": 1,
                            "event_seq": s + 1,
                            "type": "transcript.final",
                            "text": text,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    s_rows.append(("wb_segment", key, raw))
                    fts_rows.append((key, mid, fts_segment_tokens(text)))
            db.executemany("INSERT INTO records VALUES(?,?,?)", s_rows)
            db.execute("DELETE FROM wb_segment_fts")
            db.execute("DELETE FROM wb_segment_fts_state")
            db.executemany("INSERT INTO wb_segment_fts_state(id, dirty) VALUES(?, 0)", [(k,) for k, _, _ in fts_rows])
            db.executemany(
                "INSERT INTO wb_segment_fts(rowid, seg_key, mid, tokens) "
                "SELECT rowid, ?, ?, ? FROM wb_segment_fts_state WHERE id=?",
                [(k, mid, tok, k) for k, mid, tok in fts_rows],
            )

        target_mid = mids[0]
        # Verify low-cache constrained device (256KB) & trace proves FTS5 is used (not PK scan!) for rare/selective
        with self.store.read_transaction() as db:
            db.execute("PRAGMA cache_size=-256")
        try:
            for q, expect_fts in (("量子星环", True), ("星桥网关", True), ("绝无此词", True), ("常规讨论", False)):
                sqls = []

                def trace(sql, bucket=sqls):
                    if not sql.lstrip().startswith("--"):
                        bucket.append(sql)

                with self.store._pool_lock:
                    for c in (*self.store._read_pool, *self.store._write_pool):
                        c.set_trace_callback(trace)
                try:
                    got = self.wb.search_meeting(self.owner, target_mid, q)
                    page2 = self.wb.search_meeting(self.owner, target_mid, q, segment_offset=20)
                finally:
                    with self.store._pool_lock:
                        for c in (*self.store._read_pool, *self.store._write_pool):
                            c.set_trace_callback(None)

                exp = self._oracle_search(target_mid, q)
                self.assertEqual([s["segment_id"] for s in got["segments"]], exp[:20], q)
                self.assertEqual(got["segment_total"], len(exp), q)
                self.assertEqual([s["segment_id"] for s in page2["segments"]], exp[20:40], q)
                self.assertEqual(page2["segment_total"], len(exp), q)

                ran_pk_scan = any("AND id>=" in s and "FROM records" in s for s in sqls)
                if expect_fts:
                    self.assertFalse(ran_pk_scan, f"Expected FTS5 path for {q!r}, but PK scan ran!")
                else:
                    self.assertTrue(ran_pk_scan, f"Expected PK range scan fallback for high-DF {q!r}!")

            # Dirty row inserted without FTS flush -> UNION ALL recovers exact parity
            with self.store.transaction() as db:
                self.store._put(
                    db,
                    "wb_segment",
                    f"{target_mid}:dirty-new",
                    {
                        "id": "dirty-new",
                        "segment_id": "dirty-new",
                        "meeting_id": target_mid,
                        "revision": 1,
                        "event_seq": 9999,
                        "type": "transcript.final",
                        "text": "刚刚新增的星桥网关变更记录",
                    },
                )
            got_dirty = self.wb.search_meeting(self.owner, target_mid, "星桥网关")
            exp_dirty = self._oracle_search(target_mid, "星桥网关")
            self.assertEqual(got_dirty["segment_total"], len(exp_dirty))
            self.assertEqual(got_dirty["segments"][0]["segment_id"], "dirty-new")

            # Graceful fallback to PK range scan if FTS table raises sqlite3.OperationalError during DF probe
            with self.store.transaction() as db:
                db.execute("DROP TABLE wb_segment_fts")
            got_fallback = self.wb.search_meeting(self.owner, target_mid, "量子星环")
            self.assertEqual(got_fallback["segment_total"], 1)
            self.assertEqual(got_fallback["segments"][0]["segment_id"], "s-1500")
        finally:
            with self.store.read_transaction() as db:
                db.execute(f"PRAGMA cache_size={SQLITE_CACHE_SIZE_KIB}")

    def test_delete_meeting_meta_index_plans_residual_cleanup_and_concurrency(self):
        """Harsh Conditions #3 & #4: SQLite 3.45-compatible EXPLAIN (no COVERING assertion),
        residual unprefixed row cleanup, isolation of other meetings, and concurrent deletions.
        """
        m_del = self.wb.create(self.owner, NewMeeting(title="待删除会议", data_scope="synthetic"))
        m_keep = self.wb.create(self.owner, NewMeeting(title="必须保留会议", data_scope="synthetic"))
        mid = m_del["id"]
        keep_mid = m_keep["id"]

        # Seed normal prefixed + unprefixed legacy rows across ALL cleaned kinds
        with self.store.transaction() as db:
            # Verify EXPLAIN QUERY PLAN uses meta tables (compatible with SQLite 3.45+, never assert COVERING!)
            for kind, meta_tbl in (
                ("wb_segment", "wb_segment_meta"),
                ("wb_question", "wb_question_meta"),
                ("wb_document", "wb_document_meta"),
            ):
                plan = " | ".join(
                    r[3]
                    for r in db.execute(
                        f"EXPLAIN QUERY PLAN DELETE FROM records WHERE kind='{kind}' "
                        f"AND id IN (SELECT id FROM {meta_tbl} WHERE meeting_id=?)",
                        (mid,),
                    ).fetchall()
                )
                self.assertIn(meta_tbl, plan)
                self.assertIn("SEARCH", plan)

            self.store._put(
                db,
                "wb_segment",
                f"{mid}:s1",
                {"id": "s1", "segment_id": "s1", "meeting_id": mid, "type": "transcript.final", "event_seq": 1, "revision": 1, "text": "正常段"},
            )
            self.store._put(
                db,
                "wb_segment",
                "legacy-unprefixed-seg",
                {"id": "legacy-unprefixed-seg", "segment_id": "legacy-unprefixed-seg", "meeting_id": mid, "type": "transcript.final", "event_seq": 2, "revision": 1, "text": "遗留无前缀段"},
            )
            self.store._put(db, "wb_retranscript", f"{mid}:rt1", {"meeting_id": mid, "text": "rt1"})
            self.store._put(db, "wb_retranscript", "legacy-rt", {"meeting_id": mid, "text": "rt2"})
            self.store._put(db, SUMMARY_REVISION_RECORD, f"{mid}:sr1", {"meeting_id": mid})
            self.store._put(db, SUMMARY_REVISION_RECORD, "legacy-sr", {"meeting_id": mid})
            self.store._put(db, "wb_question", "q-del-1", {"id": "q-del-1", "meeting_id": mid, "title": "Q1", "state": "done", "generation": 1})
            self.store._put(db, "wb_document", "d-del-1", {"id": "d-del-1", "meeting_id": mid, "question_id": "q-del-1", "state": "saved"})
            self.store._put(db, "wb_question_source_text", "qst-1", {"meeting_id": mid})
            self.store._put(db, "wb_detection_task", "dt-1", {"meeting_id": mid})
            self.store._put(db, "wb_detection_action", "da-1", {"meeting_id": mid})

            # Seed rows for keep_mid that must survive untouched
            self.store._put(
                db,
                "wb_segment",
                f"{keep_mid}:ks1",
                {"id": "ks1", "segment_id": "ks1", "meeting_id": keep_mid, "type": "transcript.final", "event_seq": 1, "revision": 1, "text": "保留段"},
            )
            self.store._put(db, "wb_question", "q-keep-1", {"id": "q-keep-1", "meeting_id": keep_mid, "title": "保留问题", "state": "done", "generation": 1})
            self.store._put(db, "wb_document", "d-keep-1", {"id": "d-keep-1", "meeting_id": keep_mid, "question_id": "q-keep-1", "state": "saved"})

        res = self.wb.delete_meeting(self.owner, mid, mid)
        self.assertTrue(res["deleted"])

        with self.store.read_transaction() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM records WHERE json_extract(data,'$.meeting_id')=?", (mid,)).fetchone()[0],
                0,
            )
            for meta_tbl in ("wb_segment_meta", "wb_question_meta", "wb_document_meta"):
                self.assertEqual(
                    db.execute(f"SELECT COUNT(*) FROM {meta_tbl} WHERE meeting_id=?", (mid,)).fetchone()[0],
                    0,
                )
            # Survivor intact
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM wb_segment_meta WHERE meeting_id=?", (keep_mid,)).fetchone()[0],
                1,
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM wb_question_meta WHERE meeting_id=?", (keep_mid,)).fetchone()[0],
                1,
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM wb_document_meta WHERE meeting_id=?", (keep_mid,)).fetchone()[0],
                1,
            )

        # Concurrent deletions of distinct meetings + concurrent reader on survivor
        conc_mids = [self.wb.create(self.owner, NewMeeting(title=f"并发删{k}", data_scope="synthetic"))["id"] for k in range(4)]
        for cmid in conc_mids:
            self.wb.utterance(self.owner, cmid, Utterance(segment_id="u1", text="并发删除发言"))
        errors = []

        def del_one(target):
            try:
                out = self.wb.delete_meeting(self.owner, target, target)
                assert out["deleted"] is True
            except Exception as exc:
                errors.append(exc)

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(del_one, conc_mids))
        self.assertEqual(errors, [])
        self.assertEqual(self.wb.search_meeting(self.owner, keep_mid, "保留")["segment_total"], 1)

    def test_delete_meeting_trigger_drift_and_count_divergence_fallback(self):
        """P1 privacy regression: dropping any trg_wb_{seg,q,d}_meta_* trigger OR
        introducing row-count divergence between records and wb_*_meta MUST force
        delete_meeting() onto the json_extract fallback and delete 100% of rows
        (while keeping clean-DB deletes on the fast meta-index path).
        """
        m_keep = self.wb.create(self.owner, NewMeeting(title="漂移对照组保留", data_scope="synthetic"))
        keep_mid = m_keep["id"]
        with self.store.transaction() as db:
            self.store._put(
                db,
                "wb_segment",
                f"{keep_mid}:ks1",
                {"id": "ks1", "segment_id": "ks1", "meeting_id": keep_mid, "type": "transcript.final", "event_seq": 1, "revision": 1, "text": "保留发言"},
            )
            self.store._put(
                db,
                "wb_question",
                "q-keep-drift",
                {"id": "q-keep-drift", "meeting_id": keep_mid, "title": "保留问题", "state": "done", "generation": 1},
            )
            self.store._put(
                db,
                "wb_document",
                "d-keep-drift",
                {"id": "d-keep-drift", "meeting_id": keep_mid, "question_id": "q-keep-drift", "state": "saved"},
            )

        # Case 1: Missing INSERT triggers (e.g. N-1 downgrade) -> rows in records absent from wb_*_meta
        m1 = self.wb.create(self.owner, NewMeeting(title="缺失插入触发器", data_scope="synthetic"))
        mid1 = m1["id"]
        with self.store.transaction() as db:
            db.execute("DROP TRIGGER trg_wb_seg_meta_ins_v5")
            db.execute("DROP TRIGGER trg_wb_q_meta_ins_v2")
            db.execute("DROP TRIGGER trg_wb_d_meta_ins_v2")
            self.store._put(
                db,
                "wb_segment",
                "drift-unprefixed-seg-1",
                {"id": "drift-unprefixed-seg-1", "segment_id": "drift-unprefixed-seg-1", "meeting_id": mid1, "type": "transcript.final", "event_seq": 1, "revision": 1, "text": "敏感未同步段"},
            )
            self.store._put(
                db,
                "wb_question",
                "q-drift-1",
                {"id": "q-drift-1", "meeting_id": mid1, "title": "敏感未同步问题", "state": "done", "generation": 1},
            )
            self.store._put(
                db,
                "wb_document",
                "d-drift-1",
                {"id": "d-drift-1", "meeting_id": mid1, "question_id": "q-drift-1", "state": "saved"},
            )
            # Confirm rows are absent from meta tables before delete
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_segment_meta WHERE meeting_id=?", (mid1,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_question_meta WHERE meeting_id=?", (mid1,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_document_meta WHERE meeting_id=?", (mid1,)).fetchone()[0], 0)

        self.assertTrue(self.wb.delete_meeting(self.owner, mid1, mid1)["deleted"])
        with self.store.read_transaction() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM records WHERE json_extract(data,'$.meeting_id')=?", (mid1,)).fetchone()[0],
                0,
            )

        # Restore triggers & meta parity for Case 2
        with self.store.transaction() as db:
            LiveStore._init_derived_schema(db)

        # Case 2: Missing DELETE triggers -> records AND derived meta/FTS must ALL be 100% purged
        m2 = self.wb.create(self.owner, NewMeeting(title="缺失删除触发器", data_scope="synthetic"))
        mid2 = m2["id"]
        with self.store.transaction() as db:
            self.store._put(
                db,
                "wb_segment",
                f"{mid2}:s1",
                {"id": "s1", "segment_id": "s1", "meeting_id": mid2, "type": "transcript.final", "event_seq": 1, "revision": 1, "text": "私密前缀发言"},
            )
            self.store._put(
                db,
                "wb_segment",
                "drift-unprefixed-seg-2",
                {"id": "drift-unprefixed-seg-2", "segment_id": "drift-unprefixed-seg-2", "meeting_id": mid2, "type": "transcript.final", "event_seq": 2, "revision": 1, "text": "私密无前缀发言"},
            )
            self.store._put(
                db,
                "wb_question",
                "q-drift-2",
                {"id": "q-drift-2", "meeting_id": mid2, "title": "私密问题标题", "state": "done", "generation": 1},
            )
            self.store._put(
                db,
                "wb_document",
                "d-drift-2",
                {"id": "d-drift-2", "meeting_id": mid2, "question_id": "q-drift-2", "state": "saved", "path": "/tmp/secret.md"},
            )
            LiveStore.sync_dirty_segment_fts(db)
            db.execute("DROP TRIGGER trg_wb_seg_meta_del_v5")
            db.execute("DROP TRIGGER trg_wb_q_meta_del_v2")
            db.execute("DROP TRIGGER trg_wb_d_meta_del_v2")

        self.assertTrue(self.wb.delete_meeting(self.owner, mid2, mid2)["deleted"])
        with self.store.read_transaction() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM records WHERE json_extract(data,'$.meeting_id')=?", (mid2,)).fetchone()[0],
                0,
            )
            for tbl in ("wb_segment_meta", "wb_question_meta", "wb_document_meta"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {tbl} WHERE meeting_id=?", (mid2,)).fetchone()[0], 0, tbl)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_segment_fts WHERE mid=?", (mid2,)).fetchone()[0], 0)
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM wb_segment_fts_state WHERE id IN (?, ?)",
                    (f"{mid2}:s1", "drift-unprefixed-seg-2"),
                ).fetchone()[0],
                0,
            )

        # Restore triggers & meta parity for Case 3
        with self.store.transaction() as db:
            LiveStore._init_derived_schema(db)

        # Case 3: All triggers exist, BUT meta table row counts diverged (external drift)
        m3 = self.wb.create(self.owner, NewMeeting(title="计数漂移会议", data_scope="synthetic"))
        mid3 = m3["id"]
        with self.store.transaction() as db:
            self.store._put(
                db,
                "wb_segment",
                "drift-unprefixed-seg-3",
                {"id": "drift-unprefixed-seg-3", "segment_id": "drift-unprefixed-seg-3", "meeting_id": mid3, "type": "transcript.final", "event_seq": 1, "revision": 1, "text": "计数漂移发言"},
            )
            self.store._put(
                db,
                "wb_question",
                "q-drift-3",
                {"id": "q-drift-3", "meeting_id": mid3, "title": "计数漂移问题", "state": "done", "generation": 1},
            )
            self.store._put(
                db,
                "wb_document",
                "d-drift-3",
                {"id": "d-drift-3", "meeting_id": mid3, "question_id": "q-drift-3", "state": "saved"},
            )
            # Directly delete from meta tables while triggers remain intact -> count divergence!
            db.execute("DELETE FROM wb_segment_meta WHERE id='drift-unprefixed-seg-3'")
            db.execute("DELETE FROM wb_question_meta WHERE id='q-drift-3'")
            db.execute("DELETE FROM wb_document_meta WHERE id='d-drift-3'")
            self.assertFalse(self.store.meta_index_trusted(db, "wb_segment"))
            self.assertFalse(self.store.meta_index_trusted(db, "wb_question"))
            self.assertFalse(self.store.meta_index_trusted(db, "wb_document"))

        self.assertTrue(self.wb.delete_meeting(self.owner, mid3, mid3)["deleted"])
        with self.store.read_transaction() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM records WHERE json_extract(data,'$.meeting_id')=?", (mid3,)).fetchone()[0],
                0,
            )

        # Case 4: Clean DB (triggers + parity intact) STILL uses fast meta-index delete path!
        with self.store.transaction() as db:
            LiveStore._init_derived_schema(db)
        m4 = self.wb.create(self.owner, NewMeeting(title="健康快速路径", data_scope="synthetic"))
        mid4 = m4["id"]
        self.wb.utterance(self.owner, mid4, Utterance(segment_id="ok1", text="健康发言"))
        sqls = []
        with self.store._pool_lock:
            for c in (*self.store._read_pool, *self.store._write_pool):
                c.set_trace_callback(lambda s, b=sqls: b.append(s))
        try:
            self.assertTrue(self.wb.delete_meeting(self.owner, mid4, mid4)["deleted"])
        finally:
            with self.store._pool_lock:
                for c in (*self.store._read_pool, *self.store._write_pool):
                    c.set_trace_callback(None)
        self.assertTrue(any("FROM wb_segment_meta WHERE meeting_id=" in s for s in sqls))
        self.assertTrue(any("FROM wb_question_meta WHERE meeting_id=" in s for s in sqls))
        self.assertTrue(any("FROM wb_document_meta WHERE meeting_id=" in s for s in sqls))
        self.assertFalse(
            any("DELETE FROM records WHERE kind='wb_segment' AND json_extract" in s for s in sqls)
        )

        # Survivor meeting untouched across all 4 drift & fast-path deletions!
        with self.store.read_transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_segment_meta WHERE meeting_id=?", (keep_mid,)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_question_meta WHERE meeting_id=?", (keep_mid,)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM wb_document_meta WHERE meeting_id=?", (keep_mid,)).fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
