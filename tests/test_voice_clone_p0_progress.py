"""P0 バグ修正・Phase 4a 学習進捗可視化・U4-B 昇格＆最良サンプル採用の単体テスト。"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import io
import math
import os
import struct
import tempfile
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from src.config import AppConfig
from src.database import Database
from src.stt.voice_clone_collector import (
    PROMOTION_MIN_BEST_QUALITY,
    PROMOTION_MIN_SAMPLES,
    PROMOTION_MIN_TOTAL_SEC,
    ScreeningResult,
    VoiceCloneCollector,
    VoiceCloneSegmentScreener,
)
from src.tts.voice_clone_client import VoiceCloneClient
from src.utils.voice_clone_crypto import VoiceCloneCrypto
from src.web.server import WebServer


def setUpModule():
    # 声の代わりに使う正弦波は、雑音除去が入っている環境では雑音として消されてしまう
    env = patch.dict(os.environ, {"VOICE_DENOISE_ENABLED": "0"})
    env.start()
    unittest.addModuleCleanup(env.stop)


def _make_dummy_wav(freq: float = 220.0, duration_sec: float = 0.5, sr: int = 24000) -> bytes:
    n = int(sr * duration_sec)
    samples = [int(8000 * math.sin(2.0 * math.pi * freq * i / sr)) for i in range(n)]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack(f"<{n}h", *samples))
    return buf.getvalue()


def _make_speech_pcm48_stereo(duration_sec: float = 2.6, amp: float = 0.25) -> bytes:
    sr = 48000
    n = int(sr * duration_sec)
    t = np.arange(n, dtype=np.float32) / sr
    voiced = amp * (np.sin(2 * math.pi * 180 * t) + 0.5 * np.sin(2 * math.pi * 360 * t) + 0.25 * np.sin(2 * math.pi * 720 * t))
    env = ((t % 0.8) < 0.6).astype(np.float32)
    sig = voiced * env + 0.002 * np.sin(2 * math.pi * 60 * t)
    pcm_mono = np.clip(sig * 32767.0, -32768.0, 32767.0).astype(np.int16)
    stereo = np.stack([pcm_mono, pcm_mono], axis=1).reshape(-1)
    return stereo.tobytes()


def _load_engine_module():
    mod_path = Path(__file__).resolve().parent.parent / "worker" / "voice_clone_engine" / "server.py"
    spec = importlib.util.spec_from_file_location("vc_engine_server_p0_test", str(mod_path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestP0EngineAndClient(unittest.IsolatedAsyncioTestCase):
    def test_p0_2_client_data_dir_without_attr(self):
        cfg = SimpleNamespace(
            voice_clone_engine_url="http://127.0.0.1:50041",
            voice_clone_engine_secret="sec-123",
            db_path="/tmp/test_vc_dir/bot.db",
        )
        client = VoiceCloneClient(config=cfg)
        self.assertEqual(client._get_data_dir(), "/tmp/test_vc_dir")
        # NameError が起きずに判定できること
        self.assertIsInstance(client.is_available(), bool)

    async def test_p0_3_speed_passthrough_and_p0_5_cancel_waiting_and_cuda_503(self):
        eng_mod = _load_engine_module()
        recorded = {}
        wav_out = _make_dummy_wav()

        class _SpeedBackend:
            def status(self):
                return {
                    "device": "cpu",
                    "cuda_required": True,
                    "cuda_available": False,
                    "model_loaded": False,
                    "watermarker_loaded": False,
                }

            def synthesize(self, text, ref_wav_bytes, language_id="ja", exaggeration=0.5, cfg_weight=0.5, speed=1.0):
                recorded["speed"] = speed
                time.sleep(0.15)
                return wav_out, "audioseal-v1"

        app = eng_mod.create_app(backend=_SpeedBackend(), secret="test-secret", max_queue_depth=2)
        from aiohttp.test_utils import TestClient, TestServer

        async with TestClient(TestServer(app)) as cli:
            # CUDA required & unavailable -> 503
            hr = await cli.get("/health")
            self.assertEqual(hr.status, 503)
            hdata = await hr.json()
            self.assertEqual(hdata["status"], "cuda_unavailable")
            self.assertEqual(hdata["device"], "cpu")

            import base64
            payload = {
                "text": "こんにちは",
                "reference_wav_b64": base64.b64encode(_make_dummy_wav()).decode("ascii"),
                "speed": 1.8,  # 1.5 にクランプされる
            }
            headers = {"Authorization": "Bearer test-secret"}

            # 1 件目で semaphore を占有しつつ、2 件目をタイムアウトキャンセル
            t1 = asyncio.create_task(cli.post("/v1/synthesize", json=payload, headers=headers))
            await asyncio.sleep(0.02)
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(
                    cli.post("/v1/synthesize", json=payload, headers=headers),
                    timeout=0.03,
                )
            r1 = await t1
            self.assertEqual(r1.status, 200)
            self.assertEqual(recorded["speed"], 1.5)

            await asyncio.sleep(0.05)
            hr2 = await cli.get("/health")
            hdata2 = await hr2.json()
            self.assertEqual(hdata2["active"], 0)
            self.assertEqual(hdata2["waiting"], 0)


class TestPhase4aProgressAndU4B(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "bot.db")
        self.config = SimpleNamespace(
            discord_token="dummy",
            azure_speech_key="dummy",
            db_path=self.db_path,
            data_dir=self.tmpdir.name,
            cache_dir=os.path.join(self.tmpdir.name, "cache"),
            voice_clone_engine_url="http://127.0.0.1:50041",
            voice_clone_selector_url="",
            worker_shared_secret="",
        )
        self.db = Database(self.db_path)
        await self.db.init_db()
        self.kek = "b" * 64
        self._env_patch = patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": self.kek})
        self._env_patch.start()
        self.crypto = VoiceCloneCrypto(data_dir=self.tmpdir.name)

    async def asyncTearDown(self):
        self._env_patch.stop()
        await self.db.close()
        self.tmpdir.cleanup()

    async def test_p0_4_reason_counts_ring_and_purge(self):
        uid = 80001
        dek = self.crypto.generate_user_dek()
        await self.db.upsert_voice_clone_consent(uid, "2026-12-v1", self.crypto.wrap_dek(dek, uid), auto_collect_enabled=True)
        collector = VoiceCloneCollector(db=self.db, config=self.config, bot_index=1)

        # too_short 連投: カウンタは毎回増え、イベントは 10s 間引き
        short_pcm = _make_speech_pcm48_stereo(0.4)
        await collector.process_captured_segment(100, uid, "s1", short_pcm, source_type="auto_vc")
        await collector.process_captured_segment(100, uid, "s1", short_pcm, source_type="auto_vc")

        # 採用 1 件
        ok_pcm = _make_speech_pcm48_stereo(2.6)
        r_ok = await collector.process_captured_segment(100, uid, "s1", ok_pcm, source_type="auto_vc")
        self.assertTrue(r_ok["accepted"])

        snap = collector.get_user_progress_snapshot(uid)
        self.assertEqual(snap["reason_counts"].get("too_short"), 2)
        self.assertEqual(snap["reason_counts"].get("accepted"), 1)
        too_short_evs = [e for e in snap["recent_events"] if e["reason"] == "too_short"]
        self.assertEqual(len(too_short_evs), 1)

        # 削除時メモリ消去
        collector.purge_user_memory(uid)
        snap_after = collector.get_user_progress_snapshot(uid)
        self.assertEqual(snap_after["reason_counts"], {})
        self.assertEqual(snap_after["recent_events"], [])

    async def test_u4b_promotion_and_best_quality_reference_selected(self):
        uid = 80002
        dek = self.crypto.generate_user_dek()
        await self.db.upsert_voice_clone_consent(uid, "2026-12-v1", self.crypto.wrap_dek(dek, uid), auto_collect_enabled=True)

        wav_best = _make_dummy_wav(freq=440.0, duration_sec=2.6)
        wav_worse = _make_dummy_wav(freq=220.0, duration_sec=2.6)
        seq = [
            ScreeningResult(True, "ok", 2.6, 0.88, 0.9, 25.0, wav_bytes=wav_best, embedding=[1.0] + [0.0] * 23),
            ScreeningResult(True, "ok", 2.6, 0.55, 0.7, 15.0, wav_bytes=wav_worse, embedding=[1.0] + [0.0] * 23),
        ]

        class _FakeScreener:
            def __init__(self):
                self.idx = 0

            async def screen_pcm(self, _pcm):
                res = seq[self.idx]
                self.idx += 1
                return res

        collector = VoiceCloneCollector(db=self.db, config=self.config, bot_index=1, screener=_FakeScreener())
        dummy_pcm = _make_speech_pcm48_stereo(2.6)

        # 同一 session_id のままでも合計 5.2s / 2件 / 最良品質 0.88 >= 0.50 で昇格する
        r1 = await collector.process_captured_segment(100, uid, "same-sess", dummy_pcm, source_type="auto_vc")
        self.assertTrue(r1["accepted"])
        self.assertEqual(r1["status"], "collecting")
        self.assertFalse(r1["promoted"])

        r2 = await collector.process_captured_segment(100, uid, "same-sess", dummy_pcm, source_type="auto_vc")
        self.assertTrue(r2["accepted"])
        self.assertEqual(r2["status"], "pending_approval")
        self.assertTrue(r2["promoted"])
        self.assertEqual(r2["sample_count"], PROMOTION_MIN_SAMPLES)
        self.assertGreaterEqual(r2["total_duration_sec"], PROMOTION_MIN_TOTAL_SEC)
        self.assertGreaterEqual(r2["best_quality_score"], PROMOTION_MIN_BEST_QUALITY)

        # ref.wav.enc に保存されたのは 2 件目（0.55）ではなく 1 件目（0.88 = wav_best）であること
        prof = await self.db.get_voice_clone_profile(uid)
        self.assertEqual(prof["reference_sha256"], hashlib.sha256(wav_best).hexdigest())

    async def test_multi_bot_progress_api_allowlist(self):
        uid = 80003
        dek = self.crypto.generate_user_dek()
        await self.db.upsert_voice_clone_consent(uid, "2026-12-v1", self.crypto.wrap_dek(dek, uid), auto_collect_enabled=True)

        c1 = VoiceCloneCollector(db=self.db, config=self.config, bot_index=1)
        c2 = VoiceCloneCollector(db=self.db, config=self.config, bot_index=2)
        c1.set_eligible_users(100, {uid})
        c1.set_guild_tap_mode(100, "stt_piggyback")
        c1._record_outcome(uid, 100, "auto_vc", False, "too_short", duration_sec=0.8)
        c2._record_outcome(uid, 200, "auto_vc", False, "contaminated", duration_sec=3.0)

        fake_member = SimpleNamespace(id=uid, bot=False)
        other_member = SimpleNamespace(id=999999, bot=False)
        fake_vc = SimpleNamespace(
            is_connected=lambda: True,
            channel=SimpleNamespace(members=[fake_member, other_member]),
        )
        cog1 = SimpleNamespace(voice_clone_collector=c1, bot=SimpleNamespace(guilds=[SimpleNamespace(voice_client=fake_vc)]))
        cog2 = SimpleNamespace(voice_clone_collector=c2, bot=SimpleNamespace(guilds=[]))

        ws = object.__new__(WebServer)
        ws.config = self.config
        ws.db = self.db
        ws._require_auth = lambda _req: {"user_id": str(uid)}
        ws._get_vc_crypto = lambda: self.crypto
        ws._iter_vc_cogs = lambda: [cog1, cog2]

        req = MagicMock(spec=web.Request)
        resp = await ws.api_get_my_voice_clone_progress(req)
        self.assertEqual(resp.status, 200)
        import json
        body = json.loads(resp.text)

        self.assertTrue(body["enabled"])
        self.assertEqual(body["stage"], "collecting")
        self.assertTrue(body["live"]["in_same_vc_with_bot"])
        self.assertTrue(body["live"]["listening"])
        self.assertEqual(body["metrics"]["reason_counts"].get("too_short"), 1)
        self.assertEqual(body["metrics"]["reason_counts"].get("contaminated"), 1)

        # 許可リスト外キー（本文・生音声・SSRC・同席者 ID）が一切含まれないこと
        allowed_event_keys = {
            "ts", "guild_id", "source_type", "accepted", "reason",
            "duration_sec", "quality_score", "similarity_bucket",
        }
        for ev in body["recent_events"]:
            self.assertTrue(set(ev.keys()).issubset(allowed_event_keys), f"Unexpected keys: {ev.keys()}")
        self.assertNotIn("999999", resp.text)

    async def test_active_profile_shows_engine_state(self):
        """有効なマイボイスの画面: 自動停止中のエンジンは使える扱い、動かせるエンジンがなければ赤で知らせる"""
        import json
        uid = 80004
        await self.db.upsert_voice_clone_consent(uid, "2026-12-v1", self.crypto.wrap_dek(self.crypto.generate_user_dek(), uid))
        profile = {**await self.db.get_voice_clone_profile(uid), "status": "active"}
        ws = object.__new__(WebServer)
        ws.config, ws.db = self.config, self.db
        ws._require_auth = lambda _req: {"user_id": str(uid)}
        ws._get_vc_crypto = lambda: self.crypto
        ws._iter_vc_cogs = lambda: []
        client = VoiceCloneClient(self.config)
        ws.tts_manager = SimpleNamespace(voice_clone_client=client)
        cases = (({"running": True}, "green"), ({"running": False, "sleeping": True}, "green"), ({"running": False}, "red"))
        for state, lamp in cases:
            client.pool.sync_lan_engine("gpu1", "http://gpu1:50041", "s", **state)
            with patch.object(self.db, "get_voice_clone_profile", AsyncMock(return_value=profile)):
                resp = await ws.api_get_my_voice_clone_progress(MagicMock(spec=web.Request))
            self.assertEqual(json.loads(resp.text)["lamp"], lamp, state)


if __name__ == "__main__":
    unittest.main()
