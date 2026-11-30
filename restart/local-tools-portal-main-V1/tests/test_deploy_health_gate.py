from __future__ import annotations

import io
import unittest
import urllib.error
from unittest.mock import patch

from deploy.health_gate import (
    HealthSample,
    _sample_from_response,
    probe_health_url,
    wait_for_stable_health,
)


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class _FakeResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def read(self, _limit: int) -> bytes:
        return self._body


class DeployHealthGateTests(unittest.TestCase):
    def test_transient_startup_503_then_stable_health_passes(self) -> None:
        samples = iter(
            [HealthSample(False, 503, "http_503")]
            + [HealthSample(True, 200, "ready")] * 5
        )
        clock = _FakeClock()

        result = wait_for_stable_health(
            lambda: next(samples),
            timeout=20,
            interval=1,
            required_consecutive_successes=5,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.attempts, 6)
        self.assertEqual(result.consecutive_successes, 5)

    def test_failure_resets_the_stability_window(self) -> None:
        samples = iter(
            [
                HealthSample(True, 200, "ready"),
                HealthSample(True, 200, "ready"),
                HealthSample(False, 503, "http_503"),
                HealthSample(True, 200, "ready"),
                HealthSample(True, 200, "ready"),
                HealthSample(True, 200, "ready"),
            ]
        )
        clock = _FakeClock()

        result = wait_for_stable_health(
            lambda: next(samples),
            timeout=20,
            interval=1,
            required_consecutive_successes=3,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.attempts, 6)

    def test_persistent_503_fails_after_timeout(self) -> None:
        clock = _FakeClock()

        result = wait_for_stable_health(
            lambda: HealthSample(False, 503, "http_503"),
            timeout=3,
            interval=1,
            required_consecutive_successes=2,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.attempts, 4)
        self.assertEqual(result.last_sample.status, 503)

    def test_200_requires_json_ok_true(self) -> None:
        self.assertFalse(_sample_from_response(status=200, body=b"not json").ok)
        self.assertFalse(_sample_from_response(status=200, body=b'{"ok": false}').ok)
        self.assertFalse(_sample_from_response(status=200, body=b"[]").ok)
        self.assertTrue(_sample_from_response(status=200, body=b'{"ok": true}').ok)

        sample = _sample_from_response(
            status=200,
            body=b'{"ok": true, "worker_id": "worker-a"}',
        )
        self.assertEqual(sample.worker_id, "worker-a")

    def test_gate_waits_past_poll_cycle_and_rechecks_both_workers(self) -> None:
        samples = iter(
            [HealthSample(True, 200, "ready", "worker-a")] * 8
            + [HealthSample(True, 200, "ready", "worker-b")]
        )
        clock = _FakeClock()

        result = wait_for_stable_health(
            lambda: next(samples),
            timeout=20,
            interval=1,
            required_consecutive_successes=5,
            minimum_stable_seconds=7,
            required_distinct_workers=2,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.attempts, 9)
        self.assertGreaterEqual(result.stable_seconds, 7)
        self.assertEqual(result.distinct_workers, 2)

    def test_one_healthy_worker_never_satisfies_two_worker_gate(self) -> None:
        clock = _FakeClock()

        result = wait_for_stable_health(
            lambda: HealthSample(True, 200, "ready", "worker-a"),
            timeout=9,
            interval=1,
            required_consecutive_successes=3,
            minimum_stable_seconds=3,
            required_distinct_workers=2,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.distinct_workers, 1)

    def test_workers_seen_before_stability_threshold_do_not_count(self) -> None:
        samples = iter(
            [
                HealthSample(True, 200, "ready", "worker-a"),
                HealthSample(True, 200, "ready", "worker-b"),
            ]
            + [HealthSample(True, 200, "ready", "worker-b")] * 8
        )
        clock = _FakeClock()

        result = wait_for_stable_health(
            lambda: next(samples),
            timeout=9,
            interval=1,
            required_consecutive_successes=3,
            minimum_stable_seconds=4,
            required_distinct_workers=2,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.distinct_workers, 1)

    def test_failure_resets_time_and_post_stability_worker_coverage(self) -> None:
        samples = iter(
            [
                HealthSample(True, 200, "ready", "worker-a"),
                HealthSample(True, 200, "ready", "worker-b"),
                HealthSample(True, 200, "ready", "worker-a"),
                HealthSample(False, 503, "http_503", "worker-b"),
                HealthSample(True, 200, "ready", "worker-b"),
                HealthSample(True, 200, "ready", "worker-b"),
                HealthSample(True, 200, "ready", "worker-b"),
                HealthSample(True, 200, "ready", "worker-b"),
                HealthSample(True, 200, "ready", "worker-b"),
                HealthSample(True, 200, "ready", "worker-a"),
            ]
        )
        clock = _FakeClock()

        result = wait_for_stable_health(
            lambda: next(samples),
            timeout=20,
            interval=1,
            required_consecutive_successes=3,
            minimum_stable_seconds=4,
            required_distinct_workers=2,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.attempts, 10)
        self.assertEqual(result.consecutive_successes, 6)
        self.assertEqual(result.distinct_workers, 2)

    def test_required_worker_identity_is_fail_closed(self) -> None:
        clock = _FakeClock()

        result = wait_for_stable_health(
            lambda: HealthSample(True, 200, "ready"),
            timeout=2,
            interval=1,
            required_consecutive_successes=1,
            required_distinct_workers=1,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.last_sample.reason, "worker_id_missing")
        self.assertEqual(result.consecutive_successes, 0)

    def test_http_error_retains_status_without_exposing_payload(self) -> None:
        error = urllib.error.HTTPError(
            "http://127.0.0.1:8765/health",
            503,
            "Service Unavailable",
            {},
            io.BytesIO(b'{"ok": false, "secret": "must-not-be-reported"}'),
        )
        with patch("deploy.health_gate.urllib.request.urlopen", side_effect=error):
            sample = probe_health_url("http://127.0.0.1:8765/health")

        self.assertFalse(sample.ok)
        self.assertEqual(sample.status, 503)
        self.assertEqual(sample.reason, "http_503")

    def test_invalid_gate_configuration_fails_closed(self) -> None:
        with self.assertRaises(ValueError):
            wait_for_stable_health(
                lambda: HealthSample(True, 200, "ready"),
                timeout=0,
                interval=1,
                required_consecutive_successes=1,
            )


if __name__ == "__main__":
    unittest.main()
