from __future__ import annotations

import hashlib
import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from deploy import build_release_manifest, verify_release_candidate, update_from_runtime


ROOT = Path(__file__).resolve().parents[1]
VERIFY_SCRIPT = ROOT / "deploy" / "verify_release_candidate.py"
PUSH_SCRIPT = ROOT / "deploy" / "push_candidate_release.sh"
JOB_RUNNER = ROOT / "deploy" / "run_candidate_release_job.sh"


class ReleaseCandidateManifestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name) / "candidate"
        self.source = self.root / "source"
        self.evidence = self.root / "evidence"
        self.source.mkdir(parents=True)
        self.evidence.mkdir()
        self.base_manifest = self.evidence / "base-source-manifest.jsonl"
        self._write_file(".gitignore", b"runtime/\n")
        self._write_file("server.py", b"print('ok')\n")
        self._write_file("nested/run.sh", b"#!/usr/bin/env bash\nexit 0\n", mode=0o755)
        self._write_manifest_and_metadata()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def _write_file(self, relative_path: str, content: bytes, *, mode: int = 0o644) -> Path:
        path = self.source.joinpath(*Path(relative_path).parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(mode)
        return path

    def _manifest_records(self) -> list[dict[str, object]]:
        records: list[dict[str, object]] = []
        for root, directory_names, file_names in os.walk(self.source):
            directory_names.sort()
            file_names.sort()
            directory = Path(root)
            for name in file_names:
                path = directory / name
                if path.is_symlink():
                    continue
                relative = path.relative_to(self.source).as_posix()
                payload = path.read_bytes()
                records.append(
                    {
                        "kind": "file",
                        "mode": stat.S_IMODE(path.stat().st_mode),
                        "path": relative,
                        "sha256": hashlib.sha256(payload).hexdigest(),
                        "size": len(payload),
                    }
                )
        return sorted(records, key=lambda item: str(item["path"]))

    def _write_manifest_and_metadata(self) -> None:
        self._write_records_and_metadata(self._manifest_records())

    def _write_records_and_metadata(self, records: list[dict[str, object]]) -> None:
        manifest = self.evidence / "source-manifest.jsonl"
        manifest_payload = "".join(
            json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
            for record in records
        )
        manifest.write_text(manifest_payload, encoding="utf-8")
        self.base_manifest.write_text(manifest_payload, encoding="utf-8")
        digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
        metadata = {
            "base_release_evidence": {
                "entries_file": self.base_manifest.name,
                "entry_count": len(records),
                "manifest_digest_sha256": hashlib.sha256(self.base_manifest.read_bytes()).hexdigest(),
                "release_id": "release-test",
            },
            "candidate_source": {
                "entries_digest_sha256": digest,
                "entries_file": manifest.name,
                "entry_count": len(records),
            },
            "candidate_status": "locally_validated_no_deploy",
            "delivery_boundary": {
                "do_not_package_candidate_root": True,
                "source_directory_only": "source",
            },
            "delta_from_base": {
                "added_paths": [],
                "changed_paths": [],
                "removed_paths": [],
            },
            "privacy_gate": {
                "credentials_included": False,
                "environment_values_included": False,
                "runtime_data_included": False,
            },
        }
        (self.evidence / "metadata.json").write_text(
            json.dumps(metadata, ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
        )

    @property
    def manifest(self) -> Path:
        return self.evidence / "source-manifest.jsonl"

    @property
    def metadata(self) -> Path:
        return self.evidence / "metadata.json"

    def _validate_with_metadata(self) -> verify_release_candidate.CandidateValidation:
        validation = verify_release_candidate.validate_source(self.source, self.manifest)
        verify_release_candidate.validate_metadata(
            self.metadata,
            manifest_name=self.manifest.name,
            validation=validation,
        )
        return validation

    def test_valid_candidate_has_canonical_nul_file_list(self) -> None:
        validation = self._validate_with_metadata()
        self.assertEqual(
            [entry.path for entry in validation.entries],
            [".gitignore", "nested/run.sh", "server.py"],
        )

        completed = subprocess.run(
            [
                sys.executable,
                os.fspath(VERIFY_SCRIPT),
                "--source-dir",
                os.fspath(self.source),
                "--manifest",
                os.fspath(self.manifest),
                "--metadata",
                os.fspath(self.metadata),
                "--format",
                "nul",
            ],
            capture_output=True,
            check=False,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr.decode("utf-8"))
        self.assertEqual(
            completed.stdout.split(b"\0"),
            [b".gitignore", b"nested/run.sh", b"server.py", b""],
        )

        streamed = subprocess.run(
            [
                sys.executable,
                "-",
                "--source-dir",
                os.fspath(self.source),
                "--manifest",
                os.fspath(self.manifest),
                "--format",
                "summary",
            ],
            input=VERIFY_SCRIPT.read_bytes(),
            capture_output=True,
            check=False,
        )
        self.assertEqual(streamed.returncode, 0, streamed.stderr.decode("utf-8"))
        self.assertIn(b"candidate_source=OK files=3", streamed.stdout)

        release_id = subprocess.run(
            [
                sys.executable,
                os.fspath(VERIFY_SCRIPT),
                "--source-dir",
                os.fspath(self.source),
                "--manifest",
                os.fspath(self.manifest),
                "--metadata",
                os.fspath(self.metadata),
                "--format",
                "base-release-id",
            ],
            capture_output=True,
            check=False,
        )
        self.assertEqual(release_id.returncode, 0, release_id.stderr.decode("utf-8"))
        self.assertEqual(release_id.stdout, b"release-test\n")

        binding = subprocess.run(
            [
                sys.executable,
                os.fspath(VERIFY_SCRIPT),
                "--source-dir",
                os.fspath(self.source),
                "--manifest",
                os.fspath(self.manifest),
                "--metadata",
                os.fspath(self.metadata),
                "--format",
                "delivery-binding",
            ],
            capture_output=True,
            check=False,
        )
        self.assertEqual(binding.returncode, 0, binding.stderr.decode("utf-8"))
        release_id_text, candidate_digest, base_digest = binding.stdout.decode("utf-8").strip().split("\t")
        self.assertEqual(release_id_text, "release-test")
        self.assertEqual(candidate_digest, validation.manifest_digest_sha256)
        self.assertEqual(base_digest, hashlib.sha256(self.base_manifest.read_bytes()).hexdigest())

    def test_accepts_manifest_order_with_directory_before_same_prefix_file(self) -> None:
        self._write_file("templates/product_library/_editor.html", b"editor\n")
        self._write_file("templates/product_library.html", b"page\n")
        records = self._manifest_records()
        nested = next(
            item for item in records if item["path"] == "templates/product_library/_editor.html"
        )
        flat = next(item for item in records if item["path"] == "templates/product_library.html")
        records.remove(nested)
        records.remove(flat)
        records.extend((nested, flat))
        self._write_records_and_metadata(records)

        validation = self._validate_with_metadata()
        paths = [entry.path for entry in validation.entries]
        self.assertLess(
            paths.index("templates/product_library/_editor.html"),
            paths.index("templates/product_library.html"),
        )

    def test_rejects_unmanifested_file_before_any_delivery(self) -> None:
        self._write_file("unapproved.txt", b"nope\n")

        with self.assertRaisesRegex(
            verify_release_candidate.CandidateValidationError,
            "清单外文件",
        ):
            verify_release_candidate.validate_source(self.source, self.manifest)

    def test_active_base_transients_are_narrow_and_candidate_validation_stays_strict(self) -> None:
        (self.source / ".venv" / "bin").mkdir(parents=True)
        (self.source / ".venv" / "bin" / "python").write_bytes(b"runtime\n")
        cache_directory = self.source / "nested" / "__pycache__"
        cache_directory.mkdir()
        (cache_directory / "run.cpython-312.pyc").write_bytes(b"bytecode\n")

        with self.assertRaisesRegex(
            verify_release_candidate.CandidateValidationError,
            "私有或临时路径",
        ):
            verify_release_candidate.validate_source(self.source, self.manifest)

        validation = verify_release_candidate.validate_source(
            self.source,
            self.manifest,
            allow_active_base_transients=True,
        )
        self.assertEqual([entry.path for entry in validation.entries], [
            ".gitignore",
            "nested/run.sh",
            "server.py",
        ])

    def test_active_base_transients_reject_non_bytecode_or_sensitive_paths(self) -> None:
        cache_directory = self.source / "nested" / "__pycache__"
        cache_directory.mkdir()
        unsafe_cache_file = cache_directory / "payload.txt"
        unsafe_cache_file.write_bytes(b"not bytecode\n")

        with self.assertRaisesRegex(
            verify_release_candidate.CandidateValidationError,
            "__pycache__",
        ):
            verify_release_candidate.validate_source(
                self.source,
                self.manifest,
                allow_active_base_transients=True,
            )

        unsafe_cache_file.unlink()
        (self.source / ".env").write_bytes(b"secret=value\n")
        with self.assertRaisesRegex(
            verify_release_candidate.CandidateValidationError,
            "私有或临时路径",
        ):
            verify_release_candidate.validate_source(
                self.source,
                self.manifest,
                allow_active_base_transients=True,
            )

    def test_cli_rejects_active_base_transient_mode_with_candidate_metadata(self) -> None:
        completed = subprocess.run(
            [
                sys.executable,
                os.fspath(VERIFY_SCRIPT),
                "--source-dir",
                os.fspath(self.source),
                "--manifest",
                os.fspath(self.manifest),
                "--metadata",
                os.fspath(self.metadata),
                "--allow-active-base-transients",
            ],
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("不允许启用 active 基线临时产物例外", completed.stderr)

    def test_rejects_tampered_file_content(self) -> None:
        self._write_file("server.py", b"print('no')\n")

        with self.assertRaisesRegex(
            verify_release_candidate.CandidateValidationError,
            "SHA-256 不匹配",
        ):
            verify_release_candidate.validate_source(self.source, self.manifest)

    def test_rejects_manifest_that_misses_external_delivery_anchor(self) -> None:
        with self.assertRaisesRegex(
            verify_release_candidate.CandidateValidationError,
            "交付锚点",
        ):
            verify_release_candidate.validate_source(
                self.source,
                self.manifest,
                expected_manifest_sha256="0" * 64,
            )

    def test_rejects_symlink_even_when_its_manifest_path_exists(self) -> None:
        replacement = self.source / "replacement.py"
        replacement.write_text("print('replacement')\n", encoding="utf-8")
        target = self.source / "server.py"
        target.unlink()
        target.symlink_to(replacement.name)

        with self.assertRaisesRegex(
            verify_release_candidate.CandidateValidationError,
            "符号链接",
        ):
            verify_release_candidate.validate_source(self.source, self.manifest)

    def test_rejects_directory_symlink_and_hardlinked_source_file(self) -> None:
        outside = Path(self.tempdir.name) / "outside"
        outside.mkdir()
        (self.source / "linked-directory").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(
            verify_release_candidate.CandidateValidationError,
            "符号链接",
        ):
            verify_release_candidate.validate_source(self.source, self.manifest)
        (self.source / "linked-directory").unlink()

        os.link(self.source / "server.py", self.source / "server-copy.py")
        with self.assertRaisesRegex(
            verify_release_candidate.CandidateValidationError,
            "硬链接",
        ):
            verify_release_candidate.validate_source(self.source, self.manifest)

    def test_rejects_group_writable_manifest_file_mode(self) -> None:
        records = self._manifest_records()
        records[0]["mode"] = 0o666
        self._write_records_and_metadata(records)

        with self.assertRaisesRegex(
            verify_release_candidate.CandidateValidationError,
            "组或其他用户写入",
        ):
            verify_release_candidate.load_manifest(self.manifest)

    def test_rejects_unvalidated_metadata_status(self) -> None:
        metadata = json.loads(self.metadata.read_text(encoding="utf-8"))
        metadata["candidate_status"] = "built_pending_validation"
        self.metadata.write_text(json.dumps(metadata), encoding="utf-8")
        validation = verify_release_candidate.validate_source(self.source, self.manifest)

        with self.assertRaisesRegex(
            verify_release_candidate.CandidateValidationError,
            "已验证状态",
        ):
            verify_release_candidate.validate_metadata(
                self.metadata,
                manifest_name=self.manifest.name,
                validation=validation,
            )

    def test_rejects_unsafe_metadata_base_release_id(self) -> None:
        metadata = json.loads(self.metadata.read_text(encoding="utf-8"))
        metadata["base_release_evidence"]["release_id"] = "../unexpected"
        self.metadata.write_text(json.dumps(metadata), encoding="utf-8")
        validation = verify_release_candidate.validate_source(self.source, self.manifest)

        with self.assertRaisesRegex(
            verify_release_candidate.CandidateValidationError,
            "release_id 不安全",
        ):
            verify_release_candidate.validate_metadata(
                self.metadata,
                manifest_name=self.manifest.name,
                validation=validation,
            )

    def test_rejects_private_or_transient_manifest_path(self) -> None:
        self.manifest.write_text(
            json.dumps(
                {
                    "kind": "file",
                    "mode": 0o600,
                    "path": ".runtime/private.json",
                    "sha256": "0" * 64,
                    "size": 0,
                },
                separators=(",", ":"),
            )
            + "\n",
            encoding="utf-8",
        )

        with self.assertRaisesRegex(
            verify_release_candidate.CandidateValidationError,
            "私有或临时路径",
        ):
            verify_release_candidate.load_manifest(self.manifest)

    def test_rejects_sensitive_delivery_paths_and_keeps_safe_examples(self) -> None:
        rejected = (
            ".DS_Store",
            ".ssh/id_rsa",
            "SECRETS/token.json",
            "config/PROD.ENV.LOCAL",
            "certs/SIGNING.PEM",
            "state/cache.sqlite3",
            "infra/live.tfstate",
            "oauth-client.json",
        )
        for relative_path in rejected:
            with self.subTest(relative_path=relative_path):
                self.assertTrue(verify_release_candidate.is_private_or_transient(relative_path))
                self.assertTrue(build_release_manifest.is_private_or_transient(relative_path))

        allowed = (
            "deploy/server.env.example",
            "secret_hygiene.py",
            "portal_tools/example/schema.sql",
            "tool_library/script_registry.json",
        )
        for relative_path in allowed:
            with self.subTest(relative_path=relative_path):
                self.assertFalse(verify_release_candidate.is_private_or_transient(relative_path))
                self.assertFalse(build_release_manifest.is_private_or_transient(relative_path))

        self.manifest.write_text(
            json.dumps(
                {
                    "kind": "file",
                    "mode": 0o600,
                    "path": ".env",
                    "sha256": "0" * 64,
                    "size": 0,
                },
                separators=(",", ":"),
            )
            + "\n",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(
            verify_release_candidate.CandidateValidationError,
            "私有或临时路径",
        ):
            verify_release_candidate.load_manifest(self.manifest)

    def test_rejects_metadata_with_unbound_baseline_delta(self) -> None:
        metadata = json.loads(self.metadata.read_text(encoding="utf-8"))
        metadata["delta_from_base"]["added_paths"] = ["server.py"]
        self.metadata.write_text(json.dumps(metadata), encoding="utf-8")
        validation = verify_release_candidate.validate_source(self.source, self.manifest)

        with self.assertRaisesRegex(
            verify_release_candidate.CandidateValidationError,
            "added_paths",
        ):
            verify_release_candidate.validate_metadata(
                self.metadata,
                manifest_name=self.manifest.name,
                validation=validation,
            )

    def test_runtime_wrapper_dry_run_checks_candidate_and_online_without_publishing(self):
        with mock.patch.object(update_from_runtime, "load_connection", return_value={
            "target": "operator@example.test", "ssh_key": "/private/key", "remote_dir": "/opt/local-tools-portal", "service_name": "local-tools-portal"
        }), mock.patch.object(update_from_runtime, "verify_remote_baseline", return_value={"baseline_verified": True}) as remote, mock.patch.object(update_from_runtime.subprocess, "run", side_effect=AssertionError("Must not publish")), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(update_from_runtime.main(["--candidate-root", str(self.root), "--dry-run"]), 0)
            remote.assert_called_once()
            self.assertNotIn("/private/key", output.getvalue())
            self.assertIn('"baseline_verified": true', output.getvalue())
            self._write_file("server.py", b"unreviewed edit\n")
            remote.reset_mock()
            with self.assertRaises(verify_release_candidate.CandidateValidationError):
                update_from_runtime.main(["--candidate-root", str(self.root), "--dry-run"])
            remote.assert_not_called()

    def test_runtime_wrapper_remote_probe_verifies_in_memory_without_writes(self):
        summary, binding, base = update_from_runtime.inspect_candidate(self.root)
        app = self.root.parent / "live"
        release = Path(str(app) + ".releases") / binding.base_release_id
        shutil.copytree(self.source, release)
        app.symlink_to(release, target_is_directory=True)
        code = update_from_runtime.remote_baseline_code({"remote_dir": str(app), "service_name": "test"}, binding, base)
        before = {p.relative_to(release): (p.read_bytes(), p.stat().st_mtime_ns) for p in release.rglob("*") if p.is_file()}
        with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)), contextlib.redirect_stdout(io.StringIO()) as output:
            exec(code, {})
        self.assertTrue(json.loads(output.getvalue())["baseline_verified"])
        after = {p.relative_to(release): (p.read_bytes(), p.stat().st_mtime_ns) for p in release.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        (release / "server.py").write_text("drift")
        with self.assertRaisesRegex(RuntimeError, "哈希或权限"):
            exec(code, {})

    def test_runtime_wrapper_never_evaluates_legacy_connection_shell(self):
        wrapper = self.root / "legacy.command"
        marker = self.root / "must-not-exist"
        wrapper.write_text(f'TARGET=$(touch {marker})\n')
        bootstrap = self.root / "bootstrap.json"
        bootstrap.write_text(json.dumps({"update_script_path": str(wrapper)}))
        with self.assertRaisesRegex(ValueError, "动态表达式"):
            update_from_runtime.load_connection(bootstrap)
        self.assertFalse(marker.exists())

    def test_candidate_delivery_script_keeps_dry_run_and_remote_recheck_gates(self) -> None:
        script = PUSH_SCRIPT.read_text(encoding="utf-8")
        runner = JOB_RUNNER.read_text(encoding="utf-8")
        self.assertIn("PORTAL_CANDIDATE_DRY_RUN", script)
        self.assertIn("verify_release_candidate.py", script)
        self.assertIn("--format nul", script)
        self.assertIn("REMOTE_MANIFEST", script)
        self.assertIn("REMOTE_BASE_MANIFEST", script)
        self.assertIn("--format summary", runner)
        self.assertIn("--allow-active-base-transients", runner)
        self.assertNotIn("--allow-root-venv", script)
        self.assertIn("--expected-manifest-sha256", script)
        self.assertIn("delivery-binding", script)
        self.assertIn("PROMOTION_IN_FLIGHT", script)
        self.assertIn("PROMOTION_CONFIRMED", script)
        self.assertIn("source_only=1", script)
        self.assertIn("systemd-run --quiet --collect", script)
        self.assertIn("--property=Type=oneshot", script)
        self.assertIn("--status <release_id>", script)
        self.assertIn("REMOTE_JOB_RESULT", script)
        self.assertIn("chmod 700", script)
        self.assertIn("chmod 600", script)
        self.assertIn('if [[ "$JOB_LAUNCH_ATTEMPTED" == "1"', script)
        self.assertIn("candidate_base_stale=1", runner)
        self.assertIn("--allow-active-base-transients", runner)
        self.assertIn("write_record", runner)

    def test_dry_run_uses_clean_helper_checkout_and_never_calls_transport(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            tool_root = Path(tempdir) / "tool"
            tool_deploy = tool_root / "deploy"
            fake_bin = Path(tempdir) / "fake-bin"
            marker = Path(tempdir) / "transport-called"
            tool_deploy.mkdir(parents=True)
            fake_bin.mkdir()
            for source in (VERIFY_SCRIPT, PUSH_SCRIPT, JOB_RUNNER):
                destination = tool_deploy / source.name
                shutil.copyfile(source, destination)
                destination.chmod(source.stat().st_mode)
            for name in ("ssh", "rsync"):
                fake = fake_bin / name
                fake.write_text(
                    "#!/usr/bin/env bash\n"
                    "touch \"$TRANSPORT_MARKER\"\n"
                    "exit 97\n",
                    encoding="utf-8",
                )
                fake.chmod(0o755)
            subprocess.run(["git", "init", "-q"], cwd=tool_root, check=True)
            subprocess.run(["git", "add", "."], cwd=tool_root, check=True)
            subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.invalid",
                    "commit",
                    "-qm",
                    "candidate delivery test helper",
                ],
                cwd=tool_root,
                check=True,
            )
            environment = os.environ.copy()
            environment.update(
                {
                    "PATH": f"{fake_bin}:{environment['PATH']}",
                    "PORTAL_CANDIDATE_DRY_RUN": "1",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "TRANSPORT_MARKER": os.fspath(marker),
                }
            )
            environment.pop("PORTAL_SSH_KEY", None)
            completed = subprocess.run(
                [
                    os.fspath(tool_deploy / PUSH_SCRIPT.name),
                    os.fspath(self.root),
                    "tester@example.invalid",
                    "/opt/candidate-test",
                ],
                text=True,
                capture_output=True,
                env=environment,
                check=False,
            )
            transport_called = marker.exists()

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("candidate_release_dry_run=OK", completed.stdout)
        self.assertFalse(transport_called)


if __name__ == "__main__":
    unittest.main()
