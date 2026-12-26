"""Ordering guarantees for the account status displayed in Feishu settings."""

from concurrent.futures import ThreadPoolExecutor
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from live.feishu_cli import FeishuCLI, FeishuError


def account(name):
    user = {"available": True, "verified": True, "openId": name, "userName": name}
    return {"brand": "feishu", "appId": "fixture", "identities": {"user": user}}


class FeishuStatusRefreshTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HOME=home))
        self.cli = FeishuCLI()
        self.enterContext(patch.object(self.cli, "_version", return_value="1.0.100"))

    def test_late_status_must_not_replace_or_evict_a_more_recent_refresh(self):
        for initial_cached, pinned, failure in [
            (True, False, None),
            (True, True, None),
            (False, False, None),
            (False, False, "timeout"),
            (True, False, "authorization"),
        ]:
            with self.subTest(initial_cached=initial_cached, pinned=pinned, failure=failure):
                self.cli.invalidate_status_cache()
                started = threading.Event()
                finish = threading.Event()

                def run(args):
                    self.assertIn("--verify", args)
                    if not started.is_set():
                        started.set()
                        self.assertTrue(finish.wait(3))
                        if failure:
                            raise FeishuError("合成故障", failure)
                        return account("旧账号")
                    return account("已刷新账号")

                with patch.object(self.cli, "_run", side_effect=run) as calls, ThreadPoolExecutor(1) as pool:
                    earlier = pool.submit(self.cli.status, use_cache=initial_cached)
                    try:
                        self.assertTrue(started.wait(3))
                        if pinned:
                            with self.cli.pin_account():
                                fresh = self.cli.status(use_cache=True)
                        else:
                            fresh = self.cli.status(use_cache=False)
                        self.assertEqual(fresh["account_name"], "已刷新账号")
                    finally:
                        finish.set()
                    earlier.result(timeout=3)
                    self.assertEqual(self.cli.status(use_cache=True)["account_name"], "已刷新账号")
                    self.assertEqual(calls.call_count, 2)

    def test_refresh_failure_discards_old_status_and_allows_recovery(self):
        for bad in (FeishuError("合成超时", "timeout"), {"appId": "fixture", "identities": ["unexpected"]}):
            with self.subTest(failure=type(bad).__name__):
                self.cli.invalidate_status_cache()
                responses = [account("旧账号"), bad, account("恢复账号")]
                with patch.object(self.cli, "_run", side_effect=responses) as calls:
                    self.assertTrue(self.cli.status(use_cache=True)["connected"])
                    failed = self.cli.status(use_cache=False)
                    self.assertFalse(failed["connected"])
                    self.assertTrue(failed["message"])
                    self.assertEqual(self.cli.status(use_cache=True)["account_name"], "恢复账号")
                    self.assertEqual(calls.call_count, 3)
