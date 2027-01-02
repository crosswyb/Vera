"""Synthetic integration checks for the shared transcript window and vault send gate."""

import http.server
from tests.loopback_http import LoopbackThreadingHTTPServer
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from live.feishu_sync import _segment_sort_key, _window_segments_for_ref
from live.store import LiveError
from tests import test_50wh_derisk_net_sql_132_135 as derisk


class FeishuShareIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.env = derisk.DeriskNetSql132135Tests()
        self.addCleanup(self.env.doCleanups)
        self.env.setUp()
        self.addCleanup(self.env.store.close)

    def test_window_ties_nulls_and_disputes_match_full_sort(self):
        mid = "synthetic-window"
        segments = []
        with self.env.store.transaction() as db:
            for i in range(48):
                sid = f"s{i:02d}"
                seg = dict(id=sid, segment_id=sid, meeting_id=mid, type="transcript.final",
                           event_seq=(0, None, 0, 1, 2, 9)[i % 6],
                           transcript_order=(None, None, None, 2, 0, 1, None)[i % 7],
                           transcript_disputed=i % 5 == 0, text=f"合成段落{i}")
                self.env.store._put(db, "wb_segment", f"{mid}:{sid}", seg)
                segments.append(seg)
        with self.env.store.read_transaction() as db:
            for include_disputed in (True, False):
                ordered = sorted((s for s in segments if include_disputed or not s["transcript_disputed"]),
                                 key=lambda s: (*_segment_sort_key(s), s["id"]))
                for i, target in enumerate(ordered):
                    actual = _window_segments_for_ref(db, mid, target, include_disputed=include_disputed)
                    self.assertEqual(actual, ordered[max(0, i - 4):i + 2])

    def test_expired_approval_during_connect_sends_nothing_and_refunds_budget(self):
        mid, vid, _, shares, budget, ticket = self.env._setup_obsidian_share("http://127.0.0.1:1/v1")
        self.addCleanup(shares.close)
        clock = SimpleNamespace(monotonic=lambda: 10.0)
        with patch("live.obsidian_share.time", clock), patch("live.obsidian_share.http.client.HTTPConnection") as conn:
            body = {"ticket": ticket(), "consent": True}
            conn.return_value.connect.side_effect = lambda: setattr(clock, "monotonic", lambda: 311.0)
            with self.assertRaises(LiveError) as caught:
                shares.send(self.env.owner, mid, vid, body)
            self.assertEqual(caught.exception.status, 409)
            conn.return_value.request.assert_not_called()
            self.assertEqual(budget._conn().execute("SELECT count(*) FROM requests").fetchone()[0], 0)

    def test_two_independent_tickets_reuse_a_live_socket(self):
        connections = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                connections.append(self.connection)
                body = json.dumps({"choices": [{"message": {"content": '{"text":"synthetic"}'}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = LoopbackThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        mid, vid, _, shares, _, ticket = self.env._setup_obsidian_share(f"http://127.0.0.1:{server.server_port}/v1")
        self.addCleanup(shares.close)
        for _ in range(2):
            reply = shares.send(self.env.owner, mid, vid, {"ticket": ticket(), "consent": True})
            self.assertEqual(reply["text"], "synthetic")
        self.assertEqual(len(connections), 2)
        self.assertIs(connections[0], connections[1])
