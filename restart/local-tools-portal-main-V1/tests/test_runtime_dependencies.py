from __future__ import annotations

import builtins
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from docx import Document

from deploy import check_runtime_dependencies, read_env_value, system_capability_preflight
from processors import checklist_spec_agent


ROOT = Path(__file__).resolve().parents[1]


class RuntimeDependencyContractTests(unittest.TestCase):
    def test_system_capability_probe_tolerates_non_utf8_diagnostics(self) -> None:
        completed = system_capability_preflight.run_checked(
            [sys.executable, "-c", "import os; os.write(1, b'\\x89')"]
        )

        self.assertEqual(completed.returncode, 0)
        self.assertIn("\N{REPLACEMENT CHARACTER}", completed.stdout)

    def test_server_preflight_runs_without_user_switch_on_bash_32(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            app_dir = Path(tmpdir) / "app"
            python_bin = app_dir / ".venv" / "bin" / "python"
            python_bin.parent.mkdir(parents=True)
            (app_dir / "static").mkdir()
            (app_dir / "tests" / "visual_baseline").mkdir(parents=True)
            python_bin.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            # Exercise the shell's real runtime resolution while stubbing app probes.
            (app_dir / "deploy").mkdir()
            shutil.copy(ROOT / "deploy/runtime_versions.py", app_dir / "deploy/runtime_versions.py")
            shutil.copy(ROOT / ".node-version", app_dir / ".node-version")
            python_bin.write_text(
                f'#!/usr/bin/env bash\nif [[ "$1" == */runtime_versions.py ]]; then exec "{sys.executable}" "$@"; fi\nexit 0\n',
                encoding="utf-8",
            )
            python_bin.chmod(0o755)

            env = os.environ.copy()
            env.update(
                {
                    "APP_DIR": os.fspath(app_dir),
                    "ENV_FILE": os.fspath(app_dir / "missing.env"),
                    "PREFLIGHT_USER": pwd.getpwuid(os.getuid()).pw_name,
                    "PYTHON_BIN": os.fspath(python_bin),
                    "PORTAL_RUN_FULL_TESTS": "0",
                }
            )
            completed = subprocess.run(
                [os.fspath(ROOT / "deploy" / "run_server_preflight.sh")],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("server_preflight=OK", completed.stdout)

    def test_environment_reader_never_executes_shell_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            marker = root / "must-not-exist"
            env_path = root / "service.env"
            env_path.write_text(
                f"PORTAL_OFFICE_CONVERTER=$(touch${{IFS}}{marker})\n"
                "PORTAL_PUBLIC_BASE_URL='https://example.test' # comment\n",
                encoding="utf-8",
            )

            self.assertEqual(
                read_env_value.read_env_value(env_path, "PORTAL_OFFICE_CONVERTER"),
                f"$(touch${{IFS}}{marker})",
            )
            self.assertEqual(
                read_env_value.read_env_value(env_path, "PORTAL_PUBLIC_BASE_URL"),
                "https://example.test",
            )
            self.assertFalse(marker.exists())

    def test_base_and_server_requirements_have_complete_import_probes(self) -> None:
        base = check_runtime_dependencies.load_requirements(ROOT / "requirements.txt")
        server = check_runtime_dependencies.load_requirements(ROOT / "requirements-server.txt")
        tooling = check_runtime_dependencies.load_tooling_requirements(
            ROOT / "requirements-tooling.txt"
        )
        base_names = {
            check_runtime_dependencies.canonical_distribution_name(item.name)
            for item in base
        }
        server_names = {
            check_runtime_dependencies.canonical_distribution_name(item.name)
            for item in server
        }

        self.assertIn("python-docx", base_names)
        self.assertIn("packaging", base_names)
        self.assertIn("gunicorn", server_names)
        self.assertTrue(base_names.issubset(server_names))
        self.assertEqual(set(tooling), {"pip", "setuptools"})
        self.assertEqual(str(tooling["pip"][0].specifier), "==26.2.1")
        self.assertEqual(str(tooling["setuptools"][0].specifier), "==84.0.0")
        self.assertEqual(
            tooling["pip"][1],
            "71138adf1f4ca900cdb7d289c21b7494329f2332b6d85f0e1c42108c0384ed3e",
        )
        self.assertEqual(
            tooling["setuptools"][1],
            "51a52592b3b99e102b609654876bd65f19f999935166d1352678931132b0c670",
        )
        self.assertEqual((ROOT / ".python-version").read_text(encoding="utf-8").strip(), "3.11.16")
        self.assertEqual(
            sorted(base_names - check_runtime_dependencies.IMPORT_BY_DISTRIBUTION.keys()),
            [],
        )
        self.assertEqual(
            sorted(server_names - check_runtime_dependencies.IMPORT_BY_DISTRIBUTION.keys()),
            [],
        )
        self.assertTrue(all(str(item.specifier).startswith("==") for item in base))
        self.assertTrue(all(str(item.specifier).startswith("==") for item in server))
        self.assertGreaterEqual(len(base_names), 40)

        installed_edges: set[str] = set()
        for requirement in base:
            distribution = check_runtime_dependencies.metadata.distribution(requirement.name)
            for raw_dependency in distribution.requires or []:
                dependency = check_runtime_dependencies.Requirement(raw_dependency)
                if dependency.marker and not dependency.marker.evaluate():
                    continue
                installed_edges.add(
                    check_runtime_dependencies.canonical_distribution_name(dependency.name)
                )
        self.assertEqual(sorted(installed_edges - base_names), [])

    def test_current_local_profile_is_healthy(self) -> None:
        self.assertEqual(check_runtime_dependencies.check_profile("local"), [])

    def test_bootstrap_cleans_partial_venv_when_creation_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            app_dir = root / "app"
            bin_dir = root / "bin"
            app_dir.mkdir()
            bin_dir.mkdir()
            (app_dir / ".python-version").write_text("3.11.13\n", encoding="utf-8")
            (app_dir / "requirements-tooling.txt").write_text(
                "pip==26.2.1 "
                "--hash=sha256:71138adf1f4ca900cdb7d289c21b7494329f2332b6d85f0e1c42108c0384ed3e\n",
                encoding="utf-8",
            )
            python = bin_dir / "python3"
            python.write_text(
                "#!/usr/bin/env bash\n"
                "if [[ \"${1:-}\" == \"-c\" ]]; then echo 3.11.13; exit 0; fi\n"
                "if [[ \"${1:-}\" == \"-m\" && \"${2:-}\" == \"venv\" ]]; then "
                "mkdir -p \"$3/bin\"; touch \"$3/partial\"; exit 17; fi\n"
                "exit 99\n",
                encoding="utf-8",
            )
            python.chmod(0o755)
            systemctl = bin_dir / "systemctl"
            systemctl.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
            systemctl.chmod(0o755)
            env = os.environ.copy()
            env.update(
                {
                    "PATH": f"{bin_dir}:{env['PATH']}",
                    "PYTHON_BIN": "python3",
                    "SERVICE_NAME": "bootstrap-cleanup-test",
                }
            )
            completed = subprocess.run(
                ["bash", os.fspath(ROOT / "deploy" / "bootstrap_remote.sh"), os.fspath(app_dir)],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            venv_exists_after_run = (app_dir / ".venv").exists()

        self.assertEqual(completed.returncode, 17, completed.stderr)
        self.assertFalse(venv_exists_after_run)

    def test_tooling_lock_rejects_version_drift_and_unhashed_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            lock = root / "requirements-tooling.txt"
            lock.write_text(
                (ROOT / "requirements-tooling.txt").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            with mock.patch.object(
                check_runtime_dependencies.metadata,
                "version",
                side_effect={"pip": "26.1.2", "setuptools": "65.5.1"}.__getitem__,
            ):
                errors = check_runtime_dependencies.check_tooling(root)
            self.assertEqual(
                errors,
                [
                    "pip==26.1.2 不满足构建工具锁 ==26.2.1",
                    "setuptools==65.5.1 不满足构建工具锁 ==84.0.0",
                ],
            )

            lock.write_text("pip==26.2.1\n", encoding="utf-8")
            errors = check_runtime_dependencies.check_tooling(root)
            self.assertTrue(any("SHA-256" in error for error in errors))

            lock.write_text(
                "pip==26.2.1;python_version<'0' "
                "--hash=sha256:71138adf1f4ca900cdb7d289c21b7494329f2332b6d85f0e1c42108c0384ed3e\n",
                encoding="utf-8",
            )
            errors = check_runtime_dependencies.check_tooling(root)
            self.assertTrue(any("单一精确" in error for error in errors))

    def test_tooling_lock_requires_both_tools_once_and_rejects_extra_packages(self) -> None:
        pip_line = "pip==26.2.1 --hash=sha256:" + "1" * 64 + "\n"
        setuptools_line = "setuptools==84.0.0 --hash=sha256:" + "2" * 64 + "\n"
        cases = (
            (pip_line, "缺少构建工具锁：setuptools"),
            (setuptools_line, "缺少构建工具锁：pip"),
            (pip_line + pip_line + setuptools_line, "重复声明"),
            (pip_line + setuptools_line + "wheel==0.45.1 --hash=sha256:" + "3" * 64, "仅允许"),
            (pip_line + setuptools_line.replace("84.0.0", "84.*"), "单一精确"),
            (pip_line + setuptools_line.replace("--hash=sha256:", "--hash=sha512:"), "SHA-256"),
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            for content, expected in cases:
                with self.subTest(expected=expected, content=content):
                    (root / "requirements-tooling.txt").write_text(content, encoding="utf-8")
                    errors = check_runtime_dependencies.check_tooling(root)
                    self.assertTrue(any(expected in error for error in errors), errors)

    def test_tooling_check_detects_missing_setuptools(self) -> None:
        def installed_version(name: str) -> str:
            if name == "setuptools":
                raise check_runtime_dependencies.metadata.PackageNotFoundError(name)
            return "26.2.1"

        with mock.patch.object(
            check_runtime_dependencies.metadata, "version", side_effect=installed_version
        ):
            self.assertEqual(check_runtime_dependencies.check_tooling(ROOT), ["未安装 setuptools"])

    def test_checker_rejects_accidental_local_only_package(self) -> None:
        accidental = mock.Mock()
        accidental.metadata = {"Name": "accidental-local-only"}
        installed = list(check_runtime_dependencies.metadata.distributions())
        with (
            mock.patch.object(
                check_runtime_dependencies.metadata,
                "distributions",
                return_value=[*installed, accidental],
            ),
            mock.patch.object(check_runtime_dependencies.importlib, "import_module"),
            mock.patch.object(
                check_runtime_dependencies.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ),
        ):
            errors = check_runtime_dependencies.check_profile("local")

        self.assertTrue(any("accidental-local-only" in error for error in errors))

    def test_launch_and_bootstrap_scripts_enforce_dependency_preflight(self) -> None:
        local_script = (ROOT / "管理内网工具站.sh").read_text(encoding="utf-8")
        bootstrap = (ROOT / "deploy" / "bootstrap_remote.sh").read_text(encoding="utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        push = (ROOT / "deploy" / "push_to_server.sh").read_text(encoding="utf-8")
        server_preflight_path = ROOT / "deploy" / "run_server_preflight.sh"
        server_preflight = server_preflight_path.read_text(encoding="utf-8")

        self.assertIn("check_runtime_dependencies.py\" --profile local", local_script)
        self.assertIn("office_pdf_preflight.py\" --probe-only", local_script)
        self.assertLess(
            local_script.index('source "$RUNTIME_DIR/start_local.env"'),
            local_script.index('office_pdf_preflight.py" --probe-only'),
        )
        self.assertIn("run_server_preflight.sh", bootstrap)
        self.assertIn('PREFLIGHT_USER="$APP_USER"', bootstrap)
        self.assertNotIn("install --upgrade pip", local_script)
        self.assertNotIn("install --upgrade pip", bootstrap)
        for script in (local_script, bootstrap):
            self.assertIn("--isolated install", script)
            self.assertGreaterEqual(script.count("PIP_CONFIG_FILE=/dev/null"), 2)
            self.assertIn("--require-hashes", script)
            self.assertIn("--only-binary=:all:", script)
            self.assertIn("https://pypi.org/simple", script)
        self.assertGreaterEqual(readme.count("PIP_CONFIG_FILE=/dev/null python -m pip"), 2)
        self.assertLess(
            local_script.index('-r "$TOOLING_REQUIREMENTS_FILE"'),
            local_script.index('-r "$REQUIREMENTS_FILE"'),
        )
        self.assertLess(
            bootstrap.index('-r "$TOOLING_REQUIREMENTS"'),
            bootstrap.index("-r requirements-hashed.txt"),
        )
        self.assertNotIn("'$REMOTE_DIR/.venv/bin/python' -m pip install", push)
        self.assertIn("test -x '$REMOTE_DIR/.venv/bin/python'", push)
        self.assertIn("RELEASE_DIR=", push)
        self.assertIn("promote_release.sh", push)
        self.assertIn("PORTAL_RESTART_SERVICE:-1", push)
        self.assertIn("PORTAL_ALLOW_DIRTY_DEPLOY", push)
        self.assertIn("build_release_manifest.py", push)
        manifest_builder = (ROOT / "deploy" / "build_release_manifest.py").read_text(
            encoding="utf-8"
        )
        self.assertIn('"git", "-C", os.fspath(project_dir), "ls-files"', manifest_builder)
        self.assertIn("forbidden_tracked", manifest_builder)
        self.assertIn('--files-from="$MANIFEST_FILE"', push)
        self.assertIn("find '$RELEASE_DIR' -type d -exec chmod a+rx", push)
        self.assertIn("find '$RELEASE_DIR' -type f -exec chmod a+r", push)
        self.assertNotIn('source "$ENV_FILE"', server_preflight)
        self.assertIn("/usr/bin/env -i", server_preflight)
        self.assertIn("/opt/homebrew/bin", server_preflight)
        self.assertIn("PORTAL_RUNTIME_DIR=$PREFLIGHT_RUNTIME", server_preflight)
        self.assertIn("runuser -u", server_preflight)
        self.assertIn("XDG_RUNTIME_DIR=$PREFLIGHT_HOME", server_preflight)
        self.assertIn('cd "$APP_DIR"', server_preflight)
        self.assertLess(
            server_preflight.index('cd "$APP_DIR"'),
            server_preflight.index('"$APP_DIR/deploy/office_pdf_preflight.py"'),
        )
        self.assertIn('runtime_versions.py" node', server_preflight)
        self.assertIn('PATH=$NODE_DIR:', server_preflight)
        self.assertIn("check_runtime_dependencies.py", server_preflight)
        self.assertIn("office_pdf_preflight.py", server_preflight)
        self.assertIn("system_capability_preflight.py", server_preflight)
        system_preflight = (ROOT / "deploy" / "system_capability_preflight.py").read_text(
            encoding="utf-8"
        )
        self.assertIn('REQUIRED_COMMANDS = ("git",', system_preflight)
        self.assertIn('run_checked([resolved["git"], "--version"])', system_preflight)
        self.assertIn("staged_gunicorn_preflight.py", server_preflight)
        self.assertIn("PORTAL_RUN_FULL_TESTS", server_preflight)
        self.assertIn("run_local_checks.py", server_preflight)
        self.assertTrue(os.access(server_preflight_path, os.X_OK))

        promotion_path = ROOT / "deploy" / "promote_release.sh"
        promotion = promotion_path.read_text(encoding="utf-8")
        self.assertIn("RELEASE_ROOT=", promotion)
        self.assertIn("NEW_PYTHON=", promotion)
        self.assertIn('"$NEW_PYTHON" -m pip --isolated install', promotion)
        self.assertGreaterEqual(promotion.count("PIP_CONFIG_FILE=/dev/null"), 2)
        self.assertIn("--require-hashes", promotion)
        self.assertIn("--only-binary=:all:", promotion)
        self.assertGreaterEqual(promotion.count("--no-index"), 2)
        self.assertGreaterEqual(promotion.count("--find-links"), 2)
        self.assertIn("wheelhouse-python-${PYTHON_RUNTIME_VERSION}-v1", promotion)
        self.assertNotIn("https://pypi.org/simple", promotion)
        self.assertLess(
            promotion.index('-r "$TOOLING_REQUIREMENTS"'),
            promotion.index('-r "$RELEASE_DIR/requirements-hashed.txt"'),
        )
        self.assertIn("--no-deps", promotion)
        self.assertNotIn('"$BASE_PYTHON" -m pip install', promotion)
        self.assertIn("run_server_preflight.sh", promotion)
        self.assertIn("check_changxiang_data_import_runtime.py", promotion)
        self.assertIn('systemctl show "$SERVICE_NAME" --property User --value', promotion)
        self.assertIn('runuser -u "$SERVICE_USER"', promotion)
        self.assertLess(
            promotion.index('"$BASE_PYTHON" "$RUNTIME_ACCESS_CHECK"'),
            promotion.index('systemctl stop "$SERVICE_NAME"'),
        )
        self.assertIn("switch_app_link", promotion)
        self.assertIn("rollback()", promotion)
        self.assertIn("secure_deploy_lock.py", promotion)
        self.assertIn('"$LOCK_HELPER" run "$LOCK_FILE" 9', promotion)
        self.assertIn('"$LOCK_HELPER" validate "$LOCK_FILE" 9', promotion)
        secure_lock = (ROOT / "deploy" / "secure_deploy_lock.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("fcntl.LOCK_EX | fcntl.LOCK_NB", secure_lock)
        self.assertIn("os.O_NOFOLLOW", secure_lock)
        self.assertIn("trap 'rollback 129' HUP", promotion)
        self.assertIn("trap 'rollback 130' INT", promotion)
        self.assertIn("trap 'rollback 143' TERM", promotion)
        self.assertIn("http_smoke.py", promotion)
        self.assertIn("rollback_rc", promotion)
        self.assertTrue(os.access(promotion_path, os.X_OK))


class ChecklistDocxDependencyTests(unittest.TestCase):
    def test_docx_paragraphs_and_tables_are_extracted(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "reference.docx"
            document = Document()
            document.add_paragraph("Paragraph content")
            table = document.add_table(rows=1, cols=2)
            table.cell(0, 0).text = "Field"
            table.cell(0, 1).text = "Value"
            document.save(path)

            extracted = checklist_spec_agent._extract_docx_text(path)

        self.assertIn("Paragraph content", extracted)
        self.assertIn("Field | Value", extracted)

    def test_missing_python_docx_fails_explicitly(self) -> None:
        original_import = builtins.__import__

        def guarded_import(name, *args, **kwargs):
            if name == "docx":
                raise ImportError("missing for test")
            return original_import(name, *args, **kwargs)

        with mock.patch("builtins.__import__", side_effect=guarded_import):
            with self.assertRaisesRegex(RuntimeError, "缺少 python-docx"):
                checklist_spec_agent._extract_docx_text(Path("missing.docx"))

    def test_invalid_docx_fails_instead_of_being_silently_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "invalid.docx"
            path.write_bytes(b"not-a-docx")
            with self.assertRaisesRegex(RuntimeError, "无法读取 Word 参考文件"):
                checklist_spec_agent._extract_docx_text(path)


if __name__ == "__main__":
    unittest.main()
