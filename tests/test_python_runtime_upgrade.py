"""Python ランタイム更新 (Worker Agent コンテナ再作成) の追従と、3.15 移行に伴う周辺修正の回帰テスト"""
import asyncio
import filecmp
import functools
import importlib.util
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from src.version import AGENT_VERSION
from src.web.server import WebServer

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_agent():
    with patch.object(sys, "argv", ["agent.py"]):
        path = REPO_ROOT / "src" / "web" / "static" / "agent.py"
        spec = importlib.util.spec_from_file_location("agent_runtime_upgrade_under_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


agent_mod = _load_agent()


class TestAgentPythonImageRewrite(unittest.TestCase):
    def test_older_python_image_is_upgraded(self):
        target = agent_mod.AGENT_PYTHON_IMAGE
        self.assertEqual(agent_mod.rewrite_agent_python_image("    image: python:3.14-slim\n"), f"    image: {target}\n")
        self.assertEqual(agent_mod.rewrite_agent_python_image('    image: "python:3.12"\n'), f"    image: {target}\n")

    def test_target_or_newer_python_image_is_kept(self):
        major, minor = agent_mod.AGENT_TARGET_PYTHON
        for content in (
            f"    image: python:{major}.{minor}-slim\n",
            f"    image: python:{major}.{minor + 1}-slim\n",
            "    image: myregistry/agent:1.0\n",
        ):
            self.assertEqual(agent_mod.rewrite_agent_python_image(content), content)

    def test_compose_isolation_upgrades_agent_image(self):
        with tempfile.TemporaryDirectory() as d:
            a = os.path.join(d, "docker-compose.agent.yml")
            with open(a, "w", encoding="utf-8") as f:
                f.write("name: ttsbot-worker-agent\nservices:\n  worker-agent:\n    image: python:3.14-slim\n")
            self.assertTrue(agent_mod.ensure_compose_project_isolation(d))
            with open(a, encoding="utf-8") as f:
                self.assertIn(f"image: {agent_mod.AGENT_PYTHON_IMAGE}", f.read())


AGENT_COMPOSE_SAMPLE = """name: ttsbot-worker-agent

services:
  worker-agent:
    image: python:3.15-slim
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      - ./:/work
      - ./docker/agent:/app
      - "./coeiroink_models:/coeiroink_models"
    environment:
      - MASTER_URL=https://example.invalid
"""


class TestAgentRecreateCompose(unittest.TestCase):
    """ヘルパーコンテナ (/work) から compose を実行しても、相対パスが /work/... に誤解決されないこと"""

    def _build(self, host_work):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        src = os.path.join(d.name, "docker-compose.agent.yml")
        with open(src, "w", encoding="utf-8") as f:
            f.write(AGENT_COMPOSE_SAMPLE)
        out = agent_mod.build_agent_recreate_compose(src, host_work)
        if out is None:
            return None
        with open(out, encoding="utf-8") as f:
            return f.read()

    def test_linux_relative_paths_become_host_absolute(self):
        content = self._build("/root/ttsbot-worker")
        self.assertIn("- /root/ttsbot-worker:/work", content)
        self.assertIn("- /root/ttsbot-worker/docker/agent:/app", content)
        self.assertIn('- "/root/ttsbot-worker/coeiroink_models:/coeiroink_models"', content)
        self.assertIn("- /var/run/docker.sock:/var/run/docker.sock", content)
        self.assertIn("- MASTER_URL=https://example.invalid", content)
        self.assertNotIn("./", content)

    def test_windows_host_path_is_normalized(self):
        content = self._build("C:\\Users\\u\\ttsbot-worker")
        self.assertIn("- C:/Users/u/ttsbot-worker:/work", content)
        self.assertIn("- C:/Users/u/ttsbot-worker/docker/agent:/app", content)

    def test_container_internal_or_unknown_path_is_refused(self):
        for host_work in (None, "", "/work", "/work/", "relative/dir"):
            self.assertIsNone(self._build(host_work), host_work)


class TestHostWorkDirIgnoresContainerPaths(unittest.TestCase):
    def _resolve(self, data):
        with patch.object(agent_mod.docker_api, "inspect_container", return_value=data):
            return agent_mod.docker_api.get_host_work_dir()

    def test_label_from_helper_is_ignored_and_mount_is_used(self):
        data = {
            "Config": {"Labels": {"com.docker.compose.project.working_dir": "/work"}},
            "Mounts": [{"Source": "/root/ttsbot-worker", "Destination": "/work"}],
        }
        self.assertEqual(self._resolve(data), "/root/ttsbot-worker")

    def test_fully_broken_container_resolves_to_none(self):
        data = {
            "Config": {"Labels": {"com.docker.compose.project.working_dir": "/work"}},
            "Mounts": [
                {"Source": "/work", "Destination": "/work"},
                {"Source": "/work/docker/agent", "Destination": "/app"},
            ],
        }
        self.assertIsNone(self._resolve(data))

    def test_valid_label_is_used(self):
        data = {"Config": {"Labels": {"com.docker.compose.project.working_dir": "C:\\Users\\u\\ttsbot-worker"}}}
        self.assertEqual(self._resolve(data), "C:\\Users\\u\\ttsbot-worker")


class TestAgentPythonUpgradePending(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        script = os.path.join(self.tmp.name, "agent.py")
        patcher = patch.object(agent_mod, "AGENT_SCRIPT_PATH", script)
        patcher.start()
        self.addCleanup(patcher.stop)
        docker = patch.object(agent_mod.shutil, "which", return_value="/usr/bin/docker")
        docker.start()
        self.addCleanup(docker.stop)

    def _outdated(self, value: bool):
        return patch.object(agent_mod, "python_is_outdated", return_value=value)

    def test_not_pending_on_target_runtime(self):
        with self._outdated(False):
            self.assertFalse(agent_mod.python_upgrade_pending())

    def test_pending_on_old_runtime_until_an_attempt_is_recorded(self):
        with self._outdated(True):
            self.assertTrue(agent_mod.python_upgrade_pending())
            agent_mod.mark_python_upgrade_attempt()
            # 再作成に失敗して旧 Python のまま戻っても、すぐには再要求しない (ノードが繰り返しドレインされるのを防ぐ)
            self.assertFalse(agent_mod.python_upgrade_pending())
            later = time.time() + agent_mod.PYTHON_UPGRADE_RETRY_SECONDS + 1
            with patch.object(agent_mod.time, "time", return_value=later):
                self.assertTrue(agent_mod.python_upgrade_pending())

    def test_not_pending_without_docker_access(self):
        with self._outdated(True), patch.object(agent_mod.shutil, "which", return_value=None), \
                patch.object(agent_mod.docker_api, "is_available", return_value=False):
            self.assertFalse(agent_mod.python_upgrade_pending())

    def test_runtime_info_is_reported(self):
        info = agent_mod.python_runtime_info()
        self.assertEqual(info["python_version"].split(".")[:2], [str(sys.version_info[0]), str(sys.version_info[1])])
        self.assertIn("python_upgrade_pending", info)


class TestCoordinatedUpdateForRuntime(unittest.IsolatedAsyncioTestCase):
    async def test_same_agent_version_on_old_runtime_starts_update(self):
        agent = agent_mod.WorkerAgent.__new__(agent_mod.WorkerAgent)
        agent._update_lock = asyncio.Lock()
        agent.self_update = AsyncMock()
        hb = {"update_available": True, "target_agent_version": agent_mod.AGENT_VERSION, "target_manifest_version": ""}
        with patch.object(agent_mod, "python_upgrade_pending", return_value=True), \
                patch.object(agent_mod, "AUTO_UPDATE_DRAIN_GRACE_SECONDS", 0), \
                patch.object(agent_mod, "read_local_manifest_version", return_value=""):
            agent._maybe_start_coordinated_update(hb)
            await asyncio.sleep(0.05)
        agent.self_update.assert_awaited_once()
        self.assertTrue(agent.self_update.await_args.kwargs["update_agent"])

    async def test_same_agent_version_on_target_runtime_does_nothing(self):
        agent = agent_mod.WorkerAgent.__new__(agent_mod.WorkerAgent)
        agent._update_lock = asyncio.Lock()
        agent.self_update = AsyncMock()
        hb = {"update_available": True, "target_agent_version": agent_mod.AGENT_VERSION, "target_manifest_version": ""}
        with patch.object(agent_mod, "python_upgrade_pending", return_value=False), \
                patch.object(agent_mod, "read_local_manifest_version", return_value=""):
            agent._maybe_start_coordinated_update(hb)
            await asyncio.sleep(0.05)
        agent.self_update.assert_not_awaited()


class TestMasterRuntimeAwareUpdateDecision(unittest.TestCase):
    def test_newer_agent_version_needs_update(self):
        self.assertTrue(WebServer._agent_needs_update("3.0.0", {}))

    def test_runtime_pending_needs_update_even_on_latest_agent(self):
        self.assertTrue(WebServer._agent_needs_update(AGENT_VERSION, {"python_upgrade_pending": True}))

    def test_latest_agent_on_target_runtime_needs_nothing(self):
        self.assertFalse(WebServer._agent_needs_update(AGENT_VERSION, {"python_upgrade_pending": False}))
        self.assertFalse(WebServer._agent_needs_update(AGENT_VERSION, {}))  # 旧 Agent (未報告) は従来どおり


class TestAgentVersionConsistency(unittest.TestCase):
    def test_agent_fallback_version_matches_ssot(self):
        content = (REPO_ROOT / "src" / "web" / "static" / "agent.py").read_text(encoding="utf-8")
        self.assertIn(f'AGENT_VERSION = "{AGENT_VERSION}"', content)

    def test_setup_scripts_use_agent_python_image(self):
        image = agent_mod.AGENT_PYTHON_IMAGE
        for rel in ("src/web/static/setup-worker.sh", "src/web/static/setup-worker.ps1"):
            self.assertIn(image, (REPO_ROOT / rel).read_text(encoding="utf-8"), rel)


class TestVolunteerFilesAreInSync(unittest.TestCase):
    """配信用 (src/web/static/volunteer) と同梱用 (worker/) のボランティアツールが食い違わないこと"""

    def test_copies_are_identical(self):
        for name in ("volunteer_worker.py", "run_volunteer.bat", "run_volunteer.sh", "run_volunteer_gui.ps1"):
            self.assertTrue(
                filecmp.cmp(REPO_ROOT / "worker" / name, REPO_ROOT / "src" / "web" / "static" / "volunteer" / name, shallow=False),
                name,
            )

    def test_config_json_reads_tolerate_bom(self):
        bat = (REPO_ROOT / "worker" / "run_volunteer.bat").read_text(encoding="utf-8")
        self.assertNotIn("encoding='utf-8')", bat)
        self.assertIn("encoding='utf-8-sig'", bat)
        ps1 = (REPO_ROOT / "worker" / "run_volunteer_gui.ps1").read_text(encoding="utf-8")
        self.assertNotIn("Set-Content -Path $ConfigPath", ps1)


class TestUpdateScriptCopiesAreInSync(unittest.TestCase):
    def test_static_update_sh_matches_root(self):
        self.assertTrue(filecmp.cmp(REPO_ROOT / "update.sh", REPO_ROOT / "src" / "web" / "static" / "update.sh", shallow=False))


class TestStdlibZstdLogCompression(unittest.TestCase):
    def test_archive_is_compressed_with_stdlib_zstd(self):
        from src.utils import log_handler
        if log_handler.zstd is None:
            self.skipTest("compression.zstd is unavailable on this Python build")
        with tempfile.TemporaryDirectory() as d:
            archive = Path(d) / "bot-archive.log"
            payload = ("ログ行 line\n" * 5000).encode("utf-8")
            archive.write_bytes(payload)
            with patch.object(log_handler.subprocess, "run", side_effect=AssertionError("CLI fallback must not be used")):
                self.assertTrue(log_handler.compress_archive_worker(archive))
            zst_files = list(Path(d).glob("bot-archive-*.log.zst"))
            self.assertEqual(len(zst_files), 1)
            self.assertEqual(log_handler.zstd.decompress(zst_files[0].read_bytes()), payload)
            self.assertEqual(archive.stat().st_size, 0)
            self.assertEqual(list(Path(d).glob("*.tmp")), [])


class TestCoeiroinkOnFinishCallback(unittest.IsolatedAsyncioTestCase):
    async def test_partial_wrapped_async_callback_is_awaited(self):
        from src.tts.coeiroink_models import CoeiroinkModelManager
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        mgr = CoeiroinkModelManager(model_dir=tmp.name)
        called = []

        async def finish(tag):
            called.append(tag)

        status = {"speakers": [], "summary": {"installed_styles": 0, "total_styles": 0}}
        with patch.object(mgr, "get_status", return_value=status), \
                patch.object(mgr, "get_official_speakers", return_value=[]):
            await mgr.download_all(on_finish=functools.partial(finish, "done"))
        self.assertEqual(called, ["done"])


if __name__ == "__main__":
    unittest.main()
