"""Detached background jobs that survive MCP server restarts.

Every Codex run is executed by a small runner process (this file run as a
script) that owns the child process and records its outcome on disk. The MCP
server only reads those files, so a restarted server can still report on,
wait for, or cancel jobs started earlier.

Job layout: <CODEX_CLI_MCP_HOME or ~/.codex-cli-mcp>/jobs/<job_id>/
    meta.json    written by the server when the job is created
    stdin.txt    text fed to the child's stdin
    runner.json  {"runner_pid", "child_pid", "started_at"}  (runner)
    stdout.txt   child stdout (Codex JSONL events)
    stderr.txt   child stderr
    exit.json    {"exit_code", "finished_at", ...}           (runner, or cancel)
    cancel.flag  created by cancel_job
Each file has a single writer, and status is derived from which files exist.

This module deliberately imports nothing from the package so that the runner
can be started as ``python jobs.py run-job <dir>`` with no import setup.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

IS_WINDOWS = os.name == "nt"

STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
STATUS_TIMED_OUT = "timed_out"
STATUS_LOST = "lost"  # the runner died without recording an outcome
FINISHED = {STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED, STATUS_TIMED_OUT, STATUS_LOST}


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def home_dir() -> Path:
    override = os.environ.get("CODEX_CLI_MCP_HOME")
    return Path(override).expanduser() if override else Path.home() / ".codex-cli-mcp"


def jobs_root() -> Path:
    root = home_dir() / "jobs"
    root.mkdir(parents=True, exist_ok=True)
    return root


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def tail_text(path: Path, max_chars: int = 4000) -> str:
    try:
        data = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return data if len(data) <= max_chars else "…" + data[-max_chars:]


# ---------------------------------------------------------------------------
# Process helpers
# ---------------------------------------------------------------------------


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if IS_WINDOWS:
        process_query_limited_information = 0x1000
        still_active = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # a zombie still answers kill(0); treat it as dead
        with open(f"/proc/{pid}/stat", encoding="ascii") as fh:
            return fh.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


def kill_tree(pid: int | None) -> None:
    """Kill a process and all of its descendants."""
    if not pid:
        return
    if IS_WINDOWS:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=subprocess.CREATE_NO_WINDOW)
        return
    import signal
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except OSError:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _new_group_kwargs(detached: bool) -> dict[str, Any]:
    if IS_WINDOWS:
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        if detached:
            flags |= subprocess.DETACHED_PROCESS
        return {"creationflags": flags}
    return {"start_new_session": True}


def run_simple(argv: list[str], *, cwd: str | None = None, timeout: int = 120,
               stdin_text: str | None = None, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Run a short command to completion and capture its output."""
    kwargs: dict[str, Any] = {}
    if IS_WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        proc = subprocess.run(
            argv, cwd=cwd, input=stdin_text if stdin_text is not None else "",
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=env, check=False, **kwargs,
        )
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else ""
        err = exc.stderr if isinstance(exc.stderr, str) else ""
        return {"exit_code": None, "timed_out": True, "stdout": out, "stderr": err}
    except OSError as exc:
        return {"exit_code": None, "stdout": "", "stderr": "", "error": f"failed to start {argv[0]!r}: {exc}"}
    return {"exit_code": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}


# ---------------------------------------------------------------------------
# Job store
# ---------------------------------------------------------------------------


def new_job_id() -> str:
    return f"job_{datetime.now().strftime('%Y%m%d-%H%M%S')}_{uuid.uuid4().hex[:6]}"


def job_dir(job_id: str) -> Path:
    """Resolve a full job id or a unique prefix of one."""
    if not job_id or any(sep in job_id for sep in ("/", "\\", "..")):
        raise ValueError(f"invalid job_id {job_id!r}")
    root = jobs_root()
    exact = root / job_id
    if exact.is_dir():
        return exact
    matches = [p for p in root.iterdir() if p.is_dir() and p.name.startswith(job_id)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ValueError(f"unknown job_id {job_id!r}")
    raise ValueError(f"job_id prefix {job_id!r} matches {len(matches)} jobs; give more characters")


def prepare_job(kind: str, extra: dict[str, Any] | None = None) -> Path:
    """Create a job directory; callers may add files to it before start_job."""
    job_id = new_job_id()
    d = jobs_root() / job_id
    d.mkdir(parents=True)
    write_json(d / "meta.json", {"job_id": job_id, "kind": kind, "created_at": now_iso(), **(extra or {})})
    return d


def start_job(d: Path, argv: list[str], *, cwd: str, stdin_text: str = "", timeout_sec: int = 0,
              done_markers: list[str] | None = None, done_grace_sec: float = 10.0,
              env: dict[str, str] | None = None) -> None:
    """Start the runner for a prepared job and return once it has registered.

    done_markers: substrings of a stdout line that mean the work is finished. If the
    child is still alive done_grace_sec after one appears, it is killed and the job
    is recorded as finished normally. This guards against CLIs that linger after
    printing their final event.
    """
    meta = read_json(d / "meta.json") or {}
    meta.update({"argv": argv, "cwd": cwd, "timeout_sec": timeout_sec,
                 "done_markers": done_markers or [], "done_grace_sec": done_grace_sec})
    if env:
        meta["env"] = env
    write_json(d / "meta.json", meta)
    (d / "stdin.txt").write_text(stdin_text, encoding="utf-8")
    subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "run-job", str(d)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        cwd=str(d), close_fds=True, **_new_group_kwargs(detached=True),
    )
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not (d / "runner.json").exists():
        time.sleep(0.05)


def job_status(d: Path) -> dict[str, Any]:
    meta = read_json(d / "meta.json") or {}
    runner = read_json(d / "runner.json") or {}
    exit_info = read_json(d / "exit.json")
    cancelled = (d / "cancel.flag").exists()
    if exit_info is not None:
        if cancelled:
            status = STATUS_CANCELLED
        elif exit_info.get("timed_out"):
            status = STATUS_TIMED_OUT
        elif exit_info.get("start_error"):
            status = STATUS_FAILED
        else:
            status = STATUS_COMPLETED if exit_info.get("exit_code") == 0 else STATUS_FAILED
    elif not runner:
        status = STATUS_RUNNING if time.time() - d.stat().st_mtime < 15 else STATUS_LOST
    elif pid_alive(runner.get("runner_pid")):
        status = STATUS_RUNNING
    else:
        status = STATUS_CANCELLED if cancelled else STATUS_LOST
    result: dict[str, Any] = {
        "job_id": meta.get("job_id", d.name),
        "kind": meta.get("kind"),
        "status": status,
        "cwd": meta.get("cwd"),
        "created_at": meta.get("created_at"),
        "started_at": runner.get("started_at"),
        "finished_at": (exit_info or {}).get("finished_at"),
        "exit_code": (exit_info or {}).get("exit_code"),
    }
    for key in ("prompt_preview", "session_ref"):
        if meta.get(key):
            result[key] = meta[key]
    if exit_info and exit_info.get("start_error"):
        result["error"] = exit_info["start_error"]
    if exit_info and exit_info.get("stopped_after_done"):
        result["note_runner"] = "child was stopped after it reported completion"
    return result


def is_finished(d: Path) -> bool:
    return job_status(d)["status"] in FINISHED


async def wait_job(d: Path, seconds: float,
                   on_tick: Callable[[float], Any] | None = None, tick_every: float = 2.0) -> bool:
    """Wait up to `seconds` for the job to finish; returns True if it finished.

    on_tick(elapsed) is awaited (if it returns an awaitable) every tick_every seconds.
    """
    start = time.monotonic()
    deadline = start + max(0.0, seconds)
    last_tick = start
    while True:
        if is_finished(d):
            return True
        now = time.monotonic()
        if now >= deadline:
            return False
        if on_tick is not None and now - last_tick >= tick_every:
            last_tick = now
            res = on_tick(now - start)
            if asyncio.iscoroutine(res):
                await res
        await asyncio.sleep(min(0.5, max(0.05, deadline - now)))


def cancel_job(d: Path) -> dict[str, Any]:
    before = job_status(d)
    if before["status"] in FINISHED:
        return {"job_id": before["job_id"], "signalled": False, "status": before["status"]}
    (d / "cancel.flag").write_text(now_iso(), encoding="utf-8")
    runner = read_json(d / "runner.json") or {}
    kill_tree(runner.get("child_pid"))
    kill_tree(runner.get("runner_pid"))
    time.sleep(0.5)
    if not (d / "exit.json").exists():
        write_json(d / "exit.json", {"exit_code": None, "finished_at": now_iso(), "cancelled": True})
    return {"job_id": before["job_id"], "signalled": True, "status": job_status(d)["status"]}


def list_jobs(limit: int = 20, status: str | None = None) -> list[dict[str, Any]]:
    dirs = sorted((p for p in jobs_root().iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)
    out: list[dict[str, Any]] = []
    for d in dirs:
        st = job_status(d)
        if status and st["status"] != status:
            continue
        out.append(st)
        if limit and len(out) >= limit:
            break
    return out


def purge_jobs(days: int) -> dict[str, Any]:
    if days < 1:
        raise ValueError("days must be >= 1")
    cutoff = time.time() - days * 86400
    removed: list[str] = []
    for d in list(jobs_root().iterdir()):
        if not d.is_dir() or d.stat().st_mtime >= cutoff:
            continue
        if job_status(d)["status"] == STATUS_RUNNING:
            continue
        shutil.rmtree(d, ignore_errors=True)
        removed.append(d.name)
    remaining = sum(1 for p in jobs_root().iterdir() if p.is_dir())
    return {"removed": removed, "removed_count": len(removed), "remaining": remaining}


def read_lines(path: Path, since: int = 0, limit: int = 200) -> dict[str, Any]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    since = max(0, since)
    chunk = lines[since: since + limit] if limit else lines[since:]
    events: list[Any] = []
    for line in chunk:
        try:
            events.append(json.loads(line))
        except ValueError:
            events.append(line)
    return {"since": since, "next": since + len(chunk), "total": len(lines), "events": events}


def iter_json_lines(path: Path):
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    yield obj
    except OSError:
        return


# ---------------------------------------------------------------------------
# Runner (runs in its own detached process)
# ---------------------------------------------------------------------------


def _runner_main(d: Path) -> int:
    meta = read_json(d / "meta.json") or {}
    argv: list[str] = meta["argv"]
    timeout = float(meta.get("timeout_sec") or 0)
    markers = [m.encode("utf-8") for m in meta.get("done_markers") or []]
    grace = float(meta.get("done_grace_sec") or 10)
    env = os.environ.copy()
    env.update(meta.get("env") or {})
    stdout_path = d / "stdout.txt"
    with (d / "stdin.txt").open("rb") as fin, stdout_path.open("wb") as fout, \
            (d / "stderr.txt").open("wb") as ferr:
        try:
            child = subprocess.Popen(argv, cwd=meta.get("cwd") or None, stdin=fin, stdout=fout,
                                     stderr=ferr, env=env, **_new_group_kwargs(detached=False))
        except OSError as exc:
            write_json(d / "runner.json", {"runner_pid": os.getpid(), "child_pid": None, "started_at": now_iso()})
            write_json(d / "exit.json", {"exit_code": None, "finished_at": now_iso(),
                                         "start_error": f"failed to start {argv[0]!r}: {exc}"})
            return 1
        write_json(d / "runner.json", {"runner_pid": os.getpid(), "child_pid": child.pid, "started_at": now_iso()})
        started = time.monotonic()
        timed_out = stopped_after_done = False
        done_at: float | None = None
        pos = 0
        tail = b""
        while True:
            try:
                code = child.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                pass
            now = time.monotonic()
            if timeout and now - started > timeout:
                timed_out = True
                kill_tree(child.pid)
                code = child.wait()
                break
            if markers and done_at is None:
                try:
                    with stdout_path.open("rb") as fh:
                        fh.seek(pos)
                        chunk = fh.read()
                except OSError:
                    chunk = b""
                pos += len(chunk)
                window = tail + chunk
                if any(m in window for m in markers):
                    done_at = now
                tail = window[-4096:]
            if done_at is not None and now - done_at > grace:
                stopped_after_done = True
                kill_tree(child.pid)
                child.wait()
                code = 0
                break
    write_json(d / "exit.json", {"exit_code": code, "finished_at": now_iso(), "timed_out": timed_out,
                                 "stopped_after_done": stopped_after_done})
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "run-job":
        sys.exit(_runner_main(Path(sys.argv[2])))
    print("usage: jobs.py run-job <job_dir>", file=sys.stderr)
    sys.exit(2)
