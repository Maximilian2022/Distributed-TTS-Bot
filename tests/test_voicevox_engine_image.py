"""Worker の VOICEVOX ENGINE イメージ指定と、配布 Compose テンプレートの整合性テスト

- 公式の ubuntu20.04 系タグは 0.23 で更新が止まっており、追従できなくなっていた
- 0.24 以降のイメージはエントリポイントが同梱バイナリを直接起動するため、
  旧イメージ向けの command (python3 ./run.py ...) で上書きすると起動しない
- GPU 版は VV_USE_GPU=1 が既定値。command で上書きすると GPU 指定が消え CPU 推論になる
"""
import ast
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from src import version as version_mod
from src.web import server as server_mod
from src.web.static import agent as agent_mod

REPO = Path(__file__).resolve().parent.parent
STATIC = REPO / "src/web/static"


def _compose_template() -> str:
    tree = ast.parse((REPO / "src/web/server.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Constant) and k.value == "compose_template":
                    return ast.literal_eval(v)
    raise AssertionError("compose_template not found in worker manifest")


def _render(template: str, image: str) -> dict:
    # 旧 Agent も含め、Agent が埋める置換キーはこの 6 つだけ (キーを増やすと旧 Agent で KeyError になる)
    text = template.format(
        VOICEVOX_IMAGE=image,
        THREAD_NUM=4,
        VV_DEPLOY="",
        SV_DEPLOY="",
        CI_DEPLOY="",
        COEIROINK_DIR="COEIROINK_LINUX_CPU_vX",
    )
    return yaml.safe_load(text)


class TestPinnedVoicevoxImage(unittest.TestCase):
    def test_version_is_pinned(self):
        self.assertRegex(server_mod.VOICEVOX_ENGINE_VERSION, r"^\d+\.\d+\.\d+$")
        for image in (server_mod.VOICEVOX_ENGINE_IMAGE_GPU, server_mod.VOICEVOX_ENGINE_IMAGE_CPU):
            self.assertTrue(image.startswith("voicevox/voicevox_engine:"))
            self.assertTrue(image.endswith(server_mod.VOICEVOX_ENGINE_VERSION))
            self.assertNotIn("latest", image)
        self.assertIn(":nvidia-", server_mod.VOICEVOX_ENGINE_IMAGE_GPU)
        self.assertIn(":cpu-", server_mod.VOICEVOX_ENGINE_IMAGE_CPU)

    def test_all_distribution_files_use_the_same_image(self):
        gpu, cpu = server_mod.VOICEVOX_ENGINE_IMAGE_GPU, server_mod.VOICEVOX_ENGINE_IMAGE_CPU
        for name in ("agent.py", "setup-worker.sh", "setup-worker.ps1"):
            text = (STATIC / name).read_text(encoding="utf-8-sig")
            with self.subTest(file=name):
                self.assertIn(gpu, text)
                self.assertIn(cpu, text)
                found = set(re.findall(r"voicevox/voicevox_engine:[\w.\-]+", text))
                self.assertEqual(found, {gpu, cpu})

    def test_setup_script_does_not_override_engine_command(self):
        text = (STATIC / "setup-worker.sh").read_text(encoding="utf-8")
        self.assertNotIn("/opt/python/bin/python3", text.split("worker-sharevox:")[0])
        self.assertIn("VV_CPU_NUM_THREADS=${THREAD_NUM}", text)
        ps1 = (STATIC / "setup-worker.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("VV_CPU_NUM_THREADS=$ThreadNum", ps1)


class TestComposeTemplate(unittest.TestCase):
    def setUp(self):
        self.template = _compose_template()

    def test_template_renders_with_existing_agent_placeholders(self):
        for image in (server_mod.VOICEVOX_ENGINE_IMAGE_GPU, server_mod.VOICEVOX_ENGINE_IMAGE_CPU):
            doc = _render(self.template, image)
            self.assertEqual(doc["services"]["worker-voicevox"]["image"], image)

    def test_voicevox_uses_image_entrypoint_and_env_threads(self):
        svc = _render(self.template, server_mod.VOICEVOX_ENGINE_IMAGE_GPU)["services"]["worker-voicevox"]
        # command を上書きすると新イメージでは起動せず、GPU 版では VV_USE_GPU 既定値の意味も失われる
        self.assertNotIn("command", svc)
        self.assertIn("VV_CPU_NUM_THREADS=4", svc["environment"])
        self.assertNotIn("VV_USE_GPU=0", svc["environment"])
        self.assertEqual(svc["ports"], ["50021:50021"])

    def test_manifest_version_was_bumped_from_previous_rollout(self):
        src = (REPO / "src/web/server.py").read_text(encoding="utf-8")
        m = re.search(r'self\.TARGET_MANIFEST_VERSION = "([^"]+)"', src)
        self.assertIsNotNone(m)
        # 2026.12.11.2 は旧 ubuntu20.04 タグ + command 上書きの構成。これに戻すと新イメージが起動しない
        self.assertNotEqual(m.group(1), "2026.12.11.2")
        self.assertIn(f'getattr(self, "TARGET_MANIFEST_VERSION", "{m.group(1)}")', src)


def _worker_manifest() -> dict:
    server = server_mod.WebServer.__new__(server_mod.WebServer)
    server.TARGET_MANIFEST_VERSION = "test"
    return server._build_worker_manifest()


def _render_stack(has_gpu: bool) -> dict:
    """配布マニフェストを、Worker の Agent と同じ描画処理に通す"""
    stack = agent_mod.render_worker_stack(
        _worker_manifest(), has_gpu, thread_num=4, alloc_cpus=4, ram_vv=4, ram_sv=4, ram_ci=6,
    )
    stack["services"] = yaml.safe_load(stack["compose"])["services"]
    return stack


def _dockerfile_cmd(dockerfile: str) -> list:
    cmds = [line for line in dockerfile.splitlines() if line.startswith("CMD ")]
    return json.loads(cmds[-1][len("CMD "):])


ENGINE_SERVICES = ("worker-voicevox", "worker-sharevox", "worker-coeiroink")
# GPU を見えなくしたり CPU に固定したりする環境変数 (どれか一つで GPU 版イメージでも CPU 合成になる)
GPU_DISABLING_ENV = ("VV_USE_GPU=0", "CUDA_VISIBLE_DEVICES=", "CUDA_VISIBLE_DEVICES=-1", "NVIDIA_VISIBLE_DEVICES=none")


class TestGpuWorkersSynthesizeOnGpu(unittest.TestCase):
    """GPU Worker では VOICEVOX / SHAREVOX / COEIROINK の 3 エンジンとも GPU で合成させる

    VOICEVOX は以前、compose の command 上書きで GPU 指定が消え、GPU 版イメージのまま CPU 合成していた。
    エンジンの /supported_devices は「CUDA が使える」ことしか示さないため、構成の段階で GPU 指定の欠落を検出する。
    """

    def setUp(self):
        self.gpu = _render_stack(has_gpu=True)

    def test_every_engine_reserves_the_gpu(self):
        for name in ENGINE_SERVICES:
            with self.subTest(service=name):
                devices = self.gpu["services"][name]["deploy"]["resources"]["reservations"]["devices"]
                self.assertTrue(any(d.get("driver") == "nvidia" and "gpu" in d.get("capabilities", []) for d in devices))

    def test_no_engine_overrides_its_gpu_launch(self):
        for name in ENGINE_SERVICES:
            svc = self.gpu["services"][name]
            with self.subTest(service=name):
                # command / entrypoint を上書きすると、イメージや Dockerfile 側の GPU 起動指定が消える
                self.assertNotIn("command", svc)
                self.assertNotIn("entrypoint", svc)
                for env in svc.get("environment", []):
                    self.assertNotIn(env, GPU_DISABLING_ENV)

    def test_voicevox_uses_the_gpu_image(self):
        self.assertEqual(self.gpu["vv_image"], server_mod.VOICEVOX_ENGINE_IMAGE_GPU)
        self.assertEqual(self.gpu["services"]["worker-voicevox"]["image"], server_mod.VOICEVOX_ENGINE_IMAGE_GPU)

    def test_sharevox_builds_the_gpu_engine_with_use_gpu(self):
        dockerfile = self.gpu["sharevox_dockerfile"]
        froms = [line for line in dockerfile.splitlines() if line.startswith("FROM ")]
        self.assertTrue(froms[-1].startswith("FROM sharevox/sharevox_engine:nvidia-"), froms[-1])
        self.assertIn("--use_gpu", _dockerfile_cmd(dockerfile))

    def test_coeiroink_builds_the_gpu_edition_on_cuda(self):
        dockerfile = self.gpu["coeiroink_dockerfile"]
        self.assertTrue(dockerfile.startswith("FROM nvidia/cuda:"), dockerfile.splitlines()[0])
        self.assertIn("COEIROINK_LINUX_GPU_", dockerfile)
        self.assertIn("COEIROINK_LINUX_GPU_", self.gpu["coeiroink_dir"])
        for volume in self.gpu["services"]["worker-coeiroink"]["volumes"]:
            self.assertIn(f"/opt/coeiroink/{self.gpu['coeiroink_dir']}/", volume)

    def test_cpu_workers_stay_on_cpu(self):
        cpu = _render_stack(has_gpu=False)
        self.assertNotIn("nvidia", cpu["compose"])
        self.assertEqual(cpu["vv_image"], server_mod.VOICEVOX_ENGINE_IMAGE_CPU)
        self.assertNotIn("--use_gpu", cpu["sharevox_dockerfile"])
        self.assertNotIn("nvidia", cpu["coeiroink_dockerfile"])
        self.assertIn("COEIROINK_LINUX_CPU_", cpu["coeiroink_dir"])

    def test_manual_setup_scripts_launch_gpu_engines_like_the_manifest(self):
        sharevox_gpu_cmd = next(
            line for line in _worker_manifest()["engines"]["sharevox"]["dockerfile_gpu"].splitlines()
            if line.startswith("CMD ")
        )
        for name in ("setup-worker.sh", "setup-worker.ps1"):
            text = (STATIC / name).read_text(encoding="utf-8-sig")
            with self.subTest(file=name):
                self.assertIn(sharevox_gpu_cmd, text)
                self.assertIn("FROM sharevox/sharevox_engine:nvidia-", text)
                self.assertIn("COEIROINK_LINUX_GPU_", text)
                self.assertIn('"nvidia/cuda:', text)
                # VOICEVOX / SHAREVOX / COEIROINK の 3 サービス分の GPU 予約
                self.assertGreaterEqual(text.count("capabilities: [gpu]"), 3)
                for env in GPU_DISABLING_ENV:
                    self.assertNotIn(f"- {env}\n", text)



class TestAgentOldImageCleanup(unittest.TestCase):
    """版上げ後、新しい VOICEVOX が起動したら旧イメージだけを片付ける (GPU 版は 10GB 超)"""

    def _write(self, text: str) -> str:
        fd, path = tempfile.mkstemp(suffix=".yml")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        self.addCleanup(os.unlink, path)
        return path

    def test_reads_previous_voicevox_image_from_generated_compose(self):
        old = (
            "name: ttsbot-worker-engines\n\nservices:\n"
            "  worker-voicevox:\n"
            "    image: voicevox/voicevox_engine:nvidia-ubuntu20.04-latest\n"
            "    container_name: ttsworker-voicevox\n\n"
            "  worker-sharevox:\n    build:\n      context: ./docker/sharevox\n"
        )
        self.assertEqual(
            agent_mod.read_compose_service_image(self._write(old), "worker-voicevox"),
            "voicevox/voicevox_engine:nvidia-ubuntu20.04-latest",
        )
        # sharevox は image を持たない (build) ので、次のサービスの値を拾わない
        self.assertEqual(agent_mod.read_compose_service_image(self._write(old), "worker-sharevox"), "")
        rendered = _compose_template().format(
            VOICEVOX_IMAGE=server_mod.VOICEVOX_ENGINE_IMAGE_CPU, THREAD_NUM=2,
            VV_DEPLOY="", SV_DEPLOY="", CI_DEPLOY="", COEIROINK_DIR="X",
        )
        self.assertEqual(
            agent_mod.read_compose_service_image(self._write(rendered), "worker-voicevox"),
            server_mod.VOICEVOX_ENGINE_IMAGE_CPU,
        )
        self.assertEqual(agent_mod.read_compose_service_image("/nonexistent/compose.yml", "worker-voicevox"), "")

    def test_only_agent_managed_voicevox_images_are_removed(self):
        with patch.object(agent_mod.docker_api, "request") as req:
            ok, _ = agent_mod.remove_superseded_engine_image("myregistry/custom-voicevox:1")
            self.assertFalse(ok)
            req.assert_not_called()

    def test_removal_is_not_forced_and_reports_conflicts(self):
        ref = "voicevox/voicevox_engine:nvidia-ubuntu20.04-latest"
        with patch.object(agent_mod.docker_api, "is_available", return_value=True), \
                patch.object(agent_mod.docker_api, "request", return_value=(200, [])) as req:
            self.assertEqual(agent_mod.remove_superseded_engine_image(ref), (True, "removed"))
            method, path = req.call_args.args[:2]
            self.assertEqual(method, "DELETE")
            self.assertEqual(path, f"/images/{ref}")
            self.assertNotIn("force", path)
        with patch.object(agent_mod.docker_api, "is_available", return_value=True), \
                patch.object(agent_mod.docker_api, "request", return_value=(409, {"message": "image is being used"})):
            ok, detail = agent_mod.remove_superseded_engine_image(ref)
            self.assertFalse(ok)
            self.assertIn("being used", detail)
        with patch.object(agent_mod.docker_api, "is_available", return_value=True), \
                patch.object(agent_mod.docker_api, "request", return_value=(404, {"message": "No such image"})):
            self.assertEqual(agent_mod.remove_superseded_engine_image(ref), (True, "already absent"))


class TestStagedRollout(unittest.TestCase):
    """片付け処理を持つ新 Agent を先に配り、その Agent で構成を再適用させる"""

    def test_agent_versions_are_in_sync(self):
        src = (STATIC / "agent.py").read_text(encoding="utf-8")
        self.assertIn(f'AGENT_VERSION = "{version_mod.AGENT_VERSION}"', src)

    def test_agents_without_cleanup_update_agent_first(self):
        server = server_mod.WebServer.__new__(server_mod.WebServer)
        src = (REPO / "src/web/server.py").read_text(encoding="utf-8")
        server.FULL_RECONFIG_MIN_AGENT_VERSION = re.search(
            r'self\.FULL_RECONFIG_MIN_AGENT_VERSION = "([^"]+)"', src).group(1)
        # 3.15.11 (旧イメージ片付け + トークン付きマニフェスト取得を持つ Agent) 未満には、構成再適用より先に Agent だけを更新させる
        self.assertFalse(server_mod._version_is_newer("3.15.11", server.FULL_RECONFIG_MIN_AGENT_VERSION))
        self.assertTrue(server._is_agent_only_update_stage("3.15.9", True, True))
        self.assertTrue(server._is_agent_only_update_stage("3.15.10", True, True))
        self.assertFalse(server._is_agent_only_update_stage(version_mod.AGENT_VERSION, False, True))



class TestPiggybackHostIdentity(unittest.TestCase):
    """Agent 再起動で接続経路 (LAN 直結 / トンネル経由) が変わっても同じノードとして扱う"""

    @staticmethod
    def _pool(*nodes):
        from types import SimpleNamespace
        return {"voicevox": SimpleNamespace(nodes=[SimpleNamespace(id=i, _host=h) for i, h in nodes])}

    def test_registered_lan_host_wins_over_proxy_peer(self):
        pool = self._pool(("worker_A_voicevox", "192.168.0.10"), ("worker_B_voicevox", "192.168.0.11"))
        resolve = server_mod.WebServer._resolve_piggyback_host
        self.assertEqual(resolve("worker_A", "172.22.0.3", pool), "192.168.0.10")  # トンネル経由
        self.assertEqual(resolve("worker_A", "192.168.0.10", pool), "192.168.0.10")  # LAN 直結
        self.assertEqual(resolve("worker_B", "127.0.0.1", pool), "192.168.0.11")

    def test_falls_back_to_peer_when_not_registered_or_loopback(self):
        resolve = server_mod.WebServer._resolve_piggyback_host
        self.assertEqual(resolve("worker_C", "192.168.0.12", self._pool()), "192.168.0.12")
        pool = self._pool(("worker_D_voicevox", "127.0.0.1"))
        self.assertEqual(resolve("worker_D", "172.22.0.1", pool), "172.22.0.1")
        # 前方一致の誤認をしない (worker_A と worker_AB)
        pool = self._pool(("worker_AB_voicevox", "192.168.0.20"))
        self.assertEqual(resolve("worker_A", "172.22.0.3", pool), "172.22.0.3")



class TestAgentManifestAuth(unittest.TestCase):
    """トンネル / WAN 経由の Master は Worker トークンの無い /api/worker/* 要求を 403 で拒否する"""

    def test_manifest_requests_send_worker_token(self):
        src = (STATIC / "agent.py").read_text(encoding="utf-8")
        calls = re.findall(r"session\.get\(manifest_url[^\n]*", src)
        self.assertGreaterEqual(len(calls), 2)
        for call in calls:
            self.assertIn("headers=worker_token_headers()", call)

    def test_worker_token_headers(self):
        with patch.object(agent_mod, "WORKER_TOKEN", "tok"):
            self.assertEqual(agent_mod.worker_token_headers(), {"X-Worker-Token": "tok"})
        with patch.object(agent_mod, "WORKER_TOKEN", ""):
            self.assertEqual(agent_mod.worker_token_headers(), {})


if __name__ == "__main__":
    unittest.main()
