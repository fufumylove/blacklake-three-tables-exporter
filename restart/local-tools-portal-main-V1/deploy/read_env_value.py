#!/usr/bin/env python3
from __future__ import annotations

import argparse
import re
import shlex
from pathlib import Path


KEY_PATTERN = re.compile(r"^[A-Z_][A-Z0-9_]*$")


def read_env_value(path: Path, key: str) -> str:
    if not KEY_PATTERN.fullmatch(key):
        raise ValueError("环境变量名不合法")
    if not path.is_file():
        return ""

    result = ""
    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        name, raw_value = line.split("=", 1)
        if name.strip() != key:
            continue
        try:
            parts = shlex.split(raw_value, comments=True, posix=True)
        except ValueError as exc:
            raise ValueError(f"无法解析 {path.name}:{line_number} 中的 {key}") from exc
        if len(parts) > 1:
            raise ValueError(f"{path.name}:{line_number} 中的 {key} 必须是单个值")
        result = parts[0] if parts else ""
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="安全读取服务环境文件中的单个白名单值。")
    parser.add_argument("path", type=Path)
    parser.add_argument("key")
    args = parser.parse_args()
    print(read_env_value(args.path, args.key))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
