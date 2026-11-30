"""Build four self-contained x86 EXEs on macOS, without a Windows host.

Only the explicit processor, templates, desktop sources and verified third-party
runtime are included. The portal application and .runtime business data are not.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import zipfile

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
WORK = REPO / '.runtime/windows-mark-build'
MAPPING = {
    'kmart.xlsx': 'KMART模板.xlsx', 'target.xlsx': 'TARGET模板.xlsx',
    'au.xlsx': 'AU唛头范本.xlsx', 'nz.xlsx': 'NZ唛头范本.xlsx',
    'christmas_au.xlsx': '圣诞AU唛头范本.xlsx', 'christmas_nz.xlsx': '圣诞NZ唛头范本.xlsx',
    'christmas_target.xlsx': '圣诞Target唛头范本.xlsx', 'markings.xlsx': '圣诞唛头红色行对照.xlsx',
    'home_au.xlsx': '圣诞唛头AU范本.xlsx', 'home_nz.xlsx': '圣诞唛头NZ范本.xlsx', 'home_tg.xlsx': '圣诞唛头TG范本.xlsx',
}
MODES = {
    'standard': ('唛头生成', ('kmart.xlsx', 'target.xlsx'), '#216e66'),
    'cambodia': ('柬埔寨唛头生成', ('au.xlsx', 'nz.xlsx'), '#3868a1'),
    'christmas': ('柬埔寨圣诞唛头生成', ('christmas_au.xlsx', 'christmas_nz.xlsx', 'christmas_target.xlsx', 'markings.xlsx'), '#b04b4b'),
    'home040': ('040部门圣诞唛头', ('home_au.xlsx', 'home_nz.xlsx', 'home_tg.xlsx'), '#80589b'),
}


class Python34(ast.NodeTransformer):
    """Mechanical syntax lowering; no business rules are rewritten."""
    def visit_ImportFrom(self, node):
        if node.module in ('__future__', 'typing'):
            return None
        if node.module in ('pathlib', 'openpyxl', 'openpyxl.cell.cell'):
            node.module = 'legacy_compat'
        return node

    def visit_FunctionDef(self, node):
        if node.name == 'writable_cell':
            return ast.ImportFrom(module='legacy_compat', names=[ast.alias(name='writable_cell')], level=0)
        node.returns = None
        return self.generic_visit(node)

    def visit_arg(self, node):
        node.annotation = None
        return node

    def visit_AnnAssign(self, node):
        if node.value is None:
            return None
        return ast.Assign(targets=[node.target], value=self.visit(node.value))

    def visit_List(self, node):
        node = self.generic_visit(node)
        if not any(isinstance(x, ast.Starred) for x in node.elts):
            return node
        result = ast.List(elts=[], ctx=ast.Load())
        for item in node.elts:
            term = ast.Call(func=ast.Name(id='list', ctx=ast.Load()), args=[item.value], keywords=[]) if isinstance(item, ast.Starred) else ast.List(elts=[item], ctx=ast.Load())
            result = ast.BinOp(left=result, op=ast.Add(), right=term)
        return result

    def visit_JoinedStr(self, node):
        pattern, args = '', []
        for item in node.values:
            if isinstance(item, ast.Constant):
                pattern += str(item.value).replace('{', '{{').replace('}', '}}')
            else:
                placeholder = str(len(args))
                if item.conversion != -1:
                    placeholder += '!' + chr(item.conversion)
                if item.format_spec:
                    assert all(isinstance(x, ast.Constant) for x in item.format_spec.values)
                    placeholder += ':' + ''.join(x.value for x in item.format_spec.values)
                pattern += '{' + placeholder + '}'
                args.append(self.visit(item.value))
        return ast.Call(func=ast.Attribute(value=ast.Constant(value=pattern), attr='format', ctx=ast.Load()), args=args, keywords=[])


def lower_engine():
    source = REPO / 'processors/mark_tools.py'
    tree = Python34().visit(ast.parse(source.read_text()))
    code = '# -*- coding: utf-8 -*-\n' + ast.unparse(ast.fix_missing_locations(tree)) + '\n'
    ast.parse(code, feature_version=(3, 4))
    return code


def prepare_common():
    common = WORK / 'common'
    if common.exists():
        shutil.rmtree(common)
    common.mkdir(exist_ok=True)
    runtime = WORK / 'python344'
    expected = 'e96268f7042d2a3d14f7e23b2535738b'
    assert hashlib.md5((WORK / 'downloads/python-3.4.4.msi').read_bytes()).hexdigest() == expected
    xls_wheel = WORK / 'downloads/xlrd-1.2.0-py2.py3-none-any.whl'
    assert hashlib.sha256(xls_wheel.read_bytes()).hexdigest() == 'e551fb498759fa3a5384a94ccd4c3c02eb7c00ea424426e212ac0c57be9dfbde'
    with zipfile.ZipFile(xls_wheel) as archive:
        for name in archive.namelist():
            if name.startswith('xlrd/') and not name.endswith('/'):
                assert (WORK / 'legacy_site' / name).read_bytes() == archive.read(name)
    for name in ('python.exe', 'pythonw.exe', 'python34.dll', 'msvcr100.dll', 'LICENSE.txt'):
        shutil.copyfile(runtime / name, common / name)
    shutil.copyfile(runtime / 'Win/System/msvcp100.dll', common / 'msvcp100.dll')
    ignored = shutil.ignore_patterns('test', 'tests', 'idlelib', 'ensurepip', 'turtledemo', '__pycache__', '*.pyc', '*.pyo', '*.exe')
    shutil.copytree(runtime/'Lib',common/'Lib',ignore=ignored)
    (common/'DLLs').mkdir()
    for name in ('_bz2.pyd','_ctypes.pyd','_decimal.pyd','_elementtree.pyd','_hashlib.pyd','_lzma.pyd','_tkinter.pyd','pyexpat.pyd','unicodedata.pyd','tcl86t.dll','tk86t.dll'):
        shutil.copyfile(runtime/'DLLs'/name,common/'DLLs'/name)
    for name in ('tcl8','tcl8.6','tk8.6'):
        shutil.copytree(runtime/'tcl'/name,common/'tcl'/name,ignore=ignored)
    shutil.copytree(WORK / 'legacy_site', common / 'Lib/site-packages', dirs_exist_ok=True, ignore=ignored)
    for name in ('worker.py', 'desktop_ui.py', 'legacy_compat.py', 'xls_reader.py'):
        code = (HERE / name).read_text()
        ast.parse(code, feature_version=(3, 4))
        (common / name).write_text(code)
    (common / 'mark_engine.py').write_text(lower_engine())
    shutil.copyfile(HERE / 'THIRD_PARTY_LICENSES.txt', common / 'THIRD_PARTY_LICENSES.txt')
    return common


def icon(path, color):
    from PIL import Image, ImageDraw
    picture = Image.new('RGBA', (256, 256))
    draw = ImageDraw.Draw(picture)
    draw.rounded_rectangle((8, 8, 248, 248), radius=44, fill=color)
    draw.polygon([(53, 80), (128, 45), (203, 80), (128, 115)], fill='#ffffff')
    draw.polygon([(53, 93), (121, 125), (121, 210), (53, 172)], fill='#e1edeb')
    draw.polygon([(135, 125), (203, 93), (203, 172), (135, 210)], fill='#bedad6')
    picture.save(path, sizes=[(16,16), (32,32), (48,48)], bitmap_format='bmp')


def build(output, prepare_only=False):
    sys.path.insert(0, str(WORK / 'builddeps'))
    import pefile
    common = prepare_common()
    if prepare_only:
        return
    output.mkdir(parents=True, exist_ok=True)
    zig = WORK / 'zig/ziglang/zig'
    manifest = {'target': 'x86, Windows XP SP3 / XP x64 SP2 or later', 'windows_runtime_tested': False,
                'input_formats': ['xls', 'xlsx', 'xlsm', 'xltx', 'xltm'], 'output_format': 'xlsx', 'xls_reader': 'xlrd 1.2.0',
                'processor_sha256': hashlib.sha256((REPO / 'processors/mark_tools.py').read_bytes()).hexdigest(),
                'engine_sha256': hashlib.sha256((common / 'mark_engine.py').read_bytes()).hexdigest(), 'files': [], 'templates': {}}
    for mode, (title, names, color) in MODES.items():
        build_dir = WORK / mode
        stage = build_dir / 'stage'
        if stage.exists():
            shutil.rmtree(stage)
        shutil.copytree(common, stage, dirs_exist_ok=True)
        (stage / 'templates').mkdir(exist_ok=True)
        for name in names:
            source = REPO / 'tool_library/data/mark_tools' / MAPPING[name]
            shutil.copyfile(source, stage / 'templates' / name)
            manifest['templates'][MAPPING[name]] = hashlib.sha256(source.read_bytes()).hexdigest()
        icon(stage / 'app.ico', color)
        payload = build_dir / 'payload.cab'
        if payload.exists():
            payload.unlink()
        files = sorted(str(p.relative_to(stage)) for p in stage.rglob('*') if p.is_file())
        subprocess.run(['gcab', '-cz', str(payload), *files], cwd=stage, check=True)
        rc = build_dir / 'app.rc'
        rc.write_text('101 RCDATA "{}"\n1 ICON "{}"\n'.format(payload.as_posix(), (stage/'app.ico').as_posix()))
        res = build_dir / 'app.res'
        resource_compiler = shutil.which('llvm-rc') or '/opt/homebrew/opt/llvm@20/bin/llvm-rc'
        subprocess.run([resource_compiler, '/c65001', '/fo', res.name, rc.name], cwd=build_dir, check=True)
        target = output / (title + '.exe')
        subprocess.run([str(zig), 'cc', '-target', 'x86-windows-gnu', '-Os', '-s', '-nostdlib', '-fno-builtin', '-fno-stack-protector',
                        '-isystem', str(zig.parent/'lib/libc/include/any-windows-any'),
                        '-Wl,--entry,WinMainCRTStartup', '-Wl,--subsystem,windows', '-DTOOL_MODE=L"{}"'.format(mode),
                        '-DTOOL_TITLE=L"{}"'.format(title), str(HERE/'launcher.c'), str(res),
                        '-lkernel32', '-luser32', '-lsetupapi', '-o', str(target)], check=True)
        executable = pefile.PE(str(target))
        executable.OPTIONAL_HEADER.MajorOperatingSystemVersion = 5
        executable.OPTIONAL_HEADER.MinorOperatingSystemVersion = 1
        executable.OPTIONAL_HEADER.MajorSubsystemVersion = 5
        executable.OPTIONAL_HEADER.MinorSubsystemVersion = 1
        executable.OPTIONAL_HEADER.CheckSum = executable.generate_checksum()
        executable.write(str(target))
        # Deliverables must remain visible when copied from the build folder.
        if hasattr(os, 'chflags'):
            os.chflags(str(target), target.stat().st_flags & ~stat.UF_HIDDEN)
        executable = pefile.PE(str(target))
        assert executable.FILE_HEADER.Machine == 0x14c
        assert executable.OPTIONAL_HEADER.Subsystem == 2
        assert executable.OPTIONAL_HEADER.AddressOfEntryPoint != 0
        imports = {entry.dll.decode(): [i.name.decode() for i in entry.imports] for entry in executable.DIRECTORY_ENTRY_IMPORT}
        assert {k.lower() for k in imports} <= {'kernel32.dll', 'user32.dll', 'setupapi.dll'}
        manifest['files'].append({'name': target.name, 'bytes': target.stat().st_size, 'sha256': hashlib.sha256(target.read_bytes()).hexdigest(), 'imports': imports})
        print('{}: {:.1f} MB'.format(target.name, target.stat().st_size / 1024**2), flush=True)
    (WORK/'build-manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=Path.home()/'Desktop/唛头工具Windows兼容版')
    parser.add_argument('--prepare-only', action='store_true')
    args = parser.parse_args()
    build(args.output, args.prepare_only)
