# codex-cli-mcp

[English](README.md) | [简体中文](README.zh-CN.md)

**让 Claude Code、Antigravity CLI（`agy`）等任何 MCP 客户端，通过本机的 Codex CLI 与 OpenAI Codex（GPT 模型）协作。**

codex-cli-mcp 是一个 [Model Context Protocol](https://modelcontextprotocol.io)（MCP）服务器，封装本机的 `codex` 命令。你正在用的智能体（Claude Code 里的 Claude、Antigravity CLI 里的 Gemini 或 Claude 等）可以把任务交给 GPT、向它提问、在同一个 Codex 会话里和它多轮对话、请它做代码审查，或在后台运行耗时的 Codex 任务，结果以结构化数据返回。

```
Claude Code / Antigravity CLI（agy）/ 其他 MCP 客户端
        │  MCP（stdio）
        ▼
  codex-cli-mcp  ──►  codex exec / resume / fork / review / …  ──►  GPT 模型
        ▲                                                         │
        └──────────── 最终回复、执行的命令、文件改动、用量 ◄────────┘
```

> 本项目是非官方社区项目，与 OpenAI、Anthropic、Google 无关联，也未获其认可。
> 它使用你自己的 Codex CLI 登录（ChatGPT 套餐或 API key），用量计入该账户。

## 功能

- **模型之间对话。** `codex` 返回 `session_id`，把它传回去（或调用 `codex_continue`）就能在同一会话里带着上下文继续和 GPT 交流。`codex_fork` 可以从某个会话分叉出新会话，尝试另一种做法。
- **代码审查。** `codex_review` 调用 `codex exec review`，审查未提交的改动、相对某个分支的改动或某个提交。
- **后台任务。** `codex_start` 立即返回 `job_id`，之后用 `codex_status`、`codex_wait`、`codex_read`（原始事件）、`codex_result`、`codex_cancel` 跟进。任务运行在独立进程里，MCP 服务器重启后仍然保留。
- **结构化结果。** 每次运行都返回最终回复、全部智能体消息、执行的命令及退出码、文件改动、网页搜索、待办清单、token 用量、错误和警告。
- **会话历史。** 列出本机 Codex 会话、读取会话消息、归档或删除会话。
- **环境工具。** 额度用量（5 小时和每周窗口）、模型列表、`codex doctor`、登录状态、功能开关、Codex 配置的 MCP 服务器和插件，以及在 Codex 沙箱中执行命令。
- **Codex Cloud。** 提交、列出、查看、获取 diff、应用 Codex Cloud 任务。
- **其余命令。** `codex_cli` 可以运行任意 `codex` 子命令。
- **适配 Windows。** 提示词通过 stdin 传入，引号、换行和长提示词都不会被破坏；绕过 npm 的 `.cmd` 启动脚本。

## 前置条件

- 已安装并登录的 [Codex CLI](https://github.com/openai/codex)（`codex login`）。
- [uv](https://docs.astral.sh/uv/)（用 `uvx` 运行服务器），或 Python 3.12 以上。
- 支持 stdio 服务器的 MCP 客户端：Claude Code、Antigravity CLI（`agy`）或其他。

先确认 Codex 可用：

```bash
codex --version
codex login status
```

## 安装

服务器由 MCP 客户端启动。下面的命令都把它注册为 `codex`。先决定权限（见[权限](#权限)）；不加额外设置时，Codex 按你的 `config.toml` 运行。

### Claude Code

```bash
claude mcp add codex -s user -- uvx --from git+https://github.com/Godwolfs/codex-cli-mcp codex-cli-mcp
```

完全访问（Codex 可以不经询问执行任何命令、写任何位置）：

```bash
claude mcp add codex -s user -e CODEX_CLI_MCP_DEFAULT_SANDBOX=danger-full-access -e CODEX_CLI_MCP_DEFAULT_APPROVAL=never -- uvx --from git+https://github.com/Godwolfs/codex-cli-mcp codex-cli-mcp
```

新开一个 Claude Code 会话，就可以说“让 codex 审查我未提交的改动”或“和 GPT 讨论一下这个设计，告诉我你们的分歧”。工具名是 `mcp__codex__codex`、`mcp__codex__codex_review` 等。

### Antigravity CLI（agy）

```bash
agy mcp add codex uvx --from git+https://github.com/Godwolfs/codex-cli-mcp codex-cli-mcp
```

完全访问：

```bash
agy mcp add --env CODEX_CLI_MCP_DEFAULT_SANDBOX=danger-full-access --env CODEX_CLI_MCP_DEFAULT_APPROVAL=never codex uvx --from git+https://github.com/Godwolfs/codex-cli-mcp codex-cli-mcp
```

`agy mcp add` 的参数要写在服务器名前面。用 `agy mcp list` 检查，用 `agy mcp remove codex` 移除。之后 Gemini（或你在 agy 里用的其他模型）就能调用 GPT，例如：

```bash
agy --print="用 codex 工具请 GPT 审查 docs/design.md 里的设计，然后总结它的意见。"
```

加 `--dangerously-skip-permissions` 可以让 agy 调用 MCP 工具时不再询问。

### 其他 MCP 客户端

大多数客户端接受这样的配置：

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

要固定版本，改用 `git+https://github.com/Godwolfs/codex-cli-mcp@v0.1.0`。

### 从本地源码运行

```bash
git clone https://github.com/Godwolfs/codex-cli-mcp
cd codex-cli-mcp
uv sync
```

然后在客户端里把命令设为 `<源码目录>/.venv/bin/codex-cli-mcp`（Windows：`<源码目录>\.venv\Scripts\codex-cli-mcp.exe`）。

## 权限

默认情况下服务器不传沙箱和审批参数，Codex 按 `~/.codex/config.toml` 运行。可以在三个层级覆盖：

| 层级 | 方式 |
| --- | --- |
| 单次调用 | `sandbox`：`read-only`、`workspace-write`、`danger-full-access`。`approval_policy`：`untrusted`、`on-failure`、`on-request`、`never`。或 `dangerously_bypass_approvals_and_sandbox`。 |
| 服务器默认值 | 在客户端的 MCP 配置里设置 `CODEX_CLI_MCP_DEFAULT_SANDBOX` 和 `CODEX_CLI_MCP_DEFAULT_APPROVAL`。 |
| Codex 配置 | `config.toml` 里的 `sandbox_mode` 和 `approval_policy`。 |

调用参数优先于环境变量，环境变量优先于 `config.toml`。

Codex 在这里以非交互方式运行，无法停下来征求你的同意。审批策略不是 `never` 时，需要审批的命令会直接失败，而不是等待。`danger-full-access` 加 `never` 允许 Codex 执行任何命令、修改你的用户账户能修改的任何文件，只在你接受这一点的环境中使用。

## 工具

| 分组 | 工具 | 作用 |
| --- | --- | --- |
| 运行 | `codex` | 运行任务（`codex exec`）并等待结果。传 `session_id` 则继续该会话。 |
| | `codex_start` | 在后台启动任务，返回 `job_id`。 |
| | `codex_continue` | 按 id 继续会话（`codex exec resume`），或用 `last` 继续最近的会话。 |
| | `codex_fork` | 复制一个会话到新会话并继续（`codex exec fork`）。 |
| | `codex_review` | 代码审查（`codex exec review`）：未提交改动、相对基准分支或某个提交。 |
| | `codex_queue` | 给已有会话排队一条消息（`codex queue`）。 |
| 任务 | `codex_status` | 任务状态及其 `session_id`。 |
| | `codex_wait` | 等待任务结束并返回结果。 |
| | `codex_result` | 最终回复、全部回复、命令、文件改动、用量、错误。 |
| | `codex_read` | 分页读取任务的原始 JSONL 事件。 |
| | `codex_cancel` | 停止任务及其子进程。 |
| | `codex_jobs` | 列出任务，最新的在前。 |
| | `codex_purge_jobs` | 删除 N 天前的任务记录。 |
| 会话 | `codex_sessions` | 列出本机 Codex 会话。 |
| | `codex_session_messages` | 会话中的用户和助手消息。 |
| | `codex_session_archive` | 归档或取消归档会话。 |
| | `codex_session_delete` | 永久删除会话（需要 `confirm`）。 |
| 环境 | `codex_usage` | 截至最近一次 Codex 回合的额度用量。 |
| | `codex_models` | 可用模型和推理强度。 |
| | `codex_doctor` | `codex doctor` 诊断。 |
| | `codex_login_status` | 登录状态。 |
| | `codex_version` | Codex 版本、调用方式、生效的默认值。 |
| | `codex_features` / `codex_feature_set` | 列出功能开关 / 在 `config.toml` 中开关某项功能。 |
| | `codex_mcp_servers` | Codex 配置的 MCP 服务器。 |
| | `codex_plugins` | Codex 插件。 |
| | `codex_sandbox_exec` | 在 Codex 沙箱中执行命令。 |
| 云端 | `codex_cloud_exec`、`codex_cloud_list`、`codex_cloud_status`、`codex_cloud_diff`、`codex_cloud_apply` | 管理 Codex Cloud 任务。 |
| 其他 | `codex_cli` | 运行任意其他 `codex` 子命令。 |

运行类工具还支持 `model`、`reasoning_effort`、`profile`、`config`（`-c` 覆盖项）、`images`、`add_dirs`、`output_schema`、`web_search`、`enable_features` / `disable_features`、`worktree`、`ephemeral`、`timeout_sec` 等参数，完整定义可在客户端里查看。

Codex 看不到客户端里的对话，提示词里要写清它需要的全部信息。

## 配置

| 环境变量 | 默认值 | 含义 |
| --- | --- | --- |
| `CODEX_CLI_MCP_DEFAULT_SANDBOX` | 不设置（用 Codex 配置） | 运行的默认 `sandbox`。 |
| `CODEX_CLI_MCP_DEFAULT_APPROVAL` | 不设置（用 Codex 配置） | 运行的默认 `approval_policy`。 |
| `CODEX_CLI_MCP_WAIT_SEC` | `1800` | `codex`、`codex_continue`、`codex_fork`、`codex_review` 最多等待多少秒，超时则返回仍在运行的 `job_id`。应小于客户端的工具调用超时。 |
| `CODEX_CLI_MCP_DONE_GRACE_SEC` | `10` | Codex 进程发出最终事件后还不退出时，等待多少秒后将其结束。 |
| `CODEX_CLI_MCP_HOME` | `~/.codex-cli-mcp` | 任务记录的存放位置。 |
| `CODEX_BIN` | 从 `PATH` 查找 | `codex` 可执行文件或 `codex.js` 的路径。 |
| `CODEX_HOME` | `~/.codex` | Codex 自己的目录（会话、配置）。 |

## 说明

- `codex_usage` 从本机会话文件读取最近一次的额度快照，数据截至你最近一次使用 Codex。
- `file_changes` 列出 Codex 用补丁工具做的修改；通过 shell 命令写入的文件出现在 `commands` 里。
- `codex_plugins` 调用 `codex plugin list`，该命令需要访问插件市场。如果它在你的网络下卡住，工具会在 120 秒后超时返回。

## 测试环境

Codex CLI 0.174.0、mcp 2.3.0、Python 3.13、Windows 11，客户端为 Claude Code 和 Antigravity CLI（agy）。CI 在 Windows 和 Ubuntu 上运行测试。

## 开发

```bash
uv sync
uv run ruff check src tests
uv run pytest
```

测试使用假的 Codex CLI（`tests/fake_codex.py`），不需要登录 Codex。

## 致谢

部分思路来自 [GuDaStudio/codexmcp](https://github.com/GuDaStudio/codexmcp)。

## 许可证

[MIT](LICENSE)
