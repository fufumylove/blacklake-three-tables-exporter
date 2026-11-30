"""Loopback-only CONNECT gateway; deploy behind a destination-restricted SSH key.

Only opaque TLS bytes for api.openai.com:443 pass through. No API keys, mail,
arbitrary destinations, disk state, or access logs are handled here.
"""
from __future__ import annotations

import select
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = ("api.openai.com", 443)


class GatewayHandler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, *_args):
        pass

    def do_CONNECT(self):
        if (self.path != "api.openai.com:443" or self.headers.get("Transfer-Encoding")
                or self.headers.get("Content-Length", "0") != "0"):
            self.send_error(403)
            return
        self.close_connection = True
        try:
            upstream = socket.create_connection(UPSTREAM, timeout=10)
        except OSError:
            self.send_error(502)
            return
        with upstream:
            self.send_response_only(200, "Connection Established")
            self.end_headers()
            self.wfile.flush()
            peers = (self.connection, upstream)
            for peer in peers:
                peer.settimeout(10)
            # Image generations can outlast the old two-minute mail-only limit.
            deadline = time.monotonic() + 600
            try:
                while time.monotonic() < deadline:
                    ready, _, _ = select.select(peers, [], [], min(10, max(0, deadline - time.monotonic())))
                    for source in ready:
                        data = source.recv(65536)
                        if not data:
                            return
                        target = upstream if source is self.connection else self.connection
                        target.sendall(data)
            except OSError:
                return


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, address, handler=GatewayHandler):
        if address[0] != "127.0.0.1":
            raise ValueError("Gateway must bind loopback")
        self.slots = threading.BoundedSemaphore(16)
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        # Do not emit payloads/tracebacks for malformed peer traffic.
        pass


if __name__ == "__main__":
    with GatewayServer(("127.0.0.1", 18888)) as server:
        server.serve_forever()
