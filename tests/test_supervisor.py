"""The process supervisor: bounded output, the log cap, progress and no survivors."""

import asyncio
import sys

import psutil

from forge.process import OUTPUT_LIMIT, STDERR_KEPT, STDOUT_KEPT, run_process


def run(tmp_path, code, **kw):
    return asyncio.run(run_process([sys.executable, "-c", code], tmp_path, tmp_path, **kw))


def test_only_the_end_of_long_output_is_loaded(tmp_path):
    code = (
        "import sys\n"
        "for i in range(9000): print(str(i).rjust(1023, 'x'))\n"
        "sys.stderr.write('e' * 200_000 + '\\nlast error')\n"
    )
    p = run(tmp_path, code)
    assert len(p.stdout) <= STDOUT_KEPT and p.stdout.rstrip().endswith("8999")
    assert p.stdout.startswith("x")  # a whole line, not the tail of one
    assert p.stderr == "last error" and len(p.stderr) <= STDERR_KEPT
    assert (tmp_path / "process.out").stat().st_size > STDOUT_KEPT


def test_log_cap_stops_the_process_and_says_why(tmp_path):
    code = "import time\nprint('x' * 3_000_000, flush=True)\ntime.sleep(60)"
    p = run(tmp_path, code, max_log_bytes=2**20, timeout=30)
    assert p.ended == OUTPUT_LIMIT and p.seconds < 20 and p.exit_code != 0
    assert "more than 1 MB of output" in p.stderr


def test_output_progress_is_reported_at_most_once_a_second(tmp_path):
    code = "import time\nfor i in range(25): print(i, flush=True); time.sleep(0.1)"
    totals = []
    p = run(tmp_path, code, on_output=totals.append)
    assert 1 <= len(totals) <= p.seconds + 1 and totals == sorted(totals)


def test_orphans_of_a_finished_process_are_killed(tmp_path):
    # Parent and grandparent exit at once, so nothing links the sleeper back to the child we started.
    sleeper = "import os,time,pathlib; pathlib.Path('pid').write_text(str(os.getpid())); time.sleep(60)"
    middle = f"import subprocess,sys; subprocess.Popen([sys.executable, '-c', {sleeper!r}])"
    code = (
        "import os,subprocess,sys,time\n"
        f"subprocess.run([sys.executable, '-c', {middle!r}])\n"
        "while not os.path.exists('pid') or not open('pid').read(): time.sleep(0.02)\n"
    )
    assert run(tmp_path, code, timeout=30).exit_code == 0
    pid = int((tmp_path / "pid").read_text())
    try:
        psutil.Process(pid).wait(5)
    except psutil.NoSuchProcess:
        pass
    assert not psutil.pid_exists(pid)


def test_start_is_reported_even_for_a_process_that_ends_at_once(tmp_path):
    seen = []
    run(tmp_path, "pass", on_start=lambda pid, started: seen.append((pid, started)))
    assert seen and seen[0][1] > 0
