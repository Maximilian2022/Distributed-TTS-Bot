"""2026-12-29 全体実物監査で検出した全件修正の回帰テスト"""

import asyncio
import gzip
import json
import os
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiosqlite
from aiohttp import web

from src.cloud.modal_app_template import MODAL_APP_TEMPLATE_VERSION, build_modal_deploy_bundle
from src.cloud.modal_deployer import ModalDeployer, sanitize_modal_output
from src.config import TTSNodeConfig
from src.database import Database, SQLitePool
from src.resource_manager import LocalEngineResourceManager
from src.tts.coeiroink_tts import CoeiroinkTTSClient, build_coeiroink_warmup_payload
from src.tts.modal_node import ModalServerlessNode
from src.tts.node_pool import TTSNode, TTSNodePool, pool_has_ready_node
from src.tts.voicevox_tts import VoicevoxTTSClient
from src.utils.latency_profiler import EngineLatencyProfiler
from src.utils.log_handler import compress_archive_worker
from src.web.server import WebServer


def _modal_rec(**overrides):
    rec = {
        "worker_id": "mw_audit001",
        "discord_user_id": 123456789012345678,
        "owner_name": "AuditUser",
        "label": "AuditModal",
        "is_admin_worker": True,
        "app_name": "ttsbot-modal-audit001",
        "volume_name": "ttsbot-ci-audit001",
        "endpoint_url": "https://ws--ttsbot-modal-audit001-ttsbotmodalnode-api.us-east.modal.run",
        "proxy_key": "wk-testkey123",
        "proxy_secret": "ws-testsec123",
        "engines": ["voicevox", "coeiroink"],
        "synced_models": ["amitaro-10.0"],
        "deployed_models": ["amitaro-10.0"],
        "gpu_type": "T4",
        "scaledown_seconds": 90,
        "max_containers": 1,
        "routing_mode": "primary_gpu",
        "monthly_budget_usd": 28.0,
        "auto_resume_monthly": True,
        "allow_background": False,
        "enabled": True,
        "status": "deployed",
    }
    rec.update(overrides)
    return rec


class TestFullAuditFixes(unittest.IsolatedAsyncioTestCase):
    def test_modal_pack_key_no_type_error_with_mixed_gpus(self):
        pool = TTSNodePool("voicevox", [])
        local_gpu = TTSNode(
            TTSNodeConfig(id="home_gpu_1", url="http://127.0.0.1:50021", priority=10, max_concurrent=2, enabled=True),
            specs={"gpu": True, "gpu_name": "RTX 3090", "vram_mb": 24576, "engine_running": True},
        )
        local_gpu_2 = TTSNode(
            TTSNodeConfig(id="home_gpu_2", url="http://127.0.0.1:50022", priority=10, max_concurrent=2, enabled=True),
            specs={"gpu": True, "gpu_name": "RTX 3090", "vram_mb": 24576, "engine_running": True},
        )
        primary_modal = ModalServerlessNode(_modal_rec(routing_mode="primary_gpu", priority=10))
        primary_modal._warm_until_monotonic = float("inf")
        burst_modal = ModalServerlessNode(_modal_rec(worker_id="mw_burst", routing_mode="burst_only"))
        burst_modal._warm_until_monotonic = float("inf")

        pool.nodes = [burst_modal, primary_modal, local_gpu, local_gpu_2]
        # 短文・長文どちらでも TypeError が発生せず、自宅 GPU -> primary_gpu Modal -> burst_only Modal の順になること
        for text_len, is_longest in ((4, False), (25, True)):
            ordered = pool._order_available_nodes(pool.nodes, text_len=text_len, is_longest_chunk=is_longest)
            self.assertEqual([n.id for n in ordered[:2]], ["home_gpu_1", "home_gpu_2"])
            self.assertEqual(ordered[2].id, primary_modal.id)
            self.assertEqual(ordered[3].id, burst_modal.id)

    def test_primary_gpu_modal_outranks_cpu_ram(self):
        pool = TTSNodePool("coeiroink", [])
        cpu_ram = TTSNode(
            TTSNodeConfig(id="cpu_ram", url="http://127.0.0.1:50031", priority=10, max_concurrent=1, enabled=True),
            specs={"gpu": False, "ram_models": ["amitaro-10.0"], "is_ramdisk": True, "engine_running": True},
        )
        primary_modal = ModalServerlessNode(_modal_rec(routing_mode="primary_gpu"))
        primary_modal._warm_until_monotonic = float("inf")
        pool.nodes = [cpu_ram, primary_modal]
        ordered = pool._order_available_nodes(pool.nodes, text_len=10, model_name="amitaro-10.0")
        self.assertEqual(ordered[0].id, primary_modal.id)

    def test_sanitize_modal_output_no_truncate(self):
        big_json = json.dumps([{"filename": f"model-{i:04d}"} for i in range(600)])
        self.assertGreater(len(big_json), 10000)
        untruncated = sanitize_modal_output(big_json, max_bytes=None)
        self.assertEqual(json.loads(untruncated)[0]["filename"], "model-0000")
        truncated = sanitize_modal_output(big_json)
        self.assertTrue(truncated.startswith("...(先頭省略)..."))

    async def test_run_modal_cli_truncate_false_preserves_large_json(self):
        deployer = ModalDeployer()
        big_json = json.dumps([{"filename": f"m-{i:04d}"} for i in range(600)]).encode("utf-8")

        fake_proc = MagicMock()
        fake_proc.returncode = 0
        fake_proc.communicate = AsyncMock(return_value=(big_json, b""))

        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=fake_proc)):
            rc, out = await deployer._run_modal_cli(
                ["volume", "ls", "test-vol", "/", "--json"],
                "ak-12345678",
                "as-12345678",
            )
        self.assertEqual(rc, 0)
        parsed = json.loads(out)
        self.assertEqual(len(parsed), 600)

    def test_require_login_user_allows_password_admin_uid_zero(self):
        ws = WebServer.__new__(WebServer)
        ws.auth = SimpleNamespace(get_current_user=lambda _req: {"user_id": 0, "is_admin": True, "username": "Admin"})
        user = ws._require_login_user(MagicMock())
        self.assertEqual(user["user_id"], 0)
        ws.auth = SimpleNamespace(get_current_user=lambda _req: None)
        with self.assertRaises(web.HTTPUnauthorized):
            ws._require_login_user(MagicMock())

    async def test_get_guild_and_perms_returns_503_when_bot_is_none(self):
        ws = WebServer.__new__(WebServer)
        ws.bot = None
        ws.bot_pool = None
        ws.auth = SimpleNamespace(get_current_user=lambda _req: {"user_id": 12345, "is_admin": False})
        with self.assertRaises(web.HTTPServiceUnavailable):
            await ws._get_guild_and_perms(MagicMock(), "123456789012345678")

    async def test_sqlite_pool_resets_row_factory(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "pool_test.db")
            pool = SQLitePool(db_path, max_connections=1)
            try:
                async with pool.acquire() as conn:
                    conn.row_factory = aiosqlite.Row
                    await conn.execute("CREATE TABLE t (x INTEGER)")
                    await conn.execute("INSERT INTO t VALUES (42)")
                    await conn.commit()
                async with pool.acquire() as conn:
                    self.assertIsNone(conn.row_factory)
                    async with conn.execute("SELECT x FROM t") as cur:
                        row = await cur.fetchone()
                    self.assertIsInstance(row, tuple)
                    self.assertEqual(row[0], 42)
            finally:
                await pool.close()

    def test_latency_profiler_uses_engine_name_for_modal_and_ws(self):
        profiler = EngineLatencyProfiler()
        modal_node = ModalServerlessNode(_modal_rec())
        modal_node._warm_until_monotonic = float("inf")
        prof = profiler.get_or_create(modal_node, engine_name="voicevox")
        for _ in range(5):
            prof.record(10, 123.0, live=True)
        est = profiler.estimate_synthesis_ms("voicevox", 10, candidate_nodes=[modal_node])
        self.assertLess(est, 500.0)
        self.assertNotIn((modal_node.id, "LOCALENGINE"), profiler._profiles)
        max_c = profiler.get_dynamic_max_chars("voicevox", candidate_nodes=[modal_node])
        self.assertGreaterEqual(max_c, 8)
        self.assertNotIn((modal_node.id, "LOCALENGINE"), profiler._profiles)

    def test_pool_has_ready_node_respects_engine_and_model(self):
        pool = TTSNodePool("coeiroink", [])
        modal_node = ModalServerlessNode(_modal_rec(synced_models=["amitaro-10.0"], deployed_models=["amitaro-10.0"]))
        modal_node._warm_until_monotonic = float("inf")
        pool.nodes = [modal_node]
        self.assertTrue(pool_has_ready_node(pool, engine="coeiroink", model_name="amitaro-10.0"))
        self.assertFalse(pool_has_ready_node(pool, engine="coeiroink", model_name="nonexistent-1.0"))
        modal_node.mark_engine_failed("coeiroink", "test")
        self.assertFalse(pool_has_ready_node(pool, engine="coeiroink", model_name="amitaro-10.0"))

    async def test_restart_all_active_engines_ignores_stopped_local_container(self):
        rm = LocalEngineResourceManager.__new__(LocalEngineResourceManager)
        rm._is_standby = False
        rm.is_engine_running = AsyncMock(return_value=True)
        rm.get_container_status = AsyncMock(return_value="exited")
        rm.restart_engine = AsyncMock()
        await rm.restart_all_active_engines(reason="Memory Guard Reset")
        rm.restart_engine.assert_not_called()

    async def test_prosody_query_excludes_other_guild_exclusive_node(self):
        vv_pool = TTSNodePool("voicevox", [])
        excl = TTSNode(
            TTSNodeConfig(id="excl", url="http://10.0.0.9:50021", priority=1, enabled=True),
            specs={"gpu": True, "engine_running": True},
        )
        excl.exclusive_guild_id = "999999999999999999"
        vv_pool.nodes = [excl]
        vv_client = VoicevoxTTSClient(base_url="", node_pool=vv_pool)
        self.assertIsNone(vv_client._resolve_query_target_url(guild_id="111111111111111111"))
        self.assertEqual(vv_client._resolve_query_target_url(guild_id="999999999999999999"), "http://10.0.0.9:50021")

        ci_pool = TTSNodePool("coeiroink", [])
        ci_excl = TTSNode(
            TTSNodeConfig(id="ci_excl", url="http://10.0.0.9:50031", priority=1, enabled=True),
            specs={"gpu": True, "engine_running": True},
        )
        ci_excl.exclusive_guild_id = "999999999999999999"
        ci_pool.nodes = [ci_excl]
        ci_client = CoeiroinkTTSClient(base_url="", node_pool=ci_pool)
        self.assertIsNone(await ci_client.fetch_estimate_prosody("テスト", guild_id="111111111111111111"))

    def test_build_coeiroink_warmup_payload_strips_ci_prefix(self):
        p = build_coeiroink_warmup_payload("ci_3c37646f-3881-5374-2a83-149267990abc_0")
        self.assertIsNotNone(p)
        self.assertEqual(p["speakerUuid"], "3c37646f-3881-5374-2a83-149267990abc")
        self.assertEqual(p["styleId"], 0)

    def test_modal_app_template_has_safety_guards(self):
        bundle = build_modal_deploy_bundle(
            app_name="ttsbot-modal-test01",
            volume_name="ttsbot-ci-test01",
            engines=["voicevox", "coeiroink"],
        )
        app_py = bundle["modal_app.py"]
        self.assertEqual(MODAL_APP_TEMPLATE_VERSION, "2026.12.29.1")
        self.assertIn("_nvme_in_progress", app_py)
        self.assertIn("inactive_file", app_py)
        self.assertIn("except httpx.HTTPError", app_py)
        self.assertIn("X-Unsupported-Style", app_py)
        self.assertIn("_warmup_coeiroink", app_py)
        self.assertIn("with open(", app_py)
        self.assertIn("await client.aclose()", app_py)
        compile(app_py, "modal_app.py", "exec")

    async def test_api_ha_db_snapshot_slims_and_returns_304_on_metrics_only_change(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "bot.db")
            con = sqlite3.connect(db_path)
            con.execute("CREATE TABLE guild_settings (guild_id INTEGER PRIMARY KEY, val TEXT)")
            con.execute("INSERT INTO guild_settings VALUES (1, 'hello')")
            con.execute("CREATE TABLE metrics_history (id INTEGER PRIMARY KEY, data_json TEXT)")
            con.execute("INSERT INTO metrics_history VALUES (1, ?)", ("x" * 200000,))
            con.execute("CREATE TABLE cache_metadata (cache_key TEXT PRIMARY KEY, text TEXT)")
            con.execute("INSERT INTO cache_metadata VALUES ('k1', ?)", ("y" * 200000,))
            con.commit()
            con.close()

            ws = WebServer.__new__(WebServer)
            ws.config = SimpleNamespace(db_path=db_path)
            ws._is_ha_authorized = AsyncMock(return_value=(True, "ok"))
            ws._ha_snapshot_lock = asyncio.Lock()
            ws._ha_snapshot_cache = {}
            ws.ha_revoked_nodes = set()
            ws.ha_slaves = {}

            req1 = MagicMock()
            req1.headers = {}
            req1.remote = "127.0.0.1"
            resp1 = await ws.api_ha_db_snapshot(req1)
            self.assertEqual(resp1.status, 200)
            etag = resp1.headers["ETag"]
            raw = gzip.decompress(resp1.body)
            self.assertTrue(raw.startswith(b"SQLite format 3\x00"))
            self.assertLess(len(raw), 50000)  # 400KB のログテーブルが除外されている

            # metrics_history だけ追記してキャッシュ TTL を切っても 304 になること
            con = sqlite3.connect(db_path)
            con.execute("INSERT INTO metrics_history VALUES (2, ?)", ("z" * 50000,))
            con.commit()
            con.close()
            ws._ha_snapshot_cache["checked_at"] = 0.0

            req2 = MagicMock()
            req2.headers = {"If-None-Match": etag}
            req2.remote = "127.0.0.1"
            resp2 = await ws.api_ha_db_snapshot(req2)
            self.assertEqual(resp2.status, 304)

    async def test_api_worker_nodes_excludes_modal(self):
        ws = WebServer.__new__(WebServer)
        ws.auth = SimpleNamespace(get_current_user=lambda _req: {"user_id": 1, "is_admin": True})
        ws._worker_settings = AsyncMock(return_value={})
        ws.cluster_workers = {}
        modal_node = ModalServerlessNode(_modal_rec())
        http_node = TTSNode(TTSNodeConfig(id="home_vv", url="http://192.168.1.20:50021", priority=1, enabled=True))
        vv_pool = TTSNodePool("voicevox", [])
        vv_pool.nodes = [http_node, modal_node]
        empty_pool = TTSNodePool("sharevox", [])
        ws.tts_manager = SimpleNamespace(voicevox_pool=vv_pool, sharevox_pool=empty_pool, coeiroink_pool=empty_pool)
        resp = await ws.api_worker_nodes(MagicMock())
        data = json.loads(resp.body)
        ids = [n["id"] for n in data["pools"]["voicevox"]]
        self.assertEqual(ids, ["home_vv"])

    async def test_csrf_blocks_cross_origin_even_on_lan(self):
        ws = WebServer.__new__(WebServer)
        ws.config = SimpleNamespace(web_dashboard_url="https://tts.example.com")
        ws._is_wan_request = lambda _req: False
        ws._get_client_ip = lambda _req: "192.168.11.10"
        ws.auth = SimpleNamespace(get_current_user=lambda _req: {"user_id": 1, "is_admin": True})
        ws._extract_worker_token = lambda _req: ""
        ws._rate_limits = {}
        ws._rate_limit_cleanup_counter = 0

        req_bad = MagicMock()
        req_bad.path = "/api/settings"
        req_bad.method = "POST"
        req_bad.host = "192.168.11.245:8088"
        req_bad.headers = {"Origin": "https://evil.example.org"}
        called = False

        async def _handler(_req):
            nonlocal called
            called = True
            return web.json_response({"ok": True})

        resp_bad = await ws._security_and_rate_limit_middleware(req_bad, _handler)
        self.assertEqual(resp_bad.status, 403)
        self.assertFalse(called)

        req_ok = MagicMock()
        req_ok.path = "/api/settings"
        req_ok.method = "POST"
        req_ok.host = "192.168.11.245:8088"
        req_ok.headers = {}
        resp_ok = await ws._security_and_rate_limit_middleware(req_ok, _handler)
        self.assertEqual(resp_ok.status, 200)
        self.assertTrue(called)

    def test_log_handler_cleans_nested_zst(self):
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td)
            worker_dir = log_dir / "workers" / "w1"
            worker_dir.mkdir(parents=True)
            old_zst = worker_dir / "agent-20250101_000000.log.zst"
            old_zst.write_bytes(b"z" * 2048)
            archive = log_dir / "bot-archive.log"
            archive.write_text("hello log line\n" * 200, encoding="utf-8")
            compress_archive_worker(archive, max_archives=10, dir_max_bytes=1024)
            self.assertFalse(old_zst.exists())

    def test_frontend_fixed_syntax_and_no_duplicate_batch_import(self):
        html = Path("src/web/templates/index.html").read_text(encoding="utf-8")
        self.assertNotIn("windolocation", html)
        self.assertIn("new URL(window.location.href)", html)
        self.assertIn('id="log-auto-refresh-check"', html)
        app_js = Path("src/web/static/app.js").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"function\s+openDictBatchImportModal\s*\(", app_js)), 1)
        self.assertEqual(len(re.findall(r"function\s+executeDictBatchImport\s*\(", app_js)), 1)
        self.assertNotIn("worker-log-auto-refresh-check", app_js)
        self.assertIn("_modalForceDeleteIds", app_js)
        self.assertIn("is_admin_worker", app_js)


if __name__ == "__main__":
    unittest.main()
