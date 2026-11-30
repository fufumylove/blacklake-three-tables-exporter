from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PUSH_SCRIPT = ROOT / "deploy" / "push_candidate_release.sh"
VERIFY_SCRIPT = ROOT / "deploy" / "verify_release_candidate.py"
JOB_RUNNER = ROOT / "deploy" / "run_candidate_release_job.sh"
RELEASE_ID = "20260903123456-4242"


class PersistentCandidateDeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.temporary = Path(self.tempdir.name).resolve()
        self.candidate = self.temporary / "candidate"
        self.source = self.candidate / "source"
        self.evidence = self.candidate / "evidence"
        self.source.mkdir(parents=True)
        self.evidence.mkdir()
        self._write_source("server.py", "print('candidate')\n")
        self._write_source(
            "deploy/secure_deploy_lock.py",
            """#!/usr/bin/env python3
import os
import sys
if sys.argv[1:2] != ["run"]:
    raise SystemExit(91)
environment = os.environ.copy()
environment["PORTAL_DEPLOY_LOCK_INHERITED"] = "9"
os.execvpe(sys.argv[4], sys.argv[4:], environment)
""",
            mode=0o755,
        )
        self._write_source(
            "deploy/promote_release.sh",
            """#!/usr/bin/env bash
set -euo pipefail
release_dir="$1"
app_link="$2"
umask > "$FAKE_PROMOTION_UMASK"
mode="${FAKE_PROMOTION_MODE:-success}"
if [[ "$mode" == "block" || "$mode" == "block_failure" ]]; then
  : > "$FAKE_PROMOTION_STARTED"
  while [[ ! -e "$FAKE_PROMOTION_CONTINUE" ]]; do
    sleep 0.05
  done
fi
if [[ "$mode" == "failure" || "$mode" == "block_failure" ]]; then
  exit 23
fi
rm -f -- "$app_link"
ln -s "$release_dir" "$app_link"
""",
            mode=0o755,
        )
        self._write_candidate_evidence()
        self._prepare_transport_fixture()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def _write_source(self, relative_path: str, content: str, *, mode: int = 0o644) -> None:
        path = self.source.joinpath(*Path(relative_path).parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        path.chmod(mode)

    def _source_records(self) -> list[dict[str, object]]:
        records: list[dict[str, object]] = []
        for path in sorted(self.source.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            payload = path.read_bytes()
            records.append(
                {
                    "kind": "file",
                    "mode": stat.S_IMODE(path.stat().st_mode),
                    "path": path.relative_to(self.source).as_posix(),
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "size": len(payload),
                }
            )
        return records

    def _write_candidate_evidence(self) -> None:
        records = self._source_records()
        payload = "".join(
            json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
            for record in records
        )
        manifest = self.evidence / "source-manifest.jsonl"
        base_manifest = self.evidence / "base-source-manifest.jsonl"
        manifest.write_text(payload, encoding="utf-8")
        base_manifest.write_text(payload, encoding="utf-8")
        metadata = {
            "base_release_evidence": {
                "entries_file": base_manifest.name,
                "entry_count": len(records),
                "manifest_digest_sha256": hashlib.sha256(base_manifest.read_bytes()).hexdigest(),
                "release_id": "release-test",
            },
            "candidate_source": {
                "entries_digest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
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
            json.dumps(metadata, sort_keys=True), encoding="utf-8"
        )

    def _write_executable(self, path: Path, content: str) -> None:
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)

    def _prepare_transport_fixture(self) -> None:
        self.tool_root = self.temporary / "tool"
        tool_deploy = self.tool_root / "deploy"
        tool_deploy.mkdir(parents=True)
        for source in (VERIFY_SCRIPT, PUSH_SCRIPT, JOB_RUNNER):
            shutil.copy2(source, tool_deploy / source.name)
        subprocess.run(["git", "init", "-q"], cwd=self.tool_root, check=True)
        subprocess.run(["git", "add", "."], cwd=self.tool_root, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-qm",
                "persistent delivery fixture",
            ],
            cwd=self.tool_root,
            check=True,
        )

        self.remote_dir = self.temporary / "remote" / "app"
        self.release_root = Path(f"{self.remote_dir}.releases")
        self.base_release = self.release_root / "release-test"
        self.base_release.mkdir(parents=True)
        shutil.copytree(self.source, self.base_release, dirs_exist_ok=True)
        (self.base_release / ".venv" / "bin").mkdir(parents=True)
        self._write_executable(
            self.base_release / ".venv" / "bin" / "python",
            "#!/usr/bin/env bash\nexit 0\n",
        )
        cache = self.base_release / "portal_tools" / "__pycache__"
        cache.mkdir(parents=True)
        (cache / "module.cpython-312.pyc").write_bytes(b"cache\n")
        self.remote_dir.parent.mkdir(parents=True, exist_ok=True)
        self.remote_dir.symlink_to(self.base_release)

        self.fake_bin = self.temporary / "fake-bin"
        self.fake_bin.mkdir()
        self.state_dir = self.temporary / "systemd-state"
        self.state_dir.mkdir()
        self.promotion_started = self.temporary / "promotion-started"
        self.promotion_continue = self.temporary / "promotion-continue"
        self.promotion_umask = self.temporary / "promotion-umask"
        self.disconnect_marker = self.temporary / "ssh-disconnected"

        self._write_executable(
            self.fake_bin / "readlink",
            """#!/usr/bin/env python3
import sys
from pathlib import Path
if sys.argv[1:2] != ["-f"] or len(sys.argv) != 3:
    raise SystemExit(64)
path = Path(sys.argv[2])
if not path.exists() and not path.is_symlink():
    raise SystemExit(1)
print(path.resolve())
""",
        )
        self._write_executable(
            self.fake_bin / "stat",
            """#!/usr/bin/env python3
import os
import stat
import sys
if len(sys.argv) != 4 or sys.argv[1] != "-c":
    raise SystemExit(64)
metadata = os.lstat(sys.argv[3])
if sys.argv[2] == "%u":
    print(metadata.st_uid)
elif sys.argv[2] == "%a":
    print(format(stat.S_IMODE(metadata.st_mode), "o"))
else:
    raise SystemExit(64)
""",
        )
        self._write_executable(
            self.fake_bin / "sha256sum",
            """#!/usr/bin/env python3
import hashlib
import sys
from pathlib import Path
for raw_path in sys.argv[1:]:
    path = Path(raw_path)
    print(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {raw_path}")
""",
        )
        worker = self.fake_bin / "fake-systemd-worker"
        self._write_executable(
            worker,
            """#!/usr/bin/env python3
import subprocess
import sys
from pathlib import Path
state_file = Path(sys.argv[1])
completed = subprocess.run(sys.argv[2:])
state_file.write_text("inactive" if completed.returncode == 0 else "failed", encoding="utf-8")
""",
        )
        self._write_executable(
            self.fake_bin / "systemd-run",
            """#!/usr/bin/env python3
import os
import subprocess
import sys
from pathlib import Path
if "--help" in sys.argv[1:]:
    print("--collect")
    raise SystemExit(0)
if os.environ.get("FAKE_SYSTEMD_LAUNCH_FAILURE") == "1":
    raise SystemExit(73)
arguments = sys.argv[1:]
unit = next(item.split("=", 1)[1] for item in arguments if item.startswith("--unit="))
command = arguments[arguments.index("--") + 1:]
state_file = Path(os.environ["FAKE_SYSTEMD_STATE_DIR"]) / unit
if os.environ.get("FAKE_SYSTEMD_NO_RESULT") == "1":
    state_file.write_text("inactive", encoding="utf-8")
    raise SystemExit(0)
stale_target = os.environ.get("FAKE_STALE_TARGET")
if stale_target:
    app_link = Path(os.environ["FAKE_APP_LINK"])
    app_link.unlink()
    app_link.symlink_to(Path(stale_target))
state_file.write_text("active", encoding="utf-8")
subprocess.Popen(
    [os.environ["FAKE_SYSTEMD_WORKER"], str(state_file), *command],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
    close_fds=True,
)
""",
        )
        self._write_executable(
            self.fake_bin / "systemctl",
            """#!/usr/bin/env python3
import os
import sys
import time
from pathlib import Path
arguments = sys.argv[1:]
state_dir = Path(os.environ["FAKE_SYSTEMD_STATE_DIR"])
if arguments[:1] == ["is-active"]:
    name = arguments[-1]
    if name.startswith("local-tools-portal-candidate-"):
        state_file = state_dir / name
        state = state_file.read_text(encoding="utf-8") if state_file.exists() else "inactive"
        raise SystemExit(0 if state in {"active", "activating"} else 3)
    raise SystemExit(3 if os.environ.get("FAKE_SERVICE_INACTIVE") == "1" else 0)
if arguments[:1] == ["show"]:
    name = arguments[1]
    state_file = state_dir / name
    state = state_file.read_text(encoding="utf-8") if state_file.exists() else "inactive"
    property_name = next(
        (item.split("=", 1)[1] for item in arguments if item.startswith("--property=")), ""
    )
    if property_name == "LoadState":
        print("loaded" if state_file.exists() else "not-found")
    elif property_name == "ActiveState":
        if os.environ.get("FAKE_FINISH_DURING_STATE_READ") == "1" and state == "active":
            Path(os.environ["FAKE_PROMOTION_CONTINUE"]).touch()
            deadline = time.monotonic() + 5
            while state == "active" and time.monotonic() < deadline:
                time.sleep(0.01)
                state = state_file.read_text(encoding="utf-8")
            if state == "active":
                raise SystemExit(92)
        print(state)
    else:
        raise SystemExit(64)
    raise SystemExit(0)
raise SystemExit(64)
""",
        )
        self._write_executable(
            self.fake_bin / "ssh",
            """#!/usr/bin/env python3
import os
import subprocess
import sys
from pathlib import Path
arguments = sys.argv[1:]
command = arguments[-1]
payload = sys.stdin.buffer.read()
completed = subprocess.run(
    ["/bin/bash", "-c", command], input=payload, capture_output=True
)
sys.stdout.buffer.write(completed.stdout)
sys.stderr.buffer.write(completed.stderr)
if (
    os.environ.get("FAKE_SSH_DISCONNECT_ON_LAUNCH") == "1"
    and b"systemd-run --quiet" in payload
):
    marker = Path(os.environ["FAKE_DISCONNECT_MARKER"])
    if not marker.exists():
        marker.write_text("disconnected", encoding="utf-8")
        raise SystemExit(255)
raise SystemExit(completed.returncode)
""",
        )
        self._write_executable(
            self.fake_bin / "rsync",
            """#!/usr/bin/env python3
import os
import shutil
import sys
from pathlib import Path
arguments = sys.argv[1:]
files_from = next(
    (item.split("=", 1)[1] for item in arguments if item.startswith("--files-from=")), None
)
source = Path(arguments[-2])
destination = Path(arguments[-1].split(":", 1)[1])
failure_pattern = os.environ.get("FAKE_RSYNC_FAILURE_PATTERN", "")
if failure_pattern and failure_pattern in str(destination):
    raise SystemExit(88)
if files_from is None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)
else:
    for raw_path in Path(files_from).read_bytes().split(b"\\0"):
        if not raw_path:
            continue
        relative = os.fsdecode(raw_path)
        copied = destination / relative
        copied.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / relative, copied)
""",
        )

        self.environment = os.environ.copy()
        self.environment.update(
            {
                "PATH": f"{self.fake_bin}:{self.environment['PATH']}",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PORTAL_CANDIDATE_RELEASE_ID": RELEASE_ID,
                "PORTAL_CANDIDATE_JOB_TIMEOUT_SECONDS": "600",
                "PORTAL_CANDIDATE_WAIT_TIMEOUT_SECONDS": "10",
                "PORTAL_CANDIDATE_RECONNECT_TIMEOUT_SECONDS": "2",
                "PORTAL_CANDIDATE_POLL_SECONDS": "0.05",
                "SERVICE_NAME": "portal-test",
                "FAKE_SYSTEMD_STATE_DIR": os.fspath(self.state_dir),
                "FAKE_SYSTEMD_WORKER": os.fspath(worker),
                "FAKE_APP_LINK": os.fspath(self.remote_dir),
                "FAKE_PROMOTION_STARTED": os.fspath(self.promotion_started),
                "FAKE_PROMOTION_CONTINUE": os.fspath(self.promotion_continue),
                "FAKE_PROMOTION_UMASK": os.fspath(self.promotion_umask),
                "FAKE_DISCONNECT_MARKER": os.fspath(self.disconnect_marker),
            }
        )
        self.environment.pop("PORTAL_SSH_KEY", None)

    @property
    def release_dir(self) -> Path:
        return self.release_root / RELEASE_ID

    @property
    def job_dir(self) -> Path:
        return self.release_root / ".candidate-jobs" / RELEASE_ID

    def _run_push(
        self,
        *,
        status: bool = False,
        environment: dict[str, str] | None = None,
        timeout: float = 20,
    ) -> subprocess.CompletedProcess[str]:
        arguments = [os.fspath(self.tool_root / "deploy" / PUSH_SCRIPT.name)]
        if status:
            arguments.extend(["--status", RELEASE_ID])
        else:
            arguments.append(os.fspath(self.candidate))
        arguments.extend(["tester@example.invalid", os.fspath(self.remote_dir)])
        return subprocess.run(
            arguments,
            text=True,
            errors="replace",
            capture_output=True,
            env=environment or self.environment,
            check=False,
            timeout=timeout,
        )

    def test_success_rechecks_current_and_service_then_cleans_sidecars(self) -> None:
        completed = self._run_push()

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("candidate_job_state=succeeded", completed.stdout)
        self.assertEqual(self.promotion_umask.read_text(encoding="utf-8").strip(), "0022")
        self.assertEqual(self.remote_dir.resolve(), self.release_dir)
        self.assertFalse(self.job_dir.exists())
        expected_paths = {
            path.relative_to(self.source).as_posix()
            for path in self.source.rglob("*")
            if path.is_file()
        }
        delivered_paths = {
            path.relative_to(self.release_dir).as_posix()
            for path in self.release_dir.rglob("*")
            if path.is_file()
        }
        self.assertEqual(delivered_paths, expected_paths)

    def test_launch_ssh_disconnect_does_not_cancel_or_clean_running_job(self) -> None:
        environment = self.environment.copy()
        environment["FAKE_SSH_DISCONNECT_ON_LAUNCH"] = "1"

        completed = self._run_push(environment=environment)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(self.disconnect_marker.exists())
        self.assertIn("远端启动连接返回 255", completed.stderr)
        self.assertEqual(self.remote_dir.resolve(), self.release_dir)
        self.assertFalse(self.job_dir.exists())

    def test_running_job_is_preserved_and_status_resume_finishes_cleanup(self) -> None:
        environment = self.environment.copy()
        environment["FAKE_PROMOTION_MODE"] = "block"
        environment["PORTAL_CANDIDATE_WAIT_TIMEOUT_SECONDS"] = "1"

        first = self._run_push(environment=environment)

        self.assertEqual(first.returncode, 75, first.stderr)
        start_deadline = time.monotonic() + 5
        while not self.promotion_started.exists() and time.monotonic() < start_deadline:
            time.sleep(0.05)
        self.assertTrue(self.promotion_started.exists())
        self.assertEqual(self.remote_dir.resolve(), self.base_release)
        self.assertTrue(self.release_dir.is_dir())
        self.assertTrue(self.job_dir.is_dir())
        status = self._run_push(status=True, environment=environment)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertRegex(status.stdout, r"candidate_job_state=(queued|running)")

        self.promotion_continue.touch()
        final = None
        for _ in range(60):
            final = self._run_push(status=True, environment=environment)
            if final.returncode == 0 and "candidate_job_state=succeeded" in final.stdout:
                break
            time.sleep(0.05)
        assert final is not None
        self.assertEqual(final.returncode, 0, final.stderr)
        self.assertIn("candidate_job_state=succeeded", final.stdout)
        self.assertEqual(self.remote_dir.resolve(), self.release_dir)
        self.assertFalse(self.job_dir.exists())

    def _query_while_promotion_finishes(self, *, failure: bool) -> subprocess.CompletedProcess[str]:
        environment = self.environment.copy()
        environment["FAKE_PROMOTION_MODE"] = "block_failure" if failure else "block"
        environment["PORTAL_CANDIDATE_WAIT_TIMEOUT_SECONDS"] = "1"
        first = self._run_push(environment=environment)
        self.assertEqual(first.returncode, 75, first.stderr)
        start_deadline = time.monotonic() + 5
        while not self.promotion_started.exists() and time.monotonic() < start_deadline:
            time.sleep(0.05)
        self.assertTrue(self.promotion_started.exists())
        self.assertFalse((self.job_dir / "result").exists())
        environment["FAKE_FINISH_DURING_STATE_READ"] = "1"
        return self._run_push(status=True, environment=environment)

    def test_success_result_written_during_unit_query_is_read_before_classifying(self) -> None:
        completed = self._query_while_promotion_finishes(failure=False)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("candidate_job_state=succeeded", completed.stdout)
        self.assertEqual(self.remote_dir.resolve(), self.release_dir)
        self.assertFalse(self.job_dir.exists())

    def test_failure_result_written_during_unit_query_keeps_actual_failure_reason(self) -> None:
        completed = self._query_while_promotion_finishes(failure=True)

        self.assertEqual(completed.returncode, 1, completed.stderr)
        self.assertIn("reason=promotion_failed", completed.stderr)
        self.assertNotIn("without_result", completed.stderr)
        self.assertEqual(self.remote_dir.resolve(), self.base_release)
        self.assertTrue((self.job_dir / "result").is_file())

    def test_promotion_failure_preserves_old_current_and_restricted_diagnostics(self) -> None:
        environment = self.environment.copy()
        environment["FAKE_PROMOTION_MODE"] = "failure"

        completed = self._run_push(environment=environment)

        self.assertEqual(completed.returncode, 1)
        self.assertIn("reason=promotion_failed", completed.stderr)
        self.assertIn("old_current_and_service_verified=1", completed.stderr)
        self.assertEqual(self.promotion_umask.read_text(encoding="utf-8").strip(), "0022")
        self.assertEqual(self.remote_dir.resolve(), self.base_release)
        self.assertTrue(self.release_dir.is_dir())
        self.assertTrue(self.job_dir.is_dir())
        for name in ("status", "result", "job.log"):
            sidecar = self.job_dir / name
            self.assertTrue(sidecar.is_file())
            self.assertEqual(stat.S_IMODE(sidecar.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.job_dir.stat().st_mode), 0o700)

    def test_base_stale_never_promotes_and_removes_only_unused_staging(self) -> None:
        newer_release = self.release_root / "newer-release"
        newer_release.mkdir()
        environment = self.environment.copy()
        environment["FAKE_STALE_TARGET"] = os.fspath(newer_release)

        completed = self._run_push(environment=environment)

        self.assertEqual(completed.returncode, 1)
        self.assertIn("reason=base_stale", completed.stderr)
        self.assertIn("old_current_and_service_verified=1", completed.stderr)
        self.assertEqual(self.remote_dir.resolve(), newer_release)
        self.assertFalse(self.release_dir.exists())
        self.assertTrue(self.job_dir.is_dir())

    def test_prelaunch_transfer_failure_cleans_exact_unused_paths(self) -> None:
        environment = self.environment.copy()
        environment["FAKE_RSYNC_FAILURE_PATTERN"] = "source-manifest.jsonl"

        completed = self._run_push(environment=environment)

        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(self.remote_dir.resolve(), self.base_release)
        self.assertFalse(self.release_dir.exists())
        self.assertFalse(self.job_dir.exists())
        self.assertTrue(self.base_release.is_dir())

    def test_existing_release_id_is_preserved_when_prepare_fails(self) -> None:
        self.release_dir.mkdir()
        retained = self.release_dir / "existing-artifact"
        retained.write_text("retain", encoding="utf-8")

        completed = self._run_push()

        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(retained.read_text(encoding="utf-8"), "retain")
        self.assertEqual(self.remote_dir.resolve(), self.base_release)

    def test_systemd_launch_failure_has_reconnectable_failure_record(self) -> None:
        environment = self.environment.copy()
        environment["FAKE_SYSTEMD_LAUNCH_FAILURE"] = "1"

        completed = self._run_push(environment=environment)

        self.assertEqual(completed.returncode, 1, completed.stderr)
        self.assertIn("reason=launch_failed", completed.stderr)
        self.assertTrue((self.job_dir / "result").is_file())
        self.assertEqual(self.remote_dir.resolve(), self.base_release)
        rechecked = self._run_push(status=True, environment=environment)
        self.assertEqual(rechecked.returncode, 1)
        self.assertIn("reason=launch_failed", rechecked.stderr)

    def test_exited_unit_without_result_is_not_reported_as_running(self) -> None:
        environment = self.environment.copy()
        environment["FAKE_SYSTEMD_NO_RESULT"] = "1"

        completed = self._run_push(environment=environment)

        self.assertEqual(completed.returncode, 1, completed.stderr)
        self.assertIn("reason=unit_exited_without_result", completed.stderr)
        self.assertTrue(self.job_dir.is_dir())
        self.assertTrue(self.release_dir.is_dir())
        self.assertEqual(self.remote_dir.resolve(), self.base_release)

    def test_unexpected_sidecar_blocks_success_cleanup_without_deleting_evidence(self) -> None:
        environment = self.environment.copy()
        environment["FAKE_PROMOTION_MODE"] = "block"
        environment["PORTAL_CANDIDATE_WAIT_TIMEOUT_SECONDS"] = "1"
        first = self._run_push(environment=environment)
        self.assertEqual(first.returncode, 75, first.stderr)
        unexpected = self.job_dir / "unexpected"
        unexpected.write_text("retain", encoding="utf-8")
        unexpected.chmod(0o600)
        self.promotion_continue.touch()

        final = None
        for _ in range(60):
            final = self._run_push(status=True, environment=environment)
            if final.returncode != 0 and "sidecar 安全清理失败" in final.stderr:
                break
            time.sleep(0.05)
        assert final is not None
        self.assertEqual(final.returncode, 1)
        self.assertIn("sidecar 安全清理失败", final.stderr)
        self.assertEqual(self.remote_dir.resolve(), self.release_dir)
        self.assertTrue(unexpected.is_file())
        self.assertTrue((self.job_dir / "result").is_file())


if __name__ == "__main__":
    unittest.main()
