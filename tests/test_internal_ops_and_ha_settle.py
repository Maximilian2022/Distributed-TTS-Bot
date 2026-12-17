"""update.sh からの内部運用 API 認証 (内部トークン) と、HA Slave のコード同期待ち (編集途中のコードを取りに行かない) のテスト"""
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from src.ha_watchdog import HAWatchdog
from src.web import server as server_mod
from src.web.server import INTERNAL_TOKEN_HEADER, WebServer


def _request(headers, peer=("127.0.0.1", 50000)):
    req = MagicMock()
    req.headers = headers
    req.transport = MagicMock()
    req.transport.get_extra_info.side_effect = lambda key: peer if key == "peername" else None
    req.remote = peer[0] if peer else None
    return req


class TestInternalOpsToken(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.token_file = os.path.join(self.tmp.name, "token")
        patcher = patch.object(server_mod, "INTERNAL_TOKEN_FILE", self.token_file)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ws = WebServer.__new__(WebServer)
        self.ws._init_internal_token()
        with open(self.token_file, encoding="utf-8") as f:
            self.token = f.read()

    def test_token_file_is_private_and_matches(self):
        self.assertEqual(os.stat(self.token_file).st_mode & 0o777, 0o600)
        self.assertGreaterEqual(len(self.token), 40)
        self.assertEqual(self.token, self.ws._internal_token)

    def test_loopback_with_valid_token_is_accepted(self):
        self.assertTrue(self.ws._is_internal_request(_request({INTERNAL_TOKEN_HEADER: self.token})))
        self.assertTrue(self.ws._is_internal_request(_request({INTERNAL_TOKEN_HEADER: self.token}, ("::1", 1, 0, 0))))

    def test_wrong_or_missing_token_is_rejected(self):
        self.assertFalse(self.ws._is_internal_request(_request({INTERNAL_TOKEN_HEADER: "x" + self.token})))
        self.assertFalse(self.ws._is_internal_request(_request({})))

    def test_non_loopback_peer_is_rejected(self):
        for peer in (("172.18.0.1", 1), ("192.168.1.10", 1), None):
            self.assertFalse(self.ws._is_internal_request(_request({INTERNAL_TOKEN_HEADER: self.token}, peer)), peer)

    def test_proxied_requests_are_rejected_even_with_token(self):
        for extra in ({"X-Forwarded-For": "127.0.0.1"}, {"CF-Connecting-IP": "1.2.3.4"}, {"CF-Ray": "abc"}):
            headers = {INTERNAL_TOKEN_HEADER: self.token, **extra}
            self.assertFalse(self.ws._is_internal_request(_request(headers)), extra)

    def test_token_rotates_per_start_and_disabled_when_unwritable(self):
        old = self.token
        self.ws._init_internal_token()
        self.assertNotEqual(old, self.ws._internal_token)
        with patch.object(server_mod, "INTERNAL_TOKEN_FILE", os.path.join(self.tmp.name, "missing", "token")):
            self.ws._init_internal_token()
        self.assertEqual(self.ws._internal_token, "")
        self.assertFalse(self.ws._is_internal_request(_request({INTERNAL_TOKEN_HEADER: ""})))


class TestHaCodeSyncSettle(unittest.TestCase):
    def _watchdog(self, settle=120.0):
        wd = HAWatchdog.__new__(HAWatchdog)
        wd.code_sync_settle_seconds = settle
        wd._pending_code_hash = None
        wd._pending_code_hash_since = 0.0
        return wd

    def test_waits_until_hash_is_stable(self):
        wd = self._watchdog()
        self.assertFalse(wd._code_hash_settled("aaaa", 1000.0))
        self.assertFalse(wd._code_hash_settled("aaaa", 1119.0))
        self.assertTrue(wd._code_hash_settled("aaaa", 1120.0))

    def test_timer_restarts_when_master_keeps_changing(self):
        wd = self._watchdog()
        wd._code_hash_settled("aaaa", 1000.0)
        self.assertFalse(wd._code_hash_settled("bbbb", 1100.0))  # 編集が続いている
        self.assertFalse(wd._code_hash_settled("bbbb", 1200.0))
        self.assertTrue(wd._code_hash_settled("bbbb", 1220.0))

    def test_zero_settle_syncs_immediately(self):
        self.assertTrue(self._watchdog(settle=0.0)._code_hash_settled("aaaa", 1000.0))


if __name__ == "__main__":
    unittest.main()
