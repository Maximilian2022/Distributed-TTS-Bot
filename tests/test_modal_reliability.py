"""Modal ワーカーとノードプールの信頼性テスト (隔離と復帰・未起動ノードの扱い・課金計上・予算復帰・作業の排他・起動処理)"""
import asyncio
import io
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp.test_utils import AioHTTPTestCase

from src.cache_manager import CacheManager
from src.cloud.modal_app_template import build_modal_deploy_bundle
from src.cloud.modal_deployer import ModalDeployer
from src.config import AppConfig, TTSNodeConfig
from src.database import Database
from src.tts.base import EngineScopedTTSError, TTSConnectionError
from src.tts.manager import TTSManager
from src.tts.modal_node import ModalServerlessNode, current_utc_year_month
from src.tts.node_pool import ResizableSemaphore, TTSNodePool, pool_has_ready_node
from src.web.server import WebServer

ENDPOINT = "https://workspace--app-web.modal.run"


def modal_record(**overrides):
    rec = {
        "worker_id": "mw_aaaaaaaaaaaa",
        "label": "Modal",
        "endpoint_url": ENDPOINT,
        "proxy_key": "wk-test",
        "proxy_secret": "ws-test",
        "engines": ["voicevox", "coeiroink"],
        "synced_models": ["tsukuyomi"],
        "status": "deployed",
        "routing_mode": "primary_gpu",
        "monthly_budget_usd": 10.0,
    }
    rec.update(overrides)
    return rec


def make_warm(node, seconds=60.0):
    node._warm_until_monotonic = time.monotonic() + seconds


class FakeResponse:
    def __init__(self, status=200, body=b"", text="", payload=None, delay=0.0):
        self.status, self._body, self._text, self._payload, self._delay = status, body, text, payload, delay
        self.headers = {"X-Audio-Format": "wav"}

    async def __aenter__(self):
        await asyncio.sleep(self._delay)
        return self

    async def __aexit__(self, *args):
        return False

    async def read(self):
        return self._body

    async def text(self):
        return self._text

    async def json(self):
        return self._payload


def use_response(node, response):
    session = MagicMock()
    session.closed = True
    session.post = MagicMock(return_value=response)
    session.get = MagicMock(return_value=response)
    node._get_http_session = AsyncMock(return_value=session)
    return session


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)


class TestModalNodeFailures(unittest.IsolatedAsyncioTestCase):
    async def test_recovers_after_cooldown_and_backoff_grows(self):
        node = ModalServerlessNode(modal_record())
        waits = []
        for _ in range(3):
            node.mark_failed(reason="x")
            self.assertFalse(node.is_available)
            waits.append(node.unhealthy_until - time.time())
            node.unhealthy_until = time.time() - 1
            self.assertTrue(node.is_available, "隔離時間が過ぎたら再試行できること")
        self.assertLess(waits[0], waits[1])
        self.assertLess(waits[1], waits[2])
        node.mark_success()
        self.assertEqual(node._consecutive_failures, 0)

    async def test_engine_error_keeps_other_engines(self):
        node = ModalServerlessNode(modal_record())
        pool = TTSNodePool("coeiroink", [])
        pool.add_node(node)
        make_warm(node)
        use_response(node, FakeResponse(502, text="coeiroink synthesis 500"))
        lease = await pool.acquire_node(timeout=0.2, model_name="tsukuyomi")
        with self.assertRaises(EngineScopedTTSError):
            async with lease as n:
                await n.synthesize("coeiroink", "x", "tsukuyomi_1")
        self.assertTrue(node.is_available)
        self.assertFalse(node.supports_model("coeiroink", "tsukuyomi"))
        self.assertTrue(node.supports_model("voicevox", None))

    async def test_platform_error_is_node_level(self):
        node = ModalServerlessNode(modal_record())
        use_response(node, FakeResponse(404, text="modal-http: invalid function call"))
        with self.assertRaises(TTSConnectionError):
            await node.synthesize("voicevox", "x", "3")
        self.assertEqual(node.est_cost_usd, 0.0)

    async def test_ping_reports_failed_engine(self):
        node = ModalServerlessNode(modal_record())
        use_response(node, FakeResponse(200, payload={"ok": True, "failed_engines": {"coeiroink": "exit 1"}}))
        self.assertTrue(await node.warmup_ping())
        self.assertTrue(node.is_warm)
        self.assertFalse(node.supports_model("coeiroink", "tsukuyomi"))
        self.assertTrue(node.supports_model("voicevox", None))

    async def test_failed_boot_is_isolated(self):
        node = ModalServerlessNode(modal_record())
        use_response(node, FakeResponse(500, text="boot error"))
        self.assertFalse(await node.warmup_ping())
        self.assertFalse(node.is_available)
        self.assertGreater(node.unhealthy_until - time.time(), 500)

    async def test_models_need_redeploy_before_use(self):
        node = ModalServerlessNode(modal_record(synced_models=["tsukuyomi", "lilinmodel"], deployed_models=["tsukuyomi"]))
        self.assertTrue(node.supports_model("coeiroink", "tsukuyomi"))
        self.assertFalse(node.supports_model("coeiroink", "lilinmodel"))


class TestModalBilling(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_request_is_billed(self):
        node = ModalServerlessNode(modal_record())
        use_response(node, FakeResponse(200, delay=30))
        task = asyncio.create_task(node.synthesize("voicevox", "x", "3"))
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await settle()
        self.assertGreater(node.est_cost_usd, 0.0)
        self.assertEqual(node.request_count, 0)
        self.assertFalse(node.is_warm, "起動を確認できていないので起動済み扱いにしない")

    async def test_overlapping_requests_bill_each_container(self):
        two = ModalServerlessNode(modal_record(max_containers=2, scaledown_seconds=90))
        self.assertAlmostEqual(two._consume_billing_window(100.0, 110.0), 100.0)
        self.assertAlmostEqual(two._consume_billing_window(105.0, 115.0), 100.0)
        # 空いたコンテナの再利用は延びた分だけ
        self.assertAlmostEqual(two._consume_billing_window(120.0, 121.0), 6.0)
        one = ModalServerlessNode(modal_record(max_containers=1, scaledown_seconds=90))
        one._consume_billing_window(100.0, 110.0)
        self.assertAlmostEqual(one._consume_billing_window(105.0, 115.0), 5.0)

    async def test_month_change_resets_metered_cost(self):
        node = ModalServerlessNode(modal_record(usage_year_month="2000-01", api_metered_cost_usd=12.0, est_cost_usd=12.5))
        now = time.monotonic()
        await node._record_billing_window(now, now + 1, 500)
        self.assertFalse(node.budget_paused)
        self.assertLess(node.effective_cost_usd, 1.0)


class TestPoolRouting(unittest.IsolatedAsyncioTestCase):
    def _pool(self, local=1, max_concurrent=1, **modal):
        pool = TTSNodePool("voicevox", [])
        for i in range(local):
            node = pool.register_or_update(
                TTSNodeConfig(id=f"gpu{i}", url=f"http://10.0.0.{i + 1}:50021", priority=10, max_concurrent=max_concurrent, enabled=True),
                specs={"gpu": True, "gpu_name": f"RTX {i}", "engine_running": True},
                hostname=f"gpu{i}",
            )
            node.is_healthy = True
        modal_node = ModalServerlessNode(modal_record(**modal))
        modal_node.kick_cold_start = MagicMock(return_value=True)
        pool.add_node(modal_node)
        return pool, modal_node

    async def test_cold_modal_is_not_chosen_while_gpu_exists(self):
        pool, modal = self._pool(local=2)
        first = await pool.acquire_node(timeout=0.2, text_len=8, prefer_earliest_finish=True)
        async with first:
            second = await pool.acquire_node(timeout=0.2, text_len=8, prefer_earliest_finish=True)
            self.assertIsNot(second.node, modal)
            modal.kick_cold_start.assert_not_called()

    async def test_overflow_boots_modal_in_background(self):
        pool, modal = self._pool(local=1)
        lease = await pool.acquire_node(timeout=0.2, text_len=8)
        async with lease:
            waiting = asyncio.create_task(pool.acquire_node(timeout=0.3, text_len=8))
            await asyncio.sleep(0.05)
            modal.kick_cold_start.assert_called()
            make_warm(modal)
            overflow = await waiting
        if overflow is not None:
            self.assertIs(overflow.node, modal)
        async with lease.pool.nodes[0].semaphore:
            again = await pool.acquire_node(timeout=0.3, text_len=8)
            self.assertIs(again.node, modal, "起動済みになった Modal はあふれ先になる")

    async def test_cold_modal_is_used_when_alone(self):
        pool, modal = self._pool(local=0)
        lease = await pool.acquire_node(timeout=0.2, text_len=8)
        self.assertIs(lease.node, modal)

    async def test_ready_check_ignores_cold_and_other_guild(self):
        pool, modal = self._pool(local=0, exclusive_guild_id="111")
        make_warm(modal)
        self.assertFalse(pool_has_ready_node(pool))
        self.assertFalse(pool.has_active_external_gpu_node(222))
        self.assertTrue(pool_has_ready_node(pool, 111))
        self.assertTrue(pool.has_active_external_gpu_node(111))
        modal._warm_until_monotonic = 0.0
        self.assertFalse(pool_has_ready_node(pool, 111))
        self.assertTrue(pool_has_ready_node(pool, 111, include_cold=True))

    async def test_resize_keeps_borrowed_slots(self):
        sem = ResizableSemaphore(2)
        await sem.acquire()
        await sem.acquire()
        sem.resize(-1)
        sem.release()
        self.assertTrue(sem.locked(), "減らした分は返却時に回収する")
        sem.release()
        self.assertFalse(sem.locked())
        sem.resize(1)
        await sem.acquire()
        await sem.acquire()
        self.assertTrue(sem.locked())

    async def test_unregister_waits_for_running_request(self):
        node = ModalServerlessNode(modal_record())
        node.close = AsyncMock()
        node.active_count = 1
        task = asyncio.create_task(node.drain_and_close(timeout=5))
        await asyncio.sleep(0.05)
        node.close.assert_not_awaited()
        node.active_count = 0
        await asyncio.wait_for(task, 2)
        node.close.assert_awaited_once()


class TestModalJobs(AioHTTPTestCase):
    async def get_application(self):
        self.tmp = tempfile.TemporaryDirectory()
        config = AppConfig()
        config.db_path = os.path.join(self.tmp.name, "bot.db")
        self.db = Database(config.db_path)
        await self.db.init_db()
        tts = MagicMock()
        tts.ws_worker_nodes = {}
        tts.modal_worker_nodes = {}
        for name in ("voicevox_pool", "sharevox_pool", "coeiroink_pool"):
            pool = MagicMock()
            pool.nodes = []
            pool.get_status.return_value = []
            setattr(tts, name, pool)
        self.web_server = WebServer(bot=MagicMock(), config=config, database=self.db, cache_manager=MagicMock(), tts_manager=tts)
        self.deployer = self.web_server.modal_deployer
        self.web_server._get_pinned_coeiroink_dirs = AsyncMock(return_value=[])
        return self.web_server.app

    async def asyncSetUp(self):
        await super().asyncSetUp()
        user = {"user_id": "1001", "username": "alice"}
        for p in (
            patch.object(self.web_server.auth, "get_current_user", return_value=user),
            patch.object(self.web_server, "_is_admin_user", new=AsyncMock(return_value=False)),
        ):
            p.start()
            self.addCleanup(p.stop)
        created = await self._create_worker()
        self.wid = created["worker_id"]

    async def _create_worker(self, **kwargs):
        rec = await self.db.create_modal_worker(
            discord_user_id=1001, owner_name="alice", label="m", token_id="ak-test1234567", token_secret="as-test1234567",
            engines=["voicevox", "coeiroink"], **kwargs,
        )
        await self.db.update_modal_worker(rec["worker_id"], {"status": "deployed", "endpoint_url": ENDPOINT})
        return rec

    async def asyncTearDown(self):
        await super().asyncTearDown()
        await self.db.close()
        self.tmp.cleanup()

    async def _status(self):
        return (await self.db.get_modal_worker(self.wid))["status"]

    async def _finish_jobs(self):
        await asyncio.gather(*list(self.web_server._modal_deploy_tasks.values()))
        self.assertNotIn(self.wid, self.web_server._modal_jobs)

    def _stub_deploy(self, **deploy):
        self.deployer.ensure_proxy_token = AsyncMock(
            return_value={"proxy_token_id": "wk-1", "proxy_key": "wk-1", "proxy_secret": "ws-1"}
        )
        self.deployer.sync_coeiroink_models = AsyncMock(return_value={"synced_models": ["tsukuyomi"]})
        self.deployer.deploy_worker = AsyncMock(**(deploy or {"return_value": {"endpoint_url": ENDPOINT, "log": "", "template_version": "t"}}))
        self.deployer.stop_worker = AsyncMock(return_value=(True, "ok"))

    async def test_sync_restores_deployed_on_success_and_failure(self):
        for mock in (AsyncMock(return_value={"synced_models": ["m1"]}), AsyncMock(side_effect=RuntimeError("net"))):
            self.deployer.sync_coeiroink_models = mock
            resp = await self.client.post(f"/api/modal/workers/{self.wid}/sync-models")
            self.assertEqual(resp.status, 202)
            await self._finish_jobs()
            self.assertEqual(await self._status(), "deployed")

    async def test_failed_redeploy_keeps_previous_status(self):
        self._stub_deploy(side_effect=RuntimeError("build failed"))
        resp = await self.client.post(f"/api/modal/workers/{self.wid}/deploy")
        self.assertEqual(resp.status, 202)
        await self._finish_jobs()
        rec = await self.db.get_modal_worker(self.wid)
        self.assertEqual(rec["status"], "deployed")
        self.assertIn("build failed", rec["last_error"])

    async def test_operations_are_exclusive(self):
        gate = asyncio.Event()

        async def slow_sync(*args, **kwargs):
            await gate.wait()
            return {"synced_models": []}

        self.deployer.sync_coeiroink_models = slow_sync
        base = f"/api/modal/workers/{self.wid}"
        self.assertEqual((await self.client.post(f"{base}/sync-models")).status, 202)
        self.assertEqual((await self.client.post(f"{base}/deploy")).status, 409)
        self.assertEqual((await self.client.post(f"{base}/stop")).status, 409)
        self.assertEqual((await self.client.delete(base)).status, 409)
        gate.set()
        await self._finish_jobs()

    async def test_budget_resume_redeploys(self):
        self._stub_deploy()
        await self.db.update_modal_worker(self.wid, {"status": "budget_paused"})
        ym = current_utc_year_month()
        self.assertEqual(await self.web_server.resume_budget_paused_modal_workers(ym), [self.wid])
        await self._finish_jobs()
        self.deployer.deploy_worker.assert_awaited_once()
        self.assertEqual(await self._status(), "deployed")

    async def test_failed_resume_stays_paused_and_waits(self):
        self._stub_deploy(side_effect=RuntimeError("x"))
        await self.db.update_modal_worker(self.wid, {"status": "budget_paused"})
        ym = current_utc_year_month()
        await self.web_server.resume_budget_paused_modal_workers(ym)
        await self._finish_jobs()
        self.assertEqual(await self._status(), "budget_paused")
        self.assertEqual(await self.web_server.resume_budget_paused_modal_workers(ym), [])

    async def test_deploy_is_refused_over_budget(self):
        await self.db.record_modal_usage(self.wid, current_utc_year_month(), 1.0, 99.0, 0.0)
        resp = await self.client.post(f"/api/modal/workers/{self.wid}/deploy")
        self.assertEqual(resp.status, 409)
        self.assertEqual(await self._status(), "deployed")

    async def test_restart_restores_status_before_job(self):
        await self.db.update_modal_worker(self.wid, {"status": "syncing_models", "status_before_job": "deployed"})
        first = await self._create_worker()
        await self.db.update_modal_worker(first["worker_id"], {"status": "deploying", "status_before_job": "registered"})
        await self.db.recover_interrupted_modal_deployments()
        self.assertEqual(await self._status(), "deployed")
        self.assertEqual((await self.db.get_modal_worker(first["worker_id"]))["status"], "error")

    async def test_patch_during_sync_keeps_live_node_available(self):
        node = ModalServerlessNode(modal_record(worker_id=self.wid))
        self.web_server.tts_manager.modal_worker_nodes[self.wid] = node
        await self.db.update_modal_worker(self.wid, {"status": "syncing_models"})
        resp = await self.client.patch(f"/api/modal/workers/{self.wid}", json={"label": "new"})
        self.assertEqual(resp.status, 200)
        self.assertEqual(node.label, "new")
        self.assertTrue(node.is_available)

    async def test_failed_teardown_keeps_record_until_forced(self):
        self.deployer.teardown_worker = AsyncMock(return_value={"warnings": ["app stop failed"]})
        resp = await self.client.delete(f"/api/modal/workers/{self.wid}")
        self.assertEqual(resp.status, 502)
        self.assertTrue((await resp.json())["can_force"])
        self.assertIsNotNone(await self.db.get_modal_worker(self.wid))
        resp = await self.client.delete(f"/api/modal/workers/{self.wid}?force=1")
        self.assertEqual(resp.status, 200)
        self.assertIsNone(await self.db.get_modal_worker(self.wid))

    async def test_workspace_cost_is_split_between_workers(self):
        other = await self._create_worker()
        ym = current_utc_year_month()
        await self.db.record_modal_usage(self.wid, ym, 1.0, 3.0, 0.0)
        await self.db.record_modal_usage(other["worker_id"], ym, 1.0, 1.0, 0.0)
        self.deployer.fetch_billing_summary = AsyncMock(
            return_value={"metered_cost_usd": 8.0, "billed_cost_usd": 0.0, "credits_usd": 8.0}
        )
        await self.web_server.sync_all_modal_workers_billing()
        self.deployer.fetch_billing_summary.assert_awaited_once()
        self.assertAlmostEqual((await self.db.get_modal_worker(self.wid))["api_metered_cost_usd"], 6.0)
        self.assertAlmostEqual((await self.db.get_modal_worker(other["worker_id"]))["api_metered_cost_usd"], 2.0)


class TestModalMigration(unittest.IsolatedAsyncioTestCase):
    async def test_old_table_is_migrated_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bot.db")
            db = Database(path)
            await db.init_db()
            rec = await db.create_modal_worker(1, "a", "m", "ak-test1234567", "as-test1234567")
            await db.update_modal_worker(rec["worker_id"], {"status": "deployed", "synced_models": ["m1"]})
            await db.close()
            con = sqlite3.connect(path)
            con.execute("ALTER TABLE modal_workers DROP COLUMN status_before_job")
            con.execute("ALTER TABLE modal_workers DROP COLUMN deployed_models_json")
            con.execute("UPDATE modal_workers SET last_deployed_at = '2026-12-28 13:00:00'")
            expected = con.execute("SELECT datetime('2026-12-28 13:00:00', 'utc')").fetchone()[0]
            con.commit()
            con.close()
            for _ in range(2):
                db = Database(path)
                await db.init_db()
                migrated = await db.get_modal_worker(rec["worker_id"])
                await db.close()
                self.assertEqual(migrated["deployed_models"], ["m1"])
                self.assertEqual(str(migrated["last_deployed_at"]), expected)


class TestGeneratedModalApp(unittest.TestCase):
    """生成したアプリを modal の代用品で読み込み、起動処理だけを動かす"""

    def _load(self, engines, **kwargs):
        def passthrough(*args, **kw):
            return lambda obj: obj

        modal = MagicMock()
        modal.enter = modal.asgi_app = passthrough
        modal.App.return_value.cls = passthrough
        src = build_modal_deploy_bundle("ttsbot-modal-test", "ttsbot-ci-test", engines=engines, **kwargs)["modal_app.py"]
        scope = {"__name__": "modal_app_test"}
        with patch.dict(sys.modules, {"modal": modal}):
            exec(compile(src, "<modal_app>", "exec"), scope)
        scope["_link_coeiroink_volume_models"] = lambda: ([], {})
        scope["_start_engine"] = lambda name: MagicMock(**{"poll.return_value": None})
        scope["_warmup_vv_like"] = lambda *a: None
        scope["_print_engine_log"] = MagicMock()
        return scope, scope["TTSBotModalNode"]()

    def test_one_failed_engine_does_not_stop_others(self):
        scope, node = self._load(["voicevox", "coeiroink", "sharevox"])

        def wait(url, *args):
            time.sleep(0.2)
            if "50025" in url:
                raise RuntimeError("exited")
            return 0.2

        scope["_wait_http"] = wait
        started = time.monotonic()
        node.boot_and_warmup()
        self.assertLess(time.monotonic() - started, 0.5, "並列に起動すること")
        self.assertEqual(sorted(node.procs), ["coeiroink", "voicevox"])
        self.assertEqual(list(node.failed_engines), ["sharevox"])
        scope["_print_engine_log"].assert_called_once_with("sharevox")

    def test_all_engines_failed_raises(self):
        scope, node = self._load(["voicevox"])
        scope["_wait_http"] = MagicMock(side_effect=RuntimeError("exited"))
        with self.assertRaises(RuntimeError):
            node.boot_and_warmup()

    def test_dead_process_is_detected_immediately(self):
        scope, _ = self._load(["voicevox"])
        proc = MagicMock(returncode=1, **{"poll.return_value": 1})
        with self.assertRaisesRegex(RuntimeError, "exited"):
            scope["_wait_http"]("http://127.0.0.1:1/version", 5.0, proc)

    def test_sharevox_has_its_own_packages_and_cuda11(self):
        """依存パッケージと CUDA 11 が無いと SHAREVOX は起動直後に終了する。設定はほかのエンジンへ波及させない"""
        dockerfile = build_modal_deploy_bundle("ttsbot-modal-t", "ttsbot-ci-t", engines=["voicevox", "sharevox"])["Dockerfile"]
        self.assertIn("site-packages /opt/sharevox_pkgs", dockerfile)
        for lib in ("libcublas.so.11", "libcudart.so.11.0", "libcufft.so.10", "libcudnn.so.8", "libffi.so.7", "libssl.so.1.1"):
            self.assertIn(lib, dockerfile)
        scope, _ = self._load(["voicevox", "sharevox"])
        with patch("subprocess.Popen") as popen, \
             patch("builtins.open", side_effect=lambda *a, **k: io.StringIO()), \
             patch.dict(os.environ, {"PYTHONPATH": "/pkg", "LD_LIBRARY_PATH": "/usr/local/cuda/lib64"}):
            scope["_start_sharevox"]()
            sv_env = popen.call_args.kwargs["env"]
            scope["_start_voicevox"]()
            vv_env = popen.call_args.kwargs["env"]
        self.assertEqual(sv_env["PYTHONPATH"], "/opt/sharevox_pkgs")
        self.assertEqual(sv_env["LD_LIBRARY_PATH"], "/opt/sharevox_libs:/usr/local/cuda/lib64")
        self.assertEqual(vv_env["PYTHONPATH"], "/pkg")
        self.assertNotIn("sharevox", vv_env["LD_LIBRARY_PATH"])

    def test_bundled_model_is_not_copied_to_nvme(self):
        scope, _ = self._load(["coeiroink"])
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("bundled", "added"):
                os.makedirs(os.path.join(tmp, "volume", name))
            os.makedirs(os.path.join(tmp, "ci", "speaker_info", "bundled"))
            os.symlink(os.path.join(tmp, "volume", "added"), os.path.join(tmp, "ci", "speaker_info", "added"))
            scope.update(CI_VOLUME_MOUNT=f"{tmp}/volume", CI_DIR=f"{tmp}/ci", CI_NVME_CACHE_DIR=f"{tmp}/nvme")
            self.assertTrue(scope["_promote_coeiroink_model_to_nvme"]("bundled"))
            self.assertFalse(os.path.exists(f"{tmp}/nvme/bundled"))
            self.assertTrue(scope["_promote_coeiroink_model_to_nvme"]("added"))
            self.assertEqual(os.readlink(f"{tmp}/ci/speaker_info/added"), f"{tmp}/nvme/added")
        self.assertEqual(scope["_nvme_cached"], {"bundled", "added"})

    def test_model_set_changes_generated_code(self):
        def source(models):
            return build_modal_deploy_bundle("ttsbot-modal-t", "ttsbot-ci-t", engines=["coeiroink"], synced_models=models)["modal_app.py"]

        self.assertEqual(source(["a", "b"]), source(["b", "a"]))
        self.assertNotEqual(source(["a"]), source(["a", "b"]))


class TestDeployerAndHelpers(unittest.IsolatedAsyncioTestCase):
    async def test_unusable_proxy_token_is_reissued(self):
        deployer = ModalDeployer()
        results = iter([(1, "not found"), (0, "ok")])

        async def cli(*args, **kwargs):
            return next(results)

        deployer._run_modal_cli = cli
        proc = MagicMock(returncode=0)
        proc.communicate = AsyncMock(return_value=(b'{"Modal-Key": "wk-new12345", "Modal-Secret": "ws-new12345"}', b""))
        with patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc)):
            info = await deployer.ensure_proxy_token(
                "ak-1234567890", "as-1234567890", "mw_1", existing_proxy_token_id="wk-old12345",
                existing_proxy_key="wk-old12345", existing_proxy_secret="ws-old12345",
            )
        self.assertEqual(info["proxy_key"], "wk-new12345")

    async def test_heartbeat_loop_calls_resume_handler(self):
        node = SimpleNamespace(roll_month=MagicMock())
        pool = MagicMock()
        manager = SimpleNamespace(
            voicevox_pool=pool, sharevox_pool=pool, coeiroink_pool=pool, ws_worker_nodes={},
            modal_worker_nodes={"w": node}, modal_resume_handler=AsyncMock(return_value=[]), db=None,
        )
        task = asyncio.create_task(TTSManager.start_heartbeat_monitor(manager, interval_sec=0.01))
        await asyncio.sleep(0.1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        manager.modal_resume_handler.assert_awaited_with(current_utc_year_month())
        node.roll_month.assert_called_with(current_utc_year_month())

    async def test_cache_exists_does_not_count_hits(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = CacheManager.__new__(CacheManager)
            from pathlib import Path
            cache.cache_dir = cache.voicevox_cache_dir = Path(tmp)
            cache._get_l1 = lambda key: None
            cache.get_file_path = lambda key, provider="azure": Path(tmp) / key
            (Path(tmp) / "a.wav").write_bytes(b"x" * 100)
            (Path(tmp) / "empty.wav").write_bytes(b"")
            self.assertTrue(await cache.exists("a.wav"))
            self.assertFalse(await cache.exists("empty.wav"))
            self.assertFalse(await cache.exists("none.wav"))


if __name__ == "__main__":
    unittest.main()
