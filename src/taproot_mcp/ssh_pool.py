"""Compatibility wrapper exporting SSHPool backed by TransportPool."""

from __future__ import annotations

from taproot_mcp.transport.pool import TransportPool


class SSHPool(TransportPool):
    """Backward-compatible alias for TransportPool."""


__all__ = ["SSHPool", "TransportPool"]
