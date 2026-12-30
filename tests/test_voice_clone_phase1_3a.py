"""Phase 1 (Docker Hub 配布・U3-B CPU 実験オプション・idle offload) & Phase 3a (LAN プール・ノード別鍵) テスト。"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

from src.tts.voice_clone_client import CPU_EXPERIMENT_MAX_CHARS, VoiceCloneEnginePool
from src.utils.voice_clone_crypto import derive_voice_clone_node_secret


class TestPhase1And3a(unittest.TestCase):
    def test_phase1_files_and_compose_image_mode(self):
        root = Path(__file__).resolve().parent.parent / "worker" / "voice_clone_engine"
        self.assertTrue((root / "VERSION").is_file())
        self.assertTrue((root / ".dockerignore").is_file())
        self.assertTrue((root / "docker-compose.build.yml").is_file())
        self.assertTrue((root / "docker-compose.cpu.yml").is_file())

        df = (root / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("FROM python:3.11-slim-bookworm", df)
        self.assertIn("NVIDIA_VISIBLE_DEVICES=all", df)
        self.assertIn("NVIDIA_DRIVER_CAPABILITIES=compute,utility", df)
        self.assertIn("VOICE_CLONE_REQUIRE_CUDA=1", df)
        self.assertNotIn("curl -sf", df)

        dc = (root / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("image: ${VOICE_CLONE_IMAGE:-madpiero/ttsbot-voice-clone:cu124-v1.0.1}", dc)
        self.assertIn("VOICE_CLONE_PRECISION=${VOICE_CLONE_PRECISION:-auto}", dc)
        self.assertNotIn("dockerfile: Dockerfile", dc)
        self.assertIn("vc_hf_cache_v2:/var/cache/huggingface", dc)
        self.assertIn("TORCH_HOME=/var/cache/huggingface/torch", dc)
        self.assertIn("XDG_CACHE_HOME=/var/cache/huggingface/xdg", dc)
        self.assertIn("voice-clone-cache-init:", dc)
        self.assertIn("chown -R 10001:10001 /var/cache/huggingface", dc)

        dc_cpu = (root / "docker-compose.cpu.yml").read_text(encoding="utf-8")
        self.assertIn("VOICE_CLONE_REQUIRE_CUDA=0", dc_cpu)
        self.assertNotIn("driver: nvidia", dc_cpu)
        self.assertIn("vc_hf_cache_v2:/var/cache/huggingface", dc_cpu)
        self.assertIn("TORCH_HOME=/var/cache/huggingface/torch", dc_cpu)
        self.assertIn("voice-clone-cache-init:", dc_cpu)
        self.assertIn("chown -R 10001:10001 /var/cache/huggingface", dc_cpu)

    def test_phase1_ci_workflow_immutable_tag_and_registry_cache(self):
        wf_path = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "docker-publish.yml"
        if not wf_path.is_file():
            self.skipTest(".github/workflows is not mounted inside sandbox container")
        wf = wf_path.read_text(encoding="utf-8")
        self.assertIn("voice-clone-image:", wf)
        self.assertIn("docker manifest inspect", wf)
        self.assertIn("type=registry,ref=madpiero/ttsbot-voice-clone:buildcache", wf)
        self.assertIn("needs: [changes, voice-clone-image]", wf)

    def test_phase3a_node_secret_derivation_and_isolation(self):
        s1 = derive_voice_clone_node_secret("master-key-xyz", "node_a")
        s2 = derive_voice_clone_node_secret("master-key-xyz", "node_b")
        self.assertEqual(len(s1), 64)
        self.assertNotEqual(s1, s2)
        self.assertEqual(s1, derive_voice_clone_node_secret("master-key-xyz", "node_a"))
        self.assertEqual(derive_voice_clone_node_secret("", "node_a"), "")

    def test_phase3a_pool_priority_cloud_cpu_and_backoff(self):
        pool = VoiceCloneEnginePool()
        pool.sync_lan_engine("gpu1", "http://192.168.11.200:50041", "lan-secret-111111", running=True, healthy=True, compute_mode="gpu")
        pool.sync_lan_engine("gpu2", "http://192.168.11.201:50041", "lan-secret-222222", running=True, healthy=True, compute_mode="gpu", active=1)
        pool.sync_lan_engine("cpu1", "http://192.168.11.202:50041", "lan-secret-333333", running=True, healthy=True, compute_mode="cpu")
        pool.register_modal_engine({
            "worker_id": "mw_001122334455",
            "is_admin_worker": True,
            "app_kind": "voice_clone",
            "endpoint_url": "https://vc-test.modal.run",
            "proxy_key": "proxy-key-999999",
            "proxy_secret": "proxy-secret-999999",
            "gpu_type": "T4",
            "enabled": True,
            "status": "deployed",
        })

        # クラウド・CPU 許可なし -> LAN GPU のみ（idle な gpu1 が先頭）
        cands = pool.pick_candidates(norm_text_len=20, allow_cloud=False, allow_cpu=False)
        self.assertEqual([c.node_id for c in cands], ["gpu1", "gpu2"])

        # クラウド許可 & 短文 CPU 許可 -> LAN GPU → Modal → CPU の順
        cands_all = pool.pick_candidates(norm_text_len=CPU_EXPERIMENT_MAX_CHARS, allow_cloud=True, allow_cpu=True)
        self.assertEqual([c.node_id for c in cands_all], ["gpu1", "gpu2", "modal_vc_mw_001122334455", "cpu1"])

        # 41文字以上は CPU 候補から除外される
        cands_long = pool.pick_candidates(norm_text_len=CPU_EXPERIMENT_MAX_CHARS + 1, allow_cloud=True, allow_cpu=True)
        self.assertNotIn("cpu1", [c.node_id for c in cands_long])

        # 障害 backoff 中のノードは選択されない
        cands_all[0].record_failure(is_rate_limited=False)
        cands_after = pool.pick_candidates(norm_text_len=10, allow_cloud=False, allow_cpu=False)
        self.assertEqual([c.node_id for c in cands_after], ["gpu2"])

        # ステータス出力にシークレットが含まれないこと
        dump = repr(pool.get_status())
        self.assertNotIn("lan-secret-111111", dump)
        self.assertNotIn("proxy-secret-999999", dump)
        self.assertNotIn("proxy-key-999999", dump)

    def test_manual_default_deduped_and_deprioritized_by_real_lan_worker(self):
        pool = VoiceCloneEnginePool()
        pool.sync_lan_engine(
            "manual_default",
            "http://192.168.11.200:50041",
            "master-secret-abc",
            running=True,
            healthy=True,
            compute_mode="gpu",
        )
        pool.sync_lan_engine(
            "worker_MASTERSOMEN2022",
            "http://192.168.11.200:50041",
            "node-secret-xyz",
            running=True,
            healthy=True,
            compute_mode="gpu",
        )
        cands = pool.pick_candidates(norm_text_len=10, allow_cloud=False, allow_cpu=False)
        self.assertEqual([c.node_id for c in cands], ["worker_MASTERSOMEN2022"])

        # URL が異なる場合も実 LAN GPU Worker が manual_default より優先される
        pool.sync_lan_engine(
            "manual_default",
            "http://192.168.11.207:50041",
            "master-secret-abc",
            running=True,
            healthy=True,
            compute_mode="gpu",
        )
        cands2 = pool.pick_candidates(norm_text_len=10, allow_cloud=False, allow_cpu=False)
        self.assertEqual([c.node_id for c in cands2], ["worker_MASTERSOMEN2022", "manual_default"])

    def test_config_apply_and_reload_preserve_voice_clone_engine_secret(self):
        import os
        import tempfile
        from unittest.mock import patch
        from src.config import AppConfig

        cfg = AppConfig()
        cfg.apply_db_credentials(
            {
                "voice_clone_engine_url": "http://192.168.11.200:50041",
                "voice_clone_engine_secret": "vc-secret-from-db-12345",
                "voice_clone_selector_url": "http://192.168.11.200:50042",
            },
            [],
        )
        self.assertEqual(cfg.voice_clone_engine_url, "http://192.168.11.200:50041")
        self.assertEqual(cfg.voice_clone_engine_secret, "vc-secret-from-db-12345")
        self.assertEqual(cfg.voice_clone_selector_url, "http://192.168.11.200:50042")

        with tempfile.TemporaryDirectory() as td:
            yaml_path = Path(td) / "config.yaml"
            yaml_path.write_text("discord_token: ''\n", encoding="utf-8")
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith("VOICE_CLONE_ENGINE_") and k != "VOICE_CLONE_SELECTOR_URL"
            }
            with patch.dict(os.environ, clean_env, clear=True):
                cfg.reload(str(yaml_path))
        self.assertEqual(cfg.voice_clone_engine_url, "http://192.168.11.200:50041")
        self.assertEqual(cfg.voice_clone_engine_secret, "vc-secret-from-db-12345")
        self.assertEqual(cfg.voice_clone_selector_url, "http://192.168.11.200:50042")


class TestVoiceCloneBackgroundExclusion(unittest.IsolatedAsyncioTestCase):
    async def test_configured_speakers_and_prewarm_skip_clone_without_warning(self):
        import tempfile
        from src.cache_prewarm import IntelligentPrewarmService
        from src.config import AppConfig
        from src.database import Database
        from src.tts.manager import TTSManager

        with tempfile.TemporaryDirectory() as td:
            db = Database(str(Path(td) / "bot.db"))
            await db.init_db()
            try:
                await db.update_user_settings(
                    user_id=123456,
                    speaker_id="nanami",
                    pitch="+0%",
                    speed=1.0,
                )
                # 直接クローン話者を設定して get_configured_speakers が除外することを確認
                async with db.get_connection() as conn:
                    await conn.execute(
                        "UPDATE user_settings SET speaker_id = ? WHERE user_id = ?",
                        ("clone:123456", 123456),
                    )
                    await conn.execute(
                        "INSERT INTO guild_user_settings (guild_id, user_id, speaker_id, pitch, speed) VALUES (?, ?, ?, ?, ?)",
                        (999, 123456, "clone:123456", "+0%", 1.0),
                    )
                    await conn.commit()

                speakers = await db.get_configured_speakers()
                self.assertFalse(any(s.lower().startswith("clone:") for s in speakers))

                cfg = AppConfig()
                mgr = TTSManager.__new__(TTSManager)
                mgr.config = cfg
                with self.assertNoLogs("src.tts.manager", level="WARNING"):
                    self.assertIsNone(await mgr.ensure_preview_cached("clone:123456"))
                    prov, cnt, reason, _ = await mgr._prepare_distributed_prosody_impl([], "clone:123456")
                    self.assertEqual((prov, cnt, reason), ("voice_clone", 0, "not_local"))

                prewarm = IntelligentPrewarmService(db=db, cache_manager=None, tts_manager=mgr, config=cfg)
                self.assertEqual(prewarm._resolve_speaker_provider("clone:123456"), "voice_clone")
                self.assertEqual(prewarm.get_speaker_display_name("clone:123456"), "マイボイス (合成音声)")
                target_spks = await prewarm._get_speculative_target_speakers(quiet=True)
                self.assertFalse(any(s.lower().startswith("clone:") for s in target_spks))
            finally:
                if hasattr(db, "close"):
                    await db.close()


if __name__ == "__main__":
    unittest.main()
