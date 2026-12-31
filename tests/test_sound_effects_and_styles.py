"""効果音ワードと、「（小声）」などの話し方指定のテスト。"""

import asyncio
import hashlib
import io
import json
import shutil
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer

from src.cache_manager import CacheManager
from src.cogs.vc_handler import GuildVCState, QueueItem, VCHandlerCog
from src.database import Database
from src.tts.emotion import CURRENT_MOOD
from src.tts.manager import TTSManager
from src.tts.style_marks import WHISPER_VOLUME, apply_styles, carry_styles, is_whisper_only, strip_style_marks
from src.tts.voice_clone_client import normalize_for_chatterbox_ja, prepare_raw_text_ja
from src.utils import sound_effects as sfx
from src.utils import sound_library as lib
from src.utils.text_cleaner import TextChunk, TextCleaner
from src.web.server import WebServer
from tests.test_stream_play_item_flags import FakeVC, _make_cog

GID, OTHER_GID = 8001, 8002
ADMIN, ROLE, MEMBER = 1, 2, 3


def _tone(sec, freq=440, rate=sfx.SAMPLE_RATE, amp=0.3):
    return (amp * np.sin(2 * np.pi * freq * np.arange(int(rate * sec)) / rate)).astype(np.float32)


def _effect(eid, words, mode=sfx.MATCH_ANYWHERE, enabled=1, volume=100, ms=500):
    return {"id": eid, "words": words, "match_mode": mode, "enabled": enabled, "volume": volume, "duration_ms": ms}


class StyleMarkTest(unittest.TestCase):
    def test_marks_become_tags(self):
        for raw, expected in {
            "（小声）ここだけの話。先生には内緒ね": "<whisper>ここだけの話。先生には内緒ね</whisper>",
            "聞いて（叫び）合格したよ": "聞いて、<forceful>[shouting loudly]合格したよ！</forceful>",
            "(大声)おはよう。": "<forceful>[shouting loudly]おはよう！</forceful>",
            "寝坊した（泣）": "[crying, sobbing voice]寝坊した",
            "寝る。（眠い）": "[sleepy, yawning]寝る。",
            "昨日ね。最悪（泣）。明日は（早口）急ぐ": "昨日ね。[crying, sobbing voice]最悪。明日は、<fast>急ぐ</fast>",
            "すごい（棒）助かる": "[robotic, monotone, flat]すごい。助かる",
            "（小声）あのね（普通）元気？": "<whisper>あのね、</whisper>元気？",
        }.items():
            cleaned = TextCleaner().clean(raw)
            self.assertEqual(apply_styles(cleaned, 300), expected, raw)
        for same in ("（ムンクの叫び）を見た", "ゆっくり休んで", "今日は小声で話す", "（小声）", ""):
            self.assertEqual(apply_styles(same, 300), same)
            self.assertEqual(strip_style_marks(same), same)

    def test_length_limit_and_other_engines_use_plain_text(self):
        self.assertEqual(apply_styles("（小声）" + "あ" * 295, 300), "あ" * 295)
        self.assertEqual(normalize_for_chatterbox_ja("（小声）ないしょ"), "ないしょ")
        self.assertEqual(strip_style_marks("寝坊した（泣）。またね"), "寝坊した。またね")

    def test_mark_wins_over_automatic_mood(self):
        token = CURRENT_MOOD.set("hype")
        try:
            self.assertEqual(prepare_raw_text_ja("（小声）やった"), "<whisper>やった</whisper>")
            self.assertIn("excited", prepare_raw_text_ja("やった"))
        finally:
            CURRENT_MOOD.reset(token)

    def test_whisper_only(self):
        self.assertTrue(is_whisper_only("（小声）ないしょ。ね"))
        for text in ("ないしょ", "あのね（小声）ないしょ", "（小声）", "（小声）ないしょ（普通）元気"):
            self.assertFalse(is_whisper_only(text), text)

    def test_style_continues_after_a_sound(self):
        def carry(*texts):
            chunks = [TextChunk(text=t or "", is_beep=t is None) for t in texts]
            return [None if c.is_beep else c.text for c in carry_styles(chunks)]
        self.assertEqual(carry("（小声）あの", None, "がね"), ["（小声）あの", None, "（小声）がね"])
        self.assertEqual(carry("これ（泣）", None, "だよ"), ["これ（泣）", None, "だよ"])
        self.assertEqual(carry(None, "（叫び）"), [None])
        self.assertEqual(carry("（叫び）"), ["（叫び）"])


class MatcherTest(unittest.TestCase):
    def _clean(self, text, *effects, **kw):
        return TextCleaner().clean(text, sound_effects=sfx.SoundEffectMatcher(effects), **kw)

    def _split(self, text):
        return [c.text if not c.is_beep else (c.sfx_id or "BEEP") for c in TextCleaner.split_into_chunks(text)]

    def test_replace_and_split(self):
        boom = _effect(7, ["どーん", "ドーン"], volume=50)
        out = self._clean("ここで どーん と来た", boom)
        self.assertEqual(out, "ここで <<__SFX:7:500:50__>> と来た")
        self.assertEqual(self._split(out), ["ここで", 7, "と来た"])
        chunk = next(c for c in TextCleaner.split_into_chunks(out) if c.is_beep)
        self.assertEqual((chunk.beep_duration_sec, chunk.sfx_volume), (0.5, 0.5))
        self.assertEqual(self._split(self._clean("どーん！", boom)), [7])
        self.assertEqual([c.sfx_id for c in TextCleaner.split_at_beeps(self._clean("どーんドーン", boom))], [7, 7])
        self.assertEqual(TextCleaner.display_text(out), "ここで [効果音] と来た")

    def test_word_boundaries_modes_and_limit(self):
        clap = _effect(1, ["拍手", "gg", "🎉"])
        alone = _effect(2, ["おわり"], mode=sfx.MATCH_ALONE)
        for text, count in {
            "拍手して": 1, "大拍手会": 0, "GG！": 1, "eggs": 0, "合格🎉": 1,
            "おわり": 1, "おわり！！": 1, "もうおわり": 0, "ふつうの文": 0,
        }.items():
            self.assertEqual(self._clean(text, clap, alone).count("<<__SFX"), count, text)
        self.assertEqual(self._clean("拍手 拍手 拍手", clap).count("<<__SFX"), sfx.MAX_PER_MESSAGE)
        self.assertIn("拍手", self._clean("拍手 拍手 拍手", clap))

    def test_ng_words_dictionary_and_length_limit(self):
        boom, beep = _effect(1, ["どーん"]), _effect(2, ["beep"])
        self.assertEqual(self._clean("だめ語", boom, beep, ng_words=["だめ語"]), "<<__BEEP:3__>>")
        self.assertEqual(self._clean("どーん", boom, ng_words=["どーん"]), "<<__BEEP:3__>>")
        self.assertEqual(self._clean("どーん", boom, dictionary_entries=[("どーん", "x"), ("SFX", "y")]), "<<__SFX:1:500:100__>>")
        self.assertEqual(self._clean("あ" * 5 + "どーん" + "い" * 9, boom, max_length=15).count("<<__SFX:1:500:100__>>"), 1)

    def test_typed_tokens_are_not_effects(self):
        for text in ("<<__SFX:5:500:100__>>やあ", "\U000F0000やあ"):
            self.assertEqual(self._clean(text, _effect(1, ["どーん"])), "やあ")
            self.assertEqual(TextCleaner().clean(text), "やあ")

    def test_word_validation(self):
        self.assertEqual(sfx.normalize_words(" どーん、ドーン,どーん ", "anywhere"), ["どーん", "ドーン"])
        self.assertEqual(sfx.normalize_words("🎉、草", "anywhere"), ["🎉", "草"])
        self.assertEqual(sfx.normalize_words("あ", "alone"), ["あ"])
        for bad in ("", "あ", "w", "！", "あ" * 21, "、".join(f"言葉{i}" for i in range(11)), None):
            with self.assertRaises(sfx.SoundEffectError, msg=str(bad)):
                sfx.normalize_words(bad, "anywhere")
        self.assertEqual(sfx.find_word_conflict(["GG", "x"], [_effect(1, ["gg"])]), "GG")


class AudioTest(unittest.TestCase):
    def test_trims_and_levels(self):
        gap = np.zeros(sfx.SAMPLE_RATE, dtype=np.float32)
        wav, ms = sfx.build_effect_wav(np.concatenate([gap, _tone(1.0, amp=0.02), gap]))
        self.assertAlmostEqual(ms, 1020, delta=5)
        with wave.open(io.BytesIO(wav)) as w:
            self.assertEqual((w.getframerate(), w.getnchannels()), (48000, 1))
            x = np.frombuffer(w.readframes(w.getnframes()), "<i2") / 32768
        self.assertAlmostEqual(float(np.sqrt(np.mean(x ** 2))), 0.1, delta=0.01)
        for bad in (np.zeros(10, dtype=np.float32), np.zeros(0, dtype=np.float32), _tone(5.5)):
            with self.assertRaises(sfx.SoundEffectError):
                sfx.build_effect_wav(bad)

    def test_playback_formats_and_missing_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = sfx.effect_path(td, 1)
            path.parent.mkdir()
            path.write_bytes(sfx.build_effect_wav(_tone(0.5))[0])
            full, half = (np.frombuffer(sfx.effect_pcm_48k_stereo(td, 1, v), "<i2") for v in (1.0, 0.5))
            self.assertEqual(full.size, 48000)
            self.assertAlmostEqual(np.abs(half).max() / np.abs(full).max(), 0.5, delta=0.01)
            with wave.open(io.BytesIO(sfx.effect_wav_24k_mono(td, 1, 1.0))) as w:
                self.assertEqual((w.getframerate(), w.getnchannels(), w.getnframes()), (24000, 1, 12000))
            self.assertFalse(np.frombuffer(sfx.effect_pcm_48k_stereo(td, 99, 1.0), "<i2").any())


class _Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = td.name
        self.db = Database(f"{td.name}/bot.db")
        await self.db.init_db()
        self.addAsyncCleanup(self.db.close)

    async def _add(self, words, gid=GID, **kw):
        eid = await self.db.create_sound_effect(gid, words, kw.get("mode", "anywhere"), 100, 500, ADMIN, 50)
        path = sfx.effect_path(self.dir, eid)
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(sfx.build_effect_wav(_tone(0.5))[0])
        return eid


class RegistryTest(_Base):
    async def test_matcher_follows_changes(self):
        self.assertIsNone(await sfx.get_matcher(self.db, self.dir, GID))
        eid = await self._add(["どーん"])
        first = await sfx.get_matcher(self.db, self.dir, GID)
        self.assertIs(first, await sfx.get_matcher(self.db, self.dir, GID))
        self.assertIsNone(await sfx.get_matcher(self.db, self.dir, OTHER_GID))
        await self.db.update_sound_effect(eid, ["どーん"], "anywhere", 100, False)
        self.assertIsNone(await sfx.get_matcher(self.db, self.dir, GID))
        await self.db.update_sound_effect(eid, ["どーん"], "anywhere", 100, True)
        self.assertIsNotNone(await sfx.get_matcher(self.db, self.dir, GID))
        # 音声ファイルがないとき (副系など) は言葉をそのまま読む
        sfx.effect_path(self.dir, eid).unlink()
        self.db.invalidate_guild_cache()
        self.assertIsNone(await sfx.get_matcher(self.db, self.dir, GID))

    async def test_limit_ids_and_guild_cleanup(self):
        a = await self._add(["あい"])
        self.assertEqual(await self.db.create_sound_effect(GID, ["う"], "alone", 100, 1, ADMIN, 1), 0)
        other = await self._add(["あい"], gid=OTHER_GID)
        await sfx.delete_guild_effects(self.db, self.dir, GID)
        self.assertEqual(await self.db.list_sound_effects(GID), ())
        self.assertFalse(sfx.effect_path(self.dir, a).exists())
        self.assertTrue(sfx.effect_path(self.dir, other).exists())
        await sfx.delete_effect(self.db, self.dir, other)
        self.assertGreater(await self._add(["え"]), other)

    async def test_cooldown_and_failures_read_the_word(self):
        await self._add(["どーん"])
        cog = VCHandlerCog.__new__(VCHandlerCog)
        cog.db, cog.config = self.db, SimpleNamespace(data_dir=self.dir)
        state = GuildVCState(GID)
        message = SimpleNamespace(author=SimpleNamespace(id=MEMBER), guild=SimpleNamespace(id=GID))
        self.assertIsNotNone(await cog._sound_effects_for(message, state, 1000.0))
        state.sound_effect_used_at[MEMBER] = 1000.0
        self.assertIsNone(await cog._sound_effects_for(message, state, 1002.0))
        self.assertIsNotNone(await cog._sound_effects_for(message, state, 1006.0))
        cog.db = MagicMock()
        self.assertIsNone(await cog._sound_effects_for(message, state, 1010.0))


class SpeechTest(_Base):
    """合成音声とつなげる経路 (ボイスクローンと、ストリーミングが使えない場合)。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.eid = await self._add(["どーん"])
        self.m = TTSManager.__new__(TTSManager)
        self.m.config = SimpleNamespace(default_speaker="nanami", db_path=f"{self.dir}/bot.db")
        self.m.cache_manager = CacheManager(cache_dir=f"{self.dir}/cache")
        self.m.db = MagicMock(is_voice_clone_active_for_epoch=AsyncMock(return_value=(True, 1)))
        self.m._record_usage_safe = AsyncMock()
        self.m._get_worker_label_for_provider = lambda provider: "test"
        self.m._get_voice_config = lambda spk, **kw: SimpleNamespace(
            provider="voice_clone" if spk.startswith("clone:") else "azure", name="v", fallback_voice="x"
        )
        self.spoken = []

        async def _synth(text, speaker_id, *a, **kw):
            self.spoken.append(text)
            buf = io.BytesIO()
            with wave.open(buf, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(24000)
                w.writeframes((_tone(0.3, rate=24000) * 32767).astype("<i2").tobytes())
            return buf.getvalue(), "voice_clone" if speaker_id.startswith("clone:") else "azure", speaker_id

        self.m._synthesize_single_chunk = _synth

    async def _say(self, raw, speaker):
        text = TextCleaner().clean(raw, sound_effects=await sfx.get_matcher(self.db, self.dir, GID))
        grant = SimpleNamespace(is_owner=True, is_custom=False, owner_id=MEMBER, epoch=1, share_epoch=1)
        with patch("src.tts.manager.authorize_clone_use", AsyncMock(return_value=grant)):
            path = await self.m.get_audio_path(user_id=MEMBER, speaker_id=speaker, pitch="0%", speed=1.0, text=text)
        with wave.open(str(path)) as w:
            return w.getnframes() / w.getframerate()

    async def test_effect_is_joined_to_speech(self):
        for speaker in (f"clone:{MEMBER}", "nanami"):
            self.spoken.clear()
            sec = await self._say("ここで どーん と来た", speaker)
            self.assertEqual(self.spoken, ["ここで", "と来た"])
            self.assertAlmostEqual(sec, 0.3 + 0.5 + 0.3 + 0.06, delta=0.05)
            self.spoken.clear()
            self.assertAlmostEqual(await self._say("どーん", speaker), 0.5, delta=0.02)
            self.assertEqual(self.spoken, [])

    async def test_style_is_kept_across_the_effect(self):
        await self._say("（小声）ここで どーん と来た", f"clone:{MEMBER}")
        self.assertEqual(self.spoken, ["（小声）ここで", "（小声）と来た"])


class StreamingTest(_Base):
    async def test_effect_plays_in_the_stream(self):
        eid = await self._add(["どーん"])
        cog = _make_cog({})
        cog.config.data_dir = self.dir
        played = bytearray()

        class _VC(FakeVC):
            def play(self, source, after=None):
                async def drain():
                    while frame := source.read():
                        played.extend(frame)
                        await asyncio.sleep(0)
                    after(None)
                self.loop.create_task(drain())

        state = SimpleNamespace(play_finished_event=asyncio.Event(), deduplicator=SimpleNamespace(record_played=lambda t: None))
        for raw, pan in (("ここで どーん と来た", 0.0), ("どーん", 0.6)):
            played.clear()
            text = TextCleaner().clean(raw, sound_effects=await sfx.get_matcher(self.db, self.dir, GID))
            item = QueueItem(text=text, user_id=1, user_name="u", speaker_id="ci", pitch="0", speed=1.0, volume=1.0, pan=pan)
            with patch("src.cogs.vc_handler.latency_tracker.record") as record:
                ok = await asyncio.wait_for(cog._stream_play_item(
                    SimpleNamespace(id=GID, name="g"), state, _VC(asyncio.get_running_loop()), item, 0.0), 10)
            self.assertTrue(ok)
            # 声は無音の代用品なので、聞こえるのは効果音だけ
            self.assertAlmostEqual(np.count_nonzero(np.frombuffer(played, "<i2")) / 96000, 0.5, delta=0.02)
            left, right = np.abs(np.frombuffer(played, "<i2").reshape(-1, 2).astype(float)).max(axis=0)
            self.assertAlmostEqual(left / right, 1.0 - pan, delta=0.01)
            rows = record.call_args.kwargs
            self.assertIn("🔔 [効果音]", [c["text"] for c in rows["chunks"]])
            self.assertEqual(rows["text"], raw.replace("どーん", "[効果音]"))
        self.assertGreater(eid, 0)


class DispatchTest(unittest.IsolatedAsyncioTestCase):
    """話し方指定の後始末 (失敗時に印を読まない・小声の音量)。"""

    async def _dispatch(self, meta):
        cog = VCHandlerCog.__new__(VCHandlerCog)
        cog.config = SimpleNamespace(default_speaker="nanami", data_dir="/tmp", voice_clone_timeout_seconds=1)
        cog.db = MagicMock(
            get_voice_clone_profile=AsyncMock(return_value={"tension": "normal"}), is_voice_clone_active_for_epoch=AsyncMock()
        )
        cog.tts_manager = MagicMock()
        cog._playback_loop = AsyncMock()
        cog._clone_speaker_name = AsyncMock(return_value="声")
        grant = SimpleNamespace(is_owner=True, is_custom=False, owner_id=MEMBER, epoch=1, share_epoch=1,
                                cloud_inference_allowed=False)
        state = GuildVCState(GID)
        item = QueueItem(text="（小声）ないしょ", user_id=MEMBER, user_name="u", speaker_id=f"clone:{MEMBER}", pitch="0%",
                         speed=1.0, volume=0.8)
        with patch("src.cogs.vc_handler.VoiceCloneCrypto", return_value=MagicMock(is_enabled=lambda: True)), \
             patch("src.cogs.vc_handler.authorize_clone_use", AsyncMock(return_value=grant)), \
             patch("src.cogs.vc_handler.get_audio_with_meta", AsyncMock(return_value=("/tmp/a.wav", meta))):
            await cog._dispatch_voice_clone_item(SimpleNamespace(id=GID), state, item)
            for task in list(state.pending_clone_tasks):
                await task
        return item

    async def test_success_lowers_volume_and_failure_removes_marks(self):
        ok = await self._dispatch({"is_fallback": False})
        self.assertEqual((ok.text, ok.speaker_id), ("（小声）ないしょ", f"clone:{MEMBER}"))
        self.assertAlmostEqual(ok.volume, 0.8 * WHISPER_VOLUME)
        failed = await self._dispatch({"is_fallback": True})
        self.assertEqual((failed.text, failed.speaker_id, failed.volume), ("ないしょ", "nanami", 0.8))


class _WebBase(_Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.uid = ADMIN
        w = self.web = WebServer.__new__(WebServer)
        w.db = self.db
        w.config = SimpleNamespace(data_dir=self.dir)
        w._require_auth = lambda request: {"user_id": self.uid}

        async def _perms(request, gid):
            return SimpleNamespace(id=int(gid)), {"is_admin": self.uid == ADMIN, "has_role": self.uid in (ADMIN, ROLE)}

        w._get_guild_and_perms = _perms
        app = web.Application()
        w._register_sound_effect_routes(app.router)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def _call(self, method, path="", gid=GID, **kw):
        async with self.client.request(method, f"/api/sound_effects{path}?guild_id={gid}", **kw) as r:
            return r.status, (await r.json() if r.content_type == "application/json" else await r.read())

    async def _upload(self, words="どーん", data=b"x", convert=True, **fields):
        form = FormData()
        for k, v in {"words": words, **fields}.items():
            form.add_field(k, v)
        form.add_field("file", data, filename="a.mp3")
        if not convert:
            return await self._call("POST", data=form)
        result = sfx.build_effect_wav(_tone(0.5))
        with patch.object(sfx, "effect_from_file", AsyncMock(return_value=result)):
            return await self._call("POST", data=form)


class WebApiTest(_WebBase):
    async def test_register_change_and_delete(self):
        self.uid = ROLE
        status, body = await self._upload("どーん、ドーン", match_mode="alone")
        self.assertEqual(status, 200)
        eid = body["id"]
        self.uid = MEMBER
        _s, listing = await self._call("GET")
        self.assertFalse(listing["can_edit"])
        self.assertEqual(listing["effects"], [{
            "id": eid, "words": ["どーん", "ドーン"], "match_mode": "alone", "volume": 100, "enabled": True,
            "duration_sec": 0.5, "available": True,
        }])
        status, audio = await self._call("GET", f"/{eid}/audio")
        self.assertEqual((status, audio[:4]), (200, b"RIFF"))
        self.uid = ADMIN
        self.assertEqual((await self._call("PUT", f"/{eid}", json={"volume": 9999, "enabled": False}))[0], 200)
        effect = (await self.db.list_sound_effects(GID))[0]
        self.assertEqual((effect["volume"], effect["enabled"], effect["words"]), (200, 0, ["どーん", "ドーン"]))
        self.assertEqual((await self._call("DELETE", f"/{eid}"))[0], 200)
        self.assertFalse(sfx.effect_path(self.dir, int(eid)).exists())
        self.assertEqual((await self._call("GET", f"/{eid}/audio"))[0], 404)

    async def test_rejects_invalid_requests(self):
        _s, body = await self._upload()
        eid = body["id"]
        for kw in ({"words": "どーん"}, {"words": "あ"}, {"words": "別", "match_mode": "x"}, {"words": "別の", "volume": "x"}):
            self.assertEqual((await self._upload(**kw))[0], 400, kw)
        for change in ({"words": []}, {"volume": None}, {"match_mode": []}, {"enabled": "yes"}):
            self.assertEqual((await self._call("PUT", f"/{eid}", json=change))[0], 400, change)
        # 別のサーバーの効果音は扱えない
        for method, path in (("PUT", f"/{eid}"), ("DELETE", f"/{eid}"), ("GET", f"/{eid}/audio")):
            self.assertEqual((await self._call(method, path, gid=OTHER_GID, **({"json": {}} if method == "PUT" else {})))[0], 404)
        self.uid = MEMBER
        self.assertEqual((await self._upload("別の"))[0], 403)
        for method in ("PUT", "DELETE"):
            self.assertEqual((await self._call(method, f"/{eid}"))[0], 403)
        self.uid = ADMIN
        with patch.object(sfx, "MAX_UPLOAD_BYTES", 10):
            self.assertEqual((await self._upload("別の", data=b"x" * 11))[0], 400)
        with patch.object(sfx, "MAX_EFFECTS_PER_GUILD", 1):
            self.assertEqual((await self._upload("別の"))[0], 400)
        self.assertEqual(len(await self.db.list_sound_effects(GID)), 1)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required")
    async def test_real_file(self):
        good = sfx.build_effect_wav(_tone(0.8, amp=0.05))[0]
        status, body = await self._upload(data=good, convert=False)
        self.assertEqual(status, 200, body)
        self.assertEqual((await self.db.list_sound_effects(GID))[0]["duration_ms"], 800)
        for bad in (b"not audio", sfx._to_wav(_tone(6) * 32767, 48000)):
            status, body = await self._upload("別の", data=bad, convert=False)
            self.assertEqual(status, 400)
            self.assertIn("error", body)


class PanningTest(_Base):
    def test_gains(self):
        from src.utils.streaming_audio import PanAudioSource

        frame = np.full((960, 2), 1000, dtype="<i2").tobytes()
        for pan, expected in ((-0.6, [1000, 400]), (0.6, [400, 1000]), (5, [0, 1000])):
            source = MagicMock()
            source.read.side_effect = [frame, b""]
            panned = PanAudioSource(source, pan)
            out = np.frombuffer(panned.read(), dtype="<i2").reshape(-1, 2)
            self.assertEqual((out.shape, out[0].tolist()), ((960, 2), expected))
            self.assertEqual(panned.read(), b"")
            panned.cleanup()
            source.cleanup.assert_called_once()

    def test_positions_are_spread_and_kept(self):
        state = GuildVCState(GID)
        self.assertEqual([state.pan_for(u, {1, 2, 3, 4}) for u in (1, 2, 3, 4, 1)], [0.0, -0.6, 0.6, 0.0, 0.0])
        # 退出した人の位置は、次の人が使える
        self.assertEqual(state.pan_for(5, {1, 3, 4, 5}), -0.6)

    async def test_setting_is_saved_and_off_by_default(self):
        self.assertEqual((await self.db.get_guild_settings(GID))["voice_panning_enabled"], 0)
        await self.db.update_guild_settings(GID, voice_panning_enabled=True)
        self.db._guild_settings_cache.clear()
        settings = await self.db.get_guild_settings(GID)
        self.assertEqual((settings["voice_panning_enabled"], settings["skip_words"]), (1, ["；："]))
        state = GuildVCState(GID)
        channel = SimpleNamespace(voice_states={1: None, 2: None})
        guild = SimpleNamespace(voice_client=SimpleNamespace(channel=channel))

        def pan(uid, bot=False, s=settings):
            return VCHandlerCog._voice_pan(state, SimpleNamespace(author=SimpleNamespace(id=uid, bot=bot), guild=guild), s)

        self.assertEqual([pan(9, bot=True), pan(1), pan(2), pan(2, s={})], [0.0, 0.0, -0.6, 0.0])


class LibraryTest(_WebBase):
    """外部には接続せず、取得した内容の照合と登録を確かめる。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.ogg = b"sound-bytes"
        ids = [r.sound_id for r in lib.RECOMMENDED] + ["voice/hello", "alerts/too-long"]
        manifest = json.dumps({"sounds": [{
            "id": i, "name": i, "cat": i.split("/")[0], "file": f"sounds/{i}.ogg", "tags": [], "size": len(self.ogg),
            "dur": 8.0 if i == "alerts/too-long" else 1.0, "sha1": hashlib.sha1(self.ogg).hexdigest(),
        } for i in ids]}).encode()
        self.files = {"manifest.json": manifest}

        async def _download(_self, path, limit):
            return self.files.get(path, self.ogg)

        for p in (
            patch.object(lib, "MANIFEST_SHA256", hashlib.sha256(manifest).hexdigest()),
            patch.object(lib.SoundLibrary, "_download", _download),
            patch.object(sfx, "effect_from_file", AsyncMock(return_value=sfx.build_effect_wav(_tone(0.5)))),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_recommended_words_are_valid_and_unique(self):
        self.assertLess(len(lib.RECOMMENDED), sfx.MAX_EFFECTS_PER_GUILD)
        seen = []
        for r in lib.RECOMMENDED:
            words = sfx.normalize_words(list(r.words), r.match_mode)
            self.assertEqual(tuple(words), r.words)
            self.assertIsNone(sfx.find_word_conflict(words, seen), r.sound_id)
            seen.append({"words": words})
        self.assertEqual(len(lib._RECOMMENDED_BY_ID), len(lib.RECOMMENDED))

    def test_recommended_words_do_not_fire_in_ordinary_sentences(self):
        m = sfx.SoundEffectMatcher([_effect(i, list(r.words), r.match_mode) for i, r in enumerate(lib.RECOMMENDED, 1)])
        for text in ("名シーンだった", "いいじゃーん", "食べちゃったよ", "くまのプーさん", "課金したい", "優勝おめでとう", "いちばーん", "うどんっておいしい",
                     "ビバーンとうまい", "それが正解だと思う", "残念だったね", "カルロスゴーン"):
            used = []
            m.replace(text, used, 0xE100)
            self.assertEqual(used, [], text)
        for text in ("おめでとうパチパチパチ", "ドカーンと爆発", "課金", "シーン…", "プルルル、はい"):
            used = []
            m.replace(text, used, 0xE100)
            self.assertEqual(len(used), 1, text)

    async def test_browse_preview_and_add(self):
        self.uid = ROLE
        status, body = await self._call("GET", "/library")
        self.assertEqual((status, len(body["sounds"])), (200, len(lib.RECOMMENDED) + 1))
        self.assertEqual(body["sounds"][0]["words"], list(lib.RECOMMENDED[0].words))
        async with self.client.get(f"/api/sound_effects/library/audio?guild_id={GID}&sound_id=voice/hello") as r:
            self.assertEqual((r.status, (await r.read())[:4]), (200, b"RIFF"))
        add = {"sound_id": "voice/hello", "words": "こんにちは", "match_mode": "alone"}
        self.assertEqual((await self._call("POST", "/library", json=add))[0], 200)
        effect = (await self.db.list_sound_effects(GID))[0]
        self.assertEqual((effect["words"], effect["match_mode"]), (["こんにちは"], "alone"))
        self.assertTrue(sfx.effect_path(self.dir, effect["id"]).is_file())
        for change in ({}, {"words": "別の", "sound_id": "alerts/too-long"}, {"words": "別の", "sound_id": ["x"]}, {"words": ""}):
            self.assertEqual((await self._call("POST", "/library", json={**add, **change}))[0], 400, change)
        self.uid = MEMBER
        for method, path in (("GET", "/library"), ("GET", "/library/audio"), ("POST", "/library"), ("POST", "/library/recommended")):
            self.assertEqual((await self._call(method, path))[0], 403)

    async def test_add_recommended(self):
        await self._add(["ドーン"])
        await self._add(["シーン", "しーん"])
        _s, body = await self._call("POST", "/library/recommended")
        n = len(lib.RECOMMENDED)
        self.assertEqual((body["added"], body["skipped"], body["failed"], body["over_limit"]), (n - 1, 1, 0, 0))
        effects = await self.db.list_sound_effects(GID)
        self.assertIn(["どーん", "ドンッ"], [e["words"] for e in effects])
        _s, body = await self._call("POST", "/library/recommended")
        self.assertEqual((body["added"], body["skipped"]), (0, n))
        with patch.object(sfx, "MAX_EFFECTS_PER_GUILD", 3):
            _s, body = await self._call("POST", "/library/recommended", gid=OTHER_GID)
        self.assertEqual((body["added"], body["over_limit"]), (3, n - 3))

    async def test_unexpected_content_is_not_used(self):
        library = lib.SoundLibrary(self.dir)
        await library.wav("voice/hello")
        cached = Path(self.dir) / "sound_library" / f"{hashlib.sha1(self.ogg).hexdigest()}.ogg"
        cached.write_bytes(b"broken")  # 保存済みのファイルが壊れていたら取り直す
        await library.wav("voice/hello")
        self.assertEqual(cached.read_bytes(), self.ogg)
        cached.unlink()
        self.files["sounds/voice/hello.ogg"] = b"tampered"
        with self.assertRaises(sfx.SoundEffectError):
            await library.wav("voice/hello")
        self.assertFalse(cached.exists())
        with patch.object(lib, "MANIFEST_SHA256", "0" * 64):
            self.assertEqual((await self._call("GET", "/library"))[0], 502)


if __name__ == "__main__":
    unittest.main()
