"""ボイスクローンでも NG ワードがピー音になることのテスト (本人利用・共有利用・キャッシュ)。"""

import io
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np

from src.cache_manager import CacheManager
from src.tts.manager import TTSManager
from src.utils.text_cleaner import TextCleaner

UID = 4244
SPK = f"clone:{UID}"
SR = 24000


def _voice(sec: float = 0.5) -> bytes:
    pcm = (8000 * np.sin(2 * np.pi * 200 * np.arange(int(SR * sec)) / SR)).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def _beep_seconds(wav: bytes) -> float:
    with wave.open(io.BytesIO(wav)) as w:
        x = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(float)
    n = SR // 50
    frames = x[: len(x) // n * n].reshape(-1, n) * np.hanning(n)
    spec = np.abs(np.fft.rfft(frames, axis=1)) ** 2
    return float((spec[:, 19:22].sum(1) > 0.8 * (spec.sum(1) + 1e-9)).sum()) / 50


class SplitAtBeepsTest(unittest.TestCase):
    def _split(self, raw, ng):
        return [c.text if not c.is_beep else "BEEP" for c in
                TextCleaner.split_at_beeps(TextCleaner().clean(raw, ng_words=ng))]

    def test_split(self):
        self.assertEqual(self._split("今日はだめ語だったね。また明日！", ["だめ語"]), ["今日は", "BEEP", "だったね。また明日！"])
        self.assertEqual(self._split("だめ語", ["だめ語"]), ["BEEP"])
        self.assertEqual(self._split("だめ語！！", ["だめ語"]), ["BEEP"])
        self.assertEqual(self._split("だめ語！それはない！", ["だめ語"]), ["BEEP", "それはない！"])
        self.assertEqual(self._split("だめ語だめ語です", ["だめ語"]), ["BEEP", "です"])
        self.assertEqual(self._split("ふつうの文。です", ["だめ語"]), ["ふつうの文。です"])


class CloneNgWordTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.m = TTSManager.__new__(TTSManager)
        self.m.config = SimpleNamespace(default_speaker="nanami", db_path=f"{td.name}/bot.db")
        self.m.cache_manager = CacheManager(cache_dir=str(Path(td.name) / "cache"))
        self.m.db = MagicMock(
            is_voice_clone_active_for_epoch=AsyncMock(return_value=(True, 1)),
            record_voice_clone_share_usage=AsyncMock(return_value=(True, 1)),
        )
        self.m._record_usage_safe = AsyncMock()
        self.m._get_worker_label_for_provider = lambda provider: "test"
        self.m._get_voice_config = lambda spk, **kw: SimpleNamespace(
            provider="voice_clone" if spk == SPK else "azure", name="v", fallback_voice="x"
        )
        self.spoken = []

        async def _synth(text, speaker_id, *a, **kw):
            self.spoken.append((speaker_id, text))
            return _voice(), "voice_clone" if speaker_id == SPK else "azure", speaker_id

        self.m._synthesize_single_chunk = _synth

    async def _say(self, raw, owner=True, prefix=None):
        self.spoken.clear()
        grant = SimpleNamespace(owner_id=UID, epoch=1, share_epoch=1, is_owner=owner, is_custom=False, guild_id=1,
                                cloud_inference_allowed=False)
        with patch("src.tts.manager.authorize_clone_use", AsyncMock(return_value=grant)):
            path = await self.m.get_audio_path(
                user_id=UID if owner else 9, speaker_id=SPK, pitch="0%", speed=1.0,
                text=TextCleaner().clean(raw, ng_words=["だめ語"]), author_prefix=prefix, guild_id=1,
                clone_epoch=1, clone_share_epoch=1,
            )
        return Path(path).read_bytes()

    async def test_owner_ng_word_becomes_beep(self):
        wav = await self._say("今日はだめ語だったね")
        self.assertEqual(self.spoken, [(SPK, "今日は"), (SPK, "だったね")])
        self.assertAlmostEqual(_beep_seconds(wav), 0.46, delta=0.08)

    async def test_only_ng_word_and_plain_text(self):
        self.assertGreater(_beep_seconds(await self._say("だめ語")), 0.3)
        self.assertEqual(self.spoken, [])
        self.assertEqual(_beep_seconds(await self._say("今日は晴れ。明日は雨")), 0.0)
        self.assertEqual(self.spoken, [(SPK, "今日は晴れ。明日は雨")])

    async def test_shared_use_beeps_in_name_and_body(self):
        name, _ = TextCleaner.apply_ng_words("だめ語太郎", ["だめ語"])
        wav = await self._say("今日はだめ語だったね", owner=False, prefix=f"{name.strip()}さんから、")
        self.assertEqual(self.spoken, [("nanami", "太郎さんから、"), (SPK, "今日は"), (SPK, "だったね")])
        self.assertAlmostEqual(_beep_seconds(wav), 0.92, delta=0.12)

    def test_old_cache_of_spoken_marker_is_not_reused(self):
        text = TextCleaner().clean("今日はだめ語だったね", ng_words=["だめ語"])
        self.assertTrue(self.m.resolve_cache_text(text, "voice_clone").endswith("|beep"))
        self.assertNotIn("|beep", self.m.resolve_cache_text("今日は晴れ", "voice_clone"))


if __name__ == "__main__":
    unittest.main()
