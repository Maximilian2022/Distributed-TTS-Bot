"""Modal サーバーレス GPU 統合テスト (DB暗号化 / ModalServerlessNode / パッキング & 予算ブレーカー / テンプレート / Deployer隔離 / Web API RBAC & CSRF)"""
import asyncio
import gzip
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from src.cloud.modal_app_template import (
    MODAL_APP_TEMPLATE_VERSION,
    build_modal_deploy_bundle,
    normalize_modal_engines,
)
from src.cloud.modal_deployer import (
    ModalDeployer,
    format_friendly_modal_error,
    sanitize_modal_output,
)
from src.config import AppConfig, TTSNodeConfig
from src.database import Database
from src.tts.base import TTSConnectionError
from src.tts.modal_node import (
    DEFAULT_MONTHLY_BUDGET_USD,
    ModalServerlessNode,
    current_utc_year_month,
    validate_modal_endpoint_url,
)
from src.tts.node_pool import TTSNode, TTSNodePool
from src.web.server import WebServer


def _make_fake_wav(payload_len: int = 128) -> bytes:
    return b"RIFF" + (payload_len + 36).to_bytes(4, "little") + b"WAVEfmt " + b"\x00" * (payload_len + 28)


class TestModalDatabase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "bot.db")
        self.db = Database(self.db_path)
        await self.db.init_db()

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def test_crud_encryption_and_secret_masking(self):
        tid = "ak-test1234567890"
        tsec = "as-secret9876543210"
        created = await self.db.create_modal_worker(
            discord_user_id=10001,
            owner_name="Alice",
            label="Alice T4",
            token_id=tid,
            token_secret=tsec,
            engines=["voicevox", "coeiroink"],
            gpu_type="T4",
            monthly_budget_usd=28.0,
        )
        wid = created["worker_id"]
        self.assertTrue(wid.startswith("mw_"))
        self.assertNotIn(tid, json.dumps(created))
        self.assertNotIn(tsec, json.dumps(created))
        self.assertIn("****", created["token_id_masked"])
        self.assertEqual(created["engines"], ["voicevox", "coeiroink"])
        self.assertEqual(created["monthly_budget_usd"], DEFAULT_MONTHLY_BUDGET_USD)

        # DB 生レコードは enc:v1: で暗号化されており平文が残っていないこと
        conn = sqlite3.connect(self.db_path)
        row = conn.execute("SELECT token_id_enc, token_secret_enc FROM modal_workers WHERE worker_id = ?", (wid,)).fetchone()
        conn.close()
        self.assertTrue(row[0].startswith("enc:v1:"))
        self.assertTrue(row[1].startswith("enc:v1:"))
        self.assertNotIn(tid, row[0])
        self.assertNotIn(tsec, row[1])

        # include_secrets=False は平文も暗号文も含めない
        pub = await self.db.get_modal_worker(wid, include_secrets=False)
        self.assertNotIn("token_id", pub)
        self.assertNotIn("token_secret", pub)
        self.assertNotIn("token_id_enc", pub)

        # include_secrets=True でのみ復号値が取得できる
        sec = await self.db.get_modal_worker(wid, include_secrets=True)
        self.assertEqual(sec["token_id"], tid)
        self.assertEqual(sec["token_secret"], tsec)

        # 別ユーザー指定の更新・削除は拒否される
        self.assertFalse(await self.db.update_modal_worker(wid, {"label": "Hacked"}, discord_user_id=99999))
        self.assertFalse(await self.db.delete_modal_worker(wid, discord_user_id=99999))

        # 本人更新
        self.assertTrue(await self.db.update_modal_worker(wid, {"label": "Alice Updated", "monthly_budget_usd": 20.0}, discord_user_id=10001))
        updated = await self.db.get_modal_worker(wid)
        self.assertEqual(updated["label"], "Alice Updated")
        self.assertEqual(updated["monthly_budget_usd"], 20.0)

        # 中断復旧
        await self.db.update_modal_worker(wid, {"status": "deploying"})
        recovered = await self.db.recover_interrupted_modal_deployments()
        self.assertEqual(recovered, 1)
        self.assertEqual((await self.db.get_modal_worker(wid))["status"], "error")

        # 予算停止 & 翌月自動復帰
        await self.db.update_modal_worker(wid, {"status": "deployed", "endpoint_url": "https://test.modal.run"})
        await self.db.mark_modal_budget_paused(wid, "2026-12")
        self.assertEqual((await self.db.get_modal_worker(wid))["status"], "budget_paused")
        # 同月または使用量0の翌月: 2027-01 なら自動復帰
        # (アプリは停止済みなので、状態は再デプロイが終わるまで budget_paused のまま)
        resumable = await self.db.list_resumable_modal_workers("2027-01")
        self.assertEqual(resumable, [wid])
        self.assertEqual((await self.db.get_modal_worker(wid))["status"], "budget_paused")

        # auto_resume_monthly=0 は復帰しない
        await self.db.update_modal_worker(wid, {"auto_resume_monthly": False})
        await self.db.mark_modal_budget_paused(wid, "2027-01")
        self.assertEqual(await self.db.list_resumable_modal_workers("2027-02"), [])

        # 削除
        self.assertTrue(await self.db.delete_modal_worker(wid, discord_user_id=10001))
        self.assertIsNone(await self.db.get_modal_worker(wid))

    async def test_hybrid_billing_sync_lag_protection_and_idle_reset(self):
        created = await self.db.create_modal_worker(
            discord_user_id=10002,
            owner_name="Carol",
            label="Carol Hybrid",
            token_id="ak-carol123456",
            token_secret="as-carol654321",
        )
        wid = created["worker_id"]
        ym = "2026-12"

        # 同期前は推定値 (estimated)
        await self.db.record_modal_usage(wid, ym, 60.0, 0.50, synth_ms=300.0)
        w0 = await self.db.get_modal_worker(wid, year_month=ym)
        self.assertEqual(w0["billing_source"], "estimated")
        self.assertAlmostEqual(w0["effective_cost_usd"], 0.50, places=4)

        # 初回同期: 増分を 0.0 にリセットして公式実額ベースへ切替
        s1 = await self.db.sync_modal_billing_summary(wid, ym, metered_cost_usd=1.20, billed_cost_usd=0.0, credits_usd=1.20)
        self.assertEqual(s1["billing_source"], "api_hybrid")
        self.assertAlmostEqual(s1["est_delta_since_sync_usd"], 0.0, places=4)
        self.assertAlmostEqual(s1["effective_cost_usd"], 1.20, places=4)

        # 推論 2 回で同期後増分 0.40 を加算 -> effective = 1.60
        u = await self.db.record_modal_usage(wid, ym, 100.0, 0.40, synth_ms=500.0)
        self.assertAlmostEqual(u["effective_cost_usd"], 1.60, places=4)

        # 2 回目同期 (ラグ吸収): 公式が +0.25 しか反映されていないので残 0.15 を保持
        s2 = await self.db.sync_modal_billing_summary(wid, ym, metered_cost_usd=1.45, billed_cost_usd=0.0, credits_usd=1.45, idle_reset=False)
        self.assertAlmostEqual(s2["est_delta_since_sync_usd"], 0.15, places=4)
        self.assertAlmostEqual(s2["effective_cost_usd"], 1.60, places=4)

        # idle_reset=True (直近20分以上推論なし): 増分を 0.0 にリセット
        s3 = await self.db.sync_modal_billing_summary(wid, ym, metered_cost_usd=1.70, billed_cost_usd=0.0, credits_usd=1.70, idle_reset=True)
        self.assertAlmostEqual(s3["est_delta_since_sync_usd"], 0.0, places=4)
        self.assertAlmostEqual(s3["effective_cost_usd"], 1.70, places=4)


class TestModalNodeAndRouting(unittest.IsolatedAsyncioTestCase):
    def _build_modal_record(self, worker_id="mw_aaaaaaaaaaaa", **overrides):
        rec = {
            "worker_id": worker_id,
            "discord_user_id": 1001,
            "owner_name": "Admin",
            "label": f"Node-{worker_id[-4:]}",
            "is_admin_worker": True,
            "app_name": "ttsbot-modal-test",
            "endpoint_url": "https://example-tts.modal.run",
            "proxy_key": "wk-testkey1234",
            "proxy_secret": "ws-testsecret5678",
            "engines": ["voicevox", "coeiroink"],
            "synced_models": ["tsukuyomichan-2.0.0", "3c37646f-3881-5374-2a83-149267990abc"],
            "gpu_type": "T4",
            "scaledown_seconds": 90,
            "max_containers": 1,
            "routing_mode": "burst_only",
            "monthly_budget_usd": 28.0,
            "auto_resume_monthly": True,
            "status": "deployed",
            "enabled": True,
        }
        rec.update(overrides)
        return rec

    def test_validate_modal_endpoint_url_ssrf(self):
        self.assertTrue(validate_modal_endpoint_url("https://my-app--tts.modal.run"))
        self.assertFalse(validate_modal_endpoint_url("http://my-app.modal.run"))
        self.assertFalse(validate_modal_endpoint_url("https://169.254.169.254/latest/meta-data"))
        self.assertFalse(validate_modal_endpoint_url("https://evil.example.com"))
        self.assertFalse(validate_modal_endpoint_url("https://user:pass@my-app.modal.run"))
        self.assertFalse(validate_modal_endpoint_url("https://my-app.modal.run:8443"))
        self.assertFalse(validate_modal_endpoint_url("https://my-app.modal.run/evil"))

    async def test_synthesize_wav_gzip_and_mecari_passthrough(self):
        wav = _make_fake_wav(256)
        gz = gzip.compress(wav, compresslevel=1)
        captured = {}

        async def _fake_handler(request: web.Request):
            captured["headers"] = dict(request.headers)
            captured["body"] = await request.json()
            return web.Response(body=gz, content_type="application/octet-stream", headers={"X-Audio-Format": "wav_gzip"})

        # テスト用ローカルサーバ (127.0.0.1 のみ) で aiohttp 挙動を検証
        node = ModalServerlessNode(self._build_modal_record())
        self.assertTrue(node.supports_model("coeiroink", "3c37646f-3881-5374-2a83-149267990abc_0"))
        self.assertFalse(node.supports_model("coeiroink", "unknown-model-uuid_0"))
        self.assertNotIn("wk-testkey", json.dumps(node.to_dict()))
        self.assertNotIn("ws-testsecret", repr(node))

        # SSRF ガード確認
        node.endpoint_url = "https://evil.example.com"
        with self.assertRaises(TTSConnectionError):
            await node.synthesize("voicevox", "こんにちは", "3")

        # 正常 1 往復 wav_gzip + precomputed_query 透過 (post をモック)
        node.endpoint_url = "https://example-tts.modal.run"
        fake_resp = AsyncMock()
        fake_resp.status = 200
        fake_resp.headers = {"X-Audio-Format": "wav_gzip"}
        fake_resp.read = AsyncMock(return_value=gz)
        fake_ctx = AsyncMock()
        fake_ctx.__aenter__ = AsyncMock(return_value=fake_resp)
        fake_ctx.__aexit__ = AsyncMock(return_value=None)
        fake_session = MagicMock()
        fake_session.closed = False
        fake_session._loop = asyncio.get_running_loop()
        fake_session.post = MagicMock(return_value=fake_ctx)
        fake_session.close = AsyncMock()
        node._http_session = fake_session

        out = await node.synthesize(
            engine="voicevox",
            text="テスト発話",
            voice_name="vv_3",
            pitch="+5%",
            speed=1.2,
            query_data={"accent_phrases": [{"moras": []}]},
        )
        self.assertEqual(out, wav)
        _, kwargs = fake_session.post.call_args
        self.assertEqual(kwargs["headers"]["Modal-Key"], "wk-testkey1234")
        self.assertEqual(kwargs["headers"]["Modal-Secret"], "ws-testsecret5678")
        self.assertEqual(kwargs["json"]["format"], "wav_gzip")
        self.assertIn("precomputed_query", kwargs["json"])

        # COEIROINK prosodyDetail 透過
        await node.synthesize(
            engine="coeiroink",
            text="こえいろテスト",
            voice_name="3c37646f-3881-5374-2a83-149267990abc_0",
            prosody_detail=[[{"phoneme": "k"}]],
        )
        _, kwargs2 = fake_session.post.call_args
        self.assertEqual(kwargs2["json"]["prosody_detail"], [[{"phoneme": "k"}]])
        await node.close()

    async def test_budget_breaker_and_billing_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(os.path.join(tmp, "bot.db"))
            await db.init_db()
            rec = await db.create_modal_worker(
                discord_user_id=1001,
                owner_name="Alice",
                label="LowBudget",
                token_id="ak-1234567890",
                token_secret="as-1234567890",
                monthly_budget_usd=1.0,
            )
            rec["endpoint_url"] = "https://budget-test.modal.run"
            rec["proxy_key"] = "wk-12345678"
            rec["proxy_secret"] = "ws-12345678"
            rec["status"] = "deployed"
            rec["scaledown_seconds"] = 90
            stopped_cb = AsyncMock()
            node = ModalServerlessNode(rec, db=db, on_budget_exceeded=stopped_cb)

            # 連続 2 回 (窓が重なる) なら過大二重計上されない
            t0 = time.monotonic()
            await node._record_billing_window(t0, t0 + 0.5, synth_ms=500.0)
            first_sec = node.est_gpu_seconds
            await node._record_billing_window(t0 + 1.0, t0 + 1.5, synth_ms=500.0)
            self.assertAlmostEqual(node.est_gpu_seconds - first_sec, 1.0, places=2)

            # 上限 $1.0 超過で即座に budget_paused + コールバック発火
            await node._record_billing_window(t0 + 10000.0, t0 + 16000.0, synth_ms=1000.0)
            await asyncio.sleep(0.05)
            self.assertTrue(node.budget_paused)
            self.assertFalse(node.is_available)
            stopped_cb.assert_awaited_once()
            db_rec = await db.get_modal_worker(rec["worker_id"])
            self.assertEqual(db_rec["status"], "budget_paused")

            await node.close()
            await db.close()

    def test_routing_home_gpu_protection_and_packing(self):
        pool = TTSNodePool("voicevox", [])
        home_gpu = TTSNode(
            TTSNodeConfig(id="home_gpu", url="http://192.168.11.10:50021", priority=10, max_concurrent=1),
            specs={"gpu": True, "gpu_name": "RTX 3090", "engine_running": True, "engine_healthy": True},
        )
        home_cpu = TTSNode(
            TTSNodeConfig(id="home_cpu", url="http://192.168.11.20:50021", priority=50, max_concurrent=2),
            specs={"gpu": False, "engine_running": True, "engine_healthy": True},
        )
        m1 = ModalServerlessNode(self._build_modal_record("mw_111111111111", label="M1"), priority=40)
        m2 = ModalServerlessNode(self._build_modal_record("mw_222222222222", label="M2"), priority=40)
        pool.add_node(home_gpu)
        pool.add_node(home_cpu)
        pool.add_node(m1)
        pool.add_node(m2)

        # 1. 自宅 GPU 空き時は burst_only Modal より自宅 GPU が先頭
        ordered = pool._order_available_nodes(pool.nodes, text_len=10)
        self.assertEqual(ordered[0].id, "home_gpu")
        best = pool._select_earliest_finish_node(pool.nodes, text_len=10)
        self.assertEqual(best.id, "home_gpu")

        # 2. 自宅 GPU がビジーなら、自宅 CPU より Modal が優先される
        home_gpu.active_count = 1
        ordered_busy = pool._order_available_nodes([home_gpu, home_cpu, m1, m2], text_len=10)
        self.assertIn(ordered_busy[0].id, {m1.id, m2.id})
        self.assertEqual(ordered_busy[-1].id, "home_cpu")

        # 3. 複数 Modal 間はウォーム中ノードを優先パッキング (avoid_nodes があっても M2 を優先消費)
        m2._warm_until_monotonic = time.monotonic() + 60.0
        ordered_pack = pool._order_available_nodes([home_cpu, m1, m2], text_len=10, avoid_nodes={m2.machine_name})
        self.assertEqual(ordered_pack[0].id, m2.id)

        # 4. scale_to_zero ノードは heartbeat タイムアウトでオフライン誤隔離されない
        m1.last_heartbeat = time.time() - 3600.0
        pool.check_heartbeat_timeout(timeout_seconds=60.0)
        self.assertTrue(m1.is_healthy)
        # get_primary_url は Modal を除外する
        self.assertEqual(pool.get_primary_url(), "http://192.168.11.10:50021")


class TestModalTemplateAndDeployer(unittest.IsolatedAsyncioTestCase):
    def test_template_bundles(self):
        # VOICEVOX 単体: from_registry + entrypoint([]) + gosu無し
        b_vv = build_modal_deploy_bundle("ttsbot-modal-vv1", "ttsbot-ci-vv1", engines=["voicevox"])
        self.assertNotIn("Dockerfile", b_vv)
        self.assertIn(".entrypoint([])", b_vv["modal_app.py"])
        self.assertNotIn("gosu", b_vv["modal_app.py"])
        self.assertIn("enable_gpu_snapshot", b_vv["modal_app.py"])
        self.assertIn("MEMORY_SPEC = (2048, 8192)", b_vv["modal_app.py"])
        self.assertIn("memory=MEMORY_SPEC", b_vv["modal_app.py"])
        self.assertNotIn("max_inputs=", b_vv["modal_app.py"])

        # 既定 VOICEVOX + COEIROINK: CUDA 12.8 5パッケージ + Volume マウント + gosu無し + (4096, 12288)
        b_def = build_modal_deploy_bundle("ttsbot-modal-def1", "ttsbot-ci-def1", engines=None)
        self.assertIn("Dockerfile", b_def)
        self.assertIn("libnccl2=2.28.9-1+cuda12.9", b_def["Dockerfile"])
        self.assertIn("libcusparselt0-cuda-12", b_def["Dockerfile"])
        self.assertIn("modal.Volume.from_name", b_def["modal_app.py"])
        self.assertIn("MEMORY_SPEC = (4096, 12288)", b_def["modal_app.py"])
        self.assertNotIn("max_inputs=", b_def["modal_app.py"])
        self.assertNotIn("gosu", b_def["Dockerfile"])

        # 3 エンジン相乗り
        b_all = build_modal_deploy_bundle("ttsbot-modal-all1", "ttsbot-ci-all1", engines=["voicevox", "coeiroink", "sharevox"])
        self.assertIn("sharevox", b_all["Dockerfile"].lower())
        self.assertIn("precomputed_query", b_all["modal_app.py"])
        self.assertIn("prosody_detail", b_all["modal_app.py"])

        with self.assertRaises(ValueError):
            normalize_modal_engines(["invalid_engine"])
        with self.assertRaises(ValueError):
            build_modal_deploy_bundle("BAD NAME!", "ttsbot-ci-ok")

        # 案 B: 無料ローカル NVMe (/tmp) キャッシュ + 不正ピン留めサニタイズ + 生成コード構文検証
        b_nvme = build_modal_deploy_bundle(
            "ttsbot-modal-nvme1",
            "ttsbot-ci-nvme1",
            engines=["voicevox", "coeiroink"],
            pinned_coeiroink_models=[
                "lilin-2.1.0",
                "3c37646f-3881-5374-2a83-149267990abc",
                "../evil_traversal",
                "bad;injection()",
            ],
        )
        app_src = b_nvme["modal_app.py"]
        compile(app_src, "<modal_app>", "exec")
        self.assertIn("/tmp/coeiroink_nvme_cache", app_src)
        self.assertIn("_promote_coeiroink_model_to_nvme", app_src)
        self.assertIn("os.replace", app_src)
        self.assertIn("ci_nvme_prewarm", app_src)
        self.assertIn('"lilin-2.1.0"', app_src)
        self.assertIn(f"TEMPLATE_VERSION = {MODAL_APP_TEMPLATE_VERSION!r}", app_src)
        self.assertIn("X-Modal-Template-Version", app_src)
        self.assertNotIn("evil_traversal", app_src)
        self.assertNotIn("bad;injection", app_src)

    def test_masking_and_friendly_errors(self):
        out = sanitize_modal_output("id=ak-1234567890 sec=as-abcdefghij key=wk-00001111 ws-22223333")
        self.assertNotIn("ak-1234567890", out)
        self.assertNotIn("as-abcdefghij", out)
        self.assertNotIn("wk-00001111", out)
        self.assertNotIn("ws-22223333", out)
        self.assertIn("支払い方法", format_friendly_modal_error("Error: Please add a payment method to use T4 GPU functions."))

    async def test_deployer_env_isolation_and_proxy_lifecycle(self):
        deployer = ModalDeployer()
        captured_calls = []

        class _FakeProc:
            def __init__(self, rc, out_bytes):
                self.returncode = rc
                self._out = out_bytes

            async def communicate(self):
                return self._out, b""

        async def _fake_exec(*cmd, **kwargs):
            captured_calls.append((cmd, kwargs.get("env", {})))
            if "create" in cmd:
                return _FakeProc(0, json.dumps({"Modal-Key": "wk-abc12345", "Modal-Secret": "ws-xyz98765"}).encode())
            return _FakeProc(0, b"ok")

        with patch("asyncio.create_subprocess_exec", side_effect=_fake_exec):
            proxy = await deployer.ensure_proxy_token("ak-1234567890", "as-1234567890", "mw_deadbeef1234")
            self.assertEqual(proxy["proxy_key"], "wk-abc12345")
            deleted = await deployer.delete_proxy_token("ak-1234567890", "as-1234567890", "wk-abc12345")
            self.assertTrue(deleted)

        # create -> allow main -> delete --yes の 3 呼び出し & HOME 隔離確認
        self.assertEqual(len(captured_calls), 3)
        self.assertIn("allow", captured_calls[1][0])
        self.assertIn("main", captured_calls[1][0])
        self.assertIn("--yes", captured_calls[2][0])
        for cmd, env in captured_calls:
            self.assertNotIn("ak-1234567890", " ".join(cmd))
            self.assertEqual(env.get("MODAL_TOKEN_ID"), "ak-1234567890")
            self.assertNotEqual(env.get("HOME"), "/root")

    async def test_sync_coeiroink_models_lowercase_filename_force_and_progress(self):
        deployer = ModalDeployer()
        with tempfile.TemporaryDirectory() as tmp:
            mdir = Path(tmp)
            for name in ("model-complete", "model-partial", "model-new"):
                d = mdir / name
                (d / "model").mkdir(parents=True)
                (d / "metas.json").write_text("{}", encoding="utf-8")

            calls = []
            saved_snapshots = []

            async def _fake_cli(args, tid, tsec, cwd=None, timeout=120.0):
                calls.append(args)
                if args[:2] == ["volume", "create"]:
                    return 0, "ok"
                if args[:4] == ["volume", "ls", "ttsbot-ci-test1", "/"]:
                    # 実機と同じ小文字 "filename" キーを返す
                    return 0, json.dumps([
                        {"filename": "model-complete", "type": "dir"},
                        {"filename": "model-partial", "type": "dir"},
                    ])
                if args[:4] == ["volume", "ls", "ttsbot-ci-test1", "/model-complete"]:
                    return 0, json.dumps([
                        {"filename": "model-complete/metas.json", "type": "file"},
                        {"filename": "model-complete/model", "type": "dir"},
                    ])
                if args[:4] == ["volume", "ls", "ttsbot-ci-test1", "/model-partial"]:
                    return 0, json.dumps([
                        {"filename": "model-partial/icons", "type": "dir"},
                    ])
                if args[:2] == ["volume", "put"]:
                    return 0, "uploaded"
                return 1, "unexpected"

            async def _on_synced(models):
                saved_snapshots.append(list(models))

            with patch.object(deployer, "_run_modal_cli", side_effect=_fake_cli):
                res = await deployer.sync_coeiroink_models(
                    "ak-1234567890",
                    "as-1234567890",
                    "ttsbot-ci-test1",
                    "all",
                    mdir,
                    known_synced_models=[],
                    on_model_synced=_on_synced,
                )

            self.assertEqual(res["skipped"], ["model-complete"])
            self.assertEqual(res["uploaded"], ["model-new", "model-partial"])
            self.assertEqual(res["synced_models"], ["model-complete", "model-new", "model-partial"])
            put_calls = [c for c in calls if c[:2] == ["volume", "put"]]
            self.assertEqual(len(put_calls), 2)
            for pc in put_calls:
                self.assertIn("--force", pc)
            self.assertEqual(len(saved_snapshots), 3)

            # 失敗時はマスク済み CLI 詳細エラーが含まれること
            async def _fake_cli_fail(args, tid, tsec, cwd=None, timeout=120.0):
                if args[:2] == ["volume", "create"]:
                    return 0, "ok"
                if args[:2] == ["volume", "ls"]:
                    return 0, "[]"
                if args[:2] == ["volume", "put"]:
                    return 1, "Error: simulated remote disk failure"
                return 0, "ok"

            with patch.object(deployer, "_run_modal_cli", side_effect=_fake_cli_fail):
                with self.assertRaises(RuntimeError) as ctx:
                    await deployer.sync_coeiroink_models(
                        "ak-1234567890",
                        "as-1234567890",
                        "ttsbot-ci-test1",
                        "all",
                        mdir,
                    )
                self.assertIn("simulated remote disk failure", str(ctx.exception))

    async def test_fetch_billing_summary(self):
        deployer = ModalDeployer()
        sample_json = json.dumps({
            "metered_cost": "1.23450000",
            "billed_cost": "0.00000000",
            "adjustments": {"credits": "-1.23450000"},
            "metered_cost_breakdown": {"deployed_apps": "1.20000000", "volumes": "0.03450000"},
        })
        with patch.object(deployer, "_run_modal_cli", new=AsyncMock(return_value=(0, sample_json))) as mock_cli:
            res = await deployer.fetch_billing_summary("ak-1234567890", "as-1234567890", year_month="2026-12")
            self.assertAlmostEqual(res["metered_cost_usd"], 1.2345, places=4)
            self.assertAlmostEqual(res["billed_cost_usd"], 0.0, places=4)
            self.assertAlmostEqual(res["credits_usd"], 1.2345, places=4)
            self.assertAlmostEqual(res["breakdown"]["deployed_apps"], 1.2, places=4)
            mock_cli.assert_awaited_once()
            self.assertEqual(mock_cli.call_args[0][0], ["billing", "summary", "--for", "2026-12", "--json"])
        with self.assertRaises(ValueError):
            await deployer.fetch_billing_summary("ak-1234567890", "as-1234567890", year_month="invalid")

    async def test_deploy_worker_columns_and_sdk_url_fallback(self):
        deployer = ModalDeployer()
        captured_envs = []

        class _FakeProc:
            def __init__(self, rc, out_bytes, err_bytes=b""):
                self.returncode = rc
                self._out = out_bytes
                self._err = err_bytes

            async def communicate(self):
                return self._out, self._err

        async def _fake_exec(*cmd, **kwargs):
            captured_envs.append(kwargs.get("env", {}))
            if "deploy" in cmd:
                # 80 桁で切り詰められた Rich 出力を再現
                return _FakeProc(0, b"TTSBotModalNode.api -> https://light-squall--ttsbot-modal-abc-t\nApp deployed!")
            return _FakeProc(0, b"https://light-squall--ttsbot-modal-abc-ttsbotmodalnode-api.us-east.modal.run\n")

        with patch("asyncio.create_subprocess_exec", side_effect=_fake_exec):
            dep_logs = []
            async def _cap_log(msg):
                dep_logs.append(msg)
            res = await deployer.deploy_worker({
                "token_id": "ak-1234567890",
                "token_secret": "as-1234567890",
                "app_name": "ttsbot-modal-abc123",
                "volume_name": "ttsbot-ci-abc123",
                "engines": ["voicevox"],
                "gpu_type": "T4",
                "scaledown_seconds": 90,
                "max_containers": 1,
            }, log_cb=_cap_log)

        self.assertEqual(
            res["endpoint_url"],
            "https://light-squall--ttsbot-modal-abc-ttsbotmodalnode-api.us-east.modal.run",
        )
        self.assertEqual(res["template_version"], MODAL_APP_TEMPLATE_VERSION)
        self.assertTrue(any(f"template=v{MODAL_APP_TEMPLATE_VERSION}" in m for m in dep_logs))
        self.assertEqual(captured_envs[0].get("COLUMNS"), "400")
        self.assertEqual(len(captured_envs), 2)


class TestModalWebAPISecurity(AioHTTPTestCase):
    async def get_application(self):
        self.tmp = tempfile.TemporaryDirectory()
        config = AppConfig()
        config.db_path = os.path.join(self.tmp.name, "bot.db")
        self.db = Database(config.db_path)
        await self.db.init_db()
        tts = MagicMock()
        tts.ws_worker_nodes = {}
        tts.modal_worker_nodes = {}
        for pool_name in ("voicevox_pool", "sharevox_pool", "coeiroink_pool"):
            pm = MagicMock()
            pm.nodes = []
            pm.get_status.return_value = []
            setattr(tts, pool_name, pm)
        self.web_server = WebServer(
            bot=MagicMock(), config=config, database=self.db, cache_manager=MagicMock(), tts_manager=tts
        )
        return self.web_server.app

    async def asyncTearDown(self):
        await super().asyncTearDown()
        await self.db.close()
        self.tmp.cleanup()

    async def test_auth_rbac_and_patch_csrf(self):
        # 未認証は 401
        resp = await self.client.get("/api/modal/workers")
        self.assertEqual(resp.status, 401)

        # Alice として登録
        alice = {"user_id": "1001", "username": "alice"}
        bob = {"user_id": "2002", "username": "bob"}
        admin = {"user_id": "9009", "username": "admin"}

        with patch.object(self.web_server.auth, "get_current_user", return_value=alice), \
             patch.object(self.web_server, "_is_admin_user", new=AsyncMock(return_value=False)):
            r_create = await self.client.post(
                "/api/modal/workers",
                json={
                    "label": "Alice Modal",
                    "token_id": "ak-alice123456",
                    "token_secret": "as-alice654321",
                    "engines": ["voicevox", "coeiroink"],
                },
            )
            self.assertEqual(r_create.status, 201)
            body = await r_create.json()
            wid = body["worker"]["worker_id"]
            self.assertNotIn("ak-alice123456", json.dumps(body))
            self.assertNotIn("as-alice654321", json.dumps(body))

        # Bob は Alice の Modal を更新・停止・削除できない (403)
        with patch.object(self.web_server.auth, "get_current_user", return_value=bob), \
             patch.object(self.web_server, "_is_admin_user", new=AsyncMock(return_value=False)):
            self.assertEqual((await self.client.patch(f"/api/modal/workers/{wid}", json={"label": "Steal"})).status, 403)
            self.assertEqual((await self.client.post(f"/api/modal/workers/{wid}/stop")).status, 403)
            self.assertEqual((await self.client.delete(f"/api/modal/workers/{wid}")).status, 403)

        # 管理者は ?all=1 で全件閲覧 & 緊急停止可能
        with patch.object(self.web_server.auth, "get_current_user", return_value=admin), \
             patch.object(self.web_server, "_is_admin_user", new=AsyncMock(return_value=True)), \
             patch.object(self.web_server.modal_deployer, "stop_worker", new=AsyncMock(return_value=(True, "ok"))):
            r_all = await self.client.get("/api/modal/workers?all=1")
            self.assertEqual(r_all.status, 200)
            self.assertEqual(len((await r_all.json())["workers"]), 1)
            r_stop = await self.client.post(f"/api/modal/workers/{wid}/stop")
            self.assertEqual(r_stop.status, 200)

        # WAN からの PATCH は Origin/Referer 無しで CSRF 403 になる
        with patch.object(self.web_server, "_is_wan_request", return_value=True), \
             patch.object(self.web_server.auth, "get_current_user", return_value=alice):
            r_csrf = await self.client.patch(f"/api/modal/workers/{wid}", json={"monthly_budget_usd": 10.0})
            self.assertEqual(r_csrf.status, 403)

    async def test_patch_engines_safe_live_update_and_needs_redeploy(self):
        alice = {"user_id": "1001", "username": "alice"}
        with patch.object(self.web_server.auth, "get_current_user", return_value=alice), \
             patch.object(self.web_server, "_is_admin_user", new=AsyncMock(return_value=False)):
            r_create = await self.client.post(
                "/api/modal/workers",
                json={
                    "label": "Live Node",
                    "token_id": "ak-alice123456",
                    "token_secret": "as-alice654321",
                    "engines": ["voicevox", "coeiroink"],
                },
            )
            wid = (await r_create.json())["worker"]["worker_id"]
            await self.db.update_modal_worker(wid, {"status": "deployed", "endpoint_url": "https://live.modal.run"})
            live_rec = await self.db.get_modal_worker(wid, include_secrets=False)
            live_rec["proxy_key"] = "wk-live1234"
            live_rec["proxy_secret"] = "ws-live5678"
            live_node = ModalServerlessNode(live_rec)
            self.web_server.tts_manager.modal_worker_nodes[wid] = live_node

            # 1. SHAREVOX を追加 & gpu_type/scaledown 変更: DB は更新され needs_redeploy=True だが、
            #    稼働中ノードには未デプロイの sharevox / 未反映 gpu・scaledown が即時適用されない
            r_add = await self.client.patch(
                f"/api/modal/workers/{wid}",
                json={
                    "engines": ["voicevox", "coeiroink", "sharevox"],
                    "gpu_type": "L4",
                    "scaledown_seconds": 120,
                    "monthly_budget_usd": 25.0,
                },
            )
            self.assertEqual(r_add.status, 200)
            body_add = await r_add.json()
            self.assertTrue(body_add["needs_redeploy"])
            self.assertEqual(body_add["worker"]["engines"], ["voicevox", "coeiroink", "sharevox"])
            self.assertEqual(live_node.supported_engines, ["voicevox", "coeiroink"])
            self.assertEqual(live_node.gpu_type, "T4")
            self.assertEqual(live_node.scaledown_seconds, 90)
            self.assertEqual(live_node.monthly_budget_usd, 25.0)

            # 2. COEIROINK を外す: 稼働中ノードからも即座に除外される
            r_rem = await self.client.patch(
                f"/api/modal/workers/{wid}",
                json={"engines": ["voicevox", "sharevox"]},
            )
            self.assertEqual(r_rem.status, 200)
            self.assertTrue((await r_rem.json())["needs_redeploy"])
            self.assertEqual(live_node.supported_engines, ["voicevox"])

            # 3. 予算のみ変更: needs_redeploy=False
            r_budget = await self.client.patch(
                f"/api/modal/workers/{wid}",
                json={"monthly_budget_usd": 20.0},
            )
            self.assertEqual(r_budget.status, 200)
            self.assertFalse((await r_budget.json())["needs_redeploy"])
            self.assertEqual(live_node.monthly_budget_usd, 20.0)
            await live_node.close()

    async def test_sync_billing_endpoint_rbac_and_breaker(self):
        alice = {"user_id": "1001", "username": "alice"}
        bob = {"user_id": "2002", "username": "bob"}
        with patch.object(self.web_server.auth, "get_current_user", return_value=alice), \
             patch.object(self.web_server, "_is_admin_user", new=AsyncMock(return_value=False)):
            r_create = await self.client.post(
                "/api/modal/workers",
                json={
                    "label": "Billing Node",
                    "token_id": "ak-alice123456",
                    "token_secret": "as-alice654321",
                    "monthly_budget_usd": 28.0,
                },
            )
            wid = (await r_create.json())["worker"]["worker_id"]
            await self.db.update_modal_worker(wid, {"status": "deployed", "endpoint_url": "https://bill.modal.run"})

        # Bob は 403
        with patch.object(self.web_server.auth, "get_current_user", return_value=bob), \
             patch.object(self.web_server, "_is_admin_user", new=AsyncMock(return_value=False)):
            self.assertEqual((await self.client.post(f"/api/modal/workers/{wid}/sync-billing")).status, 403)

        # Alice が同期し、$28.50 >= $28.00 なら自動で budget_paused + stop_worker
        fake_summary = {
            "metered_cost_usd": 28.50,
            "billed_cost_usd": 0.0,
            "credits_usd": 28.50,
            "breakdown": {"deployed_apps": 28.50},
        }
        live_rec = await self.db.get_modal_worker(wid, include_secrets=False)
        live_rec["proxy_key"] = "wk-bill1234"
        live_rec["proxy_secret"] = "ws-bill5678"
        stopped_cb = AsyncMock()
        live_node = ModalServerlessNode(live_rec, db=self.db, on_budget_exceeded=stopped_cb)
        self.web_server.tts_manager.modal_worker_nodes[wid] = live_node

        with patch.object(self.web_server.auth, "get_current_user", return_value=alice), \
             patch.object(self.web_server, "_is_admin_user", new=AsyncMock(return_value=False)), \
             patch.object(self.web_server.modal_deployer, "fetch_billing_summary", new=AsyncMock(return_value=fake_summary)):
            r_sync = await self.client.post(f"/api/modal/workers/{wid}/sync-billing")
            self.assertEqual(r_sync.status, 200)
            body = await r_sync.json()
            self.assertTrue(body["billing"]["breaker_triggered"])
            self.assertAlmostEqual(body["billing"]["effective_cost_usd"], 28.50, places=2)
            await asyncio.sleep(0.05)
            self.assertTrue(live_node.budget_paused)
            stopped_cb.assert_awaited_once()
            self.assertEqual((await self.db.get_modal_worker(wid))["status"], "budget_paused")
            await live_node.close()

    async def test_template_version_update_badge_flag(self):
        alice = {"user_id": "1001", "username": "alice"}
        with patch.object(self.web_server.auth, "get_current_user", return_value=alice), \
             patch.object(self.web_server, "_is_admin_user", new=AsyncMock(return_value=False)):
            r_create = await self.client.post(
                "/api/modal/workers",
                json={
                    "label": "Version Node",
                    "token_id": "ak-alice123456",
                    "token_secret": "as-alice654321",
                },
            )
            wid = (await r_create.json())["worker"]["worker_id"]
            await self.db.update_modal_worker(wid, {
                "status": "deployed",
                "endpoint_url": "https://ver.modal.run",
                "deployed_template_version": "2026.12.28.1",
            })
            w_old = (await (await self.client.get("/api/modal/workers")).json())["workers"][0]
            self.assertEqual(w_old["latest_template_version"], MODAL_APP_TEMPLATE_VERSION)
            self.assertTrue(w_old["template_update_available"])

            await self.db.update_modal_worker(wid, {"deployed_template_version": MODAL_APP_TEMPLATE_VERSION})
            w_new = (await (await self.client.get("/api/modal/workers")).json())["workers"][0]
            self.assertFalse(w_new["template_update_available"])


if __name__ == "__main__":
    unittest.main()
