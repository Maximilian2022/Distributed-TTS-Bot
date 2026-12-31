"""ディスクの空きが少ないときのキャッシュ整理 (削除の順番・設定の反映) と、モデル転送の一時ファイルの掃除"""
import importlib.util
import os
import shutil
import sys
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

from src.cache_manager import CacheManager
from src.config import AppConfig, load_cache_limits
from src.ha_watchdog import HAWatchdog
from src.utils.disk_guard import is_disk_tight, min_free_reserve_bytes

GB = 1024 ** 3
MB = 1024 ** 2
DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])


def _fill(directory: Path, count: int, size: int = 100 * MB) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        path = directory / f"{i:03d}.wav"
        with open(path, "wb") as f:
            f.truncate(size)  # 疎ファイルなので実際のディスクは使わない
        os.utime(path, (1_700_000_000 + i, 1_700_000_000 + i))


def _size(directory: Path) -> int:
    return sum(p.stat().st_size for p in directory.rglob("*.wav"))


class _DiskCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.cloud = self.root / "cache"
        self.local = self.root / "cache_voicevox"
        self.clone = self.root / "cache_voice_clone"

    def fake_disk(self, others: int, total: int = 70 * GB):
        """キャッシュ以外が others バイト使っているディスク"""
        def usage(_path):
            used = others + _size(self.cloud) + _size(self.local) + _size(self.clone)
            return DiskUsage(total, used, total - used)
        return patch("shutil.disk_usage", side_effect=usage)

    def free(self, others: int, total: int = 70 * GB) -> int:
        return total - others - _size(self.cloud) - _size(self.local) - _size(self.clone)


class TestCacheOrder(_DiskCase):
    def setUp(self):
        super().setUp()
        _fill(self.cloud, 60)
        _fill(self.local, 60)
        self.manager = CacheManager(
            cache_dir=str(self.cloud), voicevox_cache_dir=str(self.local), clone_cache_dir=str(self.clone)
        )
        self.before = _size(self.cloud)

    async def test_enough_space_deletes_nothing(self):
        with self.fake_disk(45 * GB):
            for provider in (None, "azure", "voicevox"):
                await self.manager.enforce_capacity_limit(provider)
        self.assertEqual((_size(self.cloud), _size(self.local)), (self.before, self.before))

    async def test_local_audio_goes_first(self):
        # 定期の整理でも、クラウドの音声を保存した直後の整理でも、クラウドの音声は残る
        for provider in (None, "azure", "google", "edge"):
            with self.subTest(provider=provider):
                _fill(self.local, 60)
                with self.fake_disk(55 * GB):
                    await self.manager.enforce_capacity_limit(provider)
                self.assertEqual(_size(self.cloud), self.before)
                self.assertLess(_size(self.local), self.before)
                self.assertGreaterEqual(self.free(55 * GB), min_free_reserve_bytes(70 * GB))
                self.assertFalse((self.local / "000.wav").exists())
                self.assertTrue((self.local / "059.wav").exists())

    async def test_cloud_audio_goes_last_when_still_short(self):
        with self.fake_disk(60 * GB):
            await self.manager.enforce_capacity_limit("azure")
        self.assertLessEqual(_size(self.local), 100 * MB)
        self.assertLess(_size(self.cloud), self.before)
        self.assertGreater(_size(self.cloud), 0)
        self.assertGreaterEqual(self.free(60 * GB), min_free_reserve_bytes(70 * GB))

    async def test_configured_limit_only_touches_its_own_cache(self):
        self.manager.max_size_bytes, self.manager.target_size_bytes = 3 * GB, 2 * GB
        with self.fake_disk(10 * GB):
            await self.manager.enforce_capacity_limit("azure")
        self.assertLessEqual(_size(self.cloud), 2 * GB)
        self.assertEqual(_size(self.local), self.before)

    def test_unknown_disk_is_not_tight(self):
        with patch("shutil.disk_usage", side_effect=OSError):
            self.assertFalse(is_disk_tight(self.cloud))


class TestStandbyGuard(_DiskCase):
    def setUp(self):
        super().setUp()
        self.watchdog = HAWatchdog.__new__(HAWatchdog)
        self.watchdog.db_path = self.root / "data" / "bot.db"
        self.watchdog.db_path.parent.mkdir()
        _fill(self.cloud, 60)
        _fill(self.local, 60)
        self.before = _size(self.cloud)

    def test_local_audio_goes_first(self):
        with self.fake_disk(55 * GB):
            self.assertGreater(self.watchdog._enforce_local_cache_limits(), 0)
        self.assertEqual(_size(self.cloud), self.before)
        self.assertGreaterEqual(self.free(55 * GB), min_free_reserve_bytes(70 * GB))

    def test_uses_configured_limits(self):
        cfg = AppConfig()
        cfg.cache_max_size_bytes, cfg.cache_target_size_bytes = 3 * GB, 2 * GB
        with self.fake_disk(10 * GB), patch("src.ha_watchdog.load_cache_limits", return_value=cfg):
            self.watchdog._enforce_local_cache_limits()
        self.assertLessEqual(_size(self.cloud), 2 * GB)
        self.assertEqual(_size(self.local), self.before)


class TestLoadCacheLimits(_DiskCase):
    def _load(self, text: str) -> AppConfig:
        path = self.root / "config.yaml"
        path.write_text(text, encoding="utf-8")
        return load_cache_limits(str(path))

    def test_reads_only_given_values(self):
        cfg = self._load("storage:\n  cache_max_size_bytes: 123\n")
        self.assertEqual(cfg.cache_max_size_bytes, 123)
        self.assertEqual(cfg.voicevox_cache_max_size_bytes, AppConfig().voicevox_cache_max_size_bytes)

    def test_falls_back_to_defaults(self):
        for text in ("", "storage:\n", "storage:\n  cache_max_size_bytes: abc\n", "storage: ["):
            with self.subTest(text=text):
                self.assertEqual(self._load(text).cache_max_size_bytes, AppConfig().cache_max_size_bytes)
        self.assertEqual(load_cache_limits(str(self.root / "none.yaml")).cache_max_size_bytes, AppConfig().cache_max_size_bytes)


class TestStaleModelTars(_DiskCase):
    def test_only_own_files_are_removed(self):
        with patch.object(sys, "argv", ["agent.py"]):
            path = Path(__file__).resolve().parent.parent / "src" / "web" / "static" / "agent.py"
            spec = importlib.util.spec_from_file_location("agent_stale_tar_test", path)
            agent = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(agent)
        own = self.root / f"{agent.MODEL_TAR_PREFIX}abc.tar"
        other = self.root / "tmpabc.tar"
        own.write_bytes(b"x")
        other.write_bytes(b"x")
        with patch("tempfile.gettempdir", return_value=str(self.root)):
            self.assertEqual(agent.cleanup_stale_model_tars(), 1)
            self.assertEqual(agent.cleanup_stale_model_tars(), 0)
        self.assertFalse(own.exists())
        self.assertTrue(other.exists())


if __name__ == "__main__":
    unittest.main()
