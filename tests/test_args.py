import json

import pytest

from codex_cli_mcp import server


def test_toml_value():
    assert server.toml_value(True) == "true"
    assert server.toml_value(3) == "3"
    assert server.toml_value("a\"b") == '"a\\"b"'
    assert server.toml_value(["x", 1]) == '["x", 1]'
    assert server.toml_value({"k": False}) == '{"k" = false}'
    with pytest.raises(ValueError):
        server.toml_value(object())


def test_exec_args_follow_config_by_default(tmp_path):
    args = server.build_run_args("exec", tmp_path, {"cwd": "C:/w"})
    assert "-s" not in args
    assert not any(a.startswith("approval_policy=") for a in args)
    assert args[:2] == ["--json", "-o"]
    assert ["-C", "C:/w"] == args[args.index("-C"): args.index("-C") + 2]
    assert "--skip-git-repo-check" in args


def test_env_defaults_apply(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_CLI_MCP_DEFAULT_SANDBOX", "danger-full-access")
    monkeypatch.setenv("CODEX_CLI_MCP_DEFAULT_APPROVAL", "never")
    exec_args = server.build_run_args("exec", tmp_path, {})
    assert exec_args[exec_args.index("-s") + 1] == "danger-full-access"
    assert 'approval_policy="never"' in exec_args
    resume_args = server.build_run_args("resume", tmp_path, {})
    assert "-s" not in resume_args
    assert 'sandbox_mode="danger-full-access"' in resume_args


def test_explicit_value_beats_env(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_CLI_MCP_DEFAULT_SANDBOX", "danger-full-access")
    args = server.build_run_args("exec", tmp_path, {"sandbox": "read-only", "approval_policy": "on-request"})
    assert args[args.index("-s") + 1] == "read-only"
    assert 'approval_policy="on-request"' in args


def test_invalid_env_default_is_rejected(monkeypatch):
    monkeypatch.setenv("CODEX_CLI_MCP_DEFAULT_SANDBOX", "everything")
    with pytest.raises(ValueError):
        server.default_sandbox()


def test_exec_only_flags_are_not_sent_to_resume(tmp_path):
    opts = {"cwd": "/w", "profile": "p", "add_dirs": ["/x"], "approve_for_me": True, "oss": True}
    args = server.build_run_args("resume", tmp_path, opts)
    for flag in ("-C", "-p", "--add-dir", "--approve-for-me", "--oss"):
        assert flag not in args


def test_review_has_no_images(tmp_path):
    args = server.build_run_args("review", tmp_path, {"images": ["a.png"]})
    assert "-i" not in args


def test_misc_options(tmp_path):
    opts = {"model": "m", "reasoning_effort": "high", "web_search": "live", "config": {"a.b": 1},
            "enable_features": ["f1"], "disable_features": ["f2"], "images": ["i.png"], "worktree": True,
            "ephemeral": True, "strict_config": True, "remote": "ws://h", "remote_auth_token_env": "TOK",
            "skip_git_repo_check": False}
    args = server.build_run_args("exec", tmp_path, opts)
    assert ["-m", "m"] == args[args.index("-m"): args.index("-m") + 2]
    for expected in ('model_reasoning_effort="high"', 'web_search="live"', "a.b=1", "--worktree",
                     "--ephemeral", "--strict-config", "--remote-auth-token-env"):
        assert expected in args
    assert "--skip-git-repo-check" not in args


@pytest.mark.parametrize("schema", [{"type": "object"}, '{"type": "object"}'])
def test_output_schema_written_to_job_dir(tmp_path, schema):
    args = server.build_run_args("exec", tmp_path, {"output_schema": schema})
    path = args[args.index("--output-schema") + 1]
    assert json.loads(open(path, encoding="utf-8").read()) == {"type": "object"}


def test_output_schema_path_passed_through(tmp_path):
    args = server.build_run_args("exec", tmp_path, {"output_schema": "/some/schema.json"})
    assert args[args.index("--output-schema") + 1] == "/some/schema.json"


def test_codex_base_python_override(monkeypatch):
    monkeypatch.setenv("CODEX_BIN", "/x/fake.py")
    base = server.codex_base()
    assert base[-1] == "/x/fake.py" and len(base) == 2


def test_codex_base_missing(monkeypatch):
    monkeypatch.delenv("CODEX_BIN", raising=False)
    monkeypatch.setattr(server.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError):
        server.codex_base()


def test_blank_to_none():
    assert server._blank_to_none("") is None
    assert server._blank_to_none("  ") is None
    assert server._blank_to_none("x") == "x"
    assert server._blank_to_none(0) == 0
