"""Loopback HTTP server helpers that skip macOS reverse-DNS stalls and 0.5s shutdown polls."""

from __future__ import annotations

from http.server import HTTPServer, ThreadingHTTPServer
import socketserver


class LoopbackHTTPServer(HTTPServer):
    """HTTPServer bound to loopback without calling socket.getfqdn()."""

    request_queue_size = 128

    def server_bind(self):
        # Avoid macOS reverse-DNS stalls on 1.0.0.127.in-addr.arpa inside HTTPServer.server_bind().
        socketserver.TCPServer.server_bind(self)
        self.server_name = "127.0.0.1"
        self.server_port = self.server_address[1]

    def serve_forever(self, poll_interval: float = 0.01):
        return super().serve_forever(poll_interval=poll_interval)


class LoopbackThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer bound to loopback without calling socket.getfqdn()."""

    request_queue_size = 128

    def server_bind(self):
        # Avoid macOS reverse-DNS stalls on 1.0.0.127.in-addr.arpa inside HTTPServer.server_bind().
        socketserver.TCPServer.server_bind(self)
        self.server_name = "127.0.0.1"
        self.server_port = self.server_address[1]

    def serve_forever(self, poll_interval: float = 0.01):
        return super().serve_forever(poll_interval=poll_interval)
