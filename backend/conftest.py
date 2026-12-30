"""Ensure the `backend/` directory is importable so tests can `import app.*`.

pytest normally handles this via rootdir insertion; this makes it explicit and
robust regardless of how pytest is invoked.
"""

import os
import sys
import tempfile
from pathlib import Path

# Never spawn the background scheduler thread during tests (task 13). Tests that
# exercise the scheduler call it directly. Set before Settings is first read/cached.
os.environ.setdefault("RUN_SCHEDULER", "0")

# app.db builds its engine on import, so a test that forgets to override the session
# would otherwise write to the real portfolio in backend/data/.
_db_dir = tempfile.TemporaryDirectory(prefix="portfolio-tests-")
os.environ["DATABASE_URL"] = f"sqlite:///{_db_dir.name}/app.db"

_BACKEND_DIR = Path(__file__).resolve().parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))
