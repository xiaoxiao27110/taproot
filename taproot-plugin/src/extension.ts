import * as cp from 'node:child_process';
import * as fs from 'node:fs/promises';
import * as os from 'node:os';
import * as path from 'node:path';
import * as vscode from 'vscode';

import { buildAgentPrompt } from './agentPrompt';
import {
  DashboardState,
  defaultConfigPath,
  effectivePort,
  effectiveProtocol,
  emptyState,
  expandHome,
  makeConnectCommand,
  makeSshpassCommand,
  parseNodesYaml,
  resolveJumpChain,
  resolveSshConnection,
  serializeNodesYaml,
  stateForSerialization,
  validateState,
} from './configModel';
import { summarizeProcessError } from './processError';
import { isTcpPortOpen, waitForHttpServerReady } from './serverStartup';

interface WebviewMessage {
  type: string;
  state?: DashboardState;
  nodeName?: string;
  command?: string;
  view?: 'config' | 'detail';
}

interface TaprootTreeNode {
  nodeName?: string;
}

const BACKEND_RELEASE_URL = 'https://github.com/xiaoxiao27110/taproot/releases/latest';

export function activate(context: vscode.ExtensionContext): void {
  const dashboard = new TaprootDashboard(context);
  void vscode.commands.executeCommand('setContext', 'taproot.serverStatusKnown', false);
  void dashboard.syncServerRunningContext();
  dashboard.startStatusPolling();
  const treeProvider = new TaprootNodesProvider(dashboard);
  const treeView = vscode.window.createTreeView('taproot.nodes', {
    treeDataProvider: treeProvider,
  });

  context.subscriptions.push(
    treeView,
    dashboard.onDidChangeState(() => treeProvider.refresh()),
    vscode.commands.registerCommand('taproot.openDashboard', (item?: TaprootTreeNode | string) => {
      const nodeName = typeof item === 'string' ? item : item?.nodeName;
      return dashboard.open(nodeName);
    }),
    vscode.commands.registerCommand('taproot.openConfig', (item?: TaprootTreeNode | string) => {
      const nodeName = typeof item === 'string' ? item : item?.nodeName;
      return dashboard.openConfig(nodeName);
    }),
    vscode.commands.registerCommand('taproot.testConnections', async () => {
      await dashboard.testActiveState();
      treeProvider.refresh();
    }),
    vscode.commands.registerCommand('taproot.refreshNodes', () => dashboard.reloadState()),
    vscode.commands.registerCommand('taproot.startServer', () => dashboard.startHttpServer()),
    vscode.commands.registerCommand('taproot.stopServer', () => dashboard.stopHttpServer()),
    vscode.commands.registerCommand('taproot.copyAgentPrompt', () => dashboard.copyAgentPrompt()),
    vscode.commands.registerCommand('taproot.openNodeTerminal', async (item?: TaprootTreeNode) => {
      await dashboard.openTerminalForNode(item?.nodeName);
    }),
    vscode.commands.registerCommand('taproot.copyNodeSsh', async (item?: TaprootTreeNode) => {
      await dashboard.copySshForNode(item?.nodeName);
    }),
  );

  const status = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 50);
  status.command = 'taproot.openDashboard';
  status.text = '$(taproot-root) taproot-mcp';
  status.tooltip = 'Open taproot-mcp dashboard';
  status.show();
  context.subscriptions.push(status);
}

export function deactivate(): void {
  // Nothing to dispose explicitly; subscriptions own all VS Code resources.
}

class TaprootDashboard {
  private panel: vscode.WebviewPanel | undefined;
  private lastState: DashboardState | undefined;
  private pendingNodeName: string | undefined;
  private pendingView: 'config' | undefined;
  private readonly stateEmitter = new vscode.EventEmitter<void>();
  private autoCheckPromise: Promise<DashboardState> | undefined;
  private suppressNextAutoCheck = false;
  private statusPollTimer: NodeJS.Timeout | undefined;
  private serverProcess: cp.ChildProcess | undefined;

  readonly onDidChangeState = this.stateEmitter.event;

  constructor(private readonly context: vscode.ExtensionContext) {
    this.context.subscriptions.push({ dispose: () => this.stopStatusPolling() });
    this.context.subscriptions.push({ dispose: () => void this.stopHttpServer({ silent: true }) });
  }

  startStatusPolling(): void {
    if (this.statusPollTimer) {
      return;
    }
    const intervalMs = this.statusPollIntervalMs();
    if (intervalMs <= 0) {
      return;
    }
    this.statusPollTimer = setInterval(() => {
      void this.pollConnectionStatus();
    }, intervalMs);
    setTimeout(() => {
      void this.pollConnectionStatus();
    }, 1_000);
  }

  stopStatusPolling(): void {
    if (this.statusPollTimer) {
      clearInterval(this.statusPollTimer);
      this.statusPollTimer = undefined;
    }
  }

  async open(nodeName?: string): Promise<void> {
    if (nodeName) {
      this.pendingNodeName = nodeName;
      this.suppressNextAutoCheck = true;
    }

    await revealTaprootSidebar();

    if (this.panel) {
      this.panel.reveal(vscode.ViewColumn.One);
      this.flushPendingSelection();
      this.flushPendingView();
      this.suppressNextAutoCheck = false;
      return;
    }

    this.panel = vscode.window.createWebviewPanel(
      'taprootDashboard',
      'taproot-mcp Nodes',
      vscode.ViewColumn.One,
      {
        enableScripts: true,
        retainContextWhenHidden: true,
        localResourceRoots: [
          vscode.Uri.joinPath(this.context.extensionUri, 'media'),
          vscode.Uri.joinPath(this.context.extensionUri, 'node_modules', '@vscode', 'codicons', 'dist'),
        ],
      },
    );

    this.panel.webview.html = this.html(this.panel.webview);
    this.panel.onDidDispose(() => {
      this.panel = undefined;
    });
    this.panel.webview.onDidReceiveMessage((message: WebviewMessage) => {
      void this.handleMessage(message);
    });
  }

  async testActiveState(): Promise<void> {
    const state = this.lastState ?? await this.loadState();
    await this.runConnectionCheck(state);
  }

  async openConfig(nodeName?: string): Promise<void> {
    this.pendingView = 'config';
    await this.open(nodeName);
  }

  async reloadState(): Promise<DashboardState> {
    const state = await this.loadState();
    await this.postState(state);
    this.stateEmitter.fire();
    this.scheduleAutoCheck(state, { silent: false });
    return state;
  }

  async currentState(): Promise<DashboardState> {
    const state = this.lastState ?? await this.loadState();
    return state;
  }

  async openTerminalForNode(nodeName: string | undefined): Promise<void> {
    await this.openTerminal(await this.loadState(), nodeName);
  }

  async copySshForNode(nodeName: string | undefined): Promise<void> {
    await this.copySsh(await this.loadState(), nodeName);
  }

  async syncServerRunningContext(): Promise<boolean> {
    const running = await this.configuredServerRunning();
    await vscode.commands.executeCommand('setContext', 'taproot.serverRunning', running);
    await vscode.commands.executeCommand('setContext', 'taproot.serverStatusKnown', true);
    return running;
  }

  async startHttpServer(options: { announce?: boolean } = {}): Promise<boolean> {
    const announce = options.announce ?? true;
    if (await this.configuredServerRunning()) {
      if (announce) {
        vscode.window.showInformationMessage(`Taproot MCP server is already running at ${this.serverUrl()}`);
      }
      await this.refreshUiState();
      return true;
    }

    const configPath = this.resolveConfigPath();
    try {
      await fs.access(configPath);
    } catch (error) {
      const err = error as NodeJS.ErrnoException;
      if (err.code === 'ENOENT') {
        const action = await vscode.window.showErrorMessage(
          `Taproot config not found: ${configPath}. Save nodes first, then start the MCP server.`,
          'Open Config',
        );
        if (action === 'Open Config') {
          await this.openConfig();
        }
        return false;
      } else {
        throw error;
      }
    }

    const command = this.taprootCommand();
    try {
      await runProcess(command, ['validate', '--config', configPath], 10_000);
    } catch (error) {
      const message = [
        `Taproot config validation failed: ${summarizeProcessError(error)}.`,
        '确认 taproot.taprootMcpCommand 指向可用的 taproot-mcp；需要安装时请复制 Agent 提示词交给 Agent 处理。',
      ].join(' ');
      const action = await vscode.window.showErrorMessage(message, 'Open Config');
      if (action === 'Open Config') {
        await this.openConfig();
      }
      return false;
    }

    const args = [
      'serve',
      '--config',
      configPath,
      '--transport',
      'http',
      '--host',
      this.httpHost(),
      '--port',
      String(this.httpPort()),
    ];
    let ready = false;
    const child = cp.spawn(command, args, {
      shell: process.platform === 'win32',
      windowsHide: true,
    });

    let output = '';
    child.stdout?.on('data', (chunk: Buffer) => {
      output += chunk.toString('utf8');
    });
    child.stderr?.on('data', (chunk: Buffer) => {
      output += chunk.toString('utf8');
    });
    child.on('error', (error) => {
      this.serverProcess = undefined;
      void this.syncServerRunningContext();
      void this.refreshUiState();
      vscode.window.showErrorMessage(`Taproot MCP server failed to start: ${formatError(error)}`);
    });
    child.on('close', (code) => {
      void (async () => {
        if (this.serverProcess === child) {
          this.serverProcess = undefined;
          await this.syncServerRunningContext();
          await this.refreshUiState();
        }
        if (code !== null && code !== 0 && ready && !(await this.configuredServerRunning())) {
          const detail = output.trim();
          vscode.window.showErrorMessage(`Taproot MCP server exited (${code})${detail ? `: ${detail}` : ''}`);
        }
      })();
    });

    this.serverProcess = child;
    try {
      await waitForHttpServerReady(this.serverUrl(), child, 10_000);
      ready = true;
    } catch (error) {
      if (this.serverProcess === child) {
        this.serverProcess = undefined;
      }
      child.kill();
      if (await this.configuredServerRunning()) {
        await this.syncServerRunningContext();
        await this.refreshUiState();
        if (announce) {
          vscode.window.showInformationMessage(`Taproot MCP server is already running at ${this.serverUrl()}`);
        }
        return true;
      }
      await this.syncServerRunningContext();
      const detail = output.trim();
      vscode.window.showErrorMessage(
        `Taproot MCP server failed to start: ${summarizeProcessError(error)}${detail ? `: ${summarizeProcessError(detail)}` : ''}`,
      );
      await this.refreshUiState();
      return false;
    }
    await this.syncServerRunningContext();
    await this.refreshUiState();
    if (announce) {
      vscode.window.showInformationMessage(`Taproot MCP server started: ${this.serverUrl()}`);
    }
    return true;
  }

  async stopHttpServer(options: { silent?: boolean } = {}): Promise<void> {
    const child = this.serverProcess;
    if (!child) {
      const running = await this.syncServerRunningContext();
      await this.refreshUiState();
      if (!options.silent) {
        if (running) {
          vscode.window.showInformationMessage(
            `Taproot MCP server is running at ${this.serverUrl()}, but it was not started by this VS Code extension. Stop the process that launched it.`,
          );
        } else {
          vscode.window.showInformationMessage('Taproot MCP server is not running.');
        }
      }
      return;
    }
    this.serverProcess = undefined;
    child.kill();
    await vscode.commands.executeCommand('setContext', 'taproot.serverRunning', false);
    await this.refreshUiState();
    if (!options.silent) {
      vscode.window.showInformationMessage('Taproot MCP server stopped.');
    }
  }

  async copyAgentPrompt(options: { announce?: boolean } = {}): Promise<void> {
    const announce = options.announce ?? true;
    const prompt = buildAgentPrompt({
      configPath: this.resolveConfigPath(),
      releaseUrl: BACKEND_RELEASE_URL,
      remoteName: vscode.env.remoteName,
      serverUrl: this.serverUrl(),
      taprootCommand: this.taprootCommand(),
    });
    await vscode.env.clipboard.writeText(prompt);
    await this.refreshUiState();
    const message = '已复制 Agent 提示词。把它粘贴到你的 agent 工具里，让它安装、启动并连接 Taproot backend。';
    this.post({ type: 'toast', message });
    if (announce) {
      vscode.window.showInformationMessage(message);
    }
  }

  private async handleMessage(message: WebviewMessage): Promise<void> {
    try {
      switch (message.type) {
        case 'ready':
          await this.postState(await this.loadState());
          if (this.lastState && !this.consumeAutoCheckSuppression()) {
            this.scheduleAutoCheck(this.lastState, { silent: true });
          }
          this.flushPendingSelection();
          this.flushPendingView();
          break;
        case 'saveConfig':
          await this.saveConfig(requiredState(message));
          break;
        case 'resetConfig':
          await this.postState(await this.loadState());
          if (this.lastState) {
            this.scheduleAutoCheck(this.lastState);
          }
          break;
        case 'testConnections':
          await this.runConnectionCheck(requiredState(message));
          break;
        case 'testNode':
          await this.runConnectionCheck(requiredState(message), message.nodeName);
          break;
        case 'openTerminal':
          await this.openTerminal(requiredState(message), message.nodeName);
          break;
        case 'copySsh':
          await this.copySsh(requiredState(message), message.nodeName);
          break;
        case 'copyAgentPrompt':
          await this.copyAgentPrompt({ announce: false });
          break;
        default:
          this.post({ type: 'error', message: `Unknown message: ${message.type}` });
      }
    } catch (error) {
      this.post({ type: 'error', message: formatError(error) });
    }
  }

  private async loadState(): Promise<DashboardState> {
    const configPath = this.resolveConfigPath();
    const backend = await this.checkBackend();
    const server = await this.localServerState();
    try {
      const text = await fs.readFile(configPath, 'utf8');
      const state = {
        ...parseNodesYaml(text, configPath, backend),
        server,
        activities: await this.loadHistory(configPath),
        approvals: [],
      };
      this.lastState = state;
      return state;
    } catch (error) {
      const err = error as NodeJS.ErrnoException;
      if (err.code === 'ENOENT') {
        const state = {
          ...emptyState(configPath, backend),
          server,
        };
        this.lastState = state;
        return state;
      } else {
        vscode.window.showWarningMessage(`Taproot config load failed: ${formatError(error)}`);
      }
      const state = {
        ...emptyState(configPath, backend),
        server,
      };
      this.lastState = state;
      return state;
    }
  }

  private async loadHistory(configPath: string): Promise<DashboardState['activities']> {
    try {
      const output = await runProcess(
        this.taprootCommand(),
        ['history', '--config', configPath, '--limit', '200'],
        10_000,
      );
      const parsed = JSON.parse(output.stdout);
      if (!Array.isArray(parsed)) {
        return [];
      }
      return parsed
        .filter((item): item is DashboardState['activities'][number] =>
          item &&
          typeof item.id === 'string' &&
          typeof item.node === 'string' &&
          typeof item.tool === 'string' &&
          typeof item.summary === 'string',
        )
        .slice(0, 200);
    } catch {
      return [];
    }
  }

  private async saveConfig(rawState: DashboardState): Promise<void> {
    const state = stateForSerialization(rawState);
    const validation = validateState(state);
    if (!validation.ok) {
      this.post({ type: 'validation', errors: validation.errors });
      return;
    }

    await fs.mkdir(path.dirname(state.configPath), { recursive: true });
    await fs.writeFile(state.configPath, serializeNodesYaml(state), 'utf8');
    const saved = { ...state, server: await this.localServerState() };
    this.lastState = saved;
    this.post({ type: 'saved', state: saved, message: `已保存 ${state.configPath}` });
    this.stateEmitter.fire();
  }

  private async pollConnectionStatus(): Promise<void> {
    if (this.autoCheckPromise) {
      return;
    }
    const state = await this.loadState();
    if (!state.backend.connected || state.nodes.length === 0) {
      this.post({ type: 'statusUpdate', state });
      this.stateEmitter.fire();
      return;
    }
    this.scheduleAutoCheck(state, { silent: true });
  }

  private async runConnectionCheck(
    rawState: DashboardState,
    nodeName?: string,
    options: { silent?: boolean } = {},
  ): Promise<DashboardState> {
    const state = stateForSerialization(rawState);
    if (nodeName && !state.nodes.some((node) => node.name === nodeName)) {
      throw new Error(`未找到节点: ${nodeName}`);
    }
    const targetNodes = nodeName ? collectNodesForCheck(state, nodeName) : state.nodes;
    const checkState = nodeName ? { ...state, nodes: targetNodes } : state;
    const validation = validateState(checkState);
    if (!validation.ok) {
      this.post({ type: 'validation', errors: validation.errors });
      return state;
    }

    const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), 'taproot-mcp-'));
    const tmpConfig = path.join(tmpDir, 'nodes.yaml');
    await fs.writeFile(tmpConfig, serializeNodesYaml(checkState), 'utf8');

    try {
      const command = this.taprootCommand();
      // taproot-mcp check exits 1 when any node fails, but still prints per-node results.
      let checkOutput: string;
      try {
        const output = await runProcess(command, ['check', '--config', tmpConfig], 45_000);
        checkOutput = output.stdout + output.stderr;
      } catch (error) {
        if (error instanceof ProcessExitError && parseCheckOutput(error.stdout + error.stderr).size > 0) {
          checkOutput = error.stdout + error.stderr;
        } else {
          throw error;
        }
      }
      const statuses = parseCheckOutput(checkOutput);
      const nodes = state.nodes.map((node) => {
        if (nodeName && node.name !== nodeName) {
          return node;
        }
        const status = statuses.get(node.name);
        if (!status) {
          return { ...node, status: 'error' as const, error: '未返回连接结果' };
        }
        return status.ok
          ? { ...node, status: 'online' as const, error: undefined }
          : { ...node, status: 'error' as const, error: status.error || '连接失败' };
      });
      const checked = {
        ...state,
        server: await this.localServerState(),
        nodes,
        backend: await this.checkBackend(),
        activities: await this.loadHistory(state.configPath),
      };
      this.lastState = checked;
      if (options.silent) {
        this.post({ type: 'statusUpdate', state: checked });
      } else {
        this.post({
          type: 'testResults',
          state: checked,
          message: testResultMessage(nodes, nodeName),
        });
      }
      this.stateEmitter.fire();
      return checked;
    } finally {
      await fs.rm(tmpDir, { recursive: true, force: true });
    }
  }

  private scheduleAutoCheck(state: DashboardState, options: { silent?: boolean } = {}): void {
    if (this.autoCheckPromise || !state.backend.connected || state.nodes.length === 0) {
      return;
    }
    if (!state.nodes.some((node) => node.status === 'inactive' || node.status === 'checking')) {
      return;
    }
    this.autoCheckPromise = this.runConnectionCheck(state, undefined, options)
      .catch((error) => {
        if (!options.silent) {
          this.post({ type: 'error', message: formatError(error) });
        }
        return state;
      })
      .finally(() => {
        this.autoCheckPromise = undefined;
      });
  }

  private async openTerminal(rawState: DashboardState, nodeName: string | undefined): Promise<void> {
    const state = stateForSerialization(rawState);
    const node = findNode(state, nodeName);
    if (!node) {
      throw new Error('未选择节点');
    }
    const protocol = effectiveProtocol(state.defaults, node);
    const jumpChain = resolveJumpChain(state.defaults, node, state.nodes);
    const command = makeConnectCommand(state.defaults, node, state.nodes);
    const connection = resolveSshConnection(state.defaults, node, state.nodes);
    let terminalCommand = command;
    let terminalEnv: Record<string, string> | undefined;
    let message = `终端执行: ${command}`;

    if (protocol === 'ssh' && jumpChain.length === 0) {
      if (connection.password) {
        const passwordTool = await detectSshPasswordTool();
        if (passwordTool === 'sshpass') {
          terminalCommand = `${makeSshpassCommand(state.defaults, node, state.nodes)}; unset SSHPASS`;
          terminalEnv = { SSHPASS: connection.password };
          message = `正在用配置密码连接: ${command}`;
        } else if (passwordTool === 'expect') {
          const expectScript = await writeExpectSshScript();
          terminalCommand = `expect ${shellQuote(expectScript)}; unset TAPROOT_SSH_PASSWORD TAPROOT_SSH_PORT TAPROOT_SSH_DESTINATION`;
          terminalEnv = {
            TAPROOT_SSH_DESTINATION: connection.destination,
            TAPROOT_SSH_PASSWORD: connection.password,
            TAPROOT_SSH_PORT: connection.port,
          };
          message = `正在用配置密码连接: ${command}`;
        } else {
          message = '已打开 SSH 终端；当前系统没有 sshpass/expect，仍需手动输入密码。建议配置 SSH key。';
        }
      }
    } else if (protocol === 'telnet') {
      message = jumpChain.length > 0
        ? `已打开经由 ${jumpChain.map((item) => item.name).join(' -> ')} 的 Telnet 终端；请按终端提示完成认证`
        : `已打开 Telnet 终端: ${command}`;
    } else {
      message = connection.password
        ? `已打开跳板 SSH 终端（经由 ${jumpChain.map((item) => item.name).join(' -> ')}）；多跳连接需按提示手动输入密码或使用 SSH key`
        : `已打开跳板 SSH 终端: ${command}`;
    }

    const terminal = vscode.window.createTerminal({
      name: `Taproot: ${node.name}`,
      env: terminalEnv,
    });
    terminal.show();
    terminal.sendText(terminalCommand);
    this.post({ type: 'toast', message });
  }

  private async copySsh(rawState: DashboardState, nodeName: string | undefined): Promise<void> {
    const state = stateForSerialization(rawState);
    const node = findNode(state, nodeName);
    if (!node) {
      throw new Error('未选择节点');
    }
    const command = makeConnectCommand(state.defaults, node, state.nodes);
    await vscode.env.clipboard.writeText(command);
    this.post({ type: 'toast', message: `已复制: ${command}` });
  }

  private async postState(state: DashboardState): Promise<boolean> {
    this.lastState = state;
    if (!this.panel) {
      return false;
    }
    const delivered = await this.panel.webview.postMessage({ type: 'state', state });
    if (!delivered) {
      this.panel.webview.html = this.html(this.panel.webview);
    }
    return delivered;
  }

  private post(message: unknown): void {
    this.panel?.webview.postMessage(message);
  }

  private flushPendingSelection(): void {
    if (!this.pendingNodeName) {
      return;
    }
    const view = this.pendingView === 'config' ? 'config' : undefined;
    this.post({ type: 'selectNode', nodeName: this.pendingNodeName, view });
    this.pendingNodeName = undefined;
    if (view) {
      this.pendingView = undefined;
    }
  }

  private flushPendingView(): void {
    if (!this.pendingView) {
      return;
    }
    this.post({ type: 'showConfig' });
    this.pendingView = undefined;
  }

  private consumeAutoCheckSuppression(): boolean {
    const suppressed = this.suppressNextAutoCheck;
    this.suppressNextAutoCheck = false;
    return suppressed;
  }

  private resolveConfigPath(): string {
    const configured = vscode.workspace.getConfiguration('taproot').get<string>('configPath')?.trim();
    if (configured) {
      return path.resolve(expandHome(configured));
    }
    return defaultConfigPath();
  }

  private async localServerState(): Promise<DashboardState['server']> {
    return {
      running: await this.syncServerRunningContext(),
      url: this.serverUrl(),
    };
  }

  private async configuredServerRunning(): Promise<boolean> {
    if (this.serverProcess && this.serverProcess.exitCode === null) {
      return true;
    }
    return isTcpPortOpen(this.httpHost(), this.httpPort());
  }

  private async refreshUiState(): Promise<void> {
    const state = await this.loadState();
    await this.postState(state);
    this.stateEmitter.fire();
  }

  private taprootCommand(): string {
    return vscode.workspace.getConfiguration('taproot').get<string>('taprootMcpCommand')?.trim() || 'taproot-mcp';
  }

  private httpHost(): string {
    return vscode.workspace.getConfiguration('taproot').get<string>('httpHost')?.trim() || '127.0.0.1';
  }

  private httpPort(): number {
    const port = vscode.workspace.getConfiguration('taproot').get<number>('httpPort') ?? 8765;
    return Number.isInteger(port) && port > 0 ? port : 8765;
  }

  private serverUrl(): string {
    return `http://${this.httpHost()}:${this.httpPort()}/mcp`;
  }

  private statusPollIntervalMs(): number {
    const seconds = vscode.workspace.getConfiguration('taproot').get<number>('statusPollIntervalSeconds') ?? 60;
    return Math.max(0, seconds) * 1_000;
  }

  private async checkBackend() {
    const command = this.taprootCommand();
    try {
      await runProcess(command, ['--help'], 10_000);
      return { connected: true, message: 'taproot-mcp 已连接' };
    } catch (error) {
      return { connected: false, message: formatBackendUnavailable(command, error) };
    }
  }

  private html(webview: vscode.Webview): string {
    const nonce = getNonce();
    const scriptUri = webview.asWebviewUri(vscode.Uri.joinPath(this.context.extensionUri, 'media', 'dashboard.js'));
    const styleUri = webview.asWebviewUri(vscode.Uri.joinPath(this.context.extensionUri, 'media', 'dashboard.css'));
    const codiconsUri = webview.asWebviewUri(
      vscode.Uri.joinPath(this.context.extensionUri, 'node_modules', '@vscode', 'codicons', 'dist', 'codicon.css'),
    );
    const csp = [
      `default-src 'none'`,
      `img-src ${webview.cspSource} https: data:`,
      `font-src ${webview.cspSource}`,
      `style-src ${webview.cspSource} 'unsafe-inline'`,
      `script-src 'nonce-${nonce}'`,
    ].join('; ');

    return `<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta http-equiv="Content-Security-Policy" content="${csp}">
  <link rel="stylesheet" href="${codiconsUri}">
  <link rel="stylesheet" href="${styleUri}">
  <title>taproot-mcp Nodes</title>
</head>
<body>
  <div id="app"></div>
  <script nonce="${nonce}" src="${scriptUri}"></script>
</body>
</html>`;
  }
}

function testResultMessage(nodes: DashboardState['nodes'], nodeName?: string): string {
  const scopedNodes = nodeName ? nodes.filter((node) => node.name === nodeName) : nodes;
  const successCount = scopedNodes.filter((node) => node.status === 'online').length;
  const totalCount = scopedNodes.length;
  return `${nodeName ? '刷新完成' : '测试完成'}：成功 ${successCount} / 共 ${totalCount} 个节点`;
}

class TaprootNodesProvider implements vscode.TreeDataProvider<TaprootTreeItem> {
  private readonly emitter = new vscode.EventEmitter<TaprootTreeItem | undefined | null | void>();
  readonly onDidChangeTreeData = this.emitter.event;

  constructor(private readonly dashboard: TaprootDashboard) {}

  refresh(): void {
    this.emitter.fire();
  }

  getTreeItem(element: TaprootTreeItem): vscode.TreeItem {
    return element;
  }

  async getChildren(element?: TaprootTreeItem): Promise<TaprootTreeItem[]> {
    if (element) {
      return [];
    }

    try {
      const state = await this.dashboard.currentState();
      if (state.nodes.length === 0) {
        return [new TaprootMessageItem('No nodes configured', state.configPath)];
      }
      return state.nodes.map((node) => new TaprootNodeItem(node, state));
    } catch (error) {
      return [new TaprootMessageItem('Failed to load nodes', formatError(error))];
    }
  }
}

type TaprootTreeItem = TaprootNodeItem | TaprootMessageItem;

class TaprootNodeItem extends vscode.TreeItem implements TaprootTreeNode {
  readonly nodeName: string;

  constructor(node: DashboardState['nodes'][number], state: DashboardState) {
    super(node.name, vscode.TreeItemCollapsibleState.None);
    this.nodeName = node.name;
    this.contextValue = 'taprootNode';
    const protocol = effectiveProtocol(state.defaults, node);
    const port = effectivePort(state.defaults, node);
    const jumpHost = (node.jumpHost || '').trim();
    const user = node.user || state.defaults.user;
    const endpoint = protocol === 'telnet'
      ? `${node.host || '未配置'}:${port}`
      : `${user}@${node.host || '未配置'}`;
    const badges = [
      protocol === 'telnet' ? '[TELNET]' : undefined,
      jumpHost ? `via ${jumpHost}` : undefined,
    ].filter(Boolean);
    this.description = badges.length > 0 ? `${endpoint} · ${badges.join(' · ')}` : endpoint;
    this.tooltip = [
      `Protocol: ${protocol.toUpperCase()}`,
      `Host: ${node.host || '未配置'}`,
      `Port: ${port}`,
      jumpHost ? `Jump Host: ${jumpHost}` : undefined,
      `Tags: ${node.tags.join(', ') || '-'}`,
      node.error ? `Error: ${node.error}` : undefined,
    ].filter(Boolean).join('\n');
    this.iconPath = statusThemeIcon(node.status);
    this.command = {
      command: 'taproot.openConfig',
      title: 'Edit taproot-mcp Node Config',
      arguments: [node.name],
    };
  }
}

class TaprootMessageItem extends vscode.TreeItem {
  constructor(label: string, detail: string) {
    super(label, vscode.TreeItemCollapsibleState.None);
    this.description = detail;
    this.iconPath = new vscode.ThemeIcon('info');
    this.command = {
      command: 'taproot.openDashboard',
      title: 'Open taproot-mcp Dashboard',
    };
  }
}

function requiredState(message: WebviewMessage): DashboardState {
  if (!message.state) {
    throw new Error(`${message.type} requires state`);
  }
  return message.state;
}

function findNode(state: DashboardState, nodeName: string | undefined) {
  return state.nodes.find((node) => node.name === nodeName) ?? state.nodes[0];
}

function collectNodesForCheck(state: DashboardState, nodeName: string): DashboardState['nodes'] {
  const byName = new Map<string, DashboardState['nodes'][number]>();
  for (const item of state.nodes) {
    const name = item.name.trim();
    if (name && !byName.has(name)) {
      byName.set(name, item);
    }
  }
  const included = new Set<string>();
  let cursor = state.nodes.find((node) => node.name === nodeName);
  while (cursor) {
    const currentName = cursor.name.trim();
    if (!currentName || included.has(currentName)) {
      break;
    }
    included.add(currentName);
    const jumpName = (cursor.jumpHost || '').trim();
    if (!jumpName) {
      break;
    }
    cursor = byName.get(jumpName);
  }
  return state.nodes.filter((node) => included.has(node.name.trim()));
}

class ProcessExitError extends Error {
  constructor(
    message: string,
    readonly code: number | null,
    readonly stdout: string,
    readonly stderr: string,
  ) {
    super(message);
    this.name = 'ProcessExitError';
  }
}

function runProcess(command: string, args: string[], timeoutMs: number): Promise<{ stdout: string; stderr: string }> {
  return new Promise((resolve, reject) => {
    const child = cp.spawn(command, args, {
      shell: process.platform === 'win32',
      windowsHide: true,
    });
    let stdout = '';
    let stderr = '';
    const timer = setTimeout(() => {
      child.kill();
      reject(new Error(`${command} timed out after ${timeoutMs}ms`));
    }, timeoutMs);

    child.stdout.on('data', (chunk: Buffer) => {
      stdout += chunk.toString('utf8');
    });
    child.stderr.on('data', (chunk: Buffer) => {
      stderr += chunk.toString('utf8');
    });
    child.on('error', (error) => {
      clearTimeout(timer);
      reject(error);
    });
    child.on('close', (code) => {
      clearTimeout(timer);
      if (code === 0) {
        resolve({ stdout, stderr });
      } else {
        reject(new ProcessExitError((stderr || stdout || `${command} exited ${code}`).trim(), code, stdout, stderr));
      }
    });
  });
}

function parseCheckOutput(output: string): Map<string, { ok: boolean; error?: string }> {
  const statuses = new Map<string, { ok: boolean; error?: string }>();
  for (const line of output.split(/\r?\n/)) {
    const ok = line.match(/^(.+?):\s+ok\s*$/);
    if (ok) {
      statuses.set(ok[1], { ok: true });
      continue;
    }
    const failed = line.match(/^(.+?):\s+failed\s+-\s+(.+)$/);
    if (failed) {
      statuses.set(failed[1], { ok: false, error: failed[2] });
    }
  }
  return statuses;
}

type SshPasswordTool = 'sshpass' | 'expect' | undefined;

let sshPasswordToolPromise: Promise<SshPasswordTool> | undefined;

function detectSshPasswordTool(): Promise<SshPasswordTool> {
  if (!sshPasswordToolPromise) {
    sshPasswordToolPromise = (async () => {
      if (await commandExists('sshpass')) {
        return 'sshpass';
      }
      if (await commandExists('expect')) {
        return 'expect';
      }
      return undefined;
    })();
  }
  return sshPasswordToolPromise;
}

async function commandExists(command: string): Promise<boolean> {
  const probe = process.platform === 'win32' ? 'where' : 'which';
  try {
    await runProcess(probe, [command], 2_000);
    return true;
  } catch {
    return false;
  }
}

async function writeExpectSshScript(): Promise<string> {
  const scriptPath = path.join(os.tmpdir(), 'taproot-mcp-ssh-login.exp');
  await fs.writeFile(scriptPath, expectSshScript(), { encoding: 'utf8', mode: 0o700 });
  return scriptPath;
}

function expectSshScript(): string {
  return `#!/usr/bin/expect -f
set timeout 20
spawn ssh -p $env(TAPROOT_SSH_PORT) $env(TAPROOT_SSH_DESTINATION)
expect {
  -re {Are you sure you want to continue connecting.*} {
    send "yes\\r"
    exp_continue
  }
  -re {[Pp]assword:} {
    send -- "$env(TAPROOT_SSH_PASSWORD)\\r"
    interact
  }
  timeout {
    interact
  }
  eof {
    exit
  }
}
`;
}

async function revealTaprootSidebar(): Promise<void> {
  try {
    await vscode.commands.executeCommand('workbench.view.extension.taproot');
  } catch {
    // Older VS Code builds may not expose the generated focus command immediately.
  }
}

function statusThemeIcon(status: DashboardState['nodes'][number]['status']): vscode.ThemeIcon {
  switch (status) {
    case 'online':
      return new vscode.ThemeIcon('circle-filled', new vscode.ThemeColor('charts.green'));
    case 'warn':
      return new vscode.ThemeIcon('warning', new vscode.ThemeColor('charts.yellow'));
    case 'error':
      return new vscode.ThemeIcon('circle-filled', new vscode.ThemeColor('disabledForeground'));
    case 'checking':
      return new vscode.ThemeIcon('sync', new vscode.ThemeColor('charts.blue'));
    case 'inactive':
    default:
      return new vscode.ThemeIcon('circle-outline', new vscode.ThemeColor('disabledForeground'));
  }
}

function formatError(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function formatBackendUnavailable(command: string, error: unknown): string {
  if (isMissingCommandError(command, error)) {
    return [
      `taproot-mcp 不可用: 找不到命令 "${command}"。`,
      '请复制 Agent 提示词，让 Agent 在扩展运行的同一环境安装/更新后端，',
      '或在扩展运行的同一环境安装 taproot-mcp。',
      'Remote-SSH 场景下应安装在 SSH 远端。',
    ].join('');
  }
  return `taproot-mcp 不可用: ${formatError(error)}`;
}

function isMissingCommandError(command: string, error: unknown): boolean {
  const errno = error as NodeJS.ErrnoException;
  if (errno.code === 'ENOENT') {
    return true;
  }
  const message = formatError(error).toLowerCase();
  return (
    message.includes(`${command.toLowerCase()}: command not found`) ||
    message.includes(`${command.toLowerCase()}: not found`) ||
    message.includes(`'${command.toLowerCase()}' is not recognized`) ||
    message.startsWith(`'${command.toLowerCase()}' `)
  );
}

function shellQuote(value: string): string {
  if (/^[A-Za-z0-9_@%+=:,./-]+$/.test(value)) {
    return value;
  }
  return `'${value.replace(/'/g, `'\\''`)}'`;
}

function getNonce(): string {
  const chars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789';
  let value = '';
  for (let i = 0; i < 32; i += 1) {
    value += chars.charAt(Math.floor(Math.random() * chars.length));
  }
  return value;
}
