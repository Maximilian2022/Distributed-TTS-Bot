import asyncio
import json
import math
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
from aiohttp import web

from src.cache_manager import CacheManager
from src.config import AppConfig, TTSNodeConfig, VoiceConfig
from src.database import Database
from src.stt.voice_clone_collector import VoiceCloneCollector, VoiceCloneSegmentScreener
from src.stt.voice_receiver import VoiceStreamReceiver
from src.tts.node_pool import (
    VOICE_CLONE_COEXIST_PENALTY_MS,
    TTSNode,
    TTSNodePool,
    voice_clone_host_busy_context,
)
from src.utils.voice_clone_crypto import VoiceCloneCrypto
from src.web.server import WebServer


def setUpModule():
    # 声の代わりに使う正弦波は、雑音除去が入っている環境では雑音として消されてしまう
    env = patch.dict(os.environ, {"VOICE_DENOISE_ENABLED": "0"})
    env.start()
    unittest.addModuleCleanup(env.stop)


def _make_speech_like_pcm48_stereo(duration_sec: float = 2.5) -> bytes:
    """VAD・SNR・ZCR 基準を通過する 48kHz Stereo 16-bit PCM (疑似母音バースト + 低無音区間)。"""
    sr = 48000
    n = int(sr * duration_sec)
    t = np.arange(n, dtype=np.float32) / sr
    # 180Hz + 360Hz + 720Hz の疑似有声音
    voiced = 0.25 * (np.sin(2 * math.pi * 180 * t) + 0.5 * np.sin(2 * math.pi * 360 * t) + 0.25 * np.sin(2 * math.pi * 720 * t))
    # 75% 有声 / 25% 無音 (SNR >= 8dB を満たす自然な区切り)
    env = ((t % 0.8) < 0.6).astype(np.float32)
    sig = voiced * env + 0.002 * np.sin(2 * math.pi * 60 * t)
    pcm_mono = np.clip(sig * 32767.0, -32768.0, 32767.0).astype(np.int16)
    stereo = np.stack([pcm_mono, pcm_mono], axis=1).reshape(-1)
    return stereo.tobytes()


class TestVoiceClonePhaseCD(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="vc_phase_cd_")
        self.data_dir = os.path.join(self.tmpdir, "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self.db_path = os.path.join(self.data_dir, "bot.db")
        self.db = Database(self.db_path)
        await self.db.init_db()
        self.cache = CacheManager(
            cache_dir=os.path.join(self.tmpdir, "cache"),
            voicevox_cache_dir=os.path.join(self.tmpdir, "cache_vv"),
            clone_cache_dir=os.path.join(self.tmpdir, "cache_clone"),
        )
        self.cache.set_database(self.db)
        self.kek = "12" * 32
        self.crypto = VoiceCloneCrypto(self.kek)
        self.config = AppConfig(
            db_path=self.db_path,
            cache_dir=os.path.join(self.tmpdir, "cache"),
            voicevox_cache_dir=os.path.join(self.tmpdir, "cache_vv"),
            default_speaker="nanami",
            voices={
                "nanami": VoiceConfig(
                    id="nanami", name="Nanami", gender="female", description="default",
                    provider="azure", azure_voice="ja-JP-NanamiNeural",
                )
            },
        )

    async def asyncTearDown(self):
        await self.db.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def test_voice_receiver_op13_eviction_and_verified_tap(self):
        ws = SimpleNamespace(_hook=None)
        vc = SimpleNamespace(
            _connection=SimpleNamespace(ws=ws),
            guild=SimpleNamespace(id=1, get_member=lambda uid: SimpleNamespace(display_name=f"U{uid}")),
            is_connected=lambda: True,
        )
        rec = VoiceStreamReceiver(voice_client=vc, dispatcher=None, gateway_url="", hayamimi_enabled=False)
        rec._install_ws_hook()

        # op=5 で確定マッピング登録
        await ws._hook(None, {"op": 5, "d": {"ssrc": 42, "user_id": "1001"}})
        self.assertEqual(rec._verified_ssrc_to_user.get(42), 1001)
        rec._decoders[42] = object()
        rec._pending_pcm[42] = [b"x"]

        # op=13 (CLIENT_DISCONNECT) で即時完全破棄
        await ws._hook(None, {"op": 13, "d": {"user_id": "1001"}})
        self.assertNotIn(42, rec._ssrc_to_user)
        self.assertNotIn(42, rec._verified_ssrc_to_user)
        self.assertNotIn(42, rec._decoders)
        self.assertNotIn(42, rec._pending_pcm)

    async def test_multi_bot_collect_lock(self):
        self.assertTrue(await self.db.acquire_voice_clone_collect_lock(10, 1, 100, "s1", ttl_sec=60.0))
        # 同一 Bot・同一セッションは延長 OK
        self.assertTrue(await self.db.acquire_voice_clone_collect_lock(10, 1, 100, "s1", ttl_sec=60.0))
        # 別 Bot は排他拒否
        self.assertFalse(await self.db.acquire_voice_clone_collect_lock(10, 2, 100, "s2", ttl_sec=60.0))
        # 解放後は別 Bot が取得可能
        await self.db.release_voice_clone_collect_lock(10, 1, "s1")
        self.assertTrue(await self.db.acquire_voice_clone_collect_lock(10, 2, 100, "s2", ttl_sec=60.0))

    async def test_collector_screening_and_multi_session_promotion(self):
        uid = 30001
        dek = self.crypto.generate_user_dek()
        wrapped = self.crypto.wrap_dek(dek, uid)
        await self.db.upsert_voice_clone_consent(uid, "2026-12-v1", wrapped, auto_collect_enabled=True)

        screener = VoiceCloneSegmentScreener()
        pcm = _make_speech_like_pcm48_stereo(2.5)
        collector = VoiceCloneCollector(db=self.db, config=self.config, bot_index=1, screener=screener)

        with patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": self.kek}):
            # 短すぎる音声は拒否
            short_res = await collector.process_captured_segment(100, uid, "sess-1", _make_speech_like_pcm48_stereo(0.5))
            self.assertFalse(short_res["accepted"])
            self.assertEqual(short_res["reason"], "too_short")

            # 1 セッション目: collecting 維持
            r1 = await collector.process_captured_segment(100, uid, "sess-1", pcm, source_type="auto_vc")
            self.assertTrue(r1["accepted"], r1)
            self.assertEqual(r1["status"], "collecting")
            self.assertFalse(r1["promoted"])

            # 2 セッション目 (別 session_id & 同一話者特徴): pending_approval 昇格
            r2 = await collector.process_captured_segment(100, uid, "sess-2", pcm, source_type="auto_vc")
            self.assertTrue(r2["accepted"], r2)
            self.assertEqual(r2["status"], "pending_approval")
            self.assertTrue(r2["promoted"])

            # 同時発話マークされたバッファは破棄
            collector.set_eligible_users(100, {uid})
            collector.on_verified_pcm(100, uid, 11, pcm[:3840], 10.0, other_active_ssrcs=1)
            self.assertTrue(collector._buffers[(100, uid)].contaminated)

    async def test_web_my_voice_clone_and_admin_report_apis(self):
        owner, other = 40001, 40002
        dek = self.crypto.generate_user_dek()
        wrapped = self.crypto.wrap_dek(dek, owner)
        await self.db.upsert_voice_clone_consent(owner, "2026-12-v1", wrapped, auto_collect_enabled=True)
        pcm = _make_speech_like_pcm48_stereo(2.5)
        collector = VoiceCloneCollector(db=self.db, config=self.config, bot_index=1)
        with patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": self.kek}):
            r_seg = await collector.process_captured_segment(100, owner, "s-enroll", pcm, source_type="enroll")
        sample_id = r_seg["sample_id"]

        ws = object.__new__(WebServer)
        ws.config = self.config
        ws.db = self.db
        ws.cache_manager = self.cache
        ws.TARGET_MANIFEST_VERSION = "2026.12.28.3"
        ws._require_auth = lambda req: req["_user"]
        ws._require_admin = AsyncMock(return_value={"user_id": 1, "is_admin": True})

        def _req(uid: int, body=None, match_info=None, query=None):
            r = MagicMock(spec=web.Request)
            r.__getitem__.side_effect = lambda k: {"user_id": uid} if k == "_user" else None
            r.match_info = match_info or {}
            r.query = query or {}
            r.json = AsyncMock(return_value=body or {})
            return r

        self.assertIn("voice_clone_collect_locks", WebServer._HA_SNAPSHOT_EXCLUDED_TABLES)
        manifest = ws._build_worker_manifest()
        self.assertIn("voice_clone_engine", manifest["optional_services"])
        self.assertIn("voicevox", manifest["engines"])

        with patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": self.kek}):
            # 本人取得・試聴・承認 OK / 他人試聴 403
            me_resp = json.loads((await ws.api_get_my_voice_clone(_req(owner))).body)
            self.assertEqual(len(me_resp["samples"]), 1)

            a_other_no_prof = await ws.api_voice_clone_sample_audio(_req(other, match_info={"sample_id": str(sample_id)}))
            self.assertEqual(a_other_no_prof.status, 404)
            # プロファイルを持つ別ユーザーからも試聴不可 (403)
            other_dek = self.crypto.generate_user_dek()
            await self.db.upsert_voice_clone_consent(other, "2026-12-v1", self.crypto.wrap_dek(other_dek, other), auto_collect_enabled=True)
            a_other = await ws.api_voice_clone_sample_audio(_req(other, match_info={"sample_id": str(sample_id)}))
            self.assertEqual(a_other.status, 403)

            a_owner = await ws.api_voice_clone_sample_audio(_req(owner, match_info={"sample_id": str(sample_id)}))
            self.assertEqual(a_owner.status, 200)
            self.assertEqual(a_owner.headers.get("Cache-Control"), "no-store")
            self.assertEqual(a_owner.headers.get("X-Content-Type-Options"), "nosniff")

            ap_resp = await ws.api_voice_clone_approve(_req(owner, body={"sample_id": sample_id, "use_now": True}))
            self.assertEqual(ap_resp.status, 200)
            self.assertEqual((await self.db.get_voice_clone_profile(owner))["status"], "active")

            # 通報 & 管理者強制削除付き解決
            rep = json.loads((await ws.api_voice_clone_report(_req(other, body={"target_user_id": owner, "guild_id": 100, "reason": "test"}))).body)
            self.assertTrue(rep["success"])
            list_rep = json.loads((await ws.api_admin_voice_clone_reports(_req(1))).body)
            self.assertEqual(len(list_rep["reports"]), 1)
            res_rep = json.loads((await ws.api_admin_resolve_voice_clone_report(
                _req(1, body={"status": "resolved", "purge_target": True}, match_info={"report_id": str(rep["report_id"])})
            )).body)
            self.assertTrue(res_rep["success"])
            self.assertEqual((await self.db.get_voice_clone_profile(owner))["status"], "revoked")

    def test_node_pool_coexist_penalty_only_when_alt_gpu_exists(self):
        pool = TTSNodePool(node_configs=[], engine_name="voicevox")
        n3090 = TTSNode(TTSNodeConfig(id="n3090", url="http://192.168.11.200:50021", priority=1))
        n3090.specs = {"gpu": True}
        n3090.is_healthy = True
        n1080 = TTSNode(TTSNodeConfig(id="n1080", url="http://192.168.11.207:50021", priority=2))
        n1080.specs = {"gpu": True}
        n1080.is_healthy = True
        ncpu = TTSNode(TTSNodeConfig(id="ncpu", url="http://192.168.11.245:50021", priority=3))
        ncpu.specs = {"gpu": False}
        ncpu.is_healthy = True

        with voice_clone_host_busy_context("http://192.168.11.200:50041"):
            # 代替 GPU あり → +300ms
            self.assertEqual(pool._clone_penalty_ms_for(n3090, [n3090, n1080]), VOICE_CLONE_COEXIST_PENALTY_MS)
            # 代替 GPU なし (CPU のみ) → 0ms (逆効果迂回防止)
            self.assertEqual(pool._clone_penalty_ms_for(n3090, [n3090, ncpu]), 0.0)
        self.assertEqual(pool._clone_penalty_ms_for(n3090, [n3090, n1080]), 0.0)

    def test_app_js_new_voice_clone_block_is_xss_safe(self):
        content = Path("src/web/static/app.js").read_text(encoding="utf-8")
        marker = "本人限定マイボイスクローン & 管理者通報管理"
        self.assertIn(marker, content)
        tail = content[content.index(marker):]
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "alert(", "confirm(", "prompt("):
            self.assertNotIn(forbidden, tail)

    async def test_dual_ai_audit_core_fixes_h1_h2_h3_m1_m7_m9(self):
        import discord
        from src.cogs.vc_handler import VCHandlerCog

        # 1. H1 A案: get_member が None でも fetch_member が見つける or 例外時は purge しない / NotFound のみ False
        cog = object.__new__(VCHandlerCog)
        cog.bot_pool = None
        g_present = SimpleNamespace(
            id=1,
            get_member=lambda _uid: None,
            fetch_member=AsyncMock(return_value=SimpleNamespace(id=99)),
        )
        cog.bot = SimpleNamespace(guilds=[g_present])
        self.assertTrue(await cog._user_has_any_shared_guild(99))

        g_err = SimpleNamespace(
            id=2,
            get_member=lambda _uid: None,
            fetch_member=AsyncMock(side_effect=RuntimeError("network error")),
        )
        cog.bot = SimpleNamespace(guilds=[g_err])
        self.assertTrue(await cog._user_has_any_shared_guild(99))

        fake_resp = SimpleNamespace(status=404, reason="Not Found")
        g_notfound = SimpleNamespace(
            id=3,
            get_member=lambda _uid: None,
            fetch_member=AsyncMock(side_effect=discord.NotFound(fake_resp, "Unknown Member")),
        )
        cog.bot = SimpleNamespace(guilds=[g_notfound])
        self.assertFalse(await cog._user_has_any_shared_guild(99))

        # 2. H2+H3: 別スレッドからの on_verified_pcm 投入 + flush_expired で Future 安全解決
        uid = 70001
        dek = self.crypto.generate_user_dek()
        await self.db.upsert_voice_clone_consent(uid, "2026-12-v1", self.crypto.wrap_dek(dek, uid), auto_collect_enabled=True)
        collector = VoiceCloneCollector(db=self.db, config=self.config, bot_index=1)
        fut = collector.start_enroll_capture(100, uid, seconds=10)
        import threading
        t_now = time.time()
        loop = asyncio.get_running_loop()
        th = threading.Thread(
            target=lambda: collector.on_verified_pcm(100, uid, 1, b"\x00" * 100, t_now, 0, loop=loop)
        )
        th.start()
        th.join()
        collector.flush_expired(now=t_now + 20.0, loop=loop)
        res_enr = await asyncio.wait_for(fut, timeout=2.0)
        self.assertFalse(res_enr["accepted"])
        self.assertEqual(res_enr["reason"], "too_short")

        # 3. M1: キャッシュキーに epoch が含まれること + 再同意で旧サンプル削除
        k_e1 = CacheManager.generate_cache_key(f"clone:{uid}", "0%", 1.0, "テスト", user_id=uid, clone_epoch=1)
        k_e2 = CacheManager.generate_cache_key(f"clone:{uid}", "0%", 1.0, "テスト", user_id=uid, clone_epoch=2)
        self.assertNotEqual(k_e1, k_e2)

        # 4. M9: 埋め込み比較例外時に auto_vc がフェイルクローズで拒否されること
        await self.db.update_voice_clone_profile_state(uid, embedding_enc="corrupted-enc")
        with patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": self.kek}):
            r_m9 = await collector.process_captured_segment(
                100, uid, "s-m9", _make_speech_like_pcm48_stereo(2.5), source_type="auto_vc"
            )
        self.assertFalse(r_m9["accepted"])
        self.assertEqual(r_m9["reason"], "embedding_compare_error")

        # 5. M7 A案: active 状態からの再 enroll は既存 status=active と reference_rel_path を維持しつつ新候補追加
        uid_m7 = 70002
        dek2 = self.crypto.generate_user_dek()
        await self.db.upsert_voice_clone_consent(uid_m7, "2026-12-v1", self.crypto.wrap_dek(dek2, uid_m7), auto_collect_enabled=True)
        await self.db.update_voice_clone_profile_state(
            uid_m7, status="active", reference_rel_path="orig_ref.wav.enc", reference_sha256="origsha"
        )
        with patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": self.kek}):
            r_m7 = await collector.process_captured_segment(
                100, uid_m7, "s-reenroll", _make_speech_like_pcm48_stereo(2.5), source_type="enroll"
            )
        self.assertTrue(r_m7["accepted"], r_m7)
        self.assertTrue(r_m7["re_enroll"])
        prof_m7 = await self.db.get_voice_clone_profile(uid_m7)
        self.assertEqual(prof_m7["status"], "active")
        self.assertEqual(prof_m7["reference_rel_path"], "orig_ref.wav.enc")

        # 6. H4: 処理中 revoke で update が None ならサンプル行もロールバック削除されること
        uid_h4 = 70003
        dek3 = self.crypto.generate_user_dek()
        await self.db.upsert_voice_clone_consent(uid_h4, "2026-12-v1", self.crypto.wrap_dek(dek3, uid_h4), auto_collect_enabled=True)
        orig_update = self.db.update_voice_clone_profile_state
        async def _revoke_midway(*args, **kwargs):
            await self.db.revoke_and_purge_voice_clone_db(uid_h4)
            return await orig_update(*args, **kwargs)
        with patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": self.kek}), \
             patch.object(self.db, "update_voice_clone_profile_state", side_effect=_revoke_midway):
            r_h4 = await collector.process_captured_segment(
                100, uid_h4, "s-h4", _make_speech_like_pcm48_stereo(2.5), source_type="enroll"
            )
        self.assertFalse(r_h4["accepted"])
        self.assertEqual(r_h4["reason"], "revoked_during_processing")
        self.assertEqual(len(await self.db.list_voice_clone_samples(uid_h4)), 0)
