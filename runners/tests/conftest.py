import sys
import types
from pathlib import Path

import pytest

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))



def _fake_docker() -> types.ModuleType:
    """Stands in for the Docker SDK (only the orchestrator image has it): the exception
    types and the Mount record orchestrator.py uses. Tests give each Orchestrator its own
    fake client."""
    class DockerException(Exception):
        pass

    class APIError(DockerException):
        pass

    class NotFound(APIError):
        pass

    class ImageNotFound(NotFound):
        pass

    class Mount(dict):
        def __init__(self, target, source, type="volume", **options):
            super().__init__(Target=target, Source=source, Type=type, **options)

    module = types.ModuleType("docker")
    module.errors = types.SimpleNamespace(
        DockerException=DockerException, APIError=APIError, NotFound=NotFound,
        ImageNotFound=ImageNotFound)
    module.types = types.SimpleNamespace(Mount=Mount)
    module.models = types.SimpleNamespace(containers=types.SimpleNamespace(Container=object))
    module.from_env = lambda: None
    return module


sys.modules["docker"] = _fake_docker()

import http_retry  # noqa: E402


@pytest.fixture(autouse=True)
def no_retry_sleep(monkeypatch):
    """Setup-call retries back off for real; tests don't wait."""
    monkeypatch.setattr(http_retry, "_sleep", lambda seconds: None)
