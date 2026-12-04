export interface AgentPromptOptions {
  configPath: string;
  releaseUrl: string;
  remoteName?: string;
  serverUrl: string;
  taprootCommand: string;
  bundledWheelPath?: string;
  bundledVersion?: string;
  installedVersion?: string;
}

export function buildAgentPrompt(options: AgentPromptOptions): string {
  const server = parseServerUrl(options.serverUrl);
  const quotedCommand = shellQuote(options.taprootCommand);
  const versionThreshold = options.bundledVersion ? `v${options.bundledVersion}` : '内置版本';
  const infoLines = [
    `- nodes.yaml: ${options.configPath}`,
    `- 期望 MCP URL: ${options.serverUrl}`,
    `- 当前 taproot-mcp 命令: ${options.taprootCommand}`,
  ];
  if (options.installedVersion) {
    infoLines.push(`- 已检测后端版本: v${options.installedVersion}`);
  }
  if (options.bundledVersion) {
    infoLines.push(`- 插件内置后端版本: v${options.bundledVersion}`);
  }
  if (options.bundledWheelPath) {
    infoLines.push(`- 插件内置本地 wheel: ${options.bundledWheelPath}`);
  }
  infoLines.push(`- Taproot 后端 release（仅本地 wheel 不可用时的备选）: ${options.releaseUrl}`);

  const installStep = options.bundledWheelPath
    ? `2. 如需安装或升级，优先直接离线/本地安装插件自带的本地 wheel（${shellQuote(options.bundledWheelPath)}），例如在隔离的 Python 3.10+ venv 中执行 \`pip install --upgrade ${shellQuote(options.bundledWheelPath)}\`（已有 venv 升级时可先试 \`--no-index --no-deps --upgrade --force-reinstall\`）；不要盲目请求 GitHub releases/latest（避免下载旧版降级或触发 GitHub 403 限流）。仅当本地 wheel 不可用时，再从 ${options.releaseUrl} 获取 taproot_mcp-*-py3-none-any.whl。`
    : `2. 如需安装或升级，优先安装插件内置目录中的本地 taproot_mcp-*-py3-none-any.whl；不要盲目请求 GitHub releases/latest（避免下载旧版降级或触发 GitHub 403 限流）。仅当本地 wheel 不可用时，再从 ${options.releaseUrl} 获取最新 wheel。`;

  const lines = [
    '请在当前 Agent 所在机器上完成 Taproot MCP backend 的版本核对、安装/更新、启动和 MCP 连接。',
    '',
    '已知信息：',
    ...infoLines,
    '',
    '执行要求：',
    `1. 先执行 \`${quotedCommand} --version\` 检查当前版本（旧版不支持 --version 时可用对应 Python 读取 \`importlib.metadata.version("taproot-mcp")\`）；如果已安装版本 >= ${versionThreshold}，严禁重新下载或覆盖安装，直接跳过安装进入第 4 步。`,
    installStep,
    `3. 建议使用隔离的 Python 3.10+ venv（默认 ~/.local/share/taproot-mcp/venv）；安装后确认 \`${quotedCommand} --help\` 可运行。`,
    `4. 用 nodes.yaml 启动 HTTP MCP server: ${quotedCommand} serve --config ${shellQuote(options.configPath)} --transport http --host ${shellQuote(server.host)} --port ${server.port}`,
    `5. 确认 HTTP server 可访问后，可直接执行 \`${quotedCommand} install --ide vscode|opencode|codex|cursor|qoder\`（按你的客户端选择）一键写入 MCP 配置，或手动把当前 Agent 的 MCP 配置连接到下面的 Streamable HTTP server。`,
    '6. 连接成功后先调用 cluster_nodes，确认节点列表；后续所有 Taproot 操作都走这个连接。',
    '',
    'MCP server 配置：',
    '```json',
    JSON.stringify(
      {
        name: 'taproot',
        transport: 'streamable-http',
        url: options.serverUrl,
      },
      null,
      2,
    ),
    '```',
  ];

  if (options.remoteName) {
    lines.push(
      '',
      `当前是 VS Code 远程工作区场景 (${options.remoteName})；安装、启动和 MCP 连接都必须发生在运行 Taproot 插件的同一台远程机器上。`,
    );
  }

  return `${lines.join('\n')}\n`;
}

function parseServerUrl(serverUrl: string): { host: string; port: string } {
  try {
    const parsed = new URL(serverUrl);
    return {
      host: parsed.hostname || '127.0.0.1',
      port: parsed.port || (parsed.protocol === 'https:' ? '443' : '80'),
    };
  } catch {
    return { host: '127.0.0.1', port: '8765' };
  }
}

function shellQuote(value: string): string {
  if (/^[A-Za-z0-9_@%+=:,./-]+$/.test(value)) {
    return value;
  }
  return `'${value.replace(/'/g, `'\\''`)}'`;
}
