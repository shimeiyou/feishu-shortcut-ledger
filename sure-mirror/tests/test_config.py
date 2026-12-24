"""config.py: the one env-file parser and the `get` CLI sure-ctl calls (temp files only, no network)."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import config  # noqa: E402
import test_sync  # noqa: E402  (module import: importing the class would run its tests twice)

CLI = str(HERE.parent / "config.py")


def get(key, env_file=None, home=None):
    args = [sys.executable, CLI, "get", key] + (["--env-file", str(env_file)] if env_file else [])
    env = dict(os.environ, HOME=str(home)) if home else None
    return subprocess.run(args, capture_output=True, text=True, env=env, check=False)


class ConfigGetTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        self.path = self.dir / "sure-ledger.env"

    def test_atomic_write_ignores_existing_temp_paths(self):
        old = self.dir / (self.path.name + ".tmp")
        sentinel = self.dir / "sentinel"
        sentinel.write_text("untouched")
        old.write_text("old")
        old.chmod(0o644)
        for symlink in (False, True):
            if symlink:
                old.unlink()
                old.symlink_to(sentinel)
            config.atomic_write_0600(self.path, "private")
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.path.read_text(), "private")
            self.assertEqual(sentinel.read_text(), "untouched")
        existing = self.dir / "existing"
        existing.mkdir()
        with self.assertRaises(OSError):
            config.atomic_write_0600(existing, "private")
        self.assertEqual(list(self.dir.glob("existing.*.tmp")), [])

    def test_matches_the_sync_parser(self):
        for line, want in test_sync.SureEnvTest.CASES:
            key = line.split("=", 1)[0]
            with self.subTest(line=line):
                self.path.write_text(line + "\n", encoding="utf-8")
                p = get(key, self.path)
                self.assertEqual((p.returncode, p.stdout), (0, want))
                self.assertEqual(config.read_env(self.path)[key], want)

    def test_last_line_wins(self):
        self.path.write_text("SURE_PORT=3000\n# SURE_PORT=1\n  SURE_PORT='3456'\n", encoding="utf-8")
        self.assertEqual(get("SURE_PORT", self.path).stdout, "3456")

    def test_unset_key_and_missing_file_print_nothing(self):
        self.path.write_text("SURE_PORT=3000\n", encoding="utf-8")
        for p in (get("SURE_LAN_BIND", self.path), get("SURE_PORT", self.dir / "missing.env")):
            self.assertEqual((p.returncode, p.stdout), (0, ""))

    def test_default_path_is_under_home(self):
        home = self.dir / "home"
        (home / ".config").mkdir(parents=True)
        (home / ".config/sure-ledger.env").write_text('SURE_PORT="3456" # web\n', encoding="utf-8")
        p = get("SURE_PORT", home=home)
        self.assertEqual((p.returncode, p.stdout), (0, "3456"))

    def test_rejects_bad_key(self):
        for bad in ("", "A-B", "1A", "A B", "A=B"):
            with self.subTest(key=bad):
                p = get(bad, self.path)
                self.assertEqual((p.returncode, p.stdout), (2, ""))

    @unittest.skipIf(os.geteuid() == 0, "root ignores file permissions")
    def test_unreadable_file_is_an_error_not_unset(self):
        self.path.write_text("SURE_PORT=3000\n", encoding="utf-8")
        self.path.chmod(0)
        self.addCleanup(self.path.chmod, 0o600)
        p = get("SURE_PORT", self.path)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(p.stdout, "")


if __name__ == "__main__":
    unittest.main()
