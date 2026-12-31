"""VoiceClone v2.1 テスト: Hayamimi 語彙重複ガード付き自動結合・active 後継続収集・候補入れ替え API。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
from aiohttp import web

from src.cache_manager import CacheManager
from src.database import Database
from src.stt.dispatcher import SpeechDispatcher
from src.stt.voice_clone_collector import (
    MAX_SAMPLES_PER_USER,
    VoiceCloneCollector,
    VoiceCloneSegmentScreener,
    ScreeningResult,
)
from src.utils import denoise
from src.utils.voice_clone_composite import (
    COMPOSITE_GAP_MS,
    MAX_COMPOSITE_CANDIDATES,
    build_composite_wav,
    compute_transcript_similarity,
    is_transcript_too_similar,
    select_diverse_composite_sources,
)
from src.utils.voice_clone_crypto import VoiceCloneCrypto, provision_local_kek
from src.utils.voice_clone_storage import load_encrypted_audio_blob, save_encrypted_audio_blob
from src.web.server import WebServer


def setUpModule():
    # 声の代わりに使う正弦波は、雑音除去が入っている環境では雑音として消されてしまう
    env = patch.dict(os.environ, {"VOICE_DENOISE_ENABLED": "0"})
    env.start()
    unittest.addModuleCleanup(env.stop)


def _make_sine_wav(duration_sec: float = 3.5, freq: float = 220.0, sr: int = 24000, amp: float = 0.25) -> bytes:
    n = int(sr * duration_sec)
    t = np.arange(n, dtype=np.float32) / float(sr)
    sig = amp * np.sin(2.0 * np.pi * freq * t)
    pcm = np.clip(sig * 32767.0, -32768.0, 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def _make_dummy_pcm_48k(duration_sec: float = 3.5) -> bytes:
    n = int(48000 * duration_sec)
    return b"\x00\x00\x00\x00" * n


class TestVoiceCloneCompositeUnit(unittest.TestCase):
    def test_transcript_encrypt_decrypt_and_aad_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            provision_local_kek(td)
            crypto = VoiceCloneCrypto(data_dir=td)
            dek1 = crypto.generate_user_dek()
            dek2 = crypto.generate_user_dek()

            enc = crypto.encrypt_transcript("今日はいい天気ですね！", dek1, user_id=1001)
            self.assertTrue(enc.startswith("vctxt:v1:"))
            self.assertEqual(crypto.decrypt_transcript(enc, dek1, user_id=1001), "今日はいい天気ですね！")
            # 他ユーザー / 別鍵では復号不可（空文字）
            self.assertEqual(crypto.decrypt_transcript(enc, dek1, user_id=1002), "")
            self.assertEqual(crypto.decrypt_transcript(enc, dek2, user_id=1001), "")
            self.assertEqual(crypto.encrypt_transcript("   ", dek1, user_id=1001), "")

    def test_similarity_guard_and_diverse_selection(self):
        self.assertGreaterEqual(compute_transcript_similarity("了解", "了解です"), 1.0)
        self.assertTrue(is_transcript_too_similar("了解です！", "了解です。"))
        self.assertFalse(is_transcript_too_similar("今日はとても天気がいいですね", "明日サーバーのメンテナンスを行います"))

        samples = [
            {"id": 1, "source_type": "auto_vc", "duration_sec": 3.5, "quality_score": 0.90, "transcript": "了解です", "session_id": "s1"},
            {"id": 2, "source_type": "auto_vc", "duration_sec": 3.6, "quality_score": 0.88, "transcript": "了解", "session_id": "s1"},
            {"id": 3, "source_type": "auto_vc", "duration_sec": 4.0, "quality_score": 0.85, "transcript": "ありがとうございます、助かります", "session_id": "s2"},
            {"id": 4, "source_type": "auto_vc", "duration_sec": 4.2, "quality_score": 0.80, "transcript": "明日の夜にみんなでゲームしましょう", "session_id": "s3"},
            {"id": 5, "source_type": "auto_composite", "duration_sec": 11.0, "quality_score": 0.95, "transcript": "skip", "session_id": "s4"},
        ]
        picked = select_diverse_composite_sources(samples)
        picked_ids = [p["id"] for p in picked]
        self.assertIn(1, picked_ids)
        self.assertNotIn(2, picked_ids)  # 「了解」は「了解です」と被るため除外
        self.assertIn(3, picked_ids)
        self.assertIn(4, picked_ids)
        self.assertNotIn(5, picked_ids)

        # Hayamimi 未稼働（字幕なし）でもフォールバック選定できる
        untranscribed = [
            {"id": 11, "source_type": "auto_vc", "duration_sec": 3.5, "quality_score": 0.85, "transcript": "", "session_id": "a"},
            {"id": 12, "source_type": "auto_vc", "duration_sec": 3.5, "quality_score": 0.84, "transcript": "", "session_id": "b"},
            {"id": 13, "source_type": "auto_vc", "duration_sec": 3.8, "quality_score": 0.83, "transcript": "", "session_id": "c"},
        ]
        picked_fb = select_diverse_composite_sources(untranscribed)
        self.assertEqual(len(picked_fb), 3)

    def test_build_composite_wav_format_gap_and_trim(self):
        w1 = _make_sine_wav(duration_sec=5.0, freq=220.0, amp=0.08)
        w2 = _make_sine_wav(duration_sec=6.0, freq=330.0, amp=0.40)
        w3 = _make_sine_wav(duration_sec=7.0, freq=440.0, amp=0.20)
        out_wav, dur = build_composite_wav([w1, w2, w3], gap_ms=COMPOSITE_GAP_MS, max_total_sec=15.0)
        self.assertLessEqual(dur, 15.0)
        self.assertGreaterEqual(dur, 14.9)
        with wave.open(io.BytesIO(out_wav), "rb") as wf:
            self.assertEqual(wf.getnchannels(), 1)
            self.assertEqual(wf.getsampwidth(), 2)
            self.assertEqual(wf.getframerate(), 24000)


class _StubScreener(VoiceCloneSegmentScreener):
    def __init__(self, quality: float = 0.75, duration: float = 4.2, freq: float = 220.0):
        super().__init__()
        self.quality = quality
        self.duration = duration
        self.freq = freq

    def screen_pcm_sync(self, pcm_48k_stereo: bytes) -> ScreeningResult:
        wav = _make_sine_wav(duration_sec=self.duration, freq=self.freq)
        emb = [1.0, 0.0, 0.0, 0.0]
        return ScreeningResult(
            accepted=True,
            reason="ok",
            duration_sec=self.duration,
            quality_score=self.quality,
            voiced_ratio=0.9,
            snr_db=20.0,
            wav_bytes=wav,
            embedding=emb,
        )


class TestVoiceCloneCompositeIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.td.name)
        provision_local_kek(self.data_dir)
        self.crypto = VoiceCloneCrypto(data_dir=self.data_dir)
        self.db = Database(str(self.data_dir / "bot.db"))
        await self.db.init_db()
        self.cache = CacheManager(
            cache_dir=str(self.data_dir / "cache"),
            clone_cache_dir=str(self.data_dir / "cache_voice_clone"),
        )
        self.config = SimpleNamespace(
            db_path=str(self.data_dir / "bot.db"),
            data_dir=str(self.data_dir),
            default_speaker="nanami",
            voice_clone_selector_url="",
            worker_shared_secret="",
        )
        self.uid = 310034034690359308
        self.dek = self.crypto.generate_user_dek()
        wrapped = self.crypto.wrap_dek(self.dek, self.uid)
        await self.db.upsert_voice_clone_consent(self.uid, "2026-12-v1", wrapped, auto_collect_enabled=True)

    async def asyncTearDown(self):
        await self.db.close()
        self.td.cleanup()

    async def test_active_continuous_collect_auto_composite_and_purge(self):
        # 初期サンプルを 1 本適用して active にする
        init_wav = _make_sine_wav(duration_sec=4.0, freq=200.0)
        init_sha = hashlib.sha256(init_wav).hexdigest()
        init_rel = save_encrypted_audio_blob(self.crypto, self.data_dir, self.uid, self.dek, "sample_audio", "init.wav.enc", init_wav)
        ref_rel = save_encrypted_audio_blob(self.crypto, self.data_dir, self.uid, self.dek, "reference_audio", "ref.wav.enc", init_wav)
        init_txt = self.crypto.encrypt_transcript("おはようございます、今日もよろしく", self.dek, self.uid)
        await self.db.add_voice_clone_sample(
            self.uid, 123, "s0", init_rel, 4.0, "enroll", 1.0, 0.65, "candidate",
            transcript_enc=init_txt, audio_sha256=init_sha,
        )
        await self.db.update_voice_clone_profile_state(
            self.uid, status="active", reference_rel_path=ref_rel, reference_sha256=init_sha
        )

        collector = VoiceCloneCollector(self.db, self.config, screener=_StubScreener(quality=0.82, duration=4.5, freq=260.0))
        now = time.time()
        collector.record_hayamimi_transcript(123, self.uid, "明日の会議は三時からです", ts=now)
        res1 = await collector.process_captured_segment(
            123, self.uid, "s1", _make_dummy_pcm_48k(4.5), source_type="auto_vc", started_at=now - 4.0, ended_at=now
        )
        self.assertTrue(res1["accepted"])
        self.assertIsNotNone(res1["composite_sample_id"])

        # active 中は本番 reference_sha256 が自動で上書きされないこと
        prof = await self.db.get_voice_clone_profile(self.uid)
        self.assertEqual(prof["status"], "active")
        self.assertEqual(prof["reference_sha256"], init_sha)

        # purge_user_memory で字幕リングバッファも即時消去されること
        collector.purge_user_memory(self.uid)
        self.assertEqual(collector._collect_transcript_window(123, self.uid, now - 60, now + 60), "")

    async def test_single_limit_replaces_lowest_unprotected_only(self):
        collector = VoiceCloneCollector(self.db, self.config, screener=_StubScreener(quality=0.90, duration=3.0, freq=280.0))
        # 上限 12 件を低品質 (0.50〜0.61) で満たし、id=1 を現在適用中として保護
        protected_sha = ""
        for i in range(MAX_SAMPLES_PER_USER):
            w = _make_sine_wav(duration_sec=2.0, freq=200.0 + i * 5)
            sha = hashlib.sha256(w).hexdigest()
            rel = save_encrypted_audio_blob(self.crypto, self.data_dir, self.uid, self.dek, "sample_audio", f"old_{i}.wav.enc", w)
            await self.db.add_voice_clone_sample(
                self.uid, 123, f"s{i}", rel, 2.0, "auto_vc", 0.9, 0.50 + i * 0.01, "candidate",
                audio_sha256=sha,
            )
            if i == 0:
                protected_sha = sha
        await self.db.update_voice_clone_profile_state(self.uid, status="active", reference_sha256=protected_sha)

        res = await collector.process_captured_segment(123, self.uid, "s_new", _make_dummy_pcm_48k(3.0), source_type="auto_vc")
        self.assertTrue(res["accepted"])
        self.assertIsNotNone(res["replaced_sample_id"])
        rows = await self.db.list_voice_clone_samples(self.uid)
        # 保護対象の i=0 が残っていること
        self.assertTrue(any(r.get("audio_sha256") == protected_sha for r in rows))

    async def test_noise_is_removed_before_saving(self):
        t = np.arange(24000 * 3) / 24000
        voice = (0.3 * np.sin(2 * np.pi * 220 * t) * (t % 1.0 < 0.8)).astype(np.float32)
        collector = VoiceCloneCollector(self.db, self.config, screener=_StubScreener(quality=0.70))
        pcm = _make_dummy_pcm_48k(3.0)

        async def _process(session, **denoised):
            with patch.object(denoise, "available", return_value=True), \
                    patch.object(denoise, "denoise", AsyncMock(**denoised)) as fn:
                res = await collector.process_captured_segment(123, self.uid, session, pcm, source_type="enroll")
            self.assertEqual(fn.await_args.args[0].size, 48000 * 3)
            return res

        # 消した後の音声を保存し、品質は消す前の値を使う
        res = await _process("s1", return_value=voice)
        self.assertEqual((res["accepted"], res["quality_score"], res["duration_sec"]), (True, 0.70, 3.0))
        row = (await self.db.list_voice_clone_samples(self.uid))[0]
        saved = load_encrypted_audio_blob(self.crypto, self.data_dir, self.uid, self.dek, "sample_audio", row["rel_path"])
        self.assertEqual(row["audio_sha256"], hashlib.sha256(saved).hexdigest())
        with wave.open(io.BytesIO(saved)) as wf:
            pcm16 = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)
        np.testing.assert_allclose(pcm16 / 32767.0, voice, atol=1e-3)

        # 声が残らない録音は採用しない
        res = await _process("s2", return_value=np.zeros_like(voice))
        self.assertEqual((res["accepted"], res["reason"]), (False, "too_quiet"))
        # 消せなかったときは元の録音を使う
        with self.assertLogs("src.stt.voice_clone_collector", "WARNING"):
            res = await _process("s3", side_effect=denoise.DenoiseError("x"))
        self.assertEqual((res["accepted"], res["duration_sec"]), (True, 4.2))

    async def test_dispatcher_transcript_hook(self):
        disp = SpeechDispatcher(bot=MagicMock(), text_channel_id=None)
        received = []
        disp.set_transcript_hook(lambda uid, txt, ts: received.append((uid, txt)))
        await disp.on_transcript(self.uid, "tester", {"text": "こんにちは", "is_final": True, "seq": 1})
        await disp.on_transcript(self.uid, "tester", {"text": "途中", "is_final": False, "seq": 2})
        self.assertEqual(received, [(self.uid, "こんにちは")])

    async def test_web_api_composite_rebuild_switch_and_delete_protection(self):
        ids = []
        for idx, (dur, freq, txt) in enumerate([
            (4.5, 220.0, "おはようございます"),
            (4.5, 330.0, "サーバーの監視状況は正常です"),
        ]):
            w = _make_sine_wav(duration_sec=dur, freq=freq)
            sha = hashlib.sha256(w).hexdigest()
            rel = save_encrypted_audio_blob(self.crypto, self.data_dir, self.uid, self.dek, "sample_audio", f"api_{idx}.wav.enc", w)
            sid = await self.db.add_voice_clone_sample(
                self.uid, 123, f"as{idx}", rel, dur, "auto_vc", 0.9, 0.80, "candidate",
                transcript_enc=self.crypto.encrypt_transcript(txt, self.dek, self.uid),
                audio_sha256=sha,
            )
            ids.append((sid, sha))
        await self.db.update_voice_clone_profile_state(self.uid, status="active", reference_rel_path="ref.wav.enc", reference_sha256=ids[0][1])

        ws = WebServer.__new__(WebServer)
        ws.config = self.config
        ws.db = self.db
        ws.cache_manager = self.cache
        ws._require_auth = lambda _req: {"user_id": self.uid}

        # 手動結合 (2件)
        req_merge = MagicMock()
        req_merge.json = AsyncMock(return_value={"sample_ids": [ids[0][0], ids[1][0]]})
        resp_merge = await ws.api_voice_clone_composite_rebuild(req_merge)
        self.assertEqual(resp_merge.status, 200)
        merge_data = json.loads(resp_merge.text)
        self.assertTrue(merge_data["created"])
        comp_id = merge_data["sample_id"]

        # GET /api/me/voice_clone で transcript・is_composite・has_newer_composite_candidate が返る
        resp_get = await ws.api_get_my_voice_clone(MagicMock())
        get_data = json.loads(resp_get.text)
        self.assertTrue(get_data["profile"]["has_newer_composite_candidate"])
        comp_row = next(s for s in get_data["samples"] if s["id"] == comp_id)
        self.assertTrue(comp_row["is_composite"])
        self.assertEqual(sorted(comp_row["composite_source_ids"]), sorted([ids[0][0], ids[1][0]]))
        self.assertIn("おはようございます", comp_row["transcript"])

        # 現在適用中サンプルは DELETE 409 で保護
        req_del_active = MagicMock()
        req_del_active.match_info = {"sample_id": str(ids[0][0])}
        resp_del_active = await ws.api_voice_clone_sample_delete(req_del_active)
        self.assertEqual(resp_del_active.status, 409)

        # 結合候補へ切替時にキャッシュがパージされる
        await self.cache.save(
            CacheManager.generate_cache_key(f"clone:{self.uid}", "+0%", 1.0, "hello", user_id=self.uid, clone_epoch=1),
            _make_sine_wav(1.0),
            provider="voice_clone",
        )
        req_app = MagicMock()
        req_app.json = AsyncMock(return_value={"sample_id": comp_id, "use_now": False})
        resp_app = await ws.api_voice_clone_approve(req_app)
        self.assertEqual(resp_app.status, 200)
        user_cache_dir = self.cache.clone_cache_dir / f"u{self.uid}"
        self.assertFalse(user_cache_dir.exists())

        # 切替後は旧単体サンプルが削除可能になる
        resp_del_old = await ws.api_voice_clone_sample_delete(req_del_active)
        self.assertEqual(resp_del_old.status, 200)


if __name__ == "__main__":
    unittest.main()
