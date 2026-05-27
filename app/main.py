import logging
import os
import sys
import subprocess
from pathlib import Path
import json

import psutil
from fastapi import FastAPI
from app.api.routes import router
from app.core.resources import aclose_http_client, aclose_redis


# Ensure INFO logs from our route handlers show up when running via uvicorn.
# Uvicorn config can vary; this provides a sane default for local/dev.
if not logging.getLogger().handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )

app = FastAPI(title="RAG Backend")

app.include_router(router)


def _workers_lock_path() -> Path:
    # Use a writable path (C:\tmp is a writable root in this environment).
    return Path(os.getenv("WORKERS_LOCK_PATH", r"C:\tmp\backend_workers.lock"))


def _try_acquire_workers_lock() -> bool:
    """
    Prevent spawning duplicate workers, especially under uvicorn --reload.
    Best-effort lock file. If it exists, we verify recorded worker PIDs are alive.
    """
    lock_path = _workers_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    # If lock exists, verify workers are still alive; otherwise clear stale lock.
    if lock_path.exists():
        try:
            raw = lock_path.read_text(encoding="utf-8").strip()
            data = json.loads(raw) if raw else {}
            worker_pids = data.get("worker_pids") if isinstance(data, dict) else None
            if isinstance(worker_pids, list) and worker_pids:
                alive = [psutil.pid_exists(int(pid)) for pid in worker_pids if str(pid).isdigit()]
                if alive and all(alive):
                    return False
        except Exception:
            # If we can't parse/verify, treat as stale and try to overwrite.
            pass
        try:
            lock_path.unlink(missing_ok=True)
        except Exception:
            logging.getLogger(__name__).exception("Failed to remove stale workers lock; not starting workers")
            return False

    try:
        payload = {
            "server_pid": os.getpid(),
            "worker_pids": [],
        }
        lock_path.open("x", encoding="utf-8").write(json.dumps(payload))
        return True
    except FileExistsError:
        return False
    except Exception:
        logging.getLogger(__name__).exception("Failed to create workers lock file; not starting workers")
        return False


def _release_workers_lock() -> None:
    try:
        _workers_lock_path().unlink(missing_ok=True)
    except Exception:
        logging.getLogger(__name__).exception("Failed to remove workers lock file")


def _spawn_worker(module: str) -> subprocess.Popen:
    # Use the same interpreter uvicorn is running under (venv-safe).
    return subprocess.Popen([sys.executable, "-m", module])


@app.on_event("startup")
async def _startup_background_workers():
    """
    Start worker processes when you run uvicorn.

    Note: under `uvicorn --reload`, this will run multiple times; the lock file prevents
    duplicate worker spawning and will auto-heal if the lock becomes stale.
    """
    logger = logging.getLogger(__name__)
    if not _try_acquire_workers_lock():
        logger.info("Workers lock present; skipping auto-start of background workers")
        return

    procs: list[subprocess.Popen] = []
    try:
        logger.info("Auto-starting background workers")
        procs.append(_spawn_worker("app.services.rag"))
        procs.append(_spawn_worker("app.workers.semantic_cache_worker"))
        app.state.worker_procs = procs

        # Persist worker PIDs in the lock so we can verify liveness on reload/restart.
        try:
            lock_path = _workers_lock_path()
            data = {"server_pid": os.getpid(), "worker_pids": [p.pid for p in procs if p.pid]}
            lock_path.write_text(json.dumps(data), encoding="utf-8")
        except Exception:
            logger.exception("Failed to update workers lock metadata")

        logger.info("Background workers started count=%s", len(procs))
    except Exception:
        logger.exception("Failed to start background workers")
        # Cleanup any partial starts
        for p in procs:
            try:
                p.terminate()
            except Exception:
                pass
        _release_workers_lock()


@app.on_event("shutdown")
async def _shutdown_background_workers():
    logger = logging.getLogger(__name__)
    procs = getattr(app.state, "worker_procs", None)
    if not procs:
        _release_workers_lock()
        return
    for p in procs:
        try:
            p.terminate()
        except Exception:
            pass
    _release_workers_lock()
    logger.info("Background workers terminated")


@app.on_event("shutdown")
async def _shutdown_shared_clients():
    """
    Best-effort shutdown hooks for shared network clients.
    """
    logger = logging.getLogger(__name__)
    try:
        await aclose_http_client()
    except Exception:
        logger.exception("Failed to close http client")
    try:
        await aclose_redis()
    except Exception:
        logger.exception("Failed to close redis client")
