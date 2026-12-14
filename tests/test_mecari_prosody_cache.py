import asyncio
import io
import math
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import AsyncMock, patch

from src.cache_manager import CacheManager
from src.config import AppConfig, VoiceConfig, normalize_prosody_kana_mode
from src.tts.manager import TTSManager
from src.utils.mecari_bridge import (
    HybridAnalysisResult,
    _analyze_hybrid_uncached,
    analyze_hybrid,
    expand_long_vowels_katakana,
    split_katakana_moras,
    build_voicevox_kana_from_chunks,
    build_coeiroink_prosody_from_chunks,
)
from types import SimpleNamespace

import src.utils.text_cleaner as text_cleaner_mod
from src.utils.text_cleaner import TextCleaner, TextChunk, _count_kana_moras, register_fine_split_config


def _make_dummy_wav(amplitude: int = 3000, duration_sec: float = 0.25, rate: int = 24000) -> bytes:
    """テスト用の有効な非無音 WAV (24kHz, 16bit, mono) を生成する。"""
    nframes = int(rate * duration_sec)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        samples = bytearray()
        for i in range(nframes):
            val = int(amplitude * math.sin(2.0 * math.pi * 440.0 * i / rate))
            samples.extend(int(val).to_bytes(2, byteorder="little", signed=True))
        w.writeframes(bytes(samples))
    return buf.getvalue()


def _make_vv_query(moras_with_pitch, accent: int = 1, interrogative: bool = False, pause_mora=None):
    return {
        "accent_phrases": [
            {
                "moras": [{"text": t, "pitch": p} for t, p in moras_with_pitch],
                "accent": accent,
                "pause_mora": pause_mora,
                "is_interrogative": interrogative,
            }
        ],
        "speedScale": 1.0,
        "pitchScale": 0.0,
        "intonationScale": 1.0,
        "volumeScale": 1.0,
        "prePhonemeLength": 0.1,
        "postPhonemeLength": 0.1,
    }


class TestProsodyCacheSignature(unittest.TestCase):
    def test_signature_none_when_no_prosody_and_no_trim(self):
        self.assertIsNone(TTSManager._build_prosody_cache_signature())
        self.assertIsNone(TTSManager._build_prosody_cache_signature(precomputed_query={}))
        self.assertIsNone(TTSManager._build_prosody_cache_signature(precomputed_prosody_detail=[]))

    def test_signature_distinguishes_trim_only(self):
        s_trim_end = TTSManager._build_prosody_cache_signature(post_phoneme_length=0.02)
        s_trim_both = TTSManager._build_prosody_cache_signature(pre_phoneme_length=0.02, post_phoneme_length=0.02)
        self.assertIsNotNone(s_trim_end)
        self.assertIsNotNone(s_trim_both)
        self.assertNotEqual(s_trim_end, s_trim_both)

    def test_signature_voicevox_intonation_and_quantization(self):
        # 文頭の高めピッチ vs 文中の低めピッチは確実に別署名
        q_head = _make_vv_query([("ソ", 5.8), ("ー", 6.2), ("ダ", 6.1), ("ケ", 5.9), ("ド", 5.7)], accent=1)
        q_head_near = _make_vv_query([("ソ", 5.81), ("ー", 6.22), ("ダ", 6.09), ("ケ", 5.91), ("ド", 5.71)], accent=1)
        q_mid = _make_vv_query([("ソ", 4.3), ("ー", 4.5), ("ダ", 4.4), ("ケ", 4.2), ("ド", 4.1)], accent=1)
        q_diff_acc = _make_vv_query([("ソ", 5.8), ("ー", 6.2), ("ダ", 6.1), ("ケ", 5.9), ("ド", 5.7)], accent=3)

        sig_head = TTSManager._build_prosody_cache_signature(precomputed_query=q_head, post_phoneme_length=0.02)
        sig_head_near = TTSManager._build_prosody_cache_signature(precomputed_query=q_head_near, post_phoneme_length=0.02)
        sig_mid = TTSManager._build_prosody_cache_signature(precomputed_query=q_mid, post_phoneme_length=0.02)
        sig_diff_acc = TTSManager._build_prosody_cache_signature(precomputed_query=q_diff_acc, post_phoneme_length=0.02)

        self.assertEqual(sig_head, sig_head_near)
        self.assertNotEqual(sig_head, sig_mid)
        self.assertNotEqual(sig_head, sig_diff_acc)

    def test_signature_coeiroink_prosody_detail(self):
        d1 = [[{"hira": "そ", "accent": 0}, {"hira": "う", "accent": 1}]]
        d2 = [[{"hira": "そ", "accent": 1}, {"hira": "う", "accent": 0}]]
        s1 = TTSManager._build_prosody_cache_signature(precomputed_prosody_detail=d1, pre_phoneme_length=0.02)
        s2 = TTSManager._build_prosody_cache_signature(precomputed_prosody_detail=d2, pre_phoneme_length=0.02)
        self.assertIsNotNone(s1)
        self.assertNotEqual(s1, s2)


class TestChunkAudioProsodyCacheIsolation(unittest.IsolatedAsyncioTestCase):
    async def test_get_chunk_audio_separates_cache_by_prosody_and_hits_on_match(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cm = CacheManager(
                cache_dir=str(root / "cloud"),
                voicevox_cache_dir=str(root / "local"),
            )
            cfg = AppConfig()
            cfg.voices["vv_3"] = VoiceConfig(
                id="vv_3", name="ずんだもん (ノーマル)", gender="female", description="test",
                provider="voicevox", voice_name="3",
            )
            mgr = TTSManager(cfg, cm)

            wav_solo = _make_dummy_wav(amplitude=2500)
            wav_head = _make_dummy_wav(amplitude=3500)
            wav_mid = _make_dummy_wav(amplitude=4500)

            synth_calls = []

            async def _fake_synth(*args, **kwargs):
                pre_q = kwargs.get("precomputed_query")
                pre_len = kwargs.get("pre_phoneme_length")
                synth_calls.append((pre_q, pre_len))
                if pre_q is None:
                    return wav_solo, "voicevox", "3"
                first_p = pre_q["accent_phrases"][0]["moras"][0]["pitch"]
                return (wav_head if first_p > 5.0 else wav_mid), "voicevox", "3"

            mgr._synthesize_single_chunk = _fake_synth

            q_head = _make_vv_query([("ソ", 5.9), ("ー", 6.1), ("ダ", 6.0), ("ケ", 5.8), ("ド", 5.6)], accent=1)
            q_mid = _make_vv_query([("ソ", 4.2), ("ー", 4.4), ("ダ", 4.3), ("ケ", 4.1), ("ド", 4.0)], accent=1)

            # 1. 単独発話 -> ミス＆通常キャッシュ保存
            b1, _, _, c1 = await mgr.get_chunk_audio("そうだけど", "vv_3", "default", 1.0, user_id=1)
            self.assertFalse(c1)
            self.assertEqual(b1, wav_solo)
            await asyncio.sleep(0.05)

            # 2. 文頭プロソディ -> 単独キャッシュに誤ヒットせず合成し、署名キーへ保存
            b2, _, _, c2 = await mgr.get_chunk_audio(
                "そうだけど", "vv_3", "default", 1.0, user_id=1,
                precomputed_query=q_head, post_phoneme_length=0.02,
            )
            self.assertFalse(c2)
            self.assertEqual(b2, wav_head)
            await asyncio.sleep(0.05)

            # 3. 同じ文頭プロソディ再実行 -> キャッシュヒット
            b2_hit, _, _, c2_hit = await mgr.get_chunk_audio(
                "そうだけど", "vv_3", "default", 1.0, user_id=1,
                precomputed_query=q_head, post_phoneme_length=0.02,
            )
            self.assertTrue(c2_hit)
            self.assertEqual(b2_hit, wav_head)

            # 4. 文中プロソディ -> 文頭・単独のどちらにも誤ヒットせず別音声として合成
            b3, _, _, c3 = await mgr.get_chunk_audio(
                "そうだけど", "vv_3", "default", 1.0, user_id=1,
                precomputed_query=q_mid, pre_phoneme_length=0.02, post_phoneme_length=0.02,
            )
            self.assertFalse(c3)
            self.assertEqual(b3, wav_mid)
            await asyncio.sleep(0.05)

            # 5. 再び単独発話 -> 単独キャッシュが汚染されずヒット
            b1_hit, _, _, c1_hit = await mgr.get_chunk_audio("そうだけど", "vv_3", "default", 1.0, user_id=1)
            self.assertTrue(c1_hit)
            self.assertEqual(b1_hit, wav_solo)
            self.assertEqual(len(synth_calls), 3)

    async def test_prepare_distributed_prosody_clamps_boundary_pause(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cm = CacheManager(cache_dir=str(root / "cloud"), voicevox_cache_dir=str(root / "local"))
            cfg = AppConfig()
            cfg.voices["vv_3"] = VoiceConfig(
                id="vv_3", name="ずんだもん (ノーマル)", gender="female", description="test",
                provider="voicevox", voice_name="3",
            )
            mgr = TTSManager(cfg, cm)

            fake_full_query = {
                "accent_phrases": [
                    {"moras": [{"text": m, "pitch": 5.8} for m in ["ソ", "ー", "ダ", "ケ", "ド"]], "accent": 1, "pause_mora": None, "is_interrogative": False},
                    {"moras": [{"text": m, "pitch": 5.1} for m in ["イ", "チ", "オ", "ー"]], "accent": 0, "pause_mora": None, "is_interrogative": False},
                ],
                "speedScale": 1.0,
            }
            mgr.voicevox_client.fetch_audio_query = AsyncMock(return_value=fake_full_query)

            ch1 = TextChunk(text="そうだけど", pause_after_ms=85, local_text="そうだけど")
            ch2 = TextChunk(text="一応", pause_after_ms=0, local_text="一応")
            applied = await mgr.prepare_distributed_prosody([ch1, ch2], "vv_3", local_tts_kanji_reading=True)

            self.assertEqual(applied, 2)
            self.assertTrue(ch1.boundary_trim_end)
            self.assertTrue(ch2.boundary_trim_start)
            self.assertLessEqual(ch1.pause_after_ms, 15)


class TestMecariFinePhraseSplitting(unittest.TestCase):
    def setUp(self):
        # 細粒度分割は mecari_fine_split フラグで段階導入する。このクラスは on 前提で検証する
        prev = text_cleaner_mod._FINE_SPLIT_CONFIG
        register_fine_split_config(SimpleNamespace(mecari_fine_split="on"))
        self.addCleanup(register_fine_split_config, prev)

    def test_count_kana_moras(self):
        self.assertEqual(_count_kana_moras("きょう"), 2)
        self.assertEqual(_count_kana_moras("いっぱい"), 4)
        self.assertEqual(_count_kana_moras("ちゃっぴー"), 4)
        self.assertEqual(_count_kana_moras("そうだけど"), 5)
        self.assertEqual(_count_kana_moras("ゔぁいおりん"), 5)
        self.assertEqual(TTSManager._count_kana_moras("ちゃっぴー"), 4)  # Manager 側も同一実装

    def test_fine_split_flag_off_and_shadow_keep_legacy_chunking(self):
        text = "そうだけど一応キャラ残しててその箱に詰めてるよ"
        mock_res = HybridAnalysisResult(
            original_text=text,
            local_text=text,
            orig_phrase_boundaries=[5, 7, 10, 14, 16, 18],
            phrase_boundaries=[5, 7, 10, 14, 16, 18],
            phrases=[
                {"text": "そうだけど", "pron_hira": "そうだけど"},
                {"text": "一応", "pron_hira": "いちおう"},
                {"text": "キャラ", "pron_hira": "きゃら"},
                {"text": "残してて", "pron_hira": "のこしてて"},
                {"text": "その", "pron_hira": "その"},
                {"text": "箱に", "pron_hira": "はこに"},
                {"text": "詰めてるよ", "pron_hira": "つめてるよ"},
            ],
        )
        results = {}
        for mode in ("off", "shadow", "on"):
            register_fine_split_config(SimpleNamespace(mecari_fine_split=mode))
            with patch("src.utils.text_cleaner.analyze_hybrid", return_value=mock_res):
                results[mode] = [c.text for c in TextCleaner.split_into_chunks(text, engine="voicevox")]
        self.assertEqual(results["off"], results["shadow"])
        self.assertGreater(len(results["on"]), len(results["off"]))

    def test_mecari_phrase_boundaries_trim_silence(self):
        text = "そうだけど一応キャラ残しててその箱に詰めてるよ"
        mock_res = HybridAnalysisResult(
            original_text=text,
            local_text=text,
            orig_phrase_boundaries=[5, 7, 10, 14, 16, 18],
            phrase_boundaries=[5, 7, 10, 14, 16, 18],
            phrases=[
                {"text": t, "pron_hira": h} for t, h in (
                    ("そうだけど", "そうだけど"), ("一応", "いちおう"), ("キャラ", "きゃら"),
                    ("残してて", "のこしてて"), ("その", "その"), ("箱に", "はこに"), ("詰めてるよ", "つめてるよ"),
                )
            ],
        )
        with patch("src.utils.text_cleaner.analyze_hybrid", return_value=mock_res):
            chunks = TextCleaner.split_into_chunks(text, engine="voicevox")
        self.assertGreaterEqual(len(chunks), 2)
        # 句読点の無いアクセント句境界では、全体プロソディ注入の成否に関わらず前後の無音を短縮する
        self.assertFalse(chunks[0].boundary_trim_start)
        self.assertTrue(chunks[0].boundary_trim_end)
        self.assertTrue(chunks[-1].boundary_trim_start)
        self.assertFalse(chunks[-1].boundary_trim_end)

    def test_fine_split_protects_short_ten_mora_utterance(self):
        # 合計 9 モーラ (10 モーラ以下) -> 分割しない
        short_res = HybridAnalysisResult(
            original_text="お疲れ様です",
            local_text="お疲れ様です",
            orig_phrase_boundaries=[4],
            phrase_boundaries=[4],
            phrases=[
                {"text": "お疲れ様", "pron_hira": "おつかれさま", "accent_type": 0},  # 6m
                {"text": "です", "pron_hira": "です", "accent_type": 1},              # 2m
            ],
        )
        with patch("src.utils.text_cleaner.analyze_hybrid", return_value=short_res):
            out = TextCleaner._split_by_mecari_phrases_fine("お疲れ様です", is_head_segment=True)
        self.assertIsNone(out)

    def test_fine_split_mora_grouping_and_engine_gate(self):
        text = "そうだけど一応キャラ残しててその箱に詰めてるよ"
        mock_res = HybridAnalysisResult(
            original_text=text,
            local_text=text,
            orig_phrase_boundaries=[5, 7, 10, 14, 16, 18],
            phrase_boundaries=[5, 7, 10, 14, 16, 18],
            phrases=[
                {"text": "そうだけど", "pron_hira": "そうだけど", "accent_type": 1},     # 5m
                {"text": "一応", "pron_hira": "いちおう", "accent_type": 0},            # 4m
                {"text": "キャラ", "pron_hira": "きゃら", "accent_type": 1},            # 2m
                {"text": "残してて", "pron_hira": "のこしてて", "accent_type": 2},      # 5m
                {"text": "その", "pron_hira": "その", "accent_type": 0},                # 2m
                {"text": "箱に", "pron_hira": "はこに", "accent_type": 0},              # 3m
                {"text": "詰めてるよ", "pron_hira": "つめてるよ", "accent_type": 2},    # 5m
            ],
        )
        with patch("src.utils.text_cleaner.analyze_hybrid", return_value=mock_res):
            chunks_vv = TextCleaner.split_into_chunks(text, engine="voicevox")
            chunks_az = TextCleaner.split_into_chunks(text, engine="azure")

        self.assertGreaterEqual(len(chunks_vv), 3)
        self.assertGreater(len(chunks_vv), len(chunks_az))
        self.assertEqual("".join(c.text for c in chunks_vv), text)
        self.assertEqual(chunks_vv[0].pause_after_ms, 10)

        # 14文字以下の文でも10モーラ超ならローカルでは細粒度分割され、クラウドはファストパス維持
        short_14 = "今日これから買い物いくよ"  # 12文字・14モーラ
        short_res = HybridAnalysisResult(
            original_text=short_14,
            local_text=short_14,
            orig_phrase_boundaries=[6],
            phrase_boundaries=[6],
            phrases=[
                {"text": "今日これから", "pron_hira": "きょうこれから", "accent_type": 1},  # 7m
                {"text": "買い物いくよ", "pron_hira": "かいものいくよ", "accent_type": 0},  # 7m
            ],
        )
        with patch("src.utils.text_cleaner.analyze_hybrid", return_value=short_res):
            s_vv = TextCleaner.split_into_chunks(short_14, engine="voicevox")
            s_az = TextCleaner.split_into_chunks(short_14, engine="azure")
        self.assertEqual(len(s_vv), 2)
        self.assertEqual(s_vv[0].pause_after_ms, 10)
        self.assertEqual(len(s_az), 1)

    def test_fine_split_caps_chunk_count_on_very_long_sentence(self):
        # 15 句 x 各 6 モーラ = 90 モーラ -> max_chunks=6 のガードが効き 6 チャンク以下に収まること
        phrases_text = [f"フレーズ{i:02d}" for i in range(15)]
        full = "".join(phrases_text)
        bounds = []
        pos = 0
        for p in phrases_text[:-1]:
            pos += len(p)
            bounds.append(pos)
        long_res = HybridAnalysisResult(
            original_text=full,
            local_text=full,
            orig_phrase_boundaries=bounds,
            phrase_boundaries=bounds,
            phrases=[{"text": p, "pron_hira": "ふれーずきゅう", "accent_type": 2} for p in phrases_text],
        )
        with patch("src.utils.text_cleaner.analyze_hybrid", return_value=long_res):
            out = TextCleaner._split_by_mecari_phrases_fine(full, is_head_segment=True, max_chunks=6)
        self.assertIsNotNone(out)
        self.assertLessEqual(len(out), 6)
        self.assertGreaterEqual(len(out), 4)


class _FakeBridge:
    def __init__(self, raw):
        self.raw = raw

    def analyze_raw(self, text, constraints_tsv=""):
        if isinstance(self.raw, Exception):
            raise self.raw
        return self.raw


class TestMecariHybridAccentAndSafety(unittest.TestCase):
    def test_phrase_accent_is_counted_from_phrase_head(self):
        # mecari の accent type は「サブノード内で何拍目の後に下がるか」。句頭からの拍位置へ換算されること
        text = "会議があります"
        raw = {"ok": True, "constrained": False, "tokens": [
            {"orig_begin": 0, "orig_end": 6, "parts": [{"pron": "かいぎ", "phrase_start": True, "accent_type": 1}]},
            {"orig_begin": 6, "orig_end": 9, "parts": [{"pron": "が", "phrase_start": False, "accent_type": 0}]},
            {"orig_begin": 9, "orig_end": 15, "parts": [{"pron": "あり", "phrase_start": True, "accent_type": 0}]},
            {"orig_begin": 15, "orig_end": 21, "parts": [{"pron": "ます", "phrase_start": False, "accent_type": 1}]},
        ]}
        res = _analyze_hybrid_uncached(_FakeBridge(raw), text, None, True)
        self.assertEqual(
            [(p["pron_hira"], p["moras"], p["accent_type"]) for p in res.phrases],
            [("かいぎが", 4, 1), ("あります", 4, 3)],
        )
        self.assertEqual(res.orig_phrase_boundaries, [3])

    def test_analyze_errors_fall_back_to_none(self):
        with patch("src.utils.mecari_bridge.get_mecari_bridge", return_value=_FakeBridge(RuntimeError("boom"))):
            self.assertIsNone(analyze_hybrid("例外テスト用の一意な文字列です", None, True))


class TestMecariProsodyKanaConversion(unittest.TestCase):
    def test_normalize_prosody_kana_mode(self):
        self.assertEqual(normalize_prosody_kana_mode("off"), "off")
        self.assertEqual(normalize_prosody_kana_mode("FALLBACK"), "fallback")
        self.assertEqual(normalize_prosody_kana_mode(" always "), "always")
        self.assertEqual(normalize_prosody_kana_mode(None), "fallback")
        self.assertEqual(normalize_prosody_kana_mode("unknown"), "fallback")

    def test_expand_long_vowels_and_split_katakana_moras(self):
        self.assertEqual(expand_long_vowels_katakana("そーだ"), "ソオダ")
        self.assertEqual(expand_long_vowels_katakana("こーひー"), "コオヒイ")
        self.assertEqual(expand_long_vowels_katakana("てぃー"), "ティイ")
        self.assertEqual(expand_long_vowels_katakana("あー/きょー"), "アアキョオ")
        self.assertEqual(split_katakana_moras("コオヒイ"), ["コ", "オ", "ヒ", "イ"])
        self.assertEqual(split_katakana_moras("チェック"), ["チェ", "ッ", "ク"])
        self.assertIsNone(split_katakana_moras("ABC"))

    def test_build_voicevox_kana_from_chunks(self):
        # 平板 (accent_type=0 -> n)、有核、長音展開、読点、疑問文、句数カウントを検証
        h_map = {
            "今日は、": HybridAnalysisResult(
                original_text="今日は、", local_text="今日は、",
                phrases=[{"text": "今日は、", "pron_hira": "きょうは", "accent_type": 1}],
            ),
            "箱に": HybridAnalysisResult(
                original_text="箱に", local_text="箱に",
                phrases=[{"text": "箱に", "pron_hira": "はこに", "accent_type": 0}],
            ),
            "詰めてる？": HybridAnalysisResult(
                original_text="詰めてる？", local_text="詰めてる？",
                phrases=[{"text": "詰めてる？", "pron_hira": "つめてる", "accent_type": 2}],
            ),
        }
        with patch("src.utils.mecari_bridge.analyze_hybrid", side_effect=lambda t, *a, **kw: h_map.get(t)):
            res = build_voicevox_kana_from_chunks(["今日は、", "箱に", "詰めてる？"])
        self.assertIsNotNone(res)
        kana, counts = res
        self.assertEqual(counts, [1, 1, 1])
        self.assertEqual(kana, "キョ'ウハ、ハコニ'/ツメ'テル？")

    def test_build_coeiroink_prosody_from_chunks(self):
        h_map = {
            "箱に": HybridAnalysisResult(
                original_text="箱に", local_text="箱に",
                phrases=[{"text": "箱に", "pron_hira": "はこに", "accent_type": 0}],  # 平板 [0, 1, 1]
            ),
            "そうだ": HybridAnalysisResult(
                original_text="そうだ", local_text="そうだ",
                phrases=[{"text": "そうだ", "pron_hira": "そーだ", "accent_type": 1}],  # 頭高 [1, 0, 0]
            ),
            "チェック": HybridAnalysisResult(
                original_text="チェック", local_text="チェック",
                phrases=[{"text": "チェック", "pron_hira": "ちぇっく", "accent_type": 2}],  # 中高 k=2 [0, 1, 0]
            ),
        }
        with patch("src.utils.mecari_bridge.analyze_hybrid", side_effect=lambda t, *a, **kw: h_map.get(t)):
            res = build_coeiroink_prosody_from_chunks(["箱に", "そうだ", "チェック"])
        self.assertIsNotNone(res)
        self.assertEqual(len(res), 3)
        self.assertEqual([(m["hira"], m["phoneme"], m["accent"]) for m in res[0][0]], [("は", "h-a", 0), ("こ", "k-o", 1), ("に", "n-i", 1)])
        self.assertEqual([(m["hira"], m["phoneme"], m["accent"]) for m in res[1][0]], [("そ", "s-o", 1), ("お", "o", 0), ("だ", "d-a", 0)])
        self.assertEqual([(m["hira"], m["phoneme"], m["accent"]) for m in res[2][0]], [("ちぇ", "ch-e", 0), ("っ", "cl", 1), ("く", "k-u", 0)])


class TestProsodyKanaModeRescue(unittest.IsolatedAsyncioTestCase):
    async def test_prosody_kana_mode_off_fallback_always(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cm = CacheManager(cache_dir=str(root / "cloud"), voicevox_cache_dir=str(root / "local"))
            cfg = AppConfig()
            cfg.voices["vv_3"] = VoiceConfig(
                id="vv_3", name="ずんだもん (ノーマル)", gender="female", description="test",
                provider="voicevox", voice_name="3",
            )
            mgr = TTSManager(cfg, cm)

            # 通常 /audio_query はわざとモーラ数を不一致にして境界照合失敗させる
            mismatch_query = {
                "accent_phrases": [
                    {"moras": [{"text": "ダ", "pitch": 5.0}] * 6, "accent": 1, "pause_mora": None, "is_interrogative": False}
                ]
            }
            kana_query = {
                "accent_phrases": [
                    {"moras": [{"text": m, "pitch": 5.5} for m in ["ソ", "オ", "ダ", "ケ", "ド"]], "accent": 1, "pause_mora": None, "is_interrogative": False},
                    {"moras": [{"text": m, "pitch": 5.0} for m in ["イ", "チ", "オ", "オ"]], "accent": 0, "pause_mora": None, "is_interrogative": False},
                ],
                "speedScale": 1.0,
            }

            async def _fake_kana_res(texts, *a, **kw):
                return None

            with patch("src.tts.manager.build_voicevox_kana_from_chunks", return_value=("ソ'オダケド/イチオオ'", [1, 1])):
                mgr.voicevox_client.fetch_audio_query = AsyncMock(return_value=mismatch_query)
                mgr.voicevox_client.fetch_audio_query_from_kana = AsyncMock(return_value=kana_query)

                # 1. off -> 通常照合不一致のため 0（従来フォールバック）
                cfg.prosody_kana_mode = "off"
                c1 = [TextChunk(text="そうだけど", pause_after_ms=85, local_text="そうだけど"), TextChunk(text="一応", pause_after_ms=0, local_text="一応")]
                applied_off = await mgr.prepare_distributed_prosody(c1, "vv_3")
                self.assertEqual(applied_off, 0)
                self.assertIsNone(c1[0].precomputed_query)

                # 2. fallback -> 通常照合失敗後に is_kana=true で救済成功 (ok_kana_fallback)
                cfg.prosody_kana_mode = "fallback"
                c2 = [TextChunk(text="そうだけど", pause_after_ms=85, local_text="そうだけど"), TextChunk(text="一応", pause_after_ms=0, local_text="一応")]
                applied_fb = await mgr.prepare_distributed_prosody(c2, "vv_3")
                self.assertEqual(applied_fb, 2)
                self.assertIsNotNone(c2[0].precomputed_query)
                self.assertTrue(c2[0].boundary_trim_end)
                self.assertLessEqual(c2[0].pause_after_ms, 15)

                # 3. always -> 通常 /audio_query を呼ばずに最初から is_kana=true を使用 (ok_kana)
                mgr.voicevox_client.fetch_audio_query.reset_mock()
                mgr.voicevox_client.fetch_audio_query_from_kana.reset_mock()
                cfg.prosody_kana_mode = "always"
                c3 = [TextChunk(text="そうだけど", pause_after_ms=85, local_text="そうだけど"), TextChunk(text="一応", pause_after_ms=0, local_text="一応")]
                applied_always = await mgr.prepare_distributed_prosody(c3, "vv_3")
                self.assertEqual(applied_always, 2)
                mgr.voicevox_client.fetch_audio_query.assert_not_called()
                mgr.voicevox_client.fetch_audio_query_from_kana.assert_awaited_once()

                # 4. 400等エラー時（None返却）かつ通常も失敗 -> 0（安全に通常チャンク合成へ）
                mgr.voicevox_client.fetch_audio_query_from_kana = AsyncMock(return_value=None)
                c4 = [TextChunk(text="そうだけど", pause_after_ms=85, local_text="そうだけど"), TextChunk(text="一応", pause_after_ms=0, local_text="一応")]
                applied_err = await mgr.prepare_distributed_prosody(c4, "vv_3")
                self.assertEqual(applied_err, 0)
                self.assertIsNone(c4[0].precomputed_query)

                # 累計成功率が正しく記録されていること (ok_kana_fallback + ok_kana = 2 / 4)
                stats = mgr._prosody_slice_stats["voicevox"]
                self.assertEqual(stats.get("ok_kana_fallback"), 1)
                self.assertEqual(stats.get("ok_kana"), 1)


if __name__ == "__main__":
    unittest.main()
