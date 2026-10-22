import sys
from pathlib import Path

import pytest

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

import http_retry  # noqa: E402


@pytest.fixture(autouse=True)
def no_retry_sleep(monkeypatch):
    """Setup-call retries back off for real; tests don't wait."""
    monkeypatch.setattr(http_retry, "_sleep", lambda seconds: None)
