"""update.sh の古いバックアップの整理"""
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (Path(__file__).resolve().parent.parent / "update.sh").read_text(encoding="utf-8")
FUNCTION = re.search(r"^prune_old_backups\(\) \{\n.*?^\}\n", SCRIPT, re.M | re.S).group(0)


class TestBackupRetention(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.names = [f"202612{day:02d}_120000" for day in range(1, 16)]
        for name in self.names + ["20261201_120000_keep", "manual"]:
            path = self.root / "data_backup" / name
            path.mkdir(parents=True)
            (path / "bot.db").write_text("x")
        (self.root / "data_backup" / "20200101_000000").symlink_to(self.root)

    def run_prune(self, keep=None):
        env = {k: v for k, v in os.environ.items() if k != "TTSBOT_BACKUP_KEEP"}
        if keep is not None:
            env["TTSBOT_BACKUP_KEEP"] = keep
        stubs = "set -euo pipefail\nlog_info() { :; }\nlog_warn() { :; }\n"
        subprocess.run(["bash", "-c", stubs + FUNCTION + "prune_old_backups"], cwd=self.root, env=env, check=True)
        left = {p.name for p in (self.root / "data_backup").iterdir()}
        # 日付_時刻 形式でないものとリンクには触れない
        self.assertLessEqual({"20261201_120000_keep", "manual", "20200101_000000"}, left)
        return sorted(left & set(self.names))

    def test_keeps_latest_ten_by_default(self):
        self.assertEqual(self.run_prune(), self.names[-10:])

    def test_number_can_be_changed(self):
        self.assertEqual(self.run_prune("08"), self.names[-8:])
        self.assertEqual(self.run_prune("30"), self.names[-8:])

    def test_zero_or_invalid_value_deletes_nothing(self):
        for value in ("0", "abc", "-1"):
            with self.subTest(value=value):
                self.assertEqual(self.run_prune(value), self.names)

    def test_no_backup_folder(self):
        with tempfile.TemporaryDirectory() as empty:
            subprocess.run(["bash", "-c", "set -euo pipefail\n" + FUNCTION + "prune_old_backups"], cwd=empty, check=True)


if __name__ == "__main__":
    unittest.main()
