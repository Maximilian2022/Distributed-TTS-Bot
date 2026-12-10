"""COEIROINK モデル同期: バージョン付きフォルダ名 ("ameno-2.0.0" 等) の受け入れとパス安全性のテスト"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import make_mocked_request

from src.utils.security import is_safe_identifier, is_safe_model_name
from src.web.server import WebServer


class TestIsSafeModelName(unittest.TestCase):
    def test_accepts_versioned_and_uuid_folder_names(self):
        for name in ("ameno-2.0.0", "amitaro-10.0", "tsukuyomichan-2.0.0",
                     "d31b5442-dddb-11ec-82ba-0242ac1c0002", "model_a", "a"):
            self.assertTrue(is_safe_model_name(name), name)

    def test_rejects_traversal_and_separators(self):
        for name in ("", "..", "../x", "a/../b", "a..b", ".hidden", "trailing.", "a/b", "a\\b",
                     "a b", "a%2Fb", "x" * 129, None, 123):
            self.assertFalse(is_safe_model_name(name), repr(name))

    def test_generic_identifier_rule_is_unchanged(self):
        # ノード ID 等の汎用識別子は従来どおり "." を許可しない
        self.assertFalse(is_safe_identifier("ameno-2.0.0"))
        self.assertTrue(is_safe_identifier("worker_node-01"))


class TestModelSyncEndpointsAcceptVersionedNames(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.model_dir = Path(self.tmp.name)
        model = self.model_dir / "ameno-2.0.0"
        model.mkdir()
        (model / "metas.json").write_text(json.dumps({"speakerName": "test"}), encoding="utf-8")
        (model / "model.bin").write_bytes(b"\x00" * 16)
        self.env = patch.dict(os.environ, {"COEIROINK_MODEL_DIR": str(self.model_dir)})
        self.env.start()
        self.server = WebServer.__new__(WebServer)
        self.server._verify_worker_or_setup_token = AsyncMock(return_value=(True, None))

    async def asyncTearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    async def _manifest(self, name):
        req = make_mocked_request("GET", f"/api/worker/models/manifest/{name}", match_info={"model_name": name})
        return await self.server.api_worker_models_manifest(req)

    async def test_manifest_served_for_versioned_model_name(self):
        resp = await self._manifest("ameno-2.0.0")
        self.assertEqual(resp.status, 200)
        manifest = json.loads(resp.body)
        self.assertIn("files", json.dumps(manifest))

    async def test_manifest_rejects_unsafe_names(self):
        for name in ("..", ".hidden", "a..b"):
            resp = await self._manifest(name)
            self.assertEqual(resp.status, 400, name)

    async def test_manifest_unknown_versioned_model_is_404(self):
        resp = await self._manifest("missing-1.0.0")
        self.assertEqual(resp.status, 404)


class TestModelDiffIncludesVersionedNames(unittest.TestCase):
    def test_versioned_names_participate_in_bidirectional_diff(self):
        server = WebServer.__new__(WebServer)
        master = {"ameno-2.0.0": {}, "d31b5442-dddb-11ec-82ba-0242ac1c0002": {}}
        with patch("src.tts.node_pool.scan_local_coeiroink_models", return_value=master):
            to_pull, to_upload = server._compute_coeiroink_model_diff(
                worker_models_raw=["d31b5442-dddb-11ec-82ba-0242ac1c0002", "amitaro-10.0", "../evil"]
            )
        self.assertEqual(to_pull, ["ameno-2.0.0"])
        self.assertEqual(to_upload, ["amitaro-10.0"])


if __name__ == "__main__":
    unittest.main()
