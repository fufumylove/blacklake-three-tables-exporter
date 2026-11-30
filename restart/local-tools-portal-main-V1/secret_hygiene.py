from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator, Sequence


REPOSITORY_ROOT = Path(__file__).resolve().parent
MAX_FILE_BYTES = 5 * 1024 * 1024

HIGH_CONFIDENCE_PATTERNS = {
    "private-key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "aws-access-key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "openai-key": re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b"),
    "github-token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    "slack-token": re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b"),
    "credential-url": re.compile(r"https?://[^\s/:@]+:[^\s/@]+@[^\s]+"),
}
HIGH_CONFIDENCE_BYTE_PATTERNS = {
    rule: re.compile(pattern.pattern.encode("ascii"))
    for rule, pattern in HIGH_CONFIDENCE_PATTERNS.items()
}
BINARY_SCAN_CHUNK_BYTES = 64 * 1024
BINARY_SCAN_OVERLAP_BYTES = 16 * 1024

_CREDENTIAL_TERM = (
    r"(?:password|passwd|passphrase|token|secret|api[_ -]?key|"
    r"密码|口令|令牌|密钥)"
)
_CHINESE_RELATION = r"(?:已\s*)?(?:统一为|改为|修改为|重置为|设置为|为|是)"
_CANDIDATE = r"[`\"']?([^\s,，;；。`\"']+)[`\"']?"
_STRUCTURED_KEY = (
    r"(?:[A-Za-z0-9_.-]*(?:password|passwd|passphrase|token|secret|api[_-]?key)"
    r"[A-Za-z0-9_.-]*|密码|口令|令牌|密钥)"
)

CREDENTIAL_PROSE_PATTERNS = (
    (re.compile(rf"(?i)\b{_CREDENTIAL_TERM}\b\s*[:=]\s*{_CANDIDATE}"), False),
    (re.compile(
        rf"(?i)\b{_CREDENTIAL_TERM}\b\s+(?:is|was)\s+"
        rf"(?:set|reset|changed)\s+to\s+{_CANDIDATE}"
    ), False),
    (re.compile(
        rf"(?i)\b{_CREDENTIAL_TERM}\b\s+(?:set|reset|changed)\s+to\s+{_CANDIDATE}"
    ), False),
    (re.compile(
        rf"(?i)\b{_CREDENTIAL_TERM}\b\s+(?:is|was)\s+{_CANDIDATE}"
    ), True),
    (re.compile(
        rf"(?i)\b(?:set|reset|change|changed)\s+(?:the\s+)?"
        rf"{_CREDENTIAL_TERM}\s+to\s+{_CANDIDATE}"
    ), False),
    (re.compile(
        rf"(?:将|把)?\s*(?:账号|账户|用户|管理员)?\s*(?:的)?\s*"
        rf"{_CREDENTIAL_TERM}\s*(?:[:=]|{_CHINESE_RELATION})\s*{_CANDIDATE}"
    ), False),
)
STRUCTURED_CREDENTIAL_ASSIGNMENT = re.compile(
    rf"(?i)[\"']?(?P<key>{_STRUCTURED_KEY})[\"']?\s*[:=]\s*"
    rf"[`\"']?(?P<value>[^\s,，;；。`\"']+)[`\"']?"
)

PLACEHOLDER_VALUES = {
    "",
    "0",
    "false",
    "none",
    "null",
    "redacted",
    "masked",
    "hidden",
    "example",
    "example-only",
    "sample",
    "dummy",
    "changeme",
    "change-me",
    "your-secret",
    "your-token",
    "your-password",
    "required",
    "optional",
    "provided",
    "user-provided",
    "provided-by-user",
    "unchanged",
    "unknown",
    "same",
    "dynamic",
    "value",
    "not",
    "set",
    "reset",
    "changed",
    "updated",
    "rotated",
    "refreshed",
    "managed",
    "stored",
    "hashed",
    "verified",
    "configured",
    "used",
    "compromised",
    "confidential",
    "secure",
    "strong",
    "weak",
    "case-sensitive",
    "successfully",
    "用户提供",
    "当次提供",
    "目标密码",
    "已验证",
    "不保存",
    "不保留",
    "未配置",
    "环境变量",
    "哈希",
    "空值",
    "必填",
    "选填",
    "未知",
    "已轮换",
    "已脱敏",
    "同上",
    "以下",
    "如下",
}
PLACEHOLDER_PREFIXES = (
    "${",
    "{{",
    "<",
    "[",
    "your_",
    "your-",
    "example_",
    "example-",
    "sample_",
    "sample-",
    "dummy_",
    "dummy-",
    "用户提供",
    "用户当次提供",
    "当次提供",
    "环境变量",
)
PLACEHOLDER_SUFFIXES = ("_here", "-here", "_test_key", "-test-key")
EXPLANATORY_VALUES = {"generated", "generating"}
DYNAMIC_VALUE = re.compile(
    r"(?i)^(?:os\.(?:getenv|environ)|getenv|env|config|settings|request|form|"
    r"user|account|credentials?|secrets?|vault)(?:[.\[(].*)?$"
)
MASKED_VALUE = re.compile(r"^[*xX\u2022\u00b7_-]{3,}$")

DOCUMENT_SUFFIXES = {
    ".md",
    ".txt",
    ".json",
    ".jsonl",
    ".yaml",
    ".yml",
    ".toml",
    ".example",
    ".env",
    ".rst",
    ".ini",
    ".cfg",
    ".conf",
}
STRUCTURED_SUFFIXES = {
    ".json",
    ".jsonl",
    ".yaml",
    ".yml",
    ".toml",
    ".example",
    ".env",
    ".ini",
    ".cfg",
    ".conf",
}
PUBLISH_EXCLUDED_DIRS = {
    ".git",
    ".idea",
    ".claude",
    ".workbuddy",
    ".venv",
    ".runtime",
    ".playwright-cli",
    ".pytest_cache",
    "__pycache__",
    ".backups",
    "output",
    "outputs",
    "tmp",
}
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
_INLINE_CODE = re.compile(r"(`+)(.+?)\1")
_IGNORED_STRUCTURED_KEY_PARTS = (
    "password_hash",
    "password_policy",
    "password_hint",
    "password_reset_required",
    "token_count",
    "token_type",
    "token_usage",
)
_IGNORED_STRUCTURED_KEY_SUFFIXES = (
    "_name",
    "_path",
    "_ref",
    "_reference",
    "_variable",
    "_header",
)
BINARY_SUFFIXES = {
    ".wasm",
    ".7z",
    ".bin",
    ".db",
    ".db-shm",
    ".db-wal",
    ".dmg",
    ".doc",
    ".docx",
    ".eot",
    ".gif",
    ".gz",
    ".ico",
    ".jpeg",
    ".jpg",
    ".mov",
    ".mp3",
    ".mp4",
    ".npy",
    ".otf",
    ".pdf",
    ".pkl",
    ".png",
    ".ppt",
    ".pptx",
    ".pyc",
    ".sqlite",
    ".sqlite3",
    ".tar",
    ".ttf",
    ".webm",
    ".webp",
    ".woff",
    ".woff2",
    ".xls",
    ".xlsb",
    ".xlsm",
    ".xlsx",
    ".zip",
}


@dataclass(frozen=True, order=True)
class Finding:
    """A deliberately value-free secret-hygiene finding."""

    path: str
    line: int
    rule: str
    count: int = 1


def _normalized_candidate(value: str) -> str:
    return value.strip().strip("`\"'(){}.,，;；。:").lower()


def looks_like_placeholder(value: str, *, allow_explanatory: bool = False) -> bool:
    normalized = _normalized_candidate(value)
    return (
        normalized in PLACEHOLDER_VALUES
        or (allow_explanatory and normalized in EXPLANATORY_VALUES)
        or normalized.startswith(PLACEHOLDER_PREFIXES)
        or normalized.endswith(PLACEHOLDER_SUFFIXES)
        or bool(DYNAMIC_VALUE.fullmatch(normalized))
        or bool(MASKED_VALUE.fullmatch(normalized))
        or normalized.startswith(("http://", "https://"))
    )


def _ignored_structured_key(key: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")
    return (
        any(part in normalized for part in _IGNORED_STRUCTURED_KEY_PARTS)
        or normalized.endswith(_IGNORED_STRUCTURED_KEY_SUFFIXES)
    )


def _credential_literal_matches(
    line: str,
    *,
    include_structured: bool,
) -> tuple[tuple[tuple[int, int], str], ...]:
    matches: dict[tuple[int, int], str] = {}
    if include_structured:
        for match in STRUCTURED_CREDENTIAL_ASSIGNMENT.finditer(line):
            key = match.group("key")
            value = match.group("value")
            if not _ignored_structured_key(key) and not looks_like_placeholder(value):
                matches[match.span("value")] = value
    for pattern, allow_explanatory in CREDENTIAL_PROSE_PATTERNS:
        for match in pattern.finditer(line):
            value = match.group(1)
            if not looks_like_placeholder(value, allow_explanatory=allow_explanatory):
                matches[match.span(1)] = value
    return tuple(sorted(matches.items()))


def _inline_code_spans(line: str) -> tuple[tuple[int, int], ...]:
    return tuple(match.span(2) for match in _INLINE_CODE.finditer(line))


def _span_is_inline_code(span: tuple[int, int], code_spans: Sequence[tuple[int, int]]) -> bool:
    return any(start <= span[0] and span[1] <= end for start, end in code_spans)


def _line_contexts(lines: Sequence[str], suffix: str) -> Iterator[tuple[int, str, bool]]:
    in_fence = False
    fence_marker = ""
    structured = suffix.lower() in STRUCTURED_SUFFIXES
    for line_number, line in enumerate(lines, start=1):
        fence = _FENCE.match(line)
        if fence:
            marker = fence.group(1)[0]
            if not in_fence:
                yield line_number, line, True
                in_fence = True
                fence_marker = marker
            elif marker == fence_marker:
                yield line_number, line, True
                in_fence = False
                fence_marker = ""
            continue
        indented_code = line.startswith(("    ", "\t"))
        yield line_number, line, structured or in_fence or indented_code


def _document_suffix(relative_path: str) -> str:
    path = Path(relative_path)
    return ".env" if path.name.lower() == ".env" else path.suffix.lower()


def _redacted_relative_path(relative_path: str) -> str:
    digest = hashlib.sha256(relative_path.encode("utf-8", errors="surrogatepass")).hexdigest()[:16]
    suffix = Path(relative_path).suffix.lower()
    safe_suffix = suffix if re.fullmatch(r"\.[a-z0-9]{1,10}", suffix) else ""
    return f"__redacted_path__/{digest}{safe_suffix}"


def _safe_relative_path(relative_path: str, sensitive_values: Iterable[str] = ()) -> str:
    unsafe = (
        Path(relative_path).is_absolute()
        or ".." in Path(relative_path).parts
        or any(unicodedata.category(character).startswith("C") for character in relative_path)
        or any(pattern.search(relative_path) for pattern in HIGH_CONFIDENCE_PATTERNS.values())
        or bool(_credential_literal_matches(relative_path, include_structured=True))
        or any(value and value in relative_path for value in sensitive_values)
    )
    return _redacted_relative_path(relative_path) if unsafe else relative_path


def scan_text(relative_path: str, text: str) -> tuple[Finding, ...]:
    """Scan text while retaining no matched value or source-line content."""

    suffix = _document_suffix(relative_path)
    pending: list[tuple[int, str, int]] = []
    sensitive_values: set[str] = set()
    lines = text.splitlines()
    for line_number, line, in_code in _line_contexts(lines, suffix):
        for rule, pattern in HIGH_CONFIDENCE_PATTERNS.items():
            high_confidence_matches = tuple(pattern.finditer(line))
            count = len(high_confidence_matches)
            if count:
                pending.append((line_number, rule, count))
                sensitive_values.update(match.group(0) for match in high_confidence_matches)
        if suffix in DOCUMENT_SUFFIXES:
            matches = _credential_literal_matches(
                line,
                include_structured=in_code or suffix in STRUCTURED_SUFFIXES,
            )
            code_spans = _inline_code_spans(line)
            counts = {"credential-literal-code": 0, "credential-literal-prose": 0}
            for span, value in matches:
                rule = (
                    "credential-literal-code"
                    if in_code or _span_is_inline_code(span, code_spans)
                    else "credential-literal-prose"
                )
                counts[rule] += 1
                sensitive_values.add(value)
            for rule, count in counts.items():
                if count:
                    pending.append((line_number, rule, count))
    safe_path = _safe_relative_path(relative_path, sensitive_values)
    findings = [Finding(safe_path, line, rule, count) for line, rule, count in pending]
    return tuple(sorted(findings))


def _is_publishable_path(path: Path, root: Path) -> bool:
    relative = path.relative_to(root)
    parts = relative.parts
    if any(part in PUBLISH_EXCLUDED_DIRS for part in parts):
        return False
    if len(parts) >= 2 and parts[0] == "deploy" and parts[1] == "generated":
        return False
    return not (
        path.suffix == ".pyc"
        or path.name == ".DS_Store"
        or path.name.startswith("._")
    )


def _fallback_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for directory, subdirs, names in os.walk(root, followlinks=False):
        parent = Path(directory)
        subdirs[:] = [name for name in subdirs
                      if not (parent / name).is_symlink()
                      and _is_publishable_path(parent / name, root)]
        for name in names:
            path = parent / name
            if path.is_symlink() or not path.is_file() or not _is_publishable_path(path, root):
                continue
            files.append(path)
    return sorted(files)


def _git_publishable_files(root: Path) -> list[Path] | None:
    if shutil.which("git") is None or not (root / ".git").exists():
        return None
    result = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=root,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    files: list[Path] = []
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        path = root / raw.decode("utf-8", errors="surrogateescape")
        if path.is_symlink() or not path.is_file() or not _is_publishable_path(path, root):
            continue
        files.append(path)
    return sorted(files)


def discover_files(root: Path, mode: str = "auto") -> list[Path]:
    root = root.resolve()
    if root.is_file():
        return [root]
    if not root.is_dir():
        return []
    if mode in {"auto", "publishable"}:
        git_files = _git_publishable_files(root)
        if git_files is not None:
            return git_files
    return _fallback_files(root)


def _is_binary_path(path: Path) -> bool:
    return path.suffix.lower() in BINARY_SUFFIXES


def _scan_binary_high_confidence(path: Path, relative_path: str) -> tuple[Finding, ...]:
    """Stream binary bytes and retain only rule counts, never matched bytes."""

    counts = {rule: 0 for rule in HIGH_CONFIDENCE_BYTE_PATTERNS}
    seen_offsets: set[tuple[str, int]] = set()
    sensitive_values: set[str] = set()
    tail = b""
    absolute_offset = 0
    try:
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(BINARY_SCAN_CHUNK_BYTES)
                if not chunk:
                    break
                combined = tail + chunk
                combined_offset = absolute_offset - len(tail)
                for rule, pattern in HIGH_CONFIDENCE_BYTE_PATTERNS.items():
                    for match in pattern.finditer(combined):
                        match_offset = combined_offset + match.start()
                        identity = (rule, match_offset)
                        if identity in seen_offsets:
                            continue
                        seen_offsets.add(identity)
                        counts[rule] += 1
                        sensitive_values.add(match.group(0).decode("ascii", errors="ignore"))
                absolute_offset += len(chunk)
                tail = combined[-BINARY_SCAN_OVERLAP_BYTES:]
    except OSError:
        return (Finding(_safe_relative_path(relative_path), 0, "read-error", 1),)

    safe_path = _safe_relative_path(relative_path, sensitive_values)
    return tuple(
        Finding(safe_path, 0, rule, count)
        for rule, count in sorted(counts.items())
        if count
    )


def audit_root(
    root: Path,
    *,
    mode: str = "auto",
    max_file_bytes: int = MAX_FILE_BYTES,
) -> tuple[Finding, ...]:
    if max_file_bytes <= 0:
        raise ValueError("max_file_bytes must be positive")
    root = root.resolve()
    if root.is_file():
        relative_base = root.parent
    else:
        relative_base = root
    files = discover_files(root, mode=mode)
    if not files and not root.exists():
        return (Finding(".", 0, "root-unreadable", 1),)

    findings: list[Finding] = []
    for path in files:
        relative = path.relative_to(relative_base).as_posix()
        safe_path = _safe_relative_path(relative)
        try:
            file_size = path.stat().st_size
        except OSError:
            findings.append(Finding(safe_path, 0, "read-error", 1))
            continue
        if _is_binary_path(path):
            findings.extend(_scan_binary_high_confidence(path, relative))
            continue
        if file_size > max_file_bytes:
            findings.append(Finding(safe_path, 0, "file-too-large", 1))
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            findings.append(Finding(safe_path, 0, "decode-error", 1))
            continue
        except OSError:
            findings.append(Finding(safe_path, 0, "read-error", 1))
            continue
        findings.extend(scan_text(relative, text))
    return tuple(sorted(findings))


def format_finding(finding: Finding) -> str:
    safe_path = _safe_relative_path(finding.path)
    return f"{safe_path}:{finding.line} [{finding.rule}] count={finding.count}"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Value-free secret hygiene scanner; output contains metadata only."
    )
    parser.add_argument(
        "--root",
        action="append",
        type=Path,
        dest="roots",
        help="Root or file to scan; repeat for separate local memory/session roots.",
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "publishable", "all"),
        default="auto",
        help="Use Git publishable files when available, or recursively scan all eligible files.",
    )
    parser.add_argument("--max-file-bytes", type=int, default=MAX_FILE_BYTES)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.max_file_bytes <= 0:
        print(".:0 [invalid-max-file-bytes] count=1")
        return 2
    roots: Iterable[Path] = args.roots or (REPOSITORY_ROOT,)
    findings: list[Finding] = []
    for root in roots:
        findings.extend(
            audit_root(root, mode=args.mode, max_file_bytes=args.max_file_bytes)
        )
    if findings:
        for finding in sorted(findings):
            print(format_finding(finding))
        return 1
    print(".:0 [clean] count=0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
