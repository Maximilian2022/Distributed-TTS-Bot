"""エンジン更新中の未保有スタイル / ワーカーログの重複保存 / COEIROINK の起動待ちの回帰テスト"""
import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from src.config import TTSNodeConfig
from src.resource_manager import LocalEngineResourceManager
from src.tts import node_pool as np_mod
from src.tts.base import TTSError
from src.tts.node_pool import TTSNodePool
from src.tts.sharevox_tts import SharevoxTTSClient
from src.tts.voicevox_tts import VoicevoxTTSClient
from src.utils import worker_log_collector as wlc
from src.web.static import agent as agent_mod


class FakeEngine:
    """保有していないスタイルには本物と同じく 500 を返すエンジン"""

    def __init__(self, styles, broken=False):
        self.styles, self.broken, self.synth, self.queries = styles, broken, 0, 0

    async def start(self):
        app = web.Application()
        app.router.add_get("/speakers", self.speakers)
        app.router.add_post("/audio_query", self.query)
        app.router.add_post("/synthesis", self.synthesis)
        self.server = TestServer(app)
        await self.server.start_server()
        return str(self.server.make_url("")).rstrip("/")

    async def speakers(self, request):
        return web.json_response([{"name": "x", "styles": [{"id": i, "name": "n"} for i in self.styles]}])

    def _ok(self, request):
        return not self.broken and int(request.query["speaker"]) in self.styles

    async def query(self, request):
        self.queries += 1
        return web.json_response({"accent_phrases": []}) if self._ok(request) else web.Response(status=500, text="Internal Server Error")

    async def synthesis(self, request):
        if not self._ok(request):
            return web.Response(status=500, text="Internal Server Error")
        self.synth += 1
        return web.Response(body=b"RIFFwav")


class TestUnsupportedStyleDuringRollout(unittest.IsolatedAsyncioTestCase):
    async def _setup(self, *engines, client_cls=VoicevoxTTSClient):
        self.engines = engines
        configs = []
        for i, e in enumerate(engines):
            configs.append(TTSNodeConfig(id=f"n{i}", url=await e.start(), priority=i + 1, max_concurrent=1))
            self.addAsyncCleanup(e.server.close)
        pool = TTSNodePool(client_cls.__name__[:-9].upper(), configs)
        client = client_cls(node_pool=pool, timeout_seconds=2.0)
        self.addAsyncCleanup(client.close)
        notify = patch.object(np_mod.alert_service, "notify").start()
        self.addCleanup(patch.stopall)
        return pool, client, notify

    async def test_old_engine_is_skipped_not_quarantined(self):
        for cls in (VoicevoxTTSClient, SharevoxTTSClient):
            with self.subTest(client=cls.__name__):
                old, new = FakeEngine([1, 2]), FakeEngine([1, 2, 110])
                pool, client, notify = await self._setup(old, new, client_cls=cls)
                self.assertEqual(await client.synthesize("テスト", "110"), b"RIFFwav")
                self.assertEqual((old.synth, new.synth), (0, 1))
                self.assertTrue(pool.nodes[0].is_available)
                self.assertEqual(pool.nodes[0].failed_requests, 0)
                self.assertFalse(pool.nodes[0].semaphore.locked())
                notify.assert_not_called()
                # 2 回目以降は古いエンジンへ問い合わせない。既存の声は引き続き使える
                before = old.queries
                await client.synthesize("テスト", "110")
                self.assertEqual(old.queries, before)
                await client.synthesize("テスト", "1")
                self.assertEqual(old.synth, 1)

    async def test_precomputed_query_path_is_also_covered(self):
        old, new = FakeEngine([1]), FakeEngine([1, 110])
        pool, client, _ = await self._setup(old, new)
        res = await client.synthesize("テスト", "110", precomputed_query={"accent_phrases": [{"moras": []}]})
        self.assertEqual(res, b"RIFFwav")
        self.assertTrue(pool.nodes[0].is_available)
        self.assertEqual(client._resolve_query_target_url(style_id=110), pool.nodes[1].url)
        self.assertEqual(client._resolve_query_target_url(style_id=1), pool.nodes[0].url)

    async def test_no_node_has_the_style_fails_fast_without_quarantine(self):
        pool, client, notify = await self._setup(FakeEngine([1]), FakeEngine([1]))
        t0 = time.monotonic()
        with self.assertRaises(TTSError):
            await client.synthesize("テスト", "110")
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertTrue(all(n.is_available for n in pool.nodes))
        notify.assert_not_called()

    async def test_real_engine_failure_is_still_quarantined(self):
        pool, client, notify = await self._setup(FakeEngine([1], broken=True))
        with self.assertRaises(TTSError):
            await client.synthesize("テスト", "1")
        self.assertFalse(pool.nodes[0].is_available)
        notify.assert_called_once()

    async def test_style_knowledge_expires_so_updated_engine_is_retried(self):
        pool, _, _ = await self._setup(FakeEngine([1]))
        node = pool.nodes[0]
        self.assertTrue(node.supports_style(110))
        node.learn_style_ids(frozenset([1]))
        self.assertFalse(node.supports_style(110))
        node._style_ids_until = time.time() - 1
        self.assertTrue(node.supports_style(110))


class TestWorkerLogCollectorDuplicates(unittest.TestCase):
    def test_repeated_polls_never_duplicate_lines_even_across_rotation(self):
        with tempfile.TemporaryDirectory() as d, patch.object(wlc, "LOG_DIR_BASE", d):
            collector = wlc.WorkerLogCollector.__new__(wlc.WorkerLogCollector)
            path = Path(d) / "agent.log"
            log = [f"line {i}" for i in range(300)]
            for _ in range(80):  # 80 回で 4,300 行 → 3,000 行のローテーションをまたぐ
                collector._write_logs_file(path, log[-300:])
                log += [f"line {len(log) + i}" for i in range(50)]
            saved = []
            for name in ("agent-archive.log", "agent.log"):
                saved += (Path(d) / name).read_text(encoding="utf-8").splitlines()
            self.assertEqual(saved, log[:-50])


class TestCoeiroinkStartWait(unittest.IsolatedAsyncioTestCase):
    def test_master_waits_longer_than_agent_for_coeiroink(self):
        self.assertGreaterEqual(agent_mod.ENGINES["coeiroink"]["start_timeout"], 120)
        self.assertGreater(np_mod.engine_start_timeout("COEIROINK"), agent_mod.ENGINES["coeiroink"]["start_timeout"])
        self.assertEqual(np_mod.engine_start_timeout("voicevox"), np_mod.DEFAULT_ENGINE_START_TIMEOUT)

    async def test_second_start_request_waits_for_the_start_in_progress(self):
        a = agent_mod.WorkerAgent.__new__(agent_mod.WorkerAgent)
        a.last_used_time, a._starting_engines = {}, {"coeiroink"}
        a._wait_engine_healthy = AsyncMock(return_value=True)
        mounts = {"Mounts": ["storage/ssd", "storage/ram"]}
        with patch.object(agent_mod, "is_container_running", return_value=True), \
                patch.object(agent_mod.docker_api, "inspect_container", return_value=mounts):
            self.assertTrue(await a.start_engine("coeiroink"))
            a._wait_engine_healthy.assert_awaited_once_with("coeiroink")
            a._starting_engines.clear()
            self.assertTrue(await a.start_engine("coeiroink"))
            a._wait_engine_healthy.assert_awaited_once()

    async def test_slow_coeiroink_starts_do_not_block_voicevox_prewarm(self):
        release = asyncio.Event()

        async def start(request):
            if (await request.json())["engine"] == "coeiroink":
                await release.wait()
            return web.json_response({"success": True})

        app = web.Application()
        app.router.add_post("/engine/start", start)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)

        def node(ip):
            return SimpleNamespace(url=f"http://{ip}:1", is_available=False, has_gpu=True, specs={}, machine_name=ip)

        rm = LocalEngineResourceManager.__new__(LocalEngineResourceManager)
        rm.tts_manager = SimpleNamespace(
            coeiroink_pool=SimpleNamespace(nodes=[node(f"10.0.0.{i}") for i in range(4)]),
            voicevox_pool=SimpleNamespace(nodes=[node("10.0.0.9")]),
        )
        rm._is_controllable_http_worker = lambda n: True
        rm.broadcast_ram_promote = AsyncMock()
        rm.is_model_warmed = lambda *a: False
        warmed = []

        async def warm(n, v):
            warmed.append(v.provider)
        rm.warmup_speaker_model_on_node = warm

        import aiohttp
        async with aiohttp.ClientSession() as real:
            session = MagicMock()
            session.post = lambda url, **kw: real.post(server.make_url("/engine/start"), json=kw["json"])
            rm._get_http_session = lambda: session
            voices = [SimpleNamespace(provider=p, id=p, voice_name="1") for p in ("coeiroink", "voicevox")]
            task = asyncio.create_task(rm._broadcast_worker_prewarm({"coeiroink", "voicevox"}, voices))
            for _ in range(100):
                if warmed:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(warmed, ["voicevox"])
            release.set()
            await asyncio.wait_for(task, 5)
            self.assertEqual(warmed.count("coeiroink"), 4)


class TestWorkerHeartbeatNoneTransport(unittest.IsolatedAsyncioTestCase):
    def _make_ws(self):
        from src.web import server as server_mod

        node = SimpleNamespace(
            id="worker_test_voicevox",
            hostname="test-host",
            url="http://192.168.11.200:50021",
            specs={},
            is_healthy=True,
            engine_running=True,
            is_direct_reachable=True,
            unhealthy_until=0.0,
        )
        pool = SimpleNamespace(nodes=[node], update_heartbeat=MagicMock(return_value=True))
        empty_pool = SimpleNamespace(nodes=[], update_heartbeat=MagicMock(return_value=False))

        ws = server_mod.WebServer.__new__(server_mod.WebServer)
        ws.tts_manager = SimpleNamespace(
            voicevox_pool=pool,
            sharevox_pool=empty_pool,
            coeiroink_pool=empty_pool,
            resource_manager=None,
        )
        ws._verify_worker_or_setup_token = AsyncMock(return_value=(True, None))
        ws._is_wan_request = MagicMock(return_value=False)
        ws._verify_worker_direct_reachability = AsyncMock(return_value=True)
        ws._retire_redundant_ws_tunnel_node = MagicMock()
        ws._agent_needs_update = MagicMock(return_value=False)
        ws._is_agent_only_update_stage = MagicMock(return_value=False)
        ws._compute_coeiroink_model_diff = MagicMock(return_value=([], []))
        ws._filter_models_for_worker_push = MagicMock(return_value=[])
        ws._get_master_lan_url = MagicMock(return_value="http://192.168.11.245:8080")
        ws._idle_policy_payload = AsyncMock(return_value=None)
        ws._engine_states_payload = AsyncMock(return_value=None)
        ws.PIGGYBACK_MIN_AGENT_VERSION = "3.12.0"
        ws.PIGGYBACK_UPDATE_TIMEOUT = 900.0
        ws._piggyback_cooldown_until = {}
        ws._syncing_models = set()
        ws._model_sync_cooldowns = {}
        ws.workers_metrics_history = {}
        ws.workers_latest_resources = {}
        return ws

    @staticmethod
    def _make_request(**extra):
        from src.web import server as server_mod

        return SimpleNamespace(
            transport=None,
            remote=None,
            json=AsyncMock(return_value={
                "node_id": "worker_test",
                "ip": "192.168.11.200",
                "agent_port": 50030,
                "agent_version": server_mod.AGENT_VERSION,
                "engines": {"voicevox": {"running": True, "healthy": True}},
                **extra,
            }),
        )

    async def test_heartbeat_handles_none_transport_without_attribute_error(self):
        ws = self._make_ws()
        request = self._make_request()

        resp = await ws.api_worker_heartbeat(request)
        self.assertEqual(resp.status, 200)
        import json
        payload = json.loads(resp.text)
        self.assertTrue(payload["registered"])
        self.assertEqual(payload["node_id"], "worker_test")

    async def test_restarted_agent_without_gpu_stays_cpu_engine(self):
        from src.tts.voice_clone_client import VoiceCloneEnginePool

        async def _kind(specs, **vc):
            ws = self._make_ws()
            engines = VoiceCloneEnginePool()
            ws.tts_manager.voice_clone_client = engines
            ws.config = SimpleNamespace(voice_clone_engine_secret="unit-test-secret-0123456789")
            ws.cluster_workers = {"worker_test": {"node_id": "worker_test", "specs": specs}}
            resp = await ws.api_worker_heartbeat(
                self._make_request(voice_clone={"running": True, "port": 50041, **vc})
            )
            self.assertEqual(resp.status, 200)
            return engines._engines["worker_test"].kind

        # 再起動直後の Agent は実行モードを覚えておらず "gpu" を送る
        self.assertEqual(await _kind({"gpu": False}, deploy_state="idle", compute_mode="gpu"), "lan_cpu")
        self.assertEqual(await _kind({"gpu": True}, deploy_state="idle", compute_mode="gpu"), "lan_gpu")
        self.assertEqual(await _kind({}, deploy_state="idle", compute_mode="gpu"), "lan_gpu")
        self.assertEqual(await _kind({"gpu": False}, deploy_state="running", compute_mode="gpu"), "lan_gpu")
        self.assertEqual(await _kind({"gpu": False}, deploy_state="running", compute_mode="cpu"), "lan_cpu")


if __name__ == "__main__":
    unittest.main()
