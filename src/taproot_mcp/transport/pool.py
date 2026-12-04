"""Protocol-agnostic connection pool with jump-host chaining and cascade cleanup."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import asyncssh

from taproot_mcp.config import ClusterConfig, NodeConfig
from taproot_mcp.transport.base import (
    CommandResult,
    NodeTransport,
    TransportNotSupportedError,
)
from taproot_mcp.transport.ssh import SSHTransport, _UNSET
from taproot_mcp.transport.telnet import TelnetTransport


_RETRIABLE_ERRORS = (asyncssh.Error, OSError, BrokenPipeError, ConnectionError)


class TransportPool:
    """Lazy multi-protocol transport pool keyed by node name."""

    def __init__(
        self,
        config: ClusterConfig,
        connect_timeout: float = 10.0,
        *,
        known_hosts: Any = _UNSET,
    ) -> None:
        self.config = config
        self.connect_timeout = connect_timeout
        self._known_hosts = known_hosts
        self._transports: dict[str, NodeTransport] = {}
        self._node_locks: dict[str, asyncio.Lock] = {}
        self._dependents: dict[str, set[str]] = {}

    async def update_config(self, config: ClusterConfig) -> None:
        """Replace cluster config and drop connections created from the old config."""

        if config == self.config:
            self.config = config
            return
        await self.close()
        self.config = config

    async def close(self) -> None:
        """Close all cached transports (downstream dependents before jump hosts)."""

        while self._transports:
            node_name = next(iter(self._transports))
            await self._discard(node_name)
        self._dependents.clear()
        self._node_locks.clear()

    async def get(self, node_name: str) -> NodeTransport:
        """Return a live transport for a node, connecting via jump hosts if configured."""

        node = self._node(node_name)
        await self._prune_broken_ancestors(node)

        existing = self._transports.get(node_name)
        if existing is not None and not existing.is_closed:
            return existing

        lock = self._node_locks.setdefault(node_name, asyncio.Lock())
        async with lock:
            await self._prune_broken_ancestors(node)
            existing = self._transports.get(node_name)
            if existing is not None and not existing.is_closed:
                return existing

            jump_was_cached = bool(
                node.jump_host and node.jump_host in self._transports
            )
            transport = self._build_transport(node)
            try:
                await transport.connect()
            except _RETRIABLE_ERRORS:
                await transport.close()
                if node.jump_host and jump_was_cached:
                    # Stale cached jump host: cascade-discard it and retry once.
                    await self._discard(node.jump_host)
                    transport = self._build_transport(node)
                    await transport.connect()
                else:
                    raise

            self._transports[node_name] = transport
            return transport

    async def get_ssh_transport(self, node_name: str) -> SSHTransport:
        """Return a live SSHTransport for a node (used by jump-host consumers)."""

        transport = await self.get(node_name)
        if not isinstance(transport, SSHTransport):
            raise TransportNotSupportedError(
                f"node {node_name} is not an SSH transport and cannot serve as jump_host"
            )
        return transport

    async def run(
        self,
        node_name: str,
        command: str,
        *,
        input_data: str | None = None,
        timeout: float | None = None,
    ) -> CommandResult:
        """Run a command on a node, retrying once after a stale connection."""

        transport = await self.get(node_name)
        try:
            return await transport.run(command, input_data=input_data, timeout=timeout)
        except _RETRIABLE_ERRORS:
            await self._discard_for_retry(node_name)
            transport = await self.get(node_name)
            return await transport.run(command, input_data=input_data, timeout=timeout)

    @asynccontextmanager
    async def sftp(self, node_name: str) -> AsyncIterator[asyncssh.SFTPClient]:
        """Compatibility helper to open an SFTP client on an SSH node."""

        transport = await self.get(node_name)
        if not isinstance(transport, SSHTransport):
            raise TransportNotSupportedError(
                f"node '{node_name}' does not support SFTP (protocol={transport.node.protocol})"
            )
        try:
            async with transport.open_sftp() as client:
                yield client
        except _RETRIABLE_ERRORS:
            await self._discard_for_retry(node_name)
            raise

    async def check_node(self, node_name: str) -> tuple[bool, str]:
        """Check whether one node can be reached and is ready."""

        try:
            transport = await self.get(node_name)
            return await transport.check(timeout=self.connect_timeout)
        except Exception as exc:
            return False, str(exc) or exc.__class__.__name__

    def _node(self, node_name: str) -> NodeConfig:
        """Return config for one node or raise a clear error."""

        try:
            return self.config.nodes[node_name]
        except KeyError as exc:
            raise KeyError(f"unknown node: {node_name}") from exc

    def _register_dependent(self, jump_name: str, child_name: str) -> None:
        """Record that child_name depends on jump_name's tunnel."""

        self._dependents.setdefault(jump_name, set()).add(child_name)

    def _build_transport(self, node: NodeConfig) -> NodeTransport:
        """Instantiate the appropriate NodeTransport for a NodeConfig."""

        if node.protocol == "ssh":
            tunnel_provider = None
            if node.jump_host:
                jump_name = node.jump_host

                async def _tunnel_provider() -> asyncssh.SSHClientConnection | None:
                    jump_transport = await self.get_ssh_transport(jump_name)
                    self._register_dependent(jump_name, node.name)
                    return await jump_transport.get_connection()

                tunnel_provider = _tunnel_provider

            return SSHTransport(
                node,
                connect_timeout=self.connect_timeout,
                tunnel_provider=tunnel_provider,
                known_hosts=self._known_hosts,
            )

        if node.protocol == "telnet":
            tcp_opener = None
            if node.jump_host:
                jump_name = node.jump_host

                async def _tcp_opener(
                    host: str, port: int, timeout: float
                ) -> tuple[Any, Any]:
                    jump_transport = await self.get_ssh_transport(jump_name)
                    self._register_dependent(jump_name, node.name)
                    return await asyncio.wait_for(
                        jump_transport.open_tcp_tunnel(host, port),
                        timeout=timeout,
                    )

                tcp_opener = _tcp_opener

            return TelnetTransport(
                node,
                connect_timeout=self.connect_timeout,
                tcp_opener=tcp_opener,
            )

        raise TransportNotSupportedError(f"unsupported protocol: {node.protocol}")

    async def _prune_broken_ancestors(self, node: NodeConfig) -> None:
        """Cascade-discard any ancestor jump host whose transport is already closed."""

        ancestors: list[str] = []
        seen: set[str] = set()
        current = node.jump_host
        while current is not None and current not in seen:
            seen.add(current)
            ancestors.append(current)
            ancestor_cfg = self.config.nodes.get(current)
            current = ancestor_cfg.jump_host if ancestor_cfg is not None else None

        # Check outermost jump host first so cascade covers the full broken chain.
        for ancestor in reversed(ancestors):
            cached = self._transports.get(ancestor)
            if cached is not None and cached.is_closed:
                await self._discard(ancestor)
                break

    async def _discard_for_retry(self, node_name: str) -> None:
        """Discard a failed node transport and any closed ancestor jump hosts."""

        node = self.config.nodes.get(node_name)
        await self._discard(node_name)
        if node is not None:
            await self._prune_broken_ancestors(node)

    async def _discard(
        self, node_name: str, _visited: set[str] | None = None
    ) -> None:
        """Remove and close a cached transport and recursively cascade to dependents."""

        if _visited is None:
            _visited = set()
        if node_name in _visited:
            return
        _visited.add(node_name)

        dependents = list(self._dependents.pop(node_name, set()))
        for child in dependents:
            await self._discard(child, _visited)

        node = self.config.nodes.get(node_name)
        if node is not None and node.jump_host is not None:
            parent_deps = self._dependents.get(node.jump_host)
            if parent_deps is not None:
                parent_deps.discard(node_name)

        transport = self._transports.pop(node_name, None)
        if transport is not None:
            try:
                await transport.close()
            except Exception:
                pass
