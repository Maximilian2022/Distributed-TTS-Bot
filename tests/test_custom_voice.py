"""カスタム音声 (管理者登録の音声ファイルの声) のテスト。"""

import asyncio
import io
import os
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
from src.cogs.commands import CommandsCog
from src.cogs.vc_handler import GuildVCState, QueueItem, VCHandlerCog
from src.database import Database
from src.tts.manager import TTSManager
from src.utils import custom_voice as cv
from src.utils.voice_clone_crypto import VoiceCloneCrypto, is_custom_voice_id, new_custom_voice_id
from src.utils.voice_clone_policy import authorize_clone_use
from src.utils.voice_clone_storage import load_encrypted_audio_blob
from src.web.server import WebServer

SR = 24000
GID, OTHER_GID = 7001, 7002
ADMIN, MEMBER, OUTSIDER = 300000000000000001, 300000000000000002, 300000000000000003


def _tone(sec: float, amp: float = 0.3) -> np.ndarray:
    return (amp * np.sin(2 * np.pi * 220 * np.arange(int(SR * sec)) / SR)).astype(np.float32)


def _wav(signal: np.ndarray) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((signal * 32767).astype("<i2").tobytes())
    return buf.getvalue()


class ParseTest(unittest.TestCase):
    def test_ids_do_not_overlap_discord_users(self):
        for _ in range(50):
            self.assertTrue(is_custom_voice_id(new_custom_voice_id()))
        for uid in (0, 1, 50001, 80351110224678912, ADMIN, None, True, "x"):
            self.assertFalse(is_custom_voice_id(uid))

    def test_youtube_urls(self):
        for url in (
            "https://www.youtube.com/watch?v=aqz-KE-bpKQ",
            "https://www.youtube.com/watch?list=PL1&v=aqz-KE-bpKQ&t=30s",
            "youtu.be/aqz-KE-bpKQ?si=abc",
            "https://m.youtube.com/shorts/aqz-KE-bpKQ",
            "https://www.youtube.com/live/aqz-KE-bpKQ",
        ):
            self.assertEqual(cv.parse_youtube_clip(url, 10, 40).url, "https://www.youtube.com/watch?v=aqz-KE-bpKQ")
        for url in (
            "", None, "https://example.com/watch?v=aqz-KE-bpKQ", "https://youtube.com.evil.test/watch?v=aqz-KE-bpKQ",
            "file:///etc/passwd", "http://192.168.0.1/watch?v=aqz-KE-bpKQ", "https://www.youtube.com/watch?v=--exec",
            "https://www.youtube.com/playlist?list=PL1", "https://[bad", "ftp://youtu.be/aqz-KE-bpKQ",
        ):
            with self.assertRaises(cv.CustomVoiceError, msg=str(url)):
                cv.parse_youtube_clip(url, 10, 40)

    def test_youtube_range(self):
        u = "https://youtu.be/aqz-KE-bpKQ"
        clip = cv.parse_youtube_clip(u, "1:05", "１：２５")
        self.assertEqual((clip.start_sec, clip.end_sec), (65, 85))
        self.assertEqual(clip.source_ref, "https://www.youtube.com/watch?v=aqz-KE-bpKQ (1:05-1:25)")
        self.assertEqual(cv.parse_time("1:02:03.5"), 3723.5)
        for start, end in ((0, 19.9), (40, 10), (0, 181), ("", 30), ("-5", 30), ("inf", 30), ("*0-9", 30), (0, None)):
            with self.assertRaises(cv.CustomVoiceError, msg=f"{start}-{end}"):
                cv.parse_youtube_clip(u, start, end)

    def test_names(self):
        self.assertEqual(cv.normalize_voice_name("  ナレー\u200bター \n 1 "), "ナレーター 1")
        for bad in ("", "  \u200b", None, "あ" * 31):
            with self.assertRaises(cv.CustomVoiceError):
                cv.normalize_voice_name(bad)


class ReferenceTest(unittest.IsolatedAsyncioTestCase):
    def test_removes_long_silence_and_caps_length(self):
        gap = np.zeros(SR * 5, dtype=np.float32)
        wav, sec = cv.build_reference_wav(np.concatenate([gap, _tone(6), gap, _tone(6), gap]))
        self.assertTrue(12.0 <= sec <= 13.0, sec)
        with wave.open(io.BytesIO(wav)) as w:
            self.assertEqual((w.getframerate(), w.getnchannels(), w.getsampwidth()), (SR, 1, 2))
        self.assertEqual(cv.build_reference_wav(_tone(50))[1], cv.MAX_REFERENCE_SEC)

    def test_rejects_silence_and_short_audio(self):
        for sig in (np.zeros(SR * 30, dtype=np.float32), _tone(2), np.zeros(10, dtype=np.float32)):
            with self.assertRaises(cv.CustomVoiceError):
                cv.build_reference_wav(sig)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required")
    async def test_decodes_audio_and_rejects_other_files(self):
        with tempfile.TemporaryDirectory() as td:
            good, playlist, text = Path(td) / "a", Path(td) / "b", Path(td) / "c"
            good.write_bytes(_wav(_tone(6)))
            _ref, sec = await cv.reference_from_file(good)
            self.assertAlmostEqual(sec, 6.0, delta=0.1)
            # 別のファイルを参照するプレイリストは、参照先が正しい音声でも拒否する
            playlist.write_text(f"#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\nfile://{good}\n#EXT-X-ENDLIST\n")
            text.write_text("not audio")
            for bad in (playlist, text):
                with self.assertRaises(cv.CustomVoiceError):
                    await cv.reference_from_file(bad)

    async def test_noise_removal_stops_when_enough_speech_is_found(self):
        chunks = []

        async def _denoise(signal):
            chunks.append(signal.size / cv.denoise.INPUT_SR)
            return _tone(20)

        decode = AsyncMock(return_value=np.zeros(cv.denoise.INPUT_SR * 170, dtype=np.float32))
        with patch.object(cv.denoise, "available", return_value=True), patch.object(cv.denoise, "denoise", _denoise), \
                patch.object(cv, "decode_audio_file", decode):
            _ref, sec = await cv.reference_from_file("x", remove_noise=True)
        self.assertEqual((chunks, sec), ([45, 45], 30.0))
        self.assertEqual(decode.await_args.args[1:], (48000, 180))

    async def test_noise_removal_errors_are_explained(self):
        with patch.object(cv.denoise, "available", return_value=False):
            with self.assertRaisesRegex(cv.CustomVoiceError, "チェックを外して"):
                await cv.reference_from_file("x", remove_noise=True)
        with patch.object(cv.denoise, "available", return_value=True), \
                patch.object(cv.denoise, "denoise", AsyncMock(side_effect=cv.denoise.DenoiseError("x"))), \
                patch.object(cv, "decode_audio_file", AsyncMock(return_value=_tone(6))), \
                self.assertLogs("src.utils.custom_voice", "ERROR"):
            with self.assertRaisesRegex(cv.CustomVoiceError, "消せませんでした"):
                await cv.reference_from_file("x", remove_noise=True)

    @unittest.skipUnless(shutil.which("deep-filter") and shutil.which("ffmpeg"), "deep-filter is required")
    async def test_noise_removal_program(self):
        noise = np.random.default_rng(0).normal(0, 0.05, cv.denoise.INPUT_SR * 3).astype(np.float32)
        out = await cv.denoise.denoise(noise)
        self.assertAlmostEqual(out.size / cv.denoise.OUTPUT_SR, 3.0, delta=0.1)
        self.assertLess(float(np.sqrt(np.mean(out[SR:] ** 2))), 0.005)

    async def test_timeout_kills_the_process(self):
        with self.assertRaises(asyncio.TimeoutError):
            await cv._run(["sleep", "30"], 0.1)

    async def test_child_process_does_not_get_secrets(self):
        with patch.dict(os.environ, {"DISCORD_TOKEN": "secret-value"}):
            _code, out, _err = await cv._run(["env"], 5)
        self.assertNotIn(b"secret-value", out)

    async def test_youtube_download(self):
        clip = cv.parse_youtube_clip("https://youtu.be/aqz-KE-bpKQ", 10, 40)
        calls = []

        async def _run(cmd, timeout, cwd=None):
            calls.append(cmd)
            (Path(cwd) / "clip.webm").write_bytes(b"x")
            return 0, b'{"duration": 600}\n', b""

        with patch.object(cv, "youtube_import_available", return_value=True), \
                patch.object(cv, "decode_audio_file", AsyncMock(return_value=_tone(25))):
            with patch.object(cv, "_run", _run):
                _wav_bytes, sec = await cv.reference_from_youtube(clip)
            self.assertAlmostEqual(sec, 25, delta=0.1)
            self.assertEqual(calls[0][-2:], ["--", "https://www.youtube.com/watch?v=aqz-KE-bpKQ"])
            self.assertIn("*10.000-40.000", calls[0])
            self.assertIn("ffmpeg:-progress progress.txt", calls[0])

            seen = []

            async def _slow(cmd, timeout, cwd=None):
                await asyncio.sleep(0.03)
                for us in ("N/A", "0", "15000000"):
                    with open(Path(cwd) / "progress.txt", "a") as f:
                        f.write(f"bitrate=1\nout_time_us={us}\nout_time=x\nprogress=continue\n")
                    await asyncio.sleep(0.03)
                return await _run(cmd, timeout, cwd)

            with patch.object(cv, "_run", _slow), patch.object(cv, "_PROGRESS_INTERVAL_SEC", 0.005):
                await cv.reference_from_youtube(clip, lambda *p: seen.append(p))
            self.assertEqual(
                list(dict.fromkeys(seen)),
                [("waiting", None, 1), ("info", None, 1), ("download", 0, 1), ("download", 50, 1), ("convert", None, 1)],
            )

            with patch.object(cv, "_run", AsyncMock(return_value=(0, b'{"duration": 30}', b""))):
                with self.assertRaisesRegex(cv.CustomVoiceError, "動画の長さ（0:30）"):
                    await cv.reference_from_youtube(clip)
            err = b"ERROR: Private video https://rr1.example/videoplayback?sig=abc"
            with patch.object(cv, "_run", AsyncMock(return_value=(1, b"", err))), \
                    self.assertLogs("src.utils.custom_voice", "WARNING") as logs:
                with self.assertRaisesRegex(cv.CustomVoiceError, "公開範囲"):
                    await cv.reference_from_youtube(clip)
            self.assertNotIn("sig=abc", "".join(logs.output))
            self.assertEqual(len(logs.output), 1)  # 取り直しても変わらない失敗は 1 回で終える

            results = [(1, b"", b"ERROR: ffmpeg exited with code 8")]

            async def _flaky(cmd, timeout, cwd=None):
                return results.pop() if results else await _run(cmd, timeout, cwd)

            with patch.object(cv, "_run", _flaky), patch.object(cv.asyncio, "sleep", AsyncMock()), \
                    self.assertLogs("src.utils.custom_voice", "WARNING"):
                seen.clear()
                self.assertAlmostEqual(
                    (await cv.reference_from_youtube(clip, lambda *p: seen.append(p)))[1], 25, delta=0.1
                )
            self.assertEqual([p[2] for p in seen if p[0] == "info"], [1, 2])


class _Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = td.name
        env = patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": "k" * 64})
        env.start()
        self.addCleanup(env.stop)
        self.db = Database(os.path.join(self.dir, "bot.db"))
        await self.db.init_db()
        self.addAsyncCleanup(self.db.close)
        self.cache = CacheManager(
            cache_dir=f"{self.dir}/cache", voicevox_cache_dir=f"{self.dir}/vv", clone_cache_dir=f"{self.dir}/clone"
        )
        self.crypto = VoiceCloneCrypto(data_dir=self.dir)
        await self.db.set_credential(cv.CRED_ENABLED, "1")

    async def _register(self, name="ナレーター", guild_id=GID, listed=True):
        v = await cv.register_custom_voice(
            self.db, self.crypto, self.dir, guild_id=guild_id, name=name, reference_wav=_wav(_tone(6)),
            duration_sec=6.0, created_by=ADMIN, source_type="upload", source_ref="a.wav",
        )
        if listed:
            await self.db.set_custom_voice_listed(v["id"], True)
        return int(v["id"]), f"clone:{v['id']}"

    async def _speaker(self, uid=MEMBER, gid=GID):
        return (await self.db.get_guild_user_settings(gid, uid))["speaker_id"]


class StorageAndPolicyTest(_Base):
    async def test_register_is_encrypted_and_unlisted(self):
        vid, spk = await self._register(listed=False)
        self.assertEqual(await self.db.list_usable_custom_voices(GID), [])
        self.assertIsNone(await authorize_clone_use(self.db, spk, MEMBER, guild_id=GID))
        prof = await self.db.get_voice_clone_profile(vid)
        path = Path(self.dir) / "voice_clone" / f"u{vid}" / prof["reference_rel_path"]
        self.assertNotIn(b"RIFF", path.read_bytes())
        raw = load_encrypted_audio_blob(
            self.crypto, self.dir, vid, self.crypto.unwrap_dek(prof["wrapped_dek"], vid), "reference_audio",
            prof["reference_rel_path"],
        )
        self.assertEqual(raw[:4], b"RIFF")
        # 人のマイボイスとしては数えない・退出者の削除対象にしない
        self.assertEqual((await self.db.get_voice_clone_admin_stats())["total"], 0)
        self.assertEqual(await self.db.list_active_or_collecting_voice_clone_user_ids(), [])

    async def test_usable_only_in_its_guild_while_listed_and_enabled(self):
        vid, spk = await self._register()
        grant = await authorize_clone_use(self.db, spk, MEMBER, guild_id=GID)
        self.assertTrue(grant.is_custom)
        self.assertFalse(grant.is_owner)
        self.assertIsNone(await authorize_clone_use(self.db, spk, MEMBER, guild_id=OTHER_GID))
        self.assertIsNone(await authorize_clone_use(self.db, spk, MEMBER))
        with self.assertRaises(ValueError):
            await self.db.update_user_settings(MEMBER, spk, guild_id=OTHER_GID)

        await self.db.set_credential(cv.CRED_ENABLED, "0")
        self.assertIsNone(await authorize_clone_use(self.db, spk, MEMBER, guild_id=GID))
        self.assertEqual(await self.db.list_usable_custom_voices(GID), [])
        await self.db.set_credential(cv.CRED_ENABLED, "1")

        # 外して載せ直しても、外す前に始まった合成は使わせない
        await self.db.set_custom_voice_listed(vid, False)
        await self.db.set_custom_voice_listed(vid, True)
        self.assertIsNone(await authorize_clone_use(
            self.db, spk, MEMBER, guild_id=GID, expected_epoch=grant.epoch, expected_share_epoch=grant.share_epoch))
        self.assertIsNotNone(await authorize_clone_use(self.db, spk, MEMBER, guild_id=GID))

    async def test_unlist_and_delete_reset_users_and_files(self):
        vid, spk = await self._register()
        other, other_spk = await self._register("別の声")
        await self.db.update_user_settings(MEMBER, spk, guild_id=GID)
        await self.db.update_user_settings(OUTSIDER, other_spk, guild_id=GID)
        self.assertEqual(await self.db.set_custom_voice_listed(vid, False, "nanami"), 1)
        self.assertEqual(await self._speaker(), "nanami")
        self.assertEqual((await self.db.get_user_settings(MEMBER))["speaker_id"], "nanami")

        cached = self.cache.clone_cache_dir / f"u{other}" / "x.wav"
        cached.parent.mkdir(parents=True)
        cached.write_bytes(b"x")
        await cv.delete_custom_voice(self.db, self.cache, self.dir, other, "nanami")
        self.assertEqual(await self._speaker(OUTSIDER), "nanami")
        self.assertFalse(cached.exists())
        self.assertFalse((Path(self.dir) / "voice_clone" / f"u{other}").exists())
        self.assertIsNone(await self.db.get_voice_clone_profile(other))
        self.assertEqual([v["id"] for v in await self.db.list_custom_voices(GID)], [vid])

    async def test_limit_duplicate_and_rollback(self):
        await self._register()
        for name, limit in (("ナレーター", 20), ("別名", 1)):
            with patch.object(cv, "MAX_VOICES_PER_GUILD", limit), self.assertRaises(ValueError):
                await self._register(name)
        self.assertEqual(len(await self.db.list_custom_voices(GID)), 1)
        self.assertEqual(len(list((Path(self.dir) / "voice_clone").iterdir())), 1)
        await self._register(guild_id=OTHER_GID)  # 別サーバーなら同名でもよい

    async def test_emergency_stop_unlists(self):
        _vid, spk = await self._register()
        await self.db.update_user_settings(MEMBER, spk, guild_id=GID)
        await self.db.emergency_disable_all_voice_clone_sharing("nanami")
        self.assertEqual(await self.db.list_usable_custom_voices(GID), [])
        self.assertEqual(await self._speaker(), "nanami")

    async def test_removed_only_when_no_bot_remains(self):
        await self._register()
        await self._register(guild_id=OTHER_GID)
        cog = VCHandlerCog.__new__(VCHandlerCog)
        cog.db, cog.cache_manager, cog.bot_index = self.db, self.cache, 2
        cog.config = SimpleNamespace(default_speaker="nanami", data_dir=self.dir)
        guild = SimpleNamespace(id=GID)
        cog.bot, other = SimpleNamespace(guilds=[]), SimpleNamespace(guilds=[guild])
        cog.bot_pool = SimpleNamespace(bots={1: other, 2: cog.bot})
        await cog.on_guild_remove(guild)
        self.assertEqual(len(await self.db.list_custom_voices(GID)), 1)
        other.guilds = []
        await cog.on_guild_remove(guild)
        self.assertEqual(await self.db.list_custom_voices(GID), [])
        self.assertEqual(len(await self.db.list_custom_voices(OTHER_GID)), 1)


class SpeechTest(_Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.m = TTSManager.__new__(TTSManager)
        self.m.config = SimpleNamespace(
            default_speaker="nanami", db_path=f"{self.dir}/bot.db", data_dir=self.dir, tts_primary="azure",
            voices={"nanami": SimpleNamespace(provider="azure", name="Nanami", id="nanami")},
        )
        self.m.cache_manager, self.m.db = self.cache, self.db
        self.m._record_usage_safe = AsyncMock()
        self.m._get_worker_label_for_provider = lambda provider: "test"
        self.spoken = []

        async def _synth(text, speaker_id, *a, clone_grant=None, **kw):
            self.spoken.append((speaker_id, text, clone_grant))
            return _wav(_tone(0.5)), "voice_clone" if speaker_id.startswith("clone:") else "azure", speaker_id

        self.m._synthesize_single_chunk = _synth

    async def test_members_share_the_generated_audio(self):
        vid, spk = await self._register()

        async def _say(uid, gid=GID):
            return await self.m.get_audio_path(
                user_id=uid, speaker_id=spk, pitch="0%", speed=1.0, text="こんにちは", guild_id=gid)

        first = await _say(MEMBER)
        self.assertEqual(await _say(ADMIN), first)
        self.assertEqual(Path(first).parent.name, f"u{vid}")
        # 共有マイボイスと違い、発言者名の強制読み上げは付かない
        self.assertEqual([(s, t) for s, t, _ in self.spoken], [(spk, "こんにちは")])
        self.assertEqual(self.spoken[0][2].owner_id, vid)

        await _say(MEMBER, OTHER_GID)
        self.assertEqual(self.spoken[-1][0], "nanami")

    async def test_dispatch_has_no_shared_voice_notice(self):
        _vid, spk = await self._register()
        cog = VCHandlerCog.__new__(VCHandlerCog)
        cog.db, cog.tts_manager, cog._playback_loop = self.db, self.m, AsyncMock()
        cog.config = SimpleNamespace(default_speaker="nanami", data_dir=self.dir, voice_clone_timeout_seconds=60)
        state = GuildVCState(GID)
        state.text_channel = MagicMock()
        item = QueueItem(text="こんにちは", user_id=MEMBER, user_name="メンバー", speaker_id=spk, pitch="0%", speed=1.0)
        await cog._dispatch_voice_clone_item(SimpleNamespace(id=GID), state, item)
        await asyncio.gather(*list(state.pending_clone_tasks))
        self.assertEqual(item.speaker_id, spk)
        self.assertTrue(item.pre_synthesized_audio_path)
        self.assertFalse(item.author_prefix)
        state.text_channel.send.assert_not_called()

    async def test_voice_command(self):
        _vid, spk = await self._register()
        await self._register("非公開", listed=False)
        cog = CommandsCog.__new__(CommandsCog)
        cog.db = self.db
        cog.config = SimpleNamespace(voices={}, default_speaker="nanami", default_pitch="0%", default_speed=1.0,
                                     web_dashboard_url="http://localhost")
        choices = await cog.voice_autocomplete(SimpleNamespace(guild_id=GID), "")
        self.assertEqual([c.value for c in choices], [spk])
        self.assertEqual(await cog.voice_autocomplete(SimpleNamespace(guild_id=OTHER_GID), ""), [])


class WebApiTest(_Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.uid, self.sysadmin = ADMIN, False
        w = self.web = WebServer.__new__(WebServer)
        w.db, w.cache_manager = self.db, self.cache
        w.config = SimpleNamespace(db_path=f"{self.dir}/bot.db", data_dir=self.dir, default_speaker="nanami",
                                   default_pitch="0%", voices={})
        audio = Path(self.dir) / "out.wav"
        audio.write_bytes(_wav(_tone(0.2)))
        w.tts_manager = SimpleNamespace(get_audio_path=AsyncMock(return_value=audio), last_synthesis_meta={})
        w._require_auth = lambda request: {"user_id": self.uid}
        guilds = {
            g: SimpleNamespace(id=g, get_member=lambda uid: SimpleNamespace(display_name="管理人") if uid != OUTSIDER else None)
            for g in (GID, OTHER_GID)
        }
        w.bot = SimpleNamespace(get_guild=guilds.get)

        async def _member(guild, uid):
            return guild.get_member(uid)

        async def _perms(request, gid):
            if self.uid == OUTSIDER:
                raise web.HTTPForbidden()
            return guilds[int(gid)], {"is_admin": self.uid == ADMIN, "has_role": True}

        async def _require_admin(request):
            if not self.sysadmin:
                raise web.HTTPForbidden()

        w._get_or_fetch_member, w._get_guild_and_perms, w._require_admin = _member, _perms, _require_admin
        app = web.Application()
        w._register_custom_voice_routes(app.router)
        app.router.add_get("/api/voices", w.api_get_voices)
        app.router.add_post("/api/preview", w.api_preview_audio)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def _call(self, method, path, gid=GID, **kw):
        async with self.client.request(method, f"{path}?guild_id={gid}", **kw) as r:
            return r.status, (await r.json() if r.content_type == "application/json" else await r.read())

    def _form(self, name="声", rights="1", data=b"x", remove_noise="0"):
        f = FormData()
        f.add_field("remove_noise", remove_noise)
        f.add_field("name", name)
        f.add_field("rights_confirmed", rights)
        f.add_field("file", data, filename="a.mp3")
        return f

    async def test_upload_list_and_use(self):
        with patch.object(cv, "reference_from_file", AsyncMock(return_value=(_wav(_tone(6)), 6.0))) as convert:
            status, body = await self._call("POST", "/api/custom_voices", data=self._form(remove_noise="1"))
            self.assertIs(convert.await_args.kwargs["remove_noise"], True)
        self.assertEqual((status, body["voice"]["listed"], body["short"]), (200, False, True))
        self.assertEqual(body["voice"]["source_ref"], "a.mp3")
        self.assertEqual(body["voice"]["created_by_name"], "管理人")
        vid = body["voice"]["id"]
        spk = f"clone:{vid}"

        self.uid = MEMBER
        self.assertEqual((await self._call("GET", "/api/voices"))[1]["voices"], [])
        self.uid = ADMIN
        self.assertEqual((await self._call("POST", f"/api/custom_voices/{vid}/preview"))[0], 200)
        self.assertEqual(self.web.tts_manager.get_audio_path.call_args.kwargs["user_id"], int(vid))
        await self._call("PUT", f"/api/custom_voices/{vid}", json={"listed": True, "tension": "calm"})

        self.uid = MEMBER
        voices = (await self._call("GET", "/api/voices"))[1]["voices"]
        self.assertEqual([v["id"] for v in voices], [spk])
        self.assertEqual((await self._call("GET", "/api/voices", gid=OTHER_GID))[1]["voices"], [])
        preview = {"text": "こんにちは！これはテスト読み上げです。", "speaker_id": spk, "guild_id": str(GID)}
        self.assertEqual((await self._call("POST", "/api/preview", json=preview))[0], 200)
        self.assertEqual((await self._call("POST", "/api/preview", json={**preview, "text": "自由な文"}))[0], 400)
        self.assertEqual((await self._call("POST", "/api/preview", json={**preview, "guild_id": OTHER_GID}))[0], 403)

        # サーバーにいない人には見せず、試聴もさせない
        self.uid = OUTSIDER
        self.assertEqual((await self._call("GET", "/api/voices"))[1]["voices"], [])
        self.assertEqual((await self._call("POST", "/api/preview", json=preview))[0], 403)

    async def test_shared_voice_shows_owner_name_and_preview(self):
        owner = ADMIN
        dek = self.crypto.generate_user_dek()
        await self.db.upsert_voice_clone_consent(owner, "v1", self.crypto.wrap_dek(dek, owner))
        await self.db.update_voice_clone_profile_state(owner, status="active", reference_rel_path="r.enc")
        await self.db.set_voice_clone_share_config(owner, GID, "guild_allowlist", [MEMBER, OUTSIDER])
        _vid, custom_spk = await self._register()
        spk = f"clone:{owner}"
        preview = {"text": "こんにちは！これはテスト読み上げです。", "speaker_id": spk, "guild_id": str(GID)}

        self.uid = MEMBER
        voices = (await self._call("GET", "/api/voices"))[1]["voices"]
        self.assertEqual([v["id"] for v in voices], [custom_spk, spk])
        self.assertEqual(voices[1]["name"], "管理人さんの声 (共有・合成音声)")
        self.assertEqual((await self._call("POST", "/api/preview", json=preview))[0], 200)
        # 持ち主の試聴と同じ音声を使い、共有の利用回数には数えない
        self.assertEqual(self.web.tts_manager.get_audio_path.call_args.kwargs["user_id"], owner)
        self.assertEqual(await self.db.list_voice_clone_usage_audit(owner), [])
        self.assertEqual((await self._call("POST", "/api/preview", json={**preview, "text": "自由な文"}))[0], 400)
        self.assertEqual((await self._call("POST", "/api/preview", json={**preview, "guild_id": OTHER_GID}))[0], 403)

        # 許可されていても、サーバーにいない人には名前も声も出さない
        self.uid = OUTSIDER
        self.assertEqual((await self._call("GET", "/api/voices"))[1]["voices"], [])
        self.assertEqual((await self._call("POST", "/api/preview", json=preview))[0], 403)

        # 共有をやめると、すぐに試聴できなくなる
        self.uid = MEMBER
        await self.db.set_voice_clone_share_config(owner, GID, "private", [])
        self.assertEqual((await self._call("POST", "/api/preview", json=preview))[0], 403)

    async def test_only_admins_of_the_guild_can_manage(self):
        vid, _spk = await self._register()
        requests = (
            ("GET", "/api/custom_voices", {}),
            ("POST", "/api/custom_voices", {"data": self._form()}),
            ("POST", "/api/custom_voices/youtube", {"json": {}}),
            ("PUT", f"/api/custom_voices/{vid}", {"json": {"listed": False}}),
            ("DELETE", f"/api/custom_voices/{vid}", {}),
            ("POST", f"/api/custom_voices/{vid}/preview", {}),
            ("POST", f"/api/custom_voices/{vid}/copy", {"json": {"target_guild_id": str(OTHER_GID), "rights_confirmed": True}}),
        )
        for self.uid in (MEMBER, OUTSIDER):
            for method, path, kw in requests:
                self.assertEqual((await self._call(method, path, **kw))[0], 403, (method, path))
                if "data" in kw:
                    kw["data"] = self._form()
        # 別サーバーの管理者としては操作できない
        self.uid = ADMIN
        for method, path, kw in requests[3:]:
            self.assertEqual((await self._call(method, path, gid=OTHER_GID, **kw))[0], 404, (method, path))
        self.assertTrue((await self.db.get_custom_voice(vid))["listed"])

    async def test_copy_to_another_guild(self):
        vid, _spk = await self._register()
        await self.db.update_voice_clone_profile_state(vid, tension="calm")
        url = f"/api/custom_voices/{vid}/copy"
        body = {"target_guild_id": str(OTHER_GID), "rights_confirmed": True}
        status, res = await self._call("POST", url, json=body)
        self.assertEqual(status, 200)
        copied = res["voice"]
        self.assertEqual((copied["name"], copied["listed"], copied["tension"]), ("ナレーター", True, "calm"))
        new_id = int(copied["id"])
        self.assertTrue(await self.db.is_custom_voice_usable(new_id, OTHER_GID))
        self.assertFalse(await self.db.is_custom_voice_usable(new_id, GID))

        # 鍵とファイルは別で、中身は同じ
        src, dst = [await self.db.get_voice_clone_profile(i) for i in (vid, new_id)]
        self.assertNotEqual(src["wrapped_dek"], dst["wrapped_dek"])
        self.assertEqual(src["reference_sha256"], dst["reference_sha256"])
        # 元を消してもコピーは残る
        self.assertEqual((await self._call("DELETE", f"/api/custom_voices/{vid}"))[0], 200)
        wav = load_encrypted_audio_blob(
            self.crypto, self.dir, new_id, self.crypto.unwrap_dek(dst["wrapped_dek"], new_id),
            "reference_audio", dst["reference_rel_path"],
        )
        self.assertEqual(wav, _wav(_tone(6)))
        self.assertTrue(await self.db.is_custom_voice_usable(new_id, OTHER_GID))

    async def test_copy_keeps_unlisted_and_accepts_a_new_name(self):
        vid, _spk = await self._register(listed=False)
        await self._register(guild_id=OTHER_GID)
        url = f"/api/custom_voices/{vid}/copy"
        body = {"target_guild_id": str(OTHER_GID), "rights_confirmed": True}
        status, res = await self._call("POST", url, json=body)
        self.assertEqual(status, 400)
        self.assertIn("同じ名前", res["error"])
        res = (await self._call("POST", url, json={**body, "name": " 別名 "}))[1]
        self.assertEqual((res["voice"]["name"], res["voice"]["listed"]), ("別名", False))

    async def test_copy_is_rejected(self):
        vid, _spk = await self._register()
        url = f"/api/custom_voices/{vid}/copy"
        ok = {"target_guild_id": str(OTHER_GID), "rights_confirmed": True}
        for change in ({"target_guild_id": ""}, {"target_guild_id": "x"}, {"target_guild_id": "-1"}, {"target_guild_id": "0"},
                       {"target_guild_id": None}, {"target_guild_id": str(GID)}, {"rights_confirmed": "yes"}):
            self.assertEqual((await self._call("POST", url, json={**ok, **change}))[0], 400, change)
        self.assertEqual((await self._call("POST", url, gid=OTHER_GID, json={**ok, "target_guild_id": str(GID)}))[0], 404)

        # コピー先の管理者でなければ断る
        allowed = self.web._get_guild_and_perms

        async def _admin_of_source_only(request, gid):
            guild, perms = await allowed(request, gid)
            return guild, {**perms, "is_admin": int(gid) == GID}

        with patch.object(self.web, "_get_guild_and_perms", _admin_of_source_only):
            self.assertEqual((await self._call("POST", url, json=ok))[0], 403)
        with patch.object(cv, "MAX_VOICES_PER_GUILD", 0):
            self.assertEqual((await self._call("POST", url, json=ok))[0], 400)
        next(Path(self.dir).rglob("custom_reference.wav.enc")).unlink()
        self.assertEqual((await self._call("POST", url, json=ok))[0], 400)
        await self.db.set_credential(cv.CRED_ENABLED, "")
        self.assertEqual((await self._call("POST", url, json=ok))[0], 400)
        self.assertEqual(await self.db.list_custom_voices(OTHER_GID), [])

    async def test_upload_is_rejected_before_conversion(self):
        await self._register("使用中")
        convert = AsyncMock()
        with patch.object(cv, "reference_from_file", convert):
            for form in (self._form(rights="0"), self._form(name=" "), self._form(name="使用中")):
                self.assertEqual((await self._call("POST", "/api/custom_voices", data=form))[0], 400)
            with patch.object(cv, "MAX_UPLOAD_BYTES", 10):
                self.assertEqual((await self._call("POST", "/api/custom_voices", data=self._form(data=b"x" * 11)))[0], 400)
            await self.db.set_credential(cv.CRED_ENABLED, "0")
            self.assertEqual((await self._call("POST", "/api/custom_voices", data=self._form()))[0], 400)
        convert.assert_not_awaited()

    async def test_youtube_needs_its_own_switch(self):
        body = {"name": "声", "rights_confirmed": True, "url": "https://youtu.be/aqz-KE-bpKQ", "start": "10", "end": "0:40"}
        with patch.object(cv, "youtube_import_available", return_value=True), \
                patch.object(cv, "reference_from_youtube", AsyncMock(return_value=(_wav(_tone(25)), 25.0))) as fetch:
            self.assertEqual((await self._call("POST", "/api/custom_voices/youtube", json=body))[0], 400)
            self.sysadmin = True
            await self._call("POST", "/api/admin/custom_voice/config", json={"youtube_enabled": True})
            for bad in ({"end": "25"}, {"rights_confirmed": "yes"}, {"url": "https://example.com/"}):
                self.assertEqual((await self._call("POST", "/api/custom_voices/youtube", json={**body, **bad}))[0], 400)
            fetch.assert_not_awaited()
            status, res = await self._call("POST", "/api/custom_voices/youtube", json=body)
        self.assertEqual((status, res["short"]), (200, False))
        self.assertIs(fetch.await_args.kwargs["remove_noise"], False)
        self.assertEqual(res["voice"]["source_ref"], "https://www.youtube.com/watch?v=aqz-KE-bpKQ (0:10-0:40)")

    async def test_youtube_progress_is_visible_only_to_the_importer(self):
        await self.db.set_credential(cv.CRED_YOUTUBE_ENABLED, "1")
        body = {"name": "声", "rights_confirmed": True, "url": "https://youtu.be/aqz-KE-bpKQ", "start": "10", "end": "40",
                "progress_id": "1234567890-abc"}
        url = "/api/custom_voices/youtube/progress"
        seen = []

        async def _progress():
            async with self.client.get(url, params={"id": body["progress_id"]}) as r:
                return await r.json()

        async def _fetch(clip, report, remove_noise):
            report("download", 40, 2)
            seen.append(await _progress())
            self.uid = MEMBER
            seen.append(await _progress())
            self.uid = ADMIN
            raise cv.CustomVoiceError("失敗")

        with patch.object(cv, "youtube_import_available", return_value=True), \
                patch.object(cv, "reference_from_youtube", _fetch):
            self.assertEqual((await self._call("POST", "/api/custom_voices/youtube", json=body))[0], 400)
        self.assertEqual(seen, [{"stage": "download", "percent": 40, "attempt": 2}, {}])
        self.assertEqual(await _progress(), {})  # 終わったら残さない

    async def test_feature_is_off_by_default_and_switched_by_bot_admin(self):
        await self.db.set_credential(cv.CRED_ENABLED, "")
        self.assertFalse((await self._call("GET", "/api/custom_voices"))[1]["enabled"])
        self.assertEqual((await self._call("POST", "/api/admin/custom_voice/config", json={"enabled": True}))[0], 403)
        self.sysadmin = True
        self.assertTrue((await self._call("POST", "/api/admin/custom_voice/config", json={"enabled": True}))[1]["enabled"])
        self.assertTrue((await self._call("GET", "/api/custom_voices"))[1]["enabled"])

    async def test_rename_and_invalid_updates(self):
        vid, _spk = await self._register()
        await self._register("使用中")
        url = f"/api/custom_voices/{vid}"
        self.assertEqual((await self._call("PUT", url, json={"name": "使用中"}))[0], 400)
        self.assertEqual((await self._call("PUT", url, json={"tension": "x"}))[0], 400)
        self.assertEqual((await self._call("PUT", url, json={"listed": "yes"}))[0], 400)
        self.assertEqual((await self._call("PUT", url, json={"name": "新しい名前"}))[1]["voice"]["name"], "新しい名前")
        self.assertEqual((await self._call("PUT", "/api/custom_voices/abc", json={}))[0], 404)


if __name__ == "__main__":
    unittest.main()
