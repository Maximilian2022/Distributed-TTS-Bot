"""WS トンネル経由合成の接続先解決・到達性ヒステリシス・冗長トンネル退役・隔離通知のエンジン名表示のテスト"""
import asyncio
import socket
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from aiohttp import web

from src.web.static import agent as agent_mod


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class TestAgentEngineHostFallback(unittest.IsolatedAsyncioTestCase):
    """エージェントとエンジンが別ネットワーク (127.0.0.1 で届かない) 環境での合成経路"""

    async def asyncSetUp(self):
        agent_mod._ENGINE_HOST_CACHE.clear()
        self.port = _free_port()
        self.calls = []

        async def audio_query(request):
            self.calls.append(("audio_query", request.host))
            return web.json_response({"accent_phrases": []})

        async def synthesis(request):
            self.calls.append(("synthesis", request.host))
            return web.Response(body=b"RIFFwav", content_type="audio/wav")

        app = web.Application()
        app.router.add_post("/audio_query", audio_query)
        app.router.add_post("/synthesis", synthesis)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        # 127.0.0.2 にのみバインド (127.0.0.1 では接続拒否になる = 別ネットワークのエンジンを再現)
        self.site = web.TCPSite(self.runner, "127.0.0.2", self.port)
        await self.site.start()

    async def asyncTearDown(self):
        await self.runner.cleanup()
        agent_mod._ENGINE_HOST_CACHE.clear()

    async def test_falls_back_to_reachable_host_and_caches_it(self):
        with patch.object(agent_mod, "engine_candidate_hosts", return_value=["127.0.0.1", "127.0.0.2"]):
            async with aiohttp.ClientSession() as session:
                status, body = await agent_mod.engine_request(
                    session, "POST", self.port, "/synthesis",
                    timeout=aiohttp.ClientTimeout(total=3.0), json_body={},
                )
        self.assertEqual(status, 200)
        self.assertEqual(body, b"RIFFwav")
        self.assertEqual(agent_mod._ENGINE_HOST_CACHE.get(self.port), "127.0.0.2")
        self.assertEqual(agent_mod.ordered_engine_hosts(self.port)[0], "127.0.0.2")

    async def test_synthesize_local_voicevox_uses_resolved_host(self):
        with patch.object(agent_mod, "engine_candidate_hosts", return_value=["127.0.0.1", "127.0.0.2"]):
            real_request = agent_mod.engine_request

            async def _engine_request(session, method, port, path, **kw):
                # VOICEVOX 固定ポート (50021) をテストサーバーのポートへ差し替え
                return await real_request(session, method, self.port, path, **kw)

            with patch.object(agent_mod, "engine_request", side_effect=_engine_request):
                audio = await agent_mod.synthesize_local(engine="voicevox", speaker_id=1, text="テスト")
        self.assertEqual(audio, b"RIFFwav")
        self.assertEqual([c[0] for c in self.calls], ["audio_query", "synthesis"])

    async def test_all_hosts_unreachable_raises_connection_error_with_hosts(self):
        dead_port = _free_port()
        with patch.object(agent_mod, "engine_candidate_hosts", return_value=["127.0.0.1", "127.0.0.3"]):
            async with aiohttp.ClientSession() as session:
                with self.assertRaises(aiohttp.ClientConnectionError) as cm:
                    await agent_mod.engine_request(
                        session, "POST", dead_port, "/synthesis",
                        timeout=aiohttp.ClientTimeout(total=2.0), json_body={},
                    )
        msg = str(cm.exception)
        self.assertIn("127.0.0.1", msg)
        self.assertIn("127.0.0.3", msg)
        # Master 側でコールドスタート判定に使うキーワードを保持していること
        self.assertIn("cannot connect to host", msg.lower())


class TestAgentTunnelDirective(unittest.TestCase):
    """Master 応答に応じた WS トンネルの開始・停止 (停止は連続確認のヒステリシス)"""

    def _make_agent(self):
        a = agent_mod.WorkerAgent.__new__(agent_mod.WorkerAgent)
        a._ws_tunnel_task = None
        a._direct_reachable_streak = 0
        return a

    def test_stop_after_three_consecutive_reachable(self):
        a = self._make_agent()
        task = MagicMock()
        task.done.return_value = False
        a._ws_tunnel_task = task
        a._apply_tunnel_directive({"is_direct_reachable": True, "ws_tunnel_required": False})
        a._apply_tunnel_directive({"is_direct_reachable": True, "ws_tunnel_required": False})
        task.cancel.assert_not_called()
        a._apply_tunnel_directive({"is_direct_reachable": True, "ws_tunnel_required": False})
        task.cancel.assert_called_once()
        self.assertIsNone(a._ws_tunnel_task)

    def test_required_resets_streak_and_starts(self):
        a = self._make_agent()
        a._direct_reachable_streak = 2
        with patch.object(agent_mod.WorkerAgent, "_ensure_ws_tunnel_started") as start:
            a._apply_tunnel_directive({"is_direct_reachable": False, "ws_tunnel_required": True})
        start.assert_called_once()
        self.assertEqual(a._direct_reachable_streak, 0)


class TestMasterReachabilityHysteresis(unittest.IsolatedAsyncioTestCase):
    """単発のタイムアウトでは直接到達可能の判定を維持し、連続失敗で切り替えること"""

    async def asyncSetUp(self):
        from src.web.server import WebServer
        self.server = WebServer.__new__(WebServer)
        self.server._worker_reachability_cache = {}
        self.server._worker_reachability_fail_streak = {}
        self.server.REACHABILITY_FAIL_THRESHOLD = 3

    @staticmethod
    def _session(ok: bool, node_id: str = "worker_x"):
        sess = MagicMock()
        sess.__aenter__ = AsyncMock(return_value=sess)
        sess.__aexit__ = AsyncMock(return_value=None)
        if ok:
            resp = AsyncMock()
            resp.status = 200
            resp.json = AsyncMock(return_value={"status": "ok", "node_id": node_id})
            ctx = MagicMock()
            ctx.__aenter__ = AsyncMock(return_value=resp)
            ctx.__aexit__ = AsyncMock(return_value=None)
            sess.get.return_value = ctx
        else:
            sess.get.side_effect = asyncio.TimeoutError()
        return sess

    async def _probe(self, sess):
        with patch("aiohttp.ClientSession", return_value=sess):
            return await self.server._verify_worker_direct_reachability(
                candidate_ip="192.168.1.50", agent_port=50030, expected_node_id="worker_x", force_refresh=True
            )

    async def test_transient_timeout_keeps_reachable_until_threshold(self):
        self.assertTrue(await self._probe(self._session(True)))
        self.assertTrue(await self._probe(self._session(False)))   # 1/3: 維持
        self.assertTrue(await self._probe(self._session(False)))   # 2/3: 維持
        self.assertFalse(await self._probe(self._session(False)))  # 3/3: 切り替え

    async def test_success_resets_streak(self):
        self.assertTrue(await self._probe(self._session(True)))
        self.assertTrue(await self._probe(self._session(False)))
        self.assertTrue(await self._probe(self._session(False)))
        self.assertTrue(await self._probe(self._session(True)))
        self.assertTrue(await self._probe(self._session(False)))   # 連続回数はリセット済み

    async def test_node_id_mismatch_is_immediate(self):
        self.assertTrue(await self._probe(self._session(True)))
        self.assertFalse(await self._probe(self._session(True, node_id="other")))

    async def test_never_reachable_is_not_masked(self):
        self.assertFalse(await self._probe(self._session(False)))


class TestRetireRedundantWsTunnelNode(unittest.TestCase):
    def _server(self, ws_nodes):
        from src.web.server import WebServer
        server = WebServer.__new__(WebServer)
        server.tts_manager = MagicMock()
        server.tts_manager.ws_worker_nodes = ws_nodes
        return server

    def test_cluster_ws_node_is_retired(self):
        node = MagicMock()
        node.is_volunteer = False
        server = self._server({"worker_x": node})
        self.assertTrue(server._retire_redundant_ws_tunnel_node("worker_x"))
        server.tts_manager.unregister_ws_worker_node.assert_called_once_with("worker_x")

    def test_volunteer_ws_node_is_kept(self):
        node = MagicMock()
        node.is_volunteer = True
        server = self._server({"worker_x": node})
        self.assertFalse(server._retire_redundant_ws_tunnel_node("worker_x"))
        server.tts_manager.unregister_ws_worker_node.assert_not_called()

    def test_no_ws_node(self):
        server = self._server({})
        self.assertFalse(server._retire_redundant_ws_tunnel_node("worker_x"))


class TestIsolationAlertEngineName(unittest.TestCase):
    """WS ノードの隔離通知に 'LocalEngine' ではなく実際の要求エンジン名が出ること"""

    def test_ws_node_alert_uses_requested_engine(self):
        from src.tts.ws_node_adapter import WSWorkerNode
        ws = MagicMock()
        ws.closed = False
        node = WSWorkerNode(
            node_id="worker_x", node_name="Worker (X)", ws=ws,
            supported_engines=["voicevox", "coeiroink"],
        )
        node.is_volunteer = False
        with patch("src.tts.node_pool.alert_service") as alert:
            node.mark_failed(cooldown_seconds=25.0, reason="boom", engine_name="voicevox")
        kwargs = alert.notify.call_args.kwargs
        self.assertIn("VOICEVOX", kwargs["title"])
        self.assertNotIn("LocalEngine", kwargs["title"])
        self.assertIn("WSトンネル", kwargs["title"])
        self.assertEqual(kwargs["engine_name"], "VOICEVOX (WSトンネル)")

    def test_http_node_alert_unchanged_without_engine_name(self):
        from src.tts.node_pool import TTSNode, TTSNodeConfig
        node = TTSNode(TTSNodeConfig(id="worker_x_voicevox", url="http://192.168.1.50:50021", priority=1))
        with patch("src.tts.node_pool.alert_service") as alert:
            node.mark_failed(cooldown_seconds=25.0, reason="boom")
        self.assertIn("VOICEVOX 推論失敗", alert.notify.call_args.kwargs["title"])


if __name__ == "__main__":
    unittest.main()
