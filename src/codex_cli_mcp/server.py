"""MCP server that drives the local OpenAI Codex CLI (`codex`).

Every agent run (exec / resume / fork / review) is a background job handled by
jobs.py; the synchronous tools simply wait for it. A run that is still going
when `wait_sec` runs out keeps running, and its job_id is returned.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from pydantic import BeforeValidator, Field

from codex_cli_mcp import __version__, jobs

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

Sandbox = Literal["read-only", "workspace-write", "danger-full-access"]
Approval = Literal["untrusted", "on-failure", "on-request", "granular", "never"]
Effort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
WebSearch = Literal["disabled", "cached", "indexed", "live"]
Variant = Literal["exec", "resume", "fork", "review"]

_SANDBOX_VALUES = {"read-only", "workspace-write", "danger-full-access"}
_APPROVAL_VALUES = {"untrusted", "on-failure", "on-request", "granular", "never"}


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def _env_choice(name: str, allowed: set[str]) -> str | None:
    value = (os.environ.get(name) or "").strip()
    if not value:
        return None
    if value not in allowed:
        raise ValueError(f"{name}={value!r} is not one of {sorted(allowed)}")
    return value


def default_sandbox() -> str | None:
    """Sandbox applied when a call does not pass one. None = use Codex's own config."""
    return _env_choice("CODEX_CLI_MCP_DEFAULT_SANDBOX", _SANDBOX_VALUES)


def default_approval() -> str | None:
    """approval_policy applied when a call does not pass one. None = use Codex's own config."""
    return _env_choice("CODEX_CLI_MCP_DEFAULT_APPROVAL", _APPROVAL_VALUES)


def done_grace_sec() -> float:
    """Seconds to let codex exit by itself after its final event before stopping it."""
    try:
        return float(os.environ.get("CODEX_CLI_MCP_DONE_GRACE_SEC") or 10)
    except ValueError:
        return 10.0


def default_wait_sec() -> float:
    try:
        return float(os.environ.get("CODEX_CLI_MCP_WAIT_SEC") or 1800)
    except ValueError:
        return 1800.0


server = MCPServer(
    name="codex",
    version=__version__,
    instructions=(
        "Drives the local OpenAI Codex CLI. `codex` runs a task and waits for the result; "
        "`codex_continue` resumes a session; `codex_fork` branches one; `codex_review` reviews code changes. "
        "For long tasks use `codex_start`, then `codex_status` / `codex_wait` / `codex_read` / `codex_result` / "
        "`codex_cancel`. `codex_sessions` and `codex_session_messages` browse local history; `codex_usage` shows "
        "rate-limit usage; `codex_cloud_*` manage Codex Cloud tasks; `codex_cli` runs any other codex subcommand. "
        "Codex cannot see this conversation: put all needed context in the prompt."
    ),
)

# ---------------------------------------------------------------------------
# Locating and running the CLI
# ---------------------------------------------------------------------------


def codex_base() -> list[str]:
    """argv prefix that runs codex.

    On Windows the npm install exposes codex through a .cmd shim, and passing
    multi-line prompts through cmd.exe is unreliable, so node is called on
    codex.js directly when that layout is found. CODEX_BIN overrides discovery
    (a path to the codex executable, or to codex.js).
    """
    override = os.environ.get("CODEX_BIN")
    if override:
        if override.lower().endswith(".js"):
            return [shutil.which("node") or "node", override]
        if override.lower().endswith(".py"):  # a Python stand-in (used by the test suite)
            return [sys.executable, override]
        return [override]
    found = shutil.which("codex")
    if not found:
        raise RuntimeError("codex not found on PATH; install the Codex CLI or set CODEX_BIN")
    npm_dir = Path(found).parent
    js = npm_dir / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    if js.is_file() and Path(found).suffix.lower() in {".cmd", ".ps1", ".bat", ""}:
        node = npm_dir / "node.exe"
        return [str(node) if node.is_file() else (shutil.which("node") or "node"), str(js)]
    return [found]


def run_codex(args: list[str], *, cwd: str | None = None, timeout: int = 120,
              stdin_text: str | None = None) -> dict[str, Any]:
    try:
        base = codex_base()
    except RuntimeError as exc:
        return {"exit_code": None, "stdout": "", "stderr": "", "error": str(exc)}
    return jobs.run_simple(base + args, cwd=cwd, timeout=timeout, stdin_text=stdin_text)


def parse_json_output(text: str) -> Any:
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


def simple_result(res: dict[str, Any], *, parse_json: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {"success": res.get("exit_code") == 0}
    stdout = res.get("stdout") or ""
    out["output"] = parse_json_output(stdout) if parse_json else stdout.strip()
    if res.get("exit_code") != 0:
        out["exit_code"] = res.get("exit_code")
        out["stderr"] = (res.get("stderr") or "").strip()[-4000:]
        if res.get("error"):
            out["error"] = res["error"]
        if res.get("timed_out"):
            out["error"] = "timed out"
    return out


# ---------------------------------------------------------------------------
# Building agent-run arguments
# ---------------------------------------------------------------------------


def toml_value(value: Any) -> str:
    """Render a JSON-typed value as a TOML literal for `codex -c key=value`."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(str(k))} = {toml_value(v)}" for k, v in value.items()) + "}"
    raise ValueError(f"unsupported config value {value!r}")


def build_run_args(variant: Variant, job: Path, opts: dict[str, Any]) -> list[str]:
    """Options for `codex exec [resume|fork|review]`, placed after the subcommand."""
    a: list[str] = ["--json", "-o", str(job / "last_message.txt")]
    if opts.get("model"):
        a += ["-m", opts["model"]]
    config: dict[str, Any] = dict(opts.get("config") or {})
    if opts.get("reasoning_effort"):
        config["model_reasoning_effort"] = opts["reasoning_effort"]
    sandbox = opts.get("sandbox") or default_sandbox()
    if sandbox:
        if variant == "exec":
            a += ["-s", sandbox]
        else:  # resume/fork/review have no -s flag
            config["sandbox_mode"] = sandbox
    approval = opts.get("approval_policy") or default_approval()
    if approval:
        config.setdefault("approval_policy", approval)
    if opts.get("web_search"):
        config["web_search"] = opts["web_search"]
    for key, value in config.items():
        a += ["-c", f"{key}={toml_value(value)}"]
    for feat in opts.get("enable_features") or []:
        a += ["--enable", feat]
    for feat in opts.get("disable_features") or []:
        a += ["--disable", feat]
    if variant != "review":
        for img in opts.get("images") or []:
            a += ["-i", str(img)]
    if variant == "exec":
        if opts.get("profile"):
            a += ["-p", opts["profile"]]
        if opts.get("approve_for_me"):
            a.append("--approve-for-me")
        if opts.get("cwd"):
            a += ["-C", opts["cwd"]]
        for d in opts.get("add_dirs") or []:
            a += ["--add-dir", str(d)]
        if opts.get("oss"):
            a.append("--oss")
        if opts.get("local_provider"):
            a += ["--local-provider", opts["local_provider"]]
    if opts.get("remote"):
        a += ["--remote", opts["remote"]]
        if opts.get("remote_auth_token_env"):
            a += ["--remote-auth-token-env", opts["remote_auth_token_env"]]
    if opts.get("dangerously_bypass_approvals_and_sandbox"):
        a.append("--dangerously-bypass-approvals-and-sandbox")
    if opts.get("worktree"):
        a.append("--worktree")
    if opts.get("skip_git_repo_check", True):
        a.append("--skip-git-repo-check")
    for flag in ("strict_config", "trust", "ephemeral", "ignore_user_config", "ignore_rules"):
        if opts.get(flag):
            a.append("--" + flag.replace("_", "-"))
    schema = opts.get("output_schema")
    if schema:
        if isinstance(schema, dict):
            path = job / "output_schema.json"
            path.write_text(json.dumps(schema, ensure_ascii=False), encoding="utf-8")
            schema = str(path)
        elif isinstance(schema, str) and schema.lstrip().startswith("{"):
            path = job / "output_schema.json"
            path.write_text(schema, encoding="utf-8")
            schema = str(path)
        a += ["--output-schema", str(schema)]
    return a


# ---------------------------------------------------------------------------
# Parsing job output
# ---------------------------------------------------------------------------

# Transient stream errors Codex retries on its own; reported as warnings, not failures.
_TRANSIENT_ERROR = re.compile(r"^\s*(Reconnecting\.\.\.|Re-connecting|Retrying)", re.IGNORECASE)


def _clip(text: Any, n: int = 2000) -> Any:
    if isinstance(text, str) and len(text) > n:
        return text[:n] + f"… (truncated, {len(text)} chars)"
    return text


def summarize_events(job: Path, include_items: bool = False) -> dict[str, Any]:
    session_id = None
    messages: list[str] = []
    commands: list[dict[str, Any]] = []
    file_changes: list[dict[str, Any]] = []
    web_searches: list[Any] = []
    mcp_calls: list[dict[str, Any]] = []
    todos: Any = None
    errors: list[str] = []
    warnings: list[str] = []
    usage: Any = None
    items: list[Any] = []

    def add_error(msg: str) -> None:
        (warnings if _TRANSIENT_ERROR.match(msg or "") else errors).append(msg)

    for ev in jobs.iter_json_lines(job / "stdout.txt"):
        etype = ev.get("type")
        if etype == "thread.started":
            session_id = ev.get("thread_id")
        elif etype == "turn.completed":
            usage = ev.get("usage")
        elif etype == "turn.failed":
            add_error((ev.get("error") or {}).get("message") or json.dumps(ev, ensure_ascii=False))
        elif etype == "error":
            add_error(ev.get("message") or json.dumps(ev, ensure_ascii=False))
        elif etype == "item.completed":
            item = ev.get("item") or {}
            if include_items:
                items.append(item)
            itype = item.get("type")
            if itype == "agent_message":
                messages.append(item.get("text", ""))
            elif itype == "command_execution":
                commands.append({"command": _clip(item.get("command"), 300),
                                 "exit_code": item.get("exit_code"), "status": item.get("status")})
            elif itype == "file_change":
                for ch in item.get("changes") or []:
                    file_changes.append({"path": ch.get("path"), "kind": ch.get("kind")})
            elif itype == "web_search":
                web_searches.append(item.get("query"))
            elif itype == "mcp_tool_call":
                mcp_calls.append({"server": item.get("server"), "tool": item.get("tool"),
                                  "status": item.get("status")})
            elif itype == "todo_list":
                todos = item.get("items")
            elif itype == "error":
                add_error(item.get("message", ""))
    final = None
    try:
        final = (job / "last_message.txt").read_text(encoding="utf-8").strip() or None
    except OSError:
        pass
    if final is None and messages:
        final = messages[-1]
    out: dict[str, Any] = {
        "session_id": session_id,
        "final_message": final,
        "agent_messages": messages,
        "commands": commands,
        "file_changes": file_changes,
        "usage": usage,
    }
    if web_searches:
        out["web_searches"] = web_searches
    if mcp_calls:
        out["mcp_tool_calls"] = mcp_calls
    if todos is not None:
        out["todo_list"] = todos
    if errors:
        out["errors"] = errors
    if warnings:
        out["warnings"] = warnings
    if include_items:
        out["items"] = items
    return out


def job_report(job: Path, include_items: bool = False) -> dict[str, Any]:
    st = jobs.job_status(job)
    report = {**st, **summarize_events(job, include_items)}
    report["success"] = st["status"] == jobs.STATUS_COMPLETED and not report.get("errors")
    if st["status"] in jobs.FINISHED and not report["success"]:
        report["stderr_tail"] = jobs.tail_text(job / "stderr.txt", 3000)
    if st["status"] == jobs.STATUS_RUNNING:
        report["note"] = ("Still running in the background. Follow it with codex_wait / codex_status / "
                          "codex_read and fetch the outcome with codex_result.")
    return report


def _last_event_type(job: Path) -> str | None:
    last = None
    for ev in jobs.iter_json_lines(job / "stdout.txt"):
        last = ev.get("type")
        if last == "item.completed":
            last = f"item.completed:{(ev.get('item') or {}).get('type')}"
    return last


async def _wait(job: Path, wait_sec: float, ctx: Context | None, cancel_on_abort: bool) -> None:
    async def tick(elapsed: float) -> None:
        if ctx is None:
            return
        n = jobs.read_lines(job / "stdout.txt", 0, 0)["total"]
        try:
            await ctx.report_progress(elapsed, wait_sec,
                                      f"{n} events so far; last: {_last_event_type(job) or 'none'}")
        except Exception:  # progress is best-effort
            pass

    try:
        await jobs.wait_job(job, wait_sec, on_tick=tick)
    except asyncio.CancelledError:
        if cancel_on_abort:
            jobs.cancel_job(job)
        raise


async def launch(variant: Variant, opts: dict[str, Any], positional: list[str], prompt: str | None,
                 wait_sec: float, include_items: bool, ctx: Context | None = None,
                 cancel_on_abort: bool = False, kind: str | None = None,
                 session_ref: str | None = None) -> dict[str, Any]:
    cwd = opts.get("cwd") or os.getcwd()
    if not Path(cwd).is_dir():
        return {"success": False, "error": f"cwd does not exist: {cwd}"}
    opts["cwd"] = cwd
    try:
        base = codex_base()
        default_sandbox()
        default_approval()
    except (RuntimeError, ValueError) as exc:
        return {"success": False, "error": str(exc)}
    job = jobs.prepare_job(kind or variant, {"prompt_preview": (prompt or "")[:200], "session_ref": session_ref})
    sub = ["exec"] if variant == "exec" else ["exec", variant]
    args = build_run_args(variant, job, opts)
    tail = list(positional)
    if prompt:
        tail.append("-")  # the prompt is read from stdin: no quoting or length limits
    jobs.start_job(job, base + sub + args + tail, cwd=cwd, stdin_text=prompt or "",
                   timeout_sec=int(opts.get("timeout_sec") or 0),
                   done_markers=[f'"type":{sp}"{t}"' for t in ("turn.completed", "turn.failed") for sp in ("", " ")],
                   done_grace_sec=done_grace_sec())
    if wait_sec > 0:
        await _wait(job, wait_sec, ctx, cancel_on_abort)
    return job_report(job, include_items)


# ---------------------------------------------------------------------------
# Parameter annotations
# ---------------------------------------------------------------------------


def _blank_to_none(value: Any) -> Any:
    """Treat "" (which some clients send for 'not set') as not provided."""
    if isinstance(value, str) and not value.strip():
        return None
    return value


def _opt(t: Any, description: str) -> Any:
    return Annotated[t | None, BeforeValidator(_blank_to_none), Field(description=description)]


P_Prompt = Annotated[str, Field(description="Complete task instructions for Codex. Codex cannot see this "
                                            "conversation, so include goals, file paths, constraints and the expected output.")]
P_Cwd = _opt(str, "Working directory (absolute path). Defaults to the MCP server's current directory.")
P_Model = _opt(str, "Model slug, e.g. gpt-6.2-sol (see codex_models). Leave unset unless the user explicitly "
                    "asked for a model; Codex then uses its configured default.")
P_Effort = _opt(Effort, "Reasoning effort (model_reasoning_effort). Leave unset unless the user asked for one.")
P_Sandbox = _opt(Sandbox, "Sandbox for commands Codex runs: read-only, workspace-write (write only inside the "
                          "workspace) or danger-full-access (no sandbox). Unset: CODEX_CLI_MCP_DEFAULT_SANDBOX if set, "
                          "otherwise the user's Codex config.")
P_Approval = _opt(Approval, "approval_policy. Unset: CODEX_CLI_MCP_DEFAULT_APPROVAL if set, otherwise the "
                            "user's Codex config. Non-interactive runs cannot answer approval prompts, so `never` "
                            "is usually what you want when commands must run.")
P_Bypass = Annotated[bool, Field(description="--dangerously-bypass-approvals-and-sandbox: run every command with "
                                             "no approvals and no sandbox. Only when the user asked for it.")]
P_Profile = _opt(str, "-p: layer $CODEX_HOME/<name>.config.toml on top of the config. Only when the user asked for it.")
P_Config = _opt(dict[str, Any], "Extra `-c key=value` overrides. Keys are dotted paths; JSON values are converted "
                                "to TOML, e.g. {\"model_verbosity\": \"low\"}.")
P_Enable = _opt(list[str], "Feature flags to enable (--enable). See codex_features.")
P_Disable = _opt(list[str], "Feature flags to disable (--disable).")
P_Images = _opt(list[str], "Image file paths to attach to the prompt (-i).")
P_AddDirs = _opt(list[str], "Extra writable directories (--add-dir).")
P_Schema = _opt(dict[str, Any] | str, "JSON Schema the final reply must follow: an object, a JSON string, or a "
                                      "path to a schema file. The reply is in final_message.")
P_WebSearch = _opt(WebSearch, "Web search mode (web_search config): live, cached, indexed or disabled.")
P_Worktree = Annotated[bool, Field(description="--worktree: run in a new managed git worktree.")]
P_SkipGit = Annotated[bool, Field(description="--skip-git-repo-check (default true): allow running outside a git repository.")]
P_Ephemeral = Annotated[bool, Field(description="--ephemeral: do not save the session to disk (it cannot be resumed).")]
P_Trust = Annotated[bool, Field(description="--trust: persistently mark this project as trusted.")]
P_StrictConfig = Annotated[bool, Field(description="--strict-config: fail on unknown config.toml fields.")]
P_IgnoreUser = Annotated[bool, Field(description="--ignore-user-config: do not load $CODEX_HOME/config.toml.")]
P_IgnoreRules = Annotated[bool, Field(description="--ignore-rules: do not load execpolicy .rules files.")]
P_Remote = _opt(str, "--remote: connect to an existing Codex app server at this address.")
P_RemoteToken = _opt(str, "--remote-auth-token-env: name of the env var holding the remote bearer token.")
P_Timeout = Annotated[int, Field(description="Kill the run after this many seconds; 0 = no limit.")]
P_Wait = _opt(float, "Seconds this call waits for the result (default 1800, or CODEX_CLI_MCP_WAIT_SEC). If the run "
                     "is not done by then, status=running and a job_id are returned while it keeps going.")
P_Background = Annotated[bool, Field(description="Return a job_id immediately instead of waiting.")]
P_CancelOnAbort = Annotated[bool, Field(description="If this tool call is cancelled by the client while waiting, also "
                                                    "stop the Codex run. Default false: the run keeps going in the background.")]
P_Items = Annotated[bool, Field(description="Include every raw item (command output, reasoning, ...). Verbose.")]
P_Job = Annotated[str, Field(description="job_id, or a unique prefix of one.")]


def _clean(**kw: Any) -> dict[str, Any]:
    return {k: v for k, v in kw.items() if v is not None}


def _wait_for(wait_sec: float | None, background: bool = False) -> float:
    if background:
        return 0
    return default_wait_sec() if wait_sec is None else wait_sec


# ---------------------------------------------------------------------------
# Agent-run tools
# ---------------------------------------------------------------------------


@server.tool()
async def codex(
    prompt: P_Prompt,
    cwd: P_Cwd = None,
    session_id: _opt(str, "Optional: continue this existing session instead of starting a new one "
                          "(same as codex_continue).") = None,
    model: P_Model = None,
    reasoning_effort: P_Effort = None,
    sandbox: P_Sandbox = None,
    approval_policy: P_Approval = None,
    approve_for_me: Annotated[bool, Field(description="--approve-for-me: route approval requests through automatic "
                                                      "review (workspace-write sandbox).")] = False,
    dangerously_bypass_approvals_and_sandbox: P_Bypass = False,
    profile: P_Profile = None,
    add_dirs: P_AddDirs = None,
    images: P_Images = None,
    output_schema: P_Schema = None,
    web_search: P_WebSearch = None,
    config: P_Config = None,
    enable_features: P_Enable = None,
    disable_features: P_Disable = None,
    worktree: P_Worktree = False,
    skip_git_repo_check: P_SkipGit = True,
    ephemeral: P_Ephemeral = False,
    trust: P_Trust = False,
    strict_config: P_StrictConfig = False,
    ignore_user_config: P_IgnoreUser = False,
    ignore_rules: P_IgnoreRules = False,
    oss: Annotated[bool, Field(description="--oss: use a local open-source model provider.")] = False,
    local_provider: _opt(Literal["lmstudio", "ollama"], "--local-provider, used with oss.") = None,
    remote: P_Remote = None,
    remote_auth_token_env: P_RemoteToken = None,
    timeout_sec: P_Timeout = 0,
    wait_sec: P_Wait = None,
    cancel_on_abort: P_CancelOnAbort = False,
    include_items: P_Items = False,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Run a Codex task (`codex exec`) and wait for the result.

    Returns session_id (for codex_continue / codex_fork), final_message, the commands Codex ran, the files it
    changed and token usage. If the run outlasts wait_sec, a job_id is returned and the run continues in the
    background.
    """
    opts = _clean(cwd=cwd, model=model, reasoning_effort=reasoning_effort, sandbox=sandbox,
                  approval_policy=approval_policy, approve_for_me=approve_for_me,
                  dangerously_bypass_approvals_and_sandbox=dangerously_bypass_approvals_and_sandbox,
                  profile=profile, add_dirs=add_dirs, images=images, output_schema=output_schema,
                  web_search=web_search, config=config, enable_features=enable_features,
                  disable_features=disable_features, worktree=worktree, skip_git_repo_check=skip_git_repo_check,
                  ephemeral=ephemeral, trust=trust, strict_config=strict_config,
                  ignore_user_config=ignore_user_config, ignore_rules=ignore_rules, oss=oss,
                  local_provider=local_provider, remote=remote, remote_auth_token_env=remote_auth_token_env,
                  timeout_sec=timeout_sec)
    if session_id:
        return await launch("resume", opts, [session_id], prompt, _wait_for(wait_sec), include_items, ctx,
                            cancel_on_abort, kind="resume", session_ref=session_id)
    return await launch("exec", opts, [], prompt, _wait_for(wait_sec), include_items, ctx, cancel_on_abort)


@server.tool()
async def codex_start(
    prompt: P_Prompt,
    cwd: P_Cwd = None,
    model: P_Model = None,
    reasoning_effort: P_Effort = None,
    sandbox: P_Sandbox = None,
    approval_policy: P_Approval = None,
    dangerously_bypass_approvals_and_sandbox: P_Bypass = False,
    profile: P_Profile = None,
    add_dirs: P_AddDirs = None,
    images: P_Images = None,
    output_schema: P_Schema = None,
    web_search: P_WebSearch = None,
    config: P_Config = None,
    enable_features: P_Enable = None,
    disable_features: P_Disable = None,
    worktree: P_Worktree = False,
    skip_git_repo_check: P_SkipGit = True,
    ephemeral: P_Ephemeral = False,
    ignore_user_config: P_IgnoreUser = False,
    ignore_rules: P_IgnoreRules = False,
    timeout_sec: P_Timeout = 0,
) -> dict[str, Any]:
    """Start a Codex task in the background and return its job_id immediately.

    Follow up with codex_status / codex_wait / codex_read / codex_result / codex_cancel.
    """
    opts = _clean(cwd=cwd, model=model, reasoning_effort=reasoning_effort, sandbox=sandbox,
                  approval_policy=approval_policy,
                  dangerously_bypass_approvals_and_sandbox=dangerously_bypass_approvals_and_sandbox,
                  profile=profile, add_dirs=add_dirs, images=images, output_schema=output_schema,
                  web_search=web_search, config=config, enable_features=enable_features,
                  disable_features=disable_features, worktree=worktree, skip_git_repo_check=skip_git_repo_check,
                  ephemeral=ephemeral, ignore_user_config=ignore_user_config, ignore_rules=ignore_rules,
                  timeout_sec=timeout_sec)
    return await launch("exec", opts, [], prompt, 0, False)


@server.tool()
async def codex_continue(
    prompt: P_Prompt,
    session_id: _opt(str, "Session id (or session name) to resume. Required unless last=true.") = None,
    last: Annotated[bool, Field(description="Resume the most recent session instead (--last).")] = False,
    all_dirs: Annotated[bool, Field(description="With last=true: pick the most recent session from any "
                                                "directory (--all).")] = False,
    cwd: P_Cwd = None,
    model: P_Model = None,
    reasoning_effort: P_Effort = None,
    sandbox: P_Sandbox = None,
    approval_policy: P_Approval = None,
    dangerously_bypass_approvals_and_sandbox: P_Bypass = False,
    images: P_Images = None,
    output_schema: P_Schema = None,
    web_search: P_WebSearch = None,
    config: P_Config = None,
    enable_features: P_Enable = None,
    disable_features: P_Disable = None,
    skip_git_repo_check: P_SkipGit = True,
    ephemeral: P_Ephemeral = False,
    ignore_user_config: P_IgnoreUser = False,
    ignore_rules: P_IgnoreRules = False,
    timeout_sec: P_Timeout = 0,
    wait_sec: P_Wait = None,
    background: P_Background = False,
    cancel_on_abort: P_CancelOnAbort = False,
    include_items: P_Items = False,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Continue an existing Codex session (`codex exec resume`), keeping its context."""
    if last:
        positional = ["--last"] + (["--all"] if all_dirs else [])
    elif session_id:
        positional = [session_id]
    else:
        return {"success": False, "error": "give session_id, or set last=true to resume the most recent session"}
    opts = _clean(cwd=cwd, model=model, reasoning_effort=reasoning_effort, sandbox=sandbox,
                  approval_policy=approval_policy,
                  dangerously_bypass_approvals_and_sandbox=dangerously_bypass_approvals_and_sandbox,
                  images=images, output_schema=output_schema, web_search=web_search, config=config,
                  enable_features=enable_features, disable_features=disable_features,
                  skip_git_repo_check=skip_git_repo_check, ephemeral=ephemeral,
                  ignore_user_config=ignore_user_config, ignore_rules=ignore_rules, timeout_sec=timeout_sec)
    return await launch("resume", opts, positional, prompt, _wait_for(wait_sec, background), include_items, ctx,
                        cancel_on_abort, kind="resume", session_ref=session_id or "--last")


@server.tool()
async def codex_fork(
    session_id: Annotated[str, Field(description="Session id to fork from.")],
    prompt: Annotated[str, Field(description="Task for the forked session.")],
    cwd: P_Cwd = None,
    model: P_Model = None,
    reasoning_effort: P_Effort = None,
    sandbox: P_Sandbox = None,
    approval_policy: P_Approval = None,
    dangerously_bypass_approvals_and_sandbox: P_Bypass = False,
    images: P_Images = None,
    output_schema: P_Schema = None,
    web_search: P_WebSearch = None,
    config: P_Config = None,
    skip_git_repo_check: P_SkipGit = True,
    ephemeral: P_Ephemeral = False,
    timeout_sec: P_Timeout = 0,
    wait_sec: P_Wait = None,
    background: P_Background = False,
    cancel_on_abort: P_CancelOnAbort = False,
    include_items: P_Items = False,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Copy an existing session into a new one and continue there (`codex exec fork`).

    The original session is untouched; useful for trying alternatives from the same context.
    """
    opts = _clean(cwd=cwd, model=model, reasoning_effort=reasoning_effort, sandbox=sandbox,
                  approval_policy=approval_policy,
                  dangerously_bypass_approvals_and_sandbox=dangerously_bypass_approvals_and_sandbox,
                  images=images, output_schema=output_schema, web_search=web_search, config=config,
                  skip_git_repo_check=skip_git_repo_check, ephemeral=ephemeral, timeout_sec=timeout_sec)
    return await launch("fork", opts, [session_id], prompt, _wait_for(wait_sec, background), include_items, ctx,
                        cancel_on_abort, kind="fork", session_ref=session_id)


@server.tool()
async def codex_review(
    cwd: Annotated[str, Field(description="Git repository to review (absolute path).")],
    uncommitted: Annotated[bool, Field(description="--uncommitted: review staged, unstaged and untracked changes.")] = False,
    base: _opt(str, "--base: review the changes relative to this branch.") = None,
    commit: _opt(str, "--commit: review the changes introduced by this commit.") = None,
    title: _opt(str, "--title: commit title shown in the review summary (with commit).") = None,
    prompt: _opt(str, "Custom review instructions; omit for the default review.") = None,
    model: P_Model = None,
    reasoning_effort: P_Effort = None,
    sandbox: P_Sandbox = None,
    approval_policy: P_Approval = None,
    config: P_Config = None,
    output_schema: P_Schema = None,
    ephemeral: P_Ephemeral = False,
    timeout_sec: P_Timeout = 0,
    wait_sec: P_Wait = None,
    background: P_Background = False,
    cancel_on_abort: P_CancelOnAbort = False,
    include_items: P_Items = False,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Code review by Codex (`codex exec review`). Choose at most one of uncommitted / base / commit.

    Findings are in final_message.
    """
    if sum(bool(x) for x in (uncommitted, base, commit)) > 1:
        return {"success": False, "error": "choose only one of uncommitted, base, commit"}
    positional: list[str] = []
    if uncommitted:
        positional.append("--uncommitted")
    if base:
        positional += ["--base", base]
    if commit:
        positional += ["--commit", commit]
    if title:
        positional += ["--title", title]
    opts = _clean(cwd=cwd, model=model, reasoning_effort=reasoning_effort, sandbox=sandbox,
                  approval_policy=approval_policy, config=config, output_schema=output_schema,
                  ephemeral=ephemeral, timeout_sec=timeout_sec, skip_git_repo_check=False)
    return await launch("review", opts, positional, prompt, _wait_for(wait_sec, background), include_items, ctx,
                        cancel_on_abort, kind="review")


@server.tool()
def codex_queue(
    session_id: Annotated[str, Field(description="Thread (session) id or name to queue the message for.")],
    message: Annotated[str, Field(description="Message to queue.")],
    resume: Annotated[bool, Field(description="--resume: also resume the thread so the queued message is processed.")] = False,
    cwd: P_Cwd = None,
) -> dict[str, Any]:
    """Queue a message for an existing session (`codex queue`); it is delivered when that session next takes input."""
    args = ["queue", "--thread", session_id, "--message", message]
    if resume:
        args.append("--resume")
    if cwd:
        args += ["-C", cwd]
    return simple_result(run_codex(args, cwd=cwd, timeout=300))


# ---------------------------------------------------------------------------
# Job tools
# ---------------------------------------------------------------------------


def _job(job_id: str) -> Path:
    return jobs.job_dir(job_id)


@server.tool()
def codex_status(job_id: P_Job) -> dict[str, Any]:
    """Status of a background job (running / completed / failed / cancelled / timed_out / lost) and its session_id."""
    job = _job(job_id)
    st = jobs.job_status(job)
    for ev in jobs.iter_json_lines(job / "stdout.txt"):
        if ev.get("type") == "thread.started":
            st["session_id"] = ev.get("thread_id")
            break
    st["event_count"] = jobs.read_lines(job / "stdout.txt", 0, 0)["total"]
    st["last_event"] = _last_event_type(job)
    return st


@server.tool()
async def codex_wait(job_id: P_Job,
                     seconds: Annotated[float, Field(description="Maximum seconds to wait.")] = 600,
                     include_items: P_Items = False,
                     ctx: Context | None = None) -> dict[str, Any]:
    """Wait up to `seconds` for a job to finish, then return the same report as codex_result."""
    job = _job(job_id)
    await _wait(job, seconds, ctx, cancel_on_abort=False)
    return job_report(job, include_items)


@server.tool()
def codex_result(job_id: P_Job, include_items: P_Items = False) -> dict[str, Any]:
    """Outcome of a job: final_message, all replies, commands run, files changed, usage, errors.

    Partial results are returned while the job is still running.
    """
    return job_report(_job(job_id), include_items)


@server.tool()
def codex_read(job_id: P_Job,
               since: Annotated[int, Field(description="Index of the first event to return (0-based); pass the "
                                                       "previous call's `next` to continue.")] = 0,
               limit: Annotated[int, Field(description="Maximum events to return; 0 = all.")] = 100) -> dict[str, Any]:
    """Raw JSONL events of a job (the output of `codex exec --json`), for following progress."""
    job = _job(job_id)
    out = jobs.read_lines(job / "stdout.txt", since, limit)
    out["status"] = jobs.job_status(job)["status"]
    return out


@server.tool()
def codex_cancel(job_id: P_Job) -> dict[str, Any]:
    """Stop a running job together with its child processes."""
    return jobs.cancel_job(_job(job_id))


@server.tool()
def codex_jobs(limit: Annotated[int, Field(description="Maximum jobs to list; 0 = all.")] = 20,
               status: _opt(str, "Only jobs with this status, e.g. running.") = None) -> dict[str, Any]:
    """List jobs started by this server, newest first."""
    return {"jobs": jobs.list_jobs(limit, status)}


@server.tool()
def codex_purge_jobs(days: Annotated[int, Field(description="Delete job records older than this many days (>= 1).")]) -> dict[str, Any]:
    """Delete old job records of this server (under ~/.codex-cli-mcp/jobs). Running jobs and Codex's own sessions are untouched."""
    return jobs.purge_jobs(days)


# ---------------------------------------------------------------------------
# Local sessions and usage
# ---------------------------------------------------------------------------


def _session_index() -> list[dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for row in jobs.iter_json_lines(codex_home() / "session_index.jsonl"):
        sid = row.get("id")
        if not sid:
            continue
        prev = latest.get(sid)
        if prev is None or str(row.get("updated_at", "")) >= str(prev.get("updated_at", "")):
            latest[sid] = row
    return sorted(latest.values(), key=lambda r: str(r.get("updated_at", "")), reverse=True)


@server.tool()
def codex_sessions(limit: Annotated[int, Field(description="Maximum sessions to list; 0 = all.")] = 20,
                   query: _opt(str, "Case-insensitive substring to match in the session name.") = None) -> dict[str, Any]:
    """List local Codex sessions (from $CODEX_HOME/session_index.jsonl): id, name, last update."""
    rows = _session_index()
    if query:
        q = query.lower()
        rows = [r for r in rows if q in str(r.get("thread_name", "")).lower()]
    total = len(rows)
    if limit:
        rows = rows[:limit]
    return {"total": total, "sessions": rows}


def _rollout_files(newest_first: bool = True) -> list[Path]:
    files: list[Path] = []
    for sub in ("sessions", "archived_sessions"):
        root = codex_home() / sub
        if root.is_dir():
            files.extend(root.rglob("rollout-*.jsonl"))
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=newest_first)


def _find_rollout(session_id: str) -> Path | None:
    if not re.fullmatch(r"[0-9A-Za-z-]{8,64}", session_id):
        return None
    for sub in ("sessions", "archived_sessions"):
        root = codex_home() / sub
        if root.is_dir():
            hits = sorted(root.rglob(f"*{session_id}*.jsonl"))
            if hits:
                return hits[-1]
    return None


@server.tool()
def codex_session_messages(
    session_id: Annotated[str, Field(description="Session id.")],
    limit: Annotated[int, Field(description="Return the last N messages; 0 = all.")] = 20,
    max_chars: Annotated[int, Field(description="Truncate each message to this many characters.")] = 2000,
    include_context: Annotated[bool, Field(description="Include user messages that Codex injects automatically "
                                                       "(environment / instructions, starting with '<').")] = False,
) -> dict[str, Any]:
    """User and assistant messages of a local session (parsed from its rollout file)."""
    path = _find_rollout(session_id)
    if path is None:
        return {"success": False, "error": f"no rollout file found for session {session_id}"}
    msgs: list[dict[str, Any]] = []
    for row in jobs.iter_json_lines(path):
        if row.get("type") != "response_item":
            continue
        p = row.get("payload") or {}
        if p.get("type") != "message" or p.get("role") not in ("user", "assistant"):
            continue
        text = "\n".join(c.get("text", "") for c in p.get("content") or [] if isinstance(c, dict) and c.get("text"))
        if not text:
            continue
        if p["role"] == "user" and not include_context and text.lstrip().startswith("<"):
            continue
        msgs.append({"time": row.get("timestamp"), "role": p["role"], "text": _clip(text, max_chars)})
    total = len(msgs)
    if limit:
        msgs = msgs[-limit:]
    return {"success": True, "file": str(path), "total": total, "messages": msgs}


@server.tool()
def codex_session_archive(session: Annotated[str, Field(description="Session id or name.")],
                          unarchive: Annotated[bool, Field(description="true = unarchive instead.")] = False) -> dict[str, Any]:
    """Archive or unarchive a local session (`codex archive` / `codex unarchive`). Reversible."""
    return simple_result(run_codex(["unarchive" if unarchive else "archive", session]))


@server.tool()
def codex_session_delete(session: Annotated[str, Field(description="Session id or name.")],
                         confirm: Annotated[bool, Field(description="Must be true. Permanent and irreversible: get "
                                                                    "the user's explicit consent first.")] = False) -> dict[str, Any]:
    """Permanently delete a local session (`codex delete --force`). Irreversible."""
    if not confirm:
        return {"success": False, "error": "permanent deletion requires confirm=true and the user's consent"}
    return simple_result(run_codex(["delete", "--force", session]))


def _epoch_to_iso(value: Any) -> Any:
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(value, UTC).isoformat(timespec="seconds")
    return value


@server.tool()
def codex_usage(scan_files: Annotated[int, Field(description="How many recent session files to scan for the "
                                                             "latest snapshot.")] = 20) -> dict[str, Any]:
    """Latest known rate-limit usage (5-hour / weekly windows, credits).

    Read from the most recent `token_count` event in local session files, so it reflects the state as of the last
    Codex turn on this machine (see observed_at), not a live query.
    """
    for path in _rollout_files()[: max(1, scan_files)]:
        latest = None
        for row in jobs.iter_json_lines(path):
            p = row.get("payload") or {}
            if p.get("type") == "token_count" and p.get("rate_limits"):
                latest = (row.get("timestamp"), p["rate_limits"])
        if latest:
            observed_at, rl = latest
            rl = json.loads(json.dumps(rl))
            for window in ("primary", "secondary"):
                w = rl.get(window)
                if isinstance(w, dict) and "resets_at" in w:
                    w["resets_at"] = _epoch_to_iso(w["resets_at"])
                    if isinstance(w.get("window_minutes"), (int, float)):
                        w["window"] = f"{w['window_minutes'] / 60:g}h"
            return {"success": True, "observed_at": observed_at, "rate_limits": rl}
    return {"success": False, "error": "no rate-limit snapshot found in recent session files; run a Codex task first"}


# ---------------------------------------------------------------------------
# Environment / configuration
# ---------------------------------------------------------------------------


@server.tool()
def codex_models(full: Annotated[bool, Field(description="Return the raw model catalog.")] = False) -> dict[str, Any]:
    """Available models (`codex debug models`): slug, name, description, default and supported reasoning efforts."""
    res = run_codex(["debug", "models"], timeout=60)
    if res.get("exit_code") != 0:
        return simple_result(res)
    data = parse_json_output(res["stdout"])
    if full or not isinstance(data, dict):
        return {"success": True, "output": data}
    models = []
    for m in data.get("models") or []:
        levels = m.get("supported_reasoning_levels") or []
        models.append({
            "slug": m.get("slug"),
            "display_name": m.get("display_name"),
            "description": m.get("description"),
            "default_reasoning_level": m.get("default_reasoning_level"),
            "supported_reasoning_levels": [lv.get("effort") if isinstance(lv, dict) else lv for lv in levels],
            "visibility": m.get("visibility"),
        })
    return {"success": True, "models": models}


@server.tool()
def codex_doctor(network_only: Annotated[bool, Field(description="--network-only.")] = False,
                 all_checks: Annotated[bool, Field(description="--all: show every check.")] = False) -> dict[str, Any]:
    """Diagnose the local Codex installation, config, auth and runtime (`codex doctor --json`)."""
    args = ["doctor", "--json"]
    if network_only:
        args.append("--network-only")
    if all_checks:
        args.append("--all")
    res = run_codex(args, timeout=180)
    out = simple_result(res, parse_json=True)
    out["success"] = res.get("exit_code") is not None and bool(res.get("stdout"))
    return out


@server.tool()
def codex_login_status() -> dict[str, Any]:
    """Login status (`codex login status`)."""
    res = run_codex(["login", "status"])
    text = ((res.get("stdout") or "") + (res.get("stderr") or "")).strip()
    return {"success": res.get("exit_code") == 0, "output": text}


@server.tool()
def codex_version() -> dict[str, Any]:
    """Codex CLI version, how this server invokes it, and the effective defaults."""
    res = run_codex(["--version"])
    try:
        base = codex_base()
    except RuntimeError as exc:
        base = [str(exc)]
    try:
        sandbox, approval = default_sandbox(), default_approval()
    except ValueError as exc:
        sandbox = approval = f"invalid: {exc}"
    return {"success": res.get("exit_code") == 0, "codex_version": (res.get("stdout") or "").strip(),
            "server_version": __version__, "invocation": base, "codex_home": str(codex_home()),
            "jobs_dir": str(jobs.jobs_root()),
            "default_sandbox": sandbox or "(from Codex config)",
            "default_approval_policy": approval or "(from Codex config)",
            "default_wait_sec": default_wait_sec()}


@server.tool()
def codex_features(stage: _opt(str, "Only features in this stage, e.g. stable or experimental.") = None,
                   enabled_only: Annotated[bool, Field(description="Only enabled features.")] = False) -> dict[str, Any]:
    """Feature flags with their stage and effective state (`codex features list`)."""
    res = run_codex(["features", "list"])
    if res.get("exit_code") != 0:
        return simple_result(res)
    rows = []
    for line in res["stdout"].splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        name, state, st = parts[0], parts[-1], " ".join(parts[1:-1])
        if stage and stage.lower() not in st.lower():
            continue
        if enabled_only and state != "true":
            continue
        rows.append({"name": name, "stage": st, "enabled": state == "true"})
    return {"success": True, "features": rows}


@server.tool()
def codex_feature_set(name: Annotated[str, Field(description="Feature name.")],
                      enabled: Annotated[bool, Field(description="true = enable, false = disable.")]) -> dict[str, Any]:
    """Persistently enable or disable a feature in config.toml. Changes the user's config: ask first."""
    return simple_result(run_codex(["features", "enable" if enabled else "disable", name]))


@server.tool()
def codex_mcp_servers(name: _opt(str, "Return details of this server only (`codex mcp get`).") = None) -> dict[str, Any]:
    """MCP servers configured for Codex (`codex mcp list/get --json`)."""
    args = ["mcp", "get", name, "--json"] if name else ["mcp", "list", "--json"]
    return simple_result(run_codex(args), parse_json=True)


@server.tool()
def codex_plugins(available: Annotated[bool, Field(description="--available: list plugins available to install.")] = False,
                  marketplace: _opt(str, "--marketplace: only this marketplace.") = None) -> dict[str, Any]:
    """Codex plugins (`codex plugin list --json`). Install or remove with codex_cli (["plugin", "add", ...])."""
    args = ["plugin", "list", "--json"]
    if available:
        args.append("--available")
    if marketplace:
        args += ["--marketplace", marketplace]
    out = simple_result(run_codex(args, timeout=120), parse_json=True)
    if out.get("error") == "timed out":
        out["hint"] = ("`codex plugin list` did not finish in 120 s. It contacts the plugin marketplace, so check the "
                       "network or proxy, then try `codex plugin list` in a terminal.")
    return out


@server.tool()
def codex_sandbox_exec(
    command: Annotated[list[str], Field(description="Command and arguments, e.g. [\"python\", \"script.py\"].")],
    cwd: Annotated[str, Field(description="Working directory (absolute path).")],
    permission_profile: Annotated[str, Field(description="Permissions profile: built-in ':read-only' or "
                                                         "':workspace', or a [permissions] profile from config.")] = ":workspace",
    timeout_sec: Annotated[int, Field(description="Timeout in seconds.")] = 300,
) -> dict[str, Any]:
    """Run a command inside Codex's sandbox (`codex sandbox`), e.g. to try something without write access."""
    args = ["sandbox", "-P", permission_profile, "-C", cwd, "--", *command]
    res = run_codex(args, cwd=cwd, timeout=timeout_sec)
    return {"success": res.get("exit_code") == 0, "exit_code": res.get("exit_code"), "stdout": res.get("stdout", ""), "stderr": res.get("stderr", ""),
            **({"error": res["error"]} if res.get("error") else {}),
            **({"timed_out": True} if res.get("timed_out") else {})}


# ---------------------------------------------------------------------------
# Codex Cloud
# ---------------------------------------------------------------------------


@server.tool()
def codex_cloud_exec(env_id: Annotated[str, Field(description="Codex Cloud environment id (--env).")],
                     query: Annotated[str, Field(description="Task to submit.")],
                     attempts: Annotated[int, Field(description="Number of parallel attempts (--attempts).")] = 1,
                     branch: _opt(str, "--branch to base the task on.") = None) -> dict[str, Any]:
    """Submit a new Codex Cloud task (`codex cloud exec`)."""
    args = ["cloud", "exec", "--env", env_id, "--attempts", str(attempts)]
    if branch:
        args += ["--branch", branch]
    args.append(query)
    return simple_result(run_codex(args, timeout=300))


@server.tool()
def codex_cloud_list(env_id: _opt(str, "Only this environment (--env).") = None,
                     limit: Annotated[int, Field(description="--limit.")] = 20,
                     cursor: _opt(str, "Pagination cursor (--cursor).") = None) -> dict[str, Any]:
    """List Codex Cloud tasks (`codex cloud list --json`)."""
    args = ["cloud", "list", "--json", "--limit", str(limit)]
    if env_id:
        args += ["--env", env_id]
    if cursor:
        args += ["--cursor", cursor]
    return simple_result(run_codex(args, timeout=120), parse_json=True)


@server.tool()
def codex_cloud_status(task_id: Annotated[str, Field(description="Cloud task id.")]) -> dict[str, Any]:
    """Status of a Codex Cloud task (`codex cloud status`)."""
    return simple_result(run_codex(["cloud", "status", task_id], timeout=120))


@server.tool()
def codex_cloud_diff(task_id: Annotated[str, Field(description="Cloud task id.")],
                     attempt: _opt(int, "--attempt number.") = None) -> dict[str, Any]:
    """Unified diff produced by a Codex Cloud task (`codex cloud diff`)."""
    args = ["cloud", "diff", task_id]
    if attempt:
        args += ["--attempt", str(attempt)]
    return simple_result(run_codex(args, timeout=120))


@server.tool()
def codex_cloud_apply(task_id: Annotated[str, Field(description="Cloud task id.")],
                      cwd: Annotated[str, Field(description="Local repository to apply the diff to.")],
                      attempt: _opt(int, "--attempt number.") = None) -> dict[str, Any]:
    """Apply a Codex Cloud task's diff to a local repository (`codex cloud apply`). Modifies files."""
    args = ["cloud", "apply", task_id]
    if attempt:
        args += ["--attempt", str(attempt)]
    return simple_result(run_codex(args, cwd=cwd, timeout=180))


# ---------------------------------------------------------------------------
# Escape hatch
# ---------------------------------------------------------------------------


@server.tool()
def codex_cli(args: Annotated[list[str], Field(description="Arguments after `codex`, e.g. [\"mcp\", \"list\"].")],
              cwd: P_Cwd = None,
              stdin: _opt(str, "Text to send on stdin.") = None,
              timeout_sec: Annotated[int, Field(description="Timeout in seconds.")] = 300) -> dict[str, Any]:
    """Run any codex subcommand and return its stdout/stderr, for features no other tool covers.

    Do not use it to start the interactive UI.
    """
    res = run_codex(args, cwd=cwd, timeout=timeout_sec, stdin_text=stdin)
    return {"success": res.get("exit_code") == 0, "exit_code": res.get("exit_code"), "stdout": res.get("stdout", ""), "stderr": res.get("stderr", ""),
            **({"error": res["error"]} if res.get("error") else {}),
            **({"timed_out": True} if res.get("timed_out") else {})}


def main() -> None:
    server.run("stdio")


if __name__ == "__main__":
    main()
