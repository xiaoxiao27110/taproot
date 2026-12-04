import * as cp from 'node:child_process';
import * as net from 'node:net';

import { summarizeProcessError } from './processError';

export type HttpServerProbeResult = 'stopped' | 'taproot' | 'port_conflict';

export function isTcpPortOpen(host: string, port: number, timeoutMs = 1_000): Promise<boolean> {
  return new Promise((resolve) => {
    const socket = net.createConnection({ host, port });
    let settled = false;
    const finish = (open: boolean) => {
      if (settled) {
        return;
      }
      settled = true;
      socket.destroy();
      resolve(open);
    };

    socket.setTimeout(timeoutMs);
    socket.once('connect', () => finish(true));
    socket.once('timeout', () => finish(false));
    socket.once('error', () => finish(false));
  });
}

export async function probeTaprootHttpServer(
  url: string,
  host: string,
  port: number,
  fetchImpl: typeof fetch = fetch,
  timeoutMs = 1_500,
): Promise<HttpServerProbeResult> {
  const open = await isTcpPortOpen(host, port, Math.min(timeoutMs, 1_000));
  if (!open) {
    return 'stopped';
  }

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetchImpl(url, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        accept: 'application/json, text/event-stream',
      },
      body: JSON.stringify({
        jsonrpc: '2.0',
        id: 'taproot-probe',
        method: 'initialize',
        params: {
          protocolVersion: '2024-11-05',
          capabilities: {},
          clientInfo: { name: 'taproot-vscode-probe', version: '1.0.0' },
        },
      }),
      signal: controller.signal,
    });
    const bodyText = (await response.text()).slice(0, 8_192);
    return isTaprootMcpResponse(response, bodyText) ? 'taproot' : 'port_conflict';
  } catch {
    return 'port_conflict';
  } finally {
    clearTimeout(timer);
  }
}

function isTaprootMcpResponse(response: Response, bodyText: string): boolean {
  const payload = extractJsonRpcPayload(bodyText, response.headers.get('content-type') || '');
  if (payload && typeof payload === 'object') {
    const record = payload as {
      jsonrpc?: unknown;
      result?: { serverInfo?: { name?: unknown } };
      error?: { message?: unknown };
    };
    const serverName = record.result?.serverInfo?.name;
    if (typeof serverName === 'string') {
      return serverName.toLowerCase() === 'taproot-mcp';
    }
    if (record.jsonrpc === '2.0') {
      if (response.headers.get('mcp-session-id')) {
        return true;
      }
      const errMessage = typeof record.error?.message === 'string' ? record.error.message : '';
      if (
        (response.status === 400 || response.status === 405 || response.status === 406) &&
        /text\/event-stream|mcp-session-id|not acceptable/i.test(errMessage)
      ) {
        return true;
      }
    }
    return false;
  }

  if (response.headers.get('mcp-session-id')) {
    return true;
  }

  return false;
}

function extractJsonRpcPayload(bodyText: string, contentType: string): unknown {
  const trimmed = bodyText.trim();
  if (!trimmed) {
    return undefined;
  }
  try {
    return JSON.parse(trimmed);
  } catch {
    // Fall through to SSE parsing if text/event-stream or SSE-formatted body.
  }

  if (contentType.toLowerCase().includes('text/event-stream') || /^data:/m.test(trimmed)) {
    const dataLines = trimmed
      .split(/\r?\n/)
      .filter((line) => line.startsWith('data:'))
      .map((line) => line.slice(5).trim())
      .filter(Boolean);
    for (const candidate of dataLines) {
      try {
        return JSON.parse(candidate);
      } catch {
        // Keep scanning SSE frames.
      }
    }
  }

  return undefined;
}

export async function waitForHttpServerReady(
  url: string,
  child: cp.ChildProcess,
  timeoutMs: number,
  fetchImpl: typeof fetch = fetch,
): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  let lastError = '';

  while (Date.now() < deadline) {
    if (child.exitCode !== null) {
      throw new Error(`process exited before readiness with code ${child.exitCode}`);
    }

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 1_000);
    try {
      await fetchImpl(url, { method: 'GET', signal: controller.signal });
      await delay(250);
      if (child.exitCode !== null) {
        throw new Error(`process exited before readiness with code ${child.exitCode}`);
      }
      return;
    } catch (error) {
      lastError = summarizeProcessError(error);
    } finally {
      clearTimeout(timer);
    }

    await delay(250);
  }

  throw new Error(`timed out waiting for ${url}${lastError ? ` (${lastError})` : ''}`);
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
