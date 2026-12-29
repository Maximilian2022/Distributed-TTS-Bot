"""Phase 2 (共有許可 U1-A / U2-折衷 / キャッシュ隔離 / 即時停止 / 緊急停止 / HA 除外) テスト。"""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

from src.cache_manager import CacheManager
from src.database import Database
from src.utils.voice_clone_crypto import VoiceCloneCrypto
from src.utils.voice_clone_policy import authorize_clone_use
from src.web.server import WebServer


class TestPhase2Sharing(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "bot.db")
        self.db = Database(self.db_path)
        await self.db.init_db()
        self.cache = CacheManager(
            cache_dir=os.path.join(self.tmpdir.name, "cache"),
            voicevox_cache_dir=os.path.join(self.tmpdir.name, "cache_vv"),
            clone_cache_dir=os.path.join(self.tmpdir.name, "cache_clone"),
        )
        self.kek = "c" * 64
        self._env_patch = patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": self.kek})
        self._env_patch.start()
        self.crypto = VoiceCloneCrypto(data_dir=self.tmpdir.name)

    async def asyncTearDown(self):
        self._env_patch.stop()
        await self.db.close()
        self.tmpdir.cleanup()

    async def _create_active_owner(self, owner_id: int) -> None:
        dek = self.crypto.generate_user_dek()
        await self.db.upsert_voice_clone_consent(owner_id, "2026-12-v1", self.crypto.wrap_dek(dek, owner_id), auto_collect_enabled=True)
        await self.db.update_voice_clone_profile_state(
            owner_id,
            status="active",
            reference_rel_path="ref.wav.enc",
            reference_sha256="deadbeef",
        )

    async def test_u2_compromise_policy_and_instant_revoke(self):
        owner, grantee, stranger, gid = 50001, 50002, 50003, 9001
        await self._create_active_owner(owner)

        # 既定は本人限定 (private)
        self.assertIsNotNone(await authorize_clone_use(self.db, f"clone:{owner}", owner, guild_id=gid))
        self.assertIsNone(await authorize_clone_use(self.db, f"clone:{owner}", grantee, guild_id=gid))

        # U2 折衷: allowlist はギルド既定 ON のためそのまま許可できる
        res = await self.db.set_voice_clone_share_config(owner, gid, "guild_allowlist", [grantee])
        self.assertEqual(res["share_mode"], "guild_allowlist")
        grant = await authorize_clone_use(self.db, f"clone:{owner}", grantee, guild_id=gid)
        self.assertIsNotNone(grant)
        self.assertFalse(grant.is_owner)
        self.assertIsNone(await authorize_clone_use(self.db, f"clone:{owner}", stranger, guild_id=gid))
        # 他サーバーでは共有不可
        self.assertIsNone(await authorize_clone_use(self.db, f"clone:{owner}", grantee, guild_id=gid + 1))

        # U2 折衷: guild_all はギルド既定 OFF のため管理者許可がないと拒否
        with self.assertRaises(PermissionError):
            await self.db.set_voice_clone_share_config(owner, gid, "guild_all", [])
        await self.db.set_guild_voice_clone_share_policy(gid, guild_all_enabled=True)
        await self.db.set_voice_clone_share_config(owner, gid, "guild_all", [])
        self.assertIsNotNone(await authorize_clone_use(self.db, f"clone:{owner}", stranger, guild_id=gid))

        # 管理者が allowlist を禁止したら個別共有が即時無効
        await self.db.set_voice_clone_share_config(owner, gid, "guild_allowlist", [grantee])
        await self.db.set_guild_voice_clone_share_policy(gid, allowlist_enabled=False)
        self.assertIsNone(await authorize_clone_use(self.db, f"clone:{owner}", grantee, guild_id=gid))

        # 再有効化 -> grantee に設定して共有取消すると話者設定リセット & share_epoch++
        await self.db.set_guild_voice_clone_share_policy(gid, allowlist_enabled=True)
        await self.db.update_user_settings(user_id=grantee, speaker_id=f"clone:{owner}", guild_id=gid)
        prev_sep = (await self.db.get_voice_clone_profile(owner))["share_epoch"]
        await self.db.remove_voice_clone_share_grantee(owner, gid, grantee, fallback_speaker="nanami")
        new_sep = (await self.db.get_voice_clone_profile(owner))["share_epoch"]
        self.assertGreater(new_sep, prev_sep)
        gs = await self.db.get_guild_user_settings(gid, grantee)
        self.assertEqual(gs["speaker_id"], "nanami")

    async def test_shared_cache_isolation_and_purge(self):
        owner, grantee = 60001, 60002
        # 非共有指定のクロスユーザーは従来通り PermissionError
        with self.assertRaises(PermissionError):
            CacheManager.generate_cache_key(f"clone:{owner}", "0%", 1.0, "テスト", user_id=grantee)

        # 認可済み共有キーは u{owner}/shared/ に隔離
        skey = CacheManager.generate_cache_key(
            f"clone:{owner}", "0%", 1.0, "テスト",
            user_id=grantee, clone_epoch=1, clone_share_epoch=2, is_shared_clone=True,
        )
        self.assertTrue(skey.startswith(f"u{owner}/shared/"))
        okey = CacheManager.generate_cache_key(
            f"clone:{owner}", "0%", 1.0, "テスト", user_id=owner, clone_epoch=1
        )
        import io, math, struct, wave
        buf = io.BytesIO()
        n = 4800
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(24000)
            wf.writeframes(struct.pack(f"<{n}h", *[int(8000 * math.sin(2 * math.pi * 440 * i / 24000)) for i in range(n)]))
        valid_wav = buf.getvalue()
        await self.cache.save(skey, valid_wav, provider="voice_clone")
        await self.cache.save(okey, valid_wav, provider="voice_clone")

        # 共有キャッシュだけ消去しても本人キャッシュは残る
        removed = await self.cache.purge_user_voice_clone_shared_cache(owner)
        self.assertGreaterEqual(removed, 1)
        self.assertIsNone(await self.cache.get(skey, provider="voice_clone"))
        self.assertIsNotNone(await self.cache.get(okey, provider="voice_clone"))

    async def test_audit_limit_ha_exclusion_and_emergency_stop(self):
        owner, grantee, gid = 70001, 70002, 9002
        await self._create_active_owner(owner)
        await self.db.set_voice_clone_share_config(owner, gid, "guild_allowlist", [grantee])
        await self.db.update_user_settings(user_id=grantee, speaker_id=f"clone:{owner}", guild_id=gid)

        ok1, c1 = await self.db.record_voice_clone_share_usage(owner, grantee, gid, daily_limit=2)
        ok2, c2 = await self.db.record_voice_clone_share_usage(owner, grantee, gid, daily_limit=2)
        ok3, c3 = await self.db.record_voice_clone_share_usage(owner, grantee, gid, daily_limit=2)
        self.assertEqual((ok1, c1), (True, 1))
        self.assertEqual((ok2, c2), (True, 2))
        self.assertEqual((ok3, c3), (False, 2))

        self.assertIn("voice_clone_shares", WebServer._HA_SNAPSHOT_EXCLUDED_TABLES)
        self.assertIn("voice_clone_usage_audit", WebServer._HA_SNAPSHOT_EXCLUDED_TABLES)

        em = await self.db.emergency_disable_all_voice_clone_sharing(fallback_speaker="nanami")
        self.assertEqual(em["deleted_shares"], 1)
        self.assertGreaterEqual(em["reset_settings"], 1)
        gs_after = await self.db.get_guild_user_settings(gid, grantee)
        self.assertEqual(gs_after["speaker_id"], "nanami")
        self.assertIsNone(await authorize_clone_use(self.db, f"clone:{owner}", grantee, guild_id=gid))


if __name__ == "__main__":
    unittest.main()
