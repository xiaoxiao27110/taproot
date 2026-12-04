"""Stateful interactive session management (tmux + protocol-native sessions)."""

from __future__ import annotations

import asyncio
import re
import shlex
import uuid
from dataclasses import dataclass
from time import monotonic
from typing import Any, Literal

from taproot_mcp.config import ClusterConfig
from taproot_mcp.models import error_result, make_envelope, ok_result
from taproot_mcp.transport.base import NativeInteractiveSession
from taproot_mcp.transport.pool import TransportPool


SessionBackend = Literal["tmux", "native"]


@dataclass
class SessionRecord:
    """In-memory record mapping a session ID to either a tmux or native session."""

    session_id: str
    node: str
    backend: SessionBackend
    tmux_name: str | None = None
    tmux_bin: str | None = None
    native: NativeInteractiveSession | None = None


class SessionManager:
    """Manage stateful sessions over remote tmux or protocol-native connections."""

    def __init__(self, config: ClusterConfig, pool: TransportPool) -> None:
        """Create a session manager reusing a TransportPool."""

        self.config = config
        self.pool = pool
        self._sessions: dict[str, SessionRecord] = {}
        self._tmux_bins: dict[str, str] = {}

    async def update_config(self, config: ClusterConfig) -> None:
        """Replace cluster config and close/forget sessions bound to the old config."""

        if config == self.config:
            self.config = config
            return
        await self.aclose()
        self.config = config
        self._sessions.clear()
        self._tmux_bins.clear()

    async def aclose(self) -> None:
        """Close all locally managed protocol-native interactive sessions."""

        native_records = [
            rec for rec in list(self._sessions.values()) if rec.backend == "native"
        ]
        for rec in native_records:
            self._sessions.pop(rec.session_id, None)
            if rec.native is not None:
                try:
                    await rec.native.close()
                except Exception:
                    pass

    def node_for_session(self, session_id: str) -> str | None:
        """Return the node for a known in-memory session."""

        record = self._sessions.get(session_id)
        return record.node if record is not None else None

    async def open(self, node: str) -> dict[str, Any]:
        """Open a persistent session on one node (tmux preferred on POSIX, native fallback)."""

        if node not in self.config.nodes:
            return make_envelope({node: error_result(f"unknown node: {node}")})

        try:
            transport = await self.pool.get(node)
        except Exception as exc:
            return make_envelope({node: error_result(str(exc) or exc.__class__.__name__)})

        caps = transport.capabilities
        if caps.posix_shell:
            tmux_bin = await self._detect_tmux(node)
            if tmux_bin is not None:
                session_id = uuid.uuid4().hex[:10]
                tmux_name = f"taproot-{session_id}"
                result = await self.pool.run(
                    node,
                    f"{shlex.quote(tmux_bin)} new-session -d -s {shlex.quote(tmux_name)}",
                    timeout=10,
                )
                if result.exit_status != 0:
                    detail = (
                        result.stderr.strip()
                        or result.stdout.strip()
                        or "failed to open tmux"
                    )
                    return make_envelope({node: error_result(detail)})

                self._sessions[session_id] = SessionRecord(
                    session_id=session_id,
                    node=node,
                    backend="tmux",
                    tmux_name=tmux_name,
                    tmux_bin=tmux_bin,
                )
                return make_envelope(
                    {
                        node: ok_result(
                            session_id=session_id,
                            node=node,
                            tmux_session=tmux_name,
                        )
                    }
                )

            if not caps.native_session:
                return make_envelope({node: error_result("tmux not found")})

        if not caps.native_session:
            return make_envelope(
                {node: error_result("interactive sessions are not supported on this node")}
            )

        try:
            native = await transport.open_interactive_session()
        except Exception as exc:
            return make_envelope({node: error_result(str(exc) or exc.__class__.__name__)})

        session_id = uuid.uuid4().hex[:10]
        self._sessions[session_id] = SessionRecord(
            session_id=session_id,
            node=node,
            backend="native",
            native=native,
        )
        return make_envelope(
            {
                node: ok_result(
                    session_id=session_id,
                    node=node,
                    backend="native",
                )
            }
        )

    async def exec(self, session_id: str, command: str, timeout: int = 60) -> dict[str, Any]:
        """Execute a command inside a persistent session."""

        record = self._sessions.get(session_id)
        if record is None:
            return make_envelope({"unknown": error_result(f"unknown session_id: {session_id}")})

        if record.backend == "native":
            if record.native is None or not record.native.is_alive:
                return make_envelope({record.node: error_result("session is closed")})
            try:
                output, exit_code = await record.native.exec(command, timeout=float(timeout))
            except asyncio.TimeoutError:
                return make_envelope(
                    {
                        record.node: error_result(
                            "timeout waiting for session command; command may still be running. "
                            "Use cluster_session_read to inspect output."
                        )
                    }
                )
            except Exception as exc:
                return make_envelope(
                    {record.node: error_result(str(exc) or exc.__class__.__name__)}
                )
            return make_envelope({record.node: ok_result(output=output, exit_code=exit_code)})

        assert record.tmux_bin is not None and record.tmux_name is not None
        marker = uuid.uuid4().hex
        token = f"TAPROOT_DONE_{marker}"
        wrapped = f"{command}; printf '\\n{token} %d\\n' $?"
        send_command = (
            f"{shlex.quote(record.tmux_bin)} send-keys -t {shlex.quote(record.tmux_name)} -- "
            f"{shlex.quote(wrapped)} C-m"
        )
        sent = await self.pool.run(record.node, send_command, timeout=10)
        if sent.exit_status != 0:
            detail = sent.stderr.strip() or sent.stdout.strip() or "failed to send command"
            return make_envelope({record.node: error_result(detail)})

        deadline = monotonic() + timeout
        last_output = ""
        while monotonic() < deadline:
            captured = await self._capture(record, lines=2000)
            if captured["ok"] is not True:
                return make_envelope({record.node: captured})
            last_output = str(captured["output"])
            parsed = _parse_sentinel_output(last_output, token, wrapped)
            if parsed is not None:
                output, exit_code = parsed
                return make_envelope({record.node: ok_result(output=output, exit_code=exit_code)})
            await asyncio.sleep(0.2)

        return make_envelope(
            {
                record.node: error_result(
                    "timeout waiting for session command sentinel; command may still be running. "
                    "Use cluster_session_read to inspect output."
                )
            }
        )

    async def read(self, session_id: str, lines: int = 100) -> dict[str, Any]:
        """Read the current screen/output buffer for a session."""

        record = self._sessions.get(session_id)
        if record is None:
            return make_envelope({"unknown": error_result(f"unknown session_id: {session_id}")})

        if record.backend == "native":
            if record.native is None:
                return make_envelope({record.node: error_result("session is closed")})
            output = await record.native.read(lines=max(1, lines))
            return make_envelope({record.node: ok_result(output=output)})

        captured = await self._capture(record, lines=max(1, lines))
        return make_envelope({record.node: captured})

    async def interrupt(self, session_id: str) -> dict[str, Any]:
        """Send Ctrl-C to a session."""

        record = self._sessions.get(session_id)
        if record is None:
            return make_envelope({"unknown": error_result(f"unknown session_id: {session_id}")})

        if record.backend == "native":
            if record.native is None or not record.native.is_alive:
                return make_envelope({record.node: error_result("session is closed")})
            try:
                await record.native.interrupt()
            except Exception as exc:
                return make_envelope(
                    {record.node: error_result(str(exc) or exc.__class__.__name__)}
                )
            return make_envelope({record.node: ok_result()})

        assert record.tmux_bin is not None and record.tmux_name is not None
        result = await self.pool.run(
            record.node,
            f"{shlex.quote(record.tmux_bin)} send-keys -t {shlex.quote(record.tmux_name)} C-c",
            timeout=10,
        )
        if result.exit_status != 0:
            detail = result.stderr.strip() or result.stdout.strip() or "failed to interrupt session"
            return make_envelope({record.node: error_result(detail)})
        return make_envelope({record.node: ok_result()})

    async def close(self, session_id: str) -> dict[str, Any]:
        """Close a session and remove it from the registry."""

        record = self._sessions.pop(session_id, None)
        if record is None:
            return make_envelope({"unknown": error_result(f"unknown session_id: {session_id}")})

        if record.backend == "native":
            if record.native is not None:
                try:
                    await record.native.close()
                except Exception as exc:
                    return make_envelope(
                        {record.node: error_result(str(exc) or exc.__class__.__name__)}
                    )
            return make_envelope({record.node: ok_result(closed=True)})

        assert record.tmux_bin is not None and record.tmux_name is not None
        result = await self.pool.run(
            record.node,
            f"{shlex.quote(record.tmux_bin)} kill-session -t {shlex.quote(record.tmux_name)}",
            timeout=10,
        )
        if result.exit_status != 0:
            detail = result.stderr.strip() or result.stdout.strip() or "failed to close session"
            return make_envelope({record.node: error_result(detail)})
        return make_envelope({record.node: ok_result(closed=True)})

    async def list(self) -> dict[str, Any]:
        """List active native sessions and remote taproot tmux sessions."""

        sessions: list[dict[str, str]] = []
        seen_ids: set[str] = set()

        for session_id, record in list(self._sessions.items()):
            if record.backend == "native":
                if record.native is not None and record.native.is_alive:
                    sessions.append(
                        {"session_id": session_id, "node": record.node, "backend": "native"}
                    )
                    seen_ids.add(session_id)
                else:
                    self._sessions.pop(session_id, None)

        for node in self.config.nodes:
            try:
                transport = await self.pool.get(node)
            except Exception:
                continue
            if not transport.capabilities.posix_shell:
                continue
            try:
                tmux_bin = await self._detect_tmux(node)
            except Exception:
                continue
            if tmux_bin is None:
                continue
            try:
                result = await self.pool.run(
                    node,
                    f"{shlex.quote(tmux_bin)} ls 2>/dev/null | "
                    "awk -F: '/^taproot-/ {print $1}' || true",
                    timeout=10,
                )
            except Exception:
                continue
            for tmux_name in result.stdout.splitlines():
                tmux_name = tmux_name.strip()
                if not tmux_name.startswith("taproot-"):
                    continue
                session_id = tmux_name.removeprefix("taproot-")
                if session_id in seen_ids:
                    continue
                seen_ids.add(session_id)
                sessions.append({"session_id": session_id, "node": node})
                self._sessions.setdefault(
                    session_id,
                    SessionRecord(
                        session_id=session_id,
                        node=node,
                        backend="tmux",
                        tmux_name=tmux_name,
                        tmux_bin=tmux_bin,
                    ),
                )

        return make_envelope({"sessions": ok_result(sessions=sessions)})

    async def _capture(self, record: SessionRecord, lines: int) -> dict[str, Any]:
        """Capture the current pane output for one tmux session."""

        assert record.tmux_bin is not None and record.tmux_name is not None
        result = await self.pool.run(
            record.node,
            f"{shlex.quote(record.tmux_bin)} capture-pane -p "
            f"-t {shlex.quote(record.tmux_name)} -S -{int(lines)}",
            timeout=10,
        )
        if result.exit_status != 0:
            detail = result.stderr.strip() or result.stdout.strip() or "failed to capture session"
            return error_result(detail)
        output_lines = result.stdout.splitlines()
        return ok_result(output="\n".join(output_lines[-lines:]))

    async def _detect_tmux(self, node: str) -> str | None:
        """Find a tmux binary on a node, including common macOS Homebrew paths."""

        cached = self._tmux_bins.get(node)
        if cached:
            return cached

        command = (
            "for candidate in tmux /opt/homebrew/bin/tmux /usr/local/bin/tmux; do "
            'if command -v "$candidate" >/dev/null 2>&1; then '
            'command -v "$candidate"; exit 0; fi; '
            "done; exit 127"
        )
        result = await self.pool.run(node, command, timeout=10)
        if result.exit_status != 0:
            return None
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if not lines:
            return None
        tmux_bin = lines[0]
        self._tmux_bins[node] = tmux_bin
        return tmux_bin


def _parse_sentinel_output(
    text: str, token: str, wrapped_command: str
) -> tuple[str, int] | None:
    """Parse tmux capture output for a sentinel marker and exit code."""

    lines = text.splitlines()
    marker_index: int | None = None
    exit_code: int | None = None
    pattern = re.compile(rf"{re.escape(token)}\s+(\d+)")

    for index in range(len(lines) - 1, -1, -1):
        match = pattern.search(lines[index])
        if match:
            marker_index = index
            exit_code = int(match.group(1))
            break

    if marker_index is None or exit_code is None:
        return None

    output_lines = []
    for line in lines[:marker_index]:
        stripped = line.strip()
        if token in line:
            continue
        if stripped == wrapped_command:
            continue
        output_lines.append(line.rstrip())

    output = "\n".join(output_lines).strip()
    return output, exit_code
