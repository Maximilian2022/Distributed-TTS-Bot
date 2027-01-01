"""Worker のエンジンごとの 使う / 一時停止 / 削除 のテスト"""
import asyncio
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp.test_utils import AioHTTPTestCase

from src.config import AppConfig
from src.database import Database
from src.tts.node_pool import TTSNodeConfig, TTSNodePool, is_engine_turned_off
from src.tts.ws_node_adapter import WSWorkerNode
from src.web.server import WebServer
from tests.test_engine_stack_and_voice_routing import agent_mod, make_agent

URL = "/api/node_settings/{}/engines/{}"


def node(node_id, url="http://10.0.0.9:50025"):
    return TTSNodeConfig(id=node_id, url=url, priority=1, max_concurrent=1, enabled=True)


class TestEngineStateApi(AioHTTPTestCase):
    async def get_application(self):
        self.tmp = tempfile.TemporaryDirectory()
        config = AppConfig()
        config.worker_shared_secret = "shared_secret_x"
        config.db_path = os.path.join(self.tmp.name, "bot.db")
        self.db = Database(config.db_path)
        await self.db.init_db()
        self.tts = MagicMock()
        self.tts.ws_worker_nodes = {}
        self.tts.resource_manager = SimpleNamespace(stop_engine=AsyncMock())
        for engine in ("voicevox", "sharevox", "coeiroink"):
            setattr(self.tts, f"{engine}_pool", TTSNodePool(engine, [
                node(f"worker_A_{engine}"), node("local_master", "http://localhost:50025")]))
        self.web_server = WebServer(bot=MagicMock(), config=config, database=self.db,
                                    cache_manager=MagicMock(), tts_manager=self.tts)
        return self.web_server.app

    async def tearDownAsync(self):
        await self.db.close()
        self.tmp.cleanup()

    def _cookie(self, user_id, admin=False):
        return {"ttsbot_session": self.web_server.auth.create_session_token({"id": user_id, "username": f"u{user_id}"}, is_admin=admin)}

    async def _put(self, key, engine, state, **kw):
        return await self.client.put(URL.format(key, engine), json={"state": state}, **kw)

    def _enabled(self, engine):
        return {n.id: n.enabled for n in getattr(self.tts, f"{engine}_pool").nodes}

    async def test_permissions_and_validation(self):
        admin = {"cookies": self._cookie(999, admin=True)}
        self.assertEqual((await self._put("worker_A", "sharevox", "paused")).status, 401)
        self.assertEqual((await self._put("worker_A", "sharevox", "paused", cookies=self._cookie(111))).status, 403)
        self.assertEqual((await self._put("worker_A", "sharevox", "off", **admin)).status, 400)
        self.assertEqual((await self._put("worker_A", "azure", "paused", **admin)).status, 400)
        self.assertEqual((await self._put("local_master", "sharevox", "removed", **admin)).status, 400)
        self.assertEqual((await self._put("volunteer_000111_abcd1234", "sharevox", "removed", **admin)).status, 400)
        self.assertEqual(await self.db.get_all_worker_settings(), {})

    async def test_state_is_saved_and_applied_to_routing(self):
        admin = {"cookies": self._cookie(999, admin=True)}
        await self.db.upsert_worker_settings("worker_A", "minutes", 60, 1)
        self.assertEqual((await self._put("worker_A", "sharevox", "paused", **admin)).status, 200)
        res = await self._put("worker_A", "coeiroink", "removed", **admin)
        self.assertEqual((await res.json())["engine_states"], {"sharevox": "paused", "coeiroink": "removed"})
        self.assertEqual(self._enabled("sharevox"), {"worker_A_sharevox": False, "local_master": True})
        self.assertEqual(self._enabled("voicevox"), {"worker_A_voicevox": True, "local_master": True})
        self.assertFalse(is_engine_turned_off(self.tts.sharevox_pool))
        self.assertEqual(await self.web_server._engine_states_payload("worker_A"), {"sharevox": "paused", "coeiroink": "removed"})
        # 自動停止の設定は変わらず、後から自動停止を変えてもエンジンの状態は残る
        self.assertEqual(await self.web_server._idle_policy_payload("worker_A"), {"enabled": True, "timeout_sec": 3600})
        await self.db.upsert_worker_settings("worker_A", "never", 15, 1)
        self.assertEqual((await self.db.get_all_worker_settings())["worker_A"]["engine_states"], {"sharevox": "paused", "coeiroink": "removed"})

        await self._put("local_master", "sharevox", "paused", **admin)
        self.assertTrue(is_engine_turned_off(self.tts.sharevox_pool))
        self.assertIsNone(await self.web_server._idle_policy_payload("local_master"))
        await asyncio.sleep(0)
        self.tts.resource_manager.stop_engine.assert_called_once_with("sharevox")

        await self._put("worker_A", "sharevox", "enabled", **admin)
        self.assertEqual(self._enabled("sharevox"), {"worker_A_sharevox": True, "local_master": False})
        self.assertFalse(is_engine_turned_off(self.tts.sharevox_pool))

    async def test_register_and_heartbeat_deliver_states(self):
        await self.db.set_worker_engine_state("worker_B", "coeiroink", "paused", 1)
        headers = {"Authorization": "Bearer shared_secret_x"}
        body = {"node_id": "worker_B", "ip": "127.0.0.1", "specs": {},
                "engines": {e: {"port": p, "running": True} for e, p in (("voicevox", 50021), ("coeiroink", 50031))}}
        for path in ("register", "heartbeat"):
            res = await self.client.post(f"/api/worker/{path}", json=body, headers=headers)
            self.assertEqual(res.status, 200, await res.text())
            data = await res.json()
            self.assertEqual(data["engine_states"], {"coeiroink": "paused"})
            self.assertFalse(data.get("models_to_pull"))
        self.assertFalse(self._enabled("coeiroink")["worker_B_coeiroink"])
        self.assertTrue(self._enabled("voicevox")["worker_B_voicevox"])
        listing = await (await self.client.get("/api/worker/nodes", headers=headers, cookies=self._cookie(999, admin=True))).json()
        states = {n["id"]: n["engine_state"] for n in listing["pools"]["coeiroink"]}
        self.assertEqual(states["worker_B_coeiroink"], "paused")
        self.assertEqual(states["worker_A_coeiroink"], "enabled")

    async def test_unreadable_settings_do_not_change_workers(self):
        with patch.object(self.db, "get_all_worker_settings", side_effect=RuntimeError("locked")):
            self.web_server._worker_settings_cache = None
            self.assertIsNone(await self.web_server._engine_states_payload("worker_A"))

    async def test_tunnel_node_leaves_and_returns_to_pool(self):
        admin = {"cookies": self._cookie(999, admin=True)}
        ws = WSWorkerNode(node_id="volunteer_000111_abcd1234", node_name="PC", ws=MagicMock(), supported_engines=["voicevox"], capacity=1)
        self.tts.ws_worker_nodes = {ws.id: ws}
        self.tts.voicevox_pool.add_node(ws)
        await self._put(ws.id, "voicevox", "paused", **admin)
        self.assertNotIn(ws.id, self._enabled("voicevox"))
        listing = await (await self.client.get("/api/worker/nodes", **admin)).json()
        self.assertEqual([n["engine_state"] for n in listing["pools"]["voicevox"] if n["id"] == ws.id], ["paused"])
        await self._put(ws.id, "voicevox", "enabled", **admin)
        self.assertIn(ws.id, self._enabled("voicevox"))


class TestMasterStartEngine(unittest.IsolatedAsyncioTestCase):
    async def test_turned_off_master_engine_wakes_workers_instead(self):
        from src.resource_manager import LocalEngineResourceManager
        rm = LocalEngineResourceManager.__new__(LocalEngineResourceManager)
        rm.is_docker_available = True
        rm.tts_manager = MagicMock()
        pool = TTSNodePool("sharevox", [node("local_master", "http://localhost:50025"), node("worker_A_sharevox")])
        pool.nodes[0].enabled = pool.nodes[0].is_external
        pool.nodes[1].enabled = pool.nodes[1].is_external
        pool.nodes[1].specs = {"engine_running": False}
        pool.wake_up_nodes = AsyncMock(return_value=True)
        rm.tts_manager.sharevox_pool = pool
        self.assertTrue(await rm.start_engine("sharevox", wait_healthy=True, timeout=5))
        pool.wake_up_nodes.assert_awaited_once()


class TestAgentEngineStates(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.containers = {"ttsworker-voicevox", "ttsworker-sharevox", "ttsworker-coeiroink"}
        self.images = {"voicevox", "sharevox", "coeiroink"}
        self.deleted, self.compose = [], []

        def helper(work_dir, fname, args, detach, timeout):
            self.compose.append(tuple(args))
            engines = [a[len("worker-"):] for a in args if a.startswith("worker-")]
            self.images.update(engines)
            self.containers.update(f"ttsworker-{e}" for e in engines)
            return 0, ""

        def request(method, path, **kw):
            if method == "DELETE":
                self.deleted.append(path)
                self.images = {e for e in self.images if e not in path}
                return 200, []
            eng = next((e for e in self.images if f"sha-{e}" in path or e in path), None)
            return (200, {"Id": f"sha-{eng}"}) if eng else (404, {})

        api = agent_mod.docker_api
        self.patches = [
            patch.object(agent_mod.shutil, "which", return_value=None),
            patch.object(api, "is_available", return_value=True),
            patch.object(api, "request", side_effect=request),
            patch.object(api, "run_compose_via_helper", side_effect=helper),
            patch.object(api, "remove_container", side_effect=lambda c, force: self.containers.discard(c)),
            patch.object(agent_mod, "resolve_work_dir", return_value=self.tmp.name),
            patch.object(agent_mod, "is_container_existing", side_effect=lambda c: c in self.containers),
            patch.object(agent_mod, "read_compose_service_image",
                         side_effect=lambda f, s: "voicevox/voicevox_engine:cpu-1" if s == "worker-voicevox" else ""),
            patch.object(agent_mod, "AUTO_UPDATE_DRAIN_GRACE_SECONDS", 0),
        ]
        for p in self.patches:
            p.start()
        self.agent = make_agent()
        self.agent.engine_states, self.agent._outdated_engines = {}, set()
        self.agent.engine_healthy = {}
        self.agent.ram_manager = MagicMock(release_all=AsyncMock())

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    async def test_paused_keeps_image_and_removed_deletes_it(self):
        a = self.agent
        a.apply_engine_states({"engine_states": {"sharevox": "paused", "coeiroink": "removed", "voicevox": "removed"}})
        for _ in range(2):  # Watchdog は繰り返し呼ぶ
            for e in ("voicevox", "sharevox", "coeiroink"):
                await a._take_down_engine(e)
        self.assertEqual(self.containers, set())
        self.assertEqual(self.images, {"sharevox"})
        self.assertEqual(len(self.deleted), 2)
        a.ram_manager.release_all.assert_awaited_once()
        self.assertEqual(agent_mod.load_engine_states()["states"], a.engine_states)
        # 止めたエンジンは、復元処理でも起動要求でも作らない
        self.assertTrue(await a.ensure_engine_stack_exists())
        self.assertFalse(await a.start_engine("sharevox"))
        self.assertEqual(self.compose, [])
        # 一時停止から削除に変えると、残っていたイメージも消す
        a.apply_engine_states({"engine_states": {"sharevox": "removed", "coeiroink": "removed", "voicevox": "removed"}})
        await a._take_down_engine("sharevox")
        self.assertEqual(self.images, set())

    async def test_enable_again(self):
        a = self.agent
        a.apply_engine_states({"engine_states": {"sharevox": "paused", "coeiroink": "removed"}})
        for e in ("sharevox", "coeiroink"):
            await a._take_down_engine(e)
        a.apply_engine_states({"engine_states": {}})
        await a._engine_restore_task
        self.assertEqual(self.containers, {"ttsworker-voicevox", "ttsworker-sharevox", "ttsworker-coeiroink"})
        self.assertEqual(self.compose, [("up", "-d", "worker-sharevox"), ("up", "-d", "--build", "worker-coeiroink")])
        # もう一度「削除」にすると、作り直したイメージも消す
        a.apply_engine_states({"engine_states": {"coeiroink": "removed"}})
        await a._take_down_engine("coeiroink")
        self.assertNotIn("coeiroink", self.images)

    async def test_outdated_engine_is_rebuilt_when_enabled(self):
        a = self.agent
        a.apply_engine_states({"engine_states": {"sharevox": "paused"}})
        await a._take_down_engine("sharevox")
        a._outdated_engines.add("sharevox")
        a._save_engine_states()
        a.apply_engine_states({"engine_states": {}})
        await a._engine_restore_task
        self.assertEqual(self.compose, [("up", "-d", "--build", "worker-sharevox")])
        self.assertEqual(agent_mod.load_engine_states(), {"states": {}, "outdated": []})

    async def test_response_without_states_changes_nothing(self):
        a = self.agent
        a.apply_engine_states({"engine_states": {"sharevox": "paused"}})
        for data in ({}, None, {"engine_states": None}):
            a.apply_engine_states(data)
        self.assertEqual(a.engine_states, {"sharevox": "paused"})
        a.apply_engine_states({"engine_states": {"sharevox": "unknown", "other": "paused"}})
        self.assertEqual(a.engine_states, {})

    async def test_broken_state_file_is_ignored(self):
        for content in ("{", "[]", json.dumps({"states": [1]})):
            with open(os.path.join(self.tmp.name, agent_mod.ENGINE_STATES_FILE), "w") as f:
                f.write(content)
            self.assertEqual(agent_mod.load_engine_states(), {"states": {}, "outdated": []})


if __name__ == "__main__":
    unittest.main()
