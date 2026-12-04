"""Tests for multi-protocol config, jump-host topology validation, and real AsyncSSH multi-hop."""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
from typing import Any

import asyncssh
import pytest

from taproot_mcp.__main__ import _check, main
from taproot_mcp.config import ClusterConfig, ConfigError, NodeConfig, load_config
from taproot_mcp.server import TaprootTools
from taproot_mcp.ssh_pool import SSHPool
from taproot_mcp.transport.pool import TransportPool


def write_yaml(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "nodes.yaml"
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. Config parsing & topology validation tests
# ---------------------------------------------------------------------------


def test_config_protocol_defaults_port_and_key_rules(tmp_path: Path) -> None:
    key = tmp_path / "id_ed25519"
    key.write_text("dummy", encoding="utf-8")
    cfg_path = write_yaml(
        tmp_path,
        f"""
defaults:
  user: ops
  port: 22
  key: {key}
  jump_host: bastion
nodes:
  bastion:
    host: 10.0.0.1
    jump_host: ""
    tags: [bastion]
  app-ssh:
    host: 10.0.0.10
    tags: [app]
  sw-default-port:
    protocol: TELNET
    host: 10.0.0.254
    password: secret
    tags: [net]
  sw-custom-port:
    protocol: telnet
    host: 10.0.0.253
    port: 2323
    jump_host: null
    prompt_regex: "<[^>]+>$"
""",
    )

    cfg = load_config(cfg_path)

    assert cfg.nodes["bastion"].protocol == "ssh"
    assert cfg.nodes["bastion"].port == 22
    assert cfg.nodes["bastion"].jump_host is None
    assert cfg.nodes["bastion"].key == key

    assert cfg.nodes["app-ssh"].protocol == "ssh"
    assert cfg.nodes["app-ssh"].port == 22
    assert cfg.nodes["app-ssh"].jump_host == "bastion"
    assert cfg.nodes["app-ssh"].key == key

    # Telnet defaults to port 23 even when defaults.port is 22, and ignores defaults.key.
    assert cfg.nodes["sw-default-port"].protocol == "telnet"
    assert cfg.nodes["sw-default-port"].port == 23
    assert cfg.nodes["sw-default-port"].key is None
    assert cfg.nodes["sw-default-port"].jump_host == "bastion"

    assert cfg.nodes["sw-custom-port"].protocol == "telnet"
    assert cfg.nodes["sw-custom-port"].port == 2323
    assert cfg.nodes["sw-custom-port"].key is None
    assert cfg.nodes["sw-custom-port"].jump_host is None
    assert cfg.nodes["sw-custom-port"].prompt_regex == "<[^>]+>$"


def test_telnet_ignores_missing_defaults_key(tmp_path: Path) -> None:
    cfg_path = write_yaml(
        tmp_path,
        """
defaults:
  key: /tmp/definitely-missing-ssh-key-for-telnet-test
  port: 22
nodes:
  sw1:
    protocol: telnet
    host: 10.0.0.2
""",
    )
    cfg = load_config(cfg_path)
    assert cfg.nodes["sw1"].protocol == "telnet"
    assert cfg.nodes["sw1"].port == 23
    assert cfg.nodes["sw1"].key is None


def test_config_rejects_invalid_protocol_and_regex(tmp_path: Path) -> None:
    bad_proto = write_yaml(
        tmp_path,
        """
nodes:
  n1:
    protocol: rdp
    host: 10.0.0.1
""",
    )
    with pytest.raises(ConfigError, match="protocol must be 'ssh' or 'telnet'"):
        load_config(bad_proto)

    bad_regex = write_yaml(
        tmp_path,
        """
nodes:
  n1:
    protocol: telnet
    host: 10.0.0.1
    prompt_regex: "[unclosed"
""",
    )
    with pytest.raises(ConfigError, match="prompt_regex is invalid"):
        load_config(bad_regex)


def test_topology_rejects_unknown_self_telnet_and_cycles(tmp_path: Path) -> None:
    # Unknown jump_host
    p1 = write_yaml(
        tmp_path,
        """
nodes:
  target:
    host: 10.0.0.2
    jump_host: missing-bastion
""",
    )
    with pytest.raises(ConfigError, match="unknown jump_host: missing-bastion"):
        load_config(p1)

    # Self-reference
    p2 = write_yaml(
        tmp_path,
        """
nodes:
  self-hop:
    host: 10.0.0.2
    jump_host: self-hop
""",
    )
    with pytest.raises(ConfigError, match="cannot use itself as jump_host"):
        load_config(p2)

    # Telnet node used as jump_host
    p3 = write_yaml(
        tmp_path,
        """
nodes:
  sw:
    protocol: telnet
    host: 10.0.0.1
  target:
    host: 10.0.0.2
    jump_host: sw
""",
    )
    with pytest.raises(ConfigError, match="only 'ssh' nodes can be jump_host"):
        load_config(p3)

    # 2-node cycle
    p4 = write_yaml(
        tmp_path,
        """
nodes:
  a:
    host: 10.0.0.1
    jump_host: b
  b:
    host: 10.0.0.2
    jump_host: a
""",
    )
    with pytest.raises(ConfigError, match=r"cycle detected: a -> b -> a"):
        load_config(p4)

    # 3-node cycle
    p5 = write_yaml(
        tmp_path,
        """
nodes:
  a:
    host: 10.0.0.1
    jump_host: b
  b:
    host: 10.0.0.2
    jump_host: c
  c:
    host: 10.0.0.3
    jump_host: a
""",
    )
    with pytest.raises(ConfigError, match=r"cycle detected: a -> b -> c -> a"):
        load_config(p5)


@pytest.mark.asyncio
async def test_cluster_nodes_includes_protocol_and_jump_host() -> None:
    cfg = ClusterConfig(
        nodes={
            "bastion": NodeConfig(name="bastion", host="10.0.0.1", user="ops"),
            "sw": NodeConfig(
                name="sw",
                host="10.0.0.2",
                protocol="telnet",
                port=23,
                jump_host="bastion",
                tags=["net"],
            ),
        }
    )
    tools = TaprootTools(cfg)
    inv = await tools.cluster_nodes()
    by_name = {item["name"]: item for item in inv["nodes"]}
    assert by_name["bastion"]["protocol"] == "ssh"
    assert by_name["bastion"]["jump_host"] is None
    assert by_name["sw"]["protocol"] == "telnet"
    assert by_name["sw"]["jump_host"] == "bastion"
    assert isinstance(tools.pool, TransportPool)
    assert issubclass(SSHPool, TransportPool)


# ---------------------------------------------------------------------------
# 2. Real local AsyncSSH multi-hop server helper & integration tests
# ---------------------------------------------------------------------------


class LocalTestSSHServer(asyncssh.SSHServer):
    """In-process AsyncSSH server supporting shell exec, SFTP, and TCP forwarding."""

    def __init__(
        self,
        *,
        expected_user: str,
        expected_password: str,
        allow_forwarding: bool,
        conn_tracker: list[asyncssh.SSHServerConnection],
    ) -> None:
        self._expected_user = expected_user
        self._expected_password = expected_password
        self._allow_forwarding = allow_forwarding
        self._conn_tracker = conn_tracker

    def connection_made(self, conn: asyncssh.SSHServerConnection) -> None:
        self._conn_tracker.append(conn)

    def begin_auth(self, username: str) -> bool:
        return True

    def password_auth_supported(self) -> bool:
        return True

    def validate_password(self, username: str, password: str) -> bool:
        return username == self._expected_user and password == self._expected_password

    def connection_requested(
        self, dest_host: str, dest_port: int, orig_host: str, orig_port: int
    ) -> bool:
        return self._allow_forwarding


async def _start_local_ssh_server(
    home_dir: Path,
    *,
    user: str,
    password: str,
    allow_forwarding: bool = True,
) -> tuple[asyncssh.SSHAcceptor, int, str, list[asyncssh.SSHServerConnection]]:
    """Start an in-process AsyncSSH server with isolated HOME and SFTP."""

    host_key = asyncssh.generate_private_key("ssh-ed25519")
    conns: list[asyncssh.SSHServerConnection] = []
    home_dir.mkdir(parents=True, exist_ok=True)

    async def handle_process(process: asyncssh.SSHServerProcess[str]) -> None:
        command = process.command
        if not command:
            process.exit(0)
            return
        env = dict(os.environ)
        env["HOME"] = str(home_dir)
        proc = await asyncio.create_subprocess_shell(
            command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(home_dir),
            env=env,
        )
        stdin_data: bytes | None = None
        if not process.stdin.at_eof():
            try:
                raw = await asyncio.wait_for(process.stdin.read(), timeout=0.2)
                if raw:
                    stdin_data = raw.encode("utf-8") if isinstance(raw, str) else raw
            except asyncio.TimeoutError:
                stdin_data = None
        stdout, stderr = await proc.communicate(input=stdin_data)
        if stdout:
            process.stdout.write(stdout.decode("utf-8", errors="replace"))
        if stderr:
            process.stderr.write(stderr.decode("utf-8", errors="replace"))
        process.exit(proc.returncode or 0)

    class IsolatedSFTPServer(asyncssh.SFTPServer):
        def __init__(self, chan: asyncssh.SSHServerChannel[bytes]) -> None:
            super().__init__(chan, chroot=None)

    server = await asyncssh.create_server(
        lambda: LocalTestSSHServer(
            expected_user=user,
            expected_password=password,
            allow_forwarding=allow_forwarding,
            conn_tracker=conns,
        ),
        "127.0.0.1",
        0,
        server_host_keys=[host_key],
        process_factory=handle_process,
        sftp_factory=IsolatedSFTPServer,
    )
    port = server.get_port()
    pub = host_key.export_public_key().decode("ascii").strip()
    return server, port, pub, conns


@pytest.mark.asyncio
async def test_multihop_ssh_exec_sftp_check_and_cascade_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    b1_home = tmp_path / "b1_home"
    b2_home = tmp_path / "b2_home"
    tgt_home = tmp_path / "tgt_home"

    srv1, port1, pub1, conns1 = await _start_local_ssh_server(
        b1_home, user="u1", password="p1", allow_forwarding=True
    )
    srv2, port2, pub2, conns2 = await _start_local_ssh_server(
        b2_home, user="u2", password="p2", allow_forwarding=True
    )
    srv3, port3, pub3, conns3 = await _start_local_ssh_server(
        tgt_home, user="u3", password="p3", allow_forwarding=False
    )

    try:
        # Configure temporary HOME with real known_hosts entries for all 3 ephemeral servers.
        client_home = tmp_path / "client_home"
        ssh_dir = client_home / ".ssh"
        ssh_dir.mkdir(parents=True, exist_ok=True)
        (ssh_dir / "known_hosts").write_text(
            f"[127.0.0.1]:{port1} {pub1}\n"
            f"[127.0.0.1]:{port2} {pub2}\n"
            f"[127.0.0.1]:{port3} {pub3}\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("HOME", str(client_home))

        cfg_path = write_yaml(
            tmp_path,
            f"""
nodes:
  bastion1:
    host: 127.0.0.1
    port: {port1}
    user: u1
    password: p1
  bastion2:
    host: 127.0.0.1
    port: {port2}
    user: u2
    password: p2
    jump_host: bastion1
  target:
    host: 127.0.0.1
    port: {port3}
    user: u3
    password: p3
    jump_host: bastion2
""",
        )
        cfg = load_config(cfg_path)
        tools = TaprootTools(cfg)
        try:
            # 1. Concurrent cold connects to target should only establish 1 connection per hop.
            results = await asyncio.gather(
                *(tools.cluster_exec("target", f"printf hop-{i}") for i in range(4))
            )
            for idx, res in enumerate(results):
                assert res["summary"] == {"success": 1, "failed": 0, "total": 1}
                assert res["results"]["target"]["stdout"] == f"hop-{idx}"
                assert res["results"]["target"]["exit_code"] == 0
            assert len(conns1) == 1
            assert len(conns2) == 1
            assert len(conns3) == 1

            # Verify reverse dependency tracking.
            assert "bastion2" in tools.pool._dependents.get("bastion1", set())
            assert "target" in tools.pool._dependents.get("bastion2", set())

            # 2. Full SFTP file operations through 2 jump hops.
            written = await tools.cluster_write_file("target", "demo/app.conf", "mode=v1\n")
            assert written["results"]["target"]["ok"] is True

            read_back = await tools.cluster_read_file("target", "demo/app.conf")
            assert read_back["results"]["target"]["content"] == "mode=v1\n"

            edited = await tools.cluster_edit_file("target", "demo/app.conf", "mode=v1", "mode=v2")
            assert edited["results"]["target"]["changed"] is True
            assert "/.taproot/backups/" in edited["results"]["target"]["backup_path"]

            listed = await tools.cluster_list_dir("target", "demo")
            assert any(e["name"] == "app.conf" for e in listed["results"]["target"]["entries"])

            globbed = await tools.cluster_glob("target", "*.conf", "demo")
            assert any(
                m["path"].endswith("/demo/app.conf")
                for m in globbed["results"]["target"]["matches"]
            )

            # Protected home path & outside-home risk policy still enforced via transport abstraction.
            denied = await tools.cluster_write_file("target", ".ssh/authorized_keys", "bad")
            assert denied["results"]["target"]["ok"] is False
            assert "protected home path" in denied["results"]["target"]["error"]

            outside = await tools.cluster_read_file("target", "/etc/passwd")
            assert outside["results"]["target"]["ok"] is True
            assert "outside_home" in outside["results"]["target"]["risk"]["reasons"]

            sysinfo = await tools.cluster_system_info("target")
            assert sysinfo["results"]["target"]["ok"] is True
            assert "hostname" in sysinfo["results"]["target"]

            local_up = tmp_path / "payload.txt"
            local_up.write_text("multihop-upload-body\n", encoding="utf-8")
            uploaded = await tools.cluster_upload("target", str(local_up), "demo/payload.txt")
            assert uploaded["results"]["target"]["ok"] is True

            dl_dest = tmp_path / "downloaded.txt"
            downloaded = await tools.cluster_download("target", "demo/payload.txt", str(dl_dest))
            assert downloaded["results"]["target"]["ok"] is True
            assert hashlib.sha256(dl_dest.read_bytes()).hexdigest() == hashlib.sha256(
                local_up.read_bytes()
            ).hexdigest()

            # 3. Cascade discard: dropping bastion1 must close bastion2 and target too.
            await tools.pool._discard("bastion1")
            assert "bastion1" not in tools.pool._transports
            assert "bastion2" not in tools.pool._transports
            assert "target" not in tools.pool._transports

            # Reconnects cleanly after cascade discard.
            res_after = await tools.cluster_exec("target", "printf rebuilt")
            assert res_after["results"]["target"]["stdout"] == "rebuilt"
            assert len(conns1) == 2
            assert len(conns2) == 2
            assert len(conns3) == 2

            # 4. Simulate abrupt bastion1 server-side drop -> auto cascade reconnect on next exec!
            conns1[-1].close()
            await conns1[-1].wait_closed()
            # Give event loop a tick to observe EOF on tunnel sockets.
            await asyncio.sleep(0.05)

            recovered = await tools.cluster_exec("target", "printf recovered")
            assert recovered["results"]["target"]["ok"] is True
            assert recovered["results"]["target"]["stdout"] == "recovered"
            assert len(conns1) >= 3
            assert len(conns3) >= 3
        finally:
            await tools.aclose()

        # 5. CLI `_check` (`taproot-mcp check`) works end-to-end across all 3 hops!
        exit_code = await _check(str(cfg_path), 10.0)
        captured = capsys.readouterr().out
        assert exit_code == 0, captured
        assert "bastion1: ok" in captured
        assert "bastion2: ok" in captured
        assert "target: ok" in captured
    finally:
        srv3.close()
        srv2.close()
        srv1.close()
        await srv3.wait_closed()
        await srv2.wait_closed()
        await srv1.wait_closed()
