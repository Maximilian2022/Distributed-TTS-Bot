import asyncio
import io
import json
import os
import shutil
import sqlite3
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web

from src.cache_manager import CacheManager
from src.cogs.vc_handler import GuildVCState, QueueItem, VCHandlerCog
from src.config import AppConfig, VoiceConfig
from src.database import Database
from src.tts.manager import TTSManager
from src.utils.voice_clone_crypto import (
    CLONE_PROVIDER,
    VoiceCloneCrypto,
    VoiceCloneCryptoError,
    is_clone_owner,
    is_clone_speaker_id,
    make_clone_speaker_id,
    parse_clone_owner_id,
    resolve_user_storage_dir,
    validate_user_relative_file,
)
from src.utils.voice_clone_storage import (
    load_encrypted_audio_blob,
    purge_user_voice_clone_all,
    save_encrypted_audio_blob,
)
from src.web.server import WebServer


def _make_valid_wav_bytes(freq_amp: int = 1200, frames: int = 4800) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        samples = [freq_amp if (i % 40) < 20 else -freq_amp for i in range(frames)]
        wf.writeframes(struct.pack("<" + "h" * len(samples), *samples))
    return buf.getvalue()


class TestVoiceCloneCrypto(unittest.TestCase):
    def test_namespace_helpers(self):
        self.assertTrue(is_clone_speaker_id("clone:12345"))
        self.assertTrue(is_clone_speaker_id("CLONE:99"))
        self.assertFalse(is_clone_speaker_id("nanami"))
        self.assertEqual(parse_clone_owner_id("clone:12345"), 12345)
        self.assertIsNone(parse_clone_owner_id("clone:0"))
        self.assertIsNone(parse_clone_owner_id("clone:-1"))
        self.assertIsNone(parse_clone_owner_id("clone:123abc"))
        self.assertIsNone(parse_clone_owner_id("clone: 123"))
        self.assertTrue(is_clone_owner("clone:42", 42))
        self.assertTrue(is_clone_owner("clone:42", "42"))
        self.assertFalse(is_clone_owner("clone:42", 43))
        self.assertFalse(is_clone_owner("clone:42", 0))
        self.assertFalse(is_clone_owner("clone:42", True))
        self.assertEqual(make_clone_speaker_id(777), "clone:777")

    def test_disabled_without_valid_kek_and_no_hardcoded_fallback(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(VoiceCloneCrypto().is_enabled())
            with self.assertRaises(VoiceCloneCryptoError):
                VoiceCloneCrypto().wrap_dek(os.urandom(32), 1)
        self.assertFalse(VoiceCloneCrypto("").is_enabled())
        self.assertFalse(VoiceCloneCrypto("short_key_less_than_32").is_enabled())

    def test_dek_wrap_blob_and_embedding_roundtrip_and_aad(self):
        kek_hex = "ab" * 32
        crypto = VoiceCloneCrypto(kek_hex)
        self.assertTrue(crypto.is_enabled())

        dek = crypto.generate_user_dek()
        wrapped = crypto.wrap_dek(dek, 1001)
        self.assertTrue(wrapped.startswith("vcdek:v1:"))
        self.assertEqual(crypto.unwrap_dek(wrapped, 1001), dek)

        # 別ユーザー ID では AAD 不一致で復号不可
        with self.assertRaises(VoiceCloneCryptoError):
            crypto.unwrap_dek(wrapped, 1002)

        # 音声バイナリ暗号化・復号と別ユーザー / 別 purpose 拒否
        raw = b"secret-audio-bytes-123"
        blob = crypto.encrypt_user_blob(raw, dek, 1001, purpose="reference_audio")
        self.assertNotIn(raw, blob)
        self.assertEqual(crypto.decrypt_user_blob(blob, dek, 1001, purpose="reference_audio"), raw)
        with self.assertRaises(VoiceCloneCryptoError):
            crypto.decrypt_user_blob(blob, dek, 1002, purpose="reference_audio")
        with self.assertRaises(VoiceCloneCryptoError):
            crypto.decrypt_user_blob(blob, dek, 1001, purpose="sample_audio")

        # ECAPA 埋め込み暗号化・復号
        vec = [0.1, -0.25, 0.75, 0.5]
        enc_vec = crypto.encrypt_embedding(vec, dek, 1001)
        self.assertTrue(enc_vec.startswith("vcemb:v1:"))
        self.assertEqual(crypto.decrypt_embedding(enc_vec, dek, 1001), vec)
        with self.assertRaises(VoiceCloneCryptoError):
            crypto.decrypt_embedding(enc_vec, dek, 1002)

    def test_path_boundary_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = resolve_user_storage_dir(tmp, 123)
            self.assertTrue(str(p).endswith(os.path.join("voice_clone", "u123")))
            ok = validate_user_relative_file(tmp, 123, "ref.enc")
            self.assertTrue(str(ok).startswith(str(p) + os.sep))
            for bad in ("../u999/ref.enc", "/etc/passwd", "sub\\file.enc", "a/../../b", "bad\x00.enc"):
                with self.assertRaises(ValueError):
                    validate_user_relative_file(tmp, 123, bad)


class TestVoiceClonePhaseAAsync(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="vc_phase_a_")
        self.data_dir = os.path.join(self.tmpdir, "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self.db_path = os.path.join(self.data_dir, "bot.db")
        self.db = Database(self.db_path)
        await self.db.init_db()

        self.cache_dir = os.path.join(self.tmpdir, "cache")
        self.vv_cache_dir = os.path.join(self.tmpdir, "cache_voicevox")
        self.clone_cache_dir = os.path.join(self.tmpdir, "cache_voice_clone")
        self.cache = CacheManager(
            cache_dir=self.cache_dir,
            voicevox_cache_dir=self.vv_cache_dir,
            clone_cache_dir=self.clone_cache_dir,
        )
        self.cache.set_database(self.db)

        self.config = AppConfig(
            db_path=self.db_path,
            cache_dir=self.cache_dir,
            voicevox_cache_dir=self.vv_cache_dir,
            default_speaker="nanami",
            voices={
                "nanami": VoiceConfig(
                    id="nanami",
                    name="Nanami",
                    gender="female",
                    description="default",
                    provider="azure",
                    azure_voice="ja-JP-NanamiNeural",
                )
            },
        )
        self.kek = "cd" * 32
        self.crypto = VoiceCloneCrypto(self.kek)

    async def asyncTearDown(self):
        if hasattr(self.db, "close"):
            await self.db.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    async def _activate_user(self, user_id: int) -> tuple[bytes, int]:
        dek = self.crypto.generate_user_dek()
        wrapped = self.crypto.wrap_dek(dek, user_id)
        await self.db.upsert_voice_clone_consent(user_id, "v1", wrapped, auto_collect_enabled=True)
        rel = save_encrypted_audio_blob(
            self.crypto, self.data_dir, user_id, dek, "reference_audio", "ref.wav.enc", _make_valid_wav_bytes()
        )
        emb = self.crypto.encrypt_embedding([0.1, 0.2, 0.3], dek, user_id)
        prof = await self.db.update_voice_clone_profile_state(
            user_id,
            status="active",
            reference_rel_path=rel,
            reference_sha256="deadbeef",
            embedding_enc=emb,
            session_match_count=2,
            last_session_id="sess-2",
        )
        await self.db.add_voice_clone_sample(user_id, 100, "sess-1", "s1.enc", duration_sec=3.2, status="approved")
        return dek, int(prof["epoch"])

    async def test_db_owner_enforcement_and_revoke_epoch(self):
        owner, other = 1111, 2222
        await self._activate_user(owner)

        # 本人は保存可能
        res = await self.db.update_user_settings(owner, f"clone:{owner}")
        self.assertEqual(res["speaker_id"], f"clone:{owner}")
        res_g = await self.db.update_guild_user_settings(100, owner, f"clone:{owner}")
        self.assertEqual(res_g["speaker_id"], f"clone:{owner}")

        # 他人の clone: は全経路で ValueError 拒否
        with self.assertRaises(ValueError):
            await self.db.update_user_settings(other, f"clone:{owner}")
        with self.assertRaises(ValueError):
            await self.db.update_guild_user_settings(100, other, f"clone:{owner}")

        # 不正に他人 clone が入っていた DB レコードの sync も拒否
        async with self.db.get_connection() as conn:
            await conn.execute(
                "INSERT OR REPLACE INTO guild_user_settings (guild_id, user_id, speaker_id) VALUES (?, ?, ?)",
                (100, other, f"clone:{owner}"),
            )
            await conn.commit()
        with self.assertRaises(ValueError):
            await self.db.sync_guild_user_settings(other, 100, 200)

        # revoke & purge は DEK 破棄・epoch インクリメント・サンプル削除・話者リセットを冪等実行
        ok_before, ep_before = await self.db.is_voice_clone_active_for_epoch(owner)
        self.assertTrue(ok_before)
        purge_res = await purge_user_voice_clone_all(self.db, self.cache, self.data_dir, owner, fallback_speaker="nanami")
        self.assertTrue(purge_res["storage_removed"])
        ok_after, ep_after = await self.db.is_voice_clone_active_for_epoch(owner, expected_epoch=ep_before)
        self.assertFalse(ok_after)
        self.assertGreater(ep_after, ep_before)

        prof = await self.db.get_voice_clone_profile(owner)
        self.assertEqual(prof["status"], "revoked")
        self.assertEqual(prof["wrapped_dek"], "")
        self.assertEqual(prof["embedding_enc"], "")
        self.assertEqual(await self.db.list_voice_clone_samples(owner), [])
        u_set = await self.db.get_user_settings(owner)
        self.assertEqual(u_set["speaker_id"], "nanami")

    async def test_cache_complete_isolation_and_no_cross_dir_or_l1_or_metadata(self):
        owner, other = 3333, 4444
        wav = _make_valid_wav_bytes()

        with self.assertRaises(PermissionError):
            CacheManager.generate_cache_key(f"clone:{owner}", "0%", 1.0, "テスト", user_id=other)
        with self.assertRaises(PermissionError):
            CacheManager.generate_cache_key(f"clone:{owner}", "0%", 1.0, "テスト", user_id=None)

        key = CacheManager.generate_cache_key(f"clone:{owner}", "0%", 1.0, "こんにちは", user_id=owner)
        self.assertTrue(key.startswith(f"u{owner}/"))

        saved = await self.cache.save(
            key, wav, provider=CLONE_PROVIDER, text="こんにちは", speaker_id=f"clone:{owner}", speaker_name="マイボイス"
        )
        self.assertTrue(str(saved).startswith(str(Path(self.clone_cache_dir).resolve()) + os.sep))
        self.assertNotIn(key, self.cache.l1_cache)
        self.assertIsNotNone(await self.cache.get_bytes(key, provider=CLONE_PROVIDER))
        self.assertNotIn(key, self.cache.l1_cache)

        # DB cache_metadata に登録されていないこと
        async with self.db.get_connection() as conn:
            async with conn.execute("SELECT COUNT(*) FROM cache_metadata WHERE cache_key = ?", (key,)) as cur:
                self.assertEqual((await cur.fetchone())[0], 0)

        # alt_dir 横断探索禁止 (両方向)
        normal_key = CacheManager.generate_cache_key("nanami", "0%", 1.0, "通常文", user_id=owner)
        await self.cache.save(normal_key, wav, provider="azure", text="通常文", speaker_id="nanami")
        self.assertFalse(await self.cache.exists(normal_key, provider=CLONE_PROVIDER))
        self.assertFalse(await self.cache.exists(key, provider="azure"))

        # ユーザー単位の完全削除
        removed = await self.cache.purge_clone_user(owner)
        self.assertEqual(removed, 1)
        self.assertFalse(await self.cache.exists(key, provider=CLONE_PROVIDER))

    async def test_tts_manager_owner_guard_epoch_and_fallback(self):
        owner, other = 5555, 6666
        await self._activate_user(owner)

        tts = TTSManager(config=self.config, cache_manager=self.cache, database=self.db)
        # 他人・未指定の _get_voice_config は既定話者へ安全フォールバック
        self.assertEqual(tts._get_voice_config(f"clone:{owner}", user_id=other).provider, "azure")
        self.assertEqual(tts._get_voice_config(f"clone:{owner}").provider, "azure")
        self.assertEqual(tts._get_voice_config(f"clone:{owner}", user_id=owner).provider, CLONE_PROVIDER)

        # warmup_speaker は clone をスキップ
        tts.voicevox_pool = MagicMock()
        await tts.warmup_speaker(f"clone:{owner}")
        tts.voicevox_pool.get_nodes.assert_not_called()

        # Phase A ではエンジン未接続なので安全に既定話者へフォールバックして音声返却
        fake_wav = _make_valid_wav_bytes()
        with patch.object(tts.azure_client, "is_available", return_value=True), \
             patch.object(tts.azure_client, "synthesize", new=AsyncMock(return_value=fake_wav)):
            out_path = await tts.get_audio_path(
                user_id=owner,
                speaker_id=f"clone:{owner}",
                pitch="0%",
                speed=1.0,
                text="こんにちは",
            )
            self.assertTrue(out_path.exists())
            # clone 専用キャッシュへは混入せず、フォールバック側へ保存されていること
            clone_files = list(Path(self.clone_cache_dir).rglob("*.wav"))
            self.assertEqual(clone_files, [])

    async def test_web_server_ha_exclusions_and_auth_guards(self):
        owner, other = 7777, 8888
        await self._activate_user(owner)

        # HA 除外テーブル確認
        for tbl in ("voice_clone_profiles", "voice_clone_samples", "voice_clone_reports"):
            self.assertIn(tbl, WebServer._HA_SNAPSHOT_EXCLUDED_TABLES)

        fake_tts = MagicMock()
        fake_tts.get_audio_path = AsyncMock(return_value=Path(self.tmpdir) / "dummy.wav")
        (Path(self.tmpdir) / "dummy.wav").write_bytes(_make_valid_wav_bytes())

        ws = object.__new__(WebServer)
        ws.config = self.config
        ws.db = self.db
        ws.cache_manager = self.cache
        ws.tts_manager = fake_tts
        ws._trigger_member_name_precache = MagicMock()
        ws._require_auth = lambda req: req["_user"]
        ws._is_ha_authorized = AsyncMock(return_value=(True, "ok"))

        def _req(user_id: int, body: dict):
            r = MagicMock(spec=web.Request)
            r.__getitem__.side_effect = lambda k: {"user_id": user_id} if k == "_user" else None
            r.query = {}
            r.json = AsyncMock(return_value=body)
            return r

        with patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": self.kek}):
            # 1. 他人による api_update_voice は 403
            resp = await ws.api_update_voice(_req(other, {"speaker_id": f"clone:{owner}"}))
            self.assertEqual(resp.status, 403)

            # 2. 本人による api_update_voice は 200
            resp_ok = await ws.api_update_voice(_req(owner, {"speaker_id": f"clone:{owner}", "speed": 1.0}))
            self.assertEqual(resp_ok.status, 200)

            # 3. 他人による api_preview_audio は 403
            resp_prev_other = await ws.api_preview_audio(_req(other, {"speaker_id": f"clone:{owner}", "text": "おはよう、今日もよろしくね。"}))
            self.assertEqual(resp_prev_other.status, 403)

            # 4. 本人でも allow-list 外の任意テキストは 400
            resp_prev_bad = await ws.api_preview_audio(_req(owner, {"speaker_id": f"clone:{owner}", "text": "任意の悪用テキスト"}))
            self.assertEqual(resp_prev_bad.status, 400)

            # 5. 本人かつ定型文は許可され user_id=owner が渡される
            resp_prev_ok = await ws.api_preview_audio(_req(owner, {"speaker_id": f"clone:{owner}", "text": "おはよう、今日もよろしくね。"}))
            self.assertEqual(resp_prev_ok.status, 200)
            self.assertEqual(fake_tts.get_audio_path.call_args.kwargs["user_id"], owner)

            # 6. api_get_voices は本人のみ自分のクローンを含み、他人には見せない
            voices_owner = json.loads((await ws.api_get_voices(_req(owner, {}))).body)
            voices_other = json.loads((await ws.api_get_voices(_req(other, {}))).body)
            self.assertTrue(any(v["id"] == f"clone:{owner}" for v in voices_owner["voices"]))
            self.assertFalse(any(v["id"] == f"clone:{owner}" for v in voices_other["voices"]))

        # VOICE_CLONE_DATA_KEY 未設定時は本人でも 400 (安全側無効)
        with patch.dict(os.environ, {}, clear=True):
            resp_off = await ws.api_update_voice(_req(owner, {"speaker_id": f"clone:{owner}"}))
            self.assertEqual(resp_off.status, 400)

    async def test_queue_item_state_cancel_and_webhook_and_member_remove(self):
        # QueueItem 永続化除外
        qi = QueueItem(
            text="hi",
            user_id=10,
            user_name="u",
            speaker_id="clone:10",
            pitch="0%",
            speed=1.0,
            pre_synthesized_audio_path="/tmp/secret.wav",
            clone_profile_epoch=3,
        )
        d = qi.to_dict()
        self.assertNotIn("pre_synthesized_audio_path", d)
        self.assertNotIn("clone_profile_epoch", d)
        restored = QueueItem.from_dict({**d, "pre_synthesized_audio_path": "/tmp/x", "clone_profile_epoch": 9})
        self.assertIsNone(restored.pre_synthesized_audio_path)
        self.assertIsNone(restored.clone_profile_epoch)

        # GuildVCState.clear() が pending_clone_tasks を cancel し queue_epoch を進める
        st = GuildVCState(1)
        ep0 = st.queue_epoch

        async def _sleeper():
            await asyncio.sleep(60)

        t = asyncio.create_task(_sleeper())
        st.pending_clone_tasks.add(t)
        st.clear()
        await asyncio.sleep(0)
        self.assertTrue(t.cancelled())
        self.assertGreater(st.queue_epoch, ep0)
        self.assertEqual(len(st.pending_clone_tasks), 0)

        # restore_pending_queue が clone: 話者を既定話者へリセット
        owner = 9991
        await self._activate_user(owner)
        await self.db.save_pending_queue(500, 1, [json.dumps(QueueItem(
            text="restored", user_id=owner, user_name="u", speaker_id=f"clone:{owner}", pitch="0%", speed=1.0
        ).to_dict())])
        cog = object.__new__(VCHandlerCog)
        cog.config = self.config
        cog.db = self.db
        cog.cache_manager = self.cache
        cog.bot_index = 1
        cog.bot_pool = None
        cog.guild_states = {500: GuildVCState(500)}
        cog._prefetch_audio = AsyncMock(return_value=None)
        await cog.restore_pending_queue(500, cog.guild_states[500])
        items = cog.guild_states[500].queue.get_items()
        self.assertEqual(items[0].speaker_id, "nanami")

        # on_member_remove: 共有ギルドが残っていれば当該ギルド設定のみ解除し、プロファイルは維持
        await self.db.update_guild_user_settings(500, owner, f"clone:{owner}")
        await self.db.update_guild_user_settings(600, owner, f"clone:{owner}")
        g_other = SimpleNamespace(id=600, get_member=lambda uid: object() if uid == owner else None)
        cog.bot = SimpleNamespace(guilds=[g_other])
        await cog.on_member_remove(SimpleNamespace(bot=False, id=owner, guild=SimpleNamespace(id=500)))
        self.assertEqual((await self.db.get_guild_user_settings(500, owner))["speaker_id"], "nanami")
        self.assertEqual((await self.db.get_guild_user_settings(600, owner))["speaker_id"], f"clone:{owner}")
        self.assertEqual((await self.db.get_voice_clone_profile(owner))["status"], "active")

        # 共有ギルドが 0 になれば完全削除
        cog.bot = SimpleNamespace(guilds=[])
        await cog.on_member_remove(SimpleNamespace(bot=False, id=owner, guild=SimpleNamespace(id=600)))
        self.assertEqual((await self.db.get_voice_clone_profile(owner))["status"], "revoked")
        self.assertFalse(resolve_user_storage_dir(self.data_dir, owner).exists())

        # on_guild_remove も共有ギルド 0 ユーザーを冪等削除
        owner2 = 9992
        await self._activate_user(owner2)
        cog.bot = SimpleNamespace(guilds=[])
        await cog.on_guild_remove(SimpleNamespace(id=700))
        self.assertEqual((await self.db.get_voice_clone_profile(owner2))["status"], "revoked")

        # enqueue_webhook_message で clone: が拒否され既定話者へ落とされること
        cog.text_cleaner = MagicMock()
        cog.text_cleaner.clean.return_value = "テスト通知"
        cog._share_chunks_for_prefetch = AsyncMock()
        cog._prefetch_chunks = AsyncMock()
        cog._playback_loop = AsyncMock()
        fake_vc = SimpleNamespace(is_connected=lambda: True, is_playing=lambda: False, stop=lambda: None)
        fake_guild = SimpleNamespace(id=800, name="g800", voice_client=fake_vc)
        cog.guild_states[800] = GuildVCState(800)
        res_wh = await cog.enqueue_webhook_message(fake_guild, "テスト通知", speaker_id=f"clone:{owner}", source_name="CI")
        self.assertEqual(res_wh, "queued")
        wh_items = cog.guild_states[800].queue.get_items()
        self.assertEqual(wh_items[0].speaker_id, "nanami")
        if cog.guild_states[800].play_task:
            cog.guild_states[800].play_task.cancel()

    async def test_storage_encrypt_decrypt_helper(self):
        uid = 123456
        dek = self.crypto.generate_user_dek()
        raw = _make_valid_wav_bytes()
        rel = save_encrypted_audio_blob(self.crypto, self.data_dir, uid, dek, "reference_audio", "sample.enc", raw)
        loaded = load_encrypted_audio_blob(self.crypto, self.data_dir, uid, dek, "reference_audio", rel)
        self.assertEqual(loaded, raw)
        # 物理ファイル上に生 WAV ヘッダが出ていないこと
        disk_bytes = (resolve_user_storage_dir(self.data_dir, uid) / rel).read_bytes()
        self.assertFalse(disk_bytes.startswith(b"RIFF"))
