# Changelog

All notable changes to Taproot are documented here.

## 0.2.5 - 2026-12-07

Corresponds to VS Code extension `taproot-mcp` `0.1.53` (bundling `taproot_mcp-0.2.5-py3-none-any.whl`) and consolidates all changes since `0.2.3`.

- Added a protocol-agnostic transport layer supporting both `ssh` (default port `22`) and pure-asyncio RFC 854 `telnet` (default port `23`), with automatic POSIX shell vs. network-device CLI detection, optional `prompt_regex`, CLI pagination handling, Shell/Base64 file transfer fallback on POSIX Telnet nodes, and protocol-native interactive sessions (`cluster_session_*`) when `tmux` is unavailable or on non-POSIX CLIs.
- Added SSH jump-host (`jump_host`) support with multi-hop chaining for both SSH and Telnet targets, topology validation (cycle and protocol checks), cascade tunnel cleanup, and VS Code dashboard terminal command generation (`ssh -J` / `ssh -t ... 'telnet ...'`).
- Added `taproot-mcp --version` (`-V`) and `taproot-mcp install --ide <vscode|opencode|codex|cursor|qoder|all>` to write or update HTTP MCP client configurations with JSONC support, comment-preserving TOML updates, `--dry-run`, and automatic timestamped backups.
- Added automatic `sudo` password fallback from `sudo_password` to the node's `password` in the backend, and simplified the VS Code node editor to a single shared password field while preserving existing `sudo_password` entries in `nodes.yaml`.
- Added managed backend lifecycle alignment in the VS Code extension (`0.1.53`): automatic version detection and offline-first alignment from the bundled wheel into `~/.local/share/taproot-mcp/venv`, the **Update / Align Backend** command (with confirmation prompts for custom `taproot.taprootMcpCommand` paths), automatic local HTTP MCP server startup/reuse (`taproot.autoStartServer`) with port-conflict detection, native VS Code MCP server definition provider (`taproot.mcpServer`) auto-registration, and local-wheel-first **Copy Agent Prompt**.
- Fixed VS Code node status colors after connectivity checks when some nodes fail (`#1`): reachable nodes are now marked online while failed nodes report offline/error instead of leaving all nodes inactive.

## 0.2.3 - 2026-07-03

- Released the non-blocking risk audit backend under a new package version so upgrades replace approval-gated 0.2.2 installs.
- Updated the bundled VS Code backend wheel for the corresponding extension release.

## 0.2.2 - 2026-06-24

- Added schema-only `taproot-mcp validate` for extension startup checks.
- Allowed `taproot-mcp serve` to start with empty `nodes: {}` configs while keeping `check` strict.
- Improved VS Code backend install UX with managed venv creation, Python version checks, pip checks, and clearer errors.
- Added VS Code HTTP server readiness checks before reporting the local MCP server as running.

## 0.2.1 - 2026-06-23

- Added a VS Code **Install/Update Backend** command and panel button for installing `taproot-mcp`.
- Added VS Code extension commands to start and stop the local HTTP MCP server.
- Fixed Remote-SSH extension placement by running the extension on the workspace side.
- Simplified README and Marketplace quick start instructions.
- Added first-use `nodes.yaml` initialization in the VS Code extension.

## 0.2.0 - 2026-06-23

- Added tmux-backed single-node session tools for persistent shell workflows.
- Added remote safety approvals, protected path handling, backups, and operation history.
- Added the taproot-mcp extension for editing `nodes.yaml`, checking connections, and opening SSH terminals.
- Added package metadata and CI/release scaffolding for open source and Marketplace publishing.

## 0.1.0

- Added the initial fleet-level MCP server with stateless broadcast tools over SSH.
- Added node targeting by exact name, glob, tag, and `all`.
- Added the shared per-node result envelope used by all node-targeted tools.
