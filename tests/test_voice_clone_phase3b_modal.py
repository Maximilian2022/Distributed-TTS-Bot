"""Phase 3b (Modal 専用 App テンプレート・is_admin_worker=1 強制・クラウド同意) テスト。"""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

from src.cloud.voice_clone_modal_template import build_voice_clone_modal_bundle
from src.database import Database
from src.tts.voice_clone_client import VoiceCloneEnginePool
from src.utils.voice_clone_crypto import VoiceCloneCrypto


class TestPhase3bModal(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "bot.db")
        self.db = Database(self.db_path)
        await self.db.init_db()
        self.kek = "d" * 64
        self._env_patch = patch.dict(os.environ, {"VOICE_CLONE_DATA_KEY": self.kek})
        self._env_patch.start()
        self.crypto = VoiceCloneCrypto(data_dir=self.tmpdir.name)

    async def asyncTearDown(self):
        self._env_patch.stop()
        await self.db.close()
        self.tmpdir.cleanup()

    def test_modal_template_zero_persistence_and_proxy_auth(self):
        bundle = build_voice_clone_modal_bundle(app_name="ttsbot-vc-test", gpu_type="T4")
        code = bundle["modal_app.py"]
        self.assertIn("requires_proxy_auth=True", code)
        self.assertNotIn("modal.Volume", code)
        self.assertIn("VOICE_CLONE_REQUIRE_CUDA", code)
        # 構文が正しいこと
        compile(code, "modal_app.py", "exec")

    async def test_admin_only_enforcement_in_db_and_pool(self):
        # 非管理者は DB 層で拒否される
        with self.assertRaises(PermissionError):
            await self.db.create_modal_worker(
                discord_user_id=999,
                owner_name="user",
                label="bad",
                token_id="ak-1234567890",
                token_secret="as-1234567890",
                is_admin_worker=False,
                app_kind="voice_clone",
            )

        # 管理者は登録可能で app_kind='voice_clone'・volume_name='' になる
        rec = await self.db.create_modal_worker(
            discord_user_id=1,
            owner_name="admin",
            label="vc-modal",
            token_id="ak-1234567890",
            token_secret="as-1234567890",
            is_admin_worker=True,
            app_kind="voice_clone",
        )
        self.assertEqual(rec["app_kind"], "voice_clone")
        self.assertTrue(rec["app_name"].startswith("ttsbot-vc-modal-"))
        self.assertEqual(rec["volume_name"], "")

        # プール側でも非管理者は拒否
        pool = VoiceCloneEnginePool()
        self.assertIsNone(pool.register_modal_engine({
            "worker_id": "mw_fake",
            "is_admin_worker": False,
            "app_kind": "voice_clone",
            "endpoint_url": "https://bad.modal.run",
            "proxy_key": "pk",
            "proxy_secret": "ps",
        }))

    async def test_cloud_consent_default_off(self):
        uid = 90001
        dek = self.crypto.generate_user_dek()
        await self.db.upsert_voice_clone_consent(uid, "2026-12-v1", self.crypto.wrap_dek(dek, uid), auto_collect_enabled=True)
        prof = await self.db.get_voice_clone_profile(uid)
        self.assertEqual(int(prof.get("cloud_inference_allowed") or 0), 0)

        prof_on = await self.db.set_voice_clone_cloud_consent(uid, True)
        self.assertEqual(int(prof_on.get("cloud_inference_allowed") or 0), 1)
        prof_off = await self.db.set_voice_clone_cloud_consent(uid, False)
        self.assertEqual(int(prof_off.get("cloud_inference_allowed") or 0), 0)


if __name__ == "__main__":
    unittest.main()
