import assert from 'node:assert/strict';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import * as yaml from 'js-yaml';

import {
  DashboardState,
  defaultConfigPath,
  effectivePort,
  effectiveProtocol,
  emptyState,
  makeConnectCommand,
  makeSshCommand,
  makeSshpassCommand,
  parseNodesYaml,
  resolveJumpChain,
  resolveSshConnection,
  serializeNodesYaml,
  validateState,
} from '../src/configModel';

const backend = { connected: true, message: 'ok' };

test('defaultConfigPath uses the user config location instead of the workspace root', () => {
  assert.equal(defaultConfigPath(), path.join(os.homedir(), '.config', 'taproot', 'nodes.yaml'));
});

test('parseNodesYaml maps PRD config into UI state and preserves extra fields', () => {
  const state = parseNodesYaml(
    `
defaults:
  user: admin
  key: ~/.ssh/id_rsa
  port: 22
  sudo_password: secret
nodes:
  gpu-node-1:
    host: 192.168.1.101
    tags: [gpu, vllm]
  dev-vm:
    host: 192.168.1.200
    user: deploy
    key: ~/.ssh/dev
    port: 2222
    password: pw
    tags: [dev]
`,
    '/tmp/nodes.yaml',
    backend,
  );

  assert.equal(state.defaults.user, 'admin');
  assert.equal(state.defaults.port, '22');
  assert.equal(state.defaults.sudo, 'secret');
  assert.equal(state.defaults.extra.key, '~/.ssh/id_rsa');
  assert.equal(state.nodes.length, 2);
  assert.equal(state.nodes[1].user, 'deploy');
  assert.equal(state.nodes[1].pwd, 'pw');
  assert.equal(state.nodes[1].extra.key, '~/.ssh/dev');
  assert.deepEqual(state.activities, []);
});

test('serializeNodesYaml omits inherited empty overrides but keeps key extras', () => {
  const state = parseNodesYaml(
    `
defaults:
  user: admin
  key: ~/.ssh/id_rsa
  port: 22
nodes:
  gpu-node-1:
    host: localhost
    tags: [local]
`,
    '/tmp/nodes.yaml',
    backend,
  );
  state.nodes[0].user = '';
  state.nodes[0].port = '';
  state.nodes[0].tags.push('vllm');

  const yaml = serializeNodesYaml(state);

  assert.match(yaml, /key: ~\/\.ssh\/id_rsa/);
  assert.match(yaml, /gpu-node-1:/);
  assert.match(yaml, /host: localhost/);
  assert.match(yaml, /- vllm/);
  assert.doesNotMatch(yaml, /gpu-node-1:\n(?:.*\n)*?\s+user:/);
});

test('parseNodesYaml applies defaults.host to nodes for UI validation', () => {
  const state = parseNodesYaml(
    `
defaults:
  host: 192.168.31.51
  user: taproot
  port: 2222
nodes:
  docker-node-01:
    tags: [docker]
`,
    '/tmp/nodes.yaml',
    backend,
  );

  assert.equal(state.nodes[0].host, '192.168.31.51');
  assert.equal(validateState(state).ok, true);

  const yaml = serializeNodesYaml(state);
  assert.match(yaml, /docker-node-01:/);
  assert.match(yaml, /host: 192\.168\.31\.51/);
});

test('emptyState serializes to an initial editable nodes.yaml skeleton', () => {
  const yaml = serializeNodesYaml(emptyState('/tmp/nodes.yaml', backend));

  assert.match(yaml, /defaults:/);
  assert.match(yaml, /user: admin/);
  assert.match(yaml, /port: 22/);
  assert.match(yaml, /nodes: \{\}/);
});

test('validateState catches duplicate names and missing host', () => {
  const state: DashboardState = {
    configPath: '/tmp/nodes.yaml',
    backend,
    defaults: { protocol: 'ssh', user: 'admin', port: '22', pwd: '', sudo: '', jumpHost: '', extra: {} },
    nodes: [
      { id: 1, name: 'node-a', protocol: 'ssh', host: '', user: '', port: '', pwd: '', sudo: '', jumpHost: '', tags: [], status: 'inactive', extra: {} },
      { id: 2, name: 'node-a', protocol: 'ssh', host: 'localhost', user: '', port: 'bad', pwd: '', sudo: '', jumpHost: '', tags: [], status: 'inactive', extra: {} },
    ],
    activities: [],
    approvals: [],
  };

  const result = validateState(state);

  assert.equal(result.ok, false);
  assert(result.errors.some((error) => error.includes('host 必填')));
  assert(result.errors.some((error) => error.includes('名称重复')));
  assert(result.errors.some((error) => error.includes('port')));
});

test('makeSshCommand uses effective defaults and quotes shell-sensitive values', () => {
  const state = parseNodesYaml(
    `
defaults:
  user: admin user
  port: 22
nodes:
  local:
    host: localhost
`,
    '/tmp/nodes.yaml',
    backend,
  );

  assert.equal(makeSshCommand(state.defaults, state.nodes[0]), "ssh -p 22 'admin user@localhost'");
});

test('resolveSshConnection exposes password without printing it in sshpass command', () => {
  const state = parseNodesYaml(
    `
defaults:
  user: admin
  port: 22
  password: default-secret
nodes:
  local:
    host: localhost
    password: node-secret
`,
    '/tmp/nodes.yaml',
    backend,
  );

  assert.deepEqual(resolveSshConnection(state.defaults, state.nodes[0]), {
    port: '22',
    destination: 'admin@localhost',
    password: 'node-secret',
  });
  assert.equal(makeSshpassCommand(state.defaults, state.nodes[0]), 'sshpass -e ssh -p 22 admin@localhost');
  assert.doesNotMatch(makeSshpassCommand(state.defaults, state.nodes[0]), /secret/);
});

test('parseNodesYaml and serializeNodesYaml handle protocol and jump_host minimally with defaults override', () => {
  const legacy = parseNodesYaml(
    `
defaults:
  user: admin
  port: 22
nodes:
  app:
    host: 10.0.0.2
`,
    '/tmp/nodes.yaml',
    backend,
  );
  assert.equal(legacy.defaults.protocol, 'ssh');
  assert.equal(legacy.defaults.jumpHost, '');
  assert.equal(legacy.nodes[0].protocol, 'ssh');
  assert.equal(legacy.nodes[0].jumpHost, '');
  const legacyYaml = serializeNodesYaml(legacy);
  assert.doesNotMatch(legacyYaml, /protocol:/);
  assert.doesNotMatch(legacyYaml, /jump_host:/);

  const parsed = parseNodesYaml(
    `
defaults:
  user: ops
  port: 22
  jump_host: bastion
nodes:
  bastion:
    host: 192.168.1.10
    jump_host: ""
  worker:
    host: 10.0.0.20
  switch1:
    protocol: TELNET
    host: 10.0.0.30
    jump_host: bastion
`,
    '/tmp/nodes.yaml',
    backend,
  );

  assert.equal(parsed.defaults.jumpHost, 'bastion');
  assert.equal(parsed.nodes[0].jumpHost, '');
  assert.equal(parsed.nodes[1].jumpHost, 'bastion');
  assert.equal(parsed.nodes[2].protocol, 'telnet');
  assert.equal(parsed.nodes[2].jumpHost, 'bastion');

  // Switch worker to direct connection while defaults.jumpHost is still set.
  parsed.nodes[1].jumpHost = '';
  const serialized = serializeNodesYaml(parsed);
  const rawSerialized = yaml.load(serialized) as {
    defaults: Record<string, unknown>;
    nodes: Record<string, Record<string, unknown>>;
  };
  assert.equal(rawSerialized.defaults.protocol, undefined);
  assert.equal(rawSerialized.defaults.jump_host, 'bastion');
  assert.equal(rawSerialized.nodes.bastion.protocol, undefined);
  assert.equal(rawSerialized.nodes.bastion.jump_host, '');
  assert.equal(rawSerialized.nodes.worker.protocol, undefined);
  assert.equal(rawSerialized.nodes.worker.jump_host, '');
  assert.equal(rawSerialized.nodes.switch1.protocol, 'telnet');
  assert.equal(rawSerialized.nodes.switch1.jump_host, 'bastion');

  const reparsed = parseNodesYaml(serialized, '/tmp/nodes.yaml', backend);
  assert.equal(reparsed.nodes[0].jumpHost, '');
  assert.equal(reparsed.nodes[1].jumpHost, '');
  assert.equal(reparsed.nodes[2].protocol, 'telnet');
  assert.equal(reparsed.nodes[2].jumpHost, 'bastion');

  // Verify defaults.protocol: telnet with an explicit ssh node override round-trips cleanly.
  const telnetDefault = parseNodesYaml(
    `
defaults:
  protocol: telnet
  user: ops
nodes:
  sw-a:
    host: 10.0.0.11
  bastion:
    protocol: ssh
    host: 10.0.0.12
`,
    '/tmp/nodes.yaml',
    backend,
  );
  assert.equal(telnetDefault.defaults.protocol, 'telnet');
  assert.equal(telnetDefault.nodes[0].protocol, 'telnet');
  assert.equal(telnetDefault.nodes[1].protocol, 'ssh');
  const telnetDefaultSerialized = yaml.load(serializeNodesYaml(telnetDefault)) as {
    defaults: Record<string, unknown>;
    nodes: Record<string, Record<string, unknown>>;
  };
  assert.equal(telnetDefaultSerialized.defaults.protocol, 'telnet');
  assert.equal(telnetDefaultSerialized.nodes['sw-a'].protocol, 'telnet');
  assert.equal(telnetDefaultSerialized.nodes.bastion.protocol, 'ssh');
});

test('effectivePort resolves telnet default 23 independently from ssh defaults.port', () => {
  const state = parseNodesYaml(
    `
defaults:
  user: admin
  port: 2222
nodes:
  ssh-default:
    host: 10.0.0.1
  ssh-custom:
    host: 10.0.0.2
    port: 2200
  telnet-default:
    protocol: telnet
    host: 10.0.0.3
  telnet-custom:
    protocol: telnet
    host: 10.0.0.4
    port: 2323
`,
    '/tmp/nodes.yaml',
    backend,
  );

  assert.equal(effectiveProtocol(state.defaults, state.nodes[0]), 'ssh');
  assert.equal(effectivePort(state.defaults, state.nodes[0]), '2222');
  assert.equal(effectivePort(state.defaults, state.nodes[1]), '2200');
  assert.equal(effectiveProtocol(state.defaults, state.nodes[2]), 'telnet');
  assert.equal(effectivePort(state.defaults, state.nodes[2]), '23');
  assert.equal(effectivePort(state.defaults, state.nodes[3]), '2323');
});

test('validateState rejects missing, self, telnet, and cyclic jump_host targets', () => {
  const badState = parseNodesYaml(
    `
defaults:
  user: admin
  port: 22
nodes:
  missing-hop:
    host: 10.0.0.1
    jump_host: ghost
  self-hop:
    host: 10.0.0.2
    jump_host: self-hop
  sw:
    protocol: telnet
    host: 10.0.0.3
  via-telnet:
    host: 10.0.0.4
    jump_host: sw
  cyc-a:
    host: 10.0.0.5
    jump_host: cyc-b
  cyc-b:
    host: 10.0.0.6
    jump_host: cyc-c
  cyc-c:
    host: 10.0.0.7
    jump_host: cyc-a
`,
    '/tmp/nodes.yaml',
    backend,
  );

  const result = validateState(badState);
  assert.equal(result.ok, false);
  assert(result.errors.some((err) => err.includes('missing-hop') && err.includes('不存在')));
  assert(result.errors.some((err) => err.includes('self-hop') && err.includes('不能指向自身')));
  assert(result.errors.some((err) => err.includes('via-telnet') && err.includes('Telnet')));
  const cycleErrors = result.errors.filter((err) => err.includes('环路'));
  assert.equal(cycleErrors.length, 1);
  assert.match(cycleErrors[0], /cyc-a/);
  assert.match(cycleErrors[0], /cyc-b/);
  assert.match(cycleErrors[0], /cyc-c/);

  const validState = parseNodesYaml(
    `
defaults:
  user: admin
  port: 22
nodes:
  outer:
    host: 192.168.1.1
  inner:
    host: 10.0.0.1
    jump_host: outer
  target:
    host: 10.0.1.1
    jump_host: inner
  router:
    protocol: telnet
    host: 10.0.2.1
    jump_host: inner
`,
    '/tmp/nodes.yaml',
    backend,
  );
  assert.deepEqual(validateState(validState), { ok: true, errors: [] });
});

test('makeConnectCommand and makeSshCommand build direct, single/multi-hop ssh, and direct/tunneled telnet commands', () => {
  const state = parseNodesYaml(
    `
defaults:
  user: admin
  port: 22
nodes:
  outer:
    host: 192.168.1.10
    user: root
    port: 2200
  inner:
    host: 10.0.0.10
    jump_host: outer
  app:
    host: 10.0.1.20
    user: dev
    port: 2222
    jump_host: inner
  direct-sw:
    protocol: telnet
    host: 10.0.2.1
  hop-sw:
    protocol: telnet
    host: 10.0.2.2
    jump_host: outer
  multi-hop-sw:
    protocol: telnet
    host: 10.0.2.3
    port: 2323
    jump_host: inner
`,
    '/tmp/nodes.yaml',
    backend,
  );

  const byName = (name: string) => state.nodes.find((n) => n.name === name)!;

  assert.deepEqual(
    resolveJumpChain(state.defaults, byName('app'), state.nodes).map((n) => n.name),
    ['outer', 'inner'],
  );
  assert.equal(
    makeConnectCommand(state.defaults, byName('outer'), state.nodes),
    'ssh -p 2200 root@192.168.1.10',
  );
  assert.equal(
    makeSshCommand(state.defaults, byName('inner'), state.nodes),
    'ssh -J root@192.168.1.10:2200 -p 22 admin@10.0.0.10',
  );
  assert.equal(
    makeConnectCommand(state.defaults, byName('app'), state.nodes),
    'ssh -J root@192.168.1.10:2200,admin@10.0.0.10:22 -p 2222 dev@10.0.1.20',
  );
  assert.equal(
    makeConnectCommand(state.defaults, byName('direct-sw'), state.nodes),
    'telnet 10.0.2.1 23',
  );
  assert.equal(
    makeConnectCommand(state.defaults, byName('hop-sw'), state.nodes),
    "ssh -t -p 2200 root@192.168.1.10 'telnet 10.0.2.2 23'",
  );
  assert.equal(
    makeConnectCommand(state.defaults, byName('multi-hop-sw'), state.nodes),
    "ssh -t -J root@192.168.1.10:2200 -p 22 admin@10.0.0.10 'telnet 10.0.2.3 2323'",
  );
});
