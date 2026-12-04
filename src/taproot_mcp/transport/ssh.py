"""AsyncSSH transport implementation supporting jump hosts and TCP tunneling."""

from __future__ import annotations

import asyncio
import posixpath
import stat
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import asyncssh

from taproot_mcp.config import NodeConfig
from taproot_mcp.transport.base import (
    CommandResult,
    DirEntry,
    NativeInteractiveSession,
    NodeTransport,
    RemoteStat,
    TransportCapabilities,
    TransportNotSupportedError,
)


_UNSET = object()

_SSH_CAPABILITIES = TransportCapabilities(
    posix_shell=True,
    file_ops=True,
    native_sftp=True,
    native_session=False,
)


class SSHTransport(NodeTransport):
    """NodeTransport backed by AsyncSSH + SFTP, with optional jump-host tunnel."""

    def __init__(
        self,
        node: NodeConfig,
        *,
        connect_timeout: float = 10.0,
        tunnel_provider: Callable[[], Awaitable[asyncssh.SSHClientConnection | None]] | None = None,
        known_hosts: Any = _UNSET,
    ) -> None:
        super().__init__(node, connect_timeout=connect_timeout)
        self._tunnel_provider = tunnel_provider
        self._known_hosts = known_hosts
        self._conn: asyncssh.SSHClientConnection | None = None
        self._connect_lock = asyncio.Lock()

    @property
    def capabilities(self) -> TransportCapabilities:
        return _SSH_CAPABILITIES

    @property
    def is_closed(self) -> bool:
        return self._conn is None or self._conn.is_closed()

    async def connect(self) -> None:
        await self._get_conn()

    async def get_connection(self) -> asyncssh.SSHClientConnection:
        """Return the live AsyncSSH connection (also used by downstream jump nodes)."""

        return await self._get_conn()

    async def open_tcp_tunnel(self, host: str, port: int) -> tuple[Any, Any]:
        """Open a binary TCP direct tunnel through this SSH connection."""

        conn = await self._get_conn()
        return await conn.open_connection(host, port, encoding=None)

    @asynccontextmanager
    async def open_sftp(self) -> AsyncIterator[asyncssh.SFTPClient]:
        """Open an SFTP client on this transport's SSH connection."""

        conn = await self._get_conn()
        async with conn.start_sftp_client() as sftp:
            yield sftp

    async def run(
        self,
        command: str,
        *,
        input_data: str | None = None,
        timeout: float | None = None,
    ) -> CommandResult:
        conn = await self._get_conn()
        proc = await conn.run(command, input=input_data, check=False, timeout=timeout)
        return CommandResult(
            stdout=_to_text(proc.stdout) if proc.stdout is not None else "",
            stderr=_to_text(proc.stderr) if proc.stderr is not None else "",
            exit_status=int(proc.exit_status if proc.exit_status is not None else -1),
        )

    async def check(self, timeout: float | None = None) -> tuple[bool, str]:
        result = await self.run("printf ok", timeout=timeout or self.connect_timeout)
        if result.exit_status == 0:
            return True, "ok"
        detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.exit_status}"
        return False, detail

    async def read_bytes(self, path: str, *, max_bytes: int | None = None) -> bytes:
        try:
            async with self.open_sftp() as sftp:
                attrs = await sftp.stat(path)
                size = int(attrs.size or 0)
                if max_bytes is not None and size > max_bytes:
                    raise ValueError(
                        f"file is {size} bytes, above {max_bytes} byte limit; "
                        "use cluster_exec with tail/sed to read a slice"
                    )
                async with sftp.open(path, "rb", encoding=None) as remote:
                    data = await remote.read()
        except (asyncssh.SFTPNoSuchFile, asyncssh.SFTPNoSuchPath) as exc:
            raise FileNotFoundError(str(exc)) from exc
        except asyncssh.SFTPPermissionDenied as exc:
            raise PermissionError(str(exc)) from exc
        if isinstance(data, str):
            return data.encode("utf-8")
        return bytes(data)

    async def write_bytes(self, path: str, data: bytes) -> None:
        try:
            async with self.open_sftp() as sftp:
                async with sftp.open(path, "wb", encoding=None) as remote:
                    await remote.write(data)
        except (asyncssh.SFTPNoSuchFile, asyncssh.SFTPNoSuchPath) as exc:
            raise FileNotFoundError(str(exc)) from exc
        except asyncssh.SFTPPermissionDenied as exc:
            raise PermissionError(str(exc)) from exc

    async def stat(self, path: str) -> RemoteStat:
        try:
            async with self.open_sftp() as sftp:
                attrs = await sftp.stat(path)
        except (asyncssh.SFTPNoSuchFile, asyncssh.SFTPNoSuchPath) as exc:
            raise FileNotFoundError(str(exc)) from exc
        except asyncssh.SFTPPermissionDenied as exc:
            raise PermissionError(str(exc)) from exc
        permissions = int(attrs.permissions or 0)
        return RemoteStat(
            size=int(attrs.size or 0),
            permissions=permissions,
            mtime=float(attrs.mtime or 0),
            is_dir=stat.S_ISDIR(permissions),
        )

    async def list_dir(self, path: str) -> list[DirEntry]:
        entries: list[DirEntry] = []
        try:
            async with self.open_sftp() as sftp:
                async for entry in sftp.scandir(path):
                    name = _to_text(entry.filename)
                    attrs = entry.attrs
                    permissions = int(attrs.permissions or 0)
                    entries.append(
                        DirEntry(
                            name=name,
                            is_dir=stat.S_ISDIR(permissions),
                            size=int(attrs.size or 0),
                        )
                    )
        except (asyncssh.SFTPNoSuchFile, asyncssh.SFTPNoSuchPath) as exc:
            raise FileNotFoundError(str(exc)) from exc
        except asyncssh.SFTPPermissionDenied as exc:
            raise PermissionError(str(exc)) from exc
        return entries

    async def realpath(self, path: str) -> str:
        try:
            async with self.open_sftp() as sftp:
                resolved = await sftp.realpath(path)
        except (asyncssh.SFTPNoSuchFile, asyncssh.SFTPNoSuchPath) as exc:
            raise FileNotFoundError(str(exc)) from exc
        except asyncssh.SFTPPermissionDenied as exc:
            raise PermissionError(str(exc)) from exc
        return _to_text(resolved)

    async def mkdir_p(self, path: str) -> None:
        if not path or path == "/":
            return
        async with self.open_sftp() as sftp:
            current = "/" if path.startswith("/") else ""
            for part in [part for part in path.split("/") if part]:
                current = posixpath.join(current, part) if current else part
                try:
                    await sftp.mkdir(current)
                except asyncssh.SFTPFailure:
                    try:
                        attrs = await sftp.stat(current)
                    except (asyncssh.SFTPNoSuchFile, asyncssh.SFTPNoSuchPath):
                        attrs = None
                    if attrs is None or not stat.S_ISDIR(attrs.permissions or 0):
                        raise
                except asyncssh.SFTPError as exc:
                    if "File exists" not in str(exc):
                        raise

    async def upload(
        self, local_path: Path, remote_path: str, *, recurse: bool = False
    ) -> None:
        try:
            async with self.open_sftp() as sftp:
                await sftp.put(str(local_path), remote_path, recurse=recurse)
        except (asyncssh.SFTPNoSuchFile, asyncssh.SFTPNoSuchPath) as exc:
            raise FileNotFoundError(str(exc)) from exc
        except asyncssh.SFTPPermissionDenied as exc:
            raise PermissionError(str(exc)) from exc

    async def download(
        self, remote_path: str, local_path: Path, *, recurse: bool = False
    ) -> None:
        try:
            async with self.open_sftp() as sftp:
                await sftp.get(remote_path, str(local_path), recurse=recurse)
        except (asyncssh.SFTPNoSuchFile, asyncssh.SFTPNoSuchPath) as exc:
            raise FileNotFoundError(str(exc)) from exc
        except asyncssh.SFTPPermissionDenied as exc:
            raise PermissionError(str(exc)) from exc

    async def open_interactive_session(self) -> NativeInteractiveSession:
        raise TransportNotSupportedError("SSH transport uses tmux for interactive sessions")

    async def close(self) -> None:
        conn = self._conn
        self._conn = None
        if conn is None:
            return
        try:
            conn.close()
        except Exception:
            pass
        try:
            await asyncio.wait_for(conn.wait_closed(), timeout=3.0)
        except Exception:
            pass

    async def _get_conn(self) -> asyncssh.SSHClientConnection:
        if self._conn is not None and not self._conn.is_closed():
            return self._conn

        async with self._connect_lock:
            if self._conn is not None and not self._conn.is_closed():
                return self._conn

            tunnel: asyncssh.SSHClientConnection | None = None
            if self._tunnel_provider is not None:
                tunnel = await self._tunnel_provider()

            kwargs: dict[str, Any] = {
                "port": self.node.port,
                "connect_timeout": self.connect_timeout,
                "keepalive_interval": 30,
                "keepalive_count_max": 3,
            }
            if self.node.user:
                kwargs["username"] = self.node.user
            if self.node.key:
                kwargs["client_keys"] = [str(self.node.key)]
            if self.node.password is not None:
                kwargs["password"] = self.node.password
            if tunnel is not None:
                kwargs["tunnel"] = tunnel
            if self._known_hosts is not _UNSET:
                kwargs["known_hosts"] = self._known_hosts

            self._conn = await asyncssh.connect(self.node.host, **kwargs)
            return self._conn


def _to_text(value: bytes | str) -> str:
    """Convert bytes/str output to text."""

    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value
