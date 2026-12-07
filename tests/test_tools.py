"""End-to-end tool tests against the fake codex (tests/fake_codex.py)."""

import json
import os
import time

import pytest

from codex_cli_mcp import jobs, server


async def test_codex_run_reports_everything(work):
    res = await server.codex(prompt="hello\n\"quoted\" line 2", cwd=str(work), wait_sec=30)
    assert res["success"] and res["status"] == "completed"
    assert res["session_id"] == "00000000-0000-0000-0000-000000000001"
    assert res["final_message"] == 'echo: hello\n"quoted" line 2'  # multi-line prompt arrives intact
    assert res["commands"][0]["command"] == "ls"
    assert res["file_changes"] == [{"path": "a.txt", "kind": "add"}]
    assert res["usage"]["input_tokens"] == 10
    argv = json.loads((work / "argv.json").read_text())
    assert argv[0] == "exec" and argv[-1] == "-"


async def test_session_id_on_codex_resumes(work):
    await server.codex(prompt="again", cwd=str(work), session_id="abc-123", wait_sec=30)
    argv = json.loads((work / "argv.json").read_text())
    assert argv[:2] == ["exec", "resume"] and argv[-2:] == ["abc-123", "-"]


async def test_blank_session_id_starts_new_session(work):
    await server.codex(prompt="x", cwd=str(work), session_id="", wait_sec=30)
    assert json.loads((work / "argv.json").read_text())[1] != "resume"


async def test_continue_requires_session_or_last(work):
    res = await server.codex_continue(prompt="x", cwd=str(work))
    assert res["success"] is False and "session_id" in res["error"]
    res = await server.codex_continue(prompt="x", cwd=str(work), last=True, all_dirs=True, wait_sec=30)
    assert res["success"]
    argv = json.loads((work / "argv.json").read_text())
    assert "--last" in argv and "--all" in argv


async def test_fork_and_review_argv(work):
    await server.codex_fork(session_id="sid", prompt="try b", cwd=str(work), wait_sec=30)
    assert json.loads((work / "argv.json").read_text())[:2] == ["exec", "fork"]
    res = await server.codex_review(cwd=str(work), uncommitted=True, base="main")
    assert res["success"] is False
    await server.codex_review(cwd=str(work), commit="abc", title="t", wait_sec=30)
    argv = json.loads((work / "argv.json").read_text())
    assert argv[:2] == ["exec", "review"] and "--commit" in argv and "--skip-git-repo-check" not in argv


async def test_failure_and_transient_errors(work):
    res = await server.codex(prompt="FAIL", cwd=str(work), wait_sec=30)
    assert res["success"] is False and res["errors"] == ["boom"] and "stderr_tail" in res
    res = await server.codex(prompt="RECONNECT", cwd=str(work), wait_sec=30)
    assert res["success"] is True and res["warnings"] == ["Reconnecting... 1/5"]


async def test_lingering_codex_is_stopped_after_completion(work):
    started = time.time()
    res = await server.codex(prompt="LINGER", cwd=str(work), wait_sec=30)
    assert res["success"] and time.time() - started < 20


async def test_background_lifecycle(work):
    started = await server.codex_start(prompt="SLEEP", cwd=str(work))
    assert started["status"] == "running"
    job_id = started["job_id"]
    assert server.codex_status(job_id)["status"] == "running"
    assert any(j["job_id"] == job_id for j in server.codex_jobs(status="running")["jobs"])
    assert server.codex_cancel(job_id)["status"] == "cancelled"
    assert server.codex_result(job_id)["success"] is False


async def test_wait_and_read(work):
    started = await server.codex_start(prompt="quick", cwd=str(work))
    res = await server.codex_wait(started["job_id"], seconds=30)
    assert res["success"]
    page = server.codex_read(started["job_id"], since=0, limit=2)
    assert page["events"][0]["type"] == "thread.started" and page["next"] == 2


async def test_wait_timeout_returns_running_job(work):
    res = await server.codex(prompt="SLEEP", cwd=str(work), wait_sec=1)
    assert res["status"] == "running" and res["job_id"] and "note" in res
    server.codex_cancel(res["job_id"])


async def test_bad_cwd(tmp_path):
    res = await server.codex(prompt="x", cwd=str(tmp_path / "missing"))
    assert res["success"] is False


def test_simple_commands():
    assert server.codex_login_status() == {"success": True, "output": "Logged in using ChatGPT"}
    v = server.codex_version()
    assert v["codex_version"] == "codex-cli 0.0.0-fake" and v["default_sandbox"] == "(from Codex config)"


def _codex_home():
    from pathlib import Path
    return Path(os.environ["CODEX_HOME"])


def test_sessions_dedupe_and_query():
    rows = [
        {"id": "s1", "thread_name": "Old name", "updated_at": "2026-01-01T00:00:00Z"},
        {"id": "s2", "thread_name": "Other", "updated_at": "2026-01-02T00:00:00Z"},
        {"id": "s1", "thread_name": "New name", "updated_at": "2026-01-03T00:00:00Z"},
    ]
    (_codex_home() / "session_index.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    res = server.codex_sessions()
    assert res["total"] == 2 and res["sessions"][0]["thread_name"] == "New name"
    assert server.codex_sessions(query="other")["sessions"][0]["id"] == "s2"


SID = "11111111-2222-3333-4444-555555555555"


def _write_rollout():
    d = _codex_home() / "sessions" / "2026" / "01" / "01"
    d.mkdir(parents=True)
    rows = [
        {"type": "session_meta", "payload": {"id": SID}},
        {"type": "response_item", "timestamp": "t1", "payload": {"type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "<environment_context>x</environment_context>"}]}},
        {"type": "response_item", "timestamp": "t2", "payload": {"type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "what is 2+2?"}]}},
        {"type": "response_item", "timestamp": "t3", "payload": {"type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "4"}]}},
        {"type": "event_msg", "timestamp": "t4", "payload": {"type": "token_count", "rate_limits": {
            "primary": {"used_percent": 3.0, "window_minutes": 300, "resets_at": 1796672338},
            "secondary": {"used_percent": 0.0, "window_minutes": 10080, "resets_at": 1797259164}}}},
    ]
    (d / f"rollout-2026-01-01T00-00-00-{SID}.jsonl").write_text("\n".join(json.dumps(r) for r in rows),
                                                                 encoding="utf-8")


def test_session_messages():
    _write_rollout()
    res = server.codex_session_messages(SID)
    assert [m["text"] for m in res["messages"]] == ["what is 2+2?", "4"]
    assert server.codex_session_messages(SID, include_context=True)["total"] == 3
    assert server.codex_session_messages("../../etc")["success"] is False


def test_usage():
    assert server.codex_usage()["success"] is False
    _write_rollout()
    res = server.codex_usage()
    assert res["success"] and res["observed_at"] == "t4"
    assert res["rate_limits"]["primary"]["window"] == "5h"
    assert res["rate_limits"]["primary"]["resets_at"].startswith("2026-")


def test_delete_requires_confirm():
    assert server.codex_session_delete("s1")["success"] is False


def test_purge_tool():
    with pytest.raises(ValueError):
        server.codex_purge_jobs(0)
    assert jobs.jobs_root().exists()
