"""「笑」「w」を笑い声にする機能のテスト: 原文判定・タグ生成・笑い声の検出と保存・参照音声・ON/OFF。"""

import asyncio
import base64
import io
import json
import tempfile
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np

import src.stt.voice_clone_collector as collector_mod
from src.database import Database
from src.stt.laugh_detector import analyze_laugh, is_laugh_transcript
from src.stt.voice_clone_collector import MAX_LAUGH_SAMPLES_PER_USER, VoiceCloneCollector
from src.tts.laugh import (
    CURRENT_LAUGH_PLAN,
    LaughPlan,
    build_laugh_plan,
    detect_laugh,
    dominant_style,
    pick_reference_ids,
)
from src.tts.manager import TTSManager
from src.tts.voice_clone_client import VoiceCloneClient, prepare_raw_text_ja
from src.utils.text_cleaner import TextCleaner
from src.utils.voice_clone_crypto import VoiceCloneCrypto, provision_local_kek
from src.utils.voice_clone_storage import save_encrypted_audio_blob, set_laugh_enabled
from src.web.server import WebServer

SR = 24000
UID = 4242


def _voice(sec: float, f0: float, formant: float, sr: int = SR) -> np.ndarray:
    t = np.arange(int(sr * sec)) / sr
    sig = sum(np.sin(2 * np.pi * f0 * k * t) * np.exp(-((f0 * k - formant) / 500.0) ** 2) for k in range(1, 20))
    return (sig * np.hanning(t.size)).astype(np.float32)


def _laugh(pulses: int = 6, f0: float = 180.0, sr: int = SR) -> np.ndarray:
    unit = np.concatenate([_voice(0.12, f0, 800.0, sr), np.zeros(int(sr * 0.07), np.float32)])
    sig = np.tile(unit, pulses)
    return 0.3 * sig / np.abs(sig).max()


def _speech(sr: int = SR) -> np.ndarray:
    parts = []
    for dur, gap, f0, formant in ((0.09, 0.03, 150, 400), (0.2, 0.1, 170, 2200), (0.07, 0.02, 140, 900),
                                  (0.25, 0.16, 160, 3000), (0.1, 0.04, 130, 500), (0.15, 0.05, 150, 1700)):
        parts += [_voice(dur, f0, formant, sr), np.zeros(int(sr * gap), np.float32)]
    sig = np.concatenate(parts)
    return 0.3 * sig / np.abs(sig).max()


def _pcm48(kind) -> bytes:
    mono = (kind(sr=48000) * 32767).astype(np.int16)
    return np.repeat(mono, 2).tobytes()


def _wav(sig: np.ndarray) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((sig * 32767).astype(np.int16).tobytes())
    return buf.getvalue()


def _render(raw: str, style: str = "") -> str:
    level, has_w = detect_laugh(raw)
    token = CURRENT_LAUGH_PLAN.set(LaughPlan(level, has_w, style) if level else None)
    try:
        return prepare_raw_text_ja(TextCleaner().clean(raw))
    finally:
        CURRENT_LAUGH_PLAN.reset(token)


class LaughTextTests(unittest.TestCase):
    def test_light_and_big_laughs(self):
        light, big = "[soft breathy chuckle]", "[laughing]あははっ"
        for raw in ("それな笑", "それなw", "それな（笑）"):
            self.assertEqual(_render(raw), f"それな{light}")
        for raw in ("まじかよｗｗｗ", "まじかよ(爆笑)"):
            self.assertEqual(_render(raw), f"まじかよ{big}")
        self.assertEqual(_render("www"), big)
        self.assertEqual(_render("それな笑", "giggle"), "それな[soft giggle]")

    def test_ordinary_words_are_not_laughs(self):
        for raw in ("笑顔いいね", "苦笑", "これは爆笑", "草", "W杯みた？", "WWEみた", "100W", "https://www.example.com/ w.png"):
            self.assertEqual(detect_laugh(raw), (0, False), raw)
        self.assertEqual(_render("わらび餅食べたいw"), "わらび餅食べたい[soft breathy chuckle]")

    def test_user_brackets_cannot_inject_tags_and_repeats_are_capped(self):
        # 英単語の読みは任意の辞書の有無で変わるため、括弧が残らないことだけを確認する
        rendered = _render("[screaming]<whisper>それな笑")
        self.assertTrue(rendered.endswith("それな[soft breathy chuckle]"), rendered)
        self.assertEqual(rendered.count("["), 1)
        self.assertNotIn("<", rendered)
        self.assertEqual(_render("あwww いwww うwww").count("[laughing]"), 2)

    def test_without_plan_text_is_unchanged_and_long_text_drops_the_tag(self):
        self.assertEqual(prepare_raw_text_ja("それな笑"), "それな笑")
        token = CURRENT_LAUGH_PLAN.set(LaughPlan(1))
        try:
            self.assertEqual(prepare_raw_text_ja("あ" * 295 + "笑"), "あ" * 295)
        finally:
            CURRENT_LAUGH_PLAN.reset(token)

    def test_cache_key_separates_strength_and_samples(self):
        mgr = TTSManager.__new__(TTSManager)
        keys = set()
        for plan in (None, LaughPlan(1, True), LaughPlan(2, True), LaughPlan(2, True, sample_ids=(3,))):
            token = CURRENT_LAUGH_PLAN.set(plan)
            keys.add(mgr.resolve_cache_text("まじかよわら", "voice_clone"))
            CURRENT_LAUGH_PLAN.reset(token)
        self.assertEqual(len(keys), 4)
        self.assertIn("vc2|まじかよわら", keys)

    def test_style_and_reference_choice(self):
        rows = [
            {"id": 1, "style": "giggle", "quality_score": 0.9, "duration_sec": 0.7},
            {"id": 2, "style": "hearty", "quality_score": 0.8, "duration_sec": 2.5},
            {"id": 3, "style": "hearty", "quality_score": 0.7, "duration_sec": 5.0},
        ]
        self.assertEqual(dominant_style(rows), "hearty")
        self.assertEqual(dominant_style([]), "")
        self.assertEqual(pick_reference_ids(rows, 2, "hearty"), (3, 1))  # 合計 6 秒以内
        self.assertEqual(pick_reference_ids(rows, 1, "hearty"), (2, 1))


class LaughDetectorTests(unittest.TestCase):
    def test_laugh_is_detected_and_speech_is_not(self):
        res = analyze_laugh(_laugh(), SR)
        self.assertTrue(res.is_laugh, res)
        self.assertIn(res.style, ("chuckle", "hearty"))
        self.assertEqual(analyze_laugh(_laugh(f0=380.0), SR).style, "giggle")
        self.assertFalse(analyze_laugh(_speech(), SR).is_laugh)
        self.assertFalse(analyze_laugh(np.zeros(SR, np.float32), SR).is_laugh)
        rng = np.random.default_rng(0)
        self.assertFalse(analyze_laugh((rng.standard_normal(SR) * 0.1).astype(np.float32), SR).is_laugh)

    def test_laugh_transcripts(self):
        for t in ("あははは", "アハハハ！", "ふふふ", "www", "はははは、ははは"):
            self.assertTrue(is_laugh_transcript(t), t)
        for t in ("はい", "母は元気", "それな", "", "ふふん、なるほど"):
            self.assertFalse(is_laugh_transcript(t), t)


class LaughCollectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        provision_local_kek(self._td.name)
        self.db = Database(str(Path(self._td.name) / "bot.db"))
        self.addAsyncCleanup(self.db.close)
        await self.db.init_db()
        self.crypto = VoiceCloneCrypto(data_dir=self._td.name)
        self.dek = self.crypto.generate_user_dek()
        await self.db.upsert_voice_clone_consent(UID, "v1", self.crypto.wrap_dek(self.dek, UID))
        self.config = SimpleNamespace(
            data_dir=self._td.name, db_path=str(Path(self._td.name) / "bot.db"),
            voice_clone_selector_url="", worker_shared_secret="",
            voice_clone_engine_url="http://engine:50041", voice_clone_engine_secret="s" * 32,
        )
        self.collector = VoiceCloneCollector(db=self.db, config=self.config)
        patcher = patch.object(collector_mod, "LAUGH_TRANSCRIPT_WAIT_SEC", 0.01)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _capture(self, kind, transcript: str = "") -> None:
        now = time.time()
        self.collector.set_eligible_users(1, {UID})
        pcm = _pcm48(kind)
        self.collector.on_verified_pcm(1, UID, 5, pcm, now, 0)
        if transcript:
            self.collector.record_hayamimi_transcript(1, UID, transcript, ts=now + 0.4)
        self.collector.flush_expired(now=now + 5.0)
        await asyncio.gather(*(t for t in asyncio.all_tasks() if t is not asyncio.current_task()))

    async def _laughs(self):
        return [r for r in await self.db.list_voice_clone_samples(UID) if r["source_type"] == "laugh"]

    async def test_laugh_is_saved_encrypted_and_never_used_as_voice_sample(self):
        await self._capture(_laugh)
        rows = await self._laughs()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["style"])
        blob = (Path(self._td.name) / "voice_clone" / f"u{UID}" / rows[0]["rel_path"]).read_bytes()
        self.assertNotIn(b"RIFF", blob[:64])
        prof = await self.db.get_voice_clone_profile(UID)
        self.assertEqual(prof["status"], "collecting")
        self.assertFalse(prof["reference_rel_path"])

    async def test_speech_transcript_vetoes_and_opt_out_stops_collection(self):
        await self._capture(_laugh, transcript="はい、はい、はい")
        self.assertEqual(await self._laughs(), [])
        await self._capture(_laugh, transcript="あははは")
        self.assertEqual(len(await self._laughs()), 1)

        removed = await set_laugh_enabled(self.db, self._td.name, UID, False)
        self.assertEqual(removed, 1)
        self.assertEqual(list((Path(self._td.name) / "voice_clone" / f"u{UID}").glob("laugh_*")), [])
        self.collector.purge_user_memory(UID)
        await self._capture(_laugh)
        self.assertEqual(await self._laughs(), [])
        self.assertIsNone(await build_laugh_plan(self.db, UID, 1, False, is_owner=True))

    async def test_sample_count_is_capped(self):
        for _ in range(MAX_LAUGH_SAMPLES_PER_USER + 2):
            await self._capture(_laugh)
        self.assertEqual(len(await self._laughs()), MAX_LAUGH_SAMPLES_PER_USER)

    async def test_plan_uses_owner_samples_only_for_owner(self):
        await self._capture(_laugh)
        sid = (await self._laughs())[0]["id"]
        self.assertEqual((await build_laugh_plan(self.db, UID, 2, True, is_owner=True)).sample_ids, (sid,))
        self.assertEqual((await build_laugh_plan(self.db, UID, 2, True, is_owner=False)).sample_ids, ())

    async def test_laugh_reference_goes_only_to_irodori(self):
        await self._capture(_laugh)
        ref = _wav(_speech())
        rel = save_encrypted_audio_blob(self.crypto, self._td.name, UID, self.dek, "reference_audio", "ref.wav.enc", ref)
        await self.db.update_voice_clone_profile_state(UID, status="active", reference_rel_path=rel)
        plan = await build_laugh_plan(self.db, UID, 1, False, is_owner=True)

        for model, extended in (("irodori", True), ("", False)):
            sent = []

            def _resp(**kw):
                r = MagicMock(status=200, headers={}, **kw)
                return MagicMock(__aenter__=AsyncMock(return_value=r), __aexit__=AsyncMock(return_value=False))

            session = MagicMock(closed=False)
            session.get = MagicMock(side_effect=lambda *a, **k: _resp(json=AsyncMock(return_value={"engine_model": model})))
            session.post = MagicMock(side_effect=lambda *a, **k: (
                sent.append(k["json"]), _resp(read=AsyncMock(return_value=_wav(_speech()))))[1])
            client = VoiceCloneClient(self.config, session=session)
            client._schedule_prewarm = MagicMock()  # 声の事前読み込みの依頼を記録に混ぜない
            token = CURRENT_LAUGH_PLAN.set(plan)
            try:
                await client.synthesize_for_user(self.db, self._td.name, UID, "それな笑")
            finally:
                CURRENT_LAUGH_PLAN.reset(token)
            got = base64.b64decode(sent[0]["reference_wav_b64"])
            self.assertIn("[", sent[0]["raw_text"])
            self.assertNotIn("[", sent[0]["text"])
            self.assertEqual(len(got) > len(ref) + SR, extended)
            if not extended:
                self.assertEqual(got, ref)

    async def test_web_toggle_and_laugh_cannot_become_reference(self):
        await self._capture(_laugh)
        sid = (await self._laughs())[0]["id"]
        web = WebServer.__new__(WebServer)
        web.db, web.config, web.cache_manager = self.db, self.config, None
        web._require_auth = lambda request: {"user_id": str(UID)}
        res = await web.api_voice_clone_approve(SimpleNamespace(json=AsyncMock(return_value={"sample_id": sid})))
        self.assertEqual(res.status, 400)
        bad = await web.api_voice_clone_laugh(SimpleNamespace(json=AsyncMock(return_value={"enabled": "no"})))
        self.assertEqual(bad.status, 400)
        ok = await web.api_voice_clone_laugh(SimpleNamespace(json=AsyncMock(return_value={"enabled": False})))
        self.assertEqual(json.loads(ok.body), {"success": True, "laugh_enabled": False, "deleted_samples": 1})


if __name__ == "__main__":
    unittest.main()
