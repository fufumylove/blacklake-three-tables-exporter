"""Explicit, process-local startup boundary for the Flask application.

The portal historically initialized stores and started background services from
``before_request``.  This coordinator keeps those operations out of the request
path while preserving their existing process-local lifecycle.
"""
from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import fcntl


BootstrapCallback = Callable[[], object]


@dataclass(frozen=True, slots=True)
class BootstrapStep:
    """One named startup operation.

    Startup callbacks are expected to be safe to retry.  Existing portal store
    initializers and ``_ensure_*_started`` worker helpers already satisfy that
    contract.
    """

    name: str
    callback: BootstrapCallback


class ApplicationBootstrapError(RuntimeError):
    """Identify the startup phase and named step that failed."""

    def __init__(self, *, phase: str, step: str) -> None:
        self.phase = phase
        self.step = step
        super().__init__(f"application bootstrap failed during {phase}: {step}")


class ApplicationBootstrap:
    """Run storage and worker startup steps once per operating-system process.

    Gunicorn creates one instance in each worker because every worker imports
    the application module independently.  The coordinator deliberately does
    not pretend to provide cross-process leadership; durable/file locks remain
    the responsibility of the existing background services.
    """

    def __init__(
        self,
        *,
        storage_steps: Iterable[BootstrapStep] = (),
        worker_steps: Iterable[BootstrapStep] = (),
        storage_lock_path: Path | None = None,
    ) -> None:
        self._storage_steps = tuple(storage_steps)
        self._worker_steps = tuple(worker_steps)
        self._storage_lock_path = Path(storage_lock_path) if storage_lock_path is not None else None
        self._storage_lock = threading.Lock()
        self._worker_lock = threading.Lock()
        self._storage_ready = False
        self._workers_started = False

    @property
    def storage_ready(self) -> bool:
        return self._storage_ready

    @property
    def workers_started(self) -> bool:
        return self._workers_started

    def initialize_storage(self) -> bool:
        """Initialize all stores once, returning whether this call did work."""

        if self._storage_ready:
            return False
        with self._storage_lock:
            if self._storage_ready:
                return False
            with self._storage_process_lock():
                self._run_steps("storage", self._storage_steps)
            self._storage_ready = True
            return True

    def start_worker_services(self) -> bool:
        """Initialize stores, then start background services once per process."""

        self.initialize_storage()
        if self._workers_started:
            return False
        with self._worker_lock:
            if self._workers_started:
                return False
            self._run_steps("workers", self._worker_steps)
            self._workers_started = True
            return True

    @contextmanager
    def _storage_process_lock(self):
        if self._storage_lock_path is None:
            yield
            return
        self._storage_lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self._storage_lock_path.open("a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _run_steps(phase: str, steps: tuple[BootstrapStep, ...]) -> None:
        for step in steps:
            try:
                step.callback()
            except Exception as exc:
                raise ApplicationBootstrapError(phase=phase, step=step.name) from exc
