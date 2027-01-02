"""iac/process.py: streaming, captured output, and SIGINT before SIGKILL."""
import signal
import sys
import threading
import time

import pytest

import masking
from iac import process
from iac.cancel import CancelSignal
from iac.errors import IacError, StepCancelled, StepTimeout


@pytest.fixture(autouse=True)
def clean_masks():
    masking.clear_active()
    yield
    masking.clear_active()


def _script(tmp_path, body):
    path = tmp_path / "engine"
    path.write_text(f"#!{sys.executable}\nimport os, signal, sys, time\n{body}\n")
    path.chmod(0o700)
    return str(path)


def _collect():
    lines = []
    return lines, lambda stream, text: lines.append((stream, text))


def test_stdout_and_stderr_reach_the_log_line_by_line(tmp_path):
    binary = _script(tmp_path, "print('one'); print('two'); print('oops', file=sys.stderr); sys.exit(3)")
    lines, on_line = _collect()
    outcome = process.run([binary], str(tmp_path), {}, 10, on_line)
    assert outcome == process.Outcome(3, False)
    assert ("stdout", "one") in lines and ("stdout", "two") in lines and ("stderr", "oops") in lines


def test_captured_stdout_goes_to_the_file_and_never_to_the_log(tmp_path):
    binary = _script(tmp_path, "print('{\"secret\": \"value\"}'); print('note', file=sys.stderr)")
    lines, on_line = _collect()
    target = tmp_path / "out.json"
    assert process.run([binary], str(tmp_path), {}, 10, on_line, capture_to=str(target)).exit_code == 0
    assert target.read_text().strip() == '{"secret": "value"}'
    assert lines == [("stderr", "note")]


def test_a_timeout_sends_sigint_and_lets_the_engine_finish(tmp_path):
    marker = tmp_path / "interrupted"
    binary = _script(tmp_path, f"""
def stop(signum, frame):
    open({str(marker)!r}, "w").write(signal.Signals(signum).name)
    sys.exit(0)
signal.signal(signal.SIGINT, stop)
print("started", flush=True)
time.sleep(60)""")
    lines, on_line = _collect()
    started = time.monotonic()
    outcome = process.run([binary], str(tmp_path), {}, 1.0, on_line, grace=20)
    assert outcome.timed_out and marker.read_text() == "SIGINT"
    assert time.monotonic() - started < 15


def test_an_engine_that_ignores_sigint_is_killed_after_the_grace(tmp_path):
    binary = _script(tmp_path, "signal.signal(signal.SIGINT, signal.SIG_IGN); print('up', flush=True); time.sleep(60)")
    lines, on_line = _collect()
    started = time.monotonic()
    outcome = process.run([binary], str(tmp_path), {}, 1.0, on_line, grace=0.5)
    assert outcome.timed_out and outcome.exit_code == -signal.SIGKILL
    assert time.monotonic() - started < 15


def test_interrupt_group_is_quiet_when_the_process_is_gone():
    class Gone:
        pid = 2 ** 22 + 12345

        def wait(self, timeout=None):
            raise AssertionError("not reached")

    process.interrupt_group(Gone(), grace=0.1)


def test_a_missing_binary_is_a_clear_failure(tmp_path):
    lines, on_line = _collect()
    with pytest.raises(IacError, match="could not be started"):
        process.run([str(tmp_path / "missing")], str(tmp_path), {}, 5, on_line)
    with pytest.raises(IacError, match="could not be started"):
        process.run([str(tmp_path / "missing")], str(tmp_path), {}, 5, on_line,
                    capture_to=str(tmp_path / "out"))


def test_a_long_line_arrives_in_pieces_that_never_split_a_secret(tmp_path):
    masking.set_active(["SECRETVALUE"])
    body = ("x" * (process.MAX_LINE_CHARS - 5)) + "SECRETVALUE" + ("y" * 50)
    binary = _script(tmp_path, f"sys.stdout.write({body!r} + chr(10))")
    lines, on_line = _collect()
    process.run([binary], str(tmp_path), {}, 10, on_line)
    pieces = [text for _, text in lines]
    assert "".join(pieces) == body and len(pieces) > 1
    assert any("SECRETVALUE" in piece for piece in pieces)


def test_a_log_callback_that_fails_does_not_stop_the_engine(tmp_path):
    binary = _script(tmp_path, "print('a'); print('b')")

    def broken(stream, text):
        raise RuntimeError("publisher down")

    assert process.run([binary], str(tmp_path), {}, 10, broken).exit_code == 0


def _engine(tmp_path, body, seconds=10.0):
    lines, on_line = _collect()
    engine = process.Engine(_script(tmp_path, body), str(tmp_path), {},
                            time.monotonic() + seconds, on_line, str(tmp_path), grace=0.5)
    return engine, lines


def test_engine_run_logs_the_command_and_raises_on_failure(tmp_path):
    engine, lines = _engine(tmp_path, "print(' '.join(sys.argv[1:])); sys.exit(sys.argv[1] == 'plan')")
    engine.run("init", "-input=false")
    assert lines[:2] == [("stdout", "$ engine init -input=false"), ("stdout", "init -input=false")]
    with pytest.raises(IacError, match=r"engine plan failed \(exit code 1\)"):
        engine.run("plan")
    assert engine.last_exit_code == 1


def test_engine_read_json_parses_without_logging_and_removes_the_capture(tmp_path):
    engine, lines = _engine(tmp_path, "print('{\"values\": {\"token\": \"t0p-secret\"}}')")
    assert engine.read_json("show", "-json") == {"values": {"token": "t0p-secret"}}
    assert lines == [] and not (tmp_path / "engine_output.json").exists()


def test_engine_read_json_handles_nothing_and_garbage(tmp_path):
    engine, _ = _engine(tmp_path, "sys.stdout.write('' if sys.argv[1] == 'state' else 'not json')")
    assert engine.read_json("state", "pull") is None
    with pytest.raises(IacError, match="show output is not JSON"):
        engine.read_json("show", "-json")


def test_engine_times_out_and_can_be_allowed_more(tmp_path):
    engine, _ = _engine(tmp_path, "time.sleep(60) if sys.argv[1] == 'apply' else print('{}')", seconds=1.0)
    with pytest.raises(StepTimeout, match="during apply"):
        engine.run("apply")
    with pytest.raises(StepTimeout, match="time limit was reached"):
        engine.read_json("show", "-json")
    engine.allow(30)
    assert engine.read_json("show", "-json") == {} and engine.remaining() > 20


def _cancel_soon(seconds=0.7):
    signal_ = CancelSignal()
    threading.Timer(seconds, signal_.set).start()
    return signal_


def test_a_cancel_sends_sigint_and_lets_the_engine_finish(tmp_path):
    binary = _script(tmp_path, """
def stop(signum, frame):
    print("stopping on " + signal.Signals(signum).name, flush=True)
    sys.exit(1)
signal.signal(signal.SIGINT, stop)
print("started", flush=True)
time.sleep(60)""")
    lines, on_line = _collect()
    outcome = process.run([binary], str(tmp_path), {}, 50, on_line, grace=20, cancel=_cancel_soon())
    assert outcome == process.Outcome(1, False, cancelled=True)
    assert ("stdout", "stopping on SIGINT") in lines


def test_a_cancelled_engine_that_ignores_sigint_is_killed_after_the_grace(tmp_path):
    lines, on_line = _collect()
    engine = process.Engine(
        _script(tmp_path, "signal.signal(signal.SIGINT, signal.SIG_IGN); time.sleep(60)"),
        str(tmp_path), {}, time.monotonic() + 50, on_line, str(tmp_path), grace=0.5,
        cancel=_cancel_soon())
    with pytest.raises(StepCancelled, match="was killed: what it was changing"):
        engine.run("apply")
    assert engine.last_exit_code == -signal.SIGKILL


def test_a_cancelled_engine_starts_nothing_new_until_it_is_allowed(tmp_path):
    lines, on_line = _collect()
    cancel = CancelSignal()
    engine = process.Engine(_script(tmp_path, "print('{}')"), str(tmp_path), {},
                            time.monotonic() + 50, on_line, str(tmp_path), cancel=cancel)
    engine.run("init")
    cancel.set()
    with pytest.raises(StepCancelled, match="before plan"):
        engine.run("plan")
    engine.allow(5)
    assert engine.read_json("show", "-json") == {}


def test_an_engine_that_finished_in_spite_of_the_interrupt_counts_as_done(tmp_path):
    lines, on_line = _collect()
    engine = process.Engine(
        _script(tmp_path, "signal.signal(signal.SIGINT, lambda *_: sys.exit(0)); time.sleep(60)"),
        str(tmp_path), {}, time.monotonic() + 50, on_line, str(tmp_path), cancel=_cancel_soon())
    engine.run("apply")
