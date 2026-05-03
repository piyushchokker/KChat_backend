import subprocess
import os
import sys

# Get absolute path to project root
root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))  # K-Chat_Backend

# Start FastAPI in project root
subprocess.Popen(
    ["uvicorn", "app.main:app", "--reload"],
    cwd=root_dir  # K-Chat_Backend
)

# Start queue worker
subprocess.Popen(
    [sys.executable, "-m", "app.services.rag"],
    cwd=root_dir
)

# Start semantic cache worker
subprocess.Popen(
    [sys.executable, "-m", "app.workers.semantic_cache_worker"],
    cwd=root_dir
)
