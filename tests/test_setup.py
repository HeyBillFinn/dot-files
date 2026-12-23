import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class SetupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="dot files ")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.repo = self.home / "my checkout"
        self.repo.mkdir()
        self.env = {"HOME": str(self.home), "PATH": os.environ["PATH"], "DOT_FILES_ROOT": str(self.repo)}
        for name in ["init.sh", ".tmux_min.conf", ".inputrc"]:
            shutil.copy(ROOT / name, self.repo)
        (self.repo / "nvim").mkdir()
        self.legacy = self.repo / ".persistent_history"
        self.history = self.home / ".local/state/dot-files/.persistent_history"

    def install(self, check=True):
        return subprocess.run([self.repo / "init.sh"], env=self.env, cwd=self.home,
                              capture_output=True, text=True, check=check)

    def shell(self, commands):
        return subprocess.run(
            ["bash", "--noprofile", "--norc", "-ec", 'source "$1"\n' + commands,
             "bash", ROOT / "bash/history.bash"],
            env=self.env, cwd=self.home, text=True, capture_output=True, check=True,
        ).stdout

    def test_install_twice_from_outside_checkout(self):
        self.install()
        self.install()
        for target, source in [(".config/nvim", "nvim"), (".inputrc", ".inputrc"), (".tmux.conf", ".tmux_min.conf")]:
            self.assertTrue((self.home / target).is_symlink())
            self.assertEqual((self.home / target).resolve(), self.repo / source)
        self.assertFalse((self.repo / "nvim/nvim").exists())

    def test_conflict_does_not_partially_install(self):
        target = self.home / ".tmux.conf"
        target.write_text("mine")
        self.assertNotEqual(self.install(check=False).returncode, 0)
        self.assertEqual(target.read_text(), "mine")
        self.assertFalse((self.home / ".inputrc").exists())
        target.unlink()
        target.symlink_to(self.home / "missing")
        self.assertNotEqual(self.install(check=False).returncode, 0)
        self.assertTrue(target.is_symlink())

    def test_migrate_history_and_keep_shortcuts(self):
        self.legacy.write_text("date | host | dir | echo one | tr o O\n")
        self.assertEqual(self.shell("phe 1"), "echo one | tr o O\n")
        self.assertTrue(self.legacy.is_symlink())
        self.assertTrue(self.history.samefile(self.legacy))
        self.assertEqual(self.history.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.history.parent.stat().st_mode & 0o777, 0o700)
        with self.legacy.open("a") as old_shell:
            old_shell.write("date | host | dir | echo two\n")
        self.assertIn("One\n", self.shell("ph 1"))
        self.assertIn("2:date | host | dir | echo two", self.shell("phgrep two"))
        self.assertEqual(self.shell('fzf() { head -1; }; __fzf_persistent_history__'), "echo two\n")

    def test_preserve_independent_logs(self):
        self.shell("true")
        self.history.write_text("new\n")
        self.legacy.write_text("old\n")
        self.shell("true")
        self.assertEqual(self.history.read_text(), "new\n")
        self.assertEqual(self.legacy.read_text(), "old\n")

    def test_logging_skips_duplicates_and_searches(self):
        self.shell("""
            history() { echo "  1  2026-01-02 03:04:05  echo hello | cat"; }
            log_bash_persistent_history
            log_bash_persistent_history
            history() { echo "  2  2026-01-02 03:04:06  phgrep hello"; }
            log_bash_persistent_history
        """)
        self.assertEqual(self.shell("phe 1"), "echo hello | cat\n")
        self.assertEqual(len(self.history.read_text().splitlines()), 1)
        self.assertFalse(self.legacy.exists())
