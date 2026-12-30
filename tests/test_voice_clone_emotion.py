"""マイボイスクローンのテンション設定のテスト: 自動判定・タグ付け・キャッシュ分離・API・再生経路。"""

import asyncio
import base64
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.cogs.vc_handler import GuildVCState, QueueItem, VCHandlerCog
from src.database import Database
from src.tts.emotion import CURRENT_MOOD, TENSION_LABELS, apply_mood, detect_mood, resolve_mood
from src.tts.laugh import CURRENT_LAUGH_PLAN, LaughPlan
from src.tts.manager import TTSManager
from src.tts.voice_clone_client import VoiceCloneClient, has_laugh_tag, prepare_raw_text_ja
from src.web.server import WebServer

UID = 4243


class MoodTest(unittest.TestCase):
    def test_auto_mood_from_clear_cues(self):
        for text, mood in {
            "よっしゃ勝った": "hype", "今日の試合熱すぎ！！": "hype", "これやばい": "excited", "めっちゃいい": "excited",
            "明日遊ぼう！": "cheerful", "ありがとう": "cheerful", "マジで？": "surprised", "え、本当！？": "surprised",
            "ふざけんな": "angry", "めっちゃ悲しい": "sad", "おやすみ": "calm", "明日は七時集合ね": "casual",
        }.items():
            self.assertEqual(detect_mood(text), mood, text)

    def test_ambiguous_words_stay_casual(self):
        for text in ("今日の最高気温は三度", "最高じゃない", "楽しみじゃない", "このカレー辛い", "マジで助かる", "",
                     "https://example.com/!!", "<:yabai:123456>", "`x!!`"):
            self.assertEqual(detect_mood(text), "casual", text)

    def test_laughing_turns_anger_into_a_joke(self):
        self.assertEqual(detect_mood("ふざけんなwww", laughing=True), "amused")
        self.assertEqual(detect_mood("つらい笑", laughing=True), "amused")

    def test_fixed_setting_ignores_content(self):
        self.assertEqual(resolve_mood({"tension": "calm"}, "よっしゃ！！"), "calm")
        self.assertEqual(resolve_mood({"tension": "normal"}, "よっしゃ！！"), "")
        for profile in ({"tension": "auto"}, {"tension": "???"}, {}, None):
            self.assertEqual(resolve_mood(profile, "よっしゃ！！"), "hype")

    def test_apply_mood(self):
        self.assertEqual(apply_mood("勝った", "hype", 300), "<forceful>[excited, energetic]勝った！</forceful>")
        self.assertEqual(apply_mood("勝った？", "hype", 300), "<forceful>[excited, energetic]勝った？</forceful>")
        self.assertEqual(apply_mood("それな[chuckle]", "hype", 300), "<forceful>[excited, energetic]それな[chuckle]</forceful>")
        self.assertEqual(apply_mood("あ" * 295, "calm", 300), "あ" * 295)
        self.assertEqual(apply_mood("", "hype", 300), "")
        for mood in set(TENSION_LABELS) - {"auto", "normal"}:
            self.assertIn("[", apply_mood("はい", mood, 300))

    def test_raw_text_and_cache_key(self):
        manager = TTSManager.__new__(TTSManager)
        plain = manager.resolve_cache_text("それな", "voice_clone")
        self.assertEqual(plain, "vc2|それな")
        token = CURRENT_MOOD.set("calm")
        try:
            prepared = prepare_raw_text_ja("[shout]<whisper>それな")
            self.assertTrue(prepared.startswith("[calm, gentle]"))
            self.assertEqual(prepared.count("["), 1)
            self.assertNotIn("<", prepared)
            self.assertFalse(has_laugh_tag(prepared))
            self.assertNotEqual(manager.resolve_cache_text("それな", "voice_clone"), plain)
            self.assertNotIn("|laugh:", manager.resolve_cache_text("それな", "voice_clone"))
            laugh = CURRENT_LAUGH_PLAN.set(LaughPlan(1))
            try:
                both = prepare_raw_text_ja("それな笑")
                self.assertTrue(has_laugh_tag(both))
                self.assertEqual(both, "[calm, gentle]それな[soft breathy chuckle]")
                self.assertFalse(has_laugh_tag(prepare_raw_text_ja("それな")))
            finally:
                CURRENT_LAUGH_PLAN.reset(laugh)
        finally:
            CURRENT_MOOD.reset(token)


class TensionApiTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.db = Database(f"{self._td.name}/bot.db")
        self.addAsyncCleanup(self.db.close)
        await self.db.init_db()
        self.web = WebServer.__new__(WebServer)
        self.web.db = self.db
        self.web.config = SimpleNamespace(default_speaker="nanami")
        self.web._require_auth = lambda request: {"user_id": str(UID)}
        self.client = MagicMock(has_irodori_engine=AsyncMock(return_value=True))
        self.web.tts_manager = MagicMock(voice_clone_client=self.client)

    async def _activate(self):
        await self.db.upsert_voice_clone_consent(UID, "v1", "dek")
        await self.db.update_voice_clone_profile_state(UID, status="active")

    async def _set(self, body):
        return await self.web.api_voice_clone_set_tension(SimpleNamespace(json=AsyncMock(return_value=body)))

    async def test_get_and_set(self):
        self.assertEqual((await self.web.api_voice_clone_get_tension(None)).status, 404)
        self.assertEqual((await self._set({"tension": "calm"})).status, 400)
        await self._activate()
        data = json.loads((await self.web.api_voice_clone_get_tension(None)).body)
        self.assertEqual((data["tension"], data["supported"]), ("auto", True))
        self.assertEqual([o["id"] for o in data["options"]], list(TENSION_LABELS))
        for bad in ({"tension": "x"}, {"tension": ["calm"]}, {}, []):
            self.assertEqual((await self._set(bad)).status, 400)
        self.assertEqual((await self._set({"tension": "hype"})).status, 200)
        self.client.has_irodori_engine.return_value = False
        data = json.loads((await self.web.api_voice_clone_get_tension(None)).body)
        self.assertEqual((data["tension"], data["supported"]), ("hype", False))

    async def test_preview_uses_setting_and_does_not_leak(self):
        await self._activate()
        await self._set({"tension": "hype"})
        seen = []

        async def _audio(**kw):
            seen.append(CURRENT_MOOD.get())
            raise RuntimeError("stop")

        self.web.tts_manager.get_audio_path = _audio
        self.web._get_vc_crypto = lambda: SimpleNamespace(is_enabled=lambda: True)
        for speaker in (f"clone:{UID}", "nanami"):
            body = {"text": "おはよう、今日もよろしくね。", "speaker_id": speaker}
            await self.web.api_preview_audio(SimpleNamespace(json=AsyncMock(return_value=body)))
        self.assertEqual(seen, ["hype", ""])
        self.assertEqual(CURRENT_MOOD.get(), "")

    async def test_playback_task_carries_the_mood(self):
        await self._activate()
        seen = []

        async def _audio(**kw):
            seen.append((CURRENT_MOOD.get(), kw["text"]))
            raise PermissionError("stop")

        cog = object.__new__(VCHandlerCog)
        cog.config = SimpleNamespace(default_speaker="nanami", data_dir=self._td.name)
        cog.db, cog._playback_loop = self.db, AsyncMock()
        cog.tts_manager = SimpleNamespace(get_audio_path=_audio, last_synthesis_meta={})
        with patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": base64.b64encode(b"k" * 32).decode()}):
            for tension in ("auto", "normal"):
                await self.db.update_voice_clone_profile_state(UID, tension=tension)
                state = GuildVCState(1)
                item = QueueItem(text="勝った", user_id=UID, user_name="u", speaker_id=f"clone:{UID}", pitch="0%",
                                 speed=1.0, clone_raw_text="勝った！！")
                await cog._dispatch_voice_clone_item(SimpleNamespace(id=1, name="g"), state, item)
                await asyncio.gather(*list(state.pending_clone_tasks))
        self.assertEqual(seen, [("hype", "勝った"), ("", "勝った")])
        self.assertEqual(CURRENT_MOOD.get(), "")

    async def test_has_irodori_engine(self):
        client = VoiceCloneClient(SimpleNamespace(voice_clone_engine_url="", voice_clone_engine_secret=""))
        self.assertFalse(await client.has_irodori_engine())
        for nid in ("old", "new"):
            client.sync_lan_engine(node_id=nid, url=f"http://192.0.2.1/{nid}", secret="s", running=True)
        models = {"old": False, "new": False}
        client._is_irodori = AsyncMock(side_effect=lambda e: models[e.node_id])
        self.assertFalse(await client.has_irodori_engine())
        models["new"] = True
        self.assertTrue(await client.has_irodori_engine())


if __name__ == "__main__":
    unittest.main()
