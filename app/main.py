import logging
import os
import sys
import subprocess
from pathlib import Path
from fastapi import FastAPI
from app.api.routes import router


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
    Best-effort lock file. If it exists, we assume workers are already running.
    """
    lock_path = _workers_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        lock_path.open("x").write(str(os.getpid()))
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
    Optional convenience for local/dev: start worker processes when you run uvicorn.
    Enable with AUTO_START_WORKERS=true.
    """
    if os.getenv("AUTO_START_WORKERS", "false").lower() not in ("1", "true", "yes", "on"):
        return

    logger = logging.getLogger(__name__)
    if not _try_acquire_workers_lock():
        logger.info("Workers lock present; skipping auto-start of background workers")
        return

    procs: list[subprocess.Popen] = []
    try:
        logger.info("Auto-starting background workers (local/dev convenience)")
        procs.append(_spawn_worker("app.services.rag"))
        procs.append(_spawn_worker("app.workers.semantic_cache_worker"))
        app.state.worker_procs = procs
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
