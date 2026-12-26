"""Actual file events, periodic and startup indexing. No production vault, search or remote client."""

import tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch
from flask import Flask
from live.store import LiveStore
from live.workbench import Workbench
from live.minutes_restore import install
from live.minutes_service import init
from live.obsidian_api import register_obsidian
from live.obsidian_files import VaultFS


class BackgroundIndexTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="vera-vault-signals-", dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = LiveStore(self.root / "state" / "test.sqlite")
        self.store.seed(fixture=True)
        self.addCleanup(self.store.close)
        self.p = self.store.authenticate("fixture-owner-0")
        self.wb = Workbench(self.store, self.root / "output")
        self.app = Flask(__name__)
        self.app.config.update(TESTING=True)
        install(self.app, self.wb, init)
        self.s = register_obsidian(self.app, self.wb, lambda p, m: None)
        self.s.index_monitor.settle = 0.02
        self.s.index_monitor.poll_interval = 0.01
        self.addCleanup(self.s.close)

    def vault(self, name):
        root = self.root / name
        root.mkdir()
        (root / ".obsidian").mkdir()
        d = root / "可读"
        d.mkdir()
        (root / "未授权").mkdir()
        return self.s.select(self.p, str(root))["id"], d

    def update(self, vid, **kw):
        v = next(x for x in self.s.list(self.p)["vaults"] if x["id"] == vid)
        self.s.configure(self.p, vid, {**kw, "expected_epoch": v["epoch"]})

    def indexed(self, vid):
        with self.s.indexes.lock:
            idx = next(
                (i for (v, _), i in self.s.indexes.items.items() if v == vid), None
            )
        if not idx:
            return set()
        with idx.lock:
            return (
                set(x[0] for x in idx.conn.execute("SELECT raw FROM snippets"))
                if idx.conn
                else set()
            )

    def wait_for(self, func):
        end = time.monotonic() + 8
        while time.monotonic() < end:
            if func():
                return
            time.sleep(0.005)
        self.fail("timed out waiting for observable background update")

    def test_authorized_start_and_two_vault_events_without_queries_revoke_close(self):
        import select

        a, adir = self.vault("甲")
        b, bdir = self.vault("乙")
        anote = adir / "甲.md"
        bnote = bdir / "乙.md"
        anote.write_text("甲初始")
        bnote.write_text("乙初始")
        (adir.parent / "未授权" / "隐藏.md").write_text("不允许读取")
        touched = []
        original = VaultFS.read

        def read(fs, rel, *args, **kw):
            touched.append((str(fs.root), rel))
            return original(fs, rel, *args, **kw)

        with patch.object(VaultFS, "read", read):
            self.update(a, match_folders=["可读"])
            self.update(b, read_folders=["可读"])
            self.assertIsNone(self.s.index_monitor.thread)
            self.assertEqual(touched, [])
            self.update(a, read_folders=["可读"], purposes=["ask"])
            monitor = self.s.index_monitor
            monitor.settle = 0.02
            self.wait_for(lambda: "甲初始" in self.indexed(a))
            first = monitor.thread.ident
            self.update(b, purposes=["verify"])
            self.wait_for(lambda: "乙初始" in self.indexed(b))
            self.assertEqual(first, monitor.thread.ident)
            self.wait_for(lambda: monitor.stats["scans"] >= 3)
            if hasattr(select, "kqueue"):
                anote.write_text("新甲最终值")
                bnote.rename(bdir / "新乙.md")
                (bdir / "新乙.md").write_text("新乙最终值")
                self.wait_for(
                    lambda: (
                        "新甲最终值" in self.indexed(a)
                        and "新乙最终值" in self.indexed(b)
                    )
                )
                self.assertGreater(monitor.stats["events"], 0)
                self.assertNotIn("乙初始", self.indexed(b))
            self.update(a, read_folders=[], purposes=[])
            self.assertEqual(self.indexed(a), set())
            count = sum(root == str(adir.parent) for root, _ in touched)
            anote.write_text("撤权之后")
            self.wait_for(lambda: a not in monitor.signals)
            # Require a full cycle and an observable update on the surviving
            # vault. Platforms without kqueue use manifest reconciliation.
            scans_before = monitor.stats["scans"]
            (bdir / "新乙.md").write_text("新乙再次更新")
            with monitor.condition:
                monitor.generation += 1
                monitor.condition.notify_all()
            self.wait_for(lambda: monitor.stats["scans"] > scans_before and "新乙再次更新" in self.indexed(b))
            self.assertEqual(
                sum(root == str(adir.parent) for root, _ in touched), count
            )
            self.assertTrue(all(rel.startswith("可读/") for _, rel in touched))
            self.s.close()
            self.assertIsNone(monitor.thread)
            self.assertFalse(monitor.signals)
            self.assertFalse(self.s.indexes.items)

    def test_cold_resume_and_periodic_manifest_recovers_dropped_notifications(self):
        from live.obsidian_monitor import Signals

        v, d = self.vault("重启")
        note = d / "主文.md"
        note.write_text("旧版")
        self.update(v, read_folders=["可读"], purposes=["organize"])
        self.wait_for(lambda: "旧版" in self.indexed(v))
        self.s.close()
        note.write_text("停机修改")
        newer = Flask("resume")
        newer.config.update(TESTING=True)
        self.s = register_obsidian(newer, self.wb, lambda p, m: None)
        self.s.index_monitor.settle = 0.02
        self.s.index_monitor.poll_interval = 0.01
        self.addCleanup(self.s.close)
        self.wait_for(lambda: "停机修改" in self.indexed(v))
        m = self.s.index_monitor
        with patch.object(Signals, "changed", return_value=False):
            # Shorter synthetic reconciliation interval; no search and no vnode events.
            m.period = 0.05
            with m.condition:
                m.generation += 1
                m.condition.notify_all()
            n = m.stats["scans"]
            self.wait_for(lambda: m.stats["scans"] > n)
            note.unlink()
            (d / "另文.md").write_text("漏事件补回")
            self.wait_for(
                lambda: (
                    "漏事件补回" in self.indexed(v)
                    and "停机修改" not in self.indexed(v)
                )
            )
            self.update(v, purposes=[])
            self.wait_for(lambda: m.thread is None)
            self.assertFalse(self.s.indexes.items)
            self.assertFalse(m.signals)
