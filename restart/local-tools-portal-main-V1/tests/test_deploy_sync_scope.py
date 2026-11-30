from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DEPLOY_SCRIPTS = (
    ROOT / "deploy" / "push_to_server.sh",
)
REQUIRED_EXCLUDES = {
    ".git/",
    ".venv/",
    ".runtime/",
    ".playwright-cli/",
    ".pytest_cache/",
    "__pycache__/",
    "*.pyc",
    "deploy/generated/",
    "output/",
    "outputs/",
    "tmp/",
}


class DeploySyncScopeTests(unittest.TestCase):
    def test_publish_scripts_use_fail_closed_manifest_and_defence_in_depth_excludes(self) -> None:
        for script_path in DEPLOY_SCRIPTS:
            with self.subTest(script=script_path.name):
                content = script_path.read_text(encoding="utf-8")
                self.assertIn("build_release_manifest.py", content)
                for excluded in REQUIRED_EXCLUDES:
                    self.assertIn(f"--exclude '{excluded}'", content)

    def test_publish_script_accepts_clean_linked_git_worktrees(self) -> None:
        content = (ROOT / "deploy" / "push_to_server.sh").read_text(encoding="utf-8")

        self.assertIn("rev-parse --is-inside-work-tree", content)
        self.assertNotIn('[[ ! -d "$PROJECT_DIR/.git" ]]', content)

    def test_manifest_refuses_force_tracked_private_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            subprocess.run(["git", "init", "-q", root], check=True)
            (root / "app.py").write_text("print('safe')\n", encoding="utf-8")
            secret = root / ".runtime" / "secret.txt"
            secret.parent.mkdir()
            secret.write_text("must-not-appear", encoding="utf-8")
            subprocess.run(["git", "-C", root, "add", "app.py"], check=True)
            subprocess.run(["git", "-C", root, "add", "-f", ".runtime/secret.txt"], check=True)

            completed = subprocess.run(
                ["python3", ROOT / "deploy" / "build_release_manifest.py", root],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertNotEqual(completed.returncode, 0)
            self.assertEqual(completed.stdout, b"")
            self.assertIn(b"Git tracks private/transient paths", completed.stderr)
            self.assertNotIn(b"must-not-appear", completed.stderr)

    @unittest.skipUnless(shutil.which("rsync"), "rsync is required for the release behavior test")
    def test_manifest_and_real_rsync_never_copy_transient_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "source"
            destination = Path(temp_dir) / "destination"
            manifest = Path(temp_dir) / "manifest.bin"
            root.mkdir()
            destination.mkdir()
            subprocess.run(["git", "init", "-q", root], check=True)
            (root / "app.py").write_text("print('safe')\n", encoding="utf-8")
            (root / "notes.txt").write_text("allowed untracked file\n", encoding="utf-8")
            transient_paths = {
                ".codex-work/report/result.txt": "temporary work artifact",
                ".codex-work-reference-audit/result.txt": "temporary audit artifact",
                ".runtime/secret.txt": "secret",
                "output/result.txt": "result",
                "pkg/__pycache__/module.pyc": "bytecode",
                "screenlog.0": "console",
            }
            for relative_path, content in transient_paths.items():
                path = root / relative_path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            subprocess.run(["git", "-C", root, "add", "app.py"], check=True)

            with manifest.open("wb") as output:
                completed = subprocess.run(
                    ["python3", ROOT / "deploy" / "build_release_manifest.py", root],
                    stdout=output,
                    stderr=subprocess.PIPE,
                    check=False,
                )
            self.assertEqual(completed.returncode, 0, completed.stderr.decode())
            subprocess.run(
                [
                    "rsync",
                    "-aR",
                    "--from0",
                    f"--files-from={manifest}",
                    os.fspath(root) + "/",
                    os.fspath(destination) + "/",
                ],
                check=True,
            )

            self.assertTrue((destination / "app.py").is_file())
            self.assertTrue((destination / "notes.txt").is_file())
            for relative_path in transient_paths:
                self.assertFalse((destination / relative_path).exists(), relative_path)

    def test_publish_scripts_never_delete_excluded_runtime(self) -> None:
        for script_path in DEPLOY_SCRIPTS:
            with self.subTest(script=script_path.name):
                content = script_path.read_text(encoding="utf-8")
                self.assertNotIn("--delete-excluded", content)


if __name__ == "__main__":
    unittest.main()
