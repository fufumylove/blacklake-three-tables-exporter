from __future__ import annotations

import ast
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import types
import unittest
from unittest import mock
import zipfile

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import MergedCell

from deploy.output_fixtures import completed_formula_template
from processors import formula_simplifier, mark_tools


REPO = Path(__file__).resolve().parents[1]
MARK_DESKTOP = REPO / "desktop" / "mark_tools"
FORMULA_DESKTOP = REPO / "desktop" / "formula_simplifier"
MARK_DATA = REPO / "tool_library" / "data" / "mark_tools"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _literal_assignment(path: Path, name: str):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{path} does not assign {name}")


def _xlsx_members(path_or_bytes) -> dict[str, bytes]:
    source = io.BytesIO(path_or_bytes) if isinstance(path_or_bytes, bytes) else path_or_bytes
    with zipfile.ZipFile(source) as archive:
        assert archive.testzip() is None
        # Saving two equivalent workbooks at different instants may only change
        # the package modification timestamp in core.xml.
        return {
            name: archive.read(name)
            for name in sorted(archive.namelist())
            if name != "docProps/core.xml"
        }


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _pe_metadata(path: Path) -> dict[str, int]:
    data = path.read_bytes()
    if data[:2] != b"MZ":
        raise AssertionError(f"{path} is not a DOS/PE executable")
    pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe_offset : pe_offset + 4] != b"PE\0\0":
        raise AssertionError(f"{path} has no PE signature")
    optional = pe_offset + 24
    checksum_offset = optional + 64
    return {
        "machine": struct.unpack_from("<H", data, pe_offset + 4)[0],
        "magic": struct.unpack_from("<H", data, optional)[0],
        "subsystem": struct.unpack_from("<H", data, optional + 68)[0],
        "os_major": struct.unpack_from("<H", data, optional + 40)[0],
        "os_minor": struct.unpack_from("<H", data, optional + 42)[0],
        "subsystem_major": struct.unpack_from("<H", data, optional + 48)[0],
        "subsystem_minor": struct.unpack_from("<H", data, optional + 50)[0],
        "header_checksum": struct.unpack_from("<I", data, checksum_offset)[0],
        "computed_checksum": _pe_checksum(data, checksum_offset),
    }


def _pe_checksum(data: bytes, checksum_offset: int) -> int:
    checksum = 0
    for offset in range(0, len(data), 2):
        if checksum_offset <= offset < checksum_offset + 4:
            word = 0
        else:
            word = data[offset]
            if offset + 1 < len(data):
                word |= data[offset + 1] << 8
        checksum = (checksum & 0xFFFF) + (checksum >> 16) + word
    checksum = (checksum & 0xFFFF) + (checksum >> 16)
    checksum = (checksum & 0xFFFF) + (checksum >> 16)
    return (checksum + len(data)) & 0xFFFFFFFF


class DesktopWindowsSourceContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mark_build = _load_module("desktop_mark_build_contract", MARK_DESKTOP / "build.py")

    def test_mark_worker_modes_and_packaged_template_closure_match_builder(self) -> None:
        worker_tools = _literal_assignment(MARK_DESKTOP / "worker.py", "TOOLS")
        builder_tools = {
            mode: (title, template_names)
            for mode, (title, template_names, _color) in self.mark_build.MODES.items()
        }
        self.assertEqual(worker_tools, builder_tools)
        self.assertEqual(set(self.mark_build.MAPPING), {
            name for _title, names in worker_tools.values() for name in names
        })
        self.assertEqual(len(self.mark_build.MAPPING), 11)
        for packaged_name, source_name in self.mark_build.MAPPING.items():
            with self.subTest(template=packaged_name):
                template = MARK_DATA / source_name
                self.assertTrue(template.is_file(), template)
                with zipfile.ZipFile(template) as archive:
                    self.assertIsNone(archive.testzip())

    def test_mark_builder_and_launcher_have_an_offline_x86_gui_contract(self) -> None:
        build = (MARK_DESKTOP / "build.py").read_text(encoding="utf-8")
        launcher = (MARK_DESKTOP / "launcher.c").read_text(encoding="utf-8")
        for required in (
            "x86-windows-gnu", "-nostdlib", "WinMainCRTStartup", "--subsystem,windows",
            "MajorOperatingSystemVersion = 5", "MajorSubsystemVersion = 5",
            "generate_checksum()", "Machine == 0x14c", "windows_runtime_tested': False",
        ):
            self.assertIn(required, build)
        for required in (
            "GetTempFileNameW", "CREATE_NEW", "SetupIterateCabinetW", "RT_RCDATA",
            "FILE_ATTRIBUTE_REPARSE_POINT", "pythonw.exe", "desktop_ui.py", "clean_directory(root)",
        ):
            self.assertIn(required, launcher)

    def test_formula_builder_and_launcher_have_an_offline_x64_gui_contract(self) -> None:
        build = (FORMULA_DESKTOP / "build.py").read_text(encoding="utf-8")
        launcher = (FORMULA_DESKTOP / "launcher.c").read_text(encoding="utf-8")
        for required in (
            "python-3.13.15-embed-amd64.zip", "openpyxl-3.1.5-py2.py3-none-any.whl",
            "et_xmlfile-2.0.0-py3-none-any.whl", "x86_64-windows-gnu", "-nostdlib",
            "WinMainCRTStartup", "--subsystem,windows", '"windows_runtime_tested": False',
        ):
            self.assertIn(required, build)
        for required in (
            "GetOpenFileNameW", "GetSaveFileNameW", "OFN_OVERWRITEPROMPT", "GetTempFileNameW",
            "CREATE_NEW", "SetupIterateCabinetW", "FILE_ATTRIBUTE_REPARSE_POINT",
            "python.exe", "worker.py", "CREATE_NO_WINDOW", "clean_directory(root)",
        ):
            self.assertIn(required, launcher)

    def test_builders_default_new_manifests_to_not_windows_runtime_accepted(self) -> None:
        mark_build = (MARK_DESKTOP / "build.py").read_text(encoding="utf-8")
        formula_build = (FORMULA_DESKTOP / "build.py").read_text(encoding="utf-8")
        readme = (MARK_DESKTOP / "README.md").read_text(encoding="utf-8")
        self.assertIn("'windows_runtime_tested': False", mark_build)
        self.assertIn('"windows_runtime_tested": False', formula_build)
        self.assertIn("尚未在 Windows 真机或虚拟机中执行", readme)


class DesktopProcessorParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mark_build = _load_module("desktop_mark_build_parity", MARK_DESKTOP / "build.py")
        cls.legacy_engine = cls._load_lowered_mark_engine()

    @classmethod
    def _load_lowered_mark_engine(cls):
        lowered = cls.mark_build.lower_engine()
        ast.parse(lowered, feature_version=(3, 4))
        compatibility = types.ModuleType("legacy_compat")
        compatibility.Path = Path
        compatibility.openpyxl = sys.modules["openpyxl"]
        compatibility.load_workbook = load_workbook
        compatibility.MergedCell = MergedCell
        compatibility.writable_cell = mark_tools.writable_cell
        module = types.ModuleType("lowered_mark_engine_under_test")
        with mock.patch.dict(sys.modules, {"legacy_compat": compatibility}):
            exec(compile(lowered, "mark_engine.py", "exec"), module.__dict__)
        return module

    @staticmethod
    def _mark_fixture(path: Path) -> None:
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "汇总"
        sheet.append([
            "交货日期", "销售合同", "客户合同", "客户简称", "中文品名", "产品编号",
            "英文品名", "合同数量", "计量单位", "单箱", "装量", "箱数", "长", "宽",
            "高", "净重", "毛重", "体积",
        ])
        rows = [
            ("AU", "KMART040", "43752935"),
            ("NZ", "KMART040", "43754205"),
            ("TG", "Target040", "43754311 (987654)"),
        ]
        for market, customer, product_code in rows:
            sheet.append([
                "2026-09-10", "SC-" + market, "PO-" + market, customer, "测试收纳盒",
                product_code, "TEST STORAGE BOX", 120, "PCS", 12, 12, 10, 55, 26, 20,
                3.5, 4.3, 0.1,
            ])
        sheet.append([cell.value for cell in sheet[2]])
        workbook.save(path)
        workbook.close()

    def test_python34_lowered_mark_engine_matches_current_processor_for_all_four_tools(self) -> None:
        functions = {
            "standard": "generate_standard_mark_files",
            "cambodia": "generate_cambodia_mark_files",
            "christmas": "generate_christmas_mark_files",
            "home040": "generate_xmas_mark_files",
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "orders.xlsx"
            self._mark_fixture(source)
            original_hash = _sha256(source)
            for mode, function_name in functions.items():
                with self.subTest(mode=mode):
                    names = self.mark_build.MODES[mode][1]
                    templates = [MARK_DATA / self.mark_build.MAPPING[name] for name in names]
                    current_dir = root / mode / "current"
                    lowered_dir = root / mode / "lowered"
                    current, current_issues = getattr(mark_tools, function_name)(
                        source, *templates, output_dir=current_dir,
                        filename_fields=("delivery_date", "customer_order", "product_code"),
                    )
                    lowered, lowered_issues = getattr(self.legacy_engine, function_name)(
                        source, *templates, output_dir=lowered_dir,
                        filename_fields=("delivery_date", "customer_order", "product_code"),
                    )
                    self.assertEqual(current_issues, lowered_issues)
                    self.assertEqual([path.name for path in current], [path.name for path in lowered])
                    self.assertGreater(len(current), 0)
                    for expected, actual in zip(current, lowered):
                        self.assertEqual(_xlsx_members(expected), _xlsx_members(actual), expected.name)
            self.assertEqual(_sha256(source), original_hash)

    def test_formula_desktop_worker_matches_current_processor_and_preserves_source(self) -> None:
        worker = _load_module("desktop_formula_worker_parity", FORMULA_DESKTOP / "worker.py")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "已完成公式.xltx"
            output = root / "已完成公式-新.xlsx"
            status = root / "status.txt"
            source.write_bytes(completed_formula_template())
            source_hash = _sha256(source)
            expected = formula_simplifier.simplify_formula_workbook(source, source_name=source.name)
            with mock.patch.dict(sys.modules, {"formula_simplifier": formula_simplifier}), mock.patch.object(
                sys, "argv", ["worker.py", str(source), str(output), str(status)]
            ):
                self.assertEqual(worker.main(), 0)
            self.assertEqual(_sha256(source), source_hash)
            self.assertEqual(_xlsx_members(expected.workbook_bytes), _xlsx_members(output))
            message = status.read_text(encoding="utf-16-le")
            self.assertIn("处理完成", message)
            self.assertIn(str(output), message)


class OptionalBuiltWindowsArtifactTests(unittest.TestCase):
    """Opt-in package checks; these do not execute an EXE or prove Windows acceptance."""

    def test_mark_executables_match_manifest_and_pe_contract(self) -> None:
        executable_dir = os.environ.get("DESKTOP_QA_MARK_EXE_DIR")
        manifest_path = os.environ.get("DESKTOP_QA_MARK_MANIFEST")
        self.assertTrue(
            executable_dir and manifest_path,
            "set both DESKTOP_QA_MARK_EXE_DIR and DESKTOP_QA_MARK_MANIFEST",
        )
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
        self.assertFalse(manifest["windows_runtime_tested"])
        self.assertEqual(manifest["processor_sha256"], _sha256(REPO / "processors" / "mark_tools.py"))
        expected_names = {title + ".exe" for title, _names, _color in _load_module(
            "desktop_mark_build_artifacts", MARK_DESKTOP / "build.py"
        ).MODES.values()}
        files = {entry["name"]: entry for entry in manifest["files"]}
        self.assertEqual(set(files), expected_names)
        for name in sorted(expected_names):
            with self.subTest(executable=name):
                executable = Path(executable_dir) / name
                self.assertEqual(_sha256(executable), files[name]["sha256"])
                pe = _pe_metadata(executable)
                self.assertEqual((pe["machine"], pe["magic"], pe["subsystem"]), (0x14C, 0x10B, 2))
                self.assertGreater(pe["header_checksum"], 0)
                self.assertEqual(pe["header_checksum"], pe["computed_checksum"])

    def test_formula_executable_matches_manifest_and_pe_contract(self) -> None:
        executable_path = os.environ.get("DESKTOP_QA_FORMULA_EXE")
        manifest_path = os.environ.get("DESKTOP_QA_FORMULA_MANIFEST")
        self.assertTrue(
            executable_path and manifest_path,
            "set both DESKTOP_QA_FORMULA_EXE and DESKTOP_QA_FORMULA_MANIFEST",
        )
        executable = Path(executable_path)
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
        self.assertFalse(manifest["windows_runtime_tested"])
        self.assertEqual(manifest["filename"], executable.name)
        self.assertEqual(manifest["sha256"], _sha256(executable))
        self.assertEqual(manifest["processor_sha256"], _sha256(REPO / "processors" / "formula_simplifier.py"))
        pe = _pe_metadata(executable)
        self.assertEqual((pe["machine"], pe["magic"], pe["subsystem"]), (0x8664, 0x20B, 2))
        # A checksum is required for drivers and some system DLLs, not an
        # ordinary GUI EXE. If the linker emits one, it must still be valid.
        if pe["header_checksum"]:
            self.assertEqual(pe["header_checksum"], pe["computed_checksum"])


def load_tests(loader, _tests, _pattern):
    """Keep artifact gates opt-in; explicitly selected gates fail closed."""
    suite = unittest.TestSuite()
    suite.addTests(loader.loadTestsFromTestCase(DesktopWindowsSourceContractTests))
    suite.addTests(loader.loadTestsFromTestCase(DesktopProcessorParityTests))
    return suite


if __name__ == "__main__":
    unittest.main()
