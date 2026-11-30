"""Run as a dedicated service: python -m portal_tools.ai_images.worker."""
import fcntl
import os
import signal
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from .config import Config
from .store import Store
from .service import OpenAIProvider, process


def main():
    config=Config.from_env()
    root=Path(os.getenv('PORTAL_RUNTIME_DIR') or Path(__file__).resolve().parents[2]/'.runtime')/'ai_images'
    store=Store(root,config); store.initialize()
    stopping=threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stopping.set())
    with (root/'.worker.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        store.recover()
        with ThreadPoolExecutor(max_workers=config.concurrency) as pool:
            pending=set()
            while not stopping.is_set():
                for future in list(pending):
                    if future.done():
                        future.result(); pending.remove(future)
                if config.ready and len(pending)<config.concurrency:
                    row=store.claim()
                    if row:
                        pending.add(pool.submit(process,store,OpenAIProvider(config),row)); continue
                stopping.wait(1)

if __name__=='__main__':
    main()
