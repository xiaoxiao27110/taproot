import assert from 'node:assert/strict';
import test from 'node:test';

import { buildAgentPrompt } from '../src/agentPrompt';

test('buildAgentPrompt describes the shared HTTP Taproot backend with local wheel preference and version check', () => {
  const prompt = buildAgentPrompt({
    configPath: '/tmp/nodes.yaml',
    releaseUrl: 'https://github.com/xiaoxiao27110/taproot/releases/latest',
    serverUrl: 'http://127.0.0.1:8765/mcp',
    taprootCommand: '/home/tester/.local/share/taproot-mcp/venv/bin/taproot-mcp',
    bundledWheelPath: '/ext/backend/taproot_mcp-0.2.4-py3-none-any.whl',
    bundledVersion: '0.2.4',
    installedVersion: '0.2.4',
  });

  assert.match(prompt, /streamable-http/);
  assert.match(prompt, /http:\/\/127\.0\.0\.1:8765\/mcp/);
  assert.match(prompt, /\/home\/tester\/\.local\/share\/taproot-mcp\/venv\/bin\/taproot-mcp --version/);
  assert.match(prompt, />= v0\.2\.4/);
  assert.match(prompt, /严禁重新下载或覆盖安装/);
  assert.match(prompt, /\/ext\/backend\/taproot_mcp-0\.2\.4-py3-none-any\.whl/);
  assert.match(prompt, /不要盲目请求 GitHub releases\/latest/);
  assert.match(prompt, /https:\/\/github\.com\/xiaoxiao27110\/taproot\/releases\/latest/);
  assert.match(
    prompt,
    /\/home\/tester\/\.local\/share\/taproot-mcp\/venv\/bin\/taproot-mcp serve --config \/tmp\/nodes\.yaml --transport http --host 127\.0\.0\.1 --port 8765/,
  );
  assert.match(prompt, /install --ide vscode\|opencode\|codex\|cursor\|qoder/);
  assert.match(prompt, /cluster_nodes/);
  assert.match(prompt, /nodes\.yaml: \/tmp\/nodes\.yaml/);
});

test('buildAgentPrompt remains backward-compatible without optional wheel fields and adds remote workspace hint', () => {
  const prompt = buildAgentPrompt({
    configPath: '/workspace/nodes.yaml',
    releaseUrl: 'https://github.com/xiaoxiao27110/taproot/releases/latest',
    remoteName: 'ssh-remote',
    serverUrl: 'http://127.0.0.1:8765/mcp',
    taprootCommand: 'taproot-mcp',
  });

  assert.match(prompt, /taproot-mcp --version/);
  assert.match(prompt, /taproot_mcp-\*-py3-none-any\.whl/);
  assert.match(prompt, /远程工作区场景/);
  assert.match(prompt, /ssh-remote/);
});
