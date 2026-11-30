from __future__ import annotations

import os
import sys
from pathlib import Path

_project_root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_project_root))
from portal_tools.runtime_storage import application_runtime, configure_runtime_storage

configure_runtime_storage(application_runtime(_project_root))


bind = os.getenv("GUNICORN_BIND", "127.0.0.1:8765")
workers = max(int(os.getenv("GUNICORN_WORKERS", "2")), 1)
threads = max(int(os.getenv("GUNICORN_THREADS", "4")), 1)
timeout = max(int(os.getenv("GUNICORN_TIMEOUT", "600")), 30)
graceful_timeout = max(int(os.getenv("GUNICORN_GRACEFUL_TIMEOUT", "30")), 10)
keepalive = max(int(os.getenv("GUNICORN_KEEPALIVE", "5")), 1)
accesslog = "-"
errorlog = "-"
capture_output = True
worker_tmp_dir = "/dev/shm" if os.path.isdir("/dev/shm") else None


def post_worker_init(_worker):
    from app import start_application_worker_services

    start_application_worker_services()
