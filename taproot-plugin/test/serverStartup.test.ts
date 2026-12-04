import assert from 'node:assert/strict';
import * as cp from 'node:child_process';
import * as net from 'node:net';
import test from 'node:test';

import { isTcpPortOpen, probeTaprootHttpServer, waitForHttpServerReady } from '../src/serverStartup';

test('waitForHttpServerReady waits until the MCP endpoint responds', async () => {
  const child = { exitCode: null } as cp.ChildProcess;
  let calls = 0;
  const fetchImpl = (async () => {
    calls += 1;
    if (calls < 3) {
      throw new Error('ECONNREFUSED');
    }
    return new Response('', { status: 405 });
  }) as typeof fetch;

  await waitForHttpServerReady('http://127.0.0.1:8765/mcp', child, 2_000, fetchImpl);

  assert.equal(calls, 3);
});

test('waitForHttpServerReady fails when the process exits before readiness', async () => {
  const child = { exitCode: null } as cp.ChildProcess;
  let calls = 0;
  const fetchImpl = (async () => {
    calls += 1;
    (child as { exitCode: number | null }).exitCode = 2;
    throw new Error('ECONNREFUSED');
  }) as typeof fetch;

  await assert.rejects(
    waitForHttpServerReady('http://127.0.0.1:8765/mcp', child, 2_000, fetchImpl),
    /process exited before readiness with code 2/,
  );
  assert.equal(calls, 1);
});

test('isTcpPortOpen detects a listening port', async () => {
  const server = net.createServer();
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const address = server.address();
  assert(address && typeof address === 'object');

  assert.equal(await isTcpPortOpen('127.0.0.1', address.port), true);

  await new Promise<void>((resolve, reject) => {
    server.close((error) => error ? reject(error) : resolve());
  });
  assert.equal(await isTcpPortOpen('127.0.0.1', address.port, 100), false);
});

test('probeTaprootHttpServer distinguishes stopped, taproot MCP, and port_conflict', async () => {
  // 1. Closed port -> stopped
  const closedServer = net.createServer();
  await new Promise<void>((resolve) => closedServer.listen(0, '127.0.0.1', resolve));
  const closedAddress = closedServer.address();
  assert(closedAddress && typeof closedAddress === 'object');
  const unusedPort = closedAddress.port;
  await new Promise<void>((resolve, reject) => {
    closedServer.close((error) => (error ? reject(error) : resolve()));
  });

  assert.equal(
    await probeTaprootHttpServer(`http://127.0.0.1:${unusedPort}/mcp`, '127.0.0.1', unusedPort),
    'stopped',
  );

  // 2. Open port serving various mock responses
  const openServer = net.createServer();
  await new Promise<void>((resolve) => openServer.listen(0, '127.0.0.1', resolve));
  const openAddress = openServer.address();
  assert(openAddress && typeof openAddress === 'object');
  const openPort = openAddress.port;
  const url = `http://127.0.0.1:${openPort}/mcp`;

  try {
    // 2a. JSON-RPC initialize returning taproot-mcp
    const taprootJsonFetch = (async () =>
      new Response(
        JSON.stringify({
          jsonrpc: '2.0',
          id: 'taproot-probe',
          result: { serverInfo: { name: 'taproot-mcp', version: '0.2.4' } },
        }),
        { status: 200, headers: { 'content-type': 'application/json' } },
      )) as typeof fetch;
    assert.equal(await probeTaprootHttpServer(url, '127.0.0.1', openPort, taprootJsonFetch), 'taproot');

    // 2b. Streamable HTTP SSE response returning taproot-mcp
    const taprootSseFetch = (async () =>
      new Response(
        'event: message\ndata: {"jsonrpc":"2.0","id":"taproot-probe","result":{"serverInfo":{"name":"taproot-mcp","version":"0.2.4"}}}\n\n',
        { status: 200, headers: { 'content-type': 'text/event-stream' } },
      )) as typeof fetch;
    assert.equal(await probeTaprootHttpServer(url, '127.0.0.1', openPort, taprootSseFetch), 'taproot');

    // 2c. Unrelated HTTP server (404 HTML) -> port_conflict
    const html404Fetch = (async () =>
      new Response('<html><body>404 Not Found</body></html>', {
        status: 404,
        headers: { 'content-type': 'text/html' },
      })) as typeof fetch;
    assert.equal(await probeTaprootHttpServer(url, '127.0.0.1', openPort, html404Fetch), 'port_conflict');

    // 2d. Another MCP server occupying the port -> port_conflict
    const otherMcpFetch = (async () =>
      new Response(
        JSON.stringify({
          jsonrpc: '2.0',
          id: 'taproot-probe',
          result: { serverInfo: { name: 'other-mcp-server', version: '1.0.0' } },
        }),
        { status: 200, headers: { 'content-type': 'application/json' } },
      )) as typeof fetch;
    assert.equal(await probeTaprootHttpServer(url, '127.0.0.1', openPort, otherMcpFetch), 'port_conflict');

    // 2e. Non-HTTP protocol causing fetch error -> port_conflict
    const nonHttpFetch = (async () => {
      throw new Error('Parse Error: Expected HTTP/');
    }) as typeof fetch;
    assert.equal(await probeTaprootHttpServer(url, '127.0.0.1', openPort, nonHttpFetch), 'port_conflict');
  } finally {
    await new Promise<void>((resolve, reject) => {
      openServer.close((error) => (error ? reject(error) : resolve()));
    });
  }
});
