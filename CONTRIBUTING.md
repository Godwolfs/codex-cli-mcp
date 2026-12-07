# Contributing

Issues and pull requests are welcome.

## Setup

```bash
git clone https://github.com/Godwolfs/codex-cli-mcp
cd codex-cli-mcp
uv sync
```

## Before you open a pull request

```bash
uv run ruff check src tests
uv run pytest
```

- The tests use a fake Codex CLI (`tests/fake_codex.py`). Extend it rather than calling the real Codex in tests.
- Keep tool descriptions in English and accurate: MCP clients show them to the model.
- For a new Codex CLI flag or subcommand, say which Codex version you tested it with.
- Add a line to `CHANGELOG.md` under an "Unreleased" heading.

By contributing, you agree that your contribution is licensed under the MIT License.
