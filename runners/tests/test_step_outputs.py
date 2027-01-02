"""$BENTRA_OUTPUT_FILE written by a bash step."""
import sys
from pathlib import Path

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

import step_outputs  # noqa: E402


def test_name_value_lines_keep_json_types():
    outputs, problem = step_outputs.parse(
        'exists=true\ncount=3\nstatus = 404\nname=bucket-a\nquoted="x y"\nitems=[1, 2]\n'
        "url=https://example.com/?a=b\nempty=\n\n")
    assert problem == ""
    assert outputs == {
        "exists": True, "count": 3, "status": 404, "name": "bucket-a", "quoted": "x y",
        "items": [1, 2], "url": "https://example.com/?a=b", "empty": "",
    }


def test_a_later_line_replaces_an_earlier_one():
    assert step_outputs.parse("a=1\na=2\n")[0] == {"a": 2}


def test_a_json_object_is_read_whole():
    outputs, problem = step_outputs.parse('{"vpc": {"value": "vpc-1"}, "count": 2}')
    assert (outputs, problem) == ({"vpc": {"value": "vpc-1"}, "count": 2}, "")


def test_bad_content_is_a_problem():
    assert "not valid JSON" in step_outputs.parse('{"a": ')[1]
    assert "Line 2" in step_outputs.parse("a=1\njust text\n")[1]
    assert "Line 1" in step_outputs.parse("bad name=1\n")[1]


def test_read_handles_missing_empty_and_oversized_files(tmp_path):
    assert step_outputs.read(None) == ({}, "")
    assert step_outputs.read(str(tmp_path / "missing")) == ({}, "")
    empty = tmp_path / "empty"
    empty.write_text("")
    assert step_outputs.read(str(empty)) == ({}, "")
    big = tmp_path / "big"
    big.write_text("a=" + "x" * (step_outputs.MAX_OUTPUT_BYTES + 1))
    assert "more than" in step_outputs.read(str(big))[1]
    ok = tmp_path / "ok"
    ok.write_text("a=1\n")
    assert step_outputs.read(str(ok)) == ({"a": 1}, "")
