from __future__ import annotations

import io
import json
import os
import site
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import traceback
import types
from contextlib import contextmanager
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

from script_manifest import ApprovedScriptBundle, load_approved_script_bundle


INTERNAL_PREFIX = ".internal/"
SCRIPT_ROOT = Path(__file__).resolve().parent / "tool_library" / "scripts"


class FakeTk:
    def __getattr__(self, _name: str):
        return self._noop

    def _noop(self, *_args, **_kwargs):
        return None

    def withdraw(self) -> None:
        return None

    def update(self) -> None:
        return None

    def update_idletasks(self) -> None:
        return None

    def destroy(self) -> None:
        return None

    def attributes(self, *_args, **_kwargs) -> None:
        return None

    def title(self, *_args, **_kwargs) -> None:
        return None

    def geometry(self, *_args, **_kwargs) -> None:
        return None

    def minsize(self, *_args, **_kwargs) -> None:
        return None

    def columnconfigure(self, *_args, **_kwargs) -> None:
        return None

    def rowconfigure(self, *_args, **_kwargs) -> None:
        return None

    def after(self, *_args, **_kwargs) -> None:
        return None

    def mainloop(self) -> None:
        return None


def snapshot_files(root: Path) -> dict[str, tuple[int, int]]:
    snapshot: dict[str, tuple[int, int]] = {}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel.startswith(INTERNAL_PREFIX):
            continue
        stat = path.stat()
        snapshot[rel] = (stat.st_mtime_ns, stat.st_size)
    return snapshot


def collect_changed_files(root: Path, before: dict[str, tuple[int, int]]) -> list[str]:
    changed: list[str] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel.startswith(INTERNAL_PREFIX):
            continue
        stat = path.stat()
        fingerprint = (stat.st_mtime_ns, stat.st_size)
        if rel not in before or before[rel] != fingerprint:
            changed.append(rel)
    changed.sort()
    return changed


def resolve_value(item: Any) -> Any:
    if isinstance(item, list):
        return [resolve_value(value) for value in item]
    if not isinstance(item, dict):
        return item

    value_type = item.get("type", "literal")
    value = item.get("value")
    if value_type == "path_str":
        return str(value)
    if value_type == "path_obj":
        return Path(str(value))
    if value_type == "text_list":
        if isinstance(value, list):
            return [str(entry) for entry in value if str(entry).strip()]
        text = str(value or "")
        parts = [part.strip() for part in text.replace("，", ",").replace("\n", ",").split(",")]
        return [part for part in parts if part]
    return value


def install_dialog_patches(dialog_answers: dict[str, list[Any]], messages: list[dict[str, str]]) -> None:
    import tkinter
    from tkinter import filedialog, messagebox

    tkinter.Tk = FakeTk  # type: ignore[assignment]

    def pop_answer(name: str, default: Any) -> Any:
        queue = dialog_answers.setdefault(name, [])
        if queue:
            return queue.pop(0)
        return default

    filedialog.askopenfilename = lambda *args, **kwargs: pop_answer("askopenfilename", "")  # type: ignore[assignment]
    filedialog.askopenfilenames = lambda *args, **kwargs: tuple(pop_answer("askopenfilenames", []))  # type: ignore[assignment]
    filedialog.askdirectory = lambda *args, **kwargs: pop_answer("askdirectory", "")  # type: ignore[assignment]
    filedialog.asksaveasfilename = lambda *args, **kwargs: pop_answer("asksaveasfilename", "")  # type: ignore[assignment]

    def record(kind: str):
        def inner(title: str = "", message: str = "", *args, **kwargs):
            messages.append({"kind": kind, "title": str(title), "message": str(message)})
            return True

        return inner

    messagebox.showinfo = record("info")  # type: ignore[assignment]
    messagebox.showwarning = record("warning")  # type: ignore[assignment]
    messagebox.showerror = record("error")  # type: ignore[assignment]
    messagebox.askyesno = record("askyesno")  # type: ignore[assignment]
    messagebox.askokcancel = record("askokcancel")  # type: ignore[assignment]


def import_module_from_verified_source(script_path: Path, source: bytes):
    module_name = f"portal_runner_{script_path.stem}_{abs(hash(str(script_path)))}"
    module = types.ModuleType(module_name)
    module.__file__ = str(script_path)
    module.__package__ = ""
    sys.modules[module_name] = module
    code = compile(source, str(script_path), "exec", dont_inherit=True)
    exec(code, module.__dict__)
    return module


def run_callable(config: dict[str, Any], source: bytes) -> Any:
    script_path = Path(config["script_path"])
    module = import_module_from_verified_source(script_path, source)
    func = getattr(module, str(config["callable_name"]))
    args = [resolve_value(item) for item in config.get("args", [])]
    kwargs = {name: resolve_value(value) for name, value in config.get("kwargs", {}).items()}
    return func(*args, **kwargs)


def run_dialog_script(
    config: dict[str, Any],
    messages: list[dict[str, str]],
    source: bytes,
) -> Any:
    install_dialog_patches(dict(config.get("dialog_answers", {})), messages)
    script_path = Path(config["script_path"])
    original_argv = sys.argv[:]
    original_main = sys.modules.get("__main__")
    try:
        sys.argv = [str(script_path)]
        module = types.ModuleType("__main__")
        module.__file__ = str(script_path)
        module.__package__ = None
        module.__cached__ = None
        sys.modules["__main__"] = module
        code = compile(source, str(script_path), "exec", dont_inherit=True)
        exec(code, module.__dict__)
        return module.__dict__
    finally:
        if original_main is None:
            sys.modules.pop("__main__", None)
        else:
            sys.modules["__main__"] = original_main
        sys.argv = original_argv


_CHILD_BOOTSTRAP = """
import pathlib, sys
entry = pathlib.Path(sys.argv[1])
script_root = pathlib.Path(sys.argv[2])
sys.pycache_prefix = sys.argv[3]
sys.dont_write_bytecode = True
args = sys.argv[4:]
source = entry.read_bytes()
sys.path[:0] = [str(entry.parent), str(script_root)]
staged_names = set()
for staged_source in script_root.rglob('*'):
    if not staged_source.is_file() or staged_source.suffix.lower() not in {'.py', '.pyw'}:
        continue
    relative_parts = list(staged_source.relative_to(script_root).parts)
    if staged_source.stem == '__init__':
        relative_parts = relative_parts[:-1]
    else:
        relative_parts[-1] = staged_source.stem
    if relative_parts:
        for start in range(len(relative_parts)):
            for end in range(start + 1, len(relative_parts) + 1):
                staged_names.add('.'.join(relative_parts[start:end]))
for staged_name in staged_names:
    sys.modules.pop(staged_name, None)
sys.argv = [str(entry), *args]
main_module = sys.modules['__main__']
namespace = main_module.__dict__
namespace.update({
    '__name__': '__main__',
    '__file__': str(entry),
    '__package__': None,
    '__cached__': None,
})
exec(compile(source, str(entry), 'exec', dont_inherit=True), namespace)
""".strip()


def _verified_child_environment(pycache_root: Path) -> dict[str, str]:
    environment = dict(os.environ)
    environment.pop("PYTHONPATH", None)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONPYCACHEPREFIX"] = str(pycache_root)
    return environment


_BLOCKED_STAGE_SUFFIXES = frozenset(
    {"", ".py", ".pyw", ".pyc", ".pyo", ".so", ".dylib", ".dll", ".pyd", ".zip", ".egg", ".whl"}
)


def stage_approved_script_bundle(
    bundle: ApprovedScriptBundle,
    script_root: Path,
    execution_root: Path,
) -> tuple[Path, Path]:
    """Create a private source tree containing only reviewed Python bytes."""

    original_root = script_root.resolve()
    staged_project_root = execution_root / "project"
    staged_script_root = staged_project_root / original_root.parent.name / original_root.name
    staged_script_root.mkdir(parents=True, mode=0o700)

    for relative_path, source in bundle.sources.items():
        destination = staged_script_root.joinpath(*Path(relative_path).parts)
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination.write_bytes(source)
        destination.chmod(0o400)

    # Seal every package ancestor inside the reviewed staging tree. Without an
    # initializer, Python may merge the staged namespace with a later sys.path
    # entry (or reuse a poisoned parent in sys.modules) and import unreviewed
    # code. Existing reviewed __init__.py bytes always take precedence; only
    # absent namespace boundaries receive this constant, inert initializer.
    namespace_initializer = b"# generated verified namespace boundary\n"
    for relative_path in bundle.sources:
        relative_source = Path(relative_path)
        parent_parts = relative_source.parts[:-1]
        for depth in range(1, len(parent_parts) + 1):
            package_init = staged_script_root.joinpath(*parent_parts[:depth], "__init__.py")
            if package_init.exists():
                continue
            package_init.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            package_init.write_bytes(namespace_initializer)
            package_init.chmod(0o400)

    # Keep reviewed scripts' data-file semantics without copying any additional
    # executable Python/native/archive payload into the import tree.
    for original in original_root.rglob("*"):
        if original.is_symlink():
            raise PermissionError(f"拒绝暂存符号链接资源: {original.relative_to(original_root)}")
        if not original.is_file() or original.suffix.lower() in _BLOCKED_STAGE_SUFFIXES:
            continue
        relative_resource = original.relative_to(original_root)
        destination = staged_script_root / relative_resource
        if destination.exists():
            continue
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination.write_bytes(original.read_bytes())
        destination.chmod(0o400)

    # Remove directory write permission after the snapshot is complete so a
    # concurrent writer cannot replace a verified dependency before import.
    directories = [path for path in staged_project_root.rglob("*") if path.is_dir()]
    for directory in sorted(directories, key=lambda path: len(path.parts), reverse=True):
        directory.chmod(0o500)
    staged_project_root.chmod(0o500)

    staged_entry = staged_script_root.joinpath(*Path(bundle.relative_path).parts)
    return staged_entry, staged_script_root


def remove_execution_root(execution_root: Path) -> None:
    if not execution_root.exists():
        return
    for path in execution_root.rglob("*"):
        try:
            path.chmod(0o700 if path.is_dir() else 0o600)
        except OSError:
            pass
    try:
        execution_root.chmod(0o700)
    except OSError:
        pass
    shutil.rmtree(execution_root, ignore_errors=True)


def staged_import_names(staged_script_root: Path) -> set[str]:
    names: set[str] = set()
    for staged_source in staged_script_root.rglob("*"):
        if not staged_source.is_file() or staged_source.suffix.lower() not in {".py", ".pyw"}:
            continue
        relative_parts = list(staged_source.relative_to(staged_script_root).parts)
        if staged_source.stem == "__init__":
            relative_parts = relative_parts[:-1]
        else:
            relative_parts[-1] = staged_source.stem
        if relative_parts:
            # Both the script root and the entry's parent may be on sys.path.
            # Track every ancestor and suffix form so preloaded namespace
            # parents such as ``pkg`` / ``outer.inner`` cannot redirect a
            # reviewed child import to an external directory.
            for start in range(len(relative_parts)):
                for end in range(start + 1, len(relative_parts) + 1):
                    names.add(".".join(relative_parts[start:end]))
    return names


def run_cli_script(
    config: dict[str, Any],
    staged_script_root: Path,
    pycache_root: Path,
) -> subprocess.CompletedProcess[str]:
    script_path = Path(config["script_path"])
    cli_args = [str(arg) for arg in config.get("cli_args", [])]
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            _CHILD_BOOTSTRAP,
            str(script_path),
            str(staged_script_root),
            str(pycache_root),
            *cli_args,
        ],
        cwd=str(Path(config["cwd"])),
        env=_verified_child_environment(pycache_root),
        text=True,
        capture_output=True,
        input=str(config.get("stdin_text", "")),
        timeout=int(config.get("timeout_seconds", 300)),
        check=False,
    )


def run_raw_script(
    config: dict[str, Any],
    staged_script_root: Path,
    pycache_root: Path,
) -> subprocess.CompletedProcess[str]:
    script_path = Path(config["script_path"])
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            _CHILD_BOOTSTRAP,
            str(script_path),
            str(staged_script_root),
            str(pycache_root),
        ],
        cwd=str(Path(config["cwd"])),
        env=_verified_child_environment(pycache_root),
        text=True,
        capture_output=True,
        input=str(config.get("stdin_text", "")),
        timeout=int(config.get("timeout_seconds", 60)),
        check=False,
    )


@contextmanager
def verified_python_environment(
    script_path: Path,
    staged_script_root: Path,
    original_script_root: Path,
    pycache_root: Path,
):
    original_sys_path = sys.path[:]
    original_pycache_prefix = sys.pycache_prefix
    original_dont_write_bytecode = sys.dont_write_bytecode
    staged_names = staged_import_names(staged_script_root)
    saved_modules: dict[str, Any] = {}
    try:
        # Dependencies remain at their reviewed paths so __file__-relative data
        # files keep working. A fresh cache prefix makes adjacent __pycache__ and
        # legacy .pyc files unreachable during this execution.
        sys.pycache_prefix = str(pycache_root)
        sys.dont_write_bytecode = True
        project_root = original_script_root.resolve().parent.parent
        site_package_roots: set[Path] = set()
        for site_package_path in site.getsitepackages():
            try:
                site_package_roots.add(Path(site_package_path).resolve())
            except OSError:
                continue
        # A project-local interpreter also keeps its standard library below
        # project_root. Trust only its exact import entries, not the runtime
        # directory or arbitrary descendants (which may contain project code).
        stdlib_paths = {
            Path(sysconfig.get_path(name)).resolve()
            for name in ("stdlib", "platstdlib")
        }
        zip_name = f"python{sys.version_info.major}{sys.version_info.minor}.zip"
        stdlib_paths.update(
            (path.parent / zip_name).resolve() for path in tuple(stdlib_paths)
        )
        extension_path = sysconfig.get_config_var("DESTSHARED")
        if extension_path:
            stdlib_paths.add(Path(extension_path).resolve())
        safe_sys_path: list[str] = []
        for entry in original_sys_path:
            try:
                resolved_entry = Path(entry or Path.cwd()).resolve()
            except OSError:
                continue
            try:
                resolved_entry.relative_to(project_root)
                inside_project = True
            except ValueError:
                inside_project = False
            inside_site_packages = any(
                resolved_entry == root or resolved_entry.is_relative_to(root)
                for root in site_package_roots
            )
            if inside_project and not inside_site_packages and resolved_entry not in stdlib_paths:
                continue
            safe_sys_path.append(entry)
        sys.path[:] = [str(script_path.parent), str(staged_script_root), *safe_sys_path]
        for module_name, module in list(sys.modules.items()):
            should_remove = module_name in staged_names
            module_file = getattr(module, "__file__", None)
            if module_file:
                try:
                    Path(module_file).resolve().relative_to(original_script_root.resolve())
                    should_remove = True
                except (OSError, ValueError):
                    pass
            if should_remove:
                saved_modules[module_name] = module
                sys.modules.pop(module_name, None)
        yield
    finally:
        for module_name in staged_names:
            sys.modules.pop(module_name, None)
        for module_name, module in list(sys.modules.items()):
            module_file = getattr(module, "__file__", None)
            if not module_file:
                continue
            try:
                Path(module_file).resolve().relative_to(staged_script_root.resolve())
            except (OSError, ValueError):
                continue
            sys.modules.pop(module_name, None)
        sys.modules.update(saved_modules)
        sys.path[:] = original_sys_path
        sys.pycache_prefix = original_pycache_prefix
        sys.dont_write_bytecode = original_dont_write_bytecode


def main() -> int:
    if len(sys.argv) != 3:
        raise SystemExit("Usage: script_runner.py <config.json> <manifest.json>")

    config_path = Path(sys.argv[1]).resolve()
    manifest_path = Path(sys.argv[2]).resolve()
    config = json.loads(config_path.read_text(encoding="utf-8"))

    run_root = Path(config["run_root"]).resolve()
    script_path = Path(config["script_path"]).resolve()

    before = snapshot_files(run_root)
    messages: list[dict[str, str]] = []
    stdout_buffer = io.StringIO()
    stderr_buffer = io.StringIO()
    manifest: dict[str, Any] = {
        "ok": False,
        "stdout": "",
        "stderr": "",
        "messages": messages,
        "new_files": [],
        "exception": "",
    }
    execution_root: Path | None = None

    try:
        mode = str(config["mode"])
        bundle: ApprovedScriptBundle = load_approved_script_bundle(
            SCRIPT_ROOT,
            script_path,
            expected_mode=mode,
        )
        configured_cwd = Path(config.get("cwd") or script_path.parent).resolve()
        if configured_cwd != script_path.parent:
            raise PermissionError("拒绝使用脚本所在目录之外的工作目录")

        internal_root = run_root / INTERNAL_PREFIX.rstrip("/")
        internal_root.mkdir(parents=True, exist_ok=True)
        execution_root = Path(tempfile.mkdtemp(prefix="verified-python-", dir=internal_root))
        pycache_root = execution_root / "pycache"
        pycache_root.mkdir(mode=0o700)
        staged_script_path, staged_script_root = stage_approved_script_bundle(
            bundle,
            SCRIPT_ROOT,
            execution_root,
        )
        execution_config = dict(config)
        execution_config["script_path"] = str(staged_script_path)

        with verified_python_environment(
            staged_script_path,
            staged_script_root,
            SCRIPT_ROOT,
            pycache_root,
        ):
            with redirect_stdout(stdout_buffer), redirect_stderr(stderr_buffer):
                if mode == "dialog_auto":
                    run_dialog_script(
                        execution_config,
                        messages,
                        bundle.sources[bundle.relative_path],
                    )
                elif mode == "callable":
                    result = run_callable(
                        execution_config,
                        bundle.sources[bundle.relative_path],
                    )
                    if result is not None:
                        print(result)
                elif mode == "cli":
                    completed = run_cli_script(
                        execution_config,
                        staged_script_root,
                        pycache_root,
                    )
                    stdout_buffer.write(completed.stdout)
                    stderr_buffer.write(completed.stderr)
                    if completed.returncode != 0:
                        raise RuntimeError(f"脚本退出码不为 0: {completed.returncode}")
                elif mode == "raw_host":
                    completed = run_raw_script(
                        execution_config,
                        staged_script_root,
                        pycache_root,
                    )
                    stdout_buffer.write(completed.stdout)
                    stderr_buffer.write(completed.stderr)
                    if completed.returncode != 0:
                        raise RuntimeError(f"脚本退出码不为 0: {completed.returncode}")
                else:
                    raise RuntimeError(f"未知执行模式: {mode}")

        manifest["ok"] = True
    except Exception as exc:
        manifest["exception"] = f"{exc}\n\n{traceback.format_exc()}"
    finally:
        if execution_root is not None:
            remove_execution_root(execution_root)
        manifest["stdout"] = stdout_buffer.getvalue()
        manifest["stderr"] = stderr_buffer.getvalue()
        manifest["new_files"] = collect_changed_files(run_root, before)
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    return 0 if manifest["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
