import unittest
from unittest.mock import patch, MagicMock, AsyncMock
import json
import os

from src.ha_watchdog import DockerSocketClient, HAWatchdog


class TestDockerSocketClient(unittest.TestCase):
    def setUp(self):
        self.client = DockerSocketClient("/tmp/fake_docker.sock")

    def test_find_tunnel_containers(self):
        mock_containers = [
            {"Id": "tunnel1234567890", "Names": ["/ttsbot-slave-tunnel"]},
            {"Id": "tunnel_standalone", "Names": ["/tunnel"]},
            {"Id": "app1234567890", "Names": ["/ttsbot-app"]},
            {"Id": "watchdog123456", "Names": ["/ttsbot-slave-standby-watchdog-1"]},
            {"Id": "worker123456", "Names": ["/ttsworker-agent"]},
            {"Id": "other_tunnel", "Names": ["/other_proxy_tunnel"]},
        ]
        with patch.object(self.client, "_send_request", return_value=(200, json.dumps(mock_containers).encode())):
            results = self.client.find_tunnel_containers()
            ids = [c["Id"] for c in results]
            self.assertIn("tunnel1234567890", ids)
            self.assertIn("tunnel_standalone", ids)
            self.assertNotIn("app1234567890", ids)
            self.assertNotIn("watchdog123456", ids)
            self.assertNotIn("worker123456", ids)

    def test_find_app_containers(self):
        mock_containers = [
            {"Id": "tunnel1234567890", "Names": ["/ttsbot-slave-tunnel"]},
            {"Id": "app1234567890", "Names": ["/ttsbot-app"]},
            {"Id": "watchdog123456", "Names": ["/ttsbot-slave-standby-watchdog-1"]},
        ]
        with patch.object(self.client, "_send_request", return_value=(200, json.dumps(mock_containers).encode())):
            results = self.client.find_app_containers()
            ids = [c["Id"] for c in results]
            self.assertIn("app1234567890", ids)
            self.assertNotIn("tunnel1234567890", ids)
            self.assertNotIn("watchdog123456", ids)


class TestHAWatchdogTunnelFailover(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env_patch = patch.dict(os.environ, {
            "TTSBOT_MASTER_URL": "http://192.168.1.245:8088",
            "TTSBOT_HA_SECRET": "test_secret",
            "CLOUDFLARE_TUNNEL_TOKEN": "eyJhIjoidGVzdCJ9",
        })
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()

    async def test_promote_and_demote_with_tunnel(self):
        with patch("src.ha_watchdog.DockerSocketClient.is_available", return_value=False):
            watchdog = HAWatchdog()
            self.assertTrue(watchdog.has_tunnel)

            # 1. 昇格 (promote_to_active)
            mock_proc = MagicMock()
            mock_proc.returncode = 0
            mock_proc.communicate = AsyncMock(return_value=(b"", b""))

            with patch("asyncio.create_subprocess_exec", return_value=mock_proc) as mock_exec:
                await watchdog.promote_to_active()
                self.assertEqual(watchdog.current_state, "active")

                # コマンド引数に app と tunnel の両方が含まれていること
                mock_exec.assert_called_once()
                args = mock_exec.call_args[0]
                self.assertIn("app", args)
                self.assertIn("tunnel", args)
                self.assertIn("--profile", args)
                self.assertIn("active", args)

            # 2. 降格 (demote_to_standby)
            with patch("asyncio.create_subprocess_exec", return_value=mock_proc) as mock_exec:
                await watchdog.demote_to_standby()
                self.assertEqual(watchdog.current_state, "standby")

                # コマンド引数に app と tunnel の両方が含まれていること
                mock_exec.assert_called_once()
                args = mock_exec.call_args[0]
                self.assertIn("app", args)
                self.assertIn("tunnel", args)
                self.assertIn("stop", args)

    async def test_promote_and_demote_without_tunnel(self):
        with patch.dict(os.environ, {"CLOUDFLARE_TUNNEL_TOKEN": "", "TUNNEL_TOKEN": ""}), \
             patch("src.ha_watchdog.DockerSocketClient.is_available", return_value=False):
            watchdog = HAWatchdog()
            self.assertFalse(watchdog.has_tunnel)

            mock_proc = MagicMock()
            mock_proc.returncode = 0
            mock_proc.communicate = AsyncMock(return_value=(b"", b""))

            # 1. 昇格 (promote_to_active)
            with patch("asyncio.create_subprocess_exec", return_value=mock_proc) as mock_exec:
                await watchdog.promote_to_active()
                self.assertEqual(watchdog.current_state, "active")

                # tunnel は含まれず app のみであること
                mock_exec.assert_called_once()
                args = mock_exec.call_args[0]
                self.assertIn("app", args)
                self.assertNotIn("tunnel", args)

            # 2. 降格 (demote_to_standby)
            with patch("asyncio.create_subprocess_exec", return_value=mock_proc) as mock_exec:
                await watchdog.demote_to_standby()
                self.assertEqual(watchdog.current_state, "standby")

                args = mock_exec.call_args[0]
                self.assertIn("app", args)
                self.assertNotIn("tunnel", args)

    async def test_socket_fallback_with_tunnel(self):
        """CLI コマンドが失敗した際の Unix Socket フォールバック動作テスト"""
        with patch.object(DockerSocketClient, "is_available", return_value=True):
            watchdog = HAWatchdog()
            self.assertTrue(watchdog.has_tunnel)

            # CLI を失敗させる
            with patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError("docker not found")), \
                 patch.object(watchdog.docker, "find_app_containers", return_value=[{"Id": "app_cid"}]), \
                 patch.object(watchdog.docker, "find_tunnel_containers", return_value=[{"Id": "tunnel_cid"}]), \
                 patch.object(watchdog.docker, "start_container", return_value=True) as mock_start, \
                 patch.object(watchdog.docker, "stop_container", return_value=True) as mock_stop:

                # 昇格
                await watchdog.promote_to_active()
                self.assertEqual(watchdog.current_state, "active")
                mock_start.assert_any_call("app_cid")
                mock_start.assert_any_call("tunnel_cid")

                # 降格
                await watchdog.demote_to_standby()
                self.assertEqual(watchdog.current_state, "standby")
                mock_stop.assert_any_call("app_cid", timeout_sec=5)
                mock_stop.assert_any_call("tunnel_cid", timeout_sec=5)

    async def test_reconcile_and_preempt_demote_after_restart(self):
        """Watchdog 再起動後に既存 Slave app/tunnel が起動中なら Active 復元し、Master 健全時に即切り戻すこと"""
        running_containers = [
            {"Id": "app_running_1", "Names": ["/ttsbot-app"], "State": "running", "Status": "Up 3 hours"},
            {"Id": "tunnel_running_1", "Names": ["/ttsbot-slave-tunnel"], "State": "running", "Status": "Up 3 hours"},
            {"Id": "wd_1", "Names": ["/ttsbot-slave-standby-watchdog-1"], "State": "running", "Status": "Up 3 hours"},
        ]
        with patch.dict(os.environ, {"CLOUDFLARE_TUNNEL_TOKEN": "", "TUNNEL_TOKEN": ""}), \
             patch.object(DockerSocketClient, "is_available", return_value=True), \
             patch.object(DockerSocketClient, "_send_request", return_value=(200, json.dumps(running_containers).encode())):
            watchdog = HAWatchdog()
            # 初期状態は standby でも Docker Socket 上の稼働中コンテナから active を復元すること
            await watchdog._reconcile_initial_state()
            self.assertEqual(watchdog.current_state, "active")

            # has_tunnel が False でも稼働中の ttsbot-slave-tunnel を取りこぼさず停止すること
            with patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError("no cli")), \
                 patch.object(watchdog.docker, "stop_container", return_value=True) as mock_stop:
                await watchdog.demote_to_standby()
                self.assertEqual(watchdog.current_state, "standby")
                mock_stop.assert_any_call("app_running_1", timeout_sec=5)
                mock_stop.assert_any_call("tunnel_running_1", timeout_sec=5)

    async def test_run_loop_demotes_running_containers_even_if_state_standby(self):
        """run_loop 中に current_state=='standby' でも稼働中 app/tunnel があれば Master 健全時に即 demote すること"""
        running_containers = [
            {"Id": "app_running_2", "Names": ["/ttsbot-app"], "State": "running", "Status": "Up 10 minutes"},
        ]
        with patch.object(DockerSocketClient, "is_available", return_value=True), \
             patch.object(DockerSocketClient, "_send_request", return_value=(200, json.dumps(running_containers).encode())):
            watchdog = HAWatchdog()
            watchdog.check_interval = 0.01

            def _stop_after_one_iter():
                watchdog.running = False
                return True

            with patch.object(watchdog, "probe_master_route_at_startup", return_value="lan"), \
                 patch.object(watchdog, "sync_db_snapshot", return_value=True), \
                 patch.object(watchdog, "sync_state_files_snapshot", return_value=True), \
                 patch.object(watchdog, "is_master_healthy", side_effect=_stop_after_one_iter), \
                 patch.object(watchdog, "_reconcile_initial_state", new=AsyncMock()), \
                 patch.object(watchdog, "demote_to_standby", new=AsyncMock()) as mock_demote:
                # 強制的に current_state="standby" のままループ開始しても実コンテナ稼働を検知して demote されること
                watchdog.current_state = "standby"
                await watchdog.run_loop()
                mock_demote.assert_awaited_once()



class TestHAWatchdogAutoUpdate(unittest.TestCase):
    def setUp(self):
        import tempfile
        # コード更新時刻・ハッシュの永続化ファイルをテストごとに分離 (前回実行の更新時刻で 60 秒クールダウンに掛からないように)
        self._tmp = tempfile.TemporaryDirectory()
        self.env_patch = patch.dict(os.environ, {
            "TTSBOT_MASTER_URL": "http://192.168.1.245:8088",
            "TTSBOT_HA_SECRET": "test_secret",
            "TTSBOT_LOCAL_DB_PATH": os.path.join(self._tmp.name, "bot.db"),
        })
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self._tmp.cleanup()

    def test_code_update_detection(self):
        with patch("src.ha_watchdog.DockerSocketClient.is_available", return_value=False):
            watchdog = HAWatchdog()
            watchdog.current_code_hash = "old_hash_12345"

            mock_response_data = {
                "status": "ok",
                "is_active": True,
                "code_hash": "new_hash_67890",
                "force_update": False,
            }

            mock_resp = MagicMock()
            mock_resp.status = 200
            mock_resp.read.return_value = json.dumps(mock_response_data).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp

            import time as _time
            t0 = _time.time()
            with patch("urllib.request.urlopen", return_value=mock_resp), \
                 patch.object(watchdog, "sync_code_snapshot") as mock_sync, \
                 patch("src.ha_watchdog.time.time", return_value=t0):
                # 初回検知では取得せず、Master のコードが落ち着くのを待つ (編集途中のコードを配らない)
                self.assertTrue(watchdog.is_master_healthy())
                mock_sync.assert_not_called()
            with patch("urllib.request.urlopen", return_value=mock_resp), \
                 patch.object(watchdog, "sync_code_snapshot") as mock_sync, \
                 patch("src.ha_watchdog.time.time", return_value=t0 + watchdog.code_sync_settle_seconds):
                self.assertTrue(watchdog.is_master_healthy())
                mock_sync.assert_called_once_with("new_hash_67890")

    def test_force_update_skips_settle_wait(self):
        with patch("src.ha_watchdog.DockerSocketClient.is_available", return_value=False):
            watchdog = HAWatchdog()
            watchdog.current_code_hash = "old_hash_12345"
            watchdog.last_code_update_time = 0.0
            mock_resp = MagicMock()
            mock_resp.status = 200
            mock_resp.read.return_value = json.dumps({
                "status": "ok", "is_active": True, "code_hash": "new_hash_67890", "force_update": True,
            }).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            with patch("urllib.request.urlopen", return_value=mock_resp), \
                 patch.object(watchdog, "sync_code_snapshot") as mock_sync:
                self.assertTrue(watchdog.is_master_healthy())
                mock_sync.assert_called_once_with("new_hash_67890")

    def test_sync_code_snapshot(self):
        import io
        import tarfile
        import tempfile
        from pathlib import Path

        with patch("src.ha_watchdog.DockerSocketClient.is_available", return_value=False):
            watchdog = HAWatchdog()
            watchdog.current_code_hash = "old_hash"

            # テスト用 tarball の作成
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                sample_data = b"print('updated code')"
                ti = tarfile.TarInfo(name="src/sample_update.py")
                ti.size = len(sample_data)
                tar.addfile(ti, io.BytesIO(sample_data))
            tar_bytes = buf.getvalue()

            mock_resp = MagicMock()
            mock_resp.status = 200
            mock_resp.read.return_value = tar_bytes
            mock_resp.headers = {"X-Code-Hash": "new_hash"}
            mock_resp.__enter__.return_value = mock_resp

            with tempfile.TemporaryDirectory() as tmpdir:
                fake_src = Path(tmpdir) / "src"
                fake_src.mkdir()
                fake_file = fake_src / "ha_watchdog.py"
                fake_file.write_text("# fake watchdog")

                with patch.dict(os.environ, {"TTSBOT_SRC_DIR": str(fake_src)}), \
                     patch("urllib.request.urlopen", return_value=mock_resp), \
                     patch("os.execv") as mock_execv:

                    # 実行
                    success = watchdog.sync_code_snapshot("new_hash")
                    self.assertTrue(success)
                    self.assertEqual(watchdog.current_code_hash, "new_hash")
                    mock_execv.assert_called_once()
                    self.assertTrue((fake_src / "sample_update.py").exists())
                    self.assertEqual((fake_src / "sample_update.py").read_bytes(), b"print('updated code')")


if __name__ == "__main__":
    unittest.main()
