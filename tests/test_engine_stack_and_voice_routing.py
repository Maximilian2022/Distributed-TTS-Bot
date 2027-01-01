"""エンジンコンテナの復元、COEIROINK の割り振り、RAM 常駐の再指示のテスト"""
import asyncio
import importlib.util
import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.resource_manager import LocalEngineResourceManager, count_resident_models
from src.tts.node_pool import TTSNodeConfig, TTSNodePool

_spec = importlib.util.spec_from_file_location("agent_stack_mod", ROOT / "src" / "web" / "static" / "agent.py")
agent_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(agent_mod)


def make_agent():
    agent = agent_mod.WorkerAgent.__new__(agent_mod.WorkerAgent)
    agent._update_lock = asyncio.Lock()
    agent._starting_engines = set()
    agent.last_used_time = {}
    agent.engine_restart_count, agent.engine_fail_count = {}, {}
    return agent


class TestEngineStackRestore(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.agent = make_agent()
        self.existing = set()
        self.missing_images = set()
        self.calls = []
        self.running_now = 0
        self.max_parallel = 0
        self.compose_ok = True

        def helper(work_dir, fname, args, detach, timeout):
            self.running_now += 1
            self.max_parallel = max(self.max_parallel, self.running_now)
            time.sleep(0.05)
            self.running_now -= 1
            self.calls.append((tuple(args), timeout))
            if not self.compose_ok:
                return 1, "no space left on device"
            self.existing.update(a.replace("worker-", "ttsworker-") for a in args if a.startswith("worker-"))
            return 0, ""

        self.patches = [
            patch.object(agent_mod.shutil, "which", return_value=None),
            patch.object(agent_mod.docker_api, "is_available", return_value=True),
            patch.object(agent_mod.docker_api, "run_compose_via_helper", side_effect=helper),
            patch.object(agent_mod.docker_api, "remove_container", side_effect=lambda c, force: self.existing.discard(c)),
            patch.object(agent_mod, "resolve_work_dir", return_value="/work"),
            patch.object(agent_mod, "is_container_existing", side_effect=lambda c: c in self.existing),
            patch.object(agent_mod, "missing_engine_images", side_effect=lambda e: [x for x in e if x in self.missing_images]),
        ]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()

    async def test_concurrent_restores_run_one_by_one_and_once(self):
        await asyncio.gather(*[self.agent._create_engine_containers([e], 120) for e in ("voicevox", "sharevox", "coeiroink")],
                             self.agent._create_engine_containers(["voicevox"], 120))
        self.assertEqual(self.max_parallel, 1)
        self.assertEqual(len(self.calls), 3)

    async def test_restore_touches_only_missing_engines(self):
        self.existing = {"ttsworker-voicevox", "ttsworker-sharevox"}
        self.assertTrue(await self.agent.ensure_engine_stack_exists())
        self.assertEqual(self.calls, [(("up", "-d", "worker-coeiroink"), 180)])

    async def test_restore_is_skipped_while_updating(self):
        async with self.agent._update_lock:
            self.assertFalse(await self.agent.ensure_engine_stack_exists())
        self.assertEqual(self.calls, [])

    async def test_missing_image_is_handed_over_to_build(self):
        self.missing_images = {"coeiroink"}
        with patch.object(agent_mod, "run_docker_cmd", return_value=(1, "No such container")):
            self.assertFalse(await self.agent.start_engine("coeiroink"))
        self.assertTrue(self.agent._is_waiting_image_rebuild("coeiroink"))
        self.assertTrue(await self.agent._image_rebuild_task)
        self.assertEqual(self.calls, [(("up", "-d", "--build", "worker-coeiroink"), 1200)])
        self.assertFalse(self.agent._is_waiting_image_rebuild("coeiroink"))

    async def test_failed_build_waits_before_retry_and_logs_reason(self):
        self.missing_images, self.compose_ok = {"coeiroink"}, False
        with self.assertLogs(agent_mod.logger, "ERROR") as logs:
            await self.agent._create_engine_containers(["coeiroink"], 120)
            self.assertFalse(await self.agent._image_rebuild_task)
            await self.agent._create_engine_containers(["coeiroink"], 120)
        self.assertEqual(len(self.calls), 1)
        self.assertIn("no space left on device", "\n".join(logs.output))

    async def test_watchdog_is_paused_during_build(self):
        seen = []
        orig = self.agent._compose_up_engines

        async def spy(*a, **k):
            seen.append(self.agent._update_lock.locked())
            return await orig(*a, **k)

        self.agent._compose_up_engines = spy
        await self.agent._rebuild_engine_images(["sharevox"])
        self.assertEqual(seen, [True])

    async def test_recreate_engine(self):
        self.existing = {"ttsworker-coeiroink"}
        self.assertTrue(await self.agent.recreate_engine_container("coeiroink"))
        self.assertEqual(self.calls, [(("up", "-d", "worker-coeiroink"), 120)])


class TestImageMissing(unittest.TestCase):
    def test_only_404_means_missing(self):
        with patch.object(agent_mod.docker_api, "is_available", return_value=True):
            for status, expected in ((404, True), (200, False), (500, False), (0, False)):
                with patch.object(agent_mod.docker_api, "request", return_value=(status, {})):
                    self.assertEqual(agent_mod.is_image_missing("x:latest"), expected)
        self.assertFalse(agent_mod.is_image_missing(""))


class TestAgentOnlyUpdate(unittest.IsolatedAsyncioTestCase):
    async def test_master_granted_update_leaves_engines_alone(self):
        for target_manifest, full in (("m1", False), ("m2", True)):
            agent = make_agent()
            agent.self_update = AsyncMock()
            with patch.object(agent_mod, "read_local_manifest_version", return_value="m1"), \
                    patch.object(agent_mod, "python_upgrade_pending", return_value=False), \
                    patch.object(agent_mod, "AUTO_UPDATE_DRAIN_GRACE_SECONDS", 0):
                agent._maybe_start_coordinated_update({"target_agent_version": "99.0.0", "target_manifest_version": target_manifest})
                await asyncio.sleep(0.05)
            agent.self_update.assert_awaited_once_with(update_agent=True, update_engines=False, full=full)


class TestPromoteRefusalDetail(unittest.IsolatedAsyncioTestCase):
    async def test_reports_needed_memory(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            m = agent_mod.CoeiroinkWorkerRamManager(d)
            m.ssd_dir = d
            os.makedirs(os.path.join(d, "voice-1.0"))
            m._uuid_to_model_dir = {"uuid1": "voice-1.0"}
            with patch.object(m, "can_safely_promote_model", return_value=(False, 90.5)), \
                    patch.object(agent_mod, "get_resource_usage", return_value={"mem_percent": 80.0}):
                self.assertFalse(await m.promote_model("uuid1"))
            self.assertEqual(m.get_promote_refusal("uuid1"), {"reason": "memory", "needed_percent": 10.5, "limit_percent": 85.0})
            m._freeze_until = time.time() + 100
            self.assertFalse(await m.promote_model("uuid1"))
            self.assertEqual(m.get_promote_refusal("uuid1")["reason"], "frozen")
            self.assertEqual(m.get_promote_refusal("nothing"), {})


def make_pool(**kw):
    return TTSNodePool("coeiroink", [
        TTSNodeConfig(id=i, url=f"http://10.0.0.{n}:50031", priority=n, max_concurrent=kw.get("max_concurrent", 2), enabled=True)
        for n, i in enumerate(("fast", "slow"), 1)
    ])


class TestLoadedVoiceRouting(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pool = make_pool()
        self.fast, self.slow = self.pool.nodes
        for n in self.pool.nodes:
            n.specs.update({"gpu": True, "gpu_name": "G"})
            n.hostname = n.id
        p = patch("src.tts.node_pool.is_node_allowed_now", return_value=True)
        p.start()
        self.addCleanup(p.stop)

    async def _acquire(self, voice, avoid=None, **kw):
        return await self.pool.acquire_node(timeout=1.0, text_len=5, model_name=voice, avoid_nodes=avoid, **kw)

    async def test_second_half_goes_to_the_node_loading_the_voice(self):
        for first in (True, False):
            avoid = set()
            a = await self._acquire("u1_0", avoid, prefer_earliest_finish=first)
            b = await self._acquire("u1_0", avoid)
            self.assertIs(a.node, b.node)
            for lease in (a, b):
                async with lease:
                    pass

    async def test_spreads_when_backlog_is_large(self):
        self.fast.loaded_voice = "u1_0"
        self.fast.pending_est_ms = 60000.0
        self.assertEqual(len(self.pool._prefer_loaded_voice(self.pool.nodes, "u1_0")), 2)
        self.fast.pending_est_ms = 0.0
        self.assertEqual(self.pool._prefer_loaded_voice(self.pool.nodes, "u1_0"), [self.fast])
        self.assertEqual(len(self.pool._prefer_loaded_voice(self.pool.nodes, "u2_0")), 2)

    async def test_cpu_node_and_other_engines_are_not_restricted(self):
        self.fast.loaded_voice = "u1_0"
        self.fast.specs["gpu"] = False
        with patch.object(type(self.fast), "has_gpu", property(lambda n: bool(n.specs.get("gpu")))):
            self.assertEqual(len(self.pool._prefer_loaded_voice(self.pool.nodes, "u1_0")), 2)
        self.fast.specs["gpu"] = True
        self.pool.engine_name = "voicevox"
        self.assertEqual(len(self.pool._prefer_loaded_voice(self.pool.nodes, "u1_0")), 2)

    async def test_failure_forgets_the_voice(self):
        lease = await self._acquire("u1_0")
        with patch("src.tts.node_pool.alert_service"), self.assertRaises(ConnectionError):
            async with lease:
                raise ConnectionError("x")
        self.assertEqual(lease.node.loaded_voice, "")


class TestRamPromoteRetry(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.rm = LocalEngineResourceManager.__new__(LocalEngineResourceManager)
        self.rm._is_standby = False
        self.rm._ram_reconcile_cooldown = {}
        self.rm._ram_promote_refusals = {}
        self.node = MagicMock(url="http://10.0.0.1:50031", is_available=True, machine_name="w")
        self.node.has_model_in_ram.return_value = False
        self.node.specs = {"resources": {"mem_percent": 70.0, "mem_total_gb": 32.0}}
        self.rm.tts_manager = SimpleNamespace(coeiroink_pool=SimpleNamespace(nodes=[self.node]))
        self.rm._is_controllable_http_worker = lambda n: True
        self.rm.get_desired_coeiroink_models = AsyncMock(return_value={"m1"})

    def _respond(self, body):
        resp = MagicMock(status=200)
        resp.json = AsyncMock(return_value=body)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=resp)
        cm.__aexit__ = AsyncMock(return_value=False)
        self.session = MagicMock()
        self.session.post.return_value = cm
        self.rm._get_http_session = lambda: self.session

    async def _reconcile(self):
        self.rm._ram_reconcile_cooldown.clear()
        before = self.session.post.call_count
        await self.rm.reconcile_worker_ram_models()
        await asyncio.sleep(0.01)
        return self.session.post.call_count - before

    async def test_refusal_is_not_success_and_waits_for_room(self):
        self._respond({"success": False, "reason": "memory", "needed_percent": 20.0, "limit_percent": 85.0})
        self.assertFalse(await self.rm._promote_single_worker("10.0.0.1", "m1"))
        self.assertEqual(await self._reconcile(), 0)
        self.node.specs["resources"]["mem_percent"] = 60.0  # 空きができたら再開する
        self._respond({"success": True})
        self.assertEqual(await self._reconcile(), 1)
        self.assertEqual(self.rm._ram_promote_refusals, {})

    async def test_waits_while_frozen(self):
        self._respond({"success": False, "reason": "frozen", "retry_after_sec": 100})
        await self.rm._promote_single_worker("10.0.0.1", "m1")
        self.assertEqual(await self._reconcile(), 0)

    async def test_high_memory_reported_by_worker_stops_promotion(self):
        self._respond({"success": True})
        self.node.specs["resources"]["mem_percent"] = 83.0
        self.assertEqual(await self._reconcile(), 0)

    def test_counts_each_model_once(self):
        specs = {"ram_models": ["voice-1.0", "uuid1", "b"], "installed_models_map": {"voice-1.0": "UUID1", "b": "b"}}
        self.assertEqual(count_resident_models(specs), 2)
        self.assertEqual(count_resident_models({}), 0)


if __name__ == "__main__":
    unittest.main()
