"""An old reader may be finalized while a new speaker cache entry is being built."""

import gc
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
import weakref

from live.speaker_local import SpeakerLocalService
from live.store import LiveStore


class SpeakerCohortLifecycleTests(unittest.TestCase):
    def test_reader_finalizer_can_run_inside_a_cache_update(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LiveStore(Path(directory) / "synthetic.sqlite")
            try:
                speakers = SpeakerLocalService(SimpleNamespace(store=store))
                with store.read_transaction() as db:
                    speakers._load_active_cohort(db, "project", "owner", cache_version=store.write_version)
                    reader = weakref.ref(db)
                    retained = [db]
            finally:
                store.close()
            del db
            self.assertEqual(len(speakers._sample_cohort_cache), 1)

            def release_during_update():
                # Dropping the last reference schedules the real weakref
                # callback on this thread, just like GC during a cache fill.
                with speakers._cache_lock:
                    retained.clear()
                    gc.collect()

            worker = threading.Thread(target=release_during_update, daemon=True)
            worker.start()
            worker.join(2)
            self.assertFalse(worker.is_alive(), "cohort cleanup blocked on its own cache lock")
            self.assertIsNone(reader())
            self.assertFalse(speakers._sample_cohort_cache)
            self.assertFalse(speakers._cohort_conn_tokens)
