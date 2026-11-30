from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "deploy/run_candidate_release_job.sh"
PUBLISHER = ROOT / "deploy/push_candidate_release.sh"
BASE_ID = "20260901090000-1"
RELEASE_ID = "20260928120000-1"


def runner_arguments(root: Path, base_id: str = BASE_ID) -> list[str]:
    app = root / "app"
    releases = root / "app.releases"
    job = releases / ".candidate-jobs" / RELEASE_ID
    release = releases / RELEASE_ID
    service = "portal-retention-test"
    return [
        str(job), str(release), str(job / "source-manifest.jsonl"), str(app),
        base_id, str(job / "base-source-manifest.jsonl"), "0" * 64, "0" * 64,
        str(job / "verify_release_candidate.py"), str(release / "deploy/promote_release.sh"),
        service, str(root / "service.env"), RELEASE_ID, "http://127.0.0.1:8765/health",
        "__AUTO__", f"/run/lock/{service}.deploy.lock",
        f"local-tools-portal-candidate-{RELEASE_ID}.service",
    ]


class CandidateRetentionProtocolTests(unittest.TestCase):
    def test_launcher_and_hash_bound_runner_use_base_id_without_old_absolute_argv(self):
        publisher = PUBLISHER.read_text()
        runner = RUNNER.read_text()
        launch = next(line for line in publisher.splitlines() if "<<'REMOTE_LAUNCH'" in line)
        self.assertNotIn("'$EXPECTED_CURRENT'", launch)
        self.assertEqual(launch.count("'$EXPECTED_BASE_RELEASE_ID'"), 2)
        self.assertIn('BASE_RELEASE_ID="$5"', runner)
        self.assertIn('EXPECTED_CURRENT="$RELEASE_ROOT/$BASE_RELEASE_ID"', runner)
        # Launcher and protocol are delivered together; a frozen in-flight job
        # keeps its own sidecar and --status does not start it with new arguments.
        self.assertIn('"$JOB_RUNNER:$REMOTE_JOB_RUNNER"', publisher)
        self.assertIn('"$(sha256sum "$runner" | awk \'{print $1}\')" = "$runner_sha"', publisher)
        self.assertLess(publisher.index("<<'REMOTE_BIND_SIDECARS'"), publisher.index("<<'REMOTE_LAUNCH'"))
        self.assertIn('-- /bin/bash "$runner" "$job_dir" "${runner_arguments[@]}"', publisher)

    def test_legacy_absolute_path_and_unsafe_base_ids_are_refused_before_job_writes(self):
        with tempfile.TemporaryDirectory(prefix="retention-protocol-") as temporary:
            root = Path(temporary).resolve()
            for base_id in (str(root / "app.releases" / BASE_ID), "../old", "nested/old", "", ".."):
                with self.subTest(base_id=base_id):
                    completed = subprocess.run(
                        ["/bin/bash", str(RUNNER), *runner_arguments(root, base_id)],
                        text=True, capture_output=True, timeout=10,
                    )
                    self.assertEqual(completed.returncode, 64, completed.stderr)
                    self.assertIn("contract refused", completed.stderr)
                    self.assertFalse((root / "app.releases").exists())


@unittest.skipUnless(sys.platform.startswith("linux") and Path("/proc/self").is_dir(),
                     "真实 /proc 发布父进程与占用回归需要 Linux；服务器完整预检必须执行")
class CandidateRetentionLifecycleTests(unittest.TestCase):
    """Real runner, lock, verifier, process tree and retention on disposable files.

    Only service health/cutover is a fixture. /proc enumeration is scoped to the
    real fixture processes so an unprivileged preflight never reads unrelated
    users' processes. No reference detector or cleanup decision is mocked.
    """

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="retention-lifecycle-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.app = self.root / "app"
        self.releases = self.root / "app.releases"
        self.base = self.releases / BASE_ID
        self.release = self.releases / RELEASE_ID
        self.job = self.releases / ".candidate-jobs" / RELEASE_ID
        self.job.mkdir(parents=True, mode=0o700)
        self.job.chmod(0o700)
        (self.base / "deploy").mkdir(parents=True)
        (self.release / "deploy").mkdir(parents=True)
        self.app.symlink_to(self.base)
        (self.root / "archives").mkdir()
        (self.root / "locks").mkdir(mode=0o700)
        (self.root / "service.env").write_text("# isolated test only\n")
        (self.base / "payload").write_bytes(b"old version payload\n")
        self.environment = os.environ.copy()
        self.environment.update({
            "RETENTION_TEST_ROOT": str(self.root),
            "RETENTION_TEST_SOURCE": str(ROOT),
            "RETENTION_TEST_PYTHON": sys.executable,
            "RETENTION_TEST_LOCK": str(self.root / "locks/deploy.lock"),
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        self.write(fake_bin / "systemctl", "#!/bin/sh\n[ \"$1\" = is-active ]\n", 0o755)
        self.environment["PATH"] = str(fake_bin) + os.pathsep + self.environment.get("PATH", "")
        self.write(self.base / "deploy/secure_deploy_lock.py", """
            import os, sys
            sys.path.insert(0, os.environ['RETENTION_TEST_SOURCE'])
            from deploy.secure_deploy_lock import main
            # Preserve the real lock/open/exec behavior in a private test lock.
            sys.argv[2] = os.environ['RETENTION_TEST_LOCK']
            raise SystemExit(main())
        """)
        self.write(self.job / "verify_release_candidate.py", """
            import json, os, sys
            from pathlib import Path
            sys.path.insert(0, os.environ['RETENTION_TEST_SOURCE'])
            from deploy.secure_deploy_lock import _validate_inherited
            from deploy.verify_release_candidate import main
            _validate_inherited(os.environ['RETENTION_TEST_LOCK'], 9)
            with (Path(os.environ['RETENTION_TEST_ROOT']) / 'verification.jsonl').open('a') as handle:
                handle.write(json.dumps({'source': sys.argv[sys.argv.index('--source-dir') + 1],
                                         'lock_validated': True}) + '\\n')
            raise SystemExit(main())
        """, 0o600)
        shutil.copyfile(RUNNER, self.job / RUNNER.name)
        (self.job / RUNNER.name).chmod(0o600)
        self.write(self.release / "deploy/promote_release.sh", """
            #!/bin/bash
            set -euo pipefail
            exec "$RETENTION_TEST_PYTHON" -B "$1/deploy/promotion_fixture.py" "$@"
        """, 0o755)
        self.write(self.release / "deploy/promotion_fixture.py", """
            import datetime, json, os, sys
            from pathlib import Path
            sys.path.insert(0, os.environ['RETENTION_TEST_SOURCE'])
            from deploy import archive_system_data as retention
            from deploy.secure_deploy_lock import _validate_inherited
            _validate_inherited(os.environ['RETENTION_TEST_LOCK'], 9)
            root = Path(os.environ['RETENTION_TEST_ROOT'])
            release, app = Path(sys.argv[1]), Path(sys.argv[2])
            old = app.resolve(strict=True)
            parent = Path('/proc') / str(os.getppid())
            parent_argv = (parent / 'cmdline').read_bytes().split(b'\\0')
            assert os.fsencode(root / 'app.releases/.candidate-jobs' / release.name / 'run_candidate_release_job.sh') in parent_argv
            probe = {'parent_pid': os.getppid(),
                     'parent_has_old_absolute_path': any(os.fsencode(old) in arg for arg in parent_argv),
                     'parent_has_base_id': os.fsencode(old.name) in parent_argv}
            swap = root / 'app.swap'
            swap.symlink_to(release)
            swap.replace(app)
            plan = retention.retention_plan(release.parent, release, root / 'archives',
                now=datetime.datetime(2026, 9, 28, 12, tzinfo=retention.SERVER_TIMEZONE))
            probe['old_is_obsolete'] = str(old) in plan['delete_release_dirs']
            assert probe['old_is_obsolete']
            processes = [parent]
            holder = os.environ.get('RETENTION_TEST_HOLDER_PID')
            if holder:
                processes.append(Path('/proc') / holder)
            class FixtureProc:
                def iterdir(self):
                    return iter(processes)
            real_path = retention.Path
            retention.Path = lambda value: FixtureProc() if value == '/proc' else real_path(value)
            print('release_promotion=OK', flush=True)
            try:
                retention.apply_plan(plan, app_link=app)
            except RuntimeError as exc:
                probe['retention_error'] = str(exc)
                print('storage_retention=FAILED', flush=True)
            else:
                probe['retention_error'] = None
            (root / 'lifecycle.json').write_text(json.dumps(probe))
        """)
        self.base_digest = self.manifest(self.base, self.job / "base-source-manifest.jsonl")
        self.candidate_digest = self.manifest(self.release, self.job / "source-manifest.jsonl")

    @staticmethod
    def write(path: Path, body: str, mode: int = 0o644):
        path.write_text(textwrap.dedent(body).lstrip())
        path.chmod(mode)

    @staticmethod
    def manifest(source: Path, destination: Path) -> str:
        records = []
        for path in sorted(source.rglob("*")):
            if path.is_file():
                data = path.read_bytes()
                records.append({"kind": "file", "mode": stat.S_IMODE(path.stat().st_mode),
                                "path": path.relative_to(source).as_posix(),
                                "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)})
        data = "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in records).encode()
        destination.write_bytes(data)
        destination.chmod(0o600)
        return hashlib.sha256(data).hexdigest()

    def run_job(self):
        arguments = runner_arguments(self.root)
        arguments[6:8] = [self.base_digest, self.candidate_digest]
        completed = subprocess.run(
            ["/bin/bash", str(self.job / RUNNER.name), *arguments], cwd=self.root,
            env=self.environment, text=True, capture_output=True, timeout=20,
        )
        log = (self.job / "job.log").read_text() if (self.job / "job.log").exists() else ""
        self.assertEqual(completed.returncode, 0, completed.stderr + log)
        result = dict(line.split("=", 1) for line in (self.job / "result").read_text().splitlines())
        self.assertEqual(result['state'], 'succeeded')
        self.assertEqual(result['base_release_id'], BASE_ID)
        self.assertEqual(result['current_state'], 'candidate')
        self.assertEqual(self.app.resolve(), self.release)
        checks = [json.loads(line) for line in (self.root / 'verification.jsonl').read_text().splitlines()]
        self.assertEqual(checks, [{'source': str(self.base), 'lock_validated': True},
                                  {'source': str(self.release), 'lock_validated': True}])
        probe = json.loads((self.root / 'lifecycle.json').read_text())
        self.assertFalse(probe['parent_has_old_absolute_path'])
        self.assertTrue(probe['parent_has_base_id'])
        self.assertTrue(probe['old_is_obsolete'])
        return probe, log

    def test_obsolete_base_is_cleaned_while_real_job_parent_is_alive(self):
        probe, log = self.run_job()
        self.assertIsNone(probe['retention_error'])
        self.assertIn('"deleted_release_dirs": 1', log)
        self.assertFalse(self.base.exists())

    def start_holder(self, mode: str):
        # Paths are sent over stdin except in the deliberate cmdline case.
        code = textwrap.dedent("""
            import ctypes, json, os, signal, sys
            mode = sys.argv[1]
            path = json.loads(sys.stdin.readline())
            if mode == 'cwd':
                os.chdir(path)
            elif mode == 'fd':
                descriptor = os.open(path + '/payload', os.O_RDONLY)
            elif mode == 'maps':
                descriptor = os.open(path + '/payload', os.O_RDONLY)
                libc = ctypes.CDLL(None, use_errno=True)
                libc.mmap.restype = ctypes.c_void_p
                address = libc.mmap(None, 4096, 1, 2, descriptor, 0)
                if address == ctypes.c_void_p(-1).value:
                    raise OSError(ctypes.get_errno(), 'fixture mmap failed')
                os.close(descriptor)
            print('ready', flush=True)
            signal.pause()
        """)
        arguments = [sys.executable, '-B', '-c', code, mode]
        if mode == 'cmdline':
            arguments.append(str(self.base))
        holder = subprocess.Popen(arguments, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, cwd=self.root)
        self.addCleanup(self.stop_holder, holder)
        holder.stdin.write(json.dumps(str(self.base)) + '\n')
        holder.stdin.flush()
        self.assertEqual(holder.stdout.readline().strip(), 'ready')
        self.environment['RETENTION_TEST_HOLDER_PID'] = str(holder.pid)
        return holder

    @staticmethod
    def stop_holder(holder):
        if holder.poll() is None:
            holder.terminate()
        holder.communicate(timeout=5)

    def assert_real_reference_blocks_cleanup(self, mode: str):
        holder = self.start_holder(mode)
        proc = Path('/proc') / str(holder.pid)
        if mode == 'cmdline':
            self.assertIn(os.fsencode(self.base), (proc / 'cmdline').read_bytes())
        else:
            self.assertNotIn(os.fsencode(self.base), (proc / 'cmdline').read_bytes())
        if mode == 'cwd':
            self.assertEqual((proc / 'cwd').resolve(), self.base)
        elif mode == 'fd':
            self.assertIn(str(self.base / 'payload'), [os.readlink(p) for p in (proc / 'fd').iterdir()])
        elif mode == 'maps':
            self.assertIn(os.fsencode(self.base / 'payload'), (proc / 'maps').read_bytes())
            self.assertNotIn(str(self.base / 'payload'), [os.readlink(p) for p in (proc / 'fd').iterdir()])
        probe, log = self.run_job()
        self.assertEqual(probe['retention_error'], f'cleanup candidate is in use: {BASE_ID}')
        self.assertIn('storage_retention=FAILED', log)
        self.assertTrue(self.base.is_dir())

    def test_real_old_cmdline_reference_still_blocks_cleanup(self):
        self.assert_real_reference_blocks_cleanup('cmdline')

    def test_real_old_cwd_reference_still_blocks_cleanup(self):
        self.assert_real_reference_blocks_cleanup('cwd')

    def test_real_old_fd_reference_still_blocks_cleanup(self):
        self.assert_real_reference_blocks_cleanup('fd')

    def test_real_old_mapped_file_without_open_fd_still_blocks_cleanup(self):
        self.assert_real_reference_blocks_cleanup('maps')


if __name__ == '__main__':
    unittest.main()
