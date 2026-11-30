"""Publish only a manifest-bound candidate using private connection settings."""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deploy.verify_release_candidate import load_manifest, validate_metadata, validate_source


def load_connection(path: Path) -> dict[str, str]:
    bootstrap = json.loads(path.read_text())
    config = bootstrap.get("candidate_deploy")
    if config is None:
        # Parse only literal assignments; never execute the legacy wrapper.
        wrapper = Path(str(bootstrap.get("update_script_path", ""))).expanduser()
        if not wrapper.is_absolute():
            wrapper = Path(str(bootstrap.get("workspace_root", ROOT))) / wrapper
        mapped = {"TARGET": "target", "SSH_KEY": "ssh_key", "REMOTE_DIR": "remote_dir", "SERVICE_NAME": "service_name"}
        config = {}
        for line in wrapper.read_text().splitlines():
            key, sep, value = line.partition("=")
            if not sep or key not in mapped:
                continue
            if "$" in value or "`" in value:
                raise ValueError("旧连接配置包含动态表达式，请改为 candidate_deploy 显式字段。")
            tokens = shlex.split(value, comments=True)
            if len(tokens) != 1 or mapped[key] in config:
                raise ValueError("旧连接配置不是唯一的字面值。")
            config[mapped[key]] = tokens[0]
    if not isinstance(config, dict):
        raise ValueError("candidate_deploy 必须为对象。")
    result = {key: str(config.get(key) or "") for key in ("target", "ssh_key", "remote_dir", "service_name")}
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*@[A-Za-z0-9][A-Za-z0-9.-]*", result["target"]):
        raise ValueError("服务器连接目标格式无效。")
    if result["remote_dir"] != "/opt/local-tools-portal" or result["service_name"] != "local-tools-portal":
        raise ValueError("发布入口仅支持正式工具站的受控目录和服务。")
    key = Path(result["ssh_key"]).expanduser()
    if not key.is_absolute() or not key.is_file():
        raise ValueError("服务器私钥路径不可用。")
    result["ssh_key"] = str(key)
    return result


def inspect_candidate(candidate: Path) -> tuple[dict, object, object]:
    evidence = candidate / "evidence"
    validation = validate_source(candidate / "source", evidence / "source-manifest.jsonl")
    binding = validate_metadata(evidence / "metadata.json", manifest_name="source-manifest.jsonl", validation=validation)
    base = load_manifest(evidence / "base-source-manifest.jsonl")
    metadata = json.loads((evidence / "metadata.json").read_text())
    summary = {"base_release_id": binding.base_release_id,
               "source_manifest_sha256": validation.manifest_digest_sha256,
               "source_file_count": len(validation.entries),
               "delta_from_base": metadata["delta_from_base"]}
    return summary, binding, base


def remote_baseline_code(config: dict[str, str], binding, base) -> str:
    verifier = (ROOT / "deploy/verify_release_candidate.py").read_text()
    # In-memory verifier and manifest: dry-run creates no remote files.
    return f'''import hashlib,json,stat,subprocess,sys,types
from pathlib import Path
module=types.ModuleType("portal_candidate_verifier")
sys.modules[module.__name__]=module
exec({verifier!r},module.__dict__)
app=Path({config["remote_dir"]!r})
expected=Path({(config["remote_dir"] + ".releases/" + binding.base_release_id)!r})
before=app.resolve(strict=True)
if before != expected: raise RuntimeError("线上 current 已变化，请重新建立候选基线。")
entries={json.dumps([dataclasses.asdict(entry) for entry in base.entries])}
files=module._scan_source_tree(before,allow_active_base_transients=True)
if set(files) != {{entry["path"] for entry in entries}}: raise RuntimeError("线上源码清单已变化。")
for entry in entries:
    path=before/entry["path"]
    info=files[entry["path"]]
    if stat.S_IMODE(info.st_mode)!=entry["mode"] or info.st_size!=entry["size"] or module._sha256_file(path)!=entry["sha256"]:
        raise RuntimeError("线上源码哈希或权限已变化。")
if app.resolve(strict=True)!=before: raise RuntimeError("核查期间发生了版本切换。")
if subprocess.run(["systemctl","is-active","--quiet",{config["service_name"]!r}]).returncode: raise RuntimeError("线上服务不是 active。")
print(json.dumps({{"baseline_verified":True,"release_id":before.name,"file_count":len(entries)}}))
'''


def verify_remote_baseline(config, binding, base) -> dict:
    command = ["ssh", "-i", config["ssh_key"], "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "ConnectTimeout=15", config["target"], config["remote_dir"] + "/.venv/bin/python -B -"]
    completed = subprocess.run(command, input=remote_baseline_code(config, binding, base), text=True,
                               capture_output=True, timeout=180, check=False)
    if completed.returncode:
        raise RuntimeError("线上只读基线核查失败；停止发布。" + completed.stderr[-500:])
    return json.loads(completed.stdout)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bootstrap", type=Path, default=ROOT / ".runtime/agent_bootstrap.json")
    parser.add_argument("--candidate-root", type=Path)
    parser.add_argument("--dry-run", action="store_true", help="校验候选及线上基线，不上传或重启。")
    parser.add_argument("--status", metavar="RELEASE_ID", help="重连已有发布任务，只读取状态。")
    parser.add_argument("--release-id", help="指定新的发布编号，便于断线后查询。")
    args = parser.parse_args(argv)
    if args.status:
        if args.candidate_root or args.dry_run or args.release_id:
            parser.error("--status 不能与新发布参数一起使用。")
    elif not args.candidate_root:
        parser.error("必须用 --candidate-root 指定已完成验证的独立候选；不会发布当前工作树。")
    for value in (args.status, args.release_id):
        if value and (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value) or value in {".", ".."}):
            parser.error("发布编号格式无效。")
    config = load_connection(args.bootstrap.expanduser().resolve())
    environment = {key: os.environ[key] for key in ("HOME", "PATH", "LANG", "LC_ALL", "TMPDIR") if key in os.environ}
    environment.update({"PORTAL_SSH_KEY": config["ssh_key"], "SERVICE_NAME": config["service_name"],
                        "PORTAL_CANDIDATE_PYTHON": sys.executable, "PYTHONDONTWRITEBYTECODE": "1"})
    command = ["bash", str(ROOT / "deploy/push_candidate_release.sh")]
    if args.status:
        command += ["--status", args.status, config["target"], config["remote_dir"]]
    else:
        candidate = args.candidate_root.expanduser().absolute()
        summary, binding, base = inspect_candidate(candidate)
        summary["online"] = verify_remote_baseline(config, binding, base)
        summary["target"] = {"host": config["target"].split("@", 1)[1], "directory": config["remote_dir"]}
        summary["dry_run"] = args.dry_run
        print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
        if args.dry_run:
            return 0
        if args.release_id:
            environment["PORTAL_CANDIDATE_RELEASE_ID"] = args.release_id
        command += [str(candidate), config["target"], config["remote_dir"]]
    return subprocess.run(command, env=environment, check=False).returncode


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
