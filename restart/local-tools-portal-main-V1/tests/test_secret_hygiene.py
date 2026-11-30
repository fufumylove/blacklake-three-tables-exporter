from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from secret_hygiene import (
    BINARY_SCAN_CHUNK_BYTES,
    audit_root,
    format_finding,
    main,
    scan_text,
)


ROOT = Path(__file__).resolve().parents[1]


class SecretHygieneRepositoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.findings = audit_root(ROOT, mode="publishable")

    def test_tracked_files_do_not_contain_high_confidence_secrets(self) -> None:
        findings = [item for item in self.findings if not item.rule.startswith("credential-literal-")]
        self.assertEqual(
            findings,
            [],
            "疑似密钥只报告位置、规则和数量，不回显内容：\n"
            + "\n".join(format_finding(item) for item in findings),
        )

    def test_tracked_documents_do_not_assign_literal_credentials(self) -> None:
        findings = [item for item in self.findings if item.rule.startswith("credential-literal-")]
        self.assertEqual(
            findings,
            [],
            "文档疑似写入凭据，只报告位置、规则和数量，不回显内容：\n"
            + "\n".join(format_finding(item) for item in findings),
        )


class SecretHygieneEngineTests(unittest.TestCase):
    def test_publishable_scan_prunes_private_trees_before_traversal(self) -> None:
        real_scandir = os.scandir
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            excluded = (root / ".venv", root / ".runtime", root / "deploy/generated")
            for path in excluded:
                path.mkdir(parents=True)
                (path / "private.md").write_text("excluded")
            synthetic = "".join(("sk-", "a" * 12, "b" * 12))
            (root / "public.txt").write_text(synthetic)

            def guarded_scandir(path):
                self.assertNotIn(Path(path), excluded, "traversed an excluded tree")
                return real_scandir(path)

            with mock.patch("secret_hygiene.os.scandir", side_effect=guarded_scandir):
                findings = audit_root(root, mode="publishable")
            self.assertEqual([(f.rule, f.count) for f in findings], [("openai-key", 1)])

    def test_wasm_is_stream_scanned_instead_of_decoded_or_skipped(self) -> None:
        synthetic_key = "".join(("sk-", "a" * 12, "b" * 12))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "viewer.wasm").write_bytes(b"\x00asm\xff" + synthetic_key.encode())
            findings = audit_root(root, mode="all", max_file_bytes=1)
        self.assertEqual([(f.rule, f.count) for f in findings], [("openai-key", 1)])

    @staticmethod
    def _synthetic_literal() -> str:
        return "".join(("R3d", "Synthetic", "!472"))

    def test_detects_chinese_password_reset_prose(self) -> None:
        literal = self._synthetic_literal()
        text = "\n".join(
            (
                f"密码为 {literal}",
                f"密码是 {literal}",
                f"密码统一为 {literal}",
                f"密码改为 {literal}",
                f"将管理员密码修改为 {literal}",
            )
        )
        findings = scan_text("fixture.md", text)
        self.assertEqual([item.line for item in findings], [1, 2, 3, 4, 5])
        self.assertTrue(all(item.rule == "credential-literal-prose" for item in findings))

    def test_detects_english_password_reset_prose(self) -> None:
        literal = self._synthetic_literal()
        text = "\n".join(
            (
                f"password is {literal}",
                f"password was {literal}",
                f"password set to {literal}",
                f"password reset to {literal}",
                f"set password to {literal}",
                f"reset password to {literal}",
            )
        )
        findings = scan_text("fixture.txt", text)
        self.assertEqual([item.line for item in findings], [1, 2, 3, 4, 5, 6])

    def test_placeholders_and_dynamic_values_are_ignored(self) -> None:
        text = "\n".join(
            (
                "password=${PORTAL_PASSWORD}",
                "password is required",
                "password was <redacted>",
                "password = os.getenv('PORTAL_PASSWORD')",
                "密码为用户当次提供的目标密码",
                "密码已改为已脱敏",
                "token: ******",
            )
        )
        self.assertEqual(scan_text("fixture.md", text), ())

    def test_markdown_code_fences_have_a_distinct_rule(self) -> None:
        literal = self._synthetic_literal()
        text = "\n".join(
            (
                "```env",
                f"password={literal}",
                "```",
                f"password is {literal}",
            )
        )
        findings = scan_text("fixture.md", text)
        self.assertEqual(
            [(item.line, item.rule) for item in findings],
            [
                (2, "credential-literal-code"),
                (4, "credential-literal-prose"),
            ],
        )

    def test_dot_env_is_treated_as_structured_code(self) -> None:
        literal = self._synthetic_literal()
        findings = scan_text(".env", f"password={literal}")
        self.assertEqual(
            [(item.line, item.rule) for item in findings],
            [(1, "credential-literal-code")],
        )

    def test_prefixed_env_key_and_standard_json_property_are_detected(self) -> None:
        literal = self._synthetic_literal()
        env_findings = scan_text(".env", f"PORTAL_PASSWORD={literal}")
        json_findings = scan_text(
            "fixture.json",
            "{" + f'"password": "{literal}"' + "}",
        )
        self.assertEqual(
            [(item.line, item.rule) for item in env_findings],
            [(1, "credential-literal-code")],
        )
        self.assertEqual(
            [(item.line, item.rule) for item in json_findings],
            [(1, "credential-literal-code")],
        )

    def test_ordinary_english_security_explanations_are_not_literals(self) -> None:
        text = "\n".join(
            (
                "The password was changed after the incident.",
                "The password is not stored in this document.",
                "The token is refreshed automatically.",
                "The token is generated dynamically.",
                "The token is generating dynamically.",
                "The secret is used for signing.",
                "The password was successfully reset.",
            )
        )
        self.assertEqual(scan_text("fixture.md", text), ())

    def test_explanatory_stopwords_do_not_relax_assignment_or_reset(self) -> None:
        literal = "".join(("gener", "ated"))
        assignment = scan_text(".env", f"TOKEN={literal}")
        reset = scan_text("fixture.md", f"token reset to {literal}")
        self.assertEqual(
            [(item.rule, item.count) for item in assignment],
            [("credential-literal-code", 1)],
        )
        self.assertEqual(
            [(item.rule, item.count) for item in reset],
            [("credential-literal-prose", 1)],
        )

    def test_inline_code_is_not_mislabelled_as_prose(self) -> None:
        literal = self._synthetic_literal()
        findings = scan_text(
            "fixture.md",
            f"Use `password={literal}` here; password is {literal}",
        )
        self.assertEqual(
            [(item.rule, item.count) for item in findings],
            [
                ("credential-literal-code", 1),
                ("credential-literal-prose", 1),
            ],
        )

    def test_sensitive_or_control_character_paths_are_redacted(self) -> None:
        literal = self._synthetic_literal()
        findings = scan_text(
            f"reports/{literal}.md",
            f"password is {literal}",
        )
        controlled = scan_text(
            "reports/line\nbreak.md",
            f"password is {literal}",
        )
        self.assertTrue(findings[0].path.startswith("__redacted_path__/"))
        self.assertTrue(controlled[0].path.startswith("__redacted_path__/"))
        self.assertNotIn(literal, repr(findings))
        self.assertNotIn(literal, format_finding(findings[0]))
        self.assertNotIn("\n", format_finding(controlled[0]))

    def test_oversize_decode_and_read_errors_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "oversize.md").write_text("safe text", encoding="utf-8")
            findings = audit_root(root, mode="all", max_file_bytes=1)
            self.assertEqual(
                [(item.path, item.line, item.rule) for item in findings],
                [("oversize.md", 0, "file-too-large")],
            )

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "invalid.md").write_bytes(bytes((0xFF, 0xFE, 0xFD)))
            findings = audit_root(root, mode="all")
            self.assertEqual(
                [(item.path, item.line, item.rule) for item in findings],
                [("invalid.md", 0, "decode-error")],
            )

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "unreadable.md").write_text("safe text", encoding="utf-8")
            with mock.patch("secret_hygiene.Path.read_text", side_effect=OSError):
                findings = audit_root(root, mode="all")
            self.assertEqual(
                [(item.path, item.line, item.rule) for item in findings],
                [("unreadable.md", 0, "read-error")],
            )

    def test_binary_files_receive_streaming_high_confidence_scan(self) -> None:
        synthetic_key = "".join(("sk-", "a" * 12, "b" * 12))
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            payload = (
                b"x" * (BINARY_SCAN_CHUNK_BYTES - 11)
                + b"\x00"
                + synthetic_key.encode("ascii")
            )
            (root / "fixture.bin").write_bytes(payload)
            findings = audit_root(root, mode="all")
        self.assertEqual(
            [(item.path, item.line, item.rule, item.count) for item in findings],
            [("fixture.bin", 0, "openai-key", 1)],
        )
        self.assertNotIn(synthetic_key, repr(findings))

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "clean.bin").write_bytes(bytes((0x00, 0xFF, 0x01)))
            self.assertEqual(audit_root(root, mode="all"), ())

    def test_nonpositive_max_file_bytes_is_rejected_without_scanning(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            return_code = main(["--max-file-bytes", "0"])
        self.assertEqual(return_code, 2)
        self.assertEqual(output.getvalue(), ".:0 [invalid-max-file-bytes] count=1\n")
        with self.assertRaises(ValueError):
            audit_root(ROOT, max_file_bytes=-1)

    def test_findings_and_formatter_never_retain_or_emit_values(self) -> None:
        literal = self._synthetic_literal()
        findings = scan_text("fixture.md", f"password is {literal}")
        self.assertEqual(len(findings), 1)
        self.assertNotIn(literal, repr(findings))
        self.assertNotIn(literal, format_finding(findings[0]))
        self.assertEqual(
            set(findings[0].__dataclass_fields__),
            {"path", "line", "rule", "count"},
        )

    def test_multiple_matches_on_one_line_are_counted_without_values(self) -> None:
        literal = self._synthetic_literal()
        findings = scan_text(
            "fixture.md",
            f"password is {literal}; token reset to {literal}",
        )
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].count, 2)

    def test_high_confidence_match_is_assembled_only_at_runtime(self) -> None:
        synthetic_key = "".join(("sk-", "a" * 12, "b" * 12))
        findings = scan_text("fixture.txt", synthetic_key)
        self.assertEqual([(item.rule, item.count) for item in findings], [("openai-key", 1)])
        self.assertNotIn(synthetic_key, repr(findings))

    def test_cli_accepts_an_external_root_and_prints_metadata_only(self) -> None:
        literal = self._synthetic_literal()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "fixture.md").write_text(
                f"密码统一为 {literal}",
                encoding="utf-8",
            )
            output = io.StringIO()
            with redirect_stdout(output):
                return_code = main(["--root", str(root), "--mode", "all"])
        rendered = output.getvalue()
        self.assertEqual(return_code, 1)
        self.assertEqual(rendered, "fixture.md:1 [credential-literal-prose] count=1\n")
        self.assertNotIn(literal, rendered)


if __name__ == "__main__":
    unittest.main()
