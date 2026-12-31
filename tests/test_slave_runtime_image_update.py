"""HA Standby Slave の Docker イメージ (Python ランタイム) 自動追従のテスト"""
import json
import os
import shutil
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.ha_watchdog import HAWatchdog
from src.utils import runtime_image

FAKE_DOCKER = textwrap.dedent("""\
    #!/bin/sh
    echo "$*" >> "$FAKE_LOG"
    case "$1" in
      pull) [ "${FAKE_PULL_RC:-0}" = 0 ] && echo "${FAKE_NEW_ID:-sha256:old}" > "$FAKE_LOG.id"; exit "${FAKE_PULL_RC:-0}" ;;
      image) [ "$2" = inspect ] && { cat "$FAKE_LOG.id" 2>/dev/null || echo "sha256:old"; } ;;
      run) printf '%s\\n' "$FAKE_FP" ;;
      ps) [ -n "${FAKE_RUNNING:-}" ] && echo "$FAKE_RUNNING" ;;
      compose) exit 0 ;;
    esac
    exit 0
""")


@unittest.skipUnless(shutil.which("sh"), "sh is required")
class TestSlaveImageUpdateScript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name) / "ttsbot-slave"
        (self.work / "data").mkdir(parents=True)
        bindir = Path(self.tmp.name) / "bin"
        bindir.mkdir()
        docker = bindir / "docker"
        docker.write_text(FAKE_DOCKER)
        docker.chmod(docker.stat().st_mode | stat.S_IEXEC)
        self.log = Path(self.tmp.name) / "docker.log"
        self.env = {"PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_LOG": str(self.log)}
        (self.work / "docker-compose.slave.yml").write_text("services: {}\n")
        self.script = runtime_image.build_slave_image_update_script(
            "madpiero/ttsbot:latest", "abc123", "ttsbot-slave", str(self.work), f"{self.work}/docker-compose.slave.yml"
        )

    def _run(self, **env):
        proc = subprocess.run(["sh", "-c", self.script], env={**self.env, **env}, capture_output=True, text=True, timeout=30)
        result = json.loads((self.work / "data" / runtime_image.IMAGE_UPDATE_RESULT_NAME).read_text())
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return proc.returncode, result, calls

    def test_recreates_app_then_watchdog_when_fingerprint_matches(self):
        rc, result, calls = self._run(FAKE_FP="abc123")
        self.assertEqual((rc, result["status"], result["fingerprint"]), (0, "ok", "abc123"))
        compose_calls = [c for c in calls if c.startswith("compose ")]
        self.assertEqual(len(compose_calls), 2)
        self.assertIn("--profile active up --no-start --no-deps --force-recreate app", compose_calls[0])
        self.assertIn("up -d --no-deps --force-recreate standby-watchdog", compose_calls[1])  # watchdog は最後
        self.assertIn(f"--project-directory {self.work}", compose_calls[0])
        self.assertFalse([c for c in calls if c.startswith("image rm")])  # イメージが変わっていなければ消さない

    def test_removes_only_the_previous_image_after_update(self):
        rc, result, calls = self._run(FAKE_FP="abc123", FAKE_NEW_ID="sha256:new")
        self.assertEqual((rc, result["status"]), (0, "ok"))
        self.assertEqual([c for c in calls if c.startswith("image rm")], ["image rm sha256:old"])
        self.assertGreater(calls.index("image rm sha256:old"), max(i for i, c in enumerate(calls) if c.startswith("compose ")))
        self.assertFalse([c for c in calls if "prune" in c])

    def test_mismatch_keeps_previous_image(self):
        _, _, calls = self._run(FAKE_FP="old999", FAKE_NEW_ID="sha256:new")
        self.assertFalse([c for c in calls if c.startswith("image rm")])

    def test_does_nothing_when_docker_hub_image_is_not_updated_yet(self):
        rc, result, calls = self._run(FAKE_FP="old999")
        self.assertEqual((rc, result["status"]), (3, "image_mismatch"))
        self.assertIn("old999", result["detail"])
        self.assertFalse([c for c in calls if c.startswith("compose ")])

    def test_legacy_image_without_fingerprint_is_mismatch(self):
        rc, result, _ = self._run(FAKE_FP="")
        self.assertEqual((rc, result["status"]), (3, "image_mismatch"))

    def test_never_touches_a_running_app(self):
        rc, result, calls = self._run(FAKE_FP="abc123", FAKE_RUNNING="deadbeef")
        self.assertEqual((rc, result["status"]), (4, "skipped_active"))
        self.assertFalse([c for c in calls if c.startswith("compose ")])

    def test_missing_compose_file_stops_before_pull(self):
        (self.work / "docker-compose.slave.yml").unlink()
        rc, result, calls = self._run(FAKE_FP="abc123")
        self.assertEqual((rc, result["status"]), (7, "compose_file_missing"))
        self.assertEqual(calls, [])

    def test_pull_failure(self):
        rc, result, _ = self._run(FAKE_FP="abc123", FAKE_PULL_RC="1")
        self.assertEqual((rc, result["status"]), (1, "pull_failed"))


class TestUpdaterIsNotMistakenForApp(unittest.TestCase):
    def test_find_app_containers_skips_image_updater_helper(self):
        from src.ha_watchdog import DockerSocketClient
        containers = [
            {"Id": "app1", "Names": ["/ttsbot-app"], "Labels": {}},
            {"Id": "helper1", "Names": ["/ttsbot-slave-image-updater-1"], "Labels": {"ttsbot.role": "slave-image-updater"}},
            {"Id": "helper2", "Names": ["/ttsbot-slave-image-updater-2"]},
        ]
        client = DockerSocketClient("/tmp/none.sock")
        with patch.object(client, "_send_request", return_value=(200, json.dumps(containers).encode())):
            self.assertEqual([c["Id"] for c in client.find_app_containers()], ["app1"])


class TestRuntimeImageHelpers(unittest.TestCase):
    def test_fingerprint_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "fp")
            self.assertEqual(runtime_image.read_runtime_fingerprint(p), "")
            Path(p).write_text("abcd\n")
            self.assertEqual(runtime_image.read_runtime_fingerprint(p), "abcd")

    def test_posix_host_path(self):
        self.assertTrue(runtime_image.is_posix_host_path("/root/ttsbot-slave"))
        for bad in ("", "/", "/work", "/work/x", "C:\\Users\\a\\ttsbot-slave", "relative/path"):
            self.assertFalse(runtime_image.is_posix_host_path(bad), bad)

    def test_dockerfile_bakes_fingerprint(self):
        dockerfile = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("/app/.runtime_fingerprint", dockerfile)
        self.assertIn(runtime_image.RUNTIME_FINGERPRINT_PATH, dockerfile)
        # 指紋の元ファイルがビルドコンテキストから除外されていると CI のビルドが失敗する
        ignored = {line.strip() for line in (Path(__file__).resolve().parent.parent / ".dockerignore").read_text(encoding="utf-8").splitlines()}
        self.assertNotIn("Dockerfile", ignored)
        self.assertNotIn("requirements.txt", ignored)


class TestWatchdogImageUpdateDecision(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        wd = HAWatchdog.__new__(HAWatchdog)
        wd.runtime_fingerprint = "old"
        wd.python_version = "3.14.10"
        wd.auto_image_update = True
        wd.image_update_settle_seconds = 300.0
        wd.image_update_stagger_seconds = 600.0
        wd.image_update_retry_seconds = 1800.0
        wd.image_update_helper_image = "docker:cli"
        wd.image_update_attempt_file = Path(self.tmp.name) / "attempt.json"
        wd.image_update_result_file = Path(self.tmp.name) / runtime_image.IMAGE_UPDATE_RESULT_NAME
        wd._pending_runtime_fp = None
        wd._pending_runtime_fp_since = 0.0
        wd._image_update_thread = None
        wd.image_update_status = ""
        wd.current_state = "standby"
        wd.priority = 1
        wd.docker = MagicMock()
        wd.docker.has_running_active_containers.return_value = False
        self.wd = wd
        self.data = {"runtime_fingerprint": "new", "python_version": "3.15.3"}

    def test_waits_settle_time_then_allows(self):
        self.assertEqual(self.wd._image_update_blocked_reason(self.data, "new", 1000.0), "settling")
        self.assertEqual(self.wd._image_update_blocked_reason(self.data, "new", 1299.0), "settling")
        self.assertIsNone(self.wd._image_update_blocked_reason(self.data, "new", 1300.0))

    def test_lower_priority_waits_longer(self):
        self.wd.priority = 2
        self.wd._image_update_blocked_reason(self.data, "new", 1000.0)
        self.assertEqual(self.wd._image_update_blocked_reason(self.data, "new", 1300.0), "settling")
        self.assertIsNone(self.wd._image_update_blocked_reason(self.data, "new", 1900.0))

    def test_blocked_states(self):
        self.assertEqual(self.wd._image_update_blocked_reason(self.data, "old", 0), "up_to_date")
        self.wd.current_state = "active"
        self.assertEqual(self.wd._image_update_blocked_reason(self.data, "new", 0), "not_standby")
        self.wd.current_state = "standby"
        self.assertEqual(self.wd._image_update_blocked_reason({**self.data, "is_updating": True}, "new", 0), "not_standby")
        self.wd.auto_image_update = False
        self.assertEqual(self.wd._image_update_blocked_reason(self.data, "new", 0), "disabled")

    def test_backoff_and_running_app(self):
        self.wd.image_update_attempt_file.write_text(json.dumps({"fingerprint": "new", "ts": 1200.0}))
        self.wd._image_update_blocked_reason(self.data, "new", 0.0)
        self.assertEqual(self.wd._image_update_blocked_reason(self.data, "new", 1300.0), "backoff")
        self.assertEqual(self.wd._image_update_blocked_reason(self.data, "new", 3000.0), None)
        self.wd.docker.has_running_active_containers.return_value = True
        self.assertEqual(self.wd._image_update_blocked_reason(self.data, "new", 3000.0), "app_running")

    def test_maybe_update_records_attempt_and_starts_helper_thread(self):
        self.wd._pending_runtime_fp, self.wd._pending_runtime_fp_since = "new", 0.0
        with patch.object(self.wd, "_launch_image_update_helper", return_value=True) as launch:
            self.wd._maybe_update_runtime_image(self.data, 5000.0)
            self.wd._image_update_thread.join(5)
        launch.assert_called_once_with("new")
        self.assertEqual(json.loads(self.wd.image_update_attempt_file.read_text())["fingerprint"], "new")

    def test_old_master_without_fingerprint_is_ignored(self):
        with patch.object(self.wd, "_launch_image_update_helper") as launch:
            self.wd._maybe_update_runtime_image({}, 5000.0)
        launch.assert_not_called()

    def _labels(self, work_dir="/root/ttsbot-slave"):
        return {"Config": {"Image": "madpiero/ttsbot:latest", "Labels": {
            "com.docker.compose.project": "ttsbot-slave",
            "com.docker.compose.project.working_dir": work_dir,
            "com.docker.compose.project.config_files": f"{work_dir}/docker-compose.slave.yml",
        }}}

    def test_launch_helper_mounts_project_dir_at_same_path(self):
        self.wd.docker.inspect_container.return_value = self._labels()
        self.wd.docker.ensure_image.return_value = True
        self.wd.docker.create_and_start_container.return_value = "c" * 64
        with patch.dict(os.environ, {"TTSBOT_IMAGE": "madpiero/ttsbot:latest"}):
            self.assertTrue(self.wd._launch_image_update_helper("new"))
        name, payload = self.wd.docker.create_and_start_container.call_args.args
        self.assertTrue(name.startswith("ttsbot-slave-image-updater-"))
        self.assertIn({"Type": "bind", "Source": "/root/ttsbot-slave", "Target": "/root/ttsbot-slave"}, payload["HostConfig"]["Mounts"])
        self.assertNotIn("Binds", payload["HostConfig"])  # Binds は存在しないホストパスを勝手に作るため使わない
        self.assertTrue(payload["HostConfig"]["AutoRemove"])
        self.assertIn("EXPECTED=new", payload["Cmd"][2])
        self.assertEqual(self.wd.image_update_status, "updating")

    def test_launch_looks_itself_up_by_container_id(self):
        self.wd.docker.inspect_container.return_value = None
        with patch.object(runtime_image, "own_container_ref", return_value="a" * 64):
            self.assertFalse(self.wd._launch_image_update_helper("new"))
        self.wd.docker.inspect_container.assert_called_once_with("a" * 64)
        self.assertEqual(self.wd.image_update_status, "no_compose_labels")

    def test_own_container_ref(self):
        cid, other = "8f" * 32, "1c" * 32
        path = Path(self.wd.image_update_result_file).parent / "mountinfo"
        with patch("socket.gethostname", return_value="old-hostname"):
            for root in ("/var/lib/docker", "/home/u/.local/share/docker"):
                path.write_text(
                    f"1385 1308 8:1 {root}/containers/{other}/data /mnt/x rw - ext4 /dev/sda1 rw\n"
                    f"1386 1308 8:1 {root}/containers/{cid}/hostname /etc/hostname rw,relatime - ext4 /dev/sda1 rw\n"
                )
                self.assertEqual(runtime_image.own_container_ref(str(path)), cid)
            path.write_text("1386 1308 8:1 / /etc rw - ext4 /dev/sda1 rw\n")
            self.assertEqual(runtime_image.own_container_ref(str(path)), "old-hostname")
            self.assertEqual(runtime_image.own_container_ref(str(path) + ".missing"), "old-hostname")

    def test_launch_refuses_windows_paths(self):
        self.wd.docker.inspect_container.return_value = self._labels("C:\\Users\\a\\ttsbot-slave")
        self.assertFalse(self.wd._launch_image_update_helper("new"))
        self.assertEqual(self.wd.image_update_status, "unsupported_host_path")
        self.wd.docker.create_and_start_container.assert_not_called()

    def test_result_reporting(self):
        self.wd.image_update_result_file.write_text(json.dumps({"status": "image_mismatch", "fingerprint": "new", "detail": "x"}))
        self.wd._report_last_image_update_result()
        self.assertEqual(self.wd.image_update_status, "image_mismatch")
        self.assertTrue(json.loads(self.wd.image_update_result_file.read_text())["reported"])
        # ok は作り直された新しい watchdog (指紋が一致) だけが報告する
        self.wd.image_update_status = ""
        self.wd.image_update_result_file.write_text(json.dumps({"status": "ok", "fingerprint": "new"}))
        self.wd._report_last_image_update_result()
        self.assertEqual(self.wd.image_update_status, "")
        self.wd.runtime_fingerprint = "new"
        self.wd._report_last_image_update_result()
        self.assertEqual(self.wd.image_update_status, "ok")


if __name__ == "__main__":
    unittest.main()
