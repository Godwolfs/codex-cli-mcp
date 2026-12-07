# codex-cli-mcp

[English](README.md) | [简体中文](README.zh-CN.md)

**A tool that lets other models and agent harnesses on your computer call GPT models through your local Codex CLI.**

codex-cli-mcp is a [Model Context Protocol](https://modelcontextprotocol.io) server that wraps the `codex` command on your machine. Any MCP client can use it: Claude Code, the Antigravity CLI (`agy`, with Gemini, Claude or other models), or another agent or harness. Through it, the model you are already using can hand a task to GPT, ask it a question, keep a multi-turn conversation with it in one Codex session, get a code review from it, or run long Codex jobs in the background, and get the results back as structured data.

```
Claude Code / Antigravity CLI (agy) / other models and harnesses
        │  MCP (stdio)
        ▼
  codex-cli-mcp  ──►  codex exec / resume / fork / review / …  ──►  GPT models
        ▲                                                            │
        └──────────── final reply, commands, file changes, usage ◄───┘
```

> This is an unofficial community project. It is not affiliated with or endorsed by OpenAI, Anthropic or Google.
> It uses your own Codex CLI login (ChatGPT plan or API key); usage counts against that account.

## Features

- **Conversations between models.** `codex` returns a `session_id`. Pass it back (or call `codex_continue`) to keep talking to GPT in the same session, with its context. `codex_fork` branches a session to try an alternative.
- **Code review.** `codex_review` runs `codex exec review` on uncommitted changes, against a base branch, or on a commit.
- **Background jobs.** `codex_start` returns a `job_id` at once. Follow it with `codex_status`, `codex_wait`, `codex_read` (raw events), `codex_result` and `codex_cancel`. Jobs run in a detached process and survive a restart of the MCP server.
- **Structured results.** Each run reports the final message, all agent messages, the commands run with exit codes, file changes, web searches, todo lists, token usage, errors and warnings.
- **Session history.** List local Codex sessions, read their messages, archive or delete them.
- **Environment tools.** Rate-limit usage (5-hour and weekly windows), models, `codex doctor`, login status, feature flags, Codex's MCP servers and plugins, and running a command in Codex's sandbox.
- **Codex Cloud.** Submit, list, inspect, diff and apply Codex Cloud tasks.
- **Everything else.** `codex_cli` runs any other `codex` subcommand.
- **Works on Windows.** Prompts go over stdin, so quotes, newlines and long prompts arrive intact; the npm `.cmd` shim is bypassed.

## Requirements

- [Codex CLI](https://github.com/openai/codex), installed and logged in (`codex login`).
- [uv](https://docs.astral.sh/uv/) to run the server with `uvx`, or Python 3.12+.
- An MCP client that supports stdio servers: Claude Code, the Antigravity CLI (`agy`), or another.

Check Codex first:

```bash
codex --version
codex login status
```

## Install

Your MCP client starts the server. The commands below register it under the name `codex`. Decide on permissions first (see [Permissions](#permissions)); without extra settings, Codex follows your `config.toml`.

### Claude Code

```bash
claude mcp add codex -s user -- uvx --from git+https://github.com/Godwolfs/codex-cli-mcp codex-cli-mcp
```

With full access (Codex may run any command and write anywhere, without asking):

```bash
claude mcp add codex -s user -e CODEX_CLI_MCP_DEFAULT_SANDBOX=danger-full-access -e CODEX_CLI_MCP_DEFAULT_APPROVAL=never -- uvx --from git+https://github.com/Godwolfs/codex-cli-mcp codex-cli-mcp
```

Start a new Claude Code session and ask, for example, *"Ask codex to review my uncommitted changes"* or *"Discuss this design with GPT and tell me where you two disagree."* The tools appear as `mcp__codex__codex`, `mcp__codex__codex_review`, and so on.

### Antigravity CLI (agy)

```bash
agy mcp add codex uvx --from git+https://github.com/Godwolfs/codex-cli-mcp codex-cli-mcp
```

With full access:

```bash
agy mcp add --env CODEX_CLI_MCP_DEFAULT_SANDBOX=danger-full-access --env CODEX_CLI_MCP_DEFAULT_APPROVAL=never codex uvx --from git+https://github.com/Godwolfs/codex-cli-mcp codex-cli-mcp
```

`agy mcp add` takes its flags before the server name. Check the result with `agy mcp list`, and remove it with `agy mcp remove codex`. Then Gemini (or another model you run in agy) can call GPT, for example:

```bash
agy --print="Use the codex tool to ask GPT to review the design in docs/design.md, then summarize its points."
```

Add `--dangerously-skip-permissions` to let agy call MCP tools without asking.

### Other MCP clients

Most clients accept an entry like this:

```json
{
  "mcpServers": {
    "codex": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/Godwolfs/codex-cli-mcp", "codex-cli-mcp"],
      "env": {}
    }
  }
}
```

To pin a release, use `git+https://github.com/Godwolfs/codex-cli-mcp@v0.1.0`.

### From a local checkout

```bash
git clone https://github.com/Godwolfs/codex-cli-mcp
cd codex-cli-mcp
uv sync
```

Then register `<checkout>/.venv/bin/codex-cli-mcp` (Windows: `<checkout>\.venv\Scripts\codex-cli-mcp.exe`) as the command in your client.

## Permissions

By default the server passes no sandbox or approval flags, so Codex follows your `~/.codex/config.toml`. You can override that at three levels:

| Level | How |
| --- | --- |
| Per call | `sandbox`: `read-only`, `workspace-write`, `danger-full-access`. `approval_policy`: `untrusted`, `on-failure`, `on-request`, `never`. Or `dangerously_bypass_approvals_and_sandbox`. |
| Server default | `CODEX_CLI_MCP_DEFAULT_SANDBOX` and `CODEX_CLI_MCP_DEFAULT_APPROVAL` in the client's MCP config. |
| Codex config | `sandbox_mode` and `approval_policy` in `config.toml`. |

A value in the call wins over the env var, and the env var wins over `config.toml`.

Codex runs non-interactively here, so it cannot stop and ask you. Under an approval policy other than `never`, a command that needs approval fails instead of waiting. `danger-full-access` with `never` lets Codex run any command and change any file your user account can change. Use it only where you accept that.

## Tools

| Group | Tool | What it does |
| --- | --- | --- |
| Run | `codex` | Run a task (`codex exec`) and wait for the result. Pass `session_id` to continue a session. |
| | `codex_start` | Start a task in the background; returns a `job_id`. |
| | `codex_continue` | Continue a session (`codex exec resume`) by id, or the most recent one with `last`. |
| | `codex_fork` | Copy a session into a new one and continue there (`codex exec fork`). |
| | `codex_review` | Code review (`codex exec review`) of uncommitted changes, a base branch or a commit. |
| | `codex_queue` | Queue a message for an existing session (`codex queue`). |
| Jobs | `codex_status` | Status of a job and its `session_id`. |
| | `codex_wait` | Wait for a job, then return its result. |
| | `codex_result` | Final message, replies, commands, file changes, usage, errors. |
| | `codex_read` | Raw JSONL events of a job, paged. |
| | `codex_cancel` | Stop a job and its child processes. |
| | `codex_jobs` | List jobs, newest first. |
| | `codex_purge_jobs` | Delete job records older than N days. |
| Sessions | `codex_sessions` | List local Codex sessions. |
| | `codex_session_messages` | User and assistant messages of a session. |
| | `codex_session_archive` | Archive or unarchive a session. |
| | `codex_session_delete` | Delete a session permanently (requires `confirm`). |
| Environment | `codex_usage` | Rate-limit usage as of the last Codex turn. |
| | `codex_models` | Available models and reasoning efforts. |
| | `codex_doctor` | `codex doctor` diagnostics. |
| | `codex_login_status` | Login status. |
| | `codex_version` | Codex version, how it is invoked, effective defaults. |
| | `codex_features` / `codex_feature_set` | List feature flags / enable or disable one in `config.toml`. |
| | `codex_mcp_servers` | MCP servers configured for Codex. |
| | `codex_plugins` | Codex plugins. |
| | `codex_sandbox_exec` | Run a command inside Codex's sandbox. |
| Cloud | `codex_cloud_exec`, `codex_cloud_list`, `codex_cloud_status`, `codex_cloud_diff`, `codex_cloud_apply` | Manage Codex Cloud tasks. |
| Other | `codex_cli` | Run any other `codex` subcommand. |

The run tools also accept `model`, `reasoning_effort`, `profile`, `config` (`-c` overrides), `images`, `add_dirs`, `output_schema`, `web_search`, `enable_features` / `disable_features`, `worktree`, `ephemeral`, `timeout_sec` and more; your client shows the full schema.

Codex cannot see your client's conversation, so the prompt must contain everything it needs.

## Configuration

| Env var | Default | Meaning |
| --- | --- | --- |
| `CODEX_CLI_MCP_DEFAULT_SANDBOX` | unset (Codex config) | Default `sandbox` for runs. |
| `CODEX_CLI_MCP_DEFAULT_APPROVAL` | unset (Codex config) | Default `approval_policy` for runs. |
| `CODEX_CLI_MCP_WAIT_SEC` | `1800` | How long `codex`, `codex_continue`, `codex_fork` and `codex_review` wait before returning a running `job_id`. Keep it below your client's tool-call timeout. |
| `CODEX_CLI_MCP_DONE_GRACE_SEC` | `10` | Seconds a Codex process may stay alive after its final event before it is stopped. |
| `CODEX_CLI_MCP_HOME` | `~/.codex-cli-mcp` | Where job records are kept. |
| `CODEX_BIN` | found on `PATH` | Path to the `codex` executable or to `codex.js`. |
| `CODEX_HOME` | `~/.codex` | Codex's own directory (sessions, config). |

## Notes

- `codex_usage` reads the latest rate-limit snapshot from local session files, so it is as recent as your last Codex turn.
- `file_changes` lists edits Codex made with its patch tool. Files written by shell commands show up under `commands`.
- `codex_plugins` runs `codex plugin list`, which contacts the plugin marketplace. If that command hangs on your network, the tool times out after 120 seconds.

## Tested with

Codex CLI 0.174.0, mcp 2.3.0, Python 3.13 on Windows 11, with Claude Code and the Antigravity CLI (agy) as clients. CI runs the tests on Windows and Ubuntu.

## Development

```bash
uv sync
uv run ruff check src tests
uv run pytest
```

The tests use a fake Codex CLI (`tests/fake_codex.py`), so they need no Codex login.

## Acknowledgements

Some ideas came from [GuDaStudio/codexmcp](https://github.com/GuDaStudio/codexmcp).

## License

[MIT](LICENSE)
