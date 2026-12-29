"""Modal ワーカーの仕事終了・スリープ後自動更新の単体テスト"""

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.cloud.modal_app_template import MODAL_APP_TEMPLATE_VERSION
from src.cloud.modal_deployer import ModalDeployer
from src.config import TTSNodeConfig
from src.tts.modal_node import ModalServerlessNode
from src.tts.node_pool import TTSNode, TTSNodePool
from src.web.server import WebServer


def _make_record(**overrides):
    rec = {
        "worker_id": "mw_autoupd001",
        "discord_user_id": 123456789012345678,
        "owner_name": "TestUser",
        "label": "AutoModal",
        "is_admin_worker": True,
        "app_name": "ttsbot-modal-autoupd001",
        "volume_name": "ttsbot-ci-autoupd001",
        "endpoint_url": "https://ws--ttsbot-modal-autoupd001-ttsbotmodalnode-api.us-east.modal.run",
        "proxy_token_id": "wk-testkey123",
        "proxy_key": "wk-testkey123",
        "proxy_secret": "ws-testsec123",
        "token_id": "ak-testtoken1234",
        "token_secret": "as-testsecret1234",
        "engines": ["voicevox", "coeiroink"],
        "coeiroink_sync_mode": "all",
        "synced_models": ["amitaro-10.0"],
        "deployed_models": ["amitaro-10.0"],
        "deployed_template_version": MODAL_APP_TEMPLATE_VERSION,
        "gpu_type": "T4",
        "scaledown_seconds": 90,
        "max_containers": 1,
        "routing_mode": "burst_only",
        "monthly_budget_usd": 28.0,
        "auto_resume_monthly": True,
        "allow_background": False,
        "enabled": True,
        "status": "deployed",
    }
    rec.update(overrides)
    return rec


def _make_model_dir(root: Path, name: str, with_metas: bool = True) -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    if with_metas:
        (d / "metas.json").write_text(json.dumps({"speakerUuid": "11111111-2222-3333-4444-555555555555"}), encoding="utf-8")
    return d


def _make_web_server(rec: dict, node: ModalServerlessNode):
    ws = WebServer.__new__(WebServer)
    ws.modal_deployer = ModalDeployer()
    ws._modal_deploy_tasks = {}
    ws._modal_jobs = set()
    ws._modal_resume_attempts = {}
    ws._modal_auto_update_cooldown = {}
    ws._modal_auto_update_checked_marker = {}
    ws.db = MagicMock()
    ws.db.get_modal_worker = AsyncMock(return_value=dict(rec))
    ws.db.update_modal_worker = AsyncMock()
    ws.db.clear_modal_budget_paused = AsyncMock()
    ws.db.get_pinned_coeiroink_speaker_ids = AsyncMock(return_value=[])
    ws.config = SimpleNamespace(voices={})
    ws.tts_manager = SimpleNamespace(
        modal_worker_nodes={node.worker_id: node},
        register_modal_worker_node=MagicMock(),
    )
    return ws


class TestModalAutoUpdate(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fake_time = SimpleNamespace(
            time=time.time,
            sleep=time.sleep,
            monotonic=lambda: 1000.0,
            perf_counter=time.perf_counter,
            gmtime=time.gmtime,
            localtime=time.localtime,
            strftime=time.strftime,
        )
        self._time_patcher = patch("src.web.server.time", fake_time)
        self._time_patcher.start()

    async def asyncTearDown(self):
        self._time_patcher.stop()

    async def test_never_worked_sleeping_worker_is_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            model_dir = Path(td)
            _make_model_dir(model_dir, "amitaro-10.0")
            _make_model_dir(model_dir, "newmodel-1.0")
            rec = _make_record(deployed_template_version="2026.01.01.1")
            node = ModalServerlessNode(rec)
            ws = _make_web_server(rec, node)

            with patch.dict(os.environ, {"COEIROINK_MODEL_DIR": str(model_dir)}):
                started = await ws.check_and_auto_update_modal_workers()
            self.assertEqual(started, [])
            ws.db.get_modal_worker.assert_not_awaited()

    async def test_active_or_warming_worker_is_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            model_dir = Path(td)
            _make_model_dir(model_dir, "amitaro-10.0")
            rec = _make_record(deployed_template_version="2026.01.01.1")
            node = ModalServerlessNode(rec)
            ws = _make_web_server(rec, node)

            # 1) 仕事終了から scaledown_seconds + 20s 未経過
            node._last_synth_monotonic = 950.0
            with patch.dict(os.environ, {"COEIROINK_MODEL_DIR": str(model_dir)}):
                self.assertEqual(await ws.check_and_auto_update_modal_workers(), [])

            # 2) 時間は経過しているが active_count > 0
            node._last_synth_monotonic = 800.0
            node.active_count = 1
            with patch.dict(os.environ, {"COEIROINK_MODEL_DIR": str(model_dir)}):
                self.assertEqual(await ws.check_and_auto_update_modal_workers(), [])

            ws.db.get_modal_worker.assert_not_awaited()

    async def test_template_only_update_skips_model_sync(self):
        with tempfile.TemporaryDirectory() as td:
            model_dir = Path(td)
            _make_model_dir(model_dir, "amitaro-10.0")
            rec = _make_record(deployed_template_version="2026.12.28.5")
            node = ModalServerlessNode(rec)
            node._last_synth_monotonic = 800.0
            ws = _make_web_server(rec, node)
            ws._run_modal_deploy_task = AsyncMock()

            with patch.dict(os.environ, {"COEIROINK_MODEL_DIR": str(model_dir)}):
                started = await ws.check_and_auto_update_modal_workers()
                task = ws._modal_deploy_tasks.get(node.worker_id)
                if task:
                    await task

            self.assertEqual(started, [node.worker_id])
            ws.db.update_modal_worker.assert_awaited_once()
            update_payload = ws.db.update_modal_worker.await_args.args[1]
            self.assertEqual(update_payload["status"], "deploying")
            ws._run_modal_deploy_task.assert_awaited_once()
            kwargs = ws._run_modal_deploy_task.await_args.kwargs
            self.assertTrue(kwargs["skip_model_sync"])
            self.assertIn("auto_post_work:", kwargs["trigger_reason"])
            self.assertIn("template", kwargs["trigger_reason"])

    async def test_new_coeiroink_model_triggers_sync_and_ignores_incomplete_dir(self):
        with tempfile.TemporaryDirectory() as td:
            model_dir = Path(td)
            _make_model_dir(model_dir, "amitaro-10.0", with_metas=True)
            _make_model_dir(model_dir, "incomplete-1.0", with_metas=False)
            rec = _make_record()
            node = ModalServerlessNode(rec)
            node._last_synth_monotonic = 800.0
            ws = _make_web_server(rec, node)

            # metas.json なしの不完全ディレクトリのみでは更新しない
            with patch.dict(os.environ, {"COEIROINK_MODEL_DIR": str(model_dir)}):
                self.assertEqual(await ws.check_and_auto_update_modal_workers(), [])

            # metas.json 付き新規モデルが揃ったら同期付きで自動更新する
            _make_model_dir(model_dir, "newmodel-2.0", with_metas=True)
            # 仕事マーカーが進んでいないと同じマーカーでスキップされるため次の仕事を模擬
            node._last_synth_monotonic = 820.0
            ws._run_modal_deploy_task = AsyncMock()
            with patch.dict(os.environ, {"COEIROINK_MODEL_DIR": str(model_dir)}):
                started = await ws.check_and_auto_update_modal_workers()
                task = ws._modal_deploy_tasks.get(node.worker_id)
                if task:
                    await task

            self.assertEqual(started, [node.worker_id])
            update_payload = ws.db.update_modal_worker.await_args.args[1]
            self.assertEqual(update_payload["status"], "syncing_models")
            kwargs = ws._run_modal_deploy_task.await_args.kwargs
            self.assertFalse(kwargs["skip_model_sync"])
            self.assertIn("new_coeiroink_models=1", kwargs["trigger_reason"])

    async def test_up_to_date_worker_records_marker_and_skips_subsequent_db_read(self):
        with tempfile.TemporaryDirectory() as td:
            model_dir = Path(td)
            _make_model_dir(model_dir, "amitaro-10.0")
            rec = _make_record()
            node = ModalServerlessNode(rec)
            node._last_synth_monotonic = 800.0
            ws = _make_web_server(rec, node)

            with patch.dict(os.environ, {"COEIROINK_MODEL_DIR": str(model_dir)}):
                self.assertEqual(await ws.check_and_auto_update_modal_workers(), [])
                self.assertEqual(ws.db.get_modal_worker.await_count, 1)
                self.assertEqual(await ws.check_and_auto_update_modal_workers(), [])
                self.assertEqual(ws.db.get_modal_worker.await_count, 1)

    async def test_budget_paused_or_disabled_worker_is_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            model_dir = Path(td)
            _make_model_dir(model_dir, "amitaro-10.0")
            rec = _make_record(deployed_template_version="2026.01.01.1")
            node = ModalServerlessNode(rec)
            node._last_synth_monotonic = 800.0
            ws = _make_web_server(rec, node)

            node.enabled = False
            with patch.dict(os.environ, {"COEIROINK_MODEL_DIR": str(model_dir)}):
                self.assertEqual(await ws.check_and_auto_update_modal_workers(), [])

            node.enabled = True
            node.budget_paused = True
            with patch.dict(os.environ, {"COEIROINK_MODEL_DIR": str(model_dir)}):
                self.assertEqual(await ws.check_and_auto_update_modal_workers(), [])

            node.budget_paused = False
            node.est_cost_usd = 28.0
            with patch.dict(os.environ, {"COEIROINK_MODEL_DIR": str(model_dir)}):
                self.assertEqual(await ws.check_and_auto_update_modal_workers(), [])

            ws.db.get_modal_worker.assert_not_awaited()

    async def test_failed_auto_update_sets_6h_cooldown_and_restores_deployed(self):
        with tempfile.TemporaryDirectory() as td:
            model_dir = Path(td)
            _make_model_dir(model_dir, "amitaro-10.0")
            rec = _make_record(deployed_template_version="2026.12.28.5")
            node = ModalServerlessNode(rec)
            node._last_synth_monotonic = 800.0
            ws = _make_web_server(rec, node)
            ws.modal_deployer.ensure_proxy_token = AsyncMock(side_effect=RuntimeError("CLI temporary error"))

            before = 1000.0
            with patch.dict(os.environ, {"COEIROINK_MODEL_DIR": str(model_dir)}):
                started = await ws.check_and_auto_update_modal_workers()
                task = ws._modal_deploy_tasks.get(node.worker_id)
                if task:
                    await task
                self.assertEqual(started, [node.worker_id])
                self.assertGreaterEqual(ws._modal_auto_update_cooldown[node.worker_id], before + 21500.0)
                last_update = ws.db.update_modal_worker.await_args_list[-1].args[1]
                self.assertEqual(last_update["status"], "deployed")
                # クールダウン中は直後の再チェックで起動しない
                self.assertEqual(await ws.check_and_auto_update_modal_workers(), [])

    async def test_model_demand_recorded_only_when_no_idle_local_gpu(self):
        rec = _make_record(synced_models=["amitaro-10.0"], deployed_models=["amitaro-10.0"])
        modal_node = ModalServerlessNode(rec)
        modal_node._warm_until_monotonic = float("inf")

        # 1) 自宅 GPU に空きがあるときは未保有モデル需要を記録しない
        home_gpu = TTSNode(
            TTSNodeConfig(id="home_gpu", url="http://127.0.0.1:50031", priority=1, max_concurrent=1, enabled=True),
            specs={"gpu": True, "engine_running": True},
        )
        pool = TTSNodePool("coeiroink", [])
        pool.nodes = [home_gpu, modal_node]
        lease = await pool.acquire_node(timeout=0.2, model_name="newmodel-2.0")
        self.assertIsNotNone(lease)
        self.assertEqual(modal_node._pending_model_demand_monotonic, 0.0)

        # 2) 自宅 GPU に空きが無いときは需要を記録し、5秒経過後に自動更新対象になる
        pool_busy = TTSNodePool("coeiroink", [])
        pool_busy.nodes = [modal_node]
        lease_none = await pool_busy.acquire_node(timeout=0.05, model_name="newmodel-2.0")
        self.assertIsNone(lease_none)
        self.assertGreater(modal_node._pending_model_demand_monotonic, 0.0)
        self.assertFalse(modal_node.is_idle_after_work(now_mono=modal_node._pending_model_demand_monotonic + 2.0))
        self.assertTrue(modal_node.is_idle_after_work(now_mono=modal_node._pending_model_demand_monotonic + 6.0))


if __name__ == "__main__":
    unittest.main()
