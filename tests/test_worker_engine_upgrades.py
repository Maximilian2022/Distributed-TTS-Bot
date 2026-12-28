"""SHAREVOX ubuntu:24.04 化・COEIROINK v2.15.1 GPU世代/ドライバ分岐・2段階既存Worker更新の回帰テスト"""
import re
import unittest
from pathlib import Path
from unittest.mock import patch

from src import version as version_mod
from src.web import server as server_mod
from src.web.static import agent as agent_mod

REPO = Path(__file__).resolve().parent.parent
STATIC = REPO / "src/web/static"


def _manifest() -> dict:
    srv = server_mod.WebServer.__new__(server_mod.WebServer)
    srv.TARGET_MANIFEST_VERSION = "2026.12.28.3"
    return srv._build_worker_manifest()


class TestCoeiroinkGpuEditionBranching(unittest.TestCase):
    def setUp(self):
        self.manifest = _manifest()

    def _render(self, has_gpu=True, **kwargs):
        return agent_mod.render_worker_stack(
            self.manifest, has_gpu, thread_num=4, alloc_cpus=4, ram_vv=4, ram_sv=4, ram_ci=6, **kwargs
        )

    def test_modern_gpu_with_cuda128_driver_selects_v2151(self):
        st = self._render(gpu_compute_cap="8.6", gpu_driver_version="570.86.15", gpu_name="NVIDIA GeForce RTX 3090")
        self.assertEqual(st["coeiroink_edition"], "modern")
        self.assertEqual(st["coeiroink_dir"], "COEIROINK_LINUX_GPU_v.2.15.1")
        self.assertIn("FROM nvidia/cuda:12.8.0-cudnn-runtime-ubuntu24.04", st["coeiroink_dockerfile"])
        for pkg in ("libcusparselt0-cuda-12", "cuda-cupti-12-8", "libnvshmem3-cuda-12", "libtbb12", "libnccl2=2.28.9-1+cuda12.9"):
            self.assertIn(pkg, st["coeiroink_dockerfile"])
        self.assertIn("COEIROINK_LINUX_GPU_v.2.15.1.zip", st["coeiroink_dockerfile"])
        self.assertIn("/opt/coeiroink/COEIROINK_LINUX_GPU_v.2.15.1/speaker_info", st["compose"])

    def test_pascal_gtx1080ti_stays_on_legacy_v202541(self):
        st = self._render(gpu_compute_cap="6.1", gpu_driver_version="570.86.15", gpu_name="NVIDIA GeForce GTX 1080 Ti")
        self.assertEqual(st["coeiroink_edition"], "legacy")
        self.assertEqual(st["coeiroink_dir"], "COEIROINK_LINUX_GPU_v.2025.4.1")
        self.assertIn("FROM nvidia/cuda:11.8.0-base-ubuntu22.04", st["coeiroink_dockerfile"])
        self.assertIn("COEIROINK_LINUX_GPU_v.2025.4.1.zip", st["coeiroink_dockerfile"])
        self.assertIn("/opt/coeiroink/COEIROINK_LINUX_GPU_v.2025.4.1/speaker_info", st["compose"])

    def test_modern_gpu_with_old_driver_falls_back_to_legacy(self):
        st = self._render(gpu_compute_cap="8.6", gpu_driver_version="550.120", gpu_name="NVIDIA GeForce RTX 3090")
        self.assertEqual(st["coeiroink_edition"], "legacy")
        self.assertEqual(st["coeiroink_dir"], "COEIROINK_LINUX_GPU_v.2025.4.1")

    def test_missing_compute_cap_uses_gpu_name_conservatively(self):
        st_1080 = self._render(gpu_name="NVIDIA GeForce GTX 1080 Ti")
        self.assertEqual(st_1080["coeiroink_edition"], "legacy")
        st_unknown = self._render(gpu_name="Some Mystery Accelerator")
        self.assertEqual(st_unknown["coeiroink_edition"], "legacy")
        st_rtx = self._render(gpu_name="NVIDIA GeForce RTX 3090")
        self.assertEqual(st_rtx["coeiroink_edition"], "modern")

    def test_cpu_worker_uses_v2151_ubuntu2404(self):
        st = self._render(has_gpu=False)
        self.assertEqual(st["coeiroink_edition"], "cpu")
        self.assertEqual(st["coeiroink_dir"], "COEIROINK_LINUX_CPU_v.2.15.1")
        self.assertIn("FROM ubuntu:24.04", st["coeiroink_dockerfile"])
        self.assertIn("COEIROINK_LINUX_CPU_v.2.15.1.zip", st["coeiroink_dockerfile"])

    def test_entrypoint_supports_pyinstaller6_and_legacy_torch_paths(self):
        ep = self.manifest["engines"]["coeiroink"]["entrypoint_sh"]
        self.assertIn("$DIR/engine/_internal:$DIR/engine/_internal/torch/lib:$DIR/engine/torch/lib", ep)


class TestSharevoxUbuntu2404AndSetupScripts(unittest.TestCase):
    def test_sharevox_manifest_uses_ubuntu2404_for_cpu_and_gpu_downloader(self):
        sv = _manifest()["engines"]["sharevox"]
        self.assertIn("FROM ubuntu:24.04 AS downloader", sv["dockerfile_gpu"])
        self.assertNotIn("FROM ubuntu:20.04", sv["dockerfile_gpu"])
        self.assertIn("FROM ubuntu:24.04", sv["dockerfile_cpu"])
        self.assertNotIn("FROM ubuntu:20.04", sv["dockerfile_cpu"])

    def test_setup_scripts_match_sharevox_and_coeiroink_branching(self):
        for fname in ("setup-worker.sh", "setup-worker.ps1"):
            text = (STATIC / fname).read_text(encoding="utf-8-sig")
            with self.subTest(file=fname):
                self.assertIn("FROM ubuntu:24.04 AS downloader", text)
                self.assertNotIn("FROM ubuntu:20.04", text)
                self.assertIn("COEIROINK_LINUX_GPU_v.2.15.1", text)
                self.assertIn("COEIROINK_LINUX_GPU_v.2025.4.1", text)
                self.assertIn("nvidia/cuda:12.8.0-cudnn-runtime-ubuntu24.04", text)
                for pkg in ("libcusparselt0-cuda-12", "cuda-cupti-12-8", "libnvshmem3-cuda-12", "libtbb12", "libnccl2=2.28.9-1+cuda12.9"):
                    self.assertIn(pkg, text)
                self.assertIn("nvidia/cuda:11.8.0-base-ubuntu22.04", text)
                self.assertIn("COEIROINK_LINUX_CPU_v.2.15.1", text)
                self.assertIn("_internal/torch/lib", text)


class TestExistingWorkerUpgradeSafety(unittest.TestCase):
    def test_staged_update_requires_agent_31514_before_reconfig(self):
        srv = server_mod.WebServer.__new__(server_mod.WebServer)
        src = (REPO / "src/web/server.py").read_text(encoding="utf-8")
        srv.FULL_RECONFIG_MIN_AGENT_VERSION = re.search(
            r'self\.FULL_RECONFIG_MIN_AGENT_VERSION = "([^"]+)"', src
        ).group(1)
        # 配布中の Agent は、構成再適用を任せられる版以上でなければならない
        self.assertFalse(server_mod._version_is_newer(srv.FULL_RECONFIG_MIN_AGENT_VERSION, version_mod.AGENT_VERSION))
        self.assertEqual(srv.FULL_RECONFIG_MIN_AGENT_VERSION, "3.15.14")
        self.assertTrue(srv._is_agent_only_update_stage("3.15.13", True, True))
        self.assertFalse(srv._is_agent_only_update_stage("3.15.14", False, True))

    def test_remove_superseded_built_image_never_forces_and_skips_unchanged(self):
        with patch.object(agent_mod.docker_api, "is_available", return_value=True), \
                patch.object(agent_mod.docker_api, "request", return_value=(200, [])) as req:
            self.assertEqual(
                agent_mod.remove_superseded_built_image("sha256:old", "sha256:old", "sv"),
                (False, "unchanged or absent"),
            )
            self.assertEqual(
                agent_mod.remove_superseded_built_image("", "sha256:new", "sv"),
                (False, "unchanged or absent"),
            )
            req.assert_not_called()

            self.assertEqual(
                agent_mod.remove_superseded_built_image("sha256:old", "sha256:new", "ci"),
                (True, "removed"),
            )
            method, path = req.call_args.args[:2]
            self.assertEqual(method, "DELETE")
            self.assertEqual(path, "/images/sha256:old")
            self.assertNotIn("force", path)


if __name__ == "__main__":
    unittest.main()
