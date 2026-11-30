from __future__ import annotations

import fcntl
import os
import pwd
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PROMOTION_SCRIPT = ROOT / "deploy" / "promote_release.sh"


class PromotionTransactionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.app = self.root / "app"
        self.release_root = self.root / "app.releases"
        self.release = self.release_root / "r1"
        self.fake_bin = self.root / "bin"
        self.lock_dir = self.root / "locks"
        self.runtime_dir = self.root / "runtime"
        self.event_log = self.root / "events.log"
        self.maintenance_marker = self.root / "maintenance.enabled"
        self.env_file = self.root / "service.env"
        self.runtime_dir.mkdir()
        self.wheelhouse_dir = self.runtime_dir / "cache" / "wheelhouse-python-3.11.16-v1"
        self.wheelhouse_dir.mkdir(parents=True)
        self.lock_dir.mkdir()
        self.env_file.write_text(
            "PORTAL_PUBLIC_BASE_URL=https://example.invalid\n"
            f"PORTAL_RUNTIME_DIR={self.runtime_dir}\n",
            encoding="utf-8",
        )
        self.fake_bin.mkdir()
        self._create_release_tree(self.app, marker="old")
        self._create_release_tree(self.release, marker="new")
        self._write_fake_commands()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    @staticmethod
    def _write_executable(path: Path, body: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")
        path.chmod(0o755)

    def _create_release_tree(self, root: Path, *, marker: str) -> None:
        (root / "deploy").mkdir(parents=True)
        (root / "marker.txt").write_text(marker, encoding="utf-8")
        (root / ".python-version").write_text("3.11.16\n", encoding="utf-8")
        (root / "requirements-tooling.txt").write_text(
            "pip==26.2.1 "
            "--hash=sha256:71138adf1f4ca900cdb7d289c21b7494329f2332b6d85f0e1c42108c0384ed3e\n",
            encoding="utf-8",
        )
        (root / "requirements-hashed.txt").write_text("packaging==26.2\n", encoding="utf-8")
        for name in (
            "check_changxiang_data_import_runtime.py",
            "health_gate.py",
            "http_smoke.py",
            "maintenance_smoke.py",
            "read_env_value.py",
            "validate_server_env.py",
        ):
            (root / "deploy" / name).write_text("# test fixture\n", encoding="utf-8")
        shutil.copyfile(
            ROOT / "deploy" / "secure_deploy_lock.py",
            root / "deploy" / "secure_deploy_lock.py",
        )
        (root / "deploy" / "secure_deploy_lock.py").chmod(0o644)
        self._write_executable(
            root / "deploy" / "maintenance_mode.sh",
            """
            #!/usr/bin/env bash
            set -euo pipefail
            action="${1:-}"
            [[ "${2:-}" == "--lock-fd" && "${3:-}" == "9" ]]
            [[ -e /dev/fd/9 ]]
            echo "maintenance:${action}" >> "$TEST_EVENT_LOG"
            case "$action" in
              install-page)
                if [[ "${FAIL_MAINTENANCE_INSTALL:-0}" == "1" ]]; then exit 51; fi
                ;;
              on)
                on_count=0
                if [[ -f "$TEST_MAINTENANCE_ON_COUNTER" ]]; then read -r on_count < "$TEST_MAINTENANCE_ON_COUNTER"; fi
                on_count=$((on_count + 1))
                printf '%s\n' "$on_count" > "$TEST_MAINTENANCE_ON_COUNTER"
                if [[ "${FAIL_MAINTENANCE_ON_BEFORE_MARKER_CALL:-0}" == "$on_count" ]]; then exit 52; fi
                : > "$TEST_MAINTENANCE_MARKER"
                if [[ "${FAIL_MAINTENANCE_ON:-0}" == "1" ]]; then exit 52; fi
                ;;
              off)
                if [[ "${FAIL_MAINTENANCE_OFF:-0}" == "1" ]]; then exit 53; fi
                rm -f "$TEST_MAINTENANCE_MARKER"
                ;;
              *) exit 64 ;;
            esac
            """,
        )
        self._write_executable(
            root / "deploy" / "run_server_preflight.sh",
            """
            #!/usr/bin/env bash
            echo "preflight-tests:${PORTAL_RUN_FULL_TESTS:-unset}" >> "$TEST_EVENT_LOG"
            if [[ "${FAIL_PREFLIGHT:-0}" == "1" ]]; then exit 41; fi
            exit 0
            """,
        )
        self._write_executable(
            root / ".venv" / "bin" / "python",
            """
            #!/usr/bin/env bash
            set -e
            if [[ "${1:-}" == *"check_changxiang_data_import_runtime.py" ]]; then
              echo "runtime-gate" >> "$TEST_EVENT_LOG"
              [[ "${FAIL_RUNTIME_ACCESS:-0}" != "1" ]]
              exit
            fi
            if [[ "${1:-}" == "-B" && "${2:-}" == *"reuse_release_environment.py" ]]; then
              echo "reuse-attempt" >> "$TEST_EVENT_LOG"
              if [[ "${REUSE_ENVIRONMENT:-0}" == "1" || "${REUSE_DIRTY_FAILURE:-0}" == "1" ]]; then
                target=""
                previous=""
                for argument in "$@"; do
                  [[ "$previous" != "--candidate" ]] || target="$argument"
                  previous="$argument"
                done
                mkdir -p "$target/.venv/bin"
                if [[ "${REUSE_DIRTY_FAILURE:-0}" == "1" ]]; then
                  touch "$target/.venv/partial-copy"
                  exit 1
                fi
                cp "$0" "$target/.venv/bin/python"
                exit 0
              fi
              exit 1
            fi
            if [[ "${1:-}" == *"runtime_versions.py" ]]; then
              echo "$0"
              exit 0
            fi
            if [[ "${1:-}" == "-m" && "${2:-}" == "venv" ]]; then
              target="${@: -1}"
              mkdir -p "$target/bin"
              cp "$0" "$target/bin/python"
              chmod +x "$target/bin/python"
              exit 0
            fi
            if [[ "${1:-}" == "-m" && "${2:-}" == "pip" ]]; then
              echo "pip:$*" >> "$TEST_EVENT_LOG"
              echo "pip_config:${PIP_CONFIG_FILE:-}" >> "$TEST_EVENT_LOG"
              if [[ "$*" == *"requirements-tooling.txt"* ]]; then
                if [[ "${FAIL_TOOLING_PIP:-0}" == "1" ]]; then exit 1; fi
              fi
              [[ "${FAIL_PIP:-0}" != "1" ]]
              exit
            fi
            if [[ "${1:-}" == *"read_env_value.py" ]]; then
              if [[ "${@: -1}" == "PORTAL_RUNTIME_DIR" ]]; then
                echo "$TEST_RUNTIME_DIR"
              else
                echo "https://example.invalid"
              fi
              exit 0
            fi
            if [[ "${1:-}" == *"health_gate.py" ]]; then
              resolved="$(readlink -f "$0")"
              if [[ "$resolved" == *"/r1/"* ]]; then
                echo "health:new" >> "$TEST_EVENT_LOG"
                if [[ "${FAIL_NEW_HEALTH:-0}" == "1" ]]; then exit 42; fi
              else
                echo "health:old" >> "$TEST_EVENT_LOG"
                if [[ "${FAIL_OLD_HEALTH:-0}" == "1" ]]; then exit 43; fi
              fi
              exit 0
            fi
            if [[ "${1:-}" == *"maintenance_smoke.py" ]]; then
              echo "maintenance-smoke" >> "$TEST_EVENT_LOG"
              smoke_count=0
              if [[ -f "$TEST_MAINTENANCE_SMOKE_COUNTER" ]]; then read -r smoke_count < "$TEST_MAINTENANCE_SMOKE_COUNTER"; fi
              smoke_count=$((smoke_count + 1))
              printf '%s\n' "$smoke_count" > "$TEST_MAINTENANCE_SMOKE_COUNTER"
              if [[ "${FAIL_MAINTENANCE_SMOKE:-0}" == "1" || "${FAIL_MAINTENANCE_SMOKE_CALL:-0}" == "$smoke_count" ]]; then exit 44; fi
              exit 0
            fi
            if [[ "${1:-}" == *"http_smoke.py" ]]; then
              resolved="$(readlink -f "$0")"
              release_kind="old"
              [[ "$resolved" == *"/r1/"* ]] && release_kind="new"
              base_url=""
              previous=""
              for argument in "$@"; do
                if [[ "$previous" == "--base-url" ]]; then base_url="$argument"; fi
                previous="$argument"
              done
              if [[ "$base_url" == "http://127.0.0.1:8765" ]]; then
                echo "http-smoke:internal:${release_kind}" >> "$TEST_EVENT_LOG"
                if [[ "${FAIL_INTERNAL_SMOKE:-0}" == "1" ]]; then exit 45; fi
              else
                echo "http-smoke:public:${release_kind}" >> "$TEST_EVENT_LOG"
                if [[ "$release_kind" == "new" ]]; then
                  if [[ "${FAIL_NEW_PUBLIC_SMOKE:-${FAIL_PUBLIC_SMOKE:-0}}" == "1" ]]; then exit 46; fi
                else
                  if [[ "${FAIL_OLD_PUBLIC_SMOKE:-${FAIL_PUBLIC_SMOKE:-0}}" == "1" ]]; then exit 47; fi
                fi
              fi
              exit
            fi
            exit 0
            """,
        )

    def _write_fake_commands(self) -> None:
        self._write_executable(
            self.fake_bin / "flock",
            """
            #!/usr/bin/env bash
            [[ "${FAIL_FLOCK:-0}" != "1" ]]
            """,
        )
        self._write_executable(
            self.fake_bin / "systemctl",
            """
            #!/usr/bin/env bash
            echo "systemctl:${1:-}" >> "$TEST_EVENT_LOG"
            case "${1:-}" in
              is-active) exit 0 ;;
              show) echo "$TEST_SERVICE_USER" ;;
              stop) [[ "${FAIL_STOP:-0}" != "1" ]] ;;
              restart) [[ "${FAIL_RESTART:-0}" != "1" ]] ;;
              *) exit 0 ;;
            esac
            """,
        )
        self._write_executable(
            self.fake_bin / "mv",
            """
            #!/usr/bin/env bash
            if [[ "${1:-}" == "-Tf" ]]; then
              switch_count=0
              if [[ -f "$TEST_LINK_SWITCH_COUNTER" ]]; then read -r switch_count < "$TEST_LINK_SWITCH_COUNTER"; fi
              switch_count=$((switch_count + 1))
              printf '%s\n' "$switch_count" > "$TEST_LINK_SWITCH_COUNTER"
              if [[ "${FAIL_LINK_SWITCH:-0}" == "1" ]]; then exit 43; fi
              if [[ "${FAIL_LINK_SWITCH_CALL:-0}" == "$switch_count" ]]; then exit 43; fi
              shift
              source_path="$1"
              destination_path="$2"
              rm -f "$destination_path"
              exec /bin/mv -f "$source_path" "$destination_path"
            fi
            exec /bin/mv "$@"
            """,
        )

    def _run(
        self,
        *,
        service_name: str = "portal-test",
        **overrides: str,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.update(
            {
                "PATH": f"{self.fake_bin}:/usr/bin:/bin",
                "PORTAL_DEPLOY_LOCK_DIR": str(self.lock_dir),
                "TEST_EVENT_LOG": str(self.event_log),
                "TEST_MAINTENANCE_MARKER": str(self.maintenance_marker),
                "TEST_MAINTENANCE_ON_COUNTER": str(self.root / "maintenance-on.count"),
                "TEST_MAINTENANCE_SMOKE_COUNTER": str(self.root / "maintenance-smoke.count"),
                "TEST_LINK_SWITCH_COUNTER": str(self.root / "link-switch.count"),
                "TEST_RUNTIME_DIR": str(self.runtime_dir),
                "TEST_SERVICE_USER": pwd.getpwuid(os.geteuid()).pw_name,
                **overrides,
            }
        )
        return subprocess.run(
            [
                str(PROMOTION_SCRIPT),
                str(self.release),
                str(self.app),
                service_name,
                str(self.env_file),
                "r1",
                "http://127.0.0.1:8765/health",
                "__AUTO__",
            ],
            text=True,
            capture_output=True,
            env=env,
            check=False,
        )

    def test_success_migrates_directory_to_fixed_release_and_keeps_legacy(self) -> None:
        completed = self._run()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(self.app.is_symlink())
        self.assertEqual(self.app.resolve(), self.release.resolve())
        self.assertEqual((self.app / "marker.txt").read_text(encoding="utf-8"), "new")
        self.assertEqual(
            (self.release_root / "legacy-r1" / "marker.txt").read_text(encoding="utf-8"),
            "old",
        )
        self.assertIn("release_promotion=OK", completed.stdout)
        self.assertFalse(self.maintenance_marker.exists())
        events = self.event_log.read_text(encoding="utf-8").splitlines()
        expected_order = (
            "preflight-tests:1",
            "maintenance:install-page",
            "maintenance:on",
            "maintenance-smoke",
            "systemctl:stop",
            "systemctl:restart",
            "health:new",
            "http-smoke:internal:new",
            "maintenance:off",
            "http-smoke:public:new",
        )
        positions = [events.index(event) for event in expected_order]
        self.assertEqual(positions, sorted(positions), events)
        tooling_pip = next(
            index
            for index, event in enumerate(events)
            if event.startswith("pip:") and "requirements-tooling.txt" in event
        )
        runtime_pip = next(
            index
            for index, event in enumerate(events)
            if event.startswith("pip:") and "requirements-hashed.txt" in event
        )
        self.assertLess(tooling_pip, runtime_pip)
        self.assertGreaterEqual(events.count("pip_config:/dev/null"), 2)

    def test_compatible_environment_skips_both_installations(self) -> None:
        completed = self._run(REUSE_ENVIRONMENT="1")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        events = self.event_log.read_text().splitlines()
        self.assertIn("reuse-attempt", events)
        self.assertFalse(any(event.startswith("pip:") for event in events))
        self.assertIn("health:new", events)
        self.assertEqual(self.app.resolve(), self.release)

    def test_failed_reuse_does_not_leave_partial_packages_in_fresh_environment(self) -> None:
        completed = self._run(REUSE_DIRTY_FAILURE="1")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertFalse((self.release / ".venv/partial-copy").exists())
        events = self.event_log.read_text().splitlines()
        self.assertEqual(len([line for line in events if line.startswith("pip:")]), 2)
        self.assertEqual(self.app.resolve(), self.release)

    def test_new_environment_uses_cache_and_hash_checks(self) -> None:
        completed = self._run()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        installs = [line for line in self.event_log.read_text().splitlines() if line.startswith("pip:")]
        self.assertEqual(len(installs), 2)
        for line in installs:
            self.assertIn("--cache-dir", line)
            self.assertIn("--require-hashes", line)
            self.assertIn("--no-index", line)
            self.assertIn("--find-links", line)
            self.assertIn(str(self.wheelhouse_dir), line)
            self.assertNotIn("--index-url", line)
            self.assertNotIn("--no-cache-dir", line)

    def test_missing_wheelhouse_fails_before_install_or_cutover(self) -> None:
        self.wheelhouse_dir.rmdir()

        completed = self._run()

        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("Verified Python wheelhouse is unavailable", completed.stderr)
        self.assertFalse(self.app.is_symlink())
        self.assertEqual((self.app / "marker.txt").read_text(), "old")
        events = self.event_log.read_text().splitlines()
        self.assertFalse(any(event.startswith("pip:") for event in events))
        self.assertNotIn("systemctl:stop", events)

    def test_symlink_wheelhouse_fails_before_install_or_cutover(self) -> None:
        actual_wheelhouse = self.runtime_dir / "actual-wheelhouse"
        actual_wheelhouse.mkdir()
        self.wheelhouse_dir.rmdir()
        self.wheelhouse_dir.symlink_to(actual_wheelhouse, target_is_directory=True)

        completed = self._run()

        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("Verified Python wheelhouse is unavailable", completed.stderr)
        events = self.event_log.read_text().splitlines()
        self.assertFalse(any(event.startswith("pip:") for event in events))
        self.assertNotIn("systemctl:stop", events)

    def test_invalid_python_pin_fails_before_install_or_cutover(self) -> None:
        (self.release / ".python-version").write_text("../other-runtime\n")

        completed = self._run()

        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("Python runtime pin is invalid", completed.stderr)
        events = self.event_log.read_text().splitlines()
        self.assertFalse(any(event.startswith("pip:") for event in events))
        self.assertNotIn("systemctl:stop", events)

    def test_tooling_pip_failure_never_stops_or_switches_live_release(self) -> None:
        completed = self._run(FAIL_TOOLING_PIP="1")

        self.assertNotEqual(completed.returncode, 0)
        self.assertFalse(self.app.is_symlink())
        self.assertEqual((self.app / "marker.txt").read_text(encoding="utf-8"), "old")
        self.assertFalse(self.release.exists())
        events = self.event_log.read_text(encoding="utf-8").splitlines()
        self.assertTrue(
            any(
                event.startswith("pip:") and "requirements-tooling.txt" in event
                for event in events
            )
        )
        self.assertNotIn("systemctl:stop", events)
        self.assertNotIn("systemctl:restart", events)

    def test_success_atomically_switches_existing_release_symlink(self) -> None:
        previous_release = self.release_root / "r0"
        self._create_release_tree(previous_release, marker="old-symlink-release")
        shutil.rmtree(self.app)
        self.app.symlink_to(previous_release)

        completed = self._run()

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(self.app.is_symlink())
        self.assertEqual(self.app.resolve(), self.release.resolve())
        self.assertEqual((self.app / "marker.txt").read_text(encoding="utf-8"), "new")
        self.assertEqual(
            (previous_release / "marker.txt").read_text(encoding="utf-8"),
            "old-symlink-release",
        )
        self.assertIn(f"previous={previous_release.resolve()}", completed.stdout)

    def test_preflight_failure_never_touches_live_release(self) -> None:
        completed = self._run(FAIL_PREFLIGHT="1")
        self.assertNotEqual(completed.returncode, 0)
        self.assertFalse(self.app.is_symlink())
        self.assertEqual((self.app / "marker.txt").read_text(encoding="utf-8"), "old")
        self.assertFalse(self.release.exists())

    def test_live_runtime_failure_happens_before_service_stop_or_switch(self) -> None:
        completed = self._run(FAIL_RUNTIME_ACCESS="1")

        self.assertNotEqual(completed.returncode, 0)
        self.assertFalse(self.app.is_symlink())
        self.assertEqual((self.app / "marker.txt").read_text(encoding="utf-8"), "old")
        self.assertFalse(self.release.exists())
        events = self.event_log.read_text(encoding="utf-8").splitlines()
        self.assertIn("runtime-gate", events)
        self.assertNotIn("systemctl:stop", events)
        self.assertNotIn("systemctl:restart", events)

    def test_new_health_failure_restores_old_directory_and_verifies_it(self) -> None:
        completed = self._run(FAIL_NEW_HEALTH="1")
        self.assertNotEqual(completed.returncode, 0)
        self.assertFalse(self.app.is_symlink())
        self.assertEqual((self.app / "marker.txt").read_text(encoding="utf-8"), "old")
        self.assertFalse(self.release.exists())
        self.assertIn("旧 release 已恢复", completed.stderr)
        self.assertNotIn("CRITICAL", completed.stderr)
        self.assertFalse(self.maintenance_marker.exists())
        events = self.event_log.read_text(encoding="utf-8").splitlines()
        self.assertGreaterEqual(events.count("maintenance:on"), 2)
        self.assertIn("health:old", events)
        self.assertIn("http-smoke:internal:old", events)
        self.assertIn("http-smoke:public:old", events)

    def test_maintenance_smoke_failure_never_stops_healthy_old_service(self) -> None:
        completed = self._run(FAIL_MAINTENANCE_SMOKE="1")

        self.assertNotEqual(completed.returncode, 0)
        self.assertFalse(self.app.is_symlink())
        self.assertEqual((self.app / "marker.txt").read_text(encoding="utf-8"), "old")
        self.assertFalse(self.release.exists())
        self.assertFalse(self.maintenance_marker.exists())
        events = self.event_log.read_text(encoding="utf-8").splitlines()
        self.assertIn("maintenance:on", events)
        self.assertIn("maintenance:off", events)
        self.assertIn("http-smoke:public:old", events)
        self.assertNotIn("systemctl:stop", events)
        self.assertNotIn("systemctl:restart", events)

    def test_partial_maintenance_on_failure_is_safely_undone_before_cutover(self) -> None:
        completed = self._run(FAIL_MAINTENANCE_ON="1")

        self.assertNotEqual(completed.returncode, 0)
        self.assertFalse(self.app.is_symlink())
        self.assertFalse(self.maintenance_marker.exists())
        events = self.event_log.read_text(encoding="utf-8").splitlines()
        self.assertIn("maintenance:on", events)
        self.assertIn("maintenance:off", events)
        self.assertIn("http-smoke:public:old", events)
        self.assertNotIn("systemctl:stop", events)

    def test_new_public_smoke_failure_recovers_old_release_before_exiting_maintenance(self) -> None:
        completed = self._run(FAIL_NEW_PUBLIC_SMOKE="1")

        self.assertNotEqual(completed.returncode, 0)
        self.assertFalse(self.app.is_symlink())
        self.assertEqual((self.app / "marker.txt").read_text(encoding="utf-8"), "old")
        self.assertFalse(self.maintenance_marker.exists())
        events = self.event_log.read_text(encoding="utf-8").splitlines()
        new_public = events.index("http-smoke:public:new")
        rollback_on = events.index("maintenance:on", new_public + 1)
        old_health = events.index("health:old", rollback_on + 1)
        old_off = events.index("maintenance:off", old_health + 1)
        old_public = events.index("http-smoke:public:old", old_off + 1)
        self.assertLess(new_public, rollback_on)
        self.assertLess(rollback_on, old_health)
        self.assertLess(old_health, old_off)
        self.assertLess(old_off, old_public)

    def test_late_maintenance_reentry_failure_refuses_a_second_service_stop(self) -> None:
        completed = self._run(
            FAIL_NEW_PUBLIC_SMOKE="1",
            FAIL_MAINTENANCE_ON_BEFORE_MARKER_CALL="2",
        )

        self.assertNotEqual(completed.returncode, 0)
        self.assertTrue(self.app.is_symlink())
        self.assertEqual(self.app.resolve(), self.release.resolve())
        self.assertTrue(self.release.exists())
        self.assertFalse(self.maintenance_marker.exists())
        self.assertIn("拒绝再次停服", completed.stderr)
        events = self.event_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(events.count("systemctl:stop"), 1)
        self.assertEqual(events.count("systemctl:restart"), 1)
        self.assertNotIn("health:old", events)

    def test_late_maintenance_smoke_failure_refuses_a_second_service_stop(self) -> None:
        completed = self._run(
            FAIL_NEW_PUBLIC_SMOKE="1",
            FAIL_MAINTENANCE_SMOKE_CALL="2",
        )

        self.assertNotEqual(completed.returncode, 0)
        self.assertTrue(self.app.is_symlink())
        self.assertTrue(self.maintenance_marker.exists())
        self.assertIn("拒绝再次停服", completed.stderr)
        events = self.event_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(events.count("systemctl:stop"), 1)
        self.assertNotIn("health:old", events)

    def test_old_health_failure_retains_maintenance_and_release_evidence(self) -> None:
        completed = self._run(FAIL_NEW_HEALTH="1", FAIL_OLD_HEALTH="1")

        self.assertNotEqual(completed.returncode, 0)
        self.assertTrue(self.maintenance_marker.exists())
        self.assertTrue(self.release.exists())
        self.assertIn("CRITICAL", completed.stderr)
        events = self.event_log.read_text(encoding="utf-8").splitlines()
        self.assertIn("health:old", events)
        self.assertNotIn("http-smoke:public:old", events)

    def test_failed_old_symlink_restore_never_restarts_or_exits_maintenance(self) -> None:
        previous_release = self.release_root / "r0"
        self._create_release_tree(previous_release, marker="old-symlink-release")
        shutil.rmtree(self.app)
        self.app.symlink_to(previous_release)

        completed = self._run(
            FAIL_NEW_HEALTH="1",
            FAIL_LINK_SWITCH_CALL="2",
        )

        self.assertNotEqual(completed.returncode, 0)
        self.assertTrue(self.app.is_symlink())
        self.assertEqual(self.app.resolve(), self.release.resolve())
        self.assertTrue(self.maintenance_marker.exists())
        self.assertTrue(self.release.exists())
        self.assertIn("旧 release 未确认恢复", completed.stderr)
        events = self.event_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(events.count("systemctl:restart"), 1)
        self.assertNotIn("health:old", events)
        self.assertNotIn("maintenance:off", events)

    def test_maintenance_off_failure_retains_marker_and_release_evidence(self) -> None:
        completed = self._run(FAIL_MAINTENANCE_OFF="1")

        self.assertNotEqual(completed.returncode, 0)
        self.assertTrue(self.maintenance_marker.exists())
        self.assertTrue(self.release.exists())
        self.assertIn("CRITICAL", completed.stderr)
        events = self.event_log.read_text(encoding="utf-8").splitlines()
        self.assertGreaterEqual(events.count("maintenance:off"), 2)
        self.assertNotIn("http-smoke:public:old", events)

    def test_rollback_failure_is_never_reported_as_success(self) -> None:
        completed = self._run(FAIL_RESTART="1")
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("CRITICAL", completed.stderr)
        self.assertTrue(self.release.exists(), "critical rollback must preserve evidence")

    def test_deploy_lock_failure_never_touches_live_release(self) -> None:
        lock = self.lock_dir / "portal-test.deploy.lock"
        lock.write_text("", encoding="utf-8")
        lock.chmod(0o640)
        descriptor = os.open(lock, os.O_RDWR)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            completed = self._run()
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)
        self.assertNotEqual(completed.returncode, 0)
        self.assertFalse(self.app.is_symlink())
        self.assertEqual((self.app / "marker.txt").read_text(encoding="utf-8"), "old")

    def test_lock_symlink_is_refused_without_truncating_its_target(self) -> None:
        target = self.root / "lock-target"
        target.write_text("sentinel\n", encoding="utf-8")
        target.chmod(0o640)
        lock = self.lock_dir / "portal-test.deploy.lock"
        lock.symlink_to(target)

        completed = self._run()

        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(target.read_text(encoding="utf-8"), "sentinel\n")
        self.assertFalse(self.app.is_symlink())

    def test_lock_hardlink_and_fifo_are_refused_without_blocking_or_truncation(self) -> None:
        target = self.root / "lock-hardlink-target"
        target.write_text("sentinel\n", encoding="utf-8")
        target.chmod(0o640)
        lock = self.lock_dir / "portal-test.deploy.lock"
        os.link(target, lock)

        hardlink_result = self._run()

        self.assertNotEqual(hardlink_result.returncode, 0)
        self.assertEqual(target.read_text(encoding="utf-8"), "sentinel\n")
        lock.unlink()
        os.mkfifo(lock, 0o640)

        fifo_result = self._run()

        self.assertNotEqual(fifo_result.returncode, 0)
        self.assertFalse(self.app.is_symlink())

    def test_lock_parent_symlink_and_spoofed_inherited_fd_fail_closed(self) -> None:
        self.lock_dir.rmdir()
        actual_lock_dir = self.root / "actual-locks"
        actual_lock_dir.mkdir(mode=0o755)
        self.lock_dir.symlink_to(actual_lock_dir, target_is_directory=True)

        parent_result = self._run()

        self.assertNotEqual(parent_result.returncode, 0)
        self.lock_dir.unlink()
        self.lock_dir.mkdir()
        inherited_result = self._run(PORTAL_DEPLOY_LOCK_INHERITED="9")
        self.assertNotEqual(inherited_result.returncode, 0)
        self.assertFalse(self.app.is_symlink())

    def test_formal_service_rejects_deployment_lock_override(self) -> None:
        completed = self._run(service_name="local-tools-portal")

        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("部署锁目录不可改写", completed.stderr)
        self.assertFalse(self.app.is_symlink())


if __name__ == "__main__":
    unittest.main()
