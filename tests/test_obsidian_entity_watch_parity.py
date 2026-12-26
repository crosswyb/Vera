"""Entity matching after directory moves and concurrent index eviction."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from live.obsidian_files import VaultFS
from live.obsidian_query import EntityIndex, EntityIndexPool, VaultQuery, _ENTITY_KQ_MAX_FDS


class EntityWatchParityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / ".obsidian").mkdir()
        self.fs = VaultFS(self.root, VaultFS.identify(self.root))
        self.folder = self.root / "团队" / "资料" / "通讯录"
        self.folder.mkdir(parents=True)
        self.folders = ["团队/资料/通讯录"]
        self.index = EntityIndex()
        self.addCleanup(self.index.close)

    def lookup(self, query):
        self.index.sync(self.fs, self.folders)
        return [r["name"] for r in self.index.lookup("synthetic", 1, query)]

    def test_replacing_an_ancestor_refreshes_the_selected_subtree(self):
        (self.folder / "甲.md").write_text("---\naliases: [旧名]\n---\n")
        self.assertEqual(self.lookup("旧名"), ["甲"])
        self.assertEqual(self.lookup("旧名"), ["甲"])

        (self.root / "团队").rename(self.root / "已归档")
        self.folder.mkdir(parents=True)
        (self.folder / "乙.md").write_text("---\naliases: [新名]\n---\n")
        self.assertEqual(self.lookup("旧名"), [])
        self.assertEqual(self.lookup("新名"), ["乙"])

        self.folder.parent.rename(self.root / "团队" / "以往资料")
        self.folder.mkdir(parents=True)
        self.assertEqual(self.lookup("新名"), [])

    def test_unselected_ancestors_count_toward_watch_budget_without_scanning_siblings(self):
        (self.root / "团队" / "无关.md").write_text("---\naliases: [其他]\n---\n")
        for i in range(_ENTITY_KQ_MAX_FDS - 2):
            (self.folder / f"人物{i}.md").touch()
        seen, _, dirs, _, _ = self.fs.scan_entity_headers(self.folders)
        self.assertEqual(set(dirs), {"团队", "团队/资料", "团队/资料/通讯录"})
        self.assertEqual(len(seen), _ENTITY_KQ_MAX_FDS - 2)
        self.assertEqual(self.lookup("其他"), [])
        self.assertEqual(self.index.sync(self.fs, self.folders), "stat")
        (self.folder / "人物0.md").unlink()
        self.assertEqual(self.lookup("人物0"), [])

    def test_eviction_between_sync_and_lookup_does_not_hide_candidates(self):
        (self.folder / "甲.md").touch()
        indexes = EntityIndexPool()
        self.addCleanup(indexes.close)
        idx = indexes.get("synthetic", self.root, self.fs.identity, 1, self.folders)
        query = VaultQuery(SimpleNamespace(store=None, entity_indexes=indexes))
        grant = dict(root=self.root, identity=self.fs.identity, epoch=1, match_folders=self.folders)
        sync = idx.sync
        started = threading.Event()
        evictions = []

        def evict():
            # Simulate a configuration refresh with no change to the grant.
            # If the lookup still owns the index, allow it to finish first.
            acquired = idx.lock.acquire(blocking=False)
            if not acquired:
                started.set()
            try:
                indexes.drop("synthetic")
            finally:
                if acquired:
                    idx.lock.release()
                    started.set()

        def sync_then_evict(*args):
            result = sync(*args)
            evictions.append(pool.submit(evict))
            self.assertTrue(started.wait(3))
            return result

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(
            query, "_snapshot", return_value=grant
        ), patch.object(idx, "sync", side_effect=sync_then_evict):
            result = query.entities({}, "synthetic", "甲")
        evictions[0].result()
        self.assertEqual([row["name"] for row in result["candidates"]], ["甲"])
        self.assertFalse(indexes.items)
