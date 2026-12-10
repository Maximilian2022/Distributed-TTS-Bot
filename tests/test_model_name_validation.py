"""COEIROINK モデル同期: バージョン付きフォルダ名の受け入れ・パス安全性と、重複 Push 抑止のテスト"""
import asyncio
import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from src.utils.security import is_safe_identifier, is_safe_model_name
from src.web.server import WebServer
from src.web.static import agent as agent_mod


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



class TestWorkerPushFiltering(unittest.TestCase):
    """Master が取得中・直接 Pull 可能なモデルを Worker に重複 Push させない"""

    def _server(self):
        server = WebServer.__new__(WebServer)
        server._syncing_models = set()
        server._model_sync_cooldowns = {}
        return server

    def test_master_syncing_model_is_never_requested(self):
        server = self._server()
        server._syncing_models.add("amitaro-10.0")
        self.assertEqual(server._filter_models_for_worker_push(["amitaro-10.0", "x-1.0"], False), ["x-1.0"])

    def test_direct_pull_suppresses_push_unless_pull_cooling_down(self):
        server = self._server()
        self.assertEqual(server._filter_models_for_worker_push(["amitaro-10.0"], True), [])
        server._model_sync_cooldowns["amitaro-10.0"] = time.time() + 600
        self.assertEqual(server._filter_models_for_worker_push(["amitaro-10.0"], True), ["amitaro-10.0"])

    def test_unreachable_worker_is_asked_to_push(self):
        self.assertEqual(self._server()._filter_models_for_worker_push(["amitaro-10.0"], False), ["amitaro-10.0"])


class TestAgentUploadBacksOffWhenMasterSyncing(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        model = Path(self.tmp.name) / "amitaro-10.0"
        model.mkdir()
        (model / "metas.json").write_text("{}", encoding="utf-8")
        (model / "model.bin").write_bytes(b"\x01" * 1024)
        self.status = 202
        self.posts = 0

        async def upload(request):
            self.posts += 1
            await request.read()
            return web.json_response({"status": "syncing"}, status=self.status)

        app = web.Application()
        app.router.add_post("/api/worker/models/upload/{name}", upload)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await self.site.start()
        port = self.site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"

        self.agent = agent_mod.WorkerAgent.__new__(agent_mod.WorkerAgent)
        self.agent.ram_manager = SimpleNamespace(persistent_dir=Path(self.tmp.name))
        self.agent._models_upload_lock = asyncio.Lock()
        self.agent._model_upload_cooldowns = {}
        self.agent._uploading_models = set()
        self.session = aiohttp.ClientSession()
        self.agent.get_session = AsyncMock(return_value=self.session)

    async def asyncTearDown(self):
        await self.session.close()
        await self.runner.cleanup()
        self.tmp.cleanup()

    async def _upload(self):
        with patch.object(agent_mod, "get_master_url", return_value=self.url):
            await self.agent.upload_missing_models_to_master(["amitaro-10.0"])

    async def test_202_sets_cooldown_and_suppresses_retry(self):
        await self._upload()
        self.assertEqual(self.posts, 1)
        self.assertGreater(self.agent._model_upload_cooldowns.get("amitaro-10.0", 0), time.time())
        await self._upload()
        self.assertEqual(self.posts, 1)

    async def test_200_clears_cooldown(self):
        self.status = 200
        await self._upload()
        self.assertEqual(self.posts, 1)
        self.assertNotIn("amitaro-10.0", self.agent._model_upload_cooldowns)


if __name__ == "__main__":
    unittest.main()
