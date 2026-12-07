# taproot-mcp

VS Code control panel for Taproot: manage SSH and Telnet nodes (including multi-hop SSH jump hosts), monitor node status and operation history, keep the local Python backend aligned, run the shared HTTP MCP server, and auto-register `Taproot MCP` in VS Code.

## Quick Start

### 1. Install the extension

Install `taproot-mcp` from the VS Code Marketplace.

For Remote-SSH, install it under `SSH: <host>`, not `Local`.

Taproot runs on the same machine as the agent that connects to it. In a Remote-SSH VS Code window, extension commands run on the SSH host, and agents on that host connect to that same host's Taproot HTTP endpoint.

On startup, the extension automatically:

- Checks the installed `taproot-mcp` version and aligns the managed Python venv (`~/.local/share/taproot-mcp/venv`) using the wheel bundled with the extension (preferring offline `--no-index --no-deps` upgrade when updating an existing venv).
- Starts or reuses the local HTTP MCP server (`http://127.0.0.1:8765/mcp`) when `taproot.autoStartServer` is enabled and `nodes.yaml` exists, reporting port conflicts if another process owns the port.
- Registers `Taproot MCP` via VS Code's native MCP server definition provider (`taproot.mcpServer`), starting the local server on demand when a VS Code MCP client resolves it.

If you configure a custom `taproot.taprootMcpCommand`, run **taproot-mcp: Update / Align Backend** to review and upgrade that environment explicitly.

### 2. Add nodes and check connectivity

Open the Taproot panel, add your SSH or Telnet nodes (optionally selecting an SSH `jump_host`), and save `nodes.yaml`.

- The node editor uses a single shared password field for login and `sudo` (the backend falls back from `sudo_password` to `password` when `sudo_password` is omitted, while preserving any existing `sudo_password` field in `nodes.yaml`).
- If `~/.config/taproot/nodes.yaml` does not exist yet, save your node configuration from the Taproot panel before starting the local server. The extension does not auto-create `nodes.yaml`.
- Run **Test Connections** from the panel or Command Palette to verify connectivity. Reachable nodes are shown as online even when other nodes fail.

### 3. Connect other agents or IDEs

Built-in VS Code MCP clients discover `Taproot MCP` automatically. For other MCP clients (Codex, OpenCode, Cursor, Qoder, Claude Code):

- **CLI installer**: write or update the HTTP MCP entry automatically with backups:

```bash
taproot-mcp install --ide codex
# Supported targets: vscode | opencode | codex | cursor | qoder | all
taproot-mcp install --ide all --dry-run
```

- **Copy Agent Prompt**: click **Copy Agent Prompt** in the Taproot panel or Command Palette and paste it into your agent tool to guide backend verification, local-wheel alignment, HTTP startup, and MCP connection.
- **Manual HTTP endpoint**:

```text
http://127.0.0.1:8765/mcp
```

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.taproot]
url = "http://127.0.0.1:8765/mcp"
```

Claude Code:

```bash
claude mcp add --transport http taproot http://127.0.0.1:8765/mcp
```

In a Remote-SSH VS Code window, `127.0.0.1` refers to the SSH host where the extension runs, not your desktop shell. For clients that launch MCP servers by command, stdio transport is also available:

```bash
claude mcp add taproot -- taproot-mcp serve --config /absolute/path/to/nodes.yaml
```

## Commands

- `taproot-mcp: Open Dashboard` (`taproot.openDashboard`)
- `taproot-mcp: Edit Config` (`taproot.openConfig`)
- `taproot-mcp: Test Connections` (`taproot.testConnections`)
- `taproot-mcp: Refresh Nodes` (`taproot.refreshNodes`)
- `taproot-mcp: Update / Align Backend` (`taproot.updateBackend`)
- `taproot-mcp: Start Local MCP Server` (`taproot.startServer`)
- `taproot-mcp: Stop Local MCP Server` (`taproot.stopServer`)
- `taproot-mcp: Copy Agent Prompt` (`taproot.copyAgentPrompt`)
- Inline node actions in the **Nodes** view: **Open SSH Terminal** (`taproot.openNodeTerminal`, supports SSH, Telnet, and jump-host chains) and **Copy SSH Command** (`taproot.copyNodeSsh`).

## Settings

- `taproot.configPath` (default `""`): Path to `nodes.yaml`. Empty uses `~/.config/taproot/nodes.yaml`.
- `taproot.taprootMcpCommand` (default `"taproot-mcp"`): Command used to run `taproot-mcp` for validation, connection checks, and local server startup.
- `taproot.statusPollIntervalSeconds` (default `60`): Interval for background node status polling in seconds. Set to `0` to disable polling.
- `taproot.httpHost` (default `"127.0.0.1"`): Host used when the extension starts the local Taproot HTTP MCP server.
- `taproot.httpPort` (default `8765`): Port used when the extension starts the local Taproot HTTP MCP server.
- `taproot.autoStartServer` (default `true`): Automatically start or reuse the local Taproot HTTP MCP server when VS Code starts and `nodes.yaml` exists.

## Security

- The extension does not collect telemetry.
- `password` and `sudo_password` values in `nodes.yaml` are plaintext. Prefer SSH keys.
- Do not commit `nodes.yaml`, `.taproot/`, history files, approval records, SSH keys, or VSIX files.
