import os
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv


def _is_production_env(app_env: str) -> bool:
    return str(app_env or "").strip().lower() in ("prod", "production")


@lru_cache(maxsize=1)
def bootstrap() -> None:
    """
    One-time process bootstrap.

    - Loads .env for local/dev unless APP_ENV indicates production.
    - Keeps all other modules free of repeated load_dotenv() calls.
    """
    app_env = os.getenv("APP_ENV") or os.getenv("ENV") or "development"
    if _is_production_env(app_env):
        return

    # Project root is 2 levels up from this file: app/core/bootstrap.py -> app -> root
    root = Path(__file__).resolve().parents[2]
    env_path = root / ".env"
    if env_path.exists():
        # Do not override real env vars (e.g. in container/CI).
        load_dotenv(dotenv_path=env_path, override=False)

