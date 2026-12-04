import * as cp from 'node:child_process';
import * as fs from 'node:fs/promises';
import * as os from 'node:os';
import * as path from 'node:path';

export interface BundledWheelInfo {
  wheelPath: string;
  version: string;
}

export interface CommandResult {
  stdout: string;
  stderr: string;
  exitCode: number | null;
}

export type CommandRunner = (
  command: string,
  args: string[],
  timeoutMs?: number,
) => Promise<CommandResult>;

export interface ManagedVenvPaths {
  venvDir: string;
  pythonPath: string;
  taprootCommandPath: string;
}

export interface BackendDetectionDeps {
  runner?: CommandRunner;
  platform?: NodeJS.Platform;
  fileExists?: (filePath: string) => Promise<boolean>;
  readHead?: (filePath: string) => Promise<string | undefined>;
  whichCommand?: (command: string) => Promise<string | undefined>;
  mkdir?: (dirPath: string) => Promise<void>;
}

export interface ResolveBackendOptions extends BackendDetectionDeps {
  configuredCommand?: string;
  bundledVersion?: string;
  venvDir?: string;
  homeDir?: string;
}

export interface ResolvedBackendCommand {
  command: string;
  managed: boolean;
  custom: boolean;
  pythonPath?: string;
  installedVersion?: string;
  exists: boolean;
}

export type BackendAlignAction =
  | 'up-to-date'
  | 'upgraded'
  | 'installed'
  | 'skipped-custom'
  | 'failed';

export interface AlignBackendOptions extends ResolveBackendOptions {
  extensionPath?: string;
  bundledWheel?: BundledWheelInfo;
  forceUpgradeCustom?: boolean;
}

export interface BackendAlignResult {
  action: BackendAlignAction;
  command: string;
  managed: boolean;
  custom: boolean;
  pythonPath?: string;
  installedVersion?: string;
  previousVersion?: string;
  bundledVersion?: string;
  bundledWheelPath?: string;
  offlineUpgradeUsed?: boolean;
  onlineFallbackUsed?: boolean;
  error?: string;
}

const WHEEL_PATTERN = /^taproot_mcp-([^-]+)-py3-none-any\.whl$/;
const VERSION_METADATA_SCRIPT = "import importlib.metadata as m; print(m.version('taproot-mcp'))";
const PYTHON_VERSION_SCRIPT = 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")';

export function defaultManagedVenvDir(homeDir: string = os.homedir(), platform: NodeJS.Platform = process.platform): string {
  const pathApi = pathModuleFor(platform);
  return pathApi.join(homeDir, '.local', 'share', 'taproot-mcp', 'venv');
}

export function managedVenvPaths(
  venvDir: string = defaultManagedVenvDir(),
  platform: NodeJS.Platform = process.platform,
): ManagedVenvPaths {
  const pathApi = pathModuleFor(platform);
  if (platform === 'win32') {
    return {
      venvDir,
      pythonPath: pathApi.join(venvDir, 'Scripts', 'python.exe'),
      taprootCommandPath: pathApi.join(venvDir, 'Scripts', 'taproot-mcp.exe'),
    };
  }
  return {
    venvDir,
    pythonPath: pathApi.join(venvDir, 'bin', 'python'),
    taprootCommandPath: pathApi.join(venvDir, 'bin', 'taproot-mcp'),
  };
}

export function isExplicitCustomCommand(configuredCommand: string | undefined): boolean {
  const trimmed = (configuredCommand ?? '').trim();
  return trimmed.length > 0 && trimmed !== 'taproot-mcp';
}

export function compareVersions(a: string, b: string): number {
  const parsedA = parseComparableVersion(a);
  const parsedB = parseComparableVersion(b);
  const maxLen = Math.max(parsedA.parts.length, parsedB.parts.length);
  for (let i = 0; i < maxLen; i += 1) {
    const numA = parsedA.parts[i] ?? 0;
    const numB = parsedB.parts[i] ?? 0;
    if (numA !== numB) {
      return numA > numB ? 1 : -1;
    }
  }
  if (parsedA.prerelease === parsedB.prerelease) {
    return 0;
  }
  if (!parsedA.prerelease) {
    return 1;
  }
  if (!parsedB.prerelease) {
    return -1;
  }
  return parsedA.prerelease > parsedB.prerelease ? 1 : -1;
}

export function parseVersionOutput(output: string): string | undefined {
  const lines = output
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
  for (const line of lines) {
    const named = line.match(/^taproot-mcp\s+v?(\d+(?:\.\d+)+(?:[a-zA-Z0-9._+-]*)?)$/i);
    if (named) {
      return named[1];
    }
    const bare = line.match(/^v?(\d+(?:\.\d+)+(?:[a-zA-Z0-9._+-]*)?)$/);
    if (bare) {
      return bare[1];
    }
  }
  return undefined;
}

export async function findBundledBackendWheel(extensionPath: string): Promise<BundledWheelInfo | undefined> {
  const backendDir = path.join(extensionPath, 'backend');
  let entries: string[];
  try {
    entries = await fs.readdir(backendDir);
  } catch {
    return undefined;
  }

  let best: BundledWheelInfo | undefined;
  for (const entry of entries) {
    const match = entry.match(WHEEL_PATTERN);
    if (!match) {
      continue;
    }
    const candidate: BundledWheelInfo = {
      wheelPath: path.join(backendDir, entry),
      version: match[1],
    };
    if (!best || compareVersions(candidate.version, best.version) > 0) {
      best = candidate;
    }
  }
  return best;
}

export async function detectInstalledVersion(
  commandPath: string,
  venvPythonPath?: string,
  deps: BackendDetectionDeps = {},
): Promise<string | undefined> {
  const runner = deps.runner ?? defaultCommandRunner;
  const platform = deps.platform ?? process.platform;
  const fileExists = deps.fileExists ?? defaultFileExists;
  const readHead = deps.readHead ?? defaultReadHead;
  const whichCommand = deps.whichCommand ?? ((cmd: string) => defaultWhichCommand(cmd, platform, runner));

  let missingCommand = false;
  try {
    const result = await runner(commandPath, ['--version'], 10_000);
    if (result.exitCode === 0) {
      const parsed = parseVersionOutput(`${result.stdout}\n${result.stderr}`);
      if (parsed) {
        return parsed;
      }
    }
  } catch (error) {
    if (isCommandNotFoundError(commandPath, error)) {
      missingCommand = true;
    }
  }

  if (missingCommand && !venvPythonPath) {
    return undefined;
  }

  const pythonCandidates = await collectPythonCandidates(commandPath, venvPythonPath, {
    platform,
    fileExists,
    readHead,
    whichCommand,
  });

  for (const candidate of pythonCandidates) {
    try {
      const result = await runner(candidate.command, [...candidate.args, '-c', VERSION_METADATA_SCRIPT], 10_000);
      if (result.exitCode === 0) {
        const parsed = parseVersionOutput(result.stdout);
        if (parsed) {
          return parsed;
        }
      }
    } catch {
      // Try next Python fallback candidate.
    }
  }

  return undefined;
}

export async function resolveBackendCommand(options: ResolveBackendOptions = {}): Promise<ResolvedBackendCommand> {
  const runner = options.runner ?? defaultCommandRunner;
  const platform = options.platform ?? process.platform;
  const fileExists = options.fileExists ?? defaultFileExists;
  const readHead = options.readHead ?? defaultReadHead;
  const whichCommand = options.whichCommand ?? ((cmd: string) => defaultWhichCommand(cmd, platform, runner));
  const deps: BackendDetectionDeps = { runner, platform, fileExists, readHead, whichCommand };

  const configured = (options.configuredCommand ?? '').trim();
  if (isExplicitCustomCommand(configured)) {
    const looksLikePath = hasPathSeparator(configured);
    const resolvedPath = looksLikePath ? configured : await whichCommand(configured);
    const exists = looksLikePath
      ? await fileExists(configured)
      : Boolean(resolvedPath) || (await canInvokeCommand(configured, runner));
    const pythonPath = await findSiblingPython(resolvedPath ?? configured, platform, fileExists, readHead);
    const installedVersion = exists
      ? await detectInstalledVersion(configured, pythonPath, deps)
      : undefined;
    return {
      command: configured,
      managed: false,
      custom: true,
      pythonPath,
      installedVersion,
      exists,
    };
  }

  const venvDir = options.venvDir ?? defaultManagedVenvDir(options.homeDir, platform);
  const venv = managedVenvPaths(venvDir, platform);

  if (await fileExists(venv.taprootCommandPath)) {
    const installedVersion = await detectInstalledVersion(venv.taprootCommandPath, venv.pythonPath, deps);
    return {
      command: venv.taprootCommandPath,
      managed: true,
      custom: false,
      pythonPath: venv.pythonPath,
      installedVersion,
      exists: true,
    };
  }

  const pathCommand = await whichCommand('taproot-mcp');
  if (pathCommand) {
    const pythonPath = await findSiblingPython(pathCommand, platform, fileExists, readHead);
    const installedVersion = await detectInstalledVersion(pathCommand, pythonPath, deps);
    if (
      installedVersion &&
      (!options.bundledVersion || compareVersions(installedVersion, options.bundledVersion) >= 0)
    ) {
      return {
        command: pathCommand,
        managed: false,
        custom: false,
        pythonPath,
        installedVersion,
        exists: true,
      };
    }
  }

  return {
    command: venv.taprootCommandPath,
    managed: true,
    custom: false,
    pythonPath: venv.pythonPath,
    installedVersion: undefined,
    exists: false,
  };
}

export async function alignManagedBackend(options: AlignBackendOptions = {}): Promise<BackendAlignResult> {
  const runner = options.runner ?? defaultCommandRunner;
  const platform = options.platform ?? process.platform;
  const fileExists = options.fileExists ?? defaultFileExists;
  const readHead = options.readHead ?? defaultReadHead;
  const whichCommand = options.whichCommand ?? ((cmd: string) => defaultWhichCommand(cmd, platform, runner));
  const mkdir = options.mkdir ?? ((dirPath: string) => fs.mkdir(dirPath, { recursive: true }).then(() => undefined));
  const deps: BackendDetectionDeps = { runner, platform, fileExists, readHead, whichCommand, mkdir };

  const bundled = options.bundledWheel ?? (options.extensionPath ? await findBundledBackendWheel(options.extensionPath) : undefined);
  const resolved = await resolveBackendCommand({
    ...options,
    ...deps,
    bundledVersion: bundled?.version ?? options.bundledVersion,
  });

  if (resolved.custom) {
    if (
      resolved.exists &&
      resolved.installedVersion &&
      (!bundled || compareVersions(resolved.installedVersion, bundled.version) >= 0)
    ) {
      return {
        action: 'up-to-date',
        command: resolved.command,
        managed: false,
        custom: true,
        pythonPath: resolved.pythonPath,
        installedVersion: resolved.installedVersion,
        bundledVersion: bundled?.version,
        bundledWheelPath: bundled?.wheelPath,
      };
    }

    if (!options.forceUpgradeCustom) {
      return {
        action: 'skipped-custom',
        command: resolved.command,
        managed: false,
        custom: true,
        pythonPath: resolved.pythonPath,
        installedVersion: resolved.installedVersion,
        bundledVersion: bundled?.version,
        bundledWheelPath: bundled?.wheelPath,
      };
    }

    if (!bundled) {
      return {
        action: 'failed',
        command: resolved.command,
        managed: false,
        custom: true,
        pythonPath: resolved.pythonPath,
        installedVersion: resolved.installedVersion,
        error: '插件内未找到内置 taproot-mcp wheel 文件。',
      };
    }

    if (!resolved.pythonPath) {
      return {
        action: 'failed',
        command: resolved.command,
        managed: false,
        custom: true,
        installedVersion: resolved.installedVersion,
        bundledVersion: bundled.version,
        bundledWheelPath: bundled.wheelPath,
        error: `无法定位自定义命令 "${resolved.command}" 对应的 Python 解释器。`,
      };
    }

    return upgradeExistingVenv(
      resolved.command,
      resolved.pythonPath,
      resolved.installedVersion,
      bundled,
      { managed: false, custom: true },
      deps,
    );
  }

  if (!resolved.managed) {
    return {
      action: 'up-to-date',
      command: resolved.command,
      managed: false,
      custom: false,
      pythonPath: resolved.pythonPath,
      installedVersion: resolved.installedVersion,
      bundledVersion: bundled?.version,
      bundledWheelPath: bundled?.wheelPath,
    };
  }

  const venvDir = options.venvDir ?? defaultManagedVenvDir(options.homeDir, platform);
  const venv = managedVenvPaths(venvDir, platform);

  if (!bundled) {
    if (resolved.exists) {
      return {
        action: 'up-to-date',
        command: resolved.command,
        managed: true,
        custom: false,
        pythonPath: venv.pythonPath,
        installedVersion: resolved.installedVersion,
      };
    }
    return {
      action: 'failed',
      command: resolved.command,
      managed: true,
      custom: false,
      pythonPath: venv.pythonPath,
      error: '插件内未找到内置 taproot-mcp wheel 文件。',
    };
  }

  if (
    resolved.exists &&
    resolved.installedVersion &&
    compareVersions(resolved.installedVersion, bundled.version) >= 0
  ) {
    return {
      action: 'up-to-date',
      command: resolved.command,
      managed: true,
      custom: false,
      pythonPath: venv.pythonPath,
      installedVersion: resolved.installedVersion,
      bundledVersion: bundled.version,
      bundledWheelPath: bundled.wheelPath,
    };
  }

  if (resolved.exists) {
    return upgradeExistingVenv(
      resolved.command,
      resolved.pythonPath ?? venv.pythonPath,
      resolved.installedVersion,
      bundled,
      { managed: true, custom: false },
      deps,
    );
  }

  // Fresh install into managed venv.
  try {
    const pythonReady = await fileExists(venv.pythonPath);
    if (!pythonReady) {
      const systemPython = await findSystemPython(platform, runner);
      if (!systemPython) {
        return {
          action: 'failed',
          command: venv.taprootCommandPath,
          managed: true,
          custom: false,
          pythonPath: venv.pythonPath,
          bundledVersion: bundled.version,
          bundledWheelPath: bundled.wheelPath,
          error: '未找到可用的 Python 3.10+，无法创建 Taproot 托管运行环境。',
        };
      }
      const pathApi = pathModuleFor(platform);
      await mkdir(pathApi.dirname(venv.venvDir));
      const venvResult = await runner(systemPython.command, [...systemPython.args, '-m', 'venv', venv.venvDir], 60_000);
      if (venvResult.exitCode !== 0) {
        return {
          action: 'failed',
          command: venv.taprootCommandPath,
          managed: true,
          custom: false,
          pythonPath: venv.pythonPath,
          bundledVersion: bundled.version,
          bundledWheelPath: bundled.wheelPath,
          error: `创建托管 venv 失败: ${formatResultError(venvResult)}`,
        };
      }
    }

    const installResult = await runner(
      venv.pythonPath,
      ['-m', 'pip', 'install', '--upgrade', bundled.wheelPath],
      180_000,
    );
    if (installResult.exitCode !== 0) {
      return {
        action: 'failed',
        command: venv.taprootCommandPath,
        managed: true,
        custom: false,
        pythonPath: venv.pythonPath,
        bundledVersion: bundled.version,
        bundledWheelPath: bundled.wheelPath,
        error: `安装内置 taproot-mcp wheel 失败: ${formatResultError(installResult)}`,
      };
    }

    const verifyResult = await runner(venv.pythonPath, ['-c', 'import taproot_mcp'], 15_000);
    if (verifyResult.exitCode !== 0) {
      return {
        action: 'failed',
        command: venv.taprootCommandPath,
        managed: true,
        custom: false,
        pythonPath: venv.pythonPath,
        bundledVersion: bundled.version,
        bundledWheelPath: bundled.wheelPath,
        error: `安装后自检失败: ${formatResultError(verifyResult)}`,
      };
    }

    const installedVersion = (await detectInstalledVersion(venv.taprootCommandPath, venv.pythonPath, deps)) ?? bundled.version;
    return {
      action: 'installed',
      command: venv.taprootCommandPath,
      managed: true,
      custom: false,
      pythonPath: venv.pythonPath,
      installedVersion,
      bundledVersion: bundled.version,
      bundledWheelPath: bundled.wheelPath,
    };
  } catch (error) {
    return {
      action: 'failed',
      command: venv.taprootCommandPath,
      managed: true,
      custom: false,
      pythonPath: venv.pythonPath,
      bundledVersion: bundled.version,
      bundledWheelPath: bundled.wheelPath,
      error: error instanceof Error ? error.message : String(error),
    };
  }
}

async function upgradeExistingVenv(
  commandPath: string,
  pythonPath: string,
  previousVersion: string | undefined,
  bundled: BundledWheelInfo,
  flags: { managed: boolean; custom: boolean },
  deps: BackendDetectionDeps,
): Promise<BackendAlignResult> {
  const runner = deps.runner ?? defaultCommandRunner;
  let offlineUpgradeUsed = false;
  let onlineFallbackUsed = false;

  try {
    const offlineInstall = await runner(
      pythonPath,
      ['-m', 'pip', 'install', '--no-index', '--no-deps', '--upgrade', '--force-reinstall', bundled.wheelPath],
      120_000,
    );
    let ready = false;
    if (offlineInstall.exitCode === 0) {
      offlineUpgradeUsed = true;
      const importCheck = await runner(pythonPath, ['-c', 'import taproot_mcp'], 15_000);
      if (importCheck.exitCode === 0) {
        ready = true;
      }
    }

    if (!ready) {
      onlineFallbackUsed = true;
      const onlineInstall = await runner(
        pythonPath,
        ['-m', 'pip', 'install', '--upgrade', bundled.wheelPath],
        180_000,
      );
      if (onlineInstall.exitCode !== 0) {
        return {
          action: 'failed',
          command: commandPath,
          managed: flags.managed,
          custom: flags.custom,
          pythonPath,
          previousVersion,
          installedVersion: previousVersion,
          bundledVersion: bundled.version,
          bundledWheelPath: bundled.wheelPath,
          offlineUpgradeUsed,
          onlineFallbackUsed,
          error: `升级内置 taproot-mcp 失败: ${formatResultError(onlineInstall)}`,
        };
      }
      const importCheck = await runner(pythonPath, ['-c', 'import taproot_mcp'], 15_000);
      if (importCheck.exitCode !== 0) {
        return {
          action: 'failed',
          command: commandPath,
          managed: flags.managed,
          custom: flags.custom,
          pythonPath,
          previousVersion,
          installedVersion: previousVersion,
          bundledVersion: bundled.version,
          bundledWheelPath: bundled.wheelPath,
          offlineUpgradeUsed,
          onlineFallbackUsed,
          error: `升级后导入自检失败: ${formatResultError(importCheck)}`,
        };
      }
    }

    const installedVersion = (await detectInstalledVersion(commandPath, pythonPath, deps)) ?? bundled.version;
    return {
      action: 'upgraded',
      command: commandPath,
      managed: flags.managed,
      custom: flags.custom,
      pythonPath,
      previousVersion,
      installedVersion,
      bundledVersion: bundled.version,
      bundledWheelPath: bundled.wheelPath,
      offlineUpgradeUsed,
      onlineFallbackUsed,
    };
  } catch (error) {
    return {
      action: 'failed',
      command: commandPath,
      managed: flags.managed,
      custom: flags.custom,
      pythonPath,
      previousVersion,
      installedVersion: previousVersion,
      bundledVersion: bundled.version,
      bundledWheelPath: bundled.wheelPath,
      offlineUpgradeUsed,
      onlineFallbackUsed,
      error: error instanceof Error ? error.message : String(error),
    };
  }
}

interface PythonCandidate {
  command: string;
  args: string[];
}

async function findSystemPython(
  platform: NodeJS.Platform,
  runner: CommandRunner,
): Promise<PythonCandidate | undefined> {
  const candidates: PythonCandidate[] = platform === 'win32'
    ? [
        { command: 'py', args: ['-3'] },
        { command: 'python', args: [] },
        { command: 'python3', args: [] },
      ]
    : [
        { command: 'python3', args: [] },
        { command: 'python', args: [] },
      ];

  for (const candidate of candidates) {
    try {
      const result = await runner(candidate.command, [...candidate.args, '-c', PYTHON_VERSION_SCRIPT], 10_000);
      if (result.exitCode !== 0) {
        continue;
      }
      const match = result.stdout.trim().match(/^(\d+)\.(\d+)/);
      if (!match) {
        continue;
      }
      const major = Number(match[1]);
      const minor = Number(match[2]);
      if (major > 3 || (major === 3 && minor >= 10)) {
        return candidate;
      }
    } catch {
      // Try next Python executable.
    }
  }

  return undefined;
}

async function collectPythonCandidates(
  commandPath: string,
  venvPythonPath: string | undefined,
  deps: {
    platform: NodeJS.Platform;
    fileExists: (filePath: string) => Promise<boolean>;
    readHead: (filePath: string) => Promise<string | undefined>;
    whichCommand: (command: string) => Promise<string | undefined>;
  },
): Promise<PythonCandidate[]> {
  const seen = new Set<string>();
  const candidates: PythonCandidate[] = [];
  const pushCandidate = (command: string, args: string[] = []) => {
    const key = `${command}\0${args.join('\0')}`;
    if (!command || seen.has(key)) {
      return;
    }
    seen.add(key);
    candidates.push({ command, args });
  };

  if (venvPythonPath) {
    pushCandidate(venvPythonPath);
  }

  const resolvedPath = hasPathSeparator(commandPath) ? commandPath : await deps.whichCommand(commandPath);
  if (resolvedPath) {
    const sibling = await findSiblingPython(resolvedPath, deps.platform, deps.fileExists, deps.readHead);
    if (sibling) {
      pushCandidate(sibling);
    }
    if (deps.platform !== 'win32') {
      const shebang = parseShebangPython(await deps.readHead(resolvedPath));
      if (shebang) {
        pushCandidate(shebang.command, shebang.args);
      }
    }
  }

  return candidates;
}

async function findSiblingPython(
  commandPath: string,
  platform: NodeJS.Platform,
  fileExists: (filePath: string) => Promise<boolean>,
  readHead: (filePath: string) => Promise<string | undefined>,
): Promise<string | undefined> {
  if (!hasPathSeparator(commandPath)) {
    return undefined;
  }
  const pathApi = pathModuleFor(platform);
  const dir = pathApi.dirname(commandPath);
  const names = platform === 'win32' ? ['python.exe'] : ['python', 'python3'];
  for (const name of names) {
    const candidate = pathApi.join(dir, name);
    if (await fileExists(candidate)) {
      return candidate;
    }
  }
  if (platform !== 'win32') {
    const shebang = parseShebangPython(await readHead(commandPath));
    if (shebang && shebang.args.length === 0 && (await fileExists(shebang.command))) {
      return shebang.command;
    }
  }
  return undefined;
}

function parseShebangPython(head: string | undefined): PythonCandidate | undefined {
  if (!head || !head.startsWith('#!')) {
    return undefined;
  }
  const firstLine = head.split(/\r?\n/, 1)[0].slice(2).trim();
  if (!firstLine) {
    return undefined;
  }
  const tokens = firstLine.split(/\s+/).filter(Boolean);
  if (tokens.length === 0) {
    return undefined;
  }
  if (tokens[0].endsWith('/env') && tokens.length >= 2) {
    return { command: tokens[1], args: tokens.slice(2) };
  }
  if (/python/i.test(tokens[0])) {
    return { command: tokens[0], args: tokens.slice(1) };
  }
  return undefined;
}

function parseComparableVersion(raw: string): { parts: number[]; prerelease: string } {
  const cleaned = raw.trim().replace(/^v/i, '');
  const match = cleaned.match(/^(\d+(?:\.\d+)*)(.*)$/);
  if (!match) {
    return { parts: [0], prerelease: cleaned };
  }
  const parts = match[1].split('.').map((part) => Number.parseInt(part, 10) || 0);
  const suffix = (match[2] || '').replace(/^[.-]/, '').trim();
  return { parts, prerelease: suffix };
}

function pathModuleFor(platform: NodeJS.Platform): typeof path.posix | typeof path.win32 {
  return platform === 'win32' ? path.win32 : path.posix;
}

function hasPathSeparator(value: string): boolean {
  return value.includes('/') || value.includes('\\');
}

async function canInvokeCommand(command: string, runner: CommandRunner): Promise<boolean> {
  try {
    const result = await runner(command, ['--help'], 5_000);
    return result.exitCode === 0;
  } catch {
    return false;
  }
}

async function defaultWhichCommand(
  command: string,
  platform: NodeJS.Platform,
  runner: CommandRunner,
): Promise<string | undefined> {
  const probe = platform === 'win32' ? 'where' : 'which';
  try {
    const result = await runner(probe, [command], 3_000);
    if (result.exitCode !== 0) {
      return undefined;
    }
    const first = result.stdout
      .split(/\r?\n/)
      .map((line) => line.trim())
      .find(Boolean);
    return first || undefined;
  } catch {
    return undefined;
  }
}

async function defaultFileExists(filePath: string): Promise<boolean> {
  try {
    await fs.access(filePath);
    return true;
  } catch {
    return false;
  }
}

async function defaultReadHead(filePath: string): Promise<string | undefined> {
  let handle: fs.FileHandle | undefined;
  try {
    handle = await fs.open(filePath, 'r');
    const buffer = Buffer.alloc(256);
    const { bytesRead } = await handle.read(buffer, 0, 256, 0);
    return buffer.subarray(0, bytesRead).toString('utf8');
  } catch {
    return undefined;
  } finally {
    await handle?.close();
  }
}

export function defaultCommandRunner(
  command: string,
  args: string[],
  timeoutMs = 30_000,
): Promise<CommandResult> {
  return new Promise((resolve, reject) => {
    const useShell = process.platform === 'win32' && !(hasPathSeparator(command) && /\.exe$/i.test(command));
    const child = cp.spawn(command, args, {
      shell: useShell,
      windowsHide: true,
    });
    let stdout = '';
    let stderr = '';
    const timer = setTimeout(() => {
      child.kill();
      reject(new Error(`${command} timed out after ${timeoutMs}ms`));
    }, timeoutMs);

    child.stdout?.on('data', (chunk: Buffer) => {
      stdout += chunk.toString('utf8');
    });
    child.stderr?.on('data', (chunk: Buffer) => {
      stderr += chunk.toString('utf8');
    });
    child.on('error', (error) => {
      clearTimeout(timer);
      reject(error);
    });
    child.on('close', (exitCode) => {
      clearTimeout(timer);
      resolve({ stdout, stderr, exitCode });
    });
  });
}

function isCommandNotFoundError(command: string, error: unknown): boolean {
  const errno = error as NodeJS.ErrnoException;
  if (errno?.code === 'ENOENT') {
    return true;
  }
  const message = (error instanceof Error ? error.message : String(error)).toLowerCase();
  const cmd = command.toLowerCase();
  return (
    message.includes(`${cmd}: command not found`) ||
    message.includes(`${cmd}: not found`) ||
    message.includes(`'${cmd}' is not recognized`)
  );
}

function formatResultError(result: CommandResult): string {
  const text = (result.stderr || result.stdout || `exit code ${result.exitCode}`).trim();
  const lines = text
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
  return lines.at(-1) || text;
}
