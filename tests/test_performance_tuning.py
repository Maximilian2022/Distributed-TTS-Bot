"""高速化まわりのテスト (差分キャッシュ検査・実測による GPU 選択・試聴での Modal 除外・接続維持・Agent の非同期化)"""
import array
import ast
import asyncio
import importlib.util
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from src.cache_manager import FULL_SCAN_INTERVAL_SECONDS, INTEGRITY_STATE_FILENAME, CacheManager
from src.config import TTSNodeConfig
from src.database import Database
from src.tts.modal_node import ModalServerlessNode
from src.tts.node_pool import TTSNodePool, background_synthesis, pool_has_ready_node
from src.utils import latency_profiler as lp
from src.utils import text_cleaner

ROOT = Path(__file__).resolve().parent.parent
AGENT_PATH = ROOT / "src" / "web" / "static" / "agent.py"


def write_wav(path, age_seconds=0.0):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(array.array("h", [8000, -8000] * 6000).tobytes())
    if age_seconds:
        ts = time.time() - age_seconds
        os.utime(path, (ts, ts))


class TestIncrementalCacheScan(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cloud, self.local = Path(self._tmp.name, "cloud"), Path(self._tmp.name, "local")
        self.cm = CacheManager(str(self.cloud), voicevox_cache_dir=str(self.local))
        self.cm.db = MagicMock(spec=[])

    async def test_only_changed_files_are_read_after_first_full_scan(self):
        write_wav(self.cloud / "old.wav", age_seconds=86400)
        write_wav(self.local / "old2.wav", age_seconds=86400)
        first = await self.cm.scan_if_due()
        self.assertEqual((first["mode"], first["total_scanned"]), ("full", 2))

        write_wav(self.cloud / "new.wav")
        (self.local / "broken.wav").write_bytes(b"RIFF")
        second = await self.cm.scan_if_due()
        self.assertEqual((second["mode"], second["total_scanned"], second["unchanged"]), ("incremental", 2, 2))
        self.assertEqual(second["removed"], 1)
        self.assertFalse((self.local / "broken.wav").exists())
        self.assertTrue((self.cloud / "new.wav").exists())

    async def test_full_scan_repeats_weekly_and_after_bad_state(self):
        await self.cm.scan_if_due()
        self.assertFalse(self.cm.is_full_integrity_scan_due())
        now = time.time()
        self.cm._save_integrity_state(now, now - FULL_SCAN_INTERVAL_SECONDS - 1)
        self.assertTrue(self.cm.is_full_integrity_scan_due())
        for bad in ("", "[]", '{"last_scan": 1}', f'{{"last_scan": {now + 9e6}, "last_full": {now}}}'):
            (self.cloud / INTEGRITY_STATE_FILENAME).write_text(bad)
            self.assertTrue(self.cm.is_full_integrity_scan_due(), bad)

    async def test_incremental_scan_keeps_last_full_time(self):
        await self.cm.scan_if_due()
        full = self.cm._load_integrity_state()["last_full"]
        await asyncio.sleep(0.01)
        await self.cm.scan_if_due()
        state = self.cm._load_integrity_state()
        self.assertEqual(state["last_full"], full)
        self.assertGreater(state["last_scan"], full)


def gpu_pool(*specs):
    pool = TTSNodePool("voicevox", [])
    for i, (name, vram) in enumerate(specs):
        node = pool.register_or_update(
            TTSNodeConfig(id=f"perf_{name}", url=f"http://10.0.1.{i + 1}:50021", priority=10, max_concurrent=1, enabled=True),
            specs={"gpu": True, "gpu_name": name, "gpu_vram_mb": vram, "engine_running": True},
            hostname=f"perf-{name}",
        )
        node.is_healthy = True
    return pool


class TestMeasuredGpuRanking(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.profiler = lp.EngineLatencyProfiler()
        p = patch("src.tts.node_pool.latency_profiler", self.profiler)
        p.start()
        self.addCleanup(p.stop)
        self.pool = gpu_pool(("GTX 1080 Ti", 11264), ("RTX 3090", 24576))
        self.old, self.new = self.pool.nodes

    def _feed(self, node, ms, text_len=20, n=6):
        for _ in range(n):
            self.profiler.record_synth(node, text_len, ms, engine_name="voicevox")

    def _first(self, text_len=20):
        return self.pool._order_available_nodes(self.pool.nodes, text_len=text_len)[0]

    def test_score_is_used_until_both_are_measured(self):
        self.assertIs(self._first(), self.new)
        self._feed(self.old, 200)
        self.assertIsNone(self.profiler.measured_speed_ranks(self.pool.nodes, 20, engine_name="voicevox"))

    def test_faster_measured_gpu_wins(self):
        self._feed(self.old, 200)
        self._feed(self.new, 350)
        self.assertIs(self._first(), self.old)
        # ほかの長さの実測は流用しない
        self.assertIsNone(self.profiler.measured_speed_ranks(self.pool.nodes, 28, engine_name="voicevox"))

    def test_small_difference_falls_back_to_score(self):
        self._feed(self.old, 200)
        self._feed(self.new, 220)
        self.assertIs(self._first(), self.new)

    def test_slowdown_and_stale_samples_switch_back(self):
        self._feed(self.old, 200, n=9)
        self._feed(self.new, 350, n=9)
        self._feed(self.old, 1200, n=5)
        self.assertIs(self._first(), self.new)
        prof = self.profiler.get_or_create(self.old, engine_name="voicevox")
        with patch.object(lp.time, "time", return_value=time.time() + lp.MEASURED_MAX_AGE_SECONDS + 1):
            self.assertIsNone(prof.measured_ms(20))

    def test_busy_gpu_is_still_avoided(self):
        self._feed(self.old, 200)
        self._feed(self.new, 350)
        self.old.active_count = 1
        self.assertIs(self._first(), self.new)

    def test_restored_history_does_not_count_as_recent(self):
        prof = self.profiler.get_or_create(self.old, engine_name="voicevox")
        for _ in range(8):
            self.profiler.record_synth(self.old, 20, 200, engine_name="voicevox", live=False)
        self.assertIsNone(prof.measured_ms(20))
        self.assertEqual(prof.sample_count, 8)

    def test_aging_returns_to_own_class_prior(self):
        prof = self.profiler.get_or_create(self.old, engine_name="voicevox")
        base, rate = prof._resolve_prior()
        prof.base_latency_ms, prof.ms_per_char, prof.sample_count = base, rate, 5
        prof.last_updated = time.time() - 10 * 7200
        prof._maybe_apply_aging()
        self.assertAlmostEqual(prof.ms_per_char, rate, delta=0.1)
        self.assertAlmostEqual(prof.base_latency_ms, base, delta=0.1)


def modal_node(**overrides):
    rec = {
        "worker_id": "mw_bbbbbbbbbbbb", "label": "Modal", "endpoint_url": "https://workspace--app-web.modal.run",
        "proxy_key": "wk-test", "proxy_secret": "ws-test", "engines": ["voicevox"], "status": "deployed",
        "routing_mode": "primary_gpu", "monthly_budget_usd": 10.0,
    }
    rec.update(overrides)
    node = ModalServerlessNode(rec)
    node._warm_until_monotonic = time.monotonic() + 60
    node.kick_cold_start = MagicMock(return_value=True)
    return node


class TestBackgroundSynthesisSkipsModal(unittest.IsolatedAsyncioTestCase):
    def _pool(self, **overrides):
        pool, node = TTSNodePool("voicevox", []), modal_node(**overrides)
        pool.add_node(node)
        return pool, node

    async def test_preview_does_not_use_or_boot_modal(self):
        pool, node = self._pool()
        self.assertTrue(pool_has_ready_node(pool))
        with background_synthesis():
            self.assertFalse(pool_has_ready_node(pool, include_cold=True))
            self.assertFalse(pool.has_active_external_gpu_node())
            started = time.monotonic()
            self.assertIsNone(await pool.acquire_node(timeout=3.0, text_len=8))
            self.assertLess(time.monotonic() - started, 0.5, "使えないノードを待ち続けない")
            self.assertIsNone(pool.peek_best_node())
            node._warm_until_monotonic = 0.0
            pool.kick_cold_nodes()
            # 途中で作ったタスクにも引き継がれる
            self.assertIsNone(await asyncio.create_task(pool.acquire_node(timeout=0.2, text_len=8)))
        node.kick_cold_start.assert_not_called()

    async def test_live_reading_and_opted_in_worker_use_modal(self):
        pool, node = self._pool()
        self.assertIs((await pool.acquire_node(timeout=0.2, text_len=8)).node, node)
        pool, node = self._pool(allow_background=True)
        with background_synthesis():
            self.assertIs((await pool.acquire_node(timeout=0.2, text_len=8)).node, node)
            node.update_from_record({"allow_background": False})
            self.assertFalse(pool_has_ready_node(pool))

    async def test_setting_is_saved_and_old_database_is_migrated(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "t.db")
            db = Database(path)
            await db.init_db()
            made = await db.create_modal_worker(1, "o", "l", "ak-12345678", "as-12345678")
            self.assertIs(made["allow_background"], False)
            await db.close()
            with sqlite3.connect(path) as con:
                con.execute("ALTER TABLE modal_workers DROP COLUMN allow_background")
            db = Database(path)
            await db.init_db()
            self.assertIs((await db.get_modal_worker(made["worker_id"]))["allow_background"], False)
            await db.update_modal_worker(made["worker_id"], {"allow_background": True})
            self.assertIs((await db.get_modal_worker(made["worker_id"]))["allow_background"], True)
            await db.close()


class TestCloudKeepAlive(unittest.IsolatedAsyncioTestCase):
    async def test_connections_outlive_the_gap_between_utterances(self):
        from src.tts.azure_tts import AzureTTSClient
        from src.tts.google_tts import GoogleTTSClient
        for cls in (AzureTTSClient, GoogleTTSClient):
            client = cls.__new__(cls)
            client._session, client.timeout_seconds = None, 5.0
            session = await client._get_session()
            self.assertGreaterEqual(session.connector._keepalive_timeout, 60.0, cls.__name__)
            await session.close()


class TestSplitDiagnostics(unittest.TestCase):
    def test_reports_time_stopped_by_cpu_limit(self):
        with tempfile.NamedTemporaryFile("w", suffix=".stat") as f:
            f.write("usage_usec 5\nnr_throttled 2\nthrottled_usec 250000\n")
            f.flush()
            with patch.object(text_cleaner, "_CGROUP_CPU_STAT", f.name):
                self.assertEqual(text_cleaner._read_cpu_throttled_ms(), 250.0)
        with patch.object(text_cleaner, "_CGROUP_CPU_STAT", "/nonexistent"):
            self.assertEqual(text_cleaner._read_cpu_throttled_ms(), 0.0)


class TestAgentDoesNotBlock(unittest.IsolatedAsyncioTestCase):
    BLOCKING = {
        "subprocess.run", "run_docker_cmd", "get_resource_usage", "get_effective_hostname", "get_local_image_id",
        "shutil.rmtree", "time.sleep", "self.stop_engine", "agent.stop_engine", "docker_api.remove_container",
        "docker_api.exec_cmd", "docker_api.get_container_logs", "WorkerAgent._atomic_promote_dir",
    }

    def test_no_blocking_call_directly_in_async_functions(self):
        found = []

        def walk(node, owner):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.AsyncFunctionDef):
                    walk(child, child.name)
                elif isinstance(child, (ast.FunctionDef, ast.Lambda)):
                    walk(child, None)
                else:
                    if owner and isinstance(child, ast.Call) and ast.unparse(child.func) in self.BLOCKING:
                        found.append(f"{child.lineno} {owner}: {ast.unparse(child.func)}")
                    walk(child, owner)

        walk(ast.parse(AGENT_PATH.read_text(encoding="utf-8")), None)
        self.assertEqual(found, [])

    def _agent(self):
        spec = importlib.util.spec_from_file_location("agent_perf_test", AGENT_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        agent = module.WorkerAgent.__new__(module.WorkerAgent)
        agent._starting_engines, agent.last_used_time, agent.ram_manager = set(), {}, None
        agent.engine_healthy, agent.engine_fail_count, agent.engine_restart_count = {}, {}, {}
        agent._wait_engine_healthy = AsyncMock(return_value=True)
        return module, agent

    async def test_start_waits_for_a_stop_in_progress(self):
        module, agent = self._agent()
        running, release, calls = [True], threading.Event(), []

        def docker(*args):
            calls.append(args[0])
            if args[0] == "stop":
                release.wait(5)
                running[0] = False
            else:
                running[0] = True
            return 0, ""

        with patch.object(module, "run_docker_cmd", docker), \
                patch.object(module, "is_container_running", lambda c: running[0]):
            stop = asyncio.create_task(agent.stop_engine_async("voicevox"))
            await asyncio.sleep(0.05)
            start = asyncio.create_task(agent.start_engine("voicevox"))
            await asyncio.sleep(0.05)
            self.assertFalse(start.done(), "止まりかけのコンテナを起動済みと答えない")
            release.set()
            self.assertEqual(await asyncio.gather(stop, start), [True, True])
        self.assertEqual(calls, ["stop", "start"])
        self.assertTrue(running[0])


if __name__ == "__main__":
    unittest.main()
