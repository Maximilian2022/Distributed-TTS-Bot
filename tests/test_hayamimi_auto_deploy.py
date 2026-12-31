"""Hayamimi Live (madpiero/hayamimi-cloud) WebUI 自動セットアップの単体テスト。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web

from src.stt.hayamimi_deployer import (
    HAYAMIMI_CONTAINER_NAME,
    HAYAMIMI_DEFAULT_IMAGE,
    HAYAMIMI_DEFAULT_PORT,
    HAYAMIMI_MIN_AGENT_VERSION,
    HayamimiLocalDeployer,
    parse_image_repo_tag,
    validate_hayamimi_image_ref,
)
from src.version import AGENT_VERSION
from src.web.server import WebServer


def _load_agent_module():
    path = Path("src/web/static/agent.py").resolve()
    spec = importlib.util.spec_from_file_location("tts_agent_hm_test", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class TestHayamimiComposeAndValidators(unittest.TestCase):
    def test_compose_file_single_container_without_tunnel(self):
        p = Path("worker/hayamimi_engine/docker-compose.yml")
        self.assertTrue(p.is_file())
        txt = p.read_text(encoding="utf-8")
        self.assertIn("name: ttsbot-hayamimi", txt)
        self.assertIn("madpiero/hayamimi-cloud:latest", txt)
        self.assertIn("container_name: ttsworker-hayamimi", txt)
        self.assertIn("8833", txt)
        self.assertNotIn("cloudflared", txt)
        self.assertNotIn("tunnel:", txt)

    def test_validate_and_parse_image_ref(self):
        self.assertEqual(validate_hayamimi_image_ref(""), HAYAMIMI_DEFAULT_IMAGE)
        self.assertEqual(validate_hayamimi_image_ref("madpiero/hayamimi-cloud:v1.2.3"), "madpiero/hayamimi-cloud:v1.2.3")
        self.assertEqual(parse_image_repo_tag("madpiero/hayamimi-cloud"), ("madpiero/hayamimi-cloud", "latest"))
        self.assertEqual(parse_image_repo_tag("madpiero/hayamimi-cloud:v1.0.0"), ("madpiero/hayamimi-cloud", "v1.0.0"))
        self.assertEqual(
            parse_image_repo_tag("localhost:5000/hayamimi:dev"),
            ("localhost:5000/hayamimi", "dev"),
        )
        for bad in ("../evil:latest", "img; rm -rf /", "-bad", "img with space"):
            with self.assertRaises(ValueError):
                validate_hayamimi_image_ref(bad)


class TestHayamimiLocalDeployer(unittest.IsolatedAsyncioTestCase):
    async def test_local_deployer_status_and_stop(self):
        dep = HayamimiLocalDeployer(socket_path="/tmp/nonexistent-test.sock")
        dep.is_docker_available = lambda: True

        async def fake_docker_req(method, path, json_body=None, timeout_sec=30.0):
            if method == "GET" and path.endswith("/json"):
                return 200, json.dumps({
                    "State": {"Running": True},
                    "Config": {"Image": HAYAMIMI_DEFAULT_IMAGE},
                    "HostConfig": {"PortBindings": {"8833/tcp": [{"HostPort": "8833"}]}},
                    "NetworkSettings": {"Networks": {"ttsbot_default": {}}},
                }).encode("utf-8")
            if method == "POST" and "/stop" in path:
                return 204, b""
            if method == "DELETE":
                return 204, b""
            return 404, b"{}"

        dep._docker_request = AsyncMock(side_effect=fake_docker_req)
        dep.probe_http_ready = AsyncMock(return_value={"ready": True, "http_status": 200, "status": "ok"})

        st = await dep.get_status(include_logs=False)
        self.assertTrue(st["running"])
        self.assertTrue(st["health"]["ready"])
        self.assertEqual(st["suggested_ws_url"], f"ws://{HAYAMIMI_CONTAINER_NAME}:{HAYAMIMI_DEFAULT_PORT}/ws/stream")

        stop_res = await dep.stop()
        self.assertTrue(stop_res["success"])
        self.assertEqual(stop_res["state"], "stopped")

    async def test_local_deployer_deploy_impl_happy_path(self):
        dep = HayamimiLocalDeployer(socket_path="/tmp/nonexistent-test.sock")
        dep.is_docker_available = lambda: True
        calls = []

        async def fake_docker_req(method, path, json_body=None, timeout_sec=30.0):
            calls.append((method, path))
            if method == "POST" and path.startswith("/images/create"):
                return 200, b'{"status":"Pulled"}\n'
            if method == "DELETE":
                return 404, b""
            if method == "GET" and path.endswith("/json"):
                return 200, json.dumps({
                    "State": {"Running": True},
                    "NetworkSettings": {"Networks": {"ttsbot_default": {}}},
                }).encode("utf-8")
            if method == "POST" and path.startswith("/containers/create"):
                self.assertEqual(json_body["Image"], HAYAMIMI_DEFAULT_IMAGE)
                self.assertIn("ttsbot_default", json_body["NetworkingConfig"]["EndpointsConfig"])
                return 201, json.dumps({"Id": "cid123"}).encode("utf-8")
            if method == "POST" and path.startswith("/containers/cid123/start"):
                return 204, b""
            return 200, b"{}"

        dep._docker_request = AsyncMock(side_effect=fake_docker_req)
        dep.probe_http_ready = AsyncMock(return_value={"ready": True, "http_status": 200, "status": "ok"})
        cb = AsyncMock()
        with patch("src.stt.hayamimi_deployer.asyncio.sleep", new=AsyncMock()):
            await dep._deploy_impl(HAYAMIMI_DEFAULT_IMAGE, HAYAMIMI_DEFAULT_PORT, on_ready_callback=cb)

        self.assertEqual(dep._deploy_state["state"], "running")
        cb.assert_awaited_once_with(f"ws://{HAYAMIMI_CONTAINER_NAME}:8833/ws/stream")


class TestHayamimiAgentAndServerAPI(unittest.IsolatedAsyncioTestCase):
    def test_agent_version_synced_to_3_15_21(self):
        agent_mod = _load_agent_module()
        self.assertEqual(AGENT_VERSION, "3.15.22")
        self.assertEqual(agent_mod.AGENT_VERSION, AGENT_VERSION)
        self.assertEqual(HAYAMIMI_MIN_AGENT_VERSION, "3.15.21")
        self.assertEqual(agent_mod.DockerAPI.get_compose_project_name(object(), "hayamimi_engine/docker-compose.yml"), "ttsbot-hayamimi")

    async def test_agent_deploy_via_helper_without_docker_cli(self):
        agent_mod = _load_agent_module()
        with tempfile.TemporaryDirectory() as td:
            ag = agent_mod.WorkerAgent.__new__(agent_mod.WorkerAgent)
            ag.node_id = "worker_cpu1"
            ag._hm_deploy_lock = asyncio.Lock()
            ag._hm_deploy_state = {"state": "idle", "message": "", "error": "", "image_ref": HAYAMIMI_DEFAULT_IMAGE, "port": 8833, "logs": []}
            ag.get_session = AsyncMock()

            fake_resp = MagicMock()
            fake_resp.status = 200
            fake_resp.json = AsyncMock(return_value={"files": {"docker-compose.yml": "services:\n  hayamimi-cloud:\n    image: madpiero/hayamimi-cloud:latest\n"}})
            ctx_mgr = MagicMock()
            ctx_mgr.__aenter__ = AsyncMock(return_value=fake_resp)
            ctx_mgr.__aexit__ = AsyncMock(return_value=False)
            fake_sess = MagicMock()
            fake_sess.get = MagicMock(return_value=ctx_mgr)
            ag.get_session = AsyncMock(return_value=fake_sess)
            ag.get_hayamimi_status = AsyncMock(return_value={"running": True, "health": {"ready": True}})

            helper_mock = MagicMock(return_value=(0, "\x02\x00\x00\x00\x00\x00\x00\x12+ Container started\n"))
            with patch.object(agent_mod, "resolve_work_dir", return_value=td), \
                 patch.object(agent_mod.shutil, "which", return_value=None), \
                 patch.object(agent_mod.docker_api, "is_available", return_value=True), \
                 patch.object(agent_mod.docker_api, "run_compose_via_helper", helper_mock), \
                 patch.object(agent_mod.asyncio, "sleep", new=AsyncMock()):
                res = await ag.deploy_hayamimi_engine(HAYAMIMI_DEFAULT_IMAGE, 8833)

            self.assertTrue(res["success"])
            self.assertEqual(res["state"], "running")
            self.assertEqual(helper_mock.call_count, 2)
            # HAYAMIMI_SESSION_SECRET は .env に保存せず extra_env でのみ渡すこと
            env_path = Path(td) / "hayamimi_engine" / ".env"
            self.assertTrue(env_path.is_file())
            env_text = env_path.read_text(encoding="utf-8")
            self.assertIn("HAYAMIMI_IMAGE=madpiero/hayamimi-cloud:latest", env_text)
            self.assertNotIn("HAYAMIMI_SESSION_SECRET", env_text)
            for call in helper_mock.call_args_list:
                passed_env = call.args[5] if len(call.args) > 5 else call.kwargs.get("extra_env")
                self.assertIsInstance(passed_env, dict)
                self.assertTrue(passed_env.get("HAYAMIMI_SESSION_SECRET"))
            # Docker 多重化ログの 8 バイトヘッダが除去されていること
            logs_joined = "\n".join(ag._hm_deploy_state["logs"])
            self.assertIn("+ Container started", logs_joined)
            self.assertNotIn("\x02\x00\x00", logs_joined)

    async def test_agent_stop_hayamimi_via_docker_api_and_volumes(self):
        agent_mod = _load_agent_module()
        with tempfile.TemporaryDirectory() as td:
            ag = agent_mod.WorkerAgent.__new__(agent_mod.WorkerAgent)
            ag._hm_deploy_state = {"state": "running", "message": "", "error": "", "logs": []}
            stop_mock = MagicMock(return_value=(204, ""))
            remove_mock = MagicMock(return_value=(204, ""))
            req_mock = MagicMock(return_value=(204, ""))
            with patch.object(agent_mod, "resolve_work_dir", return_value=td), \
                 patch.object(agent_mod.shutil, "which", return_value=None), \
                 patch.object(agent_mod.docker_api, "is_available", return_value=True), \
                 patch.object(agent_mod.docker_api, "stop_container", stop_mock), \
                 patch.object(agent_mod.docker_api, "remove_container", remove_mock), \
                 patch.object(agent_mod.docker_api, "request", req_mock):
                res = await ag.stop_hayamimi_engine(remove_volumes=True)

            self.assertTrue(res["success"])
            self.assertTrue(res["volumes_removed"])
            self.assertEqual(
                set(res["removed_volumes"]),
                {"ttsbot-hayamimi_hayamimi_models", "ttsbot-hayamimi_hayamimi_data"},
            )
            stop_mock.assert_called_once_with(HAYAMIMI_CONTAINER_NAME, 10)
            remove_mock.assert_called_once_with(HAYAMIMI_CONTAINER_NAME, True)
            req_paths = [c.args[1] for c in req_mock.call_args_list]
            self.assertIn("/volumes/ttsbot-hayamimi_hayamimi_models?force=true", req_paths)
            self.assertIn("/volumes/ttsbot-hayamimi_hayamimi_data?force=true", req_paths)
            self.assertIn("/networks/ttsbot-hayamimi_default", req_paths)

    async def test_agent_get_hayamimi_status_falls_back_to_lan_host(self):
        agent_mod = _load_agent_module()
        ag = agent_mod.WorkerAgent.__new__(agent_mod.WorkerAgent)
        ag.node_id = "worker_gpu1"
        ag._hm_deploy_state = {"state": "starting", "port": 8833, "logs": []}

        class _FakeResp:
            status = 200
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False

        class _FakeSess:
            def __init__(self):
                self.urls = []
            def get(self, url, **kwargs):
                self.urls.append(url)
                if "127.0.0.1" in url:
                    raise ConnectionRefusedError("loopback refused")
                return _FakeResp()

        fake_sess = _FakeSess()
        ag.get_session = AsyncMock(return_value=fake_sess)
        with patch.object(agent_mod, "is_container_running", return_value=True), \
             patch.object(agent_mod, "ordered_engine_hosts", return_value=["127.0.0.1", "192.168.11.200"]), \
             patch.object(agent_mod, "remember_engine_host") as rem_mock:
            st = await ag.get_hayamimi_status(include_logs=False)

        self.assertTrue(st["running"])
        self.assertTrue(st["health"]["ready"])
        self.assertEqual(st["health"]["http_status"], 200)
        rem_mock.assert_called_once_with(8833, "192.168.11.200")
        self.assertEqual(fake_sess.urls, ["http://127.0.0.1:8833/login", "http://192.168.11.200:8833/login"])

    async def test_voice_clone_deploy_does_not_write_secret_to_env(self):
        agent_mod = _load_agent_module()
        with tempfile.TemporaryDirectory() as td:
            ag = agent_mod.WorkerAgent.__new__(agent_mod.WorkerAgent)
            ag.node_id = "worker_gpu1"
            ag._vc_deploy_lock = asyncio.Lock()
            ag._vc_deploy_state = {"state": "idle", "message": "", "error": "", "logs": []}
            ag.get_voice_clone_status = AsyncMock(return_value={"running": True, "health": {"available": True}})

            bundle_files = {
                fn: {"content": "dummy"} for fn in agent_mod.VOICE_CLONE_ALLOWED_BUNDLE_FILES
            }
            fake_resp = MagicMock()
            fake_resp.status = 200
            fake_resp.json = AsyncMock(return_value={"files": bundle_files, "extra_files": {}})
            ctx_mgr = MagicMock()
            ctx_mgr.__aenter__ = AsyncMock(return_value=fake_resp)
            ctx_mgr.__aexit__ = AsyncMock(return_value=False)
            fake_sess = MagicMock()
            fake_sess.get = MagicMock(return_value=ctx_mgr)
            ag.get_session = AsyncMock(return_value=fake_sess)

            helper_mock = MagicMock(return_value=(0, "OK"))
            secret = "super-secret-vc-token-123"
            with patch.object(agent_mod, "resolve_work_dir", return_value=td), \
                 patch.object(agent_mod.shutil, "which", return_value=None), \
                 patch.object(agent_mod.docker_api, "is_available", return_value=True), \
                 patch.object(agent_mod.docker_api, "run_compose_via_helper", helper_mock), \
                 patch.object(agent_mod, "engine_request", new=AsyncMock(return_value=(200, b'{"status":"ok","device":"cuda"}'))), \
                 patch.object(agent_mod.asyncio, "sleep", new=AsyncMock()):
                res = await ag.deploy_voice_clone_engine(engine_secret=secret, deploy_mode="pull", compute_mode="gpu")

            self.assertTrue(res["success"])
            env_path = Path(td) / "voice_clone_engine" / ".env"
            self.assertTrue(env_path.is_file())
            env_text = env_path.read_text(encoding="utf-8")
            self.assertNotIn("VOICE_CLONE_ENGINE_SECRET", env_text)
            self.assertNotIn(secret, env_text)
            self.assertEqual(helper_mock.call_count, 2)
            for call in helper_mock.call_args_list:
                passed_env = call.args[5] if len(call.args) > 5 else call.kwargs.get("extra_env")
                self.assertEqual(passed_env, {"VOICE_CLONE_ENGINE_SECRET": secret})

    async def test_web_server_bundle_overview_deploy_and_guards(self):
        ws = WebServer.__new__(WebServer)
        ws.config = SimpleNamespace(hayamimi_ws_url="ws://192.168.11.244:8833/ws/stream", hayamimi_model="haas")
        ws.db = MagicMock()
        ws.db.set_credential = AsyncMock()
        ws._require_admin = AsyncMock(return_value={"user_id": 1})
        ws._verify_worker_or_setup_token = AsyncMock(return_value=("worker_a", "tok"))
        ws.cluster_workers = {
            "worker_old": {"node_id": "worker_old", "ip": "192.168.11.207", "agent_port": 50030, "agent_version": "3.15.19", "specs": {}},
        }
        ws.hayamimi_deployer = MagicMock()
        ws.hayamimi_deployer.get_status = AsyncMock(return_value={
            "node_id": "master_local",
            "docker_available": True,
            "running": False,
            "port": 8833,
            "suggested_ws_url": "ws://ttsworker-hayamimi:8833/ws/stream",
            "health": {"ready": False, "status": "stopped"},
            "deploy": {"state": "idle", "logs": []},
        })
        ws.hayamimi_deployer.start_deploy = AsyncMock(return_value={"success": True, "state": "pulling", "image_ref": HAYAMIMI_DEFAULT_IMAGE, "port": 8833})
        ws.hayamimi_deployer.resolve_master_ws_url = MagicMock(return_value="ws://ttsworker-hayamimi:8833/ws/stream")

        # 1) bundle
        b_resp = await ws.api_worker_hayamimi_bundle(MagicMock())
        self.assertEqual(b_resp.status, 200)
        b_data = json.loads(b_resp.text)
        self.assertIn("docker-compose.yml", b_data["files"])

        # 2) overview includes master_local and worker_old (needs_agent_update=True)
        with patch.object(ws, "_fetch_worker_hayamimi_status", new=AsyncMock(return_value={"node_id": "worker_old", "needs_agent_update": True})):
            ov_resp = await ws.api_admin_hayamimi_overview(MagicMock())
        ov_data = json.loads(ov_resp.text)
        self.assertEqual(ov_data["targets"][0]["node_id"], "master_local")
        self.assertTrue(ov_data["targets"][1]["needs_agent_update"])

        # 3) deploy on master_local keeps existing external URL (url_switch_pending=True)
        req_m = MagicMock()
        req_m.json = AsyncMock(return_value={"node_id": "master_local", "image_ref": HAYAMIMI_DEFAULT_IMAGE})
        dm_resp = await ws.api_admin_hayamimi_deploy(req_m)
        self.assertEqual(dm_resp.status, 202)
        dm_data = json.loads(dm_resp.text)
        self.assertFalse(dm_data["url_configured"])
        self.assertTrue(dm_data["url_switch_pending"])
        ws.db.set_credential.assert_not_awaited()

        # 4) deploy on outdated worker returns 409
        req_old = MagicMock()
        req_old.json = AsyncMock(return_value={"node_id": "worker_old"})
        do_resp = await ws.api_admin_hayamimi_deploy(req_old)
        self.assertEqual(do_resp.status, 409)

        # 5) invalid image_ref returns 400
        req_bad = MagicMock()
        req_bad.json = AsyncMock(return_value={"node_id": "master_local", "image_ref": "../evil;id"})
        db_resp = await ws.api_admin_hayamimi_deploy(req_bad)
        self.assertEqual(db_resp.status, 400)


if __name__ == "__main__":
    unittest.main()
