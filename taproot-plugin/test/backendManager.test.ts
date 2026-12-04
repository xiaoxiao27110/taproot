import assert from 'node:assert/strict';
import * as fs from 'node:fs/promises';
import * as os from 'node:os';
import * as path from 'node:path';
import test from 'node:test';

import {
  alignManagedBackend,
  CommandResult,
  CommandRunner,
  compareVersions,
  defaultManagedVenvDir,
  detectInstalledVersion,
  findBundledBackendWheel,
  isExplicitCustomCommand,
  managedVenvPaths,
  parseVersionOutput,
  resolveBackendCommand,
} from '../src/backendManager';

function ok(stdout = '', stderr = ''): CommandResult {
  return { stdout, stderr, exitCode: 0 };
}

function fail(stderr = 'failed', exitCode = 1, stdout = ''): CommandResult {
  return { stdout, stderr, exitCode };
}

test('compareVersions compares semantic and multi-digit versions accurately', () => {
  assert.equal(compareVersions('0.2.4', '0.2.4'), 0);
  assert.equal(compareVersions('v0.2.4', '0.2.4'), 0);
  assert.equal(compareVersions('0.2.3', '0.2.4'), -1);
  assert.equal(compareVersions('0.2.10', '0.2.4'), 1);
  assert.equal(compareVersions('1.0.0', '0.9.9'), 1);
  assert.equal(compareVersions('0.2.4rc1', '0.2.4'), -1);
  assert.equal(compareVersions('0.2.4', '0.2.4rc1'), 1);
});

test('parseVersionOutput extracts version from CLI output and bare strings', () => {
  assert.equal(parseVersionOutput('taproot-mcp 0.2.4\n'), '0.2.4');
  assert.equal(parseVersionOutput('0.2.5\n'), '0.2.5');
  assert.equal(parseVersionOutput('v0.3.0\n'), '0.3.0');
  assert.equal(parseVersionOutput('usage: taproot-mcp [-h] ...\nerror: unrecognized arguments: --version'), undefined);
});

test('managedVenvPaths and isExplicitCustomCommand handle Windows and POSIX paths', () => {
  const posixDir = defaultManagedVenvDir('/home/tester', 'linux');
  assert.equal(posixDir, '/home/tester/.local/share/taproot-mcp/venv');
  assert.deepEqual(managedVenvPaths(posixDir, 'linux'), {
    venvDir: '/home/tester/.local/share/taproot-mcp/venv',
    pythonPath: '/home/tester/.local/share/taproot-mcp/venv/bin/python',
    taprootCommandPath: '/home/tester/.local/share/taproot-mcp/venv/bin/taproot-mcp',
  });

  const winDir = defaultManagedVenvDir('C:\\Users\\Alice', 'win32');
  assert.equal(winDir, 'C:\\Users\\Alice\\.local\\share\\taproot-mcp\\venv');
  assert.deepEqual(managedVenvPaths(winDir, 'win32'), {
    venvDir: 'C:\\Users\\Alice\\.local\\share\\taproot-mcp\\venv',
    pythonPath: 'C:\\Users\\Alice\\.local\\share\\taproot-mcp\\venv\\Scripts\\python.exe',
    taprootCommandPath: 'C:\\Users\\Alice\\.local\\share\\taproot-mcp\\venv\\Scripts\\taproot-mcp.exe',
  });

  assert.equal(isExplicitCustomCommand(''), false);
  assert.equal(isExplicitCustomCommand('   '), false);
  assert.equal(isExplicitCustomCommand('taproot-mcp'), false);
  assert.equal(isExplicitCustomCommand('/home/linux/venv/bin/taproot-mcp'), true);
});

test('findBundledBackendWheel picks the highest semantic version wheel', async () => {
  const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), 'taproot-wheels-'));
  try {
    const backendDir = path.join(tmpDir, 'backend');
    await fs.mkdir(backendDir, { recursive: true });
    await fs.writeFile(path.join(backendDir, 'taproot_mcp-0.2.3-py3-none-any.whl'), '');
    await fs.writeFile(path.join(backendDir, 'taproot_mcp-0.2.10-py3-none-any.whl'), '');
    await fs.writeFile(path.join(backendDir, 'taproot_mcp-0.2.4-py3-none-any.whl'), '');
    await fs.writeFile(path.join(backendDir, 'README.txt'), 'ignore');

    const bundled = await findBundledBackendWheel(tmpDir);
    assert(bundled);
    assert.equal(bundled.version, '0.2.10');
    assert.equal(path.basename(bundled.wheelPath), 'taproot_mcp-0.2.10-py3-none-any.whl');
  } finally {
    await fs.rm(tmpDir, { recursive: true, force: true });
  }

  // Also verify the real extension backend directory contains a bundled wheel.
  const pluginRoot = path.resolve(__dirname, '..', '..');
  const realBundled = await findBundledBackendWheel(pluginRoot);
  assert(realBundled, 'expected bundled wheel in taproot-plugin/backend/');
  assert.match(realBundled.version, /^\d+\.\d+\.\d+/);
});

test('detectInstalledVersion falls back to importlib.metadata when legacy backend lacks --version', async () => {
  const calls: Array<{ command: string; args: string[] }> = [];
  const runner: CommandRunner = async (command, args) => {
    calls.push({ command, args });
    if (args[0] === '--version') {
      return fail('taproot-mcp: error: unrecognized arguments: --version', 2);
    }
    if (command === '/venv/bin/python' && args[0] === '-c') {
      return ok('0.2.3\n');
    }
    return fail('unexpected');
  };

  const version = await detectInstalledVersion('/venv/bin/taproot-mcp', '/venv/bin/python', {
    runner,
    platform: 'linux',
    fileExists: async (p) => p === '/venv/bin/python' || p === '/venv/bin/taproot-mcp',
  });

  assert.equal(version, '0.2.3');
  assert.equal(calls.length, 2);
  assert.deepEqual(calls[0], { command: '/venv/bin/taproot-mcp', args: ['--version'] });
  assert.equal(calls[1].command, '/venv/bin/python');
  assert.match(calls[1].args[1], /importlib\.metadata/);
});

test('detectInstalledVersion falls back to script shebang python when sibling python does not exist', async () => {
  const runner: CommandRunner = async (command, args) => {
    if (args[0] === '--version') {
      return fail('unrecognized arguments: --version', 2);
    }
    if (command === '/opt/custom-venv/bin/python3' && args[0] === '-c') {
      return ok('0.2.3\n');
    }
    return fail('unexpected');
  };

  const version = await detectInstalledVersion('/home/user/.local/bin/taproot-mcp', undefined, {
    runner,
    platform: 'linux',
    fileExists: async (p) => p === '/home/user/.local/bin/taproot-mcp' || p === '/opt/custom-venv/bin/python3',
    readHead: async (p) => (p === '/home/user/.local/bin/taproot-mcp' ? '#!/opt/custom-venv/bin/python3\nimport sys\n' : undefined),
  });

  assert.equal(version, '0.2.3');
});

test('resolveBackendCommand prioritizes managed venv, then qualifying PATH command, and preserves custom command', async () => {
  const venvDir = '/home/u/.local/share/taproot-mcp/venv';
  const managedBin = `${venvDir}/bin/taproot-mcp`;
  const managedPy = `${venvDir}/bin/python`;

  // 1. Custom command (OneDeck offline container)
  const custom = await resolveBackendCommand({
    configuredCommand: '/home/linux/venv/bin/taproot-mcp',
    bundledVersion: '0.2.4',
    platform: 'linux',
    fileExists: async (p) => p === '/home/linux/venv/bin/taproot-mcp' || p === '/home/linux/venv/bin/python',
    runner: async (_cmd, args) => (args[0] === '--version' ? ok('taproot-mcp 0.2.4\n') : fail('no')),
  });
  assert.equal(custom.custom, true);
  assert.equal(custom.managed, false);
  assert.equal(custom.command, '/home/linux/venv/bin/taproot-mcp');
  assert.equal(custom.installedVersion, '0.2.4');

  // 2. Managed venv exists -> preferred over PATH
  const managed = await resolveBackendCommand({
    configuredCommand: 'taproot-mcp',
    bundledVersion: '0.2.4',
    venvDir,
    platform: 'linux',
    fileExists: async (p) => p === managedBin || p === managedPy,
    whichCommand: async () => '/usr/local/bin/taproot-mcp',
    runner: async (cmd, args) => {
      if (cmd === managedBin && args[0] === '--version') {
        return ok('taproot-mcp 0.2.3\n');
      }
      return fail('no');
    },
  });
  assert.equal(managed.managed, true);
  assert.equal(managed.command, managedBin);
  assert.equal(managed.installedVersion, '0.2.3');

  // 3. No managed venv, PATH has version >= bundled -> reuse PATH
  const fromPath = await resolveBackendCommand({
    configuredCommand: 'taproot-mcp',
    bundledVersion: '0.2.4',
    venvDir,
    platform: 'linux',
    fileExists: async () => false,
    whichCommand: async () => '/usr/local/bin/taproot-mcp',
    runner: async (cmd, args) => {
      if (cmd === '/usr/local/bin/taproot-mcp' && args[0] === '--version') {
        return ok('taproot-mcp 0.2.5\n');
      }
      return fail('no');
    },
  });
  assert.equal(fromPath.managed, false);
  assert.equal(fromPath.custom, false);
  assert.equal(fromPath.command, '/usr/local/bin/taproot-mcp');
  assert.equal(fromPath.installedVersion, '0.2.5');

  // 4. No managed venv, PATH only has outdated version -> fall back to managed venv target
  const fallbackManaged = await resolveBackendCommand({
    configuredCommand: 'taproot-mcp',
    bundledVersion: '0.2.4',
    venvDir,
    platform: 'linux',
    fileExists: async () => false,
    whichCommand: async () => '/usr/local/bin/taproot-mcp',
    runner: async (cmd, args) => {
      if (cmd === '/usr/local/bin/taproot-mcp' && args[0] === '--version') {
        return ok('taproot-mcp 0.2.3\n');
      }
      return fail('no');
    },
  });
  assert.equal(fallbackManaged.managed, true);
  assert.equal(fallbackManaged.exists, false);
  assert.equal(fallbackManaged.command, managedBin);
});

test('alignManagedBackend upgrades outdated managed venv offline-first without hitting network', async () => {
  const venvDir = '/home/u/.local/share/taproot-mcp/venv';
  const managedBin = `${venvDir}/bin/taproot-mcp`;
  const managedPy = `${venvDir}/bin/python`;
  const wheelPath = '/ext/backend/taproot_mcp-0.2.4-py3-none-any.whl';
  let currentVersion = '0.2.3';
  const calls: Array<{ command: string; args: string[] }> = [];

  const runner: CommandRunner = async (command, args) => {
    calls.push({ command, args });
    if (command === managedBin && args[0] === '--version') {
      if (currentVersion === '0.2.3') {
        return fail('unrecognized arguments: --version', 2);
      }
      return ok(`taproot-mcp ${currentVersion}\n`);
    }
    if (command === managedPy && args[0] === '-c' && args[1].includes('importlib.metadata')) {
      return ok(`${currentVersion}\n`);
    }
    if (command === managedPy && args[1] === 'pip' && args.includes('--no-index') && args.includes('--no-deps')) {
      currentVersion = '0.2.4';
      return ok('Successfully installed taproot-mcp-0.2.4\n');
    }
    if (command === managedPy && args[0] === '-c' && args[1] === 'import taproot_mcp') {
      return ok('');
    }
    return fail(`unexpected call: ${command} ${args.join(' ')}`);
  };

  const result = await alignManagedBackend({
    configuredCommand: 'taproot-mcp',
    venvDir,
    platform: 'linux',
    bundledWheel: { wheelPath, version: '0.2.4' },
    fileExists: async (p) => p === managedBin || p === managedPy,
    runner,
  });

  assert.equal(result.action, 'upgraded');
  assert.equal(result.previousVersion, '0.2.3');
  assert.equal(result.installedVersion, '0.2.4');
  assert.equal(result.offlineUpgradeUsed, true);
  assert.equal(result.onlineFallbackUsed, false);
  const pipCalls = calls.filter((c) => c.args.includes('pip'));
  assert.equal(pipCalls.length, 1);
  assert(pipCalls[0].args.includes('--no-index'));
  assert(pipCalls[0].args.includes('--no-deps'));
  assert(pipCalls[0].args.includes('--force-reinstall'));
});

test('alignManagedBackend falls back to online pip install when offline upgrade fails import check', async () => {
  const venvDir = '/home/u/.local/share/taproot-mcp/venv';
  const managedBin = `${venvDir}/bin/taproot-mcp`;
  const managedPy = `${venvDir}/bin/python`;
  const wheelPath = '/ext/backend/taproot_mcp-0.2.5-py3-none-any.whl';
  let importCalls = 0;
  let upgradedOnline = false;
  const pipInvocations: string[][] = [];

  const runner: CommandRunner = async (command, args) => {
    if (command === managedBin && args[0] === '--version') {
      return ok(upgradedOnline ? 'taproot-mcp 0.2.5\n' : 'taproot-mcp 0.2.3\n');
    }
    if (command === managedPy && args[1] === 'pip') {
      pipInvocations.push(args);
      if (!args.includes('--no-index')) {
        upgradedOnline = true;
      }
      return ok('ok\n');
    }
    if (command === managedPy && args[0] === '-c' && args[1] === 'import taproot_mcp') {
      importCalls += 1;
      return importCalls === 1 ? fail('ModuleNotFoundError: No module named new_dep') : ok('');
    }
    return fail(`unexpected: ${command} ${args.join(' ')}`);
  };

  const result = await alignManagedBackend({
    configuredCommand: 'taproot-mcp',
    venvDir,
    platform: 'linux',
    bundledWheel: { wheelPath, version: '0.2.5' },
    fileExists: async (p) => p === managedBin || p === managedPy,
    runner,
  });

  assert.equal(result.action, 'upgraded');
  assert.equal(result.offlineUpgradeUsed, true);
  assert.equal(result.onlineFallbackUsed, true);
  assert.equal(result.installedVersion, '0.2.5');
  assert.equal(pipInvocations.length, 2);
  assert(pipInvocations[0].includes('--no-index'));
  assert(!pipInvocations[1].includes('--no-index'));
});

test('alignManagedBackend skips custom command without mutating or creating venv (OneDeck offline container)', async () => {
  const pipCalls: string[][] = [];
  const runner: CommandRunner = async (_command, args) => {
    if (args.includes('pip') || args.includes('venv')) {
      pipCalls.push(args);
    }
    if (args[0] === '--version') {
      return ok('taproot-mcp 0.2.3\n');
    }
    return fail('no');
  };

  const result = await alignManagedBackend({
    configuredCommand: '/home/linux/venv/bin/taproot-mcp',
    platform: 'linux',
    bundledWheel: { wheelPath: '/ext/backend/taproot_mcp-0.2.4-py3-none-any.whl', version: '0.2.4' },
    fileExists: async (p) => p === '/home/linux/venv/bin/taproot-mcp' || p === '/home/linux/venv/bin/python',
    runner,
  });

  assert.equal(result.action, 'skipped-custom');
  assert.equal(result.custom, true);
  assert.equal(result.managed, false);
  assert.equal(result.command, '/home/linux/venv/bin/taproot-mcp');
  assert.equal(result.installedVersion, '0.2.3');
  assert.equal(result.bundledVersion, '0.2.4');
  assert.equal(pipCalls.length, 0);
});

test('alignManagedBackend performs zero-write up-to-date check when installed >= bundled', async () => {
  const venvDir = '/home/u/.local/share/taproot-mcp/venv';
  const managedBin = `${venvDir}/bin/taproot-mcp`;
  const managedPy = `${venvDir}/bin/python`;
  let mutated = false;

  const result = await alignManagedBackend({
    configuredCommand: 'taproot-mcp',
    venvDir,
    platform: 'linux',
    bundledWheel: { wheelPath: '/ext/backend/taproot_mcp-0.2.4-py3-none-any.whl', version: '0.2.4' },
    fileExists: async (p) => p === managedBin || p === managedPy,
    runner: async (_cmd, args) => {
      if (args.includes('pip') || args.includes('venv')) {
        mutated = true;
      }
      if (args[0] === '--version') {
        return ok('taproot-mcp 0.2.4\n');
      }
      return fail('no');
    },
  });

  assert.equal(result.action, 'up-to-date');
  assert.equal(result.installedVersion, '0.2.4');
  assert.equal(mutated, false);
});

test('alignManagedBackend fresh-installs managed venv on Windows using py -3', async () => {
  const venvDir = 'C:\\Users\\Dev\\.local\\share\\taproot-mcp\\venv';
  const wheelPath = 'C:\\ext\\backend\\taproot_mcp-0.2.4-py3-none-any.whl';
  const createdFiles = new Set<string>();
  const calls: Array<{ command: string; args: string[] }> = [];

  const runner: CommandRunner = async (command, args) => {
    calls.push({ command, args });
    if (command === 'py' && args[0] === '-3' && args[1] === '-c') {
      return ok('3.12\n');
    }
    if (command === 'py' && args.includes('venv')) {
      createdFiles.add(`${venvDir}\\Scripts\\python.exe`);
      return ok('');
    }
    if (command === `${venvDir}\\Scripts\\python.exe` && args[1] === 'pip') {
      createdFiles.add(`${venvDir}\\Scripts\\taproot-mcp.exe`);
      return ok('Successfully installed');
    }
    if (command === `${venvDir}\\Scripts\\python.exe` && args[1] === 'import taproot_mcp') {
      return ok('');
    }
    if (command === `${venvDir}\\Scripts\\taproot-mcp.exe` && args[0] === '--version') {
      return ok('taproot-mcp 0.2.4\n');
    }
    return fail(`unexpected: ${command} ${args.join(' ')}`);
  };

  const result = await alignManagedBackend({
    configuredCommand: 'taproot-mcp',
    venvDir,
    platform: 'win32',
    bundledWheel: { wheelPath, version: '0.2.4' },
    fileExists: async (p) => createdFiles.has(p),
    whichCommand: async () => undefined,
    mkdir: async () => undefined,
    runner,
  });

  assert.equal(result.action, 'installed');
  assert.equal(result.command, `${venvDir}\\Scripts\\taproot-mcp.exe`);
  assert.equal(result.installedVersion, '0.2.4');
  assert(calls.some((c) => c.command === 'py' && c.args.includes('venv')));
});

test('alignManagedBackend returns failed cleanly when no Python 3.10+ is available', async () => {
  const result = await alignManagedBackend({
    configuredCommand: 'taproot-mcp',
    venvDir: '/tmp/nonexistent-taproot-venv',
    platform: 'linux',
    bundledWheel: { wheelPath: '/ext/backend/taproot_mcp-0.2.4-py3-none-any.whl', version: '0.2.4' },
    fileExists: async () => false,
    whichCommand: async () => undefined,
    mkdir: async () => undefined,
    runner: async (_cmd, args) => {
      if (args[0] === '-c') {
        return ok('3.9\n');
      }
      return fail('not found');
    },
  });

  assert.equal(result.action, 'failed');
  assert.match(result.error || '', /Python 3\.10\+/);
});

test('detectInstalledVersion reads version via real Python importlib.metadata fallback in a temporary venv', async () => {
  const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), 'taproot-real-venv-'));
  try {
    const binDir = path.join(tmpDir, 'bin');
    const siteDir = path.join(tmpDir, 'site-packages');
    const distInfoDir = path.join(siteDir, 'taproot_mcp-0.2.3.dist-info');
    await fs.mkdir(binDir, { recursive: true });
    await fs.mkdir(distInfoDir, { recursive: true });
    await fs.writeFile(
      path.join(distInfoDir, 'METADATA'),
      'Metadata-Version: 2.1\nName: taproot-mcp\nVersion: 0.2.3\n',
      'utf8',
    );

    // Fake legacy taproot-mcp script that exits 2 on --version (like v0.2.3).
    const fakeCmd = path.join(binDir, 'taproot-mcp');
    await fs.writeFile(
      fakeCmd,
      '#!/bin/sh\necho "taproot-mcp: error: unrecognized arguments: --version" >&2\nexit 2\n',
      { mode: 0o755 },
    );

    // Wrapper python in the same bin/ directory pointing PYTHONPATH at our fake dist-info.
    const fakePy = path.join(binDir, 'python');
    await fs.writeFile(
      fakePy,
      `#!/bin/sh\nPYTHONPATH="${siteDir}:$PYTHONPATH" exec python3 "$@"\n`,
      { mode: 0o755 },
    );

    const detected = await detectInstalledVersion(fakeCmd);
    assert.equal(detected, '0.2.3');
  } finally {
    await fs.rm(tmpDir, { recursive: true, force: true });
  }
});
