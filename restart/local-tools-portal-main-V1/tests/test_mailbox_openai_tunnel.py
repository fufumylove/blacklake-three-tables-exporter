from __future__ import annotations

import socket
import threading
import unittest
from unittest import mock

from deploy.mailbox_openai_tunnel import GatewayServer


class MailboxTunnelTests(unittest.TestCase):
    def setUp(self):
        self.server = GatewayServer(("127.0.0.1", 0))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, data):
        peer = socket.create_connection(self.server.server_address, timeout=2)
        self.addCleanup(peer.close)
        peer.sendall(data)
        return peer

    def test_arbitrary_targets_methods_and_bodies_cannot_reach_upstream(self):
        for data in [b"CONNECT example.com:443 HTTP/1.1\r\n\r\n", b"CONNECT api.openai.com:80 HTTP/1.1\r\n\r\n", b"CONNECT api.openai.com:443 HTTP/1.1\r\nContent-Length: 9\r\n\r\n", b"GET / HTTP/1.1\r\n\r\n"]:
            # Connect the test client before intercepting the gateway's outgoing socket.
            peer = socket.create_connection(self.server.server_address, timeout=2)
            with peer, mock.patch("deploy.mailbox_openai_tunnel.socket.create_connection") as connect:
                peer.sendall(data)
                response = peer.recv(4096)
                self.assertNotIn(b" 200 ", response)
                connect.assert_not_called()

    def test_allowed_connect_relays_bytes_in_both_directions(self):
        peer = socket.create_connection(self.server.server_address, timeout=2)
        gateway, upstream = socket.socketpair()
        self.addCleanup(upstream.close)
        with peer, mock.patch("deploy.mailbox_openai_tunnel.socket.create_connection", return_value=gateway) as connect:
            peer.sendall(b"CONNECT api.openai.com:443 HTTP/1.1\r\nHost: api.openai.com:443\r\n\r\n")
            response = b""
            while b"\r\n\r\n" not in response:
                response += peer.recv(4096)
            self.assertIn(b" 200 ", response)
            connect.assert_called_once_with(("api.openai.com", 443), timeout=10)
            upstream.settimeout(2)
            peer.sendall(b"opaque-client-tls-bytes")
            self.assertEqual(upstream.recv(4096), b"opaque-client-tls-bytes")
            upstream.sendall(b"opaque-server-tls-bytes")
            self.assertEqual(peer.recv(4096), b"opaque-server-tls-bytes")

    def test_gateway_refuses_public_bind_and_bounds_connections(self):
        with self.assertRaises(ValueError):
            GatewayServer(("0.0.0.0", 0))
        for _ in range(16):
            self.assertTrue(self.server.slots.acquire(blocking=False))
        with self.request(b"CONNECT api.openai.com:443 HTTP/1.1\r\n\r\n") as peer:
            try:
                self.assertEqual(peer.recv(4096), b"")
            except ConnectionResetError:
                pass
        for _ in range(16):
            self.server.slots.release()
