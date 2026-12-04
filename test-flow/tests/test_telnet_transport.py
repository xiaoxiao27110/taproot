"""Tests for TelnetStreamDecoder, Mock POSIX Telnet, Mock CLI Telnet, and SSH->Telnet tunneling."""

from __future__ import annotations

import asyncio
import hashlib
import os
import pty
import shutil
import signal
import termios
from pathlib import Path

import asyncssh
import pytest

from taproot_mcp.__main__ import _check
from taproot_mcp.config import ClusterConfig, NodeConfig, load_config
from taproot_mcp.server import TaprootTools
from taproot_mcp.transport.telnet import (
    DO,
    DONT,
    IAC,
    OPT_ECHO,
    OPT_SGA,
    SB,
    SE,
    WILL,
    WONT,
    TelnetStreamDecoder,
    TelnetTransport,
)

from test_jump_host_and_config import _start_local_ssh_server, write_yaml


# ---------------------------------------------------------------------------
# 1. Unit tests for RFC 854 TelnetStreamDecoder
# ---------------------------------------------------------------------------


def test_telnet_stream_decoder_iac_subnegotiation_and_ansi() -> None:
    decoder = TelnetStreamDecoder()

    # Feed IAC DO SGA, IAC WILL ECHO, IAC DO 31 (NAWS -> WONT), IAC WILL 24 (TTYPE -> DONT)
    pkt = bytes(
        [
            IAC, DO, OPT_SGA,
            IAC, WILL, OPT_ECHO,
            IAC, DO, 31,
            IAC, WILL, 24,
            IAC, SB, 24, 1, IAC, SE,  # subnegotiation skipped
        ]
    ) + b"\x1b[32mHello\x1b[0m\r\nWorld\r\x00!"

    text, reply = decoder.feed(pkt)
    assert text == "Hello\nWorld!"
    assert bytes([IAC, WILL, OPT_SGA]) in reply
    assert bytes([IAC, DO, OPT_ECHO]) in reply
    assert bytes([IAC, WONT, 31]) in reply
    assert bytes([IAC, DONT, 24]) in reply

    # Repeating the same options must not trigger duplicate negotiation replies (no loops).
    _, reply2 = decoder.feed(bytes([IAC, DO, OPT_SGA, IAC, WILL, OPT_ECHO]))
    assert reply2 == b""

    # Split IAC SB..SE and ANSI escape across chunk boundaries + IAC IAC unescaping.
    t1, r1 = decoder.feed(bytes([IAC, SB, 31, 0]))
    t2, r2 = decoder.feed(bytes([80, IAC, SE]) + b"A\x1b[3")
    t3, r3 = decoder.feed(b"1mB\x1b[0m\r")
    t4, r4 = decoder.feed(b"\nC")
    assert t1 == "" and r1 == b""
    assert t2 == "A" and r2 == b""
    assert t3 == "B" and r3 == b""
    assert t4 == "\nC" and r4 == b""


# ---------------------------------------------------------------------------
# 2. Local Mock POSIX Telnet Server (real TCP + RFC 854 IAC + real PTY /bin/sh)
# ---------------------------------------------------------------------------


def _strip_client_iac(data: bytes) -> bytes:
    """Strip RFC 854 IAC negotiation bytes sent by a Telnet client."""

    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        b = data[i]
        if b == IAC:
            if i + 1 >= n:
                break
            cmd = data[i + 1]
            if cmd == IAC:
                out.append(IAC)
                i += 2
            elif cmd in (DO, DONT, WILL, WONT):
                i += 3
            elif cmd == SB:
                i += 2
                while i + 1 < n and not (data[i] == IAC and data[i + 1] == SE):
                    i += 1
                i += 2
            else:
                i += 2
        else:
            out.append(b)
            i += 1
    return bytes(out)


def _build_minimal_posix_path(bin_dir: Path, *, include_python3: bool = True) -> str:
    """Build a minimal POSIX PATH containing real tools except tmux (and optionally python3)."""

    bin_dir.mkdir(parents=True, exist_ok=True)
    tools = [
        "sh", "bash", "printf", "echo", "base64", "cat", "ls",
        "stat", "find", "head", "tail", "mkdir", "mv", "rm", "cp", "chmod",
        "tar", "gzip", "readlink", "dirname", "basename", "pwd", "sha256sum",
        "awk", "sleep", "true", "false", "test", "[", "wc",
    ]
    if include_python3:
        tools.append("python3")
    for name in tools:
        found = shutil.which(name)
        if found:
            link = bin_dir / name
            if not link.exists():
                link.symlink_to(found)
    return str(bin_dir)


def _build_no_tmux_path(bin_dir: Path) -> str:
    return _build_minimal_posix_path(bin_dir, include_python3=True)


class MockPosixTelnetServer:
    """Real TCP + RFC 854 IAC + PTY-backed POSIX /bin/sh Telnet server."""

    def __init__(
        self,
        home_dir: Path,
        *,
        user: str = "dev",
        password: str = "pass123",
        require_auth: bool = True,
        path_override: str | None = None,
    ) -> None:
        self.home_dir = home_dir
        self.user = user
        self.password = password
        self.require_auth = require_auth
        self.path_override = path_override
        self.server: asyncio.AbstractServer | None = None
        self.port: int = 0
        self.connection_count = 0
        self._active_tasks: set[asyncio.Task[None]] = set()

    async def start(self) -> int:
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.server = await asyncio.start_server(self._handle_client, "127.0.0.1", 0)
        sock = self.server.sockets[0]
        self.port = int(sock.getsockname()[1])
        return self.port

    async def close(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        for task in list(self._active_tasks):
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.connection_count += 1
        task = asyncio.current_task()
        if task is not None:
            self._active_tasks.add(task)
        master_fd: int | None = None
        proc: asyncio.subprocess.Process | None = None
        loop = asyncio.get_running_loop()

        try:
            # Send RFC 854 IAC options (Server WILL ECHO, WILL SGA, DO SGA, DO NAWS)
            writer.write(
                bytes(
                    [
                        IAC, WILL, OPT_ECHO,
                        IAC, WILL, OPT_SGA,
                        IAC, DO, OPT_SGA,
                        IAC, DO, 31,
                    ]
                )
            )
            await writer.drain()

            if self.require_auth:
                writer.write(b"Ubuntu 22.04 LTS\r\nlogin: ")
                await writer.drain()
                got_user = await self._read_line(reader, writer, echo=True)
                if got_user is None:
                    return

                writer.write(b"Password: ")
                await writer.drain()
                got_pass = await self._read_line(reader, writer, echo=False)
                if got_pass is None:
                    return

                if got_user != self.user or got_pass != self.password:
                    writer.write(b"\r\nLogin incorrect\r\n")
                    await writer.drain()
                    return
                writer.write(b"\r\nWelcome to MockPosix\r\n")
                await writer.drain()

            master_fd, slave_fd = pty.openpty()
            # Keep echo ON so our echo-immune sentinels are genuinely tested on a real PTY!
            attrs = termios.tcgetattr(slave_fd)
            attrs[3] |= termios.ECHO
            termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)

            env = dict(os.environ)
            env["HOME"] = str(self.home_dir)
            env["PS1"] = "$ "
            env["TERM"] = "dumb"
            if self.path_override:
                env["PATH"] = self.path_override

            def _preexec() -> None:
                os.setsid()
                import fcntl
                fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)

            proc = await asyncio.create_subprocess_exec(
                "/bin/sh",
                "-i",
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                cwd=str(self.home_dir),
                env=env,
                preexec_fn=_preexec,
            )
            os.close(slave_fd)

            pty_queue: asyncio.Queue[bytes] = asyncio.Queue()

            def _on_pty_readable() -> None:
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    data = b""
                pty_queue.put_nowait(data)

            loop.add_reader(master_fd, _on_pty_readable)

            async def pty_to_tcp() -> None:
                while True:
                    chunk = await pty_queue.get()
                    if not chunk:
                        break
                    writer.write(chunk)
                    await writer.drain()

            async def tcp_to_pty() -> None:
                while True:
                    raw = await reader.read(4096)
                    if not raw:
                        break
                    cleaned = _strip_client_iac(raw)
                    if not cleaned:
                        continue
                    # Translate NVT CRLF to CR for PTY input
                    cleaned = cleaned.replace(b"\r\n", b"\n").replace(b"\r\x00", b"\r")
                    os.write(master_fd, cleaned)

            t1 = asyncio.create_task(pty_to_tcp())
            t2 = asyncio.create_task(tcp_to_pty())
            _, pending = await asyncio.wait(
                {t1, t2}, return_when=asyncio.FIRST_COMPLETED
            )
            for p in pending:
                p.cancel()
                try:
                    await p
                except (asyncio.CancelledError, Exception):
                    pass
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        finally:
            if master_fd is not None:
                try:
                    loop.remove_reader(master_fd)
                except Exception:
                    pass
                try:
                    os.close(master_fd)
                except OSError:
                    pass
            if proc is not None and proc.returncode is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    pass
            try:
                writer.close()
                await writer.wait_closed()
            except (asyncio.CancelledError, Exception):
                pass
            if task is not None:
                self._active_tasks.discard(task)

    async def _read_line(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        echo: bool,
    ) -> str | None:
        buf = bytearray()
        while True:
            raw = await reader.read(1024)
            if not raw:
                return None
            cleaned = _strip_client_iac(raw)
            for byte in cleaned:
                if byte in (10, 13):
                    if buf or byte == 10:
                        if echo:
                            writer.write(b"\r\n")
                            await writer.drain()
                        return buf.decode("utf-8", errors="replace").strip()
                else:
                    buf.append(byte)
                    if echo:
                        writer.write(bytes([byte]))
                        await writer.drain()


# ---------------------------------------------------------------------------
# 3. Local Mock Network Device CLI Telnet Server (non-POSIX Switch/Router)
# ---------------------------------------------------------------------------


class MockCliTelnetServer:
    """Simulates a Huawei/Cisco-style network switch CLI over Telnet."""

    def __init__(self, *, user: str = "netadmin", password: str = "netpass") -> None:
        self.user = user
        self.password = password
        self.server: asyncio.AbstractServer | None = None
        self.port: int = 0
        self.received_commands: list[str] = []
        self._active_tasks: set[asyncio.Task[None]] = set()

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._handle_client, "127.0.0.1", 0)
        sock = self.server.sockets[0]
        self.port = int(sock.getsockname()[1])
        return self.port

    async def close(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        for task in list(self._active_tasks):
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._active_tasks.add(task)
        try:
            writer.write(bytes([IAC, WILL, OPT_ECHO, IAC, WILL, OPT_SGA, IAC, DO, OPT_SGA]))
            writer.write(b"CoreSwitch VRP Console\r\nUsername: ")
            await writer.drain()

            buf = bytearray()
            stage = "user"
            got_user = ""
            view = "user"  # "user" -> "<CoreSwitch>", "sys" -> "[CoreSwitch]", "if" -> "[CoreSwitch-GE0/0/1]"
            paging = False
            ping_task: asyncio.Task[None] | None = None

            def current_prompt() -> bytes:
                if view == "sys":
                    return b"[CoreSwitch]"
                if view == "if":
                    return b"[CoreSwitch-GE0/0/1]"
                return b"<CoreSwitch>"

            async def run_ping() -> None:
                try:
                    for seq in range(1, 100):
                        writer.write(f"Reply from 10.0.0.1: bytes=56 seq={seq} time=1ms\r\n".encode())
                        await writer.drain()
                        await asyncio.sleep(0.08)
                    writer.write(current_prompt())
                    await writer.drain()
                except asyncio.CancelledError:
                    writer.write(b"^C\r\n--- ping interrupted ---\r\n" + current_prompt())
                    await writer.drain()

            while True:
                raw = await reader.read(1024)
                if not raw:
                    break
                cleaned = _strip_client_iac(raw)
                for byte in cleaned:
                    # Ctrl-C interrupt
                    if byte == 3:
                        if ping_task is not None and not ping_task.done():
                            ping_task.cancel()
                            try:
                                await ping_task
                            except Exception:
                                pass
                            ping_task = None
                        else:
                            writer.write(b"^C\r\n" + current_prompt())
                            await writer.drain()
                        buf.clear()
                        continue

                    if paging:
                        if byte == ord(" "):
                            paging = False
                            writer.write(b"\r\nPage2: interface GE0/0/2 up\r\n" + current_prompt())
                            await writer.drain()
                        elif byte in (ord("q"), ord("Q")):
                            paging = False
                            writer.write(b"\r\n" + current_prompt())
                            await writer.drain()
                        continue

                    if byte == 10:
                        continue
                    if byte == 13:
                        line = buf.decode("utf-8", errors="replace").strip()
                        buf.clear()
                        if stage == "user":
                            got_user = line
                            stage = "pass"
                            writer.write(b"\r\nPassword: ")
                            await writer.drain()
                            continue
                        if stage == "pass":
                            if got_user != self.user or line != self.password:
                                writer.write(b"\r\nAuthentication failed\r\n")
                                await writer.drain()
                                return
                            stage = "ready"
                            writer.write(b"\r\nInfo: Login succeeded.\r\n" + current_prompt())
                            await writer.drain()
                            continue

                        # Echo command like real network equipment
                        writer.write(f"{line}\r\n".encode("utf-8"))
                        if not line:
                            writer.write(current_prompt())
                            await writer.drain()
                            continue

                        self.received_commands.append(line)

                        if line == "display version":
                            writer.write(
                                b"\x1b[32mVRP (R) software, Version 8.180\x1b[0m\r\n"
                                b"CoreSwitch uptime is 42 days\r\n"
                                + current_prompt()
                            )
                        elif line == "display long":
                            paging = True
                            writer.write(
                                b"Page1: interface GE0/0/1 up\r\n---- More ----"
                            )
                        elif line == "system-view":
                            view = "sys"
                            writer.write(
                                b"Enter system view, return user view with Ctrl+Z.\r\n"
                                + current_prompt()
                            )
                        elif line == "interface GE0/0/1" and view == "sys":
                            view = "if"
                            writer.write(current_prompt())
                        elif line == "display this":
                            if view == "if":
                                writer.write(
                                    b"#\r\ninterface GE0/0/1\r\n description uplink-core\r\n#\r\n"
                                    + current_prompt()
                                )
                            elif view == "sys":
                                writer.write(b"#\r\nsysname CoreSwitch\r\n#\r\n" + current_prompt())
                            else:
                                writer.write(b"^ Error: Unrecognized command.\r\n" + current_prompt())
                        elif line == "quit":
                            if view == "if":
                                view = "sys"
                            elif view == "sys":
                                view = "user"
                            writer.write(current_prompt())
                        elif line.startswith("ping "):
                            ping_task = asyncio.create_task(run_ping())
                        else:
                            writer.write(
                                b"^ Error: Unrecognized command found at '^' position.\r\n"
                                + current_prompt()
                            )
                        await writer.drain()
                    else:
                        buf.append(byte)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except (asyncio.CancelledError, Exception):
                pass
            if task is not None:
                self._active_tasks.discard(task)


# ---------------------------------------------------------------------------
# 4. End-to-End POSIX Telnet Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_posix_telnet_full_tools_files_and_native_session(tmp_path: Path) -> None:
    remote_home = tmp_path / "posix_home"
    no_tmux_path = _build_no_tmux_path(tmp_path / "no_tmux_bin")
    srv = MockPosixTelnetServer(
        remote_home,
        user="dev",
        password="secret",
        require_auth=True,
        path_override=no_tmux_path,
    )
    port = await srv.start()

    try:
        cfg_path = write_yaml(
            tmp_path,
            f"""
nodes:
  box:
    protocol: telnet
    host: 127.0.0.1
    port: {port}
    user: dev
    password: secret
    tags: [embedded]
""",
        )
        cfg = load_config(cfg_path)
        tools = TaprootTools(cfg)
        try:
            transport = await tools.pool.get("box")
            assert isinstance(transport, TelnetTransport)
            assert transport.mode == "posix"
            assert transport.capabilities.posix_shell is True
            assert transport.capabilities.file_ops is True
            assert transport.capabilities.native_session is True

            # Check connectivity
            ok, detail = await tools.pool.check_node("box")
            assert (ok, detail) == (True, "ok")

            # Stateless exec + exact exit_code + non-zero exit does not kill shell + concurrent lock
            exec_results = await asyncio.gather(
                tools.cluster_exec("box", "printf alpha"),
                tools.cluster_exec("box", "printf beta"),
                tools.cluster_exec("box", "exit 7"),
            )
            assert exec_results[0]["results"]["box"]["stdout"] == "alpha"
            assert exec_results[0]["results"]["box"]["exit_code"] == 0
            assert exec_results[1]["results"]["box"]["stdout"] == "beta"
            assert exec_results[1]["results"]["box"]["exit_code"] == 0
            assert exec_results[2]["results"]["box"]["exit_code"] == 7

            # Stateless cwd check
            await tools.cluster_exec("box", "cd /tmp")
            pwd1 = await tools.cluster_exec("box", "pwd")
            assert pwd1["results"]["box"]["stdout"].strip() == str(remote_home.resolve())
            pwd2 = await tools.cluster_exec("box", "pwd", cwd="/tmp")
            assert pwd2["results"]["box"]["stdout"].strip() == "/tmp"

            # File write (>4 KiB to test multi-chunk base64 write over real PTY!), read, edit, list, glob
            large_text = "".join(f"line-{i:04d}=value-{i:04d}\n" for i in range(300))
            assert len(large_text.encode("utf-8")) > 4096

            written = await tools.cluster_write_file("box", "cfg/app.conf", large_text)
            assert written["results"]["box"]["ok"] is True
            assert written["results"]["box"]["bytes_written"] == len(large_text.encode("utf-8"))

            read_back = await tools.cluster_read_file("box", "cfg/app.conf")
            assert read_back["results"]["box"]["ok"] is True
            assert read_back["results"]["box"]["content"] == large_text

            edited = await tools.cluster_edit_file(
                "box", "cfg/app.conf", "line-0005=value-0005", "line-0005=UPDATED"
            )
            assert edited["results"]["box"]["ok"] is True
            assert edited["results"]["box"]["changed"] is True
            assert "/.taproot/backups/" in edited["results"]["box"]["backup_path"]

            read_after = await tools.cluster_read_file("box", "cfg/app.conf")
            assert "line-0005=UPDATED" in read_after["results"]["box"]["content"]

            listed = await tools.cluster_list_dir("box", "cfg")
            assert listed["results"]["box"]["ok"] is True
            assert any(
                e["name"] == "app.conf" and e["type"] == "file"
                for e in listed["results"]["box"]["entries"]
            )

            globbed = await tools.cluster_glob("box", "*.conf", "cfg")
            assert globbed["results"]["box"]["ok"] is True
            assert any(
                m["path"].endswith("/cfg/app.conf")
                for m in globbed["results"]["box"]["matches"]
            )

            # Upload & download: single file (idempotent) + recursive directory
            local_file = tmp_path / "script.sh"
            local_file.write_text("#!/bin/sh\necho telnet-ok\n", encoding="utf-8")
            up1 = await tools.cluster_upload("box", str(local_file), "uploads/script.sh", mode="755")
            assert up1["results"]["box"]["ok"] is True
            assert up1["results"]["box"]["skipped"] is False

            up2 = await tools.cluster_upload("box", str(local_file), "uploads/script.sh", mode="755")
            assert up2["results"]["box"]["ok"] is True
            assert up2["results"]["box"]["skipped"] is True

            dl_file = tmp_path / "dl_script.sh"
            dl1 = await tools.cluster_download("box", "uploads/script.sh", str(dl_file))
            assert dl1["results"]["box"]["ok"] is True
            assert dl_file.read_bytes() == local_file.read_bytes()

            local_dir = tmp_path / "bundle"
            local_dir.mkdir()
            (local_dir / "a.txt").write_text("alpha-telnet", encoding="utf-8")
            (local_dir / "sub").mkdir()
            (local_dir / "sub" / "b.txt").write_text("beta-telnet", encoding="utf-8")

            up_dir = await tools.cluster_upload("box", str(local_dir), "uploads/bundle")
            assert up_dir["results"]["box"]["ok"] is True
            assert up_dir["results"]["box"]["files"] == 2

            dl_dir = tmp_path / "dl_bundle"
            dl2 = await tools.cluster_download("box", "uploads/bundle", str(dl_dir))
            assert dl2["results"]["box"]["ok"] is True
            assert (dl_dir / "a.txt").read_text(encoding="utf-8") == "alpha-telnet"
            assert (dl_dir / "sub" / "b.txt").read_text(encoding="utf-8") == "beta-telnet"

            # System info (multi-line python3 heredoc script over POSIX Telnet!)
            sysinfo = await tools.cluster_system_info("box")
            assert sysinfo["results"]["box"]["ok"] is True
            assert "hostname" in sysinfo["results"]["box"]
            assert "memory" in sysinfo["results"]["box"]

            # Session management: no tmux on PATH -> seamless fallback to TelnetNativeSession
            opened = await tools.cluster_session_open("box")
            assert opened["results"]["box"]["ok"] is True
            assert opened["results"]["box"]["backend"] == "native"
            sid = opened["results"]["box"]["session_id"]

            listed_s = await tools.cluster_session_list()
            assert any(
                item["session_id"] == sid and item["node"] == "box"
                for item in listed_s["results"]["sessions"]["sessions"]
            )

            s1 = await tools.cluster_session_exec(sid, "cd /tmp && export TP_VAR=hello_native")
            assert s1["results"]["box"]["ok"] is True
            assert s1["results"]["box"]["exit_code"] == 0

            s2 = await tools.cluster_session_exec(sid, 'pwd; printf "v=$TP_VAR"')
            assert s2["results"]["box"]["ok"] is True
            assert "/tmp" in s2["results"]["box"]["output"]
            assert "v=hello_native" in s2["results"]["box"]["output"]

            s_fail = await tools.cluster_session_exec(sid, "sh -c 'exit 9'")
            assert s_fail["results"]["box"]["exit_code"] == 9

            # Long-running command -> timeout -> read -> interrupt -> recover
            timed_out = await tools.cluster_session_exec(
                sid, "while true; do echo tick-native; sleep 0.2; done", timeout=1
            )
            assert timed_out["results"]["box"]["ok"] is False
            read_out = await tools.cluster_session_read(sid, lines=20)
            assert "tick-native" in read_out["results"]["box"]["output"]

            interrupted = await tools.cluster_session_interrupt(sid)
            assert interrupted["results"]["box"]["ok"] is True
            await asyncio.sleep(0.1)

            closed = await tools.cluster_session_close(sid)
            assert closed["results"]["box"]["closed"] is True
        finally:
            await tools.aclose()
    finally:
        await srv.close()


@pytest.mark.asyncio
async def test_posix_telnet_without_python3_input_data_5mb_limit_and_aclose(
    tmp_path: Path,
) -> None:
    remote_home = tmp_path / "busybox_home"
    no_py_path = _build_minimal_posix_path(tmp_path / "no_py_bin", include_python3=False)
    srv = MockPosixTelnetServer(
        remote_home, require_auth=False, path_override=no_py_path
    )
    port = await srv.start()
    try:
        cfg = ClusterConfig(
            nodes={
                "busybox": NodeConfig(
                    name="busybox",
                    host="127.0.0.1",
                    protocol="telnet",
                    port=port,
                )
            }
        )
        tools = TaprootTools(cfg)
        try:
            transport = await tools.pool.get("busybox")
            assert isinstance(transport, TelnetTransport)
            assert transport.mode == "posix"
            assert transport._has_python3 is False
            assert transport._has_base64 is True

            # Verify input_data stdin piping (used by sudo -S)
            piped = await tools.pool.run(
                "busybox", "read line && printf 'got:%s' \"$line\"", input_data="my_sudo_pw\n"
            )
            assert piped.exit_status == 0
            assert piped.stdout == "got:my_sudo_pw"

            # Pure shell fallback for write / read / stat / list_dir without python3
            w = await tools.cluster_write_file("busybox", "dir1/item.txt", "busybox-body\n")
            assert w["results"]["busybox"]["ok"] is True

            r = await tools.cluster_read_file("busybox", "dir1/item.txt")
            assert r["results"]["busybox"]["ok"] is True
            assert r["results"]["busybox"]["content"] == "busybox-body\n"

            ls = await tools.cluster_list_dir("busybox", "dir1")
            assert ls["results"]["busybox"]["ok"] is True
            assert any(
                e["name"] == "item.txt" and e["type"] == "file" and e["size"] == 13
                for e in ls["results"]["busybox"]["entries"]
            )

            # Enforce 5 MiB transfer cap cleanly
            oversized = b"x" * (5 * 1024 * 1024 + 1)
            with pytest.raises(ValueError, match="5242880 byte transfer limit"):
                await transport.write_bytes(str(remote_home / "too_big.bin"), oversized)

            # Open native session and verify tools.aclose() cleans it up automatically
            opened = await tools.cluster_session_open("busybox")
            sid = opened["results"]["busybox"]["session_id"]
            native_session = tools.sessions._sessions[sid].native
            assert native_session is not None and native_session.is_alive is True
        finally:
            await tools.aclose()

        assert native_session.is_alive is False
        assert tools.sessions._sessions == {}
    finally:
        await srv.close()


@pytest.mark.asyncio
async def test_posix_telnet_bad_password_and_passwordless(tmp_path: Path) -> None:
    # 1. Bad password fails fast with PermissionError
    srv_auth = MockPosixTelnetServer(tmp_path / "h1", user="dev", password="correct", require_auth=True)
    port1 = await srv_auth.start()
    try:
        cfg = ClusterConfig(
            nodes={
                "badpw": NodeConfig(
                    name="badpw",
                    host="127.0.0.1",
                    protocol="telnet",
                    port=port1,
                    user="dev",
                    password="wrong",
                )
            }
        )
        tools = TaprootTools(cfg)
        try:
            ok, detail = await tools.pool.check_node("badpw")
            assert ok is False
            assert "login failed" in detail.lower() or "incorrect" in detail.lower()
        finally:
            await tools.aclose()
    finally:
        await srv_auth.close()

    # 2. Passwordless Telnet server (direct to shell prompt)
    srv_open = MockPosixTelnetServer(tmp_path / "h2", require_auth=False)
    port2 = await srv_open.start()
    try:
        cfg = ClusterConfig(
            nodes={
                "openbox": NodeConfig(
                    name="openbox",
                    host="127.0.0.1",
                    protocol="telnet",
                    port=port2,
                )
            }
        )
        tools = TaprootTools(cfg)
        try:
            res = await tools.cluster_exec("openbox", "printf noauth")
            assert res["results"]["openbox"]["ok"] is True
            assert res["results"]["openbox"]["stdout"] == "noauth"
        finally:
            await tools.aclose()
    finally:
        await srv_open.close()


# ---------------------------------------------------------------------------
# 5. End-to-End Network Device CLI Telnet Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cli_telnet_autodetect_views_pagination_and_guardrails(tmp_path: Path) -> None:
    srv = MockCliTelnetServer(user="netadmin", password="netpass")
    port = await srv.start()
    try:
        cfg_path = write_yaml(
            tmp_path,
            f"""
nodes:
  switch1:
    protocol: telnet
    host: 127.0.0.1
    port: {port}
    user: netadmin
    password: netpass
    tags: [network]
""",
        )
        cfg = load_config(cfg_path)
        tools = TaprootTools(cfg)
        try:
            transport = await tools.pool.get("switch1")
            assert isinstance(transport, TelnetTransport)
            assert transport.mode == "cli"
            assert transport.capabilities.posix_shell is False
            assert transport.capabilities.file_ops is False
            assert transport.capabilities.native_session is True

            # Connectivity check passes
            ok, detail = await tools.pool.check_node("switch1")
            assert (ok, detail) == (True, "ok")

            # Raw CLI command with ANSI stripped, echo & prompt stripped
            ver = await tools.cluster_exec("switch1", "display version")
            assert ver["results"]["switch1"]["ok"] is True
            out = ver["results"]["switch1"]["stdout"]
            assert "VRP (R) software, Version 8.180" in out
            assert "\x1b[" not in out
            assert "<CoreSwitch>" not in out
            assert not out.startswith("display version")

            # Pagination (--More-- / ---- More ----) automatically advances
            paged = await tools.cluster_exec("switch1", "display long")
            assert paged["results"]["switch1"]["ok"] is True
            assert "Page1: interface GE0/0/1 up" in paged["results"]["switch1"]["stdout"]
            assert "Page2: interface GE0/0/2 up" in paged["results"]["switch1"]["stdout"]
            assert "More" not in paged["results"]["switch1"]["stdout"]

            # Record count before testing unsupported POSIX tools so we can assert 0 Linux commands sent!
            cmds_before = len(srv.received_commands)

            # cwd / sudo rejected cleanly
            bad_cwd = await tools.cluster_exec("switch1", "display version", cwd="/tmp")
            assert bad_cwd["results"]["switch1"]["ok"] is False
            assert "cwd" in bad_cwd["results"]["switch1"]["error"]

            bad_sudo = await tools.cluster_exec("switch1", "display version", sudo=True)
            assert bad_sudo["results"]["switch1"]["ok"] is False
            assert "sudo" in bad_sudo["results"]["switch1"]["error"]

            # All file/system/service tools return friendly errors and send ZERO commands to switch!
            local_dummy = tmp_path / "dummy.txt"
            local_dummy.write_text("x", encoding="utf-8")

            for envelope in (
                await tools.cluster_read_file("switch1", "/etc/hosts"),
                await tools.cluster_write_file("switch1", "/tmp/a", "x"),
                await tools.cluster_edit_file("switch1", "/tmp/a", "x", "y"),
                await tools.cluster_list_dir("switch1", "/tmp"),
                await tools.cluster_glob("switch1", "*.cfg", "/"),
                await tools.cluster_upload("switch1", str(local_dummy), "/tmp/d"),
                await tools.cluster_download("switch1", "/tmp/d", str(tmp_path / "out")),
                await tools.cluster_system_info("switch1"),
                await tools.cluster_service("switch1", "sshd", "status"),
            ):
                assert envelope["results"]["switch1"]["ok"] is False
                assert "not supported" in envelope["results"]["switch1"]["error"].lower()

            # Zero extra commands were sent to the network switch!
            assert len(srv.received_commands) == cmds_before

            # Native stateful session preserves switch views: <CoreSwitch> -> [CoreSwitch] -> [CoreSwitch-GE0/0/1]
            opened = await tools.cluster_session_open("switch1")
            assert opened["results"]["switch1"]["ok"] is True
            assert opened["results"]["switch1"]["backend"] == "native"
            sid = opened["results"]["switch1"]["session_id"]

            r1 = await tools.cluster_session_exec(sid, "system-view")
            assert r1["results"]["switch1"]["ok"] is True
            assert "Enter system view" in r1["results"]["switch1"]["output"]

            r2 = await tools.cluster_session_exec(sid, "interface GE0/0/1")
            assert r2["results"]["switch1"]["ok"] is True

            r3 = await tools.cluster_session_exec(sid, "display this")
            assert r3["results"]["switch1"]["ok"] is True
            assert "description uplink-core" in r3["results"]["switch1"]["output"]

            # Interrupt streaming ping in session
            ping_timeout = await tools.cluster_session_exec(sid, "ping -c 100 10.0.0.1", timeout=1)
            assert ping_timeout["results"]["switch1"]["ok"] is False
            buf_read = await tools.cluster_session_read(sid, lines=20)
            assert "Reply from 10.0.0.1" in buf_read["results"]["switch1"]["output"]
            intr = await tools.cluster_session_interrupt(sid)
            assert intr["results"]["switch1"]["ok"] is True
            await asyncio.sleep(0.1)

            listed = await tools.cluster_session_list()
            assert any(
                item["session_id"] == sid and item["node"] == "switch1"
                for item in listed["results"]["sessions"]["sessions"]
            )

            closed = await tools.cluster_session_close(sid)
            assert closed["results"]["switch1"]["closed"] is True
        finally:
            await tools.aclose()
    finally:
        await srv.close()


# ---------------------------------------------------------------------------
# 6. End-to-End SSH Jump Host -> Telnet Target (POSIX + CLI)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ssh_jump_host_to_telnet_posix_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bastion_home = tmp_path / "bastion_home"
    posix_home = tmp_path / "tunneled_posix_home"

    ssh_srv, ssh_port, ssh_pub, _ = await _start_local_ssh_server(
        bastion_home, user="jump", password="jumppass", allow_forwarding=True
    )
    posix_srv = MockPosixTelnetServer(
        posix_home, user="dev", password="devpass", require_auth=True
    )
    cli_srv = MockCliTelnetServer(user="net", password="netpass")

    posix_port = await posix_srv.start()
    cli_port = await cli_srv.start()

    try:
        client_home = tmp_path / "client_home"
        ssh_dir = client_home / ".ssh"
        ssh_dir.mkdir(parents=True, exist_ok=True)
        (ssh_dir / "known_hosts").write_text(
            f"[127.0.0.1]:{ssh_port} {ssh_pub}\n", encoding="utf-8"
        )
        monkeypatch.setenv("HOME", str(client_home))

        cfg_path = write_yaml(
            tmp_path,
            f"""
nodes:
  bastion:
    host: 127.0.0.1
    port: {ssh_port}
    user: jump
    password: jumppass
  inner-linux:
    protocol: telnet
    host: 127.0.0.1
    port: {posix_port}
    user: dev
    password: devpass
    jump_host: bastion
  inner-switch:
    protocol: telnet
    host: 127.0.0.1
    port: {cli_port}
    user: net
    password: netpass
    jump_host: bastion
""",
        )
        cfg = load_config(cfg_path)
        tools = TaprootTools(cfg)
        try:
            # POSIX Telnet via SSH tunnel: exec + write/read file
            res = await tools.cluster_exec("inner-linux", "printf tunneled-posix")
            assert res["results"]["inner-linux"]["ok"] is True
            assert res["results"]["inner-linux"]["stdout"] == "tunneled-posix"

            w = await tools.cluster_write_file("inner-linux", "hello.txt", "via-ssh-tunnel\n")
            assert w["results"]["inner-linux"]["ok"] is True
            r = await tools.cluster_read_file("inner-linux", "hello.txt")
            assert r["results"]["inner-linux"]["content"] == "via-ssh-tunnel\n"

            # CLI Telnet via SSH tunnel: exec + stateful native session
            ver = await tools.cluster_exec("inner-switch", "display version")
            assert ver["results"]["inner-switch"]["ok"] is True
            assert "Version 8.180" in ver["results"]["inner-switch"]["stdout"]

            opened = await tools.cluster_session_open("inner-switch")
            assert opened["results"]["inner-switch"]["ok"] is True
            sid = opened["results"]["inner-switch"]["session_id"]
            await tools.cluster_session_exec(sid, "system-view")
            s_out = await tools.cluster_session_exec(sid, "display this")
            assert "sysname CoreSwitch" in s_out["results"]["inner-switch"]["output"]
            await tools.cluster_session_close(sid)

            # Reverse dependency cascade: discarding bastion closes both tunneled Telnet nodes!
            assert "inner-linux" in tools.pool._dependents.get("bastion", set())
            assert "inner-switch" in tools.pool._dependents.get("bastion", set())
            await tools.pool._discard("bastion")
            assert "bastion" not in tools.pool._transports
            assert "inner-linux" not in tools.pool._transports
            assert "inner-switch" not in tools.pool._transports
        finally:
            await tools.aclose()

        # `taproot-mcp check` succeeds across SSH bastion + both tunneled Telnet targets
        rc = await _check(str(cfg_path), 10.0)
        out = capsys.readouterr().out
        assert rc == 0, out
        assert "bastion: ok" in out
        assert "inner-linux: ok" in out
        assert "inner-switch: ok" in out
    finally:
        await cli_srv.close()
        await posix_srv.close()
        ssh_srv.close()
        await ssh_srv.wait_closed()
