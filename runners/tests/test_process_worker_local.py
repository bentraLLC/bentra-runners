"""Tests for local-source process job handling."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from process_worker import _materialize_local_source  # noqa: E402


@pytest.fixture
def workspace(tmp_path):
    return str(tmp_path)


def test_writes_files_and_returns_runtime(workspace):
    source = {
        "language": "python",
        "entrypoint": "main.py",
        "files": [{"path": "main.py", "content": "print('hi')"}],
    }
    runtime, entrypoint_file, err = _materialize_local_source(workspace, source)
    assert err is None
    assert runtime == "python"
    assert entrypoint_file == Path(workspace).resolve() / "main.py"
    assert entrypoint_file.read_text() == "print('hi')"


def test_javascript_maps_to_node_runtime(workspace):
    source = {
        "language": "javascript",
        "entrypoint": "main.js",
        "files": [{"path": "main.js", "content": "console.log(1)"}],
    }
    runtime, _, err = _materialize_local_source(workspace, source)
    assert err is None
    assert runtime == "node"


def test_bash_runtime(workspace):
    source = {
        "language": "bash",
        "entrypoint": "main.sh",
        "files": [{"path": "main.sh", "content": "echo hi"}],
    }
    runtime, _, err = _materialize_local_source(workspace, source)
    assert err is None
    assert runtime == "bash"


def test_unsupported_language_errors(workspace):
    source = {"language": "ruby", "entrypoint": "main.rb", "files": []}
    runtime, entrypoint_file, err = _materialize_local_source(workspace, source)
    assert runtime is None
    assert entrypoint_file is None
    assert "Unsupported language 'ruby'" in err


def test_path_traversal_rejected(workspace):
    source = {
        "language": "python",
        "entrypoint": "main.py",
        "files": [{"path": "../evil.py", "content": "boom"}],
    }
    _, _, err = _materialize_local_source(workspace, source)
    assert "Invalid file path" in err
    assert not (Path(workspace).parent / "evil.py").exists()


def test_absolute_path_rejected(workspace):
    source = {
        "language": "python",
        "entrypoint": "main.py",
        "files": [{"path": "/tmp/evil.py", "content": "boom"}],
    }
    _, _, err = _materialize_local_source(workspace, source)
    assert "Invalid file path" in err


def test_missing_entrypoint_errors(workspace):
    source = {
        "language": "python",
        "entrypoint": "missing.py",
        "files": [{"path": "main.py", "content": "print('hi')"}],
    }
    _, _, err = _materialize_local_source(workspace, source)
    assert "Entrypoint not found" in err


def test_nested_file_paths_created(workspace):
    source = {
        "language": "python",
        "entrypoint": "src/main.py",
        "files": [{"path": "src/main.py", "content": "print('hi')"}],
    }
    runtime, entrypoint_file, err = _materialize_local_source(workspace, source)
    assert err is None
    assert entrypoint_file.exists()
