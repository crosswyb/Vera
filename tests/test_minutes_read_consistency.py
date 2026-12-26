"""Healthy readers while normal local commits advance a WAL snapshot and its independent witness."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest import TestCase
from unittest.mock import patch
from tests import test_minutes_service as fixture
from live.minutes_restore import check_current


class MinutesReadConsistency(TestCase):
    setUp = fixture.MinutesServiceTests.setUp
    build = fixture.MinutesServiceTests.build

    def test_committed_snapshot_stays_consistent_during_a_new_commit(self):
        self.build()
        store = self.wb.store
        with store.read_transaction(fenced=True) as db:
            h0 = db.execute(
                "SELECT rev FROM wb_minutes_head WHERE mid=?", (self.mid,)
            ).fetchone()[0]
            check_current(store, db)
            with ThreadPoolExecutor(1) as pool:
                r = pool.submit(
                    self.app.test_client().put,
                    self.base + "/personal-notes/new",
                    headers=self.h,
                    json={"text": "合成新手记", "expected_revision": 0},
                ).result(timeout=5)
                self.assertEqual(200, r.status_code, r.data)
            self.assertEqual(
                h0,
                db.execute(
                    "SELECT rev FROM wb_minutes_head WHERE mid=?", (self.mid,)
                ).fetchone()[0],
            )
            self.assertEqual(
                0,
                db.execute(
                    "SELECT count(*) FROM wb_minutes_note WHERE mid=?", (self.mid,)
                ).fetchone()[0],
            )
            # A read already pinned before this commit still observes its authorized
            # old snapshot. A *new* read must see the newer authorized statement.
            check_current(store, db)
        self.assertTrue(
            self.app.test_client()
            .get(self.base + "/personal-notes", headers=self.h)
            .json["notes"]
        )

    def test_many_http_readers_at_publish_boundary_never_report_corrupt_state(self):
        self.build()
        f = self.wb.store._minutes_restore_fence
        changed, finish = Event(), Event()
        real = f._write

        def hold(fd, value):
            real(fd, value)
            changed.set()
            finish.wait(2)

        with patch.object(f, "_write", side_effect=hold):
            with ThreadPoolExecutor(7) as pool:
                writer = pool.submit(
                    self.app.test_client().put,
                    self.base + "/personal-notes/new",
                    headers=self.h,
                    json={"text": "合成记录", "expected_revision": 0},
                )
                self.assertTrue(changed.wait(3))
                readers = [
                    pool.submit(
                        self.app.test_client().get,
                        self.base + "/minutes?section=decisions",
                        headers=self.h,
                    )
                    for _ in range(6)
                ]
                import time

                time.sleep(0.06)
                finish.set()
                self.assertEqual(200, writer.result(timeout=5).status_code)
                self.assertEqual(
                    [200] * 6, [r.result(timeout=5).status_code for r in readers]
                )
