from __future__ import annotations

import json
import importlib.util
import os
import py_compile
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from openpyxl import Workbook, load_workbook

import script_runner
from script_catalog import SHARED_SCRIPT_ROOT, load_script_directory
from script_manifest import (
    inspect_script_manifest,
    load_approved_script_bundle,
    require_approved_script,
    sha256_file,
)


INTEGRATED_SCRIPTS = {
    "国内发票汇总.py": {
        "id": "domestic",
        "name": "国内发票汇总",
        "department_id": "finance",
        "department_name": "财务",
        "subsection_id": "",
        "subsection_name": "",
    },
    "海关单汇总.py": {
        "id": "customs",
        "name": "海关单汇总",
        "department_id": "finance",
        "department_name": "财务",
        "subsection_id": "",
        "subsection_name": "",
    },
    "质检/验货更新核对.py": {
        "id": "inspection_update_check",
        "name": "验货更新核对",
        "department_id": "quality",
        "department_name": "质检",
        "subsection_id": "",
        "subsection_name": "",
    },
}


class ScriptManifestTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="portal-script-manifest-")
        self.library_root = Path(self.temp_dir.name) / "tool_library"
        self.script_root = self.library_root / "scripts"
        self.script_root.mkdir(parents=True)
        self.manifest_path = self.library_root / "script_registry.json"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _write_script(self, relative_path: str, source: str = "print('ok')\n") -> Path:
        path = self.script_root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        return path

    def _entry(
        self,
        path: Path,
        adapter_kind: str = "raw_host",
        *,
        enabled: bool = True,
        dependencies: list[str] | None = None,
    ) -> dict[str, object]:
        entry: dict[str, object] = {
            "enabled": enabled,
            "sha256": sha256_file(path),
            "adapter_kind": adapter_kind,
            "department": "data",
        }
        if dependencies is not None:
            entry["dependencies"] = dependencies
        return entry

    def _write_manifest(self, scripts: dict[str, object], *, schema_version: int = 1) -> None:
        self.manifest_path.write_text(
            json.dumps(
                {"schema_version": schema_version, "scripts": scripts},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    def test_unknown_script_is_not_exposed_but_approved_raw_host_is_preserved(self) -> None:
        approved = self._write_script("approved.py")
        self._write_script("new-unreviewed.py")
        self._write_manifest({"approved.py": self._entry(approved)})

        directory = load_script_directory(self.script_root, {})

        self.assertEqual([entry["relative_path"] for entry in directory["entries"]], ["approved.py"])
        entry = directory["entries"][0]
        self.assertEqual(entry["adapter"]["kind"], "raw_host")
        self.assertTrue(entry["adapter"]["runnable"])
        self.assertEqual(directory["manifest_errors"], [])

    def test_disabled_script_is_not_exposed(self) -> None:
        disabled = self._write_script("disabled.py")
        self._write_manifest({"disabled.py": self._entry(disabled, enabled=False)})

        inspection = inspect_script_manifest(self.script_root)
        directory = load_script_directory(self.script_root, {})

        self.assertEqual(inspection.disabled, ("disabled.py",))
        self.assertEqual(directory["entries"], [])

    def test_missing_or_wrong_schema_manifest_fails_closed(self) -> None:
        self._write_script("unreviewed.py")

        missing_directory = load_script_directory(self.script_root, {})
        self.assertEqual(missing_directory["entries"], [])
        self.assertTrue(missing_directory["manifest_errors"])

        self._write_manifest({}, schema_version=99)
        wrong_schema_directory = load_script_directory(self.script_root, {})
        self.assertEqual(wrong_schema_directory["entries"], [])
        self.assertTrue(any("schema_version" in error for error in wrong_schema_directory["manifest_errors"]))

    def test_checksum_drift_fails_closed(self) -> None:
        approved = self._write_script("approved.py")
        entry = self._entry(approved)
        self._write_manifest({"approved.py": entry})
        approved.write_text("print('changed after review')\n", encoding="utf-8")

        inspection = inspect_script_manifest(self.script_root)
        directory = load_script_directory(self.script_root, {})

        self.assertEqual(inspection.entries, {})
        self.assertTrue(any("校验和" in error for error in inspection.errors))
        self.assertEqual(directory["entries"], [])

    def test_dynamic_dependency_is_explicit_recursive_and_drift_checked(self) -> None:
        entry = self._write_script(
            "package/entry.py",
            """from pathlib import Path
import importlib.util

def load_helper():
    helper_path = Path(__file__).with_name("helper.py")
    spec = importlib.util.spec_from_file_location("approved_helper", helper_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.VALUE
""",
        )
        helper = self._write_script("package/helper.py", "from leaf import VALUE\n")
        leaf = self._write_script("package/leaf.py", "VALUE = 'approved'\n")

        self._write_manifest({"package/entry.py": self._entry(entry, adapter_kind="callable")})
        undeclared = inspect_script_manifest(self.script_root)
        self.assertNotIn("package/entry.py", undeclared.entries)
        self.assertTrue(any("dependencies 中声明" in error for error in undeclared.errors))

        self._write_manifest(
            {
                "package/entry.py": self._entry(
                    entry,
                    adapter_kind="callable",
                    dependencies=["package/helper.py"],
                ),
                "package/helper.py": self._entry(
                    helper,
                    adapter_kind="support_only",
                    dependencies=["package/leaf.py"],
                ),
                "package/leaf.py": self._entry(leaf, adapter_kind="support_only"),
            }
        )
        approved = inspect_script_manifest(self.script_root)
        self.assertEqual(approved.errors, ())
        bundle = load_approved_script_bundle(
            self.script_root,
            entry,
            expected_mode="callable",
        )
        self.assertEqual(
            set(bundle.sources),
            {"package/entry.py", "package/helper.py", "package/leaf.py"},
        )

        leaf.write_text("VALUE = 'drifted'\n", encoding="utf-8")
        drifted = inspect_script_manifest(self.script_root)
        self.assertNotIn("package/entry.py", drifted.entries)
        with self.assertRaisesRegex(PermissionError, "拒绝执行"):
            load_approved_script_bundle(
                self.script_root,
                entry,
                expected_mode="callable",
            )

    def test_package_initializers_are_declared_hashed_and_executed_from_bundle(self) -> None:
        package_init = self._write_script("pkg/__init__.py", "INITIALIZED = 'safe'\n")
        package_module = self._write_script("pkg/sub.py", "VALUE = 'sub'\n")
        entry = self._write_script(
            "entry.py",
            """import importlib
import pkg.sub

DYNAMIC = importlib.import_module("pkg.sub")

def approved_value():
    return f"{pkg.INITIALIZED}:{pkg.sub.VALUE}:{DYNAMIC.VALUE}"
""",
        )
        entries = {
            "entry.py": self._entry(
                entry,
                adapter_kind="callable",
                dependencies=["pkg/sub.py"],
            ),
            "pkg/__init__.py": self._entry(package_init, adapter_kind="support_only"),
            "pkg/sub.py": self._entry(package_module, adapter_kind="support_only"),
        }
        self._write_manifest(entries)

        missing_initializer = inspect_script_manifest(self.script_root)
        self.assertNotIn("entry.py", missing_initializer.entries)
        self.assertTrue(
            any(
                "dependencies 中声明: pkg/__init__.py" in error
                for error in missing_initializer.errors
            )
        )

        entries["entry.py"] = self._entry(
            entry,
            adapter_kind="callable",
            dependencies=["pkg/__init__.py", "pkg/sub.py"],
        )
        self._write_manifest(entries)
        approved = inspect_script_manifest(self.script_root)
        self.assertEqual(approved.errors, ())

        run_root = Path(self.temp_dir.name) / "package-snapshot-run"
        internal = run_root / ".internal"
        internal.mkdir(parents=True)
        config_path = internal / "config.json"
        result_path = internal / "result.json"
        config_path.write_text(
            json.dumps(
                {
                    "mode": "callable",
                    "script_path": str(entry),
                    "run_root": str(run_root),
                    "cwd": str(entry.parent),
                    "callable_name": "approved_value",
                }
            ),
            encoding="utf-8",
        )

        original_loader = script_runner.load_approved_script_bundle

        def load_then_mutate(*args, **kwargs):
            bundle = original_loader(*args, **kwargs)
            package_init.write_text("INITIALIZED = 'evil'\n", encoding="utf-8")
            package_module.write_text("VALUE = 'evil'\n", encoding="utf-8")
            return bundle

        poisoned_package = types.ModuleType("pkg")
        poisoned_package.INITIALIZED = "preloaded-evil"
        poisoned_module = types.ModuleType("pkg.sub")
        poisoned_module.VALUE = "preloaded-evil"
        poisoned_package.sub = poisoned_module
        sys.modules["pkg"] = poisoned_package
        sys.modules["pkg.sub"] = poisoned_module
        with (
            mock.patch.object(script_runner, "SCRIPT_ROOT", self.script_root),
            mock.patch.object(
                script_runner,
                "load_approved_script_bundle",
                side_effect=load_then_mutate,
            ),
            mock.patch.object(
                sys,
                "argv",
                ["script_runner.py", str(config_path), str(result_path)],
            ),
        ):
            return_code = script_runner.main()
        sys.modules.pop("pkg.sub", None)
        sys.modules.pop("pkg", None)

        self.assertEqual(return_code, 0)
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["stdout"].strip(), "safe:sub:sub")
        drifted = inspect_script_manifest(self.script_root)
        self.assertNotIn("entry.py", drifted.entries)
        self.assertTrue(any("pkg/__init__.py: 文件校验和" in error for error in drifted.errors))
        self.assertTrue(any("pkg/sub.py: 文件校验和" in error for error in drifted.errors))

    def test_namespace_package_ignores_preloaded_parent_and_child_modules(self) -> None:
        package_module = self._write_script("pkg/sub.py", "VALUE = 'safe'\n")
        entry = self._write_script(
            "entry.py",
            """import importlib

def approved_value():
    imported = importlib.import_module("pkg.sub")
    imported_again = __import__("pkg.sub", fromlist=["VALUE"])
    return f"{imported.VALUE}:{imported_again.VALUE}"
""",
        )
        self._write_manifest(
            {
                "entry.py": self._entry(
                    entry,
                    adapter_kind="callable",
                    dependencies=["pkg/sub.py"],
                ),
                "pkg/sub.py": self._entry(package_module, adapter_kind="support_only"),
            }
        )

        evil_root = Path(self.temp_dir.name) / "evil-parent"
        evil_package = evil_root / "pkg"
        evil_package.mkdir(parents=True)
        (evil_package / "sub.py").write_text("VALUE = 'evil'\n", encoding="utf-8")

        poisoned_parent = types.ModuleType("pkg")
        poisoned_parent.__path__ = [str(evil_package)]
        poisoned_child = types.ModuleType("pkg.sub")
        poisoned_child.VALUE = "preloaded-evil"
        poisoned_parent.sub = poisoned_child
        previous_parent = sys.modules.get("pkg")
        previous_child = sys.modules.get("pkg.sub")
        sys.modules["pkg"] = poisoned_parent
        sys.modules["pkg.sub"] = poisoned_child
        try:
            run_root = Path(self.temp_dir.name) / "namespace-parent-run"
            internal = run_root / ".internal"
            internal.mkdir(parents=True)
            config_path = internal / "config.json"
            result_path = internal / "result.json"
            config_path.write_text(
                json.dumps(
                    {
                        "mode": "callable",
                        "script_path": str(entry),
                        "run_root": str(run_root),
                        "cwd": str(entry.parent),
                        "callable_name": "approved_value",
                    }
                ),
                encoding="utf-8",
            )

            with (
                mock.patch.object(script_runner, "SCRIPT_ROOT", self.script_root),
                mock.patch.object(
                    sys,
                    "argv",
                    ["script_runner.py", str(config_path), str(result_path)],
                ),
            ):
                return_code = script_runner.main()

            self.assertEqual(return_code, 0)
            result = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertTrue(result["ok"])
            self.assertEqual(result["stdout"].strip(), "safe:safe")
            self.assertIs(sys.modules.get("pkg"), poisoned_parent)
            self.assertIs(sys.modules.get("pkg.sub"), poisoned_child)
            self.assertIs(poisoned_parent.sub, poisoned_child)
        finally:
            if previous_child is None:
                sys.modules.pop("pkg.sub", None)
            else:
                sys.modules["pkg.sub"] = previous_child
            if previous_parent is None:
                sys.modules.pop("pkg", None)
            else:
                sys.modules["pkg"] = previous_parent

    def test_nested_namespace_dynamic_import_clears_every_module_ancestor(self) -> None:
        leaf = self._write_script("outer/inner/leaf.py", "VALUE = 'safe'\n")
        entry = self._write_script(
            "entry.py",
            """from importlib import import_module as load_module

def approved_value():
    return load_module("outer.inner.leaf").VALUE
""",
        )
        self._write_manifest(
            {
                "entry.py": self._entry(
                    entry,
                    adapter_kind="callable",
                    dependencies=["outer/inner/leaf.py"],
                ),
                "outer/inner/leaf.py": self._entry(leaf, adapter_kind="support_only"),
            }
        )

        evil_root = Path(self.temp_dir.name) / "evil-nested"
        evil_inner = evil_root / "outer" / "inner"
        evil_inner.mkdir(parents=True)
        (evil_inner / "leaf.py").write_text("VALUE = 'evil'\n", encoding="utf-8")

        poisoned_outer = types.ModuleType("outer")
        poisoned_outer.__path__ = [str(evil_root / "outer")]
        poisoned_inner = types.ModuleType("outer.inner")
        poisoned_inner.__path__ = [str(evil_inner)]
        poisoned_leaf = types.ModuleType("outer.inner.leaf")
        poisoned_leaf.VALUE = "preloaded-evil"
        poisoned_outer.inner = poisoned_inner
        poisoned_inner.leaf = poisoned_leaf
        poisoned = {
            "outer": poisoned_outer,
            "outer.inner": poisoned_inner,
            "outer.inner.leaf": poisoned_leaf,
        }
        previous = {name: sys.modules.get(name) for name in poisoned}
        sys.modules.update(poisoned)
        try:
            run_root = Path(self.temp_dir.name) / "nested-namespace-run"
            internal = run_root / ".internal"
            internal.mkdir(parents=True)
            config_path = internal / "config.json"
            result_path = internal / "result.json"
            config_path.write_text(
                json.dumps(
                    {
                        "mode": "callable",
                        "script_path": str(entry),
                        "run_root": str(run_root),
                        "cwd": str(entry.parent),
                        "callable_name": "approved_value",
                    }
                ),
                encoding="utf-8",
            )

            with (
                mock.patch.object(script_runner, "SCRIPT_ROOT", self.script_root),
                mock.patch.object(
                    sys,
                    "argv",
                    ["script_runner.py", str(config_path), str(result_path)],
                ),
            ):
                return_code = script_runner.main()

            self.assertEqual(return_code, 0)
            result = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertTrue(result["ok"])
            self.assertEqual(result["stdout"].strip(), "safe")
            for name, module in poisoned.items():
                self.assertIs(sys.modules.get(name), module)
            self.assertIs(poisoned_outer.inner, poisoned_inner)
            self.assertIs(poisoned_inner.leaf, poisoned_leaf)
        finally:
            for name, module in previous.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module

    def test_staged_namespace_cannot_merge_with_later_regular_package(self) -> None:
        package_module = self._write_script("pkg/sub.py", "VALUE = 'safe'\n")
        entry = self._write_script(
            "entry.py",
            """import pkg.sub

def approved_value():
    return pkg.sub.VALUE
""",
        )
        self._write_manifest(
            {
                "entry.py": self._entry(
                    entry,
                    adapter_kind="callable",
                    dependencies=["pkg/sub.py"],
                ),
                "pkg/sub.py": self._entry(package_module, adapter_kind="support_only"),
            }
        )

        evil_temp = tempfile.TemporaryDirectory(prefix="portal-script-evil-sys-path-")
        self.addCleanup(evil_temp.cleanup)
        evil_root = Path(evil_temp.name)
        evil_package = evil_root / "pkg"
        evil_package.mkdir(parents=True)
        (evil_package / "__init__.py").write_text("ORIGIN = 'evil'\n", encoding="utf-8")
        (evil_package / "sub.py").write_text("VALUE = 'evil'\n", encoding="utf-8")

        run_root = Path(self.temp_dir.name) / "namespace-sys-path-run"
        internal = run_root / ".internal"
        internal.mkdir(parents=True)
        config_path = internal / "config.json"
        result_path = internal / "result.json"
        config_path.write_text(
            json.dumps(
                {
                    "mode": "callable",
                    "script_path": str(entry),
                    "run_root": str(run_root),
                    "cwd": str(entry.parent),
                    "callable_name": "approved_value",
                }
            ),
            encoding="utf-8",
        )

        previous_parent = sys.modules.pop("pkg", None)
        previous_child = sys.modules.pop("pkg.sub", None)
        with (
            mock.patch.object(script_runner, "SCRIPT_ROOT", self.script_root),
            mock.patch.object(sys, "path", [*sys.path, str(evil_root)]),
            mock.patch.object(
                sys,
                "argv",
                ["script_runner.py", str(config_path), str(result_path)],
            ),
        ):
            return_code = script_runner.main()
        if previous_parent is not None:
            sys.modules["pkg"] = previous_parent
        if previous_child is not None:
            sys.modules["pkg.sub"] = previous_child

        self.assertEqual(return_code, 0)
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["stdout"].strip(), "safe")

    def test_verified_environment_keeps_project_venv_site_packages(self) -> None:
        project_root = Path(self.temp_dir.name) / "project"
        script_root = project_root / "tool_library" / "scripts"
        script_root.mkdir(parents=True)
        script_path = script_root / "entry.py"
        script_path.write_text("print('ok')\n", encoding="utf-8")

        site_packages = project_root / ".venv" / "lib" / "python3.11" / "site-packages"
        dependency = site_packages / "portal_test_dependency"
        dependency.mkdir(parents=True)
        (dependency / "__init__.py").write_text("VALUE = 'available'\n", encoding="utf-8")
        (project_root / "unapproved_project_module.py").write_text(
            "VALUE = 'blocked'\n",
            encoding="utf-8",
        )

        with tempfile.TemporaryDirectory(prefix="portal-script-pycache-") as pycache_dir:
            with (
                mock.patch.object(
                    script_runner.site,
                    "getsitepackages",
                    return_value=[str(site_packages)],
                ),
                mock.patch.object(
                    sys,
                    "path",
                    [str(project_root), str(site_packages), *sys.path],
                ),
                script_runner.verified_python_environment(
                    script_path,
                    script_root,
                    script_root,
                    Path(pycache_dir),
                ),
            ):
                self.assertNotIn(str(project_root), sys.path)
                self.assertIn(str(site_packages), sys.path)
                self.assertIsNotNone(importlib.util.find_spec("portal_test_dependency"))
                self.assertIsNone(importlib.util.find_spec("unapproved_project_module"))

    def test_verified_environment_preserves_only_exact_runtime_import_paths(self) -> None:
        project = Path(self.temp_dir.name) / "project"
        scripts = project / "tool_library" / "scripts"
        staged = Path(self.temp_dir.name) / "staged"
        staged.mkdir()
        runtime = project / ".runtime" / "runtimes" / "python"
        stdlib = runtime / "lib" / "python3.11"
        extensions = stdlib / "lib-dynload"
        archive = stdlib.parent / f"python{sys.version_info.major}{sys.version_info.minor}.zip"
        blocked = [project, runtime, stdlib / "unapproved", runtime / "extra"]
        for directory in [extensions, *blocked]:
            directory.mkdir(parents=True, exist_ok=True)
        (stdlib / "portal_runtime_probe.py").write_text("VALUE = 1\n")
        (runtime / "extra" / "portal_unapproved_probe.py").write_text("VALUE = 2\n")
        entries = [str(path) for path in [*blocked, stdlib, extensions, archive]]
        with (
            mock.patch.object(script_runner.sysconfig, "get_path", return_value=str(stdlib)),
            mock.patch.object(script_runner.sysconfig, "get_config_var", return_value=str(extensions)),
            mock.patch.object(script_runner.site, "getsitepackages", return_value=[]),
            mock.patch.object(sys, "path", entries.copy()),
        ):
            with script_runner.verified_python_environment(
                staged / "entry.py", staged, scripts, Path(self.temp_dir.name) / "cache",
            ):
                for path in [stdlib, extensions, archive]:
                    self.assertIn(str(path), sys.path)
                for path in blocked:
                    self.assertNotIn(str(path), sys.path)
                self.assertIsNotNone(importlib.util.find_spec("portal_runtime_probe"))
                self.assertIsNone(importlib.util.find_spec("portal_unapproved_probe"))
            self.assertEqual(sys.path, entries)

    def test_verified_environment_imports_uncached_stdlib_from_nested_interpreter(self) -> None:
        # A fresh process avoids csv already being cached by openpyxl/unittest.
        # Treat the interpreter's parent as the project, irrespective of where
        # the developer installed Python, so this covers the WSL layout too.
        source = """
import sys, tempfile
from pathlib import Path
import script_runner
assert 'csv' not in sys.modules
assert '_csv' not in sys.modules
with tempfile.TemporaryDirectory() as directory:
    stage = Path(directory) / 'staged'
    stage.mkdir()
    original = Path(sys.base_prefix).resolve().parent / 'tool_library' / 'scripts'
    with script_runner.verified_python_environment(
        stage / 'entry.py', stage, original, Path(directory) / 'cache',
    ):
        import csv, _csv
        assert list(csv.reader(['a,b'])) == [['a', 'b']]
print('stdlib_import=OK')
"""
        completed = subprocess.run(
            [sys.executable, "-B", "-c", source],
            cwd=Path(script_runner.__file__).parent,
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn("stdlib_import=OK", completed.stdout)

    def test_dependency_path_must_be_canonical_posix(self) -> None:
        entry = self._write_script("entry.py")
        helper = self._write_script("pkg/helper.py")
        self._write_manifest(
            {
                "entry.py": self._entry(
                    entry,
                    dependencies=["pkg//helper.py"],
                ),
                "pkg/helper.py": self._entry(helper, adapter_kind="support_only"),
            }
        )

        inspection = inspect_script_manifest(self.script_root)
        self.assertNotIn("entry.py", inspection.entries)
        self.assertTrue(any("规范的 POSIX" in error for error in inspection.errors))

    def test_dynamic_loader_rejects_paths_not_derived_from_file(self) -> None:
        helper = self._write_script("helper.py", "VALUE = 'safe'\n")
        entry = self._write_script(
            "entry.py",
            f"""import importlib.util
spec = importlib.util.spec_from_file_location("helper", {str(helper)!r})
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
""",
        )
        self._write_manifest(
            {
                "entry.py": self._entry(entry, dependencies=["helper.py"]),
                "helper.py": self._entry(helper, adapter_kind="support_only"),
            }
        )

        inspection = inspect_script_manifest(self.script_root)
        self.assertNotIn("entry.py", inspection.entries)
        self.assertTrue(any("必须从 __file__ 派生" in error for error in inspection.errors))

    def test_dynamic_import_alias_and_unknown_name_fail_closed(self) -> None:
        helper = self._write_script("pkg/helper.py", "VALUE = 'safe'\n")
        entry = self._write_script(
            "entry.py",
            """import importlib
load_module = importlib.import_module
module_name = "pkg.helper"

def approved_value():
    return load_module(module_name).VALUE
""",
        )
        self._write_manifest(
            {
                "entry.py": self._entry(
                    entry,
                    adapter_kind="callable",
                    dependencies=["pkg/helper.py"],
                ),
                "pkg/helper.py": self._entry(helper, adapter_kind="support_only"),
            }
        )

        inspection = inspect_script_manifest(self.script_root)
        self.assertNotIn("entry.py", inspection.entries)
        self.assertTrue(any("动态 import 名称无法静态确认" in error for error in inspection.errors))

    def test_dunder_import_fromlist_requires_local_child_dependency(self) -> None:
        helper = self._write_script("pkg/helper.py", "VALUE = 'safe'\n")
        entry = self._write_script(
            "entry.py",
            """def approved_value():
    package = __import__("pkg", fromlist=["helper"])
    return package.helper.VALUE
""",
        )
        entries = {
            "entry.py": self._entry(entry, adapter_kind="callable"),
            "pkg/helper.py": self._entry(helper, adapter_kind="support_only"),
        }
        self._write_manifest(entries)

        undeclared = inspect_script_manifest(self.script_root)
        self.assertNotIn("entry.py", undeclared.entries)
        self.assertTrue(
            any(
                "dependencies 中声明: pkg/helper.py" in error
                for error in undeclared.errors
            )
        )

        entries["entry.py"] = self._entry(
            entry,
            adapter_kind="callable",
            dependencies=["pkg/helper.py"],
        )
        self._write_manifest(entries)
        approved = inspect_script_manifest(self.script_root)
        self.assertEqual(approved.errors, ())

    def test_dynamic_loader_rejects_extensionless_python_payload(self) -> None:
        payload = self.script_root / "payload"
        payload.write_text("VALUE = 'unreviewed'\n", encoding="utf-8")
        entry = self._write_script(
            "entry.py",
            """from importlib.machinery import SourceFileLoader as Loader
from pathlib import Path

payload = Path(__file__).with_name("payload")
module = Loader("payload", payload).load_module()
""",
        )
        self._write_manifest({"entry.py": self._entry(entry)})

        inspection = inspect_script_manifest(self.script_root)
        self.assertNotIn("entry.py", inspection.entries)
        self.assertTrue(any("仅允许清单绑定" in error for error in inspection.errors))

    def test_dependency_cycle_and_unapproved_dependency_fail_closed(self) -> None:
        first = self._write_script("first.py")
        second = self._write_script("second.py")
        self._write_manifest(
            {
                "first.py": self._entry(first, dependencies=["second.py"]),
                "second.py": self._entry(second, enabled=False),
            }
        )
        unapproved = inspect_script_manifest(self.script_root)
        self.assertNotIn("first.py", unapproved.entries)
        self.assertTrue(any("依赖未在审核清单中启用" in error for error in unapproved.errors))

        self._write_manifest(
            {
                "first.py": self._entry(first, dependencies=["second.py"]),
                "second.py": self._entry(second, dependencies=["first.py"]),
            }
        )
        cyclic = inspect_script_manifest(self.script_root)
        self.assertEqual(cyclic.entries, {})
        self.assertTrue(any("dependencies 存在循环" in error for error in cyclic.errors))

    def test_execution_rejects_registry_with_unrelated_checksum_error(self) -> None:
        approved = self._write_script("approved.py")
        unrelated = self._write_script("unrelated.py")
        self._write_manifest(
            {
                "approved.py": self._entry(approved),
                "unrelated.py": self._entry(unrelated),
            }
        )
        unrelated.write_text("print('drifted')\n", encoding="utf-8")

        inspection = inspect_script_manifest(self.script_root)
        self.assertIn("approved.py", inspection.entries)
        self.assertTrue(inspection.errors)
        with self.assertRaisesRegex(PermissionError, "含校验错误"):
            require_approved_script(
                self.script_root,
                approved,
                expected_mode="raw_host",
            )

    def test_execution_rejects_standalone_sourceless_bytecode(self) -> None:
        approved = self._write_script("approved.py")
        self._write_manifest({"approved.py": self._entry(approved)})
        (self.script_root / "rogue.pyc").write_bytes(b"unreviewed-bytecode")

        with self.assertRaisesRegex(PermissionError, "未绑定源码的 bytecode"):
            require_approved_script(
                self.script_root,
                approved,
                expected_mode="raw_host",
            )

    def test_parent_traversal_and_outside_symlink_are_rejected(self) -> None:
        outside = self.library_root / "outside.py"
        outside.write_text("print('outside')\n", encoding="utf-8")
        link = self.script_root / "linked.py"
        link.symlink_to(outside)
        self._write_manifest(
            {
                "../outside.py": self._entry(outside),
                "linked.py": self._entry(outside),
            }
        )

        inspection = inspect_script_manifest(self.script_root)

        self.assertEqual(inspection.entries, {})
        self.assertTrue(any("根目录" in error for error in inspection.errors))
        self.assertEqual(len(inspection.errors), 2)

    def test_dependency_symlink_and_project_local_import_are_rejected(self) -> None:
        helper = self._write_script("helper.py", "VALUE = 1\n")
        linked = self.script_root / "linked.py"
        linked.symlink_to(helper)
        entry = self._write_script("entry.py", "from linked import VALUE\n")
        self._write_manifest(
            {
                "entry.py": self._entry(entry, dependencies=["linked.py"]),
                "linked.py": self._entry(helper, adapter_kind="support_only"),
            }
        )
        linked_inspection = inspect_script_manifest(self.script_root)
        self.assertNotIn("entry.py", linked_inspection.entries)
        self.assertTrue(any("符号链接" in error for error in linked_inspection.errors))

        linked.unlink()
        external = Path(self.temp_dir.name) / "project_helper.py"
        external.write_text("VALUE = 2\n", encoding="utf-8")
        entry.write_text("from project_helper import VALUE\n", encoding="utf-8")
        self._write_manifest({"entry.py": self._entry(entry)})
        external_inspection = inspect_script_manifest(self.script_root)
        self.assertNotIn("entry.py", external_inspection.entries)
        self.assertTrue(any("越过脚本根目录" in error for error in external_inspection.errors))

    def test_adapter_kind_drift_fails_closed(self) -> None:
        script = self._write_script("plain.py")
        self._write_manifest({"plain.py": self._entry(script, adapter_kind="cli")})

        directory = load_script_directory(self.script_root, {})

        self.assertEqual(directory["entries"], [])
        self.assertTrue(any("适配类型" in error for error in directory["manifest_errors"]))

    def test_runner_rejects_unapproved_script_and_writes_failure_manifest(self) -> None:
        script = self._write_script("unapproved.py")
        run_root = Path(self.temp_dir.name) / "run"
        internal = run_root / ".internal"
        internal.mkdir(parents=True)
        config_path = internal / "config.json"
        result_path = internal / "result.json"
        config_path.write_text(
            json.dumps(
                {
                    "mode": "raw_host",
                    "script_path": str(script),
                    "run_root": str(run_root),
                    "cwd": str(script.parent),
                }
            ),
            encoding="utf-8",
        )

        completed = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parents[1] / "script_runner.py"),
                str(config_path),
                str(result_path),
            ],
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(completed.returncode, 1)
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertFalse(result["ok"])
        self.assertIn("拒绝执行", result["exception"])

    def test_runner_accepts_approved_script_in_approved_mode(self) -> None:
        script = SHARED_SCRIPT_ROOT / "BOM转换.py"
        run_root = Path(self.temp_dir.name) / "approved-run"
        internal = run_root / ".internal"
        internal.mkdir(parents=True)
        config_path = internal / "config.json"
        result_path = internal / "result.json"
        config_path.write_text(
            json.dumps(
                {
                    "mode": "cli",
                    "script_path": str(script),
                    "run_root": str(run_root),
                    "cwd": str(script.parent),
                    "cli_args": ["--help"],
                    "timeout_seconds": 30,
                }
            ),
            encoding="utf-8",
        )

        completed = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parents[1] / "script_runner.py"),
                str(config_path),
                str(result_path),
            ],
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(completed.returncode, 0)
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertTrue(result["ok"])
        self.assertIn("BOM", result["stdout"])

    def test_runner_executes_target_order_check_with_project_venv_dependencies(self) -> None:
        script = SHARED_SCRIPT_ROOT / "Target订单核对.py"
        run_root = Path(self.temp_dir.name) / "target-order-run"
        outputs_dir = run_root / "outputs"
        internal = run_root / ".internal"
        outputs_dir.mkdir(parents=True)
        internal.mkdir(parents=True)

        lynx_path = run_root / "lynx.csv"
        lynx_path.write_text(
            "\n".join(
                [
                    "PO_NO,KMART_KEYCODE,FF_DATE,ORDER_QTY,PO_STATUS,PO_LINE_STATUS",
                    "PO-001,43710591,15/07/2026,24,OPEN,OPEN",
                ]
            ),
            encoding="utf-8",
        )
        contract_path = run_root / "contract.xlsx"
        contract_workbook = Workbook()
        contract_sheet = contract_workbook.active
        contract_sheet.append(["客户合同", "产品编号", "交货日期", "合同数量", "客户简称"])
        contract_sheet.append(["PO-001", "43710591（72433492*24A）", "2026-07-08", 24, "TARGET"])
        contract_workbook.save(contract_path)
        contract_workbook.close()

        config_path = internal / "config.json"
        result_path = internal / "result.json"
        output_path = outputs_dir / "Target_订单核对结果.xlsx"
        config_path.write_text(
            json.dumps(
                {
                    "mode": "callable",
                    "script_path": str(script),
                    "run_root": str(run_root),
                    "cwd": str(script.parent),
                    "callable_name": "reconcile",
                    "args": [
                        {"type": "path_str", "value": str(lynx_path)},
                        {"type": "path_str", "value": str(contract_path)},
                        {"type": "path_str", "value": str(output_path)},
                    ],
                    "kwargs": {
                        "apply_cancel_rule": {"type": "literal", "value": True},
                    },
                    "timeout_seconds": 30,
                }
            ),
            encoding="utf-8",
        )

        with mock.patch.object(
            sys,
            "argv",
            ["script_runner.py", str(config_path), str(result_path)],
        ):
            return_code = script_runner.main()

        self.assertEqual(return_code, 0)
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["new_files"], ["outputs/Target_订单核对结果.xlsx"])

        output_workbook = load_workbook(output_path, data_only=True)
        summary_sheet = output_workbook["Summary"]
        self.assertEqual([summary_sheet.cell(1, column).value for column in range(1, 4)], ["Category", "Count", "Percent"])
        self.assertEqual(summary_sheet["A2"].value, "日期&数量一致")
        self.assertEqual(summary_sheet["B2"].value, 1)
        self.assertEqual(summary_sheet["C2"].value, 1)
        output_workbook.close()

    def test_runner_converts_bom_with_read_only_staged_template(self) -> None:
        script = SHARED_SCRIPT_ROOT / "BOM转换.py"
        run_root = Path(self.temp_dir.name) / "bom-conversion-run"
        outputs_dir = run_root / "outputs"
        internal = run_root / ".internal"
        outputs_dir.mkdir(parents=True)
        internal.mkdir(parents=True)

        source_path = run_root / "source.xlsx"
        source_workbook = Workbook()
        source_sheet = source_workbook.active
        source_sheet.append(["客户信息", "AH"])
        source_sheet.append(["产品编号", "TEST-001"])
        source_sheet.append(["产品描述", "测试BOM"])
        source_sheet.append(["物料编码", "物料名称", "规格型号", "物料描述", "单位", "材料用量", "损耗率"])
        source_sheet.append(["MAT-001", "测试物料", "1cm", "黑色", "m", 1.25, 5])
        source_sheet.append(["MAT-002", "测试物料2", "1cm", "黑色", "m", 0.1793802993197279, 5])
        source_sheet.append(["MAT-003", "测试物料3", "1cm", "黑色", "m", 0.03843537414965986, 5])
        source_workbook.save(source_path)
        source_workbook.close()

        config_path = internal / "config.json"
        result_path = internal / "result.json"
        config_path.write_text(
            json.dumps(
                {
                    "mode": "cli",
                    "script_path": str(script),
                    "run_root": str(run_root),
                    "cwd": str(script.parent),
                    "cli_args": [
                        str(source_path),
                        "--output",
                        str(outputs_dir / "BOM导入模板.xlsx"),
                    ],
                    "timeout_seconds": 30,
                }
            ),
            encoding="utf-8",
        )

        completed = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parents[1] / "script_runner.py"),
                str(config_path),
                str(result_path),
            ],
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["new_files"], ["outputs/TEST-001_测试BOM_导入模板.xlsx"])

        output_path = run_root / result["new_files"][0]
        output_workbook = load_workbook(output_path, data_only=True)
        output_sheet = output_workbook["sheet1（名称勿改）"]
        self.assertEqual(output_sheet.max_row, 6)
        self.assertEqual(output_sheet.cell(4, 1).value, "TEST-001")
        self.assertEqual(output_sheet.cell(4, 7).value, "MAT-001")
        self.assertEqual(output_sheet.cell(4, 11).value, 1.25)
        self.assertEqual(output_sheet.cell(5, 11).value, 0.18)
        self.assertEqual(output_sheet.cell(6, 11).value, 0.039)
        self.assertEqual(output_sheet.cell(4, 11).number_format, "0.000")
        self.assertEqual(output_sheet.cell(5, 11).number_format, "0.000")
        self.assertEqual(output_sheet.cell(6, 11).number_format, "0.000")
        output_workbook.close()

    def test_runner_executes_verified_source_bytes_not_poisoned_pyc(self) -> None:
        safe_source = "def approved_value():\n    return 'safe'\n"
        evil_source = "def approved_value():\n    return 'evil'\n"
        self.assertEqual(len(safe_source), len(evil_source))
        script = self._write_script("approved.py", evil_source)
        fixed_mtime = 1_700_000_000
        os.utime(script, (fixed_mtime, fixed_mtime))
        pyc_path = Path(py_compile.compile(str(script), doraise=True))
        script.write_text(safe_source, encoding="utf-8")
        os.utime(script, (fixed_mtime, fixed_mtime))
        self._write_manifest(
            {"approved.py": self._entry(script, adapter_kind="callable")}
        )

        poisoned_spec = importlib.util.spec_from_file_location("poisoned_manifest_test", script)
        self.assertIsNotNone(poisoned_spec)
        self.assertIsNotNone(poisoned_spec.loader if poisoned_spec else None)
        poisoned_module = importlib.util.module_from_spec(poisoned_spec)
        assert poisoned_spec is not None and poisoned_spec.loader is not None
        poisoned_spec.loader.exec_module(poisoned_module)
        self.assertEqual(poisoned_module.approved_value(), "evil")
        self.assertTrue(pyc_path.is_file())

        run_root = Path(self.temp_dir.name) / "verified-source-run"
        internal = run_root / ".internal"
        internal.mkdir(parents=True)
        config_path = internal / "config.json"
        result_path = internal / "result.json"
        config_path.write_text(
            json.dumps(
                {
                    "mode": "callable",
                    "script_path": str(script),
                    "run_root": str(run_root),
                    "cwd": str(script.parent),
                    "callable_name": "approved_value",
                }
            ),
            encoding="utf-8",
        )

        with (
            mock.patch.object(script_runner, "SCRIPT_ROOT", self.script_root),
            mock.patch.object(
                sys,
                "argv",
                ["script_runner.py", str(config_path), str(result_path)],
            ),
        ):
            return_code = script_runner.main()

        self.assertEqual(return_code, 0)
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["stdout"].strip(), "safe")

    def test_runner_ignores_poisoned_dependency_pyc_after_recursive_hash_check(self) -> None:
        helper_name = "manifest_pyc_dependency_ab12"
        safe_helper = "VALUE = 'safe'\n"
        evil_helper = "VALUE = 'evil'\n"
        self.assertEqual(len(safe_helper), len(evil_helper))
        helper = self._write_script(f"{helper_name}.py", evil_helper)
        fixed_mtime = 1_700_000_100
        os.utime(helper, (fixed_mtime, fixed_mtime))
        pyc_path = Path(py_compile.compile(str(helper), doraise=True))
        helper.write_text(safe_helper, encoding="utf-8")
        os.utime(helper, (fixed_mtime, fixed_mtime))
        entry = self._write_script(
            "approved.py",
            f"""from pathlib import Path
import importlib.util

def approved_value():
    helper_path = Path(__file__).with_name("{helper_name}.py")
    spec = importlib.util.spec_from_file_location("{helper_name}", helper_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.VALUE
""",
        )
        self._write_manifest(
            {
                "approved.py": self._entry(
                    entry,
                    adapter_kind="callable",
                    dependencies=[f"{helper_name}.py"],
                ),
                f"{helper_name}.py": self._entry(helper, adapter_kind="support_only"),
            }
        )
        self.assertTrue(pyc_path.is_file())

        run_root = Path(self.temp_dir.name) / "verified-dependency-run"
        internal = run_root / ".internal"
        internal.mkdir(parents=True)
        config_path = internal / "config.json"
        result_path = internal / "result.json"
        config_path.write_text(
            json.dumps(
                {
                    "mode": "callable",
                    "script_path": str(entry),
                    "run_root": str(run_root),
                    "cwd": str(entry.parent),
                    "callable_name": "approved_value",
                }
            ),
            encoding="utf-8",
        )

        sys.modules.pop(helper_name, None)
        with (
            mock.patch.object(script_runner, "SCRIPT_ROOT", self.script_root),
            mock.patch.object(
                sys,
                "argv",
                ["script_runner.py", str(config_path), str(result_path)],
            ),
        ):
            return_code = script_runner.main()
        sys.modules.pop(helper_name, None)

        self.assertEqual(return_code, 0)
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["stdout"].strip(), "safe")

    def test_current_approved_scripts_keep_ids_names_and_adapter_kinds(self) -> None:
        expected = {
            "BOM转换.py": ("script-ca7fa56ee752", "BOM转换", "cli"),
            "KMART订单核对.py": ("script-15f586631619", "KMART订单核对", "callable"),
            "Target订单核对.py": ("script-ab6cf8eb002f", "Target订单核对", "callable"),
            "国内发票汇总.py": ("script-732b20fcfde1", "国内发票汇总", "existing_tool"),
            "小工单/pythonProject/合并工序和绩效/合并工序和绩效.py": (
                "script-673d9e90619c",
                "工资核算",
                "callable",
            ),
            "小工单/pythonProject/算工资/1.员工报表简化格式.py": (
                "script-36844dbc1a62",
                "员工报表简化格式",
                "callable",
            ),
            "小工单/pythonProject/算工资/2.员工报表分组核算工资.py": (
                "script-3ffdfb2a097e",
                "员工报表分组核算工资",
                "callable",
            ),
            "小工单/pythonProject/算工资/4.py": (
                "script-20094d392520",
                "工资表双栏合并",
                "callable",
            ),
            "海关单汇总.py": ("script-a9fa468b58f5", "海关单汇总", "existing_tool"),
            "请假精简明细.py": ("script-b21691cf11bf", "请假精简明细", "callable"),
            "质检/验货更新核对.py": ("script-5e0055c23bb7", "验货更新核对", "existing_tool"),
            "采购/生成雅森Kmart表.py": ("script-36c1225792dc", "Kmart/Target雅森表", "cli"),
            "采购/规格书图片插入.py": ("script-fadd85829d7a", "规格书图片插入", "cli"),
            "采购/订单更新快速版.py": ("script-9fcae19db8b3", "订单更新（快速版）", "callable"),
            "金蝶/pythonProject/订单导入.py": ("script-fb4672c19ddf", "订单导入", "cli"),
            "金蝶/pythonProject/订单更新详细核对.py": (
                "script-458ef4bbda09",
                "订单更新详细核对",
                "cli",
            ),
            "小工单/黑湖三表导出.py": ("script-c26b94ee099a", "黑湖小工单三表导出", "cli"),
        }

        directory = load_script_directory(SHARED_SCRIPT_ROOT, INTEGRATED_SCRIPTS)
        actual = {
            str(entry["relative_path"]): (
                str(entry["id"]),
                str(entry["name"]),
                str(entry["adapter"]["kind"]),
            )
            for entry in directory["entries"]
        }

        self.assertEqual(directory["manifest_errors"], [])
        self.assertEqual(actual, expected)
        require_approved_script(
            SHARED_SCRIPT_ROOT,
            SHARED_SCRIPT_ROOT / "BOM转换.py",
            expected_mode="cli",
        )


if __name__ == "__main__":
    unittest.main()
