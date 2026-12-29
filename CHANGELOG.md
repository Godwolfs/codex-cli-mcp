# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Fixed

- Windows: starting a job no longer opens a console window.

## [0.1.0] - 2026-12-07

First public release.

### Added

- MCP server for the local Codex CLI with 33 tools: runs (`codex`, `codex_start`, `codex_continue`, `codex_fork`,
  `codex_review`, `codex_queue`), background jobs, local session history, rate-limit usage, models, doctor,
  feature flags, MCP servers, plugins, sandboxed commands, Codex Cloud tasks and a generic `codex_cli` tool.
- Detached job runner that survives server restarts and stops a Codex process that lingers after its final event.
- Default sandbox and approval policy configurable through environment variables; otherwise Codex's own
  `config.toml` applies.
- Setup instructions for Claude Code, the Antigravity CLI (agy) and other MCP clients.

[0.1.0]: https://github.com/Godwolfs/codex-cli-mcp/releases/tag/v0.1.0
