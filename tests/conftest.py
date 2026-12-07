import sys
from pathlib import Path

import pytest

FAKE_CODEX = Path(__file__).with_name("fake_codex.py")


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    """Point every path the server touches at a temporary directory."""
    monkeypatch.setenv("CODEX_CLI_MCP_HOME", str(tmp_path / "mcp-home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("CODEX_BIN", str(FAKE_CODEX))
    monkeypatch.setenv("CODEX_CLI_MCP_DONE_GRACE_SEC", "1")
    for name in ("CODEX_CLI_MCP_DEFAULT_SANDBOX", "CODEX_CLI_MCP_DEFAULT_APPROVAL", "CODEX_CLI_MCP_WAIT_SEC"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "codex-home").mkdir()
    work = tmp_path / "work"
    work.mkdir()
    return work


@pytest.fixture
def work(isolated_env):
    return isolated_env


@pytest.fixture
def python_exe():
    return sys.executable
