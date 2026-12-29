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
        self.assertIn("image: ${VOICE_CLONE_IMAGE:-madpiero/ttsbot-voice-clone:cu124-v1.0.0}", dc)
        self.assertNotIn("dockerfile: Dockerfile", dc)

        dc_cpu = (root / "docker-compose.cpu.yml").read_text(encoding="utf-8")
        self.assertIn("VOICE_CLONE_REQUIRE_CUDA=0", dc_cpu)
        self.assertNotIn("driver: nvidia", dc_cpu)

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


if __name__ == "__main__":
    unittest.main()
