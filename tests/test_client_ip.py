"""The client address must come from the socket, not from a header a caller can set."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.requests import Request

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
os.environ.setdefault("LOG_LEVEL", "ERROR")

import app as v2  # noqa: E402


def _request(peer: str, forwarded: str | None = None) -> Request:
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded else []
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/ask",
            "headers": headers,
            "client": (peer, 51234),
        }
    )


class ClientAddressTests(unittest.TestCase):
    def test_forwarded_for_is_ignored_from_an_untrusted_peer(self):
        with patch.dict(os.environ, {"API_TRUSTED_PROXIES": ""}):
            self.assertEqual(v2._client_ip(_request("10.9.9.9", "10.0.0.5")), "10.9.9.9")

    def test_forwarded_for_is_read_from_a_trusted_proxy(self):
        with patch.dict(os.environ, {"API_TRUSTED_PROXIES": "10.9.9.9"}):
            self.assertEqual(v2._client_ip(_request("10.9.9.9", "10.0.0.5")), "10.0.0.5")

    def test_bad_hop_on_the_proxy_chain_is_skipped(self):
        with patch.dict(os.environ, {"API_TRUSTED_PROXIES": "10.9.9.9,10.8.8.8"}):
            req = _request("10.9.9.9", "10.0.0.5, 10.8.8.8")
            self.assertEqual(v2._client_ip(req), "10.0.0.5")

    def test_ipv6_mapped_address_matches_the_allow_list(self):
        self.assertTrue(v2._ip_allowed("::ffff:192.168.22.50", ["192.168.22.50"]))
        self.assertFalse(v2._ip_allowed("192.168.22.51", ["192.168.22.50"]))


if __name__ == "__main__":
    unittest.main()
