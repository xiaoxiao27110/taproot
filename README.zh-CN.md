# Taproot

[English](README.md)

Taproot 是一个运行在本地的集群级 MCP Server，支持通过 SSH 和 Telnet（含多跳 SSH 跳板机）管理远端节点；配套提供 VS Code 扩展（`taproot-mcp`），用于编辑 `nodes.yaml`、巡检节点连通性、自动对齐本地 Python 后端、托管共享 HTTP MCP 服务，并在 VS Code 中自动注册 MCP Server。

GitHub 项目名为 `taproot`，Python 包名为 `taproot-mcp`，VS Code 扩展名为 `taproot-mcp`。

`taproot-mcp` 运行在本地机器（或 Remote-SSH 远端工作区宿主机）上，通过 MCP 暴露统一的集群工具集。远端目标节点不需要安装 Taproot，只需要开放 SSH 或 Telnet 访问。

## 安装

### 方式一：通过 VS Code 扩展（推荐）

从 VS Code Marketplace 安装 `taproot-mcp` 扩展（Remote-SSH 场景下安装在 `SSH: <host>` 侧，而非 `Local` 侧）。

扩展启动后会自动完成以下工作：

- 检测当前 `taproot-mcp` 后端及版本号。
- 使用扩展内置的 `taproot_mcp-0.2.5-py3-none-any.whl` 自动安装或对齐托管虚拟环境（`~/.local/share/taproot-mcp/venv`）；更新已有环境时优先执行离线 `--no-index --no-deps` 升级，仅在依赖缺失时回退联网安装。若手动指定了自定义 `taproot.taprootMcpCommand`，可通过命令面板执行 **taproot-mcp: Update / Align Backend** 确认后升级。
- 在启用 `taproot.autoStartServer`（默认 `true`）且 `nodes.yaml` 已存在时，自动启动或复用本地 HTTP MCP Server（默认 `http://127.0.0.1:8765/mcp`），并检测端口占用冲突。
- 通过 VS Code 原生 MCP Server Provider（`taproot.mcpServer`）自动注册 `Taproot MCP`，VS Code 内置 MCP 客户端可直接发现并使用。

### 方式二：仅安装 CLI（无 VS Code）

从 GitHub Release 安装：

```bash
python -m pip install https://github.com/xiaoxiao27110/taproot/releases/download/v0.2.5/taproot_mcp-0.2.5-py3-none-any.whl
```

无外网离线环境可直接安装已下载的 `.whl` 包：

```bash
python -m pip install --no-index --find-links ./wheelhouse ./taproot_mcp-0.2.5-py3-none-any.whl
```

本地源码开发安装：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

验证安装：

```bash
taproot-mcp --version
taproot-mcp --help
```

## 配置 `nodes.yaml`

配置文件查找顺序：

1. `TAPROOT_CONFIG`
2. `./nodes.yaml`
3. `~/.config/taproot/nodes.yaml`

配置示例（完整模板见 [nodes.yaml.example](nodes.yaml.example)）：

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

关键字段说明：

- `protocol`：连接协议，支持 `ssh`（默认，端口 `22`）和 `telnet`（默认端口 `23`）。Telnet 连接会自动探测远端是 POSIX Shell 还是网络设备 CLI；如设备提示符特殊，可通过 `prompt_regex` 指定正则。
- `jump_host`：跳板机节点名称，必须引用 `nodes.yaml` 中已配置的 `ssh` 节点；支持多跳链式转发，并支持经由 SSH 跳板机访问内网 SSH 或 Telnet 目标节点。配置校验会自动拦截环路或非 SSH 跳板机。
- `password` 与 `sudo_password`：当未单独设置 `sudo_password` 时，`sudo` 操作会自动回退复用节点的 `password`。VS Code 节点编辑界面采用单一密码框（登录与 `sudo` 共用），同时完整保留 `nodes.yaml` 中已有的 `sudo_password` 字段。

`password` 和 `sudo_password` 在文件中为明文存储，建议优先使用 SSH 密钥，并妥善保护配置文件权限。Taproot 不收集遥测数据；不要将 `nodes.yaml`、`.taproot/`、history 文件、approval 文件、SSH 密钥或 VSIX 产物提交到仓库。

## 检查节点与运行 Server

验证配置和节点连通性：

```bash
taproot-mcp check --config ./nodes.yaml
```

仅校验 YAML 结构与跳板拓扑、不发起网络连接：

```bash
taproot-mcp validate --config ./nodes.yaml
```

启动 Streamable HTTP MCP Server（推荐共享给多个 Agent 客户端）：

```bash
taproot-mcp serve --config ./nodes.yaml --transport http --host 127.0.0.1 --port 8765
```

使用默认 stdio transport 启动：

```bash
taproot-mcp serve --config ./nodes.yaml
```

`serve` 允许在 `nodes: {}` 为空时启动；执行节点操作或连通性检查前需先配置节点。

## 连接 MCP 客户端

### 一键写入多 IDE 配置

`taproot-mcp install` 支持为 `vscode`、`opencode`、`codex`、`cursor`、`qoder` 或本机已检测到的全部 IDE（`all`）自动写入/更新 HTTP MCP 配置；支持 JSONC 解析、保留 Codex TOML 注释格式，并在修改已有文件前自动创建带时间戳的备份：

```bash
taproot-mcp install --ide codex
# 仅预览目标路径与配置片段，不写入文件：
taproot-mcp install --ide all --dry-run
```

可选参数：`--url`（默认 `http://127.0.0.1:8765/mcp`）、`--name`（默认 `taproot`）、`--config-path`（仅单 IDE 模式）与 `--dry-run`。

### 通过 Agent 提示词辅助接入

在 VS Code 的 Taproot 面板或命令面板点击 **Copy Agent Prompt** 并粘贴到你的 Agent 工具中。提示词会引导 Agent 先用 `taproot-mcp --version` 核对版本、优先使用扩展内置本地 wheel 安装或升级、启动 HTTP 服务并完成 MCP 配置接入。

### 手动配置示例

Codex（`~/.codex/config.toml`）：

```toml
[mcp_servers.taproot]
url = "http://127.0.0.1:8765/mcp"
```

如果是 VS Code Remote-SSH 窗口，这里的 `127.0.0.1` 指运行 Taproot 扩展的 SSH 宿主机，而非本地桌面终端。Codex 应直接连接该共享 HTTP 端点，无需单独拉起 `taproot-mcp` 子进程。

Claude Code（HTTP 模式）：

```bash
claude mcp add --transport http taproot http://127.0.0.1:8765/mcp
```

Claude Code（stdio 模式）：

```bash
claude mcp add taproot -- taproot-mcp serve --config /absolute/path/to/nodes.yaml
```

## 工具清单

发现工具：

- `cluster_nodes`：返回当前 MCP Server 加载的节点清单（隐藏敏感字段）。MCP 客户端应通过该工具发现节点，而不是直接读取 `nodes.yaml`。

无状态广播工具：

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

单节点交互式会话工具（POSIX 节点优先使用 `tmux`，Telnet 或无 `tmux` / 非 POSIX 设备 CLI 自动使用协议原生独立会话）：

- `cluster_session_open`
- `cluster_session_exec`
- `cluster_session_read`
- `cluster_session_interrupt`
- `cluster_session_close`
- `cluster_session_list`

所有面向节点的工具都返回统一结果信封：

```json
{
  "results": {
    "gpu-node-1": {"ok": true},
    "gpu-node-2": {"ok": false, "error": "connection refused"}
  },
  "summary": {"success": 1, "failed": 1, "total": 2}
}
```

## 远程安全策略与操作历史

Taproot 在 MCP Server 侧执行远程权限控制，本地 Agent 的 sandbox 设置不会给远端节点额外授权：

- 远程文件路径按登录用户的物理 `$HOME` 解析，相对路径和 `~/...` 默认限制在 home 目录内。
- home 内部文件工具默认直接执行，但 `~/.ssh`、`~/.gnupg`、`~/.aws`、`~/.kube`、`~/.docker`、`~/.taproot` 等受保护目录会直接拒绝。
- home 外路径、`sudo=True`、service 变更、`cluster_session_exec` 和明显危险的 `cluster_exec` 命令会执行并在操作历史中记录风险元数据，由 VS Code 面板高亮展示，不阻塞执行。
- 写入、编辑、上传操作的备份集中存放在各远端节点的 `~/.taproot/backups/<path_sha256>/<local-utc-timestamp>--<basename>`（按原始路径保留最新 300 份且不超过 30 天）。
- 每次面向节点的工具调用都会记录到 `<nodes.yaml 目录>/.taproot/history.jsonl`（排除密码字段），可通过 CLI 查看：

```bash
taproot-mcp history --config ./nodes.yaml --node gpu-node-1 --limit 50
```

## 测试

```bash
python -m pip install -e ".[test]"
python -m pytest
```

本地 SSH/tmux 集成测试默认跳过，除非设置了 `TAPROOT_TEST_CONFIG`。详见 [test-flow/README.md](test-flow/README.md)。
