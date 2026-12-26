"""Local journal retry, no model or network. The actual publisher writes a synthetic vault."""

import errno
from unittest import TestCase
from unittest.mock import patch
from tests import test_obsidian_vault as fixture
from live import obsidian_retry as q
from live.store import LiveError


class VaultRetry(TestCase):
    setUp = fixture.SyntheticVaultServiceTests.setUp
    configure = fixture.SyntheticVaultServiceTests.configure

    def prime(self):
        self.configure(
            enabled=True, auto=True, outputs=["minutes"], ack_local_visibility=True
        )
        with self.store.transaction() as db:
            m = self.store._get(db, "wb_meeting", self.mid)
            m["created_at"] = __import__("time").time() + 10
            self.store._put(db, "wb_meeting", self.mid, m)
            v = self.service.grant(db, self.owner, self.vid)
        return v["epoch"]

    def job(self):
        with self.store.read_transaction(fenced=True) as db:
            import json

            row = db.execute(
                "SELECT data FROM records WHERE kind=?", (q.KIND,)
            ).fetchone()
            return json.loads(row[0]) if row else None

    def test_busy_is_bounded_after_service_restart_and_preserves_original(self):
        ep = self.prime()
        with patch(
            "live.obsidian_vault.exclusive_move",
            side_effect=OSError(errno.EBUSY, "synthetic lock"),
        ):
            self.service.after_minutes(self.owner, self.mid)
            first = self.job()
            self.assertIsNotNone(first)
            t = first["due"]
            self.assertEqual(0, first["attempts"])
            self.assertFalse(q.step(self.service, now=t - 1))
            self.assertTrue(q.step(self.service, now=t))
            self.assertEqual(t + 30, self.job()["due"])
            from live.obsidian_vault import VaultService

            again = VaultService(self.wb, self.service.minutes)
            self.assertTrue(q.step(again, now=t + 30))
            self.assertEqual(t + 150, self.job()["due"])
            self.assertTrue(q.step(again, now=t + 150))
            self.assertEqual("manual", self.job()["state"])
            self.assertFalse(q.step(again, now=t + 1000))
        self.assertEqual([], list(self.vault.rglob("*.md")))
        result = self.service.export(
            self.owner,
            self.mid,
            {"vault_id": self.vid, "mode": "publish", "kinds": ["minutes"]},
        )
        self.assertTrue(result["complete"])
        self.assertIsNone(self.job())
        self.assertEqual(1, len(list(self.vault.rglob("*.md"))))

    def test_transient_minutes_guard_does_not_revoke_the_retry(self):
        epoch = self.prime()
        q.schedule(
            self.service, self.owner, self.mid, self.vid, "minutes", None,
            epoch, OSError(errno.EBUSY, "fixture"), now=10,
        )
        initial = self.job()
        fence = self.store._minutes_restore_fence
        with patch.object(fence, "require_current", side_effect=LiveError("busy", 503)):
            with self.assertRaises(LiveError) as busy:
                q.step(self.service, now=15)
            self.assertEqual(503, busy.exception.status)
        self.assertEqual(initial, self.job())

        # Once an attempt was charged, preserve the original retry budget.
        with patch.object(self.service, "_current", side_effect=LiveError("busy", 503)):
            self.assertTrue(q.step(self.service, now=15))
        self.assertEqual("waiting", self.job()["state"])
        self.assertEqual(45, self.job()["due"])
        self.assertEqual([], list(self.vault.rglob("*.md")))
        self.assertTrue(q.step(self.service, now=45))
        self.assertIsNone(self.job())
        self.assertEqual(1, len(list(self.vault.rglob("*.md"))))

    def test_scope_change_between_enqueue_and_due_writes_nothing(self):
        ep = self.prime()
        q.schedule(
            self.service,
            self.owner,
            self.mid,
            self.vid,
            "minutes",
            None,
            ep,
            OSError(errno.EBUSY, "fixture"),
            now=10,
        )
        self.configure(paused=True)
        self.assertTrue(q.step(self.service, now=30))
        self.assertIsNone(self.job())
        self.assertEqual([], list(self.vault.rglob("*.md")))

    def test_automatic_multi_kind_continues_to_personal_when_minutes_is_busy(self):
        self.configure(
            enabled=True,
            auto=True,
            outputs=["minutes", "personal", "verification"],
            ack_local_visibility=True,
        )
        with self.store.transaction() as db:
            m = self.store._get(db, "wb_meeting", self.mid)
            m["created_at"] = __import__("time").time() + 10
            self.store._put(db, "wb_meeting", self.mid, m)

        from live import obsidian_vault as ov

        real_move = ov.exclusive_move
        calls = {"n": 0}

        def busy_only_first(dir_fd, src_name, dst_name):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError(errno.EBUSY, "synthetic minutes file busy")
            return real_move(dir_fd, src_name, dst_name)

        with patch("live.obsidian_vault.exclusive_move", side_effect=busy_only_first):
            self.service.after_minutes(self.owner, self.mid)

        # Minutes hit EBUSY and got queued; personal shares T1 anchor so defers without poisoning;
        # verification has no anchor contention and exports immediately in the same pass!
        written_files = list(self.vault.rglob("*.md"))
        self.assertEqual(len(written_files), 1)
        job = self.job()
        self.assertIsNotNone(job)
        due = job["due"] + 1
        self.assertTrue(q.step(self.service, now=due))
        self.assertTrue(q.step(self.service, now=due))
        self.assertIsNone(self.job())
        self.assertEqual(len(list(self.vault.rglob("*.md"))), 3)
