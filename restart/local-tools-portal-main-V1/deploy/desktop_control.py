#!/usr/bin/env python3
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any


ROOT_DIR = Path(__file__).resolve().parents[1]
RUNTIME_DIR = ROOT_DIR / ".runtime"
LOCAL_CONTROL_SCRIPT = ROOT_DIR / "管理内网工具站.sh"
CHANGELOG_PATH = ROOT_DIR / "CHANGELOG.md"
LOCAL_URL = "http://127.0.0.1:8765"
GITHUB_PROXY_CANDIDATES = [
    "socks5h://127.0.0.1:10808",
    "socks5h://127.0.0.1:33210",
    "socks5h://127.0.0.1:33211",
    "socks5h://127.0.0.1:33212",
]

CORE_COMPILE_TARGETS = [
    "app.py",
    "processors",
    "script_catalog.py",
    "script_adapters.py",
    "script_runner.py",
    "packaging_approval_store.py",
    "portal_settings.py",
    "department_catalog.py",
    "portal_tools/dingtalk/notifier.py",
]

SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9_]{20,}"),
    re.compile(r"access_token=[A-Za-z0-9_-]{20,}", re.IGNORECASE),
    re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC |DSA )?PRIVATE KEY-----"),
]


class DesktopControlError(RuntimeError):
    pass


def _print_header(title: str) -> None:
    print(f"\n== {title} ==")


def _python_bin() -> str:
    candidates = [
        ROOT_DIR / ".venv" / "bin" / "python",
        Path("/opt/anaconda3/bin/python3"),
        Path(sys.executable),
    ]
    for candidate in candidates:
        if candidate.exists() and os.access(candidate, os.X_OK):
            return str(candidate)
    return "python3"


def _run(
    args: list[str],
    *,
    check: bool = True,
    timeout: int | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    display = " ".join(shlex.quote(part) for part in args)
    print(f"$ {display}")
    completed = subprocess.run(
        args,
        cwd=ROOT_DIR,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
        check=False,
    )
    if completed.stdout:
        print(completed.stdout.rstrip())
    if check and completed.returncode != 0:
        raise DesktopControlError(f"命令失败：{display}")
    return completed


def _run_quiet(args: list[str], *, timeout: int | None = None) -> str:
    completed = subprocess.run(
        args,
        cwd=ROOT_DIR,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        return ""
    return completed.stdout


def _local_proxy_is_open(proxy_url: str) -> bool:
    match = re.match(r"^[a-z0-9+.-]+://([^:/]+):(\d+)$", proxy_url, flags=re.I)
    if not match:
        return False
    host, port_text = match.groups()
    try:
        with socket.create_connection((host, int(port_text)), timeout=0.5):
            return True
    except OSError:
        return False


def _github_proxy_url() -> str | None:
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
        value = os.environ.get(name)
        if value:
            return value
    for candidate in GITHUB_PROXY_CANDIDATES:
        if _local_proxy_is_open(candidate):
            return candidate
    return None


def _git_network_args(*args: str) -> list[str]:
    proxy_url = _github_proxy_url()
    if proxy_url:
        return ["git", "-c", f"http.proxy={proxy_url}", *args]
    return ["git", *args]


def _load_start_env() -> dict[str, str]:
    env = os.environ.copy()
    env_path = RUNTIME_DIR / "start_local.env"
    if not env_path.exists():
        return env

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        name, raw_value = line.split("=", 1)
        name = name.strip()
        if not name:
            continue
        try:
            parsed = shlex.split(raw_value, posix=True)
            value = parsed[0] if parsed else ""
        except ValueError:
            value = raw_value.strip().strip("'\"")
        env.setdefault(name, value)
    return env


def _compile_project() -> None:
    _print_header("Python 语法检查")
    python_bin = _python_bin()
    targets = [str(ROOT_DIR / target) for target in CORE_COMPILE_TARGETS if (ROOT_DIR / target).exists()]
    _run([python_bin, "-m", "compileall", "-q", *targets], timeout=180)


def _ensure_no_secret_like_diff() -> None:
    diff = _run_quiet(["git", "diff", "--no-ext-diff", "--", ".", ":(exclude)CHANGELOG.md"], timeout=60)
    staged = _run_quiet(["git", "diff", "--cached", "--no-ext-diff", "--", ".", ":(exclude)CHANGELOG.md"], timeout=60)
    combined = "\n".join([diff, staged])
    for pattern in SECRET_PATTERNS:
        if pattern.search(combined):
            raise DesktopControlError("检测到疑似密钥/Token，已停止提交。请先检查 git diff。")


def _git_status_porcelain() -> str:
    return _run_quiet(["git", "status", "--porcelain", "--untracked-files=normal"], timeout=30)


def _change_input() -> dict[str, str]:
    stat = _run_quiet(["git", "diff", "--stat", "--", ".", ":(exclude)CHANGELOG.md"], timeout=60)
    names = _run_quiet(["git", "diff", "--name-status", "--", ".", ":(exclude)CHANGELOG.md"], timeout=60)
    untracked = _run_quiet(["git", "ls-files", "--others", "--exclude-standard"], timeout=30)
    diff = _run_quiet(
        ["git", "diff", "--no-ext-diff", "--unified=30", "--", ".", ":(exclude)CHANGELOG.md"],
        timeout=60,
    )
    diff_sample = diff[:18000]
    return {
        "stat": stat.strip(),
        "names": names.strip(),
        "untracked": untracked.strip(),
        "diff_sample": diff_sample.strip(),
    }


def _fallback_release_notes(change: dict[str, str]) -> dict[str, Any]:
    names_blob = "\n".join([change.get("names", ""), change.get("untracked", "")]).lower()
    if "packaging_approval" in names_blob or "packaging-ai" in names_blob:
        title = "完善包装设计稿确认流程"
        bullets = [
            "完善包装设计稿确认相关页面、审核和数据处理逻辑。",
            "同步更新前端交互样式与后端处理细节。",
        ]
    elif "desktop_control" in names_blob or "applescript" in names_blob:
        title = "新增桌面三按钮控制工具"
        bullets = [
            "新增桌面入口，可分别启动本地服务、更新线上和提交 GitHub。",
            "提交 GitHub 前自动生成版本记录，并保留无 AI 时的本地摘要兜底。",
        ]
    else:
        title = "更新工具站功能"
        bullets = ["根据当前本地变更更新工具站功能、页面和脚本。"]

    changed_files = []
    for line in "\n".join([change.get("names", ""), change.get("untracked", "")]).splitlines():
        line = line.strip()
        if not line:
            continue
        changed_files.append(line.split()[-1])
    if changed_files:
        preview = "、".join(changed_files[:6])
        bullets.append(f"涉及文件：{preview}" + (" 等。" if len(changed_files) > 6 else "。"))

    return {
        "title": title,
        "bullets": bullets,
        "commit_message": title,
        "source": "fallback",
    }


def _parse_json_object(text: str) -> dict[str, Any] | None:
    match = re.search(r"\{.*\}", text, flags=re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    return data


def _ai_release_notes(change: dict[str, str]) -> dict[str, Any]:
    env = _load_start_env()
    api_key = env.get("OPENAI_API_KEY") or env.get("PORTAL_OPENAI_API_KEY")
    base_url = env.get("OPENAI_BASE_URL") or env.get("PORTAL_OPENAI_BASE_URL")
    model = env.get("OPENAI_MODEL") or env.get("PORTAL_OPENAI_MODEL") or "gpt-4.1-mini"
    if not api_key:
        return _fallback_release_notes(change)

    try:
        from openai import OpenAI
    except Exception:
        return _fallback_release_notes(change)

    prompt = textwrap.dedent(
        f"""
        你要根据 git 变更为“阿拉秀智能工作台”生成版本信息。
        请只输出 JSON，不要 Markdown，不要解释。
        JSON 字段：
        - title: 12-28 个中文字符，概括本次版本。
        - bullets: 2-5 条中文要点，每条不超过 42 个中文字符，面向业务使用者。
        - commit_message: 一行 Git commit message，中文，最多 50 个字符。

        git diff --stat:
        {change.get("stat") or "无"}

        git name-status:
        {change.get("names") or "无"}

        untracked files:
        {change.get("untracked") or "无"}

        diff sample:
        {change.get("diff_sample") or "无"}
        """
    ).strip()

    try:
        client = OpenAI(api_key=api_key, base_url=base_url or None, timeout=30)
        response = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": "你是严谨的中文软件发布记录助手，只输出有效 JSON。"},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
        )
        content = response.choices[0].message.content or ""
        data = _parse_json_object(content)
        if not data:
            return _fallback_release_notes(change)
        title = str(data.get("title") or "").strip()[:80]
        raw_bullets = data.get("bullets") or []
        bullets = [str(item).strip() for item in raw_bullets if str(item).strip()]
        commit_message = str(data.get("commit_message") or title).strip()[:80]
        if not title or not bullets:
            return _fallback_release_notes(change)
        return {
            "title": title,
            "bullets": bullets[:5],
            "commit_message": commit_message or title,
            "source": "ai",
        }
    except Exception:
        return _fallback_release_notes(change)


def _change_id(change: dict[str, str]) -> str:
    payload = "\n".join([change.get("stat", ""), change.get("names", ""), change.get("untracked", ""), change.get("diff_sample", "")])
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


def _upsert_changelog(change_id: str, notes: dict[str, Any]) -> None:
    timestamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    source_label = "AI 自动生成" if notes.get("source") == "ai" else "本地规则生成"
    bullets = "\n".join(f"- {item}" for item in notes["bullets"])
    block = textwrap.dedent(
        f"""
        <!-- portal-version:{change_id} -->
        ## {timestamp} · {notes["title"]}

        来源：{source_label}

        {bullets}
        """
    ).strip() + "\n\n"

    if CHANGELOG_PATH.exists():
        content = CHANGELOG_PATH.read_text(encoding="utf-8")
    else:
        content = "# 更新记录\n\n本文件由桌面发布工具在提交 GitHub 前自动追加，用于记录本地版本更新。\n\n"

    marker = f"<!-- portal-version:{change_id} -->"
    if marker in content:
        pattern = re.compile(rf"{re.escape(marker)}\n.*?(?=\n<!-- portal-version:|\Z)", flags=re.S)
        content = pattern.sub(block.rstrip(), content).rstrip() + "\n\n"
    else:
        content = content.rstrip() + "\n\n" + block
    CHANGELOG_PATH.write_text(content, encoding="utf-8")


def start_local() -> int:
    _print_header("启动本地服务")
    _run([str(LOCAL_CONTROL_SCRIPT), "start"], timeout=240)
    _run(["curl", "-fsS", "--max-time", "8", f"{LOCAL_URL}/health"], timeout=15)
    subprocess.run(["open", LOCAL_URL], check=False)
    print(f"\n本地服务已启动：{LOCAL_URL}")
    return 0


def deploy_online() -> int:
    _compile_project()
    _print_header("更新本地内容到线上")
    python_bin = _python_bin()
    _run([python_bin, "deploy/update_from_runtime.py", "--dry-run"], timeout=60)
    _run([python_bin, "deploy/update_from_runtime.py"], timeout=900)
    print("\n线上更新完成。")
    return 0


def publish_github() -> int:
    _print_header("提交最新版本到 GitHub")
    if not _git_status_porcelain().strip():
        print("当前没有可提交的本地变更。")
        return 0

    _ensure_no_secret_like_diff()
    _compile_project()
    change = _change_input()
    notes = _ai_release_notes(change)
    change_id = _change_id(change)
    _upsert_changelog(change_id, notes)

    _print_header("版本信息")
    print(f"标题：{notes['title']}")
    print("要点：")
    for item in notes["bullets"]:
        print(f"- {item}")

    _print_header("Git 提交")
    _run(["git", "add", "-A", "--", "."], timeout=120)
    if not _run_quiet(["git", "diff", "--cached", "--name-only"], timeout=30).strip():
        print("生成版本信息后仍没有可提交内容。")
        return 0

    commit_message = str(notes.get("commit_message") or notes["title"]).strip()
    _run(["git", "commit", "-m", commit_message], timeout=180)
    _run(_git_network_args("push", "origin", "HEAD:main"), timeout=300)
    print("\n已提交并推送到 GitHub。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="阿拉秀智能工作台桌面三按钮控制器。")
    parser.add_argument("action", choices=["start-local", "deploy-online", "publish-github"])
    args = parser.parse_args()

    try:
        if args.action == "start-local":
            return start_local()
        if args.action == "deploy-online":
            return deploy_online()
        if args.action == "publish-github":
            return publish_github()
    except subprocess.TimeoutExpired as exc:
        print(f"\n操作超时：{' '.join(exc.cmd) if isinstance(exc.cmd, list) else exc.cmd}", file=sys.stderr)
        return 124
    except DesktopControlError as exc:
        print(f"\n{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已取消。", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
