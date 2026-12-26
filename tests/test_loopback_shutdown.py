"""The native host can quit during a save, including on a reused connection."""

import json
import socket
import threading
import unittest
from http.client import HTTPConnection

from flask import Flask, request

from live.workbench_cli import make_loopback_server


class LoopbackShutdownTests(unittest.TestCase):
    def setUp(self):
        self.reading = threading.Event()
        self.processing = threading.Event()
        self.finish = threading.Event()
        self.writing = threading.Event()
        app = Flask(__name__)
        app.config["MAX_CONTENT_LENGTH"] = 64 * 1024

        @app.post("/save")
        def save():
            self.reading.set()
            note = request.get_json()
            self.processing.set()
            self.finish.wait(5)
            return note

        @app.get("/download")
        def download():
            request.environ["werkzeug.socket"].setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)

            def blocks():
                self.writing.set()
                yield b"x" * (1024 * 1024)

            return app.response_class(blocks(), content_type="application/octet-stream")

        self.server = make_loopback_server(0, app)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()
        self.client = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        self.payload = b'{"text":"synthetic note"}\n'
        self.headers = {"Content-Type": "application/json", "Content-Length": str(len(self.payload))}

    def tearDown(self):
        self.finish.set()
        self.client.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        self.assertFalse(self.thread.is_alive())

    def test_shutdown_interrupts_unfinished_upload_without_applying_partial_json(self):
        self.client.request("OPTIONS", "/save")
        response = self.client.getresponse()
        response.read()
        self.assertEqual(response.getheader("Connection"), "keep-alive")
        connection = self.client.sock

        self.client.putrequest("POST", "/save")
        for key, value in self.headers.items():
            self.client.putheader(key, value)
        # The file's last newline hasn't been sent yet. Parsing the prefix
        # alone as JSON would incorrectly accept an interrupted upload.
        self.client.endheaders(self.payload[:-1])
        self.assertIs(self.client.sock, connection)
        self.assertTrue(self.reading.wait(2))
        self.finish.set()
        self.server.shutdown()
        self.thread.join(2)
        self.assertFalse(self.thread.is_alive(), "shutdown waited for the rest of the upload")
        self.assertFalse(self.processing.is_set(), "incomplete save reached the application")

    def test_shutdown_allows_fully_received_save_to_finish_and_reply(self):
        self.client.request("POST", "/save", self.payload, self.headers)
        self.assertTrue(self.processing.wait(2))
        self.server.shutdown()
        self.assertTrue(self.thread.is_alive())
        self.finish.set()
        response = self.client.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(response.read()), json.loads(self.payload))
        self.thread.join(2)
        self.assertFalse(self.thread.is_alive())

    def test_shutdown_does_not_wait_for_a_client_that_stopped_reading(self):
        self.client.connect()
        self.client.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        self.client.request("GET", "/download")
        self.assertTrue(self.writing.wait(2))
        with self.client.getresponse() as response:
            self.assertEqual(response.status, 200)
            self.server.shutdown()
            self.thread.join(1)
            self.assertFalse(self.thread.is_alive(), "shutdown waited for a blocked response")
