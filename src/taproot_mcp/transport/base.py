"""Protocol-agnostic transport abstractions for taproot-mcp."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from taproot_mcp.config import NodeConfig


@dataclass(frozen=True)
class CommandResult:
    """Normalized command execution result across transports."""

    stdout: str
    stderr: str
    exit_status: int


@dataclass(frozen=True)
class RemoteStat:
    """Protocol-agnostic remote file metadata."""

    size: int
    permissions: int
    mtime: float
    is_dir: bool


@dataclass(frozen=True)
class DirEntry:
    """Protocol-agnostic remote directory entry."""

    name: str
    is_dir: bool
    size: int


@dataclass(frozen=True)
class TransportCapabilities:
    """Capabilities supported by a connected node transport."""

    posix_shell: bool = True
    file_ops: bool = True
    native_sftp: bool = False
    native_session: bool = False


class TransportNotSupportedError(RuntimeError):
    """Raised when an operation is unsupported by the node's transport or mode."""


class NativeInteractiveSession(ABC):
    """Protocol-native stateful interactive session (e.g. dedicated Telnet connection)."""

    @property
    @abstractmethod
    def is_alive(self) -> bool:
        """Return whether the interactive session is still open."""

    @abstractmethod
    async def exec(self, command: str, timeout: float = 60.0) -> tuple[str, int]:
        """Run one command inside the persistent session and return (output, exit_code)."""

    @abstractmethod
    async def read(self, lines: int = 100) -> str:
        """Return the last N lines captured from this session."""

    @abstractmethod
    async def interrupt(self) -> None:
        """Send Ctrl-C to interrupt a running foreground command."""

    @abstractmethod
    async def close(self) -> None:
        """Close the interactive session and release underlying resources."""


class NodeTransport(ABC):
    """Unified abstract transport interface for one cluster node."""

    def __init__(self, node: NodeConfig, *, connect_timeout: float = 10.0) -> None:
        self.node = node
        self.connect_timeout = connect_timeout

    @property
    @abstractmethod
    def capabilities(self) -> TransportCapabilities:
        """Return current capability flags for this transport."""

    @property
    @abstractmethod
    def is_closed(self) -> bool:
        """Return True when the underlying connection is closed or not connected."""

    @abstractmethod
    async def connect(self) -> None:
        """Establish the underlying connection if not already connected."""

    @abstractmethod
    async def run(
        self,
        command: str,
        *,
        input_data: str | None = None,
        timeout: float | None = None,
    ) -> CommandResult:
        """Execute one command on the remote node."""

    @abstractmethod
    async def check(self, timeout: float | None = None) -> tuple[bool, str]:
        """Verify reachability and readiness of this node."""

    @abstractmethod
    async def read_bytes(self, path: str, *, max_bytes: int | None = None) -> bytes:
        """Read a remote file's raw bytes, enforcing optional max_bytes."""

    @abstractmethod
    async def write_bytes(self, path: str, data: bytes) -> None:
        """Write raw bytes to a remote file."""

    @abstractmethod
    async def stat(self, path: str) -> RemoteStat:
        """Return metadata for a remote path or raise FileNotFoundError."""

    @abstractmethod
    async def list_dir(self, path: str) -> list[DirEntry]:
        """List entries in a remote directory."""

    @abstractmethod
    async def realpath(self, path: str) -> str:
        """Resolve an existing remote path or raise FileNotFoundError."""

    @abstractmethod
    async def mkdir_p(self, path: str) -> None:
        """Ensure a remote directory and its parents exist."""

    @abstractmethod
    async def upload(
        self, local_path: Path, remote_path: str, *, recurse: bool = False
    ) -> None:
        """Upload a local file or directory to remote_path."""

    @abstractmethod
    async def download(
        self, remote_path: str, local_path: Path, *, recurse: bool = False
    ) -> None:
        """Download a remote file or directory to local_path."""

    @abstractmethod
    async def open_interactive_session(self) -> NativeInteractiveSession:
        """Open a dedicated protocol-native interactive session if supported."""

    @abstractmethod
    async def close(self) -> None:
        """Close the transport and release network resources."""
