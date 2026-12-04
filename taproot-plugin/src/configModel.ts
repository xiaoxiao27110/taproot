import * as os from 'node:os';
import * as path from 'node:path';
import * as yaml from 'js-yaml';

export type NodeStatus = 'online' | 'warn' | 'error' | 'inactive' | 'checking';
export type NodeProtocol = 'ssh' | 'telnet';

export interface UiDefaults {
  protocol: NodeProtocol;
  user: string;
  port: string;
  pwd: string;
  sudo: string;
  jumpHost: string;
  extra: Record<string, unknown>;
}

export interface UiNode {
  id: number;
  name: string;
  protocol: NodeProtocol;
  host: string;
  user: string;
  port: string;
  pwd: string;
  sudo: string;
  jumpHost: string;
  tags: string[];
  status: NodeStatus;
  error?: string;
  extra: Record<string, unknown>;
}

export interface BackendStatus {
  connected: boolean;
  message: string;
  installedVersion?: string;
  bundledVersion?: string;
  pluginVersion?: string;
  resolvedCommand?: string;
  updateAvailable?: boolean;
  managed?: boolean;
}

export interface ServerStatus {
  running: boolean;
  url: string;
  status?: 'running' | 'stopped' | 'port_conflict';
}

export interface ActivityItem {
  id: string;
  timestamp: string;
  node: string;
  tool: string;
  action: string;
  ok: boolean;
  summary: string;
  detail: Record<string, unknown>;
  risk?: {
    level: 'warning' | 'danger';
    label: string;
    reasons: string[];
    context: Record<string, unknown>;
  };
  error?: string;
}

export type ApprovalDecision = 'approve' | 'remember' | 'reject';

export interface ApprovalItem {
  id: string;
  status: string;
  tool: string;
  target: string;
  details: Record<string, unknown>;
  created_at: string;
  updated_at?: string;
}

export interface DashboardState {
  configPath: string;
  defaults: UiDefaults;
  nodes: UiNode[];
  backend: BackendStatus;
  server?: ServerStatus;
  activities: ActivityItem[];
  approvals: ApprovalItem[];
}

export interface ValidationResult {
  ok: boolean;
  errors: string[];
}

const DEFAULTS: UiDefaults = {
  protocol: 'ssh',
  user: 'admin',
  port: '22',
  pwd: '',
  sudo: '',
  jumpHost: '',
  extra: {},
};

const DEFAULT_KEYS = new Set(['protocol', 'host', 'user', 'port', 'password', 'sudo_password', 'jump_host']);
const NODE_KEYS = new Set(['protocol', 'host', 'user', 'port', 'password', 'sudo_password', 'jump_host', 'tags']);

export function expandHome(filePath: string): string {
  if (filePath === '~') {
    return os.homedir();
  }
  if (filePath.startsWith(`~${path.sep}`) || filePath.startsWith('~/')) {
    return path.join(os.homedir(), filePath.slice(2));
  }
  return filePath;
}

export function defaultConfigPath(): string {
  return path.join(os.homedir(), '.config', 'taproot', 'nodes.yaml');
}

export function parseNodesYaml(text: string, configPath: string, backend: BackendStatus): DashboardState {
  const raw = (yaml.load(text) ?? {}) as Record<string, unknown>;
  const rawDefaults = asRecord(raw.defaults);
  const rawNodes = asRecord(raw.nodes);

  const defaults: UiDefaults = {
    protocol: normalizeProtocol(rawDefaults.protocol, DEFAULTS.protocol),
    user: stringValue(rawDefaults.user, DEFAULTS.user),
    port: stringValue(rawDefaults.port, DEFAULTS.port),
    pwd: stringValue(rawDefaults.password, ''),
    sudo: stringValue(rawDefaults.sudo_password, ''),
    jumpHost: stringValue(rawDefaults.jump_host, '').trim(),
    extra: pickExtra(rawDefaults, DEFAULT_KEYS),
  };

  const nodes: UiNode[] = Object.entries(rawNodes).map(([name, value], index) => {
    const node = asRecord(value);
    const hasExplicitJumpHost = Object.prototype.hasOwnProperty.call(node, 'jump_host');
    const jumpHost = hasExplicitJumpHost
      ? stringValue(node.jump_host, '').trim()
      : defaults.jumpHost;
    return {
      id: index + 1,
      name,
      protocol: normalizeProtocol(node.protocol, defaults.protocol),
      host: stringValue(node.host, stringValue(rawDefaults.host, '')),
      user: stringValue(node.user, ''),
      port: stringValue(node.port, ''),
      pwd: stringValue(node.password, ''),
      sudo: stringValue(node.sudo_password, ''),
      jumpHost,
      tags: Array.isArray(node.tags) ? node.tags.filter((tag): tag is string => typeof tag === 'string') : [],
      status: 'inactive',
      extra: pickExtra(node, NODE_KEYS),
    };
  });

  return { configPath, defaults, nodes, backend, activities: [], approvals: [] };
}

export function emptyState(configPath: string, backend: BackendStatus): DashboardState {
  return {
    configPath,
    defaults: { ...DEFAULTS, extra: {} },
    nodes: [],
    backend,
    activities: [],
    approvals: [],
  };
}

export function serializeNodesYaml(state: DashboardState): string {
  const defaultProtocol = normalizeProtocol(state.defaults.protocol, 'ssh');
  const defaultJumpHost = (state.defaults.jumpHost || '').trim();
  const defaults: Record<string, unknown> = { ...state.defaults.extra };
  if (defaultProtocol === 'telnet') {
    defaults.protocol = 'telnet';
  } else {
    delete defaults.protocol;
  }
  setIfValue(defaults, 'user', state.defaults.user);
  setIfValue(defaults, 'port', numberOrString(state.defaults.port));
  setIfValue(defaults, 'password', state.defaults.pwd);
  setIfValue(defaults, 'sudo_password', state.defaults.sudo);
  setIfValue(defaults, 'jump_host', defaultJumpHost);

  const nodes: Record<string, unknown> = {};
  for (const node of state.nodes) {
    const entry: Record<string, unknown> = { ...node.extra };
    const nodeProtocol = effectiveProtocol(state.defaults, node);
    const nodeJumpHost = (node.jumpHost || '').trim();
    if (nodeProtocol === 'telnet' || nodeProtocol !== defaultProtocol) {
      entry.protocol = nodeProtocol;
    } else {
      delete entry.protocol;
    }
    entry.host = node.host;
    setIfValue(entry, 'user', node.user);
    setIfValue(entry, 'port', numberOrString(node.port));
    setIfValue(entry, 'password', node.pwd);
    setIfValue(entry, 'sudo_password', node.sudo);
    if (nodeJumpHost) {
      entry.jump_host = nodeJumpHost;
    } else if (defaultJumpHost) {
      entry.jump_host = '';
    } else {
      delete entry.jump_host;
    }
    if (node.tags.length > 0) {
      entry.tags = node.tags;
    } else {
      delete entry.tags;
    }
    nodes[node.name] = entry;
  }

  return yaml.dump({ defaults, nodes }, { lineWidth: 100, noRefs: true, sortKeys: false });
}

export function effectiveProtocol(defaults: UiDefaults, node: UiNode): NodeProtocol {
  return normalizeProtocol(node.protocol, normalizeProtocol(defaults.protocol, 'ssh'));
}

export function effectivePort(defaults: UiDefaults, node: UiNode): string {
  if (node.port && node.port.trim()) {
    return node.port.trim();
  }
  const defaultProtocol = normalizeProtocol(defaults.protocol, 'ssh');
  const protocol = effectiveProtocol(defaults, node);
  if (protocol === defaultProtocol && defaults.port && defaults.port.trim()) {
    return defaults.port.trim();
  }
  return protocol === 'telnet' ? '23' : '22';
}

export function validateState(state: DashboardState): ValidationResult {
  const errors: string[] = [];
  const names = state.nodes.map((node) => node.name.trim()).filter(Boolean);
  const seen = new Set<string>();
  const duplicates = new Set<string>();
  const nodeByName = new Map<string, UiNode>();
  for (const node of state.nodes) {
    const name = node.name.trim();
    if (!name) {
      continue;
    }
    if (seen.has(name)) {
      duplicates.add(name);
    } else {
      nodeByName.set(name, node);
    }
    seen.add(name);
  }

  if (state.defaults.port && !/^[0-9]+$/.test(state.defaults.port)) {
    errors.push('defaults.port 必须是数字');
  }

  for (const node of state.nodes) {
    const name = node.name.trim();
    const label = name || `node-${node.id}`;
    if (!name) {
      errors.push(`节点 ${node.id} 缺少名称`);
    }
    if (!node.host.trim()) {
      errors.push(`${label}: host 必填`);
    }
    if (duplicates.has(name)) {
      errors.push(`${label}: 节点名称重复`);
    }
    if (node.port && !/^[0-9]+$/.test(node.port)) {
      errors.push(`${label}.port 必须是数字`);
    }

    const jumpHost = (node.jumpHost || '').trim();
    if (jumpHost) {
      if (name && jumpHost === name) {
        errors.push(`${label}: 跳板机不能指向自身`);
      } else {
        const jumpNode = nodeByName.get(jumpHost);
        if (!jumpNode) {
          errors.push(`${label}: 跳板机 "${jumpHost}" 不存在`);
        } else if (effectiveProtocol(state.defaults, jumpNode) === 'telnet') {
          errors.push(`${label}: 跳板机 "${jumpHost}" 为 Telnet 节点，仅 SSH 节点可作为跳板机`);
        }
      }
    }
  }

  const reportedCycles = new Set<string>();
  for (const node of state.nodes) {
    const startName = node.name.trim();
    if (!startName) {
      continue;
    }
    const visited = new Map<string, number>();
    const chain: string[] = [];
    let current: UiNode | undefined = node;
    while (current) {
      const currentName = current.name.trim();
      if (!currentName) {
        break;
      }
      const cycleStart = visited.get(currentName);
      if (cycleStart !== undefined) {
        const cycle = [...chain.slice(cycleStart), currentName];
        if (cycle.length > 2) {
          const canonical = [...cycle.slice(0, -1)].sort().join('|');
          if (!reportedCycles.has(canonical)) {
            reportedCycles.add(canonical);
            errors.push(`跳板机配置存在环路: ${cycle.join(' -> ')}`);
          }
        }
        break;
      }
      visited.set(currentName, chain.length);
      chain.push(currentName);
      const nextJump = (current.jumpHost || '').trim();
      if (!nextJump || nextJump === currentName) {
        break;
      }
      current = nodeByName.get(nextJump);
    }
  }

  return { ok: errors.length === 0, errors };
}

export function resolveJumpChain(defaults: UiDefaults, node: UiNode, nodes: UiNode[] = []): UiNode[] {
  if (!nodes.length) {
    return [];
  }
  const byName = new Map<string, UiNode>();
  for (const item of nodes) {
    const name = item.name.trim();
    if (name && !byName.has(name)) {
      byName.set(name, item);
    }
  }
  const chain: UiNode[] = [];
  const visited = new Set<string>();
  const selfName = node.name.trim();
  if (selfName) {
    visited.add(selfName);
  }
  let current: UiNode = node;
  while (true) {
    const jumpName = (current.jumpHost || '').trim();
    if (!jumpName || visited.has(jumpName)) {
      break;
    }
    const jumpNode = byName.get(jumpName);
    if (!jumpNode || effectiveProtocol(defaults, jumpNode) !== 'ssh') {
      break;
    }
    visited.add(jumpName);
    chain.push(jumpNode);
    current = jumpNode;
  }
  chain.reverse();
  return chain;
}

export function makeSshCommand(defaults: UiDefaults, node: UiNode, nodes?: UiNode[]): string {
  const connection = resolveSshConnection(defaults, node, nodes);
  const jumpChain = resolveJumpChain(defaults, node, nodes);
  if (jumpChain.length > 0) {
    const hops = formatJumpHops(defaults, jumpChain);
    return `ssh -J ${shellQuote(hops)} -p ${shellQuote(connection.port)} ${shellQuote(connection.destination)}`;
  }
  return `ssh -p ${shellQuote(connection.port)} ${shellQuote(connection.destination)}`;
}

export function makeSshpassCommand(defaults: UiDefaults, node: UiNode, nodes?: UiNode[]): string {
  return `sshpass -e ${makeSshCommand(defaults, node, nodes)}`;
}

export function makeConnectCommand(defaults: UiDefaults, node: UiNode, nodes?: UiNode[]): string {
  const protocol = effectiveProtocol(defaults, node);
  if (protocol !== 'telnet') {
    return makeSshCommand(defaults, node, nodes);
  }
  const port = effectivePort(defaults, node);
  const telnetCommand = `telnet ${shellQuote(node.host)} ${shellQuote(port)}`;
  const jumpChain = resolveJumpChain(defaults, node, nodes);
  if (jumpChain.length === 0) {
    return telnetCommand;
  }
  const lastJump = jumpChain[jumpChain.length - 1];
  const outerJumps = jumpChain.slice(0, -1);
  const lastConnection = resolveSshConnection(defaults, lastJump);
  const parts = ['ssh', '-t'];
  if (outerJumps.length > 0) {
    parts.push('-J', shellQuote(formatJumpHops(defaults, outerJumps)));
  }
  parts.push('-p', shellQuote(lastConnection.port), shellQuote(lastConnection.destination), shellQuote(telnetCommand));
  return parts.join(' ');
}

export function resolveSshConnection(defaults: UiDefaults, node: UiNode, _nodes?: UiNode[]): {
  port: string;
  destination: string;
  password: string;
} {
  const user = node.user || defaults.user;
  const port = effectivePort(defaults, node);
  const destination = user ? `${user}@${node.host}` : node.host;
  return {
    port,
    destination,
    password: node.pwd || defaults.pwd || '',
  };
}

export function stateForSerialization(state: DashboardState): DashboardState {
  const defaultProtocol = normalizeProtocol(state.defaults.protocol, 'ssh');
  return {
    configPath: state.configPath,
    defaults: {
      ...state.defaults,
      protocol: defaultProtocol,
      jumpHost: (state.defaults.jumpHost || '').trim(),
      extra: state.defaults.extra ?? {},
    },
    nodes: state.nodes.map((node, index) => ({
      ...node,
      id: node.id || index + 1,
      protocol: normalizeProtocol(node.protocol, defaultProtocol),
      jumpHost: (node.jumpHost || '').trim(),
      tags: node.tags ?? [],
      extra: node.extra ?? {},
    })),
    backend: state.backend,
    server: state.server,
    activities: state.activities ?? [],
    approvals: state.approvals ?? [],
  };
}

function normalizeProtocol(value: unknown, fallback: NodeProtocol = 'ssh'): NodeProtocol {
  if (typeof value === 'string' && value.trim().toLowerCase() === 'telnet') {
    return 'telnet';
  }
  if (typeof value === 'string' && value.trim().toLowerCase() === 'ssh') {
    return 'ssh';
  }
  return fallback;
}

function formatJumpHops(defaults: UiDefaults, jumpChain: UiNode[]): string {
  return jumpChain
    .map((hop) => {
      const user = hop.user || defaults.user;
      const port = effectivePort(defaults, hop);
      const target = user ? `${user}@${hop.host}` : hop.host;
      return `${target}:${port}`;
    })
    .join(',');
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : {};
}

function stringValue(value: unknown, fallback: string): string {
  if (value === undefined || value === null) {
    return fallback;
  }
  return String(value);
}

function pickExtra(source: Record<string, unknown>, known: Set<string>): Record<string, unknown> {
  const extra: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(source)) {
    if (!known.has(key)) {
      extra[key] = value;
    }
  }
  return extra;
}

function setIfValue(target: Record<string, unknown>, key: string, value: unknown): void {
  if (value === undefined || value === null || value === '') {
    delete target[key];
    return;
  }
  target[key] = value;
}

function numberOrString(value: string): number | string {
  return /^[0-9]+$/.test(value) ? Number(value) : value;
}

function shellQuote(value: string): string {
  if (/^[A-Za-z0-9_@%+=:,./-]+$/.test(value)) {
    return value;
  }
  return `'${value.replace(/'/g, `'\\''`)}'`;
}
