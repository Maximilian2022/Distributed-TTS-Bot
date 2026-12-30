"""読み上げキャンセル用ワードのテスト: 判定・設定の保存・本人分だけの取り消し・再生ループ。"""

import asyncio
import sqlite3
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.cogs.vc_handler import GuildVCState, QueueItem, VCHandlerCog
from src.config import AppConfig
from src.database import Database
from src.utils.skip_words import is_skip_word, normalize_skip_words

GID, ME, OTHER = 1, 10, 20


def _item(uid, text, at):
    return QueueItem(text=text, user_id=uid, user_name="u", speaker_id="nanami", pitch="0%", speed=1.0, received_at=at)


class SkipWordTest(unittest.TestCase):
    def test_match(self):
        for text in ("；：", ";:", " ;： ", "；:"):
            self.assertTrue(is_skip_word(text, ["；："]), text)
        for text in ("；：ごめん", "；", "", "あ" * 500):
            self.assertFalse(is_skip_word(text, ["；："]), text)
        self.assertTrue(is_skip_word("stop", ["ＳＴＯＰ"]))
        self.assertFalse(is_skip_word("；：", []))

    def test_normalize(self):
        self.assertEqual(normalize_skip_words(["；：", ";:", " ", 3, None, "止めて"]), ["；：", "止めて"])
        self.assertEqual(normalize_skip_words("；："), [])
        self.assertEqual(len(normalize_skip_words([f"w{i}" for i in range(30)])), 10)


class SkipWordFlowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.path = f"{td.name}/bot.db"
        self.db = Database(self.path)
        self.addAsyncCleanup(self.db.close)
        await self.db.init_db()
        self.cog = object.__new__(VCHandlerCog)
        self.cog.config, self.cog.db = AppConfig(), self.db
        self.cog.text_cleaner = MagicMock()
        self.cog.text_cleaner.should_ignore = MagicMock(return_value=True)
        self.cog._notify_user_speech = self.cog._notify_user_speech_done = lambda: None
        self.state = GuildVCState(GID)
        self.state.bound_text_channel_id = 5
        self.cog.guild_states = {GID: self.state}
        self.vc = MagicMock()
        self.vc.is_connected.return_value = self.vc.is_playing.return_value = True
        self.guild = SimpleNamespace(id=GID, voice_client=self.vc)

    async def _post(self, content, uid=ME, bot=False):
        msg = SimpleNamespace(
            guild=self.guild, channel=SimpleNamespace(id=5), content=content, created_at=None, id=1,
            author=SimpleNamespace(id=uid, bot=bot, display_name="u"), add_reaction=AsyncMock(),
        )
        await VCHandlerCog.on_message.__wrapped__(self.cog, msg) if hasattr(
            VCHandlerCog.on_message, "__wrapped__") else await self.cog.on_message(msg)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return msg

    def _texts(self):
        return [i.text for i in self.state.queue.get_items()]

    async def test_cancels_only_own_messages(self):
        now = time.time()
        self.state.current_item = _item(OTHER, "他人が再生中", now - 3)
        for it in (_item(ME, "長文", now - 2), _item(OTHER, "他人", now - 1), _item(ME, "長文2", now - 1)):
            await self.state.enqueue_bounded(it)
        msg = await self._post("；：")
        self.assertEqual(self._texts(), ["他人"])
        self.vc.stop.assert_not_called()
        self.assertFalse(self.state.abort_current_event.is_set())
        msg.add_reaction.assert_awaited_once_with("⏹️")
        # 翻訳や合成が後から終わっても投入しない。取り消し後の新しい投稿は読む
        await self.state.enqueue_bounded(_item(ME, "翻訳待ちだった", now - 1))
        await self.state.enqueue_bounded(_item(ME, "新しい投稿", time.time() + 1))
        self.assertEqual(self._texts(), ["他人", "新しい投稿"])

    async def test_stops_current_when_own_or_nothing_queued(self):
        for uid in (ME, OTHER):
            self.vc.stop.reset_mock()
            self.state.abort_current_event.clear()
            self.state.current_item = _item(uid, "再生中", time.time() - 1)
            await self._post(";:")
            self.vc.stop.assert_called_once()
            self.assertTrue(self.state.abort_current_event.is_set())

    async def test_other_text_bots_and_disabled(self):
        now = time.time()
        await self.state.enqueue_bounded(_item(ME, "長文", now - 1))
        await self._post("；：って打てば止まるよ")
        await self._post("；：", bot=True)
        await self.db.update_guild_settings(GID, skip_words=[])
        await self._post("；：")
        self.assertEqual(self._texts(), ["長文"])
        await self.db.update_guild_settings(GID, skip_words=["止めて"])
        await self._post("止めて")
        self.assertEqual(self._texts(), [])

    async def test_pending_clone_synthesis_is_cancelled(self):
        mine, other = (asyncio.create_task(asyncio.sleep(30), name=f"voice_clone_synth_{GID}_{u}") for u in (ME, OTHER))
        self.state.pending_clone_tasks |= {mine, other}
        await self._post("；：")
        await asyncio.sleep(0)
        self.assertTrue(mine.cancelled())
        self.assertFalse(other.done())
        self.vc.stop.assert_not_called()
        other.cancel()

    async def test_playback_loop_skips_cancelled_items(self):
        played = []

        async def _play(guild, state, vc, item, t):
            played.append(item.text)
            return True

        self.cog._stream_play_item = _play
        now = time.time()
        self.state.cancelled_at[ME] = now
        self.state.push_front(_item(OTHER, "他人", now - 1))
        self.state.push_front(_item(ME, "取り消し済み", now - 1))
        task = asyncio.create_task(self.cog._playback_loop(self.guild, self.state))
        await asyncio.sleep(0.05)
        task.cancel()
        self.assertEqual(played, ["他人"])
        self.assertEqual(self.state.queue._unfinished_tasks, 0)

    async def test_cancel_during_fallback_synthesis_does_not_play(self):
        self.cog._stream_play_item = AsyncMock(return_value=False)

        async def _audio(**kw):
            self.state.cancelled_at[ME] = time.time()
            return "/nonexistent.wav"

        self.cog.tts_manager = SimpleNamespace(get_audio_path=_audio, last_synthesis_meta={})
        with patch("src.cogs.vc_handler.discord.FFmpegPCMAudio") as ffmpeg:
            await self.state.enqueue_bounded(_item(ME, "長文", time.time()))
            task = asyncio.create_task(self.cog._playback_loop(self.guild, self.state))
            await asyncio.sleep(0.05)
            task.cancel()
            ffmpeg.assert_not_called()
        self.vc.play.assert_not_called()

    async def test_settings_default_migration_and_roundtrip(self):
        self.assertEqual((await self.db.get_guild_settings(GID))["skip_words"], ["；："])
        await self.db.update_guild_settings(GID, skip_words=["；：", ";:", "止めて"])
        await self.db.update_guild_settings(GID, read_username=1)
        self.db._guild_settings_cache.clear()
        self.assertEqual((await self.db.get_guild_settings(GID))["skip_words"], ["；：", "止めて"])
        with sqlite3.connect(self.path) as con:
            con.execute("ALTER TABLE guild_settings DROP COLUMN skip_words")
        again = Database(self.path)
        await again.init_db()
        try:
            self.assertEqual((await again.get_guild_settings(GID))["skip_words"], ["；："])
        finally:
            await again.close()


if __name__ == "__main__":
    unittest.main()
