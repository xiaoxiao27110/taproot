const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');

const root = path.resolve(__dirname, '..');
const manifest = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'));
const vsixPath = path.resolve(root, process.argv[2] || `${manifest.name}-${manifest.version}.vsix`);

function unzip(args) {
  return execFileSync('unzip', args, { encoding: 'utf8' });
}

function readArchiveJson(entry) {
  return JSON.parse(unzip(['-p', vsixPath, entry]));
}

assert(fs.existsSync(vsixPath), `VSIX not found: ${vsixPath}`);

const entries = new Set(unzip(['-Z1', vsixPath]).trim().split(/\r?\n/).filter(Boolean));
const requiredEntries = [
  'extension/package.json',
  'extension/out/src/extension.js',
  'extension/out/src/backendManager.js',
  'extension/out/src/configModel.js',
  'extension/out/src/processError.js',
  'extension/out/src/serverStartup.js',
  'extension/media/icon.png',
  'extension/media/taproot-icons.woff',
  'extension/media/taproot-status.svg',
  'extension/node_modules/js-yaml/package.json',
  'extension/node_modules/argparse/package.json',
  'extension/node_modules/@vscode/codicons/dist/codicon.css',
  'extension/node_modules/@vscode/codicons/dist/codicon.ttf',
];

for (const entry of requiredEntries) {
  assert(entries.has(entry), `VSIX is missing required runtime file: ${entry}`);
}

const bundledWheels = [...entries].filter((entry) =>
  /^extension\/backend\/taproot_mcp-[^-]+-py3-none-any\.whl$/.test(entry),
);
assert(bundledWheels.length >= 1, 'VSIX is missing bundled taproot_mcp-*-py3-none-any.whl in extension/backend/');
const pyprojectPath = path.resolve(root, '..', 'pyproject.toml');
if (fs.existsSync(pyprojectPath)) {
  const pyproject = fs.readFileSync(pyprojectPath, 'utf8');
  const versionMatch = pyproject.match(/^version\s*=\s*"([^"]+)"/m);
  if (versionMatch) {
    const expectedWheel = `extension/backend/taproot_mcp-${versionMatch[1]}-py3-none-any.whl`;
    assert(
      entries.has(expectedWheel),
      `VSIX bundled wheel does not match pyproject.toml version (${expectedWheel}); found: ${bundledWheels.join(', ')}`,
    );
  }
}

const forbiddenEntries = [
  'extension/src/extension.ts',
  'extension/test/manifest.test.ts',
  'extension/out/test/manifest.test.js',
  'extension/nodes.yaml',
  'extension/.taproot/history.jsonl',
];

for (const entry of forbiddenEntries) {
  assert(!entries.has(entry), `VSIX contains a forbidden file: ${entry}`);
}

for (const entry of entries) {
  assert(!entry.startsWith('extension/test/'), `VSIX contains tests: ${entry}`);
  assert(!entry.startsWith('extension/src/'), `VSIX contains TypeScript sources: ${entry}`);
  assert(!entry.startsWith('extension/.taproot/'), `VSIX contains local Taproot state: ${entry}`);
  assert(!entry.endsWith('.vsix'), `VSIX contains a nested VSIX: ${entry}`);
  assert(!entry.endsWith('Extension_副本.html'), `VSIX contains a copied extension HTML export: ${entry}`);
}

const packagedManifest = readArchiveJson('extension/package.json');
const commands = packagedManifest.contributes?.commands?.map((command) => command.command) || [];
const commandPalette = packagedManifest.contributes?.menus?.commandPalette?.map((item) => item.command) || [];
const viewTitle = packagedManifest.contributes?.menus?.['view/title']?.map((item) => item.command) || [];
assert.equal(packagedManifest.main, './out/src/extension.js');
assert.equal(packagedManifest.repository?.url, 'https://github.com/xiaoxiao27110/taproot.git');
assert.equal(packagedManifest.preview, true);
assert.equal(packagedManifest.icon, 'media/icon.png');
assert.equal(packagedManifest.license, 'SEE LICENSE IN LICENSE');
assert.equal(packagedManifest.publisher, 'xiaoxiao27110');
assert.equal(packagedManifest.activationEvents[0], 'onStartupFinished');
assert(packagedManifest.activationEvents.includes('onView:taproot.nodes'));
assert(packagedManifest.activationEvents.includes('onCommand:taproot.refreshNodes'));
assert(!packagedManifest.activationEvents.includes('onCommand:taproot.installBackend'));
assert(packagedManifest.activationEvents.includes('onCommand:taproot.copyAgentPrompt'));
assert(packagedManifest.activationEvents.includes('onCommand:taproot.updateBackend'));
assert.equal(packagedManifest.contributes?.configuration?.properties?.['taproot.autoStartServer']?.default, true);
assert.deepEqual(packagedManifest.contributes?.mcpServerDefinitionProviders, [
  { id: 'taproot.mcpServer', label: 'Taproot MCP' },
]);
assert.equal(packagedManifest.contributes?.icons?.['taproot-root']?.default?.fontPath, './media/taproot-icons.woff');
assert(commands.includes('taproot.refreshNodes'));
assert(!commands.includes('taproot.installBackend'));
assert(commands.includes('taproot.copyAgentPrompt'));
assert(commands.includes('taproot.updateBackend'));
assert(commands.includes('taproot.startServer'));
assert(commands.includes('taproot.stopServer'));
assert(!commandPalette.includes('taproot.installBackend'));
assert(commandPalette.includes('taproot.copyAgentPrompt'));
assert(commandPalette.includes('taproot.updateBackend'));
assert(!viewTitle.includes('taproot.installBackend'));
assert(viewTitle.includes('taproot.copyAgentPrompt'));

const extensionSource = unzip(['-p', vsixPath, 'extension/out/src/extension.js']);
assert(extensionSource.includes("registerCommand('taproot.refreshNodes'"));
assert(!extensionSource.includes("registerCommand('taproot.installBackend'"));
assert(extensionSource.includes("registerCommand('taproot.copyAgentPrompt'"));
assert(extensionSource.includes("registerCommand('taproot.updateBackend'"));
assert(!extensionSource.includes("case 'installBackend'"));
assert(extensionSource.includes("case 'copyAgentPrompt'"));
assert(extensionSource.includes("case 'updateBackend'"));
assert(extensionSource.includes('alignManagedBackend'));
assert(extensionSource.includes('probeTaprootHttpServer'));
assert(extensionSource.includes('registerMcpServerDefinitionProvider'));
assert(extensionSource.includes("['validate', '--config', configPath]"));
assert(extensionSource.includes('waitForHttpServerReady'));
assert(extensionSource.includes('defaultConfigPath)();'));
assert(!extensionSource.includes('defaultConfigPath)(root);'));
assert(!extensionSource.includes('createInitialConfig('));
assert(!extensionSource.includes('Install with --user'));
assert(extensionSource.includes("registerCommand('taproot.startServer'"));
assert(extensionSource.includes("registerCommand('taproot.stopServer'"));
assert(extensionSource.includes('buildAgentPrompt'));
assert.equal(packagedManifest.name, 'taproot-mcp');
assert.equal(packagedManifest.displayName, 'taproot-mcp');
assert.deepEqual(packagedManifest.extensionKind, ['workspace']);
assert(extensionSource.includes("status.text = '$(taproot-root) taproot-mcp';"));

console.log(`Verified ${path.basename(vsixPath)} contains runtime dependencies and taproot-mcp commands.`);
