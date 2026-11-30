#!/usr/bin/env python3
"""Wait until the portal health endpoint is stable enough for a release cutover.

Gunicorn workers start independently.  A receiver worker can briefly report a
fail-closed 503 while its durable detail-job runner records the first successful
queue poll.  A release must therefore tolerate isolated startup samples without
accepting a service that remains unhealthy.  The production gate also spans a
full queue-poll interval and rechecks every configured worker after that stable
window, using the opaque per-process identity returned by ``/health``.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class HealthSample:
    ok: bool
    status: int | None
    reason: str
    worker_id: str | None = None


@dataclass(frozen=True, slots=True)
class HealthGateResult:
    ok: bool
    attempts: int
    consecutive_successes: int
    last_sample: HealthSample
    stable_seconds: float
    distinct_workers: int


def _sample_from_response(*, status: int, body: bytes) -> HealthSample:
    try:
        payload: Any = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return HealthSample(False, status, "invalid_json")
    if not isinstance(payload, dict):
        return HealthSample(False, status, "invalid_payload")
    if status != 200:
        return HealthSample(False, status, f"http_{status}")
    if payload.get("ok") is not True:
        return HealthSample(False, status, "not_ready")
    worker_id = payload.get("worker_id")
    if not isinstance(worker_id, str) or not worker_id.strip() or len(worker_id) > 128:
        worker_id = None
    return HealthSample(True, status, "ready", worker_id.strip() if worker_id else None)


def probe_health_url(url: str, *, request_timeout: float = 3.0) -> HealthSample:
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "Connection": "close"},
    )
    try:
        with urllib.request.urlopen(request, timeout=request_timeout) as response:
            return _sample_from_response(
                status=int(response.status),
                body=response.read(64 * 1024),
            )
    except urllib.error.HTTPError as exc:
        return _sample_from_response(
            status=int(exc.code),
            body=exc.read(64 * 1024),
        )
    except (urllib.error.URLError, TimeoutError, OSError):
        return HealthSample(False, None, "connection_error")


def wait_for_stable_health(
    probe: Callable[[], HealthSample],
    *,
    timeout: float,
    interval: float,
    required_consecutive_successes: int,
    minimum_stable_seconds: float = 0.0,
    required_distinct_workers: int = 0,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    on_sample: Callable[[int, int, HealthSample], None] | None = None,
) -> HealthGateResult:
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    if interval <= 0:
        raise ValueError("interval must be positive")
    if required_consecutive_successes <= 0:
        raise ValueError("required_consecutive_successes must be positive")
    if minimum_stable_seconds < 0:
        raise ValueError("minimum_stable_seconds must not be negative")
    if required_distinct_workers < 0:
        raise ValueError("required_distinct_workers must not be negative")

    started_at = monotonic()
    deadline = started_at + timeout
    attempts = 0
    streak = 0
    last_sample = HealthSample(False, None, "not_sampled")
    stable_started_at: float | None = None
    post_stability_workers: set[str] = set()
    stable_seconds = 0.0

    while True:
        attempts += 1
        last_sample = probe()
        if last_sample.ok and required_distinct_workers and not last_sample.worker_id:
            last_sample = HealthSample(False, last_sample.status, "worker_id_missing")
        sampled_at = monotonic()
        if last_sample.ok:
            if streak == 0:
                stable_started_at = sampled_at
                post_stability_workers.clear()
            streak += 1
            window_started_at = sampled_at if stable_started_at is None else stable_started_at
            stable_seconds = max(sampled_at - window_started_at, 0.0)
            if stable_seconds >= minimum_stable_seconds and last_sample.worker_id:
                post_stability_workers.add(last_sample.worker_id)
        else:
            streak = 0
            stable_started_at = None
            post_stability_workers.clear()
            stable_seconds = 0.0
        if on_sample is not None:
            on_sample(attempts, streak, last_sample)
        stable_enough = stable_seconds >= minimum_stable_seconds
        workers_enough = len(post_stability_workers) >= required_distinct_workers
        if streak >= required_consecutive_successes and stable_enough and workers_enough:
            return HealthGateResult(
                True,
                attempts,
                streak,
                last_sample,
                stable_seconds,
                len(post_stability_workers),
            )

        remaining = deadline - monotonic()
        if remaining <= 0:
            return HealthGateResult(
                False,
                attempts,
                streak,
                last_sample,
                stable_seconds,
                len(post_stability_workers),
            )
        sleep(min(interval, remaining))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Require a stable run of healthy portal samples before cutover.",
    )
    parser.add_argument("--url", default="http://127.0.0.1:8765/health")
    parser.add_argument("--timeout", type=float, default=45.0)
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--request-timeout", type=float, default=3.0)
    parser.add_argument("--consecutive-successes", type=int, default=5)
    parser.add_argument("--minimum-stable-seconds", type=float, default=7.0)
    parser.add_argument("--required-distinct-workers", type=int, default=2)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    def report(attempt: int, streak: int, sample: HealthSample) -> None:
        status = str(sample.status) if sample.status is not None else "unreachable"
        print(
            f"health attempt={attempt} status={status} "
            f"reason={sample.reason} worker={sample.worker_id or '-'} "
            f"stable={streak}/{args.consecutive_successes}",
            flush=True,
        )

    try:
        result = wait_for_stable_health(
            lambda: probe_health_url(args.url, request_timeout=args.request_timeout),
            timeout=args.timeout,
            interval=args.interval,
            required_consecutive_successes=args.consecutive_successes,
            minimum_stable_seconds=args.minimum_stable_seconds,
            required_distinct_workers=args.required_distinct_workers,
            on_sample=report,
        )
    except ValueError as exc:
        print(f"health gate configuration error: {exc}", file=sys.stderr)
        return 2

    if result.ok:
        print(
            f"health gate passed after {result.attempts} attempts "
            f"with {result.consecutive_successes} consecutive successes over "
            f"{result.stable_seconds:.1f}s across {result.distinct_workers} workers"
        )
        return 0
    print(
        f"health gate failed after {result.attempts} attempts; "
        f"last_reason={result.last_sample.reason}; "
        f"stable_seconds={result.stable_seconds:.1f}; "
        f"distinct_workers={result.distinct_workers}",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
