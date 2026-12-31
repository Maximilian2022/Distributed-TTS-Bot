import asyncio
import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web

from src.config import AppConfig
from src.database import Database
from src.utils.voice_clone_crypto import (
    VoiceCloneCrypto,
    provision_local_kek,
    remove_local_kek,
    resolve_kek_file_path,
)
from src.version import AGENT_VERSION
from src.web.server import WebServer


class _FakeResp:
    def __init__(self, status: int, body: dict):
        self.status = status
        self._body = body

    async def json(self):
        return self._body

    async def text(self):
        return json.dumps(self._body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    def __init__(self, post_resp=None, get_resp=None):
        self.post_resp = post_resp
        self.get_resp = get_resp
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self.post_resp

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self.get_resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class TestVoiceCloneAdminDeploy(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="vc_admin_dep_")
        self.data_dir = os.path.join(self.tmpdir, "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self.db_path = os.path.join(self.data_dir, "bot.db")
        self.db = Database(self.db_path)
        await self.db.init_db()
        self.config = AppConfig(
            db_path=self.db_path,
            worker_shared_secret="test-worker-secret",
        )

    async def asyncTearDown(self):
        await self.db.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_local_kek_provision_load_env_precedence_and_remove(self):
        with patch.dict(os.environ, {}, clear=True):
            # 未生成時は無効
            c0 = VoiceCloneCrypto(data_dir=self.data_dir)
            self.assertFalse(c0.is_enabled())
            self.assertEqual(c0.key_source, "none")

            # 自動生成 (0600)
            key_path = provision_local_kek(self.data_dir)
            self.assertEqual(key_path, resolve_kek_file_path(self.data_dir))
            mode = stat.S_IMODE(os.stat(key_path).st_mode)
            self.assertEqual(mode, 0o600)

            c1 = VoiceCloneCrypto(data_dir=self.data_dir)
            self.assertTrue(c1.is_enabled())
            self.assertEqual(c1.key_source, "local_file")

            # 環境変数が最優先
            with patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": "aa" * 32}):
                c_env = VoiceCloneCrypto(data_dir=self.data_dir)
                self.assertEqual(c_env.key_source, "env")

            # 削除で無効化
            self.assertTrue(remove_local_kek(self.data_dir))
            c2 = VoiceCloneCrypto(data_dir=self.data_dir)
            self.assertFalse(c2.is_enabled())

    def test_agent_py_version_synced_and_uses_docker_compose_only(self):
        agent_src = Path("src/web/static/agent.py").read_text(encoding="utf-8")
        self.assertIn(f'AGENT_VERSION = "{AGENT_VERSION}"', agent_src)
        self.assertIn("/voice_clone/status", agent_src)
        self.assertIn("/voice_clone/deploy", agent_src)
        self.assertIn("/voice_clone/stop", agent_src)
        self.assertIn('"docker", "compose"', agent_src)
        self.assertNotIn("docker-compose ", agent_src)

    async def test_bundle_api_and_admin_deploy_config_setup_key(self):
        ws = object.__new__(WebServer)
        ws.config = self.config
        ws.db = self.db
        ws.cache_manager = None
        ws.cluster_workers = {
            "worker_gpu1": {
                "node_id": "worker_gpu1",
                "node_name": "RTX3090",
                "ip": "192.168.11.200",
                "agent_port": 50030,
                "specs": {"gpu": True, "gpu_name": "RTX 3090", "vram_gb": 24, "agent_version": AGENT_VERSION},
            }
        }
        ws._require_admin = AsyncMock(return_value={"user_id": 1, "is_admin": True})
        ws._verify_worker_or_setup_token = AsyncMock(return_value=({"node_id": "worker_gpu1"}, "token"))

        def _req(body=None, query=None):
            r = MagicMock(spec=web.Request)
            r.json = AsyncMock(return_value=body or {})
            r.query = query or {}
            return r

        # 1. Worker バンドル配布: 固定 4 ファイルのみ返却
        b_resp = await ws.api_worker_voice_clone_bundle(_req())
        self.assertEqual(b_resp.status, 200)
        b_data = json.loads(b_resp.body)
        self.assertEqual(set(b_data["files"].keys()), {"Dockerfile", "requirements.txt", "server.py", "docker-compose.yml"})

        # 未認証は 401
        ws._verify_worker_or_setup_token = AsyncMock(return_value=(None, ""))
        self.assertEqual((await ws.api_worker_voice_clone_bundle(_req())).status, 401)

        with patch.dict(os.environ, {}, clear=True):
            # 2. ワンクリック鍵生成
            sk = json.loads((await ws.api_admin_voice_clone_setup_key(_req({"action": "generate"}))).body)
            self.assertTrue(sk["enabled"])
            self.assertEqual(sk["key_source"], "local_file")
            # 削除後、自動デプロイで自動鍵生成＆URL 自動反映されること
            remove_local_kek(self.data_dir)

            fake_sess = _FakeSession(
                post_resp=_FakeResp(202, {"success": True, "state": "downloading", "port": 50041})
            )
            with patch("src.web.server.aiohttp.ClientSession", return_value=fake_sess):
                dep_resp = await ws.api_admin_voice_clone_deploy(_req({"node_id": "worker_gpu1"}))
            self.assertEqual(dep_resp.status, 202)
            dep_body = json.loads(dep_resp.body)
            self.assertTrue(dep_body["key_generated"])
            self.assertEqual(dep_body["engine_url"], "http://192.168.11.200:50041")
            self.assertEqual(self.config.voice_clone_engine_url, "http://192.168.11.200:50041")
            self.assertTrue(VoiceCloneCrypto(data_dir=self.data_dir).is_enabled())

            # 3. 旧 Agent 404 は needs_agent_update=True を返す
            fake_404 = _FakeSession(post_resp=_FakeResp(404, {}))
            with patch("src.web.server.aiohttp.ClientSession", return_value=fake_404):
                r404 = await ws.api_admin_voice_clone_deploy(_req({"node_id": "worker_gpu1"}))
            self.assertEqual(r404.status, 409)
            self.assertTrue(json.loads(r404.body)["needs_agent_update"])

            # 4. SSRF ガード (169.254.169.254 拒否)
            bad_cfg = await ws.api_admin_voice_clone_config(_req({"engine_url": "http://169.254.169.254:50041"}))
            self.assertEqual(bad_cfg.status, 400)

            # 5. DB サマリー集計
            stats = await self.db.get_voice_clone_admin_stats()
            self.assertIn("active", stats)
            self.assertIn("open_reports", stats)

    def test_ui_tab_structure_and_xss_safety(self):
        html = Path("src/web/templates/index.html").read_text(encoding="utf-8")
        # 個人用はマイ音声設定タブに維持
        tab_voice = html[html.index('id="tab-voice"'):html.index('id="tab-words"')]
        self.assertIn('id="my-voice-clone-card"', tab_voice)

        # システム統制に新サブタブ「ボイスクローン」があり、通報カードがそこへ集約されている
        self.assertIn('id="tab-btn-voice-clone"', html)
        sub_bots = html[html.index('id="subtab-bots"'):html.index('id="subtab-voice-clone"')]
        sub_vc = html[html.index('id="subtab-voice-clone"'):html.index('id="subtab-credentials"')]
        self.assertNotIn('id="admin-voice-clone-reports-card"', sub_bots)
        self.assertIn('id="vc-admin-setup-card"', sub_vc)
        self.assertIn('id="vc-admin-deploy-card"', sub_vc)
        self.assertIn('id="vc-admin-config-card"', sub_vc)
        self.assertIn('id="admin-voice-clone-reports-card"', sub_vc)

        # 新規 JS に危険 API 不使用 & voice_clone バッジ定義確認
        js = Path("src/web/static/app.js").read_text(encoding="utf-8")
        self.assertIn("voice_clone: { bg: '#8b5cf6', label: 'マイボイス (合成音声)' }", js)
        marker = "本人限定マイボイスクローン & 管理者通報管理"
        tail = js[js.index(marker):]
        self.assertIn("★ このサーバーのデフォルト声に設定", tail)
        self.assertIn("guild_id: currentGuildId || null", tail)
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "alert(", "confirm(", "prompt("):
            self.assertNotIn(forbidden, tail)

    async def test_preview_allowlist_and_approve_returns_guild_voice(self):
        from src.web.server import _CLONE_PREVIEW_ALLOWLIST

        self.assertIn("こんにちは！超低遅延で自然な音声をお届けします。", _CLONE_PREVIEW_ALLOWLIST)
        uid = 50001
        dek = VoiceCloneCrypto("bb" * 32).generate_user_dek()
        crypto = VoiceCloneCrypto("bb" * 32)
        await self.db.upsert_voice_clone_consent(uid, "2026-12-v1", crypto.wrap_dek(dek, uid), auto_collect_enabled=True)
        await self.db.update_voice_clone_profile_state(uid, status="pending_approval", reference_rel_path="ref.wav.enc", reference_sha256="1234")

        ws = object.__new__(WebServer)
        ws.config = self.config
        ws.db = self.db
        ws._require_auth = lambda req: {"user_id": uid}
        r = MagicMock(spec=web.Request)
        r.json = AsyncMock(return_value={"use_now": True, "guild_id": "777"})
        with patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": "bb" * 32}):
            resp = await ws.api_voice_clone_approve(r)
        self.assertEqual(resp.status, 200)
        body = json.loads(resp.body)
        self.assertEqual(body["voice"]["speaker_id"], f"clone:{uid}")
        self.assertEqual(body["voice"]["guild_id"], 777)
        self.assertEqual((await self.db.get_guild_user_settings(777, uid))["speaker_id"], f"clone:{uid}")

    async def test_agent_voice_clone_deploy_uses_docker_helper_without_docker_cli(self):
        import importlib.util

        compose_yaml = Path("worker/voice_clone_engine/docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("name: ttsbot-voice-clone", compose_yaml)
        self.assertIn("env_file:", compose_yaml)
        self.assertIn("required: false", compose_yaml)

        work_dir = os.path.join(self.tmpdir, "worker_work")
        os.makedirs(work_dir, exist_ok=True)
        agent_path = Path("src/web/static/agent.py").resolve()
        spec = importlib.util.spec_from_file_location("tts_test_agent_mod", str(agent_path))
        assert spec is not None and spec.loader is not None
        agent_mod = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, {"WORK_DIR": work_dir, "NODE_ID": "test-gpu-node", "MASTER_URL": "http://127.0.0.1:8080"}):
            spec.loader.exec_module(agent_mod)

        # プロジェクト名が既存エンジンと衝突しないこと
        self.assertEqual(
            agent_mod.docker_api.get_compose_project_name("voice_clone_engine/docker-compose.yml"),
            "ttsbot-voice-clone",
        )
        self.assertEqual(
            agent_mod.docker_api.get_compose_project_name("docker-compose.worker.yml"),
            "ttsbot-worker-engines",
        )

        # docker CLI が無くてもヘルパー経由でデプロイ・停止・ログ取得が成功すること
        wa = object.__new__(agent_mod.WorkerAgent)
        wa.node_id = "test-gpu-node"
        wa.specs = {"gpu": True, "gpu_name": "NVIDIA GeForce RTX 3090", "gpu_vram_mb": 24576}
        wa._vc_deploy_lock = asyncio.Lock()
        wa._vc_deploy_state = {"state": "idle", "message": "", "error": "", "logs": []}

        bundle_payload = {
            "files": {
                fname: {"content": f"# {fname}\n"}
                for fname in agent_mod.VOICE_CLONE_ALLOWED_BUNDLE_FILES
            }
        }
        fake_sess = _FakeSession(get_resp=_FakeResp(200, bundle_payload))
        wa.get_session = AsyncMock(return_value=fake_sess)

        with patch.object(agent_mod, "resolve_work_dir", return_value=work_dir), \
             patch.object(agent_mod.shutil, "which", return_value=None), \
             patch.object(agent_mod.docker_api, "is_available", return_value=True), \
             patch.object(agent_mod.docker_api, "run_compose_via_helper", return_value=(0, "built ok\nmy-secret-val\n")) as mock_helper, \
             patch.object(agent_mod.docker_api, "get_container_logs", return_value="ready\n") as mock_logs, \
             patch.object(agent_mod.docker_api, "stop_container", return_value=(204, "")) as mock_stop, \
             patch.object(agent_mod.docker_api, "request", return_value=(204, "")) as mock_req, \
             patch.object(agent_mod, "is_container_running", return_value=True), \
             patch.object(agent_mod, "engine_request", new=AsyncMock(return_value=(200, b'{"status":"ok","device":"cuda"}'))):
            dep_res = await wa.deploy_voice_clone_engine(engine_secret="my-secret-val", vram_fraction=0.4)
            self.assertTrue(dep_res["success"])
            self.assertEqual(dep_res["state"], "running")
            # Docker Hub pull モード (既定): pull 成功後のみ up -d --no-build --force-recreate の 2 段階実行
            self.assertEqual(mock_helper.call_count, 2)
            self.assertEqual(mock_helper.call_args_list[0].args[1], "voice_clone_engine/docker-compose.yml")
            self.assertEqual(mock_helper.call_args_list[0].args[2], ["pull"])
            self.assertEqual(mock_helper.call_args_list[1].args[1], "voice_clone_engine/docker-compose.yml")
            self.assertEqual(mock_helper.call_args_list[1].args[2], ["up", "-d", "--no-build", "--force-recreate"])

            # .env が 0600 で作成され、シークレットは .env に書かず extra_env で渡し、ログにも漏れていないこと
            env_file = Path(work_dir) / "voice_clone_engine" / ".env"
            self.assertTrue(env_file.is_file())
            self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
            env_text = env_file.read_text(encoding="utf-8")
            self.assertNotIn("VOICE_CLONE_ENGINE_SECRET", env_text)
            self.assertNotIn("my-secret-val", env_text)
            for hcall in mock_helper.call_args_list:
                passed_env = hcall.args[5] if len(hcall.args) > 5 else hcall.kwargs.get("extra_env")
                self.assertEqual(passed_env, {"VOICE_CLONE_ENGINE_SECRET": "my-secret-val"})
            joined_logs = "\n".join(wa._vc_deploy_state.get("logs", []))
            self.assertNotIn("my-secret-val", joined_logs)

            # #8(a): デフォルト GC (2時間猶予) で実行中 15 分経過の他エンジンヘルパーを誤削除しないこと
            import time as _t
            deleted_ids = []
            def _fake_gc_req(method, path, body=None, timeout=30):
                if method == "GET" and path.startswith("/containers/json"):
                    return 200, [
                        {"Id": "run15m", "Names": ["/tts-compose-helper-1"], "State": "running", "Created": _t.time() - 900},
                        {"Id": "exited1", "Names": ["/tts-compose-helper-2"], "State": "exited", "Created": _t.time() - 10},
                    ]
                if method == "DELETE":
                    deleted_ids.append(path)
                    return 204, ""
                return 200, {}
            mock_req.side_effect = _fake_gc_req
            gc_removed = agent_mod.docker_api.cleanup_stale_compose_helpers()
            self.assertEqual(gc_removed, 1)
            self.assertTrue(any("exited1" in d for d in deleted_ids))
            self.assertFalse(any("run15m" in d for d in deleted_ids))
            mock_req.side_effect = None
            mock_req.reset_mock()
            mock_req.return_value = (204, "")

            # get_voice_clone_status が agent_version と vram_gb を返し、include_logs=True で docker_api.get_container_logs を使うこと
            st_idle = await wa.get_voice_clone_status(include_logs=False)
            self.assertEqual(st_idle["agent_version"], AGENT_VERSION)
            self.assertEqual(st_idle["specs"]["vram_gb"], 24.0)
            self.assertTrue(st_idle["health"]["available"])
            mock_logs.assert_not_called()

            st_res = await wa.get_voice_clone_status(include_logs=True)
            self.assertEqual(st_res["agent_version"], AGENT_VERSION)
            mock_logs.assert_called_once()

            # #1 + B-2: engine_secret 未指定は WORKER_TOKEN へフォールバックせず失敗すること
            with patch.object(agent_mod, "WORKER_TOKEN", "should-not-use"):
                no_sec_res = await wa.deploy_voice_clone_engine(engine_secret="", vram_fraction=0.4)
            self.assertFalse(no_sec_res["success"])
            self.assertEqual(no_sec_res["state"], "error")

            # stop_voice_clone_engine が docker_api 経由で停止・削除すること
            stop_res = await wa.stop_voice_clone_engine()
            self.assertTrue(stop_res["success"])
            mock_stop.assert_called_once()
            mock_req.assert_called_once()

    async def test_fetch_worker_vc_status_marks_old_31516_needs_update(self):
        ws = object.__new__(WebServer)
        ws.config = self.config
        ws.db = self.db

        class _RoutingSession:
            def __init__(self, routes):
                self._routes = routes

            def get(self, url, **kwargs):
                for key, resp in self._routes.items():
                    if url.endswith(key):
                        return resp
                return _FakeResp(404, {})

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        # 1) 旧 3.15.16: /voice_clone/status が 200 (agent_version なし), /health が 3.15.16
        old_sess = _RoutingSession({
            "/voice_clone/status": _FakeResp(200, {"running": False, "deploy": {"state": "error"}}),
            "/health": _FakeResp(200, {"status": "ok", "agent_version": "3.15.16"}),
        })
        with patch("src.web.server.aiohttp.ClientSession", return_value=old_sess):
            info_old = await ws._fetch_worker_vc_status({
                "node_id": "old_gpu",
                "node_name": "RTX3090",
                "ip": "192.168.11.200",
                "agent_port": 50030,
                "specs": {"gpu": True, "gpu_name": "NVIDIA GeForce RTX 3090", "gpu_vram_mb": 24576},
            })
        self.assertTrue(info_old["online"])
        self.assertEqual(info_old["agent_version"], "3.15.16")
        self.assertEqual(info_old["vram_gb"], 24.0)
        self.assertFalse(info_old["supports_voice_clone_deploy"])

        # 2) 新 3.15.17+: /voice_clone/status が agent_version と specs.vram_gb を返す
        new_sess = _RoutingSession({
            "/voice_clone/status": _FakeResp(200, {
                "agent_version": AGENT_VERSION,
                "running": False,
                "deploy": {"state": "idle"},
                "specs": {"has_gpu": True, "gpu_name": "RTX 3090", "vram_gb": 24.0},
            }),
        })
        with patch("src.web.server.aiohttp.ClientSession", return_value=new_sess):
            info_new = await ws._fetch_worker_vc_status({
                "node_id": "new_gpu",
                "node_name": "RTX3090",
                "ip": "192.168.11.200",
                "agent_port": 50030,
                "specs": {},
            })
        self.assertTrue(info_new["online"])
        self.assertEqual(info_new["agent_version"], AGENT_VERSION)
        self.assertEqual(info_new["vram_gb"], 24.0)
        self.assertTrue(info_new["supports_voice_clone_deploy"])

        # UI に CPU 対象外・推奨・VRAM 注意バッジが含まれること
        js = Path("src/web/static/app.js").read_text(encoding="utf-8")
        self.assertIn("GPU必須（CPU混在モードで可）", js)
        self.assertIn("🚀 CPUデプロイ", js)
        self.assertIn('computeSel.addEventListener("change"', js)
        self.assertIn("⭐ 推奨", js)
        self.assertIn("⚠️ VRAM/世代注意", js)

    async def test_vram_fraction_auto_scales_by_gpu_vram_and_allows_override(self):
        self.assertEqual(WebServer._resolve_voice_clone_vram_fraction(24.0), 0.33)
        self.assertEqual(WebServer._resolve_voice_clone_vram_fraction(16.0), 0.50)
        self.assertEqual(WebServer._resolve_voice_clone_vram_fraction(11.0), 0.72)
        self.assertEqual(WebServer._resolve_voice_clone_vram_fraction(8.0), 0.85)
        self.assertEqual(WebServer._resolve_voice_clone_vram_fraction(0.0), 0.33)
        self.assertEqual(WebServer._resolve_voice_clone_vram_fraction(11.0, 0.8), 0.8)
        self.assertEqual(WebServer._resolve_voice_clone_vram_fraction(11.0, 1.5), 0.9)
        self.assertEqual(WebServer._resolve_voice_clone_vram_fraction(11.0, 0.01), 0.1)

        ws = object.__new__(WebServer)
        ws.config = self.config
        ws.db = self.db
        ws.cluster_workers = {
            "worker_1080": {
                "node_id": "worker_1080",
                "node_name": "GTX1080Ti",
                "ip": "192.168.11.207",
                "agent_port": 50030,
                "specs": {"gpu": True, "gpu_name": "NVIDIA GeForce GTX 1080 Ti", "gpu_vram_mb": 11264, "agent_version": AGENT_VERSION},
            }
        }
        ws._require_admin = AsyncMock(return_value={"user_id": 1, "is_admin": True})

        def _req(body):
            r = MagicMock(spec=web.Request)
            r.json = AsyncMock(return_value=body)
            return r

        with patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": "cc" * 32}):
            # 1) 未指定 -> 11GB なので 0.72 自動選択
            sess_auto = _FakeSession(post_resp=_FakeResp(202, {"success": True, "state": "downloading", "port": 50041}))
            with patch("src.web.server.aiohttp.ClientSession", return_value=sess_auto):
                resp = await ws.api_admin_voice_clone_deploy(_req({"node_id": "worker_1080"}))
            self.assertEqual(resp.status, 202)
            self.assertEqual(json.loads(resp.body)["vram_fraction"], 0.72)
            self.assertEqual(sess_auto.calls[0][2]["json"]["vram_fraction"], 0.72)

            # 2) 明示指定 0.65 -> そのまま優先
            sess_ov = _FakeSession(post_resp=_FakeResp(202, {"success": True, "state": "downloading", "port": 50041}))
            with patch("src.web.server.aiohttp.ClientSession", return_value=sess_ov):
                resp2 = await ws.api_admin_voice_clone_deploy(_req({"node_id": "worker_1080", "vram_fraction": 0.65}))
            self.assertEqual(resp2.status, 202)
            self.assertEqual(json.loads(resp2.body)["vram_fraction"], 0.65)
            self.assertEqual(sess_ov.calls[0][2]["json"]["vram_fraction"], 0.65)

        js = Path("src/web/static/app.js").read_text(encoding="utf-8")
        self.assertIn("VRAM自動 (", js)
        self.assertIn("VRAM 72%", js)
        marker = "本人限定マイボイスクローン & 管理者通報管理"
        tail = js[js.index(marker):]
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "alert(", "confirm(", "prompt("):
            self.assertNotIn(forbidden, tail)

    async def test_mixed_compute_mode_uses_gpu_when_available(self):
        ws = object.__new__(WebServer)
        ws.config = self.config
        ws.db = self.db
        ws.cluster_workers = {
            nid: {"node_id": nid, "node_name": nid, "ip": ip, "agent_port": 50030,
                  "specs": {**specs, "agent_version": AGENT_VERSION}}
            for nid, ip, specs in (
                ("w_rtx", "192.168.1.51", {"gpu": True, "gpu_name": "NVIDIA GeForce RTX 3090", "vram_gb": 24}),
                ("w_gtx", "192.168.1.52", {"gpu": True, "gpu_name": "NVIDIA GeForce GTX 1080 Ti", "vram_gb": 11}),
                ("w_cpu", "192.168.1.53", {"gpu": False}),
                ("w_unknown", "192.168.1.54", {}),
            )
        }
        ws._require_admin = AsyncMock(return_value={"user_id": 1, "is_admin": True})
        live = {"w_unknown": {"has_gpu": True, "gpu_name": "NVIDIA GeForce RTX 4070", "vram_gb": 12}}
        ws._fetch_worker_vc_status = AsyncMock(side_effect=lambda w: live.get(w["node_id"], {"has_gpu": False}))

        async def _deploy(node_id, mode):
            r = MagicMock(spec=web.Request)
            r.json = AsyncMock(return_value={"node_id": node_id, "compute_mode": mode})
            sess = _FakeSession(post_resp=_FakeResp(202, {"success": True, "state": "downloading", "port": 50041}))
            with patch("src.web.server.aiohttp.ClientSession", return_value=sess):
                resp = await ws.api_admin_voice_clone_deploy(r)
            self.assertEqual(resp.status, 202)
            sent = sess.calls[0][2]["json"]
            self.assertEqual(json.loads(resp.body)["compute_mode"], sent["compute_mode"])
            return sent["compute_mode"], str(sent["image_ref"]).split(":")[-1].rsplit("-v", 1)[0]

        with patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": "cc" * 32}):
            # 混在モード: GPU があれば世代に合うエンジンを GPU で、なければ CPU で動かす
            self.assertEqual(await _deploy("w_rtx", "mixed"), ("gpu", "irodori-cu128"))
            self.assertEqual(await _deploy("w_gtx", "mixed"), ("gpu", "irodori-cu126"))
            self.assertEqual(await _deploy("w_cpu", "mixed"), ("cpu", "irodori-cpu"))
            # 登録情報に GPU の有無がなければ、Agent の現在の状態で判定する
            self.assertEqual(await _deploy("w_unknown", "mixed"), ("gpu", "irodori-cu128"))
            # 既定の GPU モードは変わらない
            self.assertEqual(await _deploy("w_rtx", "gpu"), ("gpu", "irodori-cu128"))

        html = Path("src/web/templates/index.html").read_text(encoding="utf-8")
        self.assertIn('<option value="mixed">CPU混在モード</option>', html)
        js = Path("src/web/static/app.js").read_text(encoding="utf-8")
        self.assertIn('selectedComputeMode === "mixed"', js)
        self.assertIn('const effComputeMode = w.has_gpu ? "gpu" : "cpu";', js)

    async def test_dual_ai_audit_web_and_security_fixes(self):
        # 1. A-1: 非管理者の PATCH /api/modal/workers/{id} で is_admin_worker が偽装されないこと
        ws = object.__new__(WebServer)
        ws.config = self.config
        ws.db = self.db
        ws.cache_manager = None
        ws.tts_manager = None
        ws.modal_deployer = MagicMock()
        ws.modal_deployer.get_worker_lock = lambda _wid: asyncio.Lock()
        ws._modal_jobs = {}
        ws._MODAL_BUSY_MESSAGE = "busy"
        ws._get_modal_worker_with_auth = AsyncMock(return_value=(
            {"worker_id": "mw_1234567890ab", "engines": ["voicevox"], "gpu_type": "T4", "scaledown_seconds": 90, "max_containers": 1, "status": "stopped"},
            None,
            {"user_id": 999},  # truthy な user dict
        ))
        ws._is_admin_user = AsyncMock(return_value=False)
        ws._validate_modal_worker_payload = lambda body, is_create=False: ({"label": "new"}, None)
        ws._unregister_modal_worker_record = MagicMock()
        ws._register_modal_worker_record = MagicMock()
        ws.db.update_modal_worker = AsyncMock()
        ws.db.get_modal_worker = AsyncMock(return_value={"worker_id": "mw_1234567890ab", "is_admin_worker": False, "engines": ["voicevox"], "gpu_type": "T4", "scaledown_seconds": 90, "max_containers": 1, "status": "stopped"})
        r_patch = MagicMock(spec=web.Request)
        r_patch.match_info = {"worker_id": "mw_1234567890ab"}
        r_patch.json = AsyncMock(return_value={"label": "new", "is_admin_worker": True})
        resp_patch = await ws.api_modal_workers_update(r_patch)
        self.assertEqual(resp_patch.status, 200)
        self.assertNotIn("is_admin_worker", ws.db.update_modal_worker.call_args.args[1])

        # 2. A-2: WAN 境界防御の例外リストに /api/worker/voice_clone/bundle が含まれること
        srv_src = Path("src/web/server.py").read_text(encoding="utf-8")
        self.assertIn('"/api/worker/voice_clone/bundle"', srv_src)
        self.assertIn("http://192.168.11.200:50042", Path("src/web/templates/index.html").read_text(encoding="utf-8"))

        # 3. #2: consent 二重呼出が 409 を返し既存 DEK を壊さないこと + #4 カスタム data_dir でも有効
        with patch.dict(os.environ, {}, clear=True):
            provision_local_kek(self.data_dir)
            ws._require_auth = lambda req: {"user_id": 88881}
            r_c1 = MagicMock(spec=web.Request)
            r_c1.json = AsyncMock(return_value={"auto_collect_enabled": True})
            resp_c1 = await ws.api_voice_clone_consent(r_c1)
            self.assertEqual(resp_c1.status, 200)
            dek_before = (await self.db.get_voice_clone_profile(88881))["wrapped_dek"]
            resp_c2 = await ws.api_voice_clone_consent(r_c1)
            self.assertEqual(resp_c2.status, 409)
            dek_after = (await self.db.get_voice_clone_profile(88881))["wrapped_dek"]
            self.assertEqual(dek_before, dek_after)

        # 4. #1+B-2: _ensure_voice_clone_engine_secret が専用シークレットを自動発行すること
        self.config.voice_clone_engine_secret = ""
        self.config.worker_shared_secret = "cluster-token-should-not-leak"
        gen_sec = await ws._ensure_voice_clone_engine_secret()
        self.assertTrue(len(gen_sec) >= 32)
        self.assertNotEqual(gen_sec, "cluster-token-should-not-leak")

        # 5. #6 (B-4): 別 URL 稼働中の deploy は既存 URL を上書きせず url_switch_pending=True
        ws._require_admin = AsyncMock(return_value={"user_id": 1, "is_admin": True})
        ws.cluster_workers = {
            "w2": {"node_id": "w2", "node_name": "GPU2", "ip": "192.168.11.201", "agent_port": 50030, "specs": {"gpu": True, "gpu_vram_mb": 24576, "agent_version": AGENT_VERSION}},
        }
        self.config.voice_clone_engine_url = "http://192.168.11.200:50041"
        r_dep = MagicMock(spec=web.Request)
        r_dep.json = AsyncMock(return_value={"node_id": "w2", "auto_configure_url": True})
        with patch("src.web.server.aiohttp.ClientSession", return_value=_FakeSession(post_resp=_FakeResp(202, {"success": True}))):
            resp_dep = await ws.api_admin_voice_clone_deploy(r_dep)
        self.assertEqual(resp_dep.status, 202)
        dep_body = json.loads(resp_dep.body)
        self.assertTrue(dep_body["url_switch_pending"])
        self.assertEqual(self.config.voice_clone_engine_url, "http://192.168.11.200:50041")

        # 6. #E3: tab-btn-voice-clone の重複 bindClick が削除されていること & #E2 setTimeout 化
        js = Path("src/web/static/app.js").read_text(encoding="utf-8")
        self.assertNotIn('bindClick("tab-btn-voice-clone", loadAdminVoiceCloneOverview);', js)
        self.assertIn("starting_slow", js)
        self.assertIn("vcOverviewInFlight", js)
        self.assertIn("🔗 接続先を切替", js)
