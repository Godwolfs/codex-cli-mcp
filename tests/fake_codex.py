"""A stand-in for the `codex` CLI used by the tests (selected via CODEX_BIN).

Behaviour is driven by the prompt read from stdin:
  FAIL       -> emits turn.failed and exits 1
  RECONNECT  -> emits a transient "Reconnecting..." error, then succeeds
  LINGER     -> prints the final events, then sleeps instead of exiting
  SLEEP      -> sleeps 30 s before answering
Anything else -> echoes the prompt as the agent message.
It also writes the received argv to argv.json in the working directory.
"""

import json
import sys
import time
from pathlib import Path


def emit(obj):
    print(json.dumps(obj), flush=True)


def main() -> int:
    argv = sys.argv[1:]
    Path("argv.json").write_text(json.dumps(argv), encoding="utf-8")
    if argv[:1] == ["--version"]:
        print("codex-cli 0.0.0-fake")
        return 0
    if argv[:2] == ["login", "status"]:
        print("Logged in using ChatGPT")
        return 0
    prompt = sys.stdin.read() if argv and argv[-1] == "-" else ""
    out_file = argv[argv.index("-o") + 1] if "-o" in argv else None
    emit({"type": "thread.started", "thread_id": "00000000-0000-0000-0000-000000000001"})
    emit({"type": "turn.started"})
    if "SLEEP" in prompt:
        time.sleep(30)
    if "FAIL" in prompt:
        emit({"type": "turn.failed", "error": {"message": "boom"}})
        return 1
    if "RECONNECT" in prompt:
        emit({"type": "error", "message": "Reconnecting... 1/5"})
    emit({"type": "item.completed", "item": {"id": "i0", "type": "command_execution", "command": "ls",
                                             "exit_code": 0, "status": "completed"}})
    emit({"type": "item.completed", "item": {"id": "i1", "type": "file_change",
                                             "changes": [{"path": "a.txt", "kind": "add"}], "status": "completed"}})
    answer = f"echo: {prompt.strip()}"
    emit({"type": "item.completed", "item": {"id": "i2", "type": "agent_message", "text": answer}})
    emit({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}})
    if out_file:
        Path(out_file).write_text(answer, encoding="utf-8")
    if "LINGER" in prompt:
        time.sleep(60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
