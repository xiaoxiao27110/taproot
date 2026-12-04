"""Pure-asyncio RFC 854 Telnet transport with auto POSIX/CLI detection."""

from __future__ import annotations

import asyncio
import base64
import codecs
import io
import json
import posixpath
import re
import shlex
import stat
import tarfile
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from time import monotonic
from typing import Any, Literal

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


# RFC 854 Telnet command bytes
IAC = 255
DONT = 254
DO = 253
WONT = 252
WILL = 251
SB = 250
SE = 240

# Common Telnet options
OPT_ECHO = 1
OPT_SGA = 3  # Suppress Go Ahead

# Transfer limits for POSIX Telnet Shell/Base64 fallback
TELNET_MAX_TRANSFER_BYTES = 5 * 1024 * 1024  # 5 MiB
# 2400 raw bytes -> 3200 base64 chars, safely under 4 KiB PTY canonical line limits
TELNET_WRITE_CHUNK_BYTES = 2400
TELNET_MAX_CLI_PAGES = 50

# Login & prompt detection patterns
_USER_PROMPT_RE = re.compile(
    r"(?:^|\n)[^\n]{0,64}(?:login|username|user\s*name|account)\s*:\s*$",
    re.IGNORECASE,
)
_PASS_PROMPT_RE = re.compile(
    r"(?:^|\n)[^\n]{0,64}(?:password|passcode)\s*:\s*$",
    re.IGNORECASE,
)
_AUTH_FAIL_RE = re.compile(
    r"(?:login\s+incorrect|authentication\s+fail(?:ed|ure)?|access\s+denied|"
    r"invalid\s+(?:username|password|login)|bad\s+password|login\s+failed|"
    r"incorrect\s+password)",
    re.IGNORECASE,
)
_CLI_PROMPT_LINE_RE = re.compile(
    r"^(?:<[^\s<>]{1,64}>|\[[^\s\[\]]{1,64}\]|"
    r"[A-Za-z0-9_.:/@~ -]{0,64}(?:\([^\n)]{1,40}\))?[>$#%]|=>)[ \t]*$"
)
_MORE_PROMPT_RE = re.compile(
    r"(?:--+\s*More\s*--+|----\s*More\s*----|<---\s*More\s*--->|"
    r"Press any key to continue)",
    re.IGNORECASE,
)

# ANSI escape sequences
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_ESC2_RE = re.compile(r"\x1b[@-Z\\-_]")
_ANSI_INCOMPLETE_TAIL_RE = re.compile(r"\x1b(?:\[[0-9;? -/]{0,30}|\][^\x07\x1b]{0,30})?$")

TcpOpener = Callable[[str, int, float], Awaitable[tuple[Any, Any]]]
TelnetMode = Literal["posix", "cli"]


class _ByteStream:
    """Uniform async byte stream over direct asyncio TCP or an AsyncSSH tunnel."""

    def __init__(self, reader: Any, writer: Any) -> None:
        self._reader = reader
        self._writer = writer
        self._closed = False

    @property
    def is_closed(self) -> bool:
        if self._closed:
            return True
        is_closing = getattr(self._writer, "is_closing", None)
        if callable(is_closing):
            return bool(is_closing())
        return False

    async def read(self, n: int = 4096) -> bytes:
        data = await self._reader.read(n)
        if isinstance(data, str):
            return data.encode("latin-1", errors="ignore")
        return bytes(data)

    def write(self, data: bytes) -> None:
        self._writer.write(data)

    async def drain(self) -> None:
        drain = getattr(self._writer, "drain", None)
        if callable(drain):
            await drain()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._writer.close()
        except Exception:
            pass
        wait_closed = getattr(self._writer, "wait_closed", None)
        if callable(wait_closed):
            try:
                await asyncio.wait_for(wait_closed(), timeout=2.0)
            except Exception:
                pass


class TelnetStreamDecoder:
    """Incremental RFC 854 NVT / IAC parser and ANSI cleaner."""

    _STATE_DATA = 0
    _STATE_IAC = 1
    _STATE_NEGOTIATION = 2
    _STATE_SB = 3
    _STATE_SB_IAC = 4

    def __init__(self) -> None:
        self._state = self._STATE_DATA
        self._iac_cmd = 0
        self._sent_options: set[tuple[int, int]] = set()
        self._utf8 = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._pending_cr = False
        self._ansi_tail = ""

    def feed(self, data: bytes) -> tuple[str, bytes]:
        """Process raw incoming bytes, returning (cleaned_text, iac_reply_bytes)."""

        raw_out = bytearray()
        reply = bytearray()

        for byte in data:
            if self._state == self._STATE_DATA:
                if byte == IAC:
                    self._state = self._STATE_IAC
                else:
                    raw_out.append(byte)
            elif self._state == self._STATE_IAC:
                if byte == IAC:
                    raw_out.append(IAC)
                    self._state = self._STATE_DATA
                elif byte in (DO, DONT, WILL, WONT):
                    self._iac_cmd = byte
                    self._state = self._STATE_NEGOTIATION
                elif byte == SB:
                    self._state = self._STATE_SB
                else:
                    # Two-byte command (NOP, GA, BRK, etc.)
                    self._state = self._STATE_DATA
            elif self._state == self._STATE_NEGOTIATION:
                self._handle_negotiation(self._iac_cmd, byte, reply)
                self._state = self._STATE_DATA
            elif self._state == self._STATE_SB:
                if byte == IAC:
                    self._state = self._STATE_SB_IAC
            elif self._state == self._STATE_SB_IAC:
                if byte == SE:
                    self._state = self._STATE_DATA
                else:
                    self._state = self._STATE_SB

        text = self._utf8.decode(bytes(raw_out), final=False)
        cleaned = self._clean_text(text)
        return cleaned, bytes(reply)

    def _handle_negotiation(self, cmd: int, opt: int, reply: bytearray) -> None:
        """Compute minimal RFC 854 negotiation reply without option loops."""

        if cmd == DO:
            response_cmd = WILL if opt == OPT_SGA else WONT
            key = (response_cmd, opt)
            if key not in self._sent_options:
                self._sent_options.add(key)
                reply.extend((IAC, response_cmd, opt))
        elif cmd == WILL:
            response_cmd = DO if opt in (OPT_SGA, OPT_ECHO) else DONT
            key = (response_cmd, opt)
            if key not in self._sent_options:
                self._sent_options.add(key)
                reply.extend((IAC, response_cmd, opt))
        elif cmd == WONT:
            if (DO, opt) in self._sent_options and (DONT, opt) not in self._sent_options:
                self._sent_options.add((DONT, opt))
                reply.extend((IAC, DONT, opt))
        elif cmd == DONT:
            if (WILL, opt) in self._sent_options and (WONT, opt) not in self._sent_options:
                self._sent_options.add((WONT, opt))
                reply.extend((IAC, WONT, opt))

    def _clean_text(self, chunk: str) -> str:
        """Normalize NVT CR/LF/NUL sequences and strip ANSI escapes."""

        if not chunk:
            return ""

        if self._pending_cr:
            chunk = "\r" + chunk
            self._pending_cr = False

        if chunk.endswith("\r"):
            self._pending_cr = True
            chunk = chunk[:-1]

        # NVT CRLF -> LF, CR+NUL -> empty, stray NUL/CR -> empty
        chunk = chunk.replace("\r\n", "\n").replace("\r\x00", "").replace("\x00", "").replace("\r", "")

        combined = self._ansi_tail + chunk
        self._ansi_tail = ""

        combined = _ANSI_OSC_RE.sub("", combined)
        combined = _ANSI_CSI_RE.sub("", combined)
        combined = _ANSI_ESC2_RE.sub("", combined)

        tail_match = _ANSI_INCOMPLETE_TAIL_RE.search(combined)
        if tail_match:
            self._ansi_tail = tail_match.group(0)
            combined = combined[: tail_match.start()]

        return combined


def _compile_prompt_regex(pattern: str | None) -> re.Pattern[str] | None:
    return re.compile(pattern) if pattern else None


def _matches_prompt(text: str, custom_prompt_re: re.Pattern[str] | None = None) -> bool:
    """Return True if the trailing cursor line of text looks like a ready prompt."""

    if not text:
        return False
    # Real interactive prompts sit at the cursor without a trailing newline.
    last_line = text.rsplit("\n", 1)[-1]
    if not last_line.strip():
        return False
    if custom_prompt_re is not None:
        return custom_prompt_re.search(last_line) is not None
    return _CLI_PROMPT_LINE_RE.match(last_line) is not None


async def _open_raw_stream(
    node: NodeConfig,
    connect_timeout: float,
    tcp_opener: TcpOpener | None,
) -> _ByteStream:
    """Open either a direct TCP stream or an SSH-tunneled TCP stream."""

    if tcp_opener is not None:
        reader, writer = await tcp_opener(node.host, node.port, connect_timeout)
    else:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(node.host, node.port),
            timeout=connect_timeout,
        )
    return _ByteStream(reader, writer)


async def _perform_login(
    stream: _ByteStream,
    decoder: TelnetStreamDecoder,
    node: NodeConfig,
    *,
    timeout: float,
    custom_prompt_re: re.Pattern[str] | None,
) -> str:
    """Drive adaptive Telnet login (username/password or direct prompt)."""

    deadline = monotonic() + timeout
    start_ts = monotonic()
    buf = ""
    sent_user = False
    sent_pass = False
    sent_wakeup = False

    while monotonic() < deadline:
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        wait_slice = min(0.2, remaining)
        try:
            raw = await asyncio.wait_for(stream.read(4096), timeout=wait_slice)
        except asyncio.TimeoutError:
            if _matches_prompt(buf, custom_prompt_re):
                return buf
            if not buf.strip() and not sent_wakeup and (monotonic() - start_ts) >= 0.4:
                stream.write(b"\r\n")
                await stream.drain()
                sent_wakeup = True
            continue

        if not raw:
            raise ConnectionError(f"Telnet connection closed during login on {node.name}")

        text, reply = decoder.feed(raw)
        if reply:
            stream.write(reply)
            await stream.drain()
        if text:
            buf += text

        if _AUTH_FAIL_RE.search(buf):
            detail = _last_nonempty_line(buf) or "authentication failed"
            raise PermissionError(f"Telnet login failed on {node.name}: {detail}")

        if _PASS_PROMPT_RE.search(buf):
            if sent_pass:
                raise PermissionError(
                    f"Telnet login failed on {node.name}: password rejected"
                )
            if node.password is None:
                raise PermissionError(
                    f"Telnet server on {node.name} requested a password, "
                    "but no password is configured"
                )
            stream.write((node.password + "\r\n").encode("utf-8"))
            await stream.drain()
            sent_pass = True
            buf = ""
            continue

        if _USER_PROMPT_RE.search(buf):
            if sent_user and sent_pass:
                raise PermissionError(
                    f"Telnet login failed on {node.name}: returned to login prompt"
                )
            if not sent_user:
                if not node.user:
                    raise PermissionError(
                        f"Telnet server on {node.name} requested a username, "
                        "but no user is configured"
                    )
                stream.write((node.user + "\r\n").encode("utf-8"))
                await stream.drain()
                sent_user = True
                buf = ""
                continue

    if _matches_prompt(buf, custom_prompt_re):
        return buf
    raise TimeoutError(f"Timed out waiting for Telnet login/prompt on {node.name}")


def _last_nonempty_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def _strip_cli_echo_and_prompt(
    raw_output: str,
    command: str,
    custom_prompt_re: re.Pattern[str] | None,
) -> str:
    """Remove echoed command line and trailing prompt from CLI output."""

    lines = raw_output.splitlines()
    if lines and _matches_prompt(lines[-1], custom_prompt_re):
        lines.pop()

    cmd_stripped = command.strip()
    if lines and cmd_stripped:
        first = lines[0].strip()
        if first == cmd_stripped or first.endswith(cmd_stripped):
            lines.pop(0)

    # Drop leading empty line left by CRLF after echoed command
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()

    return "\n".join(lines)


def _printf_escape(text: str) -> str:
    """Escape text for POSIX printf '%b'."""

    return (
        text.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


class TelnetNativeSession(NativeInteractiveSession):
    """Dedicated persistent Telnet connection for stateful interactive sessions."""

    def __init__(
        self,
        node: NodeConfig,
        stream: _ByteStream,
        decoder: TelnetStreamDecoder,
        *,
        mode: TelnetMode,
        custom_prompt_re: re.Pattern[str] | None,
        initial_text: str = "",
    ) -> None:
        self._node = node
        self._stream = stream
        self._decoder = decoder
        self._mode: TelnetMode = mode
        self._custom_prompt_re = custom_prompt_re
        self._lines: deque[str] = deque(maxlen=4000)
        self._partial_line = ""
        self._stream_text = ""
        self._data_event = asyncio.Event()
        self._exec_lock = asyncio.Lock()
        self._alive = True
        self._ingest_text(initial_text)
        self._reader_task = asyncio.create_task(self._reader_loop())

    @property
    def is_alive(self) -> bool:
        return self._alive and not self._stream.is_closed

    async def exec(self, command: str, timeout: float = 60.0) -> tuple[str, int]:
        if not self.is_alive:
            raise ConnectionError(f"Telnet session on {self._node.name} is closed")
        async with self._exec_lock:
            if self._mode == "posix":
                return await self._exec_posix(command, timeout)
            return await self._exec_cli(command, timeout)

    async def read(self, lines: int = 100) -> str:
        count = max(1, lines)
        all_lines = list(self._lines)
        if self._partial_line:
            all_lines.append(self._partial_line)
        return "\n".join(all_lines[-count:])

    async def interrupt(self) -> None:
        if not self.is_alive:
            raise ConnectionError(f"Telnet session on {self._node.name} is closed")
        self._stream.write(b"\x03")
        await self._stream.drain()

    async def close(self) -> None:
        self._alive = False
        task = self._reader_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        await self._stream.close()

    async def _reader_loop(self) -> None:
        """Continuously ingest Telnet stream data into line buffer and exec stream."""

        try:
            while self._alive and not self._stream.is_closed:
                raw = await self._stream.read(4096)
                if not raw:
                    break
                text, reply = self._decoder.feed(raw)
                if reply:
                    self._stream.write(reply)
                    await self._stream.drain()
                if text:
                    self._ingest_text(text)
                    self._stream_text += text
                    if len(self._stream_text) > 512 * 1024:
                        self._stream_text = self._stream_text[-256 * 1024 :]
                    self._data_event.set()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            self._alive = False
            self._data_event.set()

    def _ingest_text(self, text: str) -> None:
        if not text:
            return
        combined = self._partial_line + text
        parts = combined.split("\n")
        for complete_line in parts[:-1]:
            self._lines.append(complete_line)
        self._partial_line = parts[-1]

    async def _exec_posix(self, command: str, timeout: float) -> tuple[str, int]:
        token = uuid.uuid4().hex[:12]
        start_marker = f"__TP_SS_{token}__"
        end_marker = f"__TP_SE_{token}__"
        # Echo-immune sentinels without subshell so cd/export state persists.
        wrapped = (
            f"printf '\\n%s%s\\n' '__TP_SS_' '{token}__'; "
            f"{command}; __tp_rc=$?; "
            f"printf '\\n%s%s:%d\\n' '__TP_SE_' '{token}__' \"$__tp_rc\"\r\n"
        )
        start_offset = len(self._stream_text)
        self._data_event.clear()
        self._stream.write(wrapped.encode("utf-8"))
        await self._stream.drain()

        start_tag = f"{start_marker}\n"
        end_re = re.compile(rf"\n{re.escape(end_marker)}:(-?\d+)\n")
        deadline = monotonic() + timeout

        while True:
            segment = self._stream_text[start_offset:]
            start_pos = segment.find(start_tag)
            if start_pos != -1:
                body_start = start_pos + len(start_tag)
                end_match = end_re.search(segment, body_start)
                if end_match is not None:
                    output = segment[body_start : end_match.start()].strip("\n")
                    exit_code = int(end_match.group(1))
                    # Trim consumed prefix to keep buffer compact.
                    self._stream_text = segment[end_match.end() :]
                    return output, exit_code

            if not self.is_alive:
                raise ConnectionError(f"Telnet session on {self._node.name} closed unexpectedly")
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            self._data_event.clear()
            try:
                await asyncio.wait_for(self._data_event.wait(), timeout=min(0.25, remaining))
            except asyncio.TimeoutError:
                continue

    async def _exec_cli(self, command: str, timeout: float) -> tuple[str, int]:
        start_offset = len(self._stream_text)
        self._data_event.clear()
        self._stream.write((command + "\r\n").encode("utf-8"))
        await self._stream.drain()

        deadline = monotonic() + timeout
        pages = 0
        collected = ""
        cursor = start_offset

        while True:
            if len(self._stream_text) > cursor:
                delta = self._stream_text[cursor:]
                cursor = len(self._stream_text)
                collected += delta

                last_line = collected.rsplit("\n", 1)[-1]
                more_match = _MORE_PROMPT_RE.search(last_line)
                if more_match:
                    cut = len(collected) - len(last_line) + more_match.start()
                    collected = collected[:cut]
                    if pages < TELNET_MAX_CLI_PAGES:
                        pages += 1
                        self._stream.write(b" ")
                        await self._stream.drain()
                    else:
                        self._stream.write(b"q")
                        await self._stream.drain()
                        collected += "\n[output truncated after pagination limit]"
                    continue

                if _matches_prompt(collected, self._custom_prompt_re):
                    # Brief settle check to ensure prompt isn't mid-packet.
                    self._data_event.clear()
                    try:
                        await asyncio.wait_for(self._data_event.wait(), timeout=0.05)
                        continue
                    except asyncio.TimeoutError:
                        output = _strip_cli_echo_and_prompt(
                            collected, command, self._custom_prompt_re
                        )
                        self._stream_text = self._stream_text[cursor:]
                        return output, 0

            if not self.is_alive:
                raise ConnectionError(f"Telnet session on {self._node.name} closed unexpectedly")
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            self._data_event.clear()
            try:
                await asyncio.wait_for(self._data_event.wait(), timeout=min(0.2, remaining))
            except asyncio.TimeoutError:
                if _matches_prompt(collected, self._custom_prompt_re):
                    output = _strip_cli_echo_and_prompt(
                        collected, command, self._custom_prompt_re
                    )
                    self._stream_text = self._stream_text[cursor:]
                    return output, 0


class TelnetTransport(NodeTransport):
    """Pure-asyncio Telnet transport with automatic POSIX/CLI capability probing."""

    def __init__(
        self,
        node: NodeConfig,
        *,
        connect_timeout: float = 10.0,
        tcp_opener: TcpOpener | None = None,
    ) -> None:
        super().__init__(node, connect_timeout=connect_timeout)
        self._tcp_opener = tcp_opener
        self._custom_prompt_re = _compile_prompt_regex(node.prompt_regex)
        self._stream: _ByteStream | None = None
        self._decoder = TelnetStreamDecoder()
        self._rx_buf = ""
        self._mode: TelnetMode = "cli"
        self._has_base64 = False
        self._has_python3 = False
        self._capabilities = TransportCapabilities(
            posix_shell=False,
            file_ops=False,
            native_sftp=False,
            native_session=True,
        )
        self._connect_lock = asyncio.Lock()
        self._io_lock = asyncio.Lock()

    @property
    def mode(self) -> TelnetMode:
        """Return detected remote mode ('posix' or 'cli')."""

        return self._mode

    @property
    def capabilities(self) -> TransportCapabilities:
        return self._capabilities

    @property
    def is_closed(self) -> bool:
        return self._stream is None or self._stream.is_closed

    async def connect(self) -> None:
        if not self.is_closed:
            return
        async with self._connect_lock:
            if not self.is_closed:
                return
            stream = await _open_raw_stream(
                self.node, self.connect_timeout, self._tcp_opener
            )
            decoder = TelnetStreamDecoder()
            try:
                await _perform_login(
                    stream,
                    decoder,
                    self.node,
                    timeout=self.connect_timeout,
                    custom_prompt_re=self._custom_prompt_re,
                )
                self._stream = stream
                self._decoder = decoder
                self._rx_buf = ""
                await self._probe_capabilities()
            except Exception:
                self._stream = None
                await stream.close()
                raise

    async def run(
        self,
        command: str,
        *,
        input_data: str | None = None,
        timeout: float | None = None,
    ) -> CommandResult:
        await self.connect()
        effective_timeout = float(timeout if timeout is not None else 30.0)
        async with self._io_lock:
            if self._mode == "posix":
                return await self._run_posix_locked(
                    command, input_data=input_data, timeout=effective_timeout
                )
            return await self._run_cli_locked(command, timeout=effective_timeout)

    async def check(self, timeout: float | None = None) -> tuple[bool, str]:
        effective_timeout = float(timeout if timeout is not None else self.connect_timeout)
        await self.connect()
        if self._mode == "posix":
            result = await self.run("printf ok", timeout=effective_timeout)
            if result.exit_status == 0:
                return True, "ok"
            detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.exit_status}"
            return False, detail

        # CLI mode: verify prompt responsiveness with a bare newline.
        async with self._io_lock:
            stream = self._require_stream()
            await self._drain_idle_locked(0.02)
            stream.write(b"\r\n")
            await stream.drain()
            buf = ""
            deadline = monotonic() + effective_timeout
            while monotonic() < deadline:
                remaining = deadline - monotonic()
                try:
                    chunk = await self._read_text_locked(min(0.25, remaining))
                except asyncio.TimeoutError:
                    if _matches_prompt(buf, self._custom_prompt_re):
                        return True, "ok"
                    continue
                buf += chunk
                if _matches_prompt(buf, self._custom_prompt_re):
                    return True, "ok"
            return False, "timed out waiting for CLI prompt"

    async def read_bytes(self, path: str, *, max_bytes: int | None = None) -> bytes:
        await self._require_posix_file_ops()
        st = await self.stat(path)
        if max_bytes is not None and st.size > max_bytes:
            raise ValueError(
                f"file is {st.size} bytes, above {max_bytes} byte limit; "
                "use cluster_exec with tail/sed to read a slice"
            )
        if st.size > TELNET_MAX_TRANSFER_BYTES:
            raise ValueError(
                f"file is {st.size} bytes, above Telnet {TELNET_MAX_TRANSFER_BYTES} byte "
                "transfer limit; use SSH or cluster_exec for large files"
            )
        if st.size == 0:
            return b""

        qpath = shlex.quote(path)
        if self._has_base64:
            cmd = f"base64 {qpath}"
        elif self._has_python3:
            cmd = (
                "python3 -c 'import base64,sys; "
                "sys.stdout.write(base64.b64encode(open(sys.argv[1],\"rb\").read()).decode())' "
                f"{qpath}"
            )
        else:
            raise TransportNotSupportedError(
                f"node '{self.node.name}' lacks base64 and python3 for Telnet file reads"
            )

        res = await self.run(cmd, timeout=60)
        if res.exit_status != 0:
            raise OSError(res.stdout.strip() or f"failed to read {path}")
        encoded = "".join(res.stdout.split())
        return base64.b64decode(encoded)

    async def write_bytes(self, path: str, data: bytes) -> None:
        await self._require_posix_file_ops()
        if len(data) > TELNET_MAX_TRANSFER_BYTES:
            raise ValueError(
                f"payload is {len(data)} bytes, above Telnet {TELNET_MAX_TRANSFER_BYTES} byte "
                "transfer limit; use SSH for large files"
            )
        if not self._has_base64 and not self._has_python3:
            raise TransportNotSupportedError(
                f"node '{self.node.name}' lacks base64 and python3 for Telnet file writes"
            )

        qpath = shlex.quote(path)
        init_res = await self.run(f": > {qpath}", timeout=30)
        if init_res.exit_status != 0:
            raise OSError(init_res.stdout.strip() or f"failed to create/truncate {path}")

        for offset in range(0, len(data), TELNET_WRITE_CHUNK_BYTES):
            chunk = data[offset : offset + TELNET_WRITE_CHUNK_BYTES]
            b64 = base64.b64encode(chunk).decode("ascii")
            if self._has_base64:
                cmd = f"printf '%s' {shlex.quote(b64)} | base64 -d >> {qpath}"
            else:
                cmd = (
                    "python3 -c 'import base64,sys; "
                    "open(sys.argv[1],\"ab\").write(base64.b64decode(sys.argv[2]))' "
                    f"{qpath} {shlex.quote(b64)}"
                )
            res = await self.run(cmd, timeout=30)
            if res.exit_status != 0:
                raise OSError(res.stdout.strip() or f"failed to write chunk to {path}")

    async def stat(self, path: str) -> RemoteStat:
        await self._require_posix_file_ops()
        qpath = shlex.quote(path)
        if self._has_python3:
            cmd = (
                f"if [ ! -e {qpath} ] && [ ! -L {qpath} ]; then exit 2; fi; "
                "python3 -c 'import os,sys; s=os.stat(sys.argv[1]); "
                f"print(s.st_size, s.st_mode, s.st_mtime)' {qpath}"
            )
        else:
            cmd = (
                f"if [ ! -e {qpath} ] && [ ! -L {qpath} ]; then exit 2; fi; "
                f"if stat -c '%s 0x%f %Y' {qpath} 2>/dev/null; then :; "
                f"else stat -f '%z 0x%Xp %m' {qpath}; fi"
            )
        res = await self.run(cmd, timeout=15)
        if res.exit_status == 2:
            raise FileNotFoundError(path)
        if res.exit_status != 0:
            raise OSError(res.stdout.strip() or f"stat failed for {path}")
        line = _last_nonempty_line(res.stdout)
        parts = line.split()
        if len(parts) < 3:
            raise OSError(f"unexpected stat output for {path}: {line!r}")
        size = int(parts[0])
        mode_int = int(parts[1], 0)
        mtime = float(parts[2])
        return RemoteStat(
            size=size,
            permissions=mode_int,
            mtime=mtime,
            is_dir=stat.S_ISDIR(mode_int),
        )

    async def list_dir(self, path: str) -> list[DirEntry]:
        await self._require_posix_file_ops()
        qpath = shlex.quote(path)
        if self._has_python3:
            cmd = (
                f"if [ ! -d {qpath} ]; then exit 2; fi; "
                "python3 -c 'import json,os,sys; "
                "print(json.dumps([{\"name\":e.name,"
                "\"is_dir\":e.is_dir(follow_symlinks=True),"
                "\"size\":e.stat(follow_symlinks=False).st_size} "
                f"for e in os.scandir(sys.argv[1])]))' {qpath}"
            )
            res = await self.run(cmd, timeout=30)
            if res.exit_status == 2:
                raise FileNotFoundError(path)
            if res.exit_status != 0:
                raise OSError(res.stdout.strip() or f"list_dir failed for {path}")
            rows = json.loads(res.stdout.strip() or "[]")
            return [
                DirEntry(
                    name=str(row["name"]),
                    is_dir=bool(row["is_dir"]),
                    size=int(row["size"]),
                )
                for row in rows
            ]

        cmd = (
            f"if [ ! -d {qpath} ]; then exit 2; fi; "
            f"for p in {qpath}/* {qpath}/.*; do "
            'b=$(basename "$p"); '
            '[ "$b" = "." ] || [ "$b" = ".." ] && continue; '
            '[ -e "$p" ] || [ -L "$p" ] || continue; '
            'if [ -d "$p" ]; then t=d; else t=f; fi; '
            's=$(wc -c < "$p" 2>/dev/null || echo 0); '
            'printf "%s\\t%s\\t%s\\n" "$t" "$s" "$b"; '
            "done"
        )
        res = await self.run(cmd, timeout=30)
        if res.exit_status == 2:
            raise FileNotFoundError(path)
        if res.exit_status != 0:
            raise OSError(res.stdout.strip() or f"list_dir failed for {path}")
        entries: list[DirEntry] = []
        for line in res.stdout.splitlines():
            parts = line.split("\t", 2)
            if len(parts) != 3:
                continue
            entries.append(
                DirEntry(
                    name=parts[2],
                    is_dir=parts[0] == "d",
                    size=int(parts[1].strip() or "0"),
                )
            )
        return entries

    async def realpath(self, path: str) -> str:
        await self._require_posix_file_ops()
        qpath = shlex.quote(path)
        cmd = (
            f"if [ ! -e {qpath} ] && [ ! -L {qpath} ]; then exit 2; fi; "
            f"if command -v readlink >/dev/null 2>&1 && readlink -f {qpath} 2>/dev/null; then exit 0; fi; "
            f"if [ -d {qpath} ]; then (cd {qpath} && pwd -P); "
            f"else d=$(dirname {qpath}); b=$(basename {qpath}); "
            '(cd "$d" && printf "%s/%s\\n" "$(pwd -P)" "$b"); fi'
        )
        res = await self.run(cmd, timeout=15)
        if res.exit_status == 2:
            raise FileNotFoundError(path)
        if res.exit_status != 0:
            raise OSError(res.stdout.strip() or f"realpath failed for {path}")
        resolved = _last_nonempty_line(res.stdout)
        if not resolved:
            raise FileNotFoundError(path)
        return posixpath.normpath(resolved)

    async def mkdir_p(self, path: str) -> None:
        await self._require_posix_file_ops()
        if not path or path == "/":
            return
        res = await self.run(f"mkdir -p {shlex.quote(path)}", timeout=15)
        if res.exit_status != 0:
            raise OSError(res.stdout.strip() or f"mkdir -p failed for {path}")

    async def upload(
        self, local_path: Path, remote_path: str, *, recurse: bool = False
    ) -> None:
        await self._require_posix_file_ops()
        if local_path.is_file():
            data = local_path.read_bytes()
            await self.write_bytes(remote_path, data)
            return

        if not local_path.is_dir():
            raise FileNotFoundError(f"local path does not exist: {local_path}")
        if not recurse:
            raise IsADirectoryError(f"local path is a directory: {local_path}")

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as archive:
            for item in sorted(local_path.rglob("*")):
                rel = item.relative_to(local_path).as_posix()
                archive.add(item, arcname=rel, recursive=False)
        archive_bytes = buf.getvalue()
        if len(archive_bytes) > TELNET_MAX_TRANSFER_BYTES:
            raise ValueError(
                f"archive is {len(archive_bytes)} bytes, above Telnet "
                f"{TELNET_MAX_TRANSFER_BYTES} byte transfer limit; use SSH for large directories"
            )

        tmp_archive = f"{remote_path}.taproot-{uuid.uuid4().hex[:8]}.tar.gz"
        try:
            await self.write_bytes(tmp_archive, archive_bytes)
            extract_cmd = (
                f"mkdir -p {shlex.quote(remote_path)} && "
                f"tar -xzf {shlex.quote(tmp_archive)} -C {shlex.quote(remote_path)}"
            )
            res = await self.run(extract_cmd, timeout=60)
            if res.exit_status != 0:
                raise OSError(res.stdout.strip() or f"failed to extract uploaded archive to {remote_path}")
        finally:
            try:
                await self.run(f"rm -f {shlex.quote(tmp_archive)}", timeout=15)
            except Exception:
                pass

    async def download(
        self, remote_path: str, local_path: Path, *, recurse: bool = False
    ) -> None:
        await self._require_posix_file_ops()
        st = await self.stat(remote_path)
        if not st.is_dir:
            data = await self.read_bytes(remote_path)
            local_path.parent.mkdir(parents=True, exist_ok=True)
            local_path.write_bytes(data)
            return

        if not recurse:
            raise IsADirectoryError(f"remote path is a directory: {remote_path}")

        if not self._has_base64:
            raise TransportNotSupportedError(
                f"node '{self.node.name}' lacks base64 for Telnet directory download"
            )
        res = await self.run(
            f"tar -czf - -C {shlex.quote(remote_path)} . | base64",
            timeout=120,
        )
        if res.exit_status != 0:
            raise OSError(res.stdout.strip() or f"failed to archive remote directory {remote_path}")
        raw = base64.b64decode("".join(res.stdout.split()))
        if len(raw) > TELNET_MAX_TRANSFER_BYTES:
            raise ValueError(
                f"archive is {len(raw)} bytes, above Telnet {TELNET_MAX_TRANSFER_BYTES} byte "
                "transfer limit; use SSH for large directories"
            )
        local_path.mkdir(parents=True, exist_ok=True)
        root_resolved = local_path.resolve()
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
            for member in archive.getmembers():
                dest = (root_resolved / member.name).resolve()
                if dest != root_resolved and root_resolved not in dest.parents:
                    raise ValueError(f"unsafe tar entry path: {member.name}")
            archive.extractall(root_resolved)

    async def open_interactive_session(self) -> NativeInteractiveSession:
        await self.connect()
        stream = await _open_raw_stream(
            self.node, self.connect_timeout, self._tcp_opener
        )
        decoder = TelnetStreamDecoder()
        try:
            initial = await _perform_login(
                stream,
                decoder,
                self.node,
                timeout=self.connect_timeout,
                custom_prompt_re=self._custom_prompt_re,
            )
        except Exception:
            await stream.close()
            raise

        return TelnetNativeSession(
            self.node,
            stream,
            decoder,
            mode=self._mode,
            custom_prompt_re=self._custom_prompt_re,
            initial_text=initial,
        )

    async def close(self) -> None:
        stream = self._stream
        self._stream = None
        self._rx_buf = ""
        if stream is not None:
            await stream.close()

    async def _require_posix_file_ops(self) -> None:
        await self.connect()
        if not self._capabilities.file_ops:
            raise TransportNotSupportedError(
                f"node '{self.node.name}' is in Telnet CLI mode (non-POSIX); "
                "file operations are not supported. Use cluster_exec or cluster_session_* instead."
            )

    def _require_stream(self) -> _ByteStream:
        if self._stream is None or self._stream.is_closed:
            raise ConnectionError(f"Telnet transport for {self.node.name} is not connected")
        return self._stream

    async def _read_text_locked(self, timeout: float) -> str:
        stream = self._require_stream()
        raw = await asyncio.wait_for(stream.read(4096), timeout=timeout)
        if not raw:
            await self.close()
            raise ConnectionError(f"Telnet connection closed by remote host {self.node.name}")
        text, reply = self._decoder.feed(raw)
        if reply:
            stream.write(reply)
            await stream.drain()
        return text

    async def _drain_idle_locked(self, window: float) -> None:
        """Consume any leftover prompt/banner bytes currently queued on the socket."""

        end = monotonic() + window
        while monotonic() < end:
            try:
                chunk = await self._read_text_locked(max(0.005, end - monotonic()))
                self._rx_buf += chunk
            except asyncio.TimeoutError:
                break
        if len(self._rx_buf) > 4096:
            self._rx_buf = self._rx_buf[-1024:]

    async def _probe_capabilities(self) -> None:
        """Send an echo-immune probe to distinguish POSIX shells from raw CLI devices."""

        stream = self._require_stream()
        # Split strings with "" so command echo never matches evaluated output.
        probe = 'echo __TP_POSIX_""OK__ && echo __TP_RC_""_$?\r\n'
        stream.write(probe.encode("utf-8"))
        await stream.drain()

        buf = ""
        deadline = monotonic() + min(3.0, self.connect_timeout)
        is_posix = False

        while monotonic() < deadline:
            remaining = deadline - monotonic()
            try:
                chunk = await self._read_text_locked(min(0.25, remaining))
            except asyncio.TimeoutError:
                if is_posix or (buf.strip() and _matches_prompt(buf, self._custom_prompt_re)):
                    break
                continue
            buf += chunk
            lines = {line.strip() for line in buf.splitlines()}
            if "__TP_POSIX_OK__" in lines and "__TP_RC__0" in lines:
                is_posix = True
                # Brief drain so trailing shell prompt arrives cleanly.
                await self._drain_idle_locked(0.08)
                break

        if is_posix:
            self._mode = "posix"
            self._capabilities = TransportCapabilities(
                posix_shell=True,
                file_ops=True,
                native_sftp=False,
                native_session=True,
            )
            tool_probe = await self._run_posix_locked(
                "command -v base64 >/dev/null 2>&1 && echo __TP_HAS_B64__; "
                "command -v python3 >/dev/null 2>&1 && echo __TP_HAS_PY3__; true",
                input_data=None,
                timeout=min(5.0, self.connect_timeout),
            )
            found = {line.strip() for line in tool_probe.stdout.splitlines()}
            self._has_base64 = "__TP_HAS_B64__" in found
            self._has_python3 = "__TP_HAS_PY3__" in found
        else:
            self._mode = "cli"
            self._capabilities = TransportCapabilities(
                posix_shell=False,
                file_ops=False,
                native_sftp=False,
                native_session=True,
            )
            self._has_base64 = False
            self._has_python3 = False
        self._rx_buf = ""

    async def _run_posix_locked(
        self,
        command: str,
        *,
        input_data: str | None,
        timeout: float,
    ) -> CommandResult:
        stream = self._require_stream()
        token = uuid.uuid4().hex[:12]
        start_marker = f"__TP_S_{token}__"
        end_marker = f"__TP_E_{token}__"

        tmp_script: str | None = None
        if "\n" not in command and input_data is None:
            exec_expr = f"sh -c {shlex.quote(command)}"
        elif "\n" not in command and input_data is not None:
            if self._has_base64:
                b64_in = base64.b64encode(input_data.encode("utf-8")).decode("ascii")
                exec_expr = (
                    f"printf '%s' {shlex.quote(b64_in)} | base64 -d | "
                    f"sh -c {shlex.quote(command)}"
                )
            else:
                escaped = _printf_escape(input_data)
                exec_expr = (
                    f"printf '%b' {shlex.quote(escaped)} | sh -c {shlex.quote(command)}"
                )
        else:
            # Multi-line script (e.g. heredoc): keep wire line single-line & under PTY limit.
            cmd_bytes = command.encode("utf-8")
            b64_cmd = base64.b64encode(cmd_bytes).decode("ascii")
            if self._has_base64 and len(b64_cmd) <= 2400 and input_data is None:
                exec_expr = f"printf '%s' {shlex.quote(b64_cmd)} | base64 -d | sh"
            else:
                tmp_script = f"/tmp/.tp_cmd_{token}.sh"
                await self._write_temp_script_locked(tmp_script, cmd_bytes, timeout=min(15.0, timeout))
                if input_data is not None:
                    if self._has_base64:
                        b64_in = base64.b64encode(input_data.encode("utf-8")).decode("ascii")
                        exec_expr = (
                            f"printf '%s' {shlex.quote(b64_in)} | base64 -d | "
                            f"sh {shlex.quote(tmp_script)}"
                        )
                    else:
                        escaped = _printf_escape(input_data)
                        exec_expr = (
                            f"printf '%b' {shlex.quote(escaped)} | sh {shlex.quote(tmp_script)}"
                        )
                else:
                    exec_expr = f"sh {shlex.quote(tmp_script)}"

        cleanup = f"; rm -f {shlex.quote(tmp_script)}" if tmp_script else ""
        wire = (
            f"printf '\\n%s%s\\n' '__TP_S_' '{token}__'; "
            f"{exec_expr}; __tp_rc=$?{cleanup}; "
            f"printf '\\n%s%s:%d\\n' '__TP_E_' '{token}__' \"$__tp_rc\"\r\n"
        )
        stream.write(wire.encode("utf-8"))
        await stream.drain()

        start_tag = f"{start_marker}\n"
        end_re = re.compile(rf"\n{re.escape(end_marker)}:(-?\d+)\n")
        buf = ""
        deadline = monotonic() + timeout

        try:
            while True:
                start_pos = buf.find(start_tag)
                if start_pos != -1:
                    body_start = start_pos + len(start_tag)
                    end_match = end_re.search(buf, body_start)
                    if end_match is not None:
                        stdout = buf[body_start : end_match.start()]
                        exit_code = int(end_match.group(1))
                        self._rx_buf = buf[end_match.end() :]
                        return CommandResult(stdout=stdout, stderr="", exit_status=exit_code)

                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise asyncio.TimeoutError()
                try:
                    chunk = await self._read_text_locked(min(0.5, remaining))
                except asyncio.TimeoutError:
                    continue
                buf += chunk
        except asyncio.TimeoutError:
            # Interrupt hung command and reset stream so future calls stay clean.
            try:
                stream.write(b"\x03")
                await stream.drain()
            except Exception:
                pass
            await self.close()
            raise

    async def _write_temp_script_locked(
        self, script_path: str, payload: bytes, *, timeout: float
    ) -> None:
        """Write a multi-line command script in PTY-safe chunks before executing."""

        qpath = shlex.quote(script_path)
        res = await self._run_posix_locked(f": > {qpath}", input_data=None, timeout=timeout)
        if res.exit_status != 0:
            raise OSError(f"failed to create temp script {script_path}")
        for offset in range(0, len(payload), TELNET_WRITE_CHUNK_BYTES):
            chunk = payload[offset : offset + TELNET_WRITE_CHUNK_BYTES]
            b64 = base64.b64encode(chunk).decode("ascii")
            if self._has_base64:
                cmd = f"printf '%s' {shlex.quote(b64)} | base64 -d >> {qpath}"
            else:
                escaped = _printf_escape(chunk.decode("utf-8", errors="replace"))
                cmd = f"printf '%b' {shlex.quote(escaped)} >> {qpath}"
            res = await self._run_posix_locked(cmd, input_data=None, timeout=timeout)
            if res.exit_status != 0:
                raise OSError(f"failed to write temp script {script_path}")

    async def _run_cli_locked(self, command: str, *, timeout: float) -> CommandResult:
        stream = self._require_stream()
        await self._drain_idle_locked(0.02)
        stream.write((command + "\r\n").encode("utf-8"))
        await stream.drain()

        buf = ""
        pages = 0
        deadline = monotonic() + timeout

        while True:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            try:
                chunk = await self._read_text_locked(min(0.2, remaining))
            except asyncio.TimeoutError:
                if _matches_prompt(buf, self._custom_prompt_re):
                    break
                continue

            buf += chunk
            last_line = buf.rsplit("\n", 1)[-1]
            more_match = _MORE_PROMPT_RE.search(last_line)
            if more_match:
                cut = len(buf) - len(last_line) + more_match.start()
                buf = buf[:cut]
                if pages < TELNET_MAX_CLI_PAGES:
                    pages += 1
                    stream.write(b" ")
                    await stream.drain()
                else:
                    stream.write(b"q")
                    await stream.drain()
                    buf += "\n[output truncated after pagination limit]"
                continue

            if _matches_prompt(buf, self._custom_prompt_re):
                # Short settle check to ensure prompt wasn't mid-packet.
                try:
                    extra = await self._read_text_locked(0.05)
                    buf += extra
                except asyncio.TimeoutError:
                    break

        cleaned = _strip_cli_echo_and_prompt(buf, command, self._custom_prompt_re)
        return CommandResult(stdout=cleaned, stderr="", exit_status=0)
