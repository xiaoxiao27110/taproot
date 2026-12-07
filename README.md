# Taproot

[简体中文](README.zh-CN.md)

Taproot is a local MCP server for SSH- and Telnet-managed nodes (including multi-hop SSH jump hosts). The VS Code extension (`taproot-mcp`) provides the control panel for editing `nodes.yaml`, checking node status, aligning the local Python backend, running the shared HTTP MCP server, and auto-registering Taproot MCP in VS Code.

Remote nodes only need SSH or Telnet access. They do not need Taproot installed.

## Quick Start

### 1. Install the VS Code extension

Install `taproot-mcp` from the VS Code Marketplace.

For Remote-SSH, install it under `SSH: <host>`, not `Local`.

Taproot runs on the same machine as the agent that connects to it. In a Remote-SSH VS Code window, extension commands run on the SSH host, and agents on that host connect to that same host's Taproot HTTP endpoint.

On startup, the extension:

- Detects the configured or managed `taproot-mcp` backend and checks its version.
- Automatically installs or aligns the managed backend (`~/.local/share/taproot-mcp/venv`) using the wheel bundled inside the extension (preferring offline `--no-index --no-deps` upgrade when updating an existing venv). If you configure a custom `taproot.taprootMcpCommand`, use **taproot-mcp: Update / Align Backend** to review and upgrade it explicitly.
- Automatically starts or reuses the local HTTP MCP server (`http://127.0.0.1:8765/mcp`) when `taproot.autoStartServer` is enabled (default `true`) and `nodes.yaml` exists.
- Registers `Taproot MCP` via VS Code's native MCP server definition provider (`taproot.mcpServer`), so built-in VS Code MCP clients discover it without manual JSON editing.

CLI-only install, without VS Code:

```bash
python -m pip install https://github.com/xiaoxiao27110/taproot/releases/download/v0.2.5/taproot_mcp-0.2.5-py3-none-any.whl
```

For offline environments, install from a downloaded wheel file directly:

```bash
python -m pip install --no-index --find-links ./wheelhouse ./taproot_mcp-0.2.5-py3-none-any.whl
```

Verify the CLI installation:

```bash
taproot-mcp --version
```

### 2. Add nodes and check connectivity

Open the Taproot panel in VS Code, add your SSH or Telnet nodes (optionally selecting an SSH `jump_host`), save `nodes.yaml`, and run the connection check from the panel.

If `~/.config/taproot/nodes.yaml` does not exist yet, save your node configuration from the Taproot panel before starting the HTTP server. The extension does not auto-create `nodes.yaml`.

You can also check connectivity from a terminal:

```bash
taproot-mcp check --config /absolute/path/to/nodes.yaml
```

### 3. Connect your MCP client

Default shared HTTP endpoint:

```text
http://127.0.0.1:8765/mcp
```

In a Remote-SSH VS Code window, `127.0.0.1` refers to the SSH host where the Taproot extension runs, not your local desktop shell.

#### Auto-configure supported IDEs via CLI

`taproot-mcp install` writes or updates the Taproot HTTP MCP entry for supported clients (`vscode`, `opencode`, `codex`, `cursor`, `qoder`, or `all` detected IDEs), preserving existing comments/entries and creating a timestamped backup before modifying an existing file:

```bash
taproot-mcp install --ide codex
# Preview changes without writing files:
taproot-mcp install --ide all --dry-run
```

Optional flags: `--url <http-url>` (default `http://127.0.0.1:8765/mcp`), `--name <server-name>` (default `taproot`), `--config-path <path>` (single IDE only), and `--dry-run`.

#### Agent-assisted setup prompt

Click **Copy Agent Prompt** in the Taproot panel or Command Palette and paste it into your agent tool. The generated prompt instructs the agent to verify `taproot-mcp --version`, use the extension's bundled local wheel when installation or upgrade is needed, start the local HTTP server, and configure its MCP connection.

#### Manual configuration

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.taproot]
url = "http://127.0.0.1:8765/mcp"
```

Claude Code:

```bash
claude mcp add --transport http taproot http://127.0.0.1:8765/mcp
```

Codex should connect to the shared HTTP server started by the Taproot VS Code extension rather than launching a separate `taproot-mcp` subprocess.

To start the HTTP server manually:

```bash
taproot-mcp serve --config /absolute/path/to/nodes.yaml --transport http --host 127.0.0.1 --port 8765
```

For MCP clients that launch servers by command, stdio transport is also available:

```bash
claude mcp add taproot -- taproot-mcp serve --config /absolute/path/to/nodes.yaml
```

## `nodes.yaml`

Example (see also [nodes.yaml.example](nodes.yaml.example)):

```yaml
defaults:
  user: admin
  key: ~/.ssh/id_rsa
  port: 22

nodes:
  gpu-node-1:
    host: 192.168.1.101
    tags: [gpu, h200, vllm]
  dev-vm:
    host: 192.168.1.200
    user: dev
    tags: [dev, build]
  bastion:
    host: 10.0.0.1
    user: ops
    tags: [bastion]
  internal-node:
    host: 10.10.0.21
    jump_host: bastion
    tags: [internal]
  core-switch:
    protocol: telnet
    host: 10.10.0.254
    port: 23
    user: admin
    password: "switch-password"
    jump_host: bastion
    # prompt_regex: "^<[^>]+>$"
    tags: [network, switch]
```

Key configuration notes:

- `protocol`: `ssh` (default, port `22`) or `telnet` (default port `23`). Telnet connections automatically detect POSIX shell vs. network-device CLI mode; set `prompt_regex` if a device uses a non-standard prompt.
- `jump_host`: Name of another `ssh` node in `nodes.yaml` used as an SSH bastion. Supports multi-hop chaining and tunneling both SSH and Telnet targets. Cycles and non-SSH jump hosts are rejected during validation.
- `password` and `sudo_password`: When `sudo_password` is omitted, `sudo` operations automatically fall back to the node's `password`. The VS Code node editor provides a single shared password input while preserving any existing `sudo_password` field in `nodes.yaml`.

Config lookup order:

1. `TAPROOT_CONFIG`
2. `./nodes.yaml`
3. `~/.config/taproot/nodes.yaml`

## Tools

Discovery:

- `cluster_nodes`

Broadcast tools:

- `cluster_exec`
- `cluster_read_file`
- `cluster_edit_file`
- `cluster_write_file`
- `cluster_list_dir`
- `cluster_glob`
- `cluster_system_info`
- `cluster_service`
- `cluster_upload`
- `cluster_download`

Single-node interactive session tools (uses `tmux` on POSIX nodes and falls back to protocol-native interactive sessions on Telnet or non-POSIX CLI nodes):

- `cluster_session_open`
- `cluster_session_exec`
- `cluster_session_read`
- `cluster_session_interrupt`
- `cluster_session_close`
- `cluster_session_list`

## Safety

- `password` and `sudo_password` in `nodes.yaml` are plaintext. Prefer SSH keys.
- Do not commit `nodes.yaml`, `.taproot/`, history files, approval files, SSH keys, or VSIX files.
- Taproot enforces remote permissions on the MCP server side.
- Home-internal file tools run without extra prompts, except protected directories such as `~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.kube`, `~/.docker`, and `~/.taproot`, which are denied.
- Paths outside home, `sudo=True`, service mutations, interactive session command execution, and clearly dangerous shell commands are executed and recorded with risk metadata in history.
- The VS Code dashboard highlights risky history entries instead of blocking for approval.
- Legacy approval files and CLI commands remain for compatibility, but they are not part of the normal execution path.

## Development

```bash
python -m pip install -e ".[test]"
python -m pytest
```

VS Code extension:

```bash
cd taproot-plugin
npm install
npm test
```
