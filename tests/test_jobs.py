import asyncio
import sys
import time

import pytest

from codex_cli_mcp import jobs


def _start(argv, work, **kw):
    d = jobs.prepare_job("test")
    jobs.start_job(d, argv, cwd=str(work), **kw)
    return d


def _wait(d, seconds=30):
    return asyncio.run(jobs.wait_job(d, seconds))


def test_completed_job_captures_stdout_and_stdin(work):
    d = _start([sys.executable, "-c", "import sys; print(sys.stdin.read().upper())"], work, stdin_text="hi")
    assert _wait(d)
    st = jobs.job_status(d)
    assert st["status"] == jobs.STATUS_COMPLETED and st["exit_code"] == 0
    assert (d / "stdout.txt").read_text().strip() == "HI"


def test_failed_job(work):
    d = _start([sys.executable, "-c", "import sys; sys.exit(3)"], work)
    assert _wait(d)
    assert jobs.job_status(d)["status"] == jobs.STATUS_FAILED
    assert jobs.job_status(d)["exit_code"] == 3


def test_start_error_is_reported(work):
    d = _start(["definitely-not-a-real-binary-xyz"], work)
    assert _wait(d)
    st = jobs.job_status(d)
    assert st["status"] == jobs.STATUS_FAILED and "failed to start" in st["error"]


def test_timeout(work):
    d = _start([sys.executable, "-c", "import time; time.sleep(30)"], work, timeout_sec=1)
    assert _wait(d, 20)
    assert jobs.job_status(d)["status"] == jobs.STATUS_TIMED_OUT


def test_cancel_kills_the_child(work):
    d = _start([sys.executable, "-c", "import time; time.sleep(60)"], work)
    assert jobs.job_status(d)["status"] == jobs.STATUS_RUNNING
    child = jobs.read_json(d / "runner.json")["child_pid"]
    res = jobs.cancel_job(d)
    assert res["signalled"] and res["status"] == jobs.STATUS_CANCELLED
    deadline = time.time() + 10
    while jobs.pid_alive(child) and time.time() < deadline:
        time.sleep(0.2)
    assert not jobs.pid_alive(child)
    assert jobs.cancel_job(d)["signalled"] is False


def test_child_lingering_after_done_marker_is_stopped(work):
    code = "import time; print('DONE-MARKER', flush=True); time.sleep(60)"
    d = _start([sys.executable, "-c", code], work, done_markers=["DONE-MARKER"], done_grace_sec=0.5)
    started = time.time()
    assert _wait(d, 20)
    assert time.time() - started < 15
    st = jobs.job_status(d)
    assert st["status"] == jobs.STATUS_COMPLETED and st.get("note_runner")


def test_wait_returns_false_while_running_and_ticks(work):
    d = _start([sys.executable, "-c", "import time; time.sleep(5)"], work)
    ticks = []
    assert asyncio.run(jobs.wait_job(d, 1.2, on_tick=ticks.append, tick_every=0.3)) is False
    assert ticks
    jobs.cancel_job(d)


def test_job_dir_prefix_and_validation(work):
    d = _start([sys.executable, "-c", "pass"], work)
    _wait(d)
    assert jobs.job_dir(d.name[:-2]) == d
    for bad in ("", "../x", "a/b"):
        with pytest.raises(ValueError):
            jobs.job_dir(bad)
    with pytest.raises(ValueError):
        jobs.job_dir("job_does_not_exist")


def test_list_read_and_purge(work):
    d = _start([sys.executable, "-c", "print('{\"a\": 1}'); print('plain')"], work)
    _wait(d)
    listed = jobs.list_jobs()
    assert listed[0]["job_id"] == d.name
    page = jobs.read_lines(d / "stdout.txt", 0, 1)
    assert page["events"] == [{"a": 1}] and page["next"] == 1 and page["total"] == 2
    with pytest.raises(ValueError):
        jobs.purge_jobs(0)
    assert jobs.purge_jobs(1)["removed_count"] == 0


@pytest.mark.skipif(sys.platform != "win32", reason="只有 Windows 会弹出控制台窗口")
def test_runner_has_no_console_window(work, monkeypatch):
    """后台进程（经虚拟环境的 python.exe 启动）不能带有控制台窗口。"""
    probe = work / "probe.py"
    probe.write_text("import ctypes, pathlib, sys\n"
                     "pathlib.Path(sys.argv[2], 'window.txt').write_text(str(ctypes.windll.kernel32.GetConsoleWindow()))\n")
    monkeypatch.setattr(jobs, "__file__", str(probe))
    d = _start([sys.executable, "-c", ""], work)
    end = time.monotonic() + 15
    while time.monotonic() < end and not ((d / "window.txt").exists() and (d / "window.txt").read_text()):
        time.sleep(0.05)
    assert (d / "window.txt").read_text() == "0"
