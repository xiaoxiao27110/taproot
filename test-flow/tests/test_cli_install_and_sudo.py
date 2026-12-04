from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys

import pytest

from taproot_mcp import __version__
from taproot_mcp.__main__ import main
from taproot_mcp.config import ClusterConfig, NodeConfig, load_config
from taproot_mcp.ide_install import (
    DEFAULT_MCP_URL,
    default_config_path,
    install_mcp_config,
    strip_jsonc,
)
from taproot_mcp.server import TaprootTools


# ---------------------------------------------------------------------------
# 1. CLI --version / -V
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("flag", ["--version", "-V"])
def test_cli_version_flag_outputs_version_and_exits_zero(flag: str, capsys) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main([flag])
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == f"taproot-mcp {__version__}"
    assert captured.err == ""


@pytest.mark.parametrize("flag", ["--version", "-V"])
def test_cli_version_flag_subprocess(flag: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "taproot_mcp", flag],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == f"taproot-mcp {__version__}"


# ---------------------------------------------------------------------------
# 2. _sudo_command password fallback priority
# ---------------------------------------------------------------------------


def _make_tools_with_nodes(nodes: dict[str, NodeConfig]) -> TaprootTools:
    return TaprootTools(ClusterConfig(nodes=nodes))


def test_sudo_command_password_priority_chain() -> None:
    tools = _make_tools_with_nodes(
        {
            "all-set": NodeConfig(
                name="all-set",
                host="10.0.0.1",
                user="ops",
                password="login-pw",
                sudo_password="sudo-pw",
            ),
            "login-only": NodeConfig(
                name="login-only",
                host="10.0.0.2",
                user="ops",
                password="login-pw",
                sudo_password=None,
            ),
            "no-pw": NodeConfig(
                name="no-pw",
                host="10.0.0.3",
                user="ops",
                password=None,
                sudo_password=None,
            ),
        }
    )

    # 1. Explicit sudo_password parameter wins over node.sudo_password and node.password.
    cmd, stdin = tools._sudo_command("all-set", "id", "param-pw")
    assert cmd == "sudo -S -p '' sh -c id"
    assert stdin == "param-pw\n"

    # 2. node.sudo_password wins over node.password when parameter is None or empty.
    _, stdin = tools._sudo_command("all-set", "id", None)
    assert stdin == "sudo-pw\n"
    _, stdin = tools._sudo_command("all-set", "id", "")
    assert stdin == "sudo-pw\n"

    # 3. node.password is used as fallback when sudo_password is not configured.
    _, stdin = tools._sudo_command("login-only", "id", None)
    assert stdin == "login-pw\n"

    # 4. Neither configured -> None stdin (passwordless sudo).
    _, stdin = tools._sudo_command("no-pw", "id", None)
    assert stdin is None


def test_config_preserves_legacy_sudo_password_and_login_password(tmp_path: Path) -> None:
    cfg_path = tmp_path / "nodes.yaml"
    cfg_path.write_text(
        """
nodes:
  legacy:
    host: 127.0.0.1
    user: admin
    password: login-secret
    sudo_password: sudo-secret
  fallback:
    host: 127.0.0.2
    user: admin
    password: login-only-secret
""",
        encoding="utf-8",
    )
    config = load_config(cfg_path)
    tools = TaprootTools(config)

    assert tools._sudo_command("legacy", "whoami", None)[1] == "sudo-secret\n"
    assert tools._sudo_command("fallback", "whoami", None)[1] == "login-only-secret\n"


# ---------------------------------------------------------------------------
# 3. Default path resolution across platforms and env vars
# ---------------------------------------------------------------------------


def test_default_config_paths_all_ides_and_platforms(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()

    # vscode: Linux, macOS, Windows with APPDATA, Windows fallback
    assert (
        default_config_path("vscode", home=home, env={}, platform="linux")
        == home / ".config" / "Code" / "User" / "mcp.json"
    )
    assert (
        default_config_path("vscode", home=home, env={}, platform="darwin")
        == home / "Library" / "Application Support" / "Code" / "User" / "mcp.json"
    )
    assert (
        default_config_path(
            "vscode", home=home, env={"APPDATA": str(tmp_path / "roaming")}, platform="win32"
        )
        == tmp_path / "roaming" / "Code" / "User" / "mcp.json"
    )
    assert (
        default_config_path("vscode", home=home, env={}, platform="win32")
        == home / "AppData" / "Roaming" / "Code" / "User" / "mcp.json"
    )

    # opencode: default and XDG_CONFIG_HOME
    assert (
        default_config_path("opencode", home=home, env={}, platform="linux")
        == home / ".config" / "opencode" / "opencode.json"
    )
    assert (
        default_config_path(
            "opencode",
            home=home,
            env={"XDG_CONFIG_HOME": str(tmp_path / "xdg")},
            platform="linux",
        )
        == tmp_path / "xdg" / "opencode" / "opencode.json"
    )

    # codex: default and CODEX_HOME
    assert (
        default_config_path("codex", home=home, env={}, platform="linux")
        == home / ".codex" / "config.toml"
    )
    assert (
        default_config_path(
            "codex",
            home=home,
            env={"CODEX_HOME": str(tmp_path / "custom-codex")},
            platform="linux",
        )
        == tmp_path / "custom-codex" / "config.toml"
    )

    # cursor
    assert (
        default_config_path("cursor", home=home, env={}, platform="linux")
        == home / ".cursor" / "mcp.json"
    )

    # qoder: default ~/.qoder, fallback ~/.config/qoder when ~/.qoder absent
    assert (
        default_config_path("qoder", home=home, env={}, platform="linux")
        == home / ".qoder" / "mcp.json"
    )
    (home / ".config" / "qoder").mkdir(parents=True)
    assert (
        default_config_path("qoder", home=home, env={}, platform="linux")
        == home / ".config" / "qoder" / "mcp.json"
    )
    (home / ".qoder").mkdir()
    assert (
        default_config_path("qoder", home=home, env={}, platform="linux")
        == home / ".qoder" / "mcp.json"
    )


# ---------------------------------------------------------------------------
# 4. JSONC stripping & IDE install (create, merge, idempotency, backup, dry-run)
# ---------------------------------------------------------------------------


def test_strip_jsonc_preserves_urls_and_removes_comments_and_trailing_commas() -> None:
    raw = """\ufeff{
  // Top-level comment with http://ignored.example
  "url": "http://127.0.0.1:8765/mcp", // inline comment
  "note": "keep /* block */ and // slashes and \\"quotes\\" and , ]",
  /* Multi-line
     block comment */
  "items": [1, 2, /* trailing */ ],
}"""
    parsed = json.loads(strip_jsonc(raw))
    assert parsed == {
        "url": "http://127.0.0.1:8765/mcp",
        "note": 'keep /* block */ and // slashes and "quotes" and , ]',
        "items": [1, 2],
    }


def test_install_all_five_ides_fresh_create_and_idempotent(tmp_path: Path) -> None:
    url = "http://127.0.0.1:9999/mcp"

    # vscode
    vscode_path = tmp_path / "vscode" / "mcp.json"
    r1 = install_mcp_config(ide="vscode", url=url, config_path=vscode_path)
    assert r1[0].status == "created"
    assert json.loads(vscode_path.read_text(encoding="utf-8")) == {
        "servers": {"taproot": {"type": "http", "url": url}}
    }
    r2 = install_mcp_config(ide="vscode", url=url, config_path=vscode_path)
    assert r2[0].status == "unchanged"
    assert r2[0].backup_path is None

    # opencode
    opencode_path = tmp_path / "opencode" / "opencode.json"
    r1 = install_mcp_config(ide="opencode", url=url, config_path=opencode_path)
    assert r1[0].status == "created"
    assert json.loads(opencode_path.read_text(encoding="utf-8")) == {
        "mcp": {
            "taproot": {
                "type": "remote",
                "url": url,
                "enabled": True,
                "oauth": False,
                "timeout": 10000,
            }
        }
    }
    r2 = install_mcp_config(ide="opencode", url=url, config_path=opencode_path)
    assert r2[0].status == "unchanged"

    # codex
    codex_path = tmp_path / "codex" / "config.toml"
    r1 = install_mcp_config(ide="codex", url=url, config_path=codex_path)
    assert r1[0].status == "created"
    assert codex_path.read_text(encoding="utf-8") == f'[mcp_servers.taproot]\nurl = "{url}"\n'
    r2 = install_mcp_config(ide="codex", url=url, config_path=codex_path)
    assert r2[0].status == "unchanged"

    # cursor
    cursor_path = tmp_path / "cursor" / "mcp.json"
    r1 = install_mcp_config(ide="cursor", url=url, config_path=cursor_path)
    assert r1[0].status == "created"
    assert json.loads(cursor_path.read_text(encoding="utf-8")) == {
        "mcpServers": {"taproot": {"url": url}}
    }
    assert install_mcp_config(ide="cursor", url=url, config_path=cursor_path)[0].status == "unchanged"

    # qoder
    qoder_path = tmp_path / "qoder" / "mcp.json"
    r1 = install_mcp_config(ide="qoder", url=url, config_path=qoder_path)
    assert r1[0].status == "created"
    assert json.loads(qoder_path.read_text(encoding="utf-8")) == {
        "mcpServers": {"taproot": {"url": url}}
    }
    assert install_mcp_config(ide="qoder", url=url, config_path=qoder_path)[0].status == "unchanged"


def test_install_jsonc_merge_and_backup_on_url_change(tmp_path: Path) -> None:
    opencode_path = tmp_path / "opencode.json"
    original = """{
  // Keep user settings and other MCP servers
  "$schema": "https://opencode.ai/config.json",
  "model": "glm-5",
  "mcp": {
    "wiki": {
      "type": "remote",
      "url": "http://10.0.0.2:8080/mcp", // keep http:// intact
    },
  },
}
"""
    opencode_path.write_text(original, encoding="utf-8")

    # First merge adds taproot and creates timestamped backup.
    res = install_mcp_config(ide="opencode", config_path=opencode_path)
    assert len(res) == 1
    assert res[0].status == "updated"
    assert res[0].backup_path is not None
    assert res[0].backup_path.parent == tmp_path
    assert re.fullmatch(r"opencode\.json\.bak\.\d{8}-\d{6}", res[0].backup_path.name)
    assert res[0].backup_path.read_text(encoding="utf-8") == original

    merged = json.loads(opencode_path.read_text(encoding="utf-8"))
    assert merged["$schema"] == "https://opencode.ai/config.json"
    assert merged["model"] == "glm-5"
    assert merged["mcp"]["wiki"]["url"] == "http://10.0.0.2:8080/mcp"
    assert merged["mcp"]["taproot"] == {
        "type": "remote",
        "url": DEFAULT_MCP_URL,
        "enabled": True,
        "oauth": False,
        "timeout": 10000,
    }

    # Re-running with same URL is unchanged and creates no extra backup.
    backups_before = list(tmp_path.glob("opencode.json.bak.*"))
    res_same = install_mcp_config(ide="opencode", config_path=opencode_path)
    assert res_same[0].status == "unchanged"
    assert res_same[0].backup_path is None
    assert list(tmp_path.glob("opencode.json.bak.*")) == backups_before

    # Changing URL updates entry and creates a second backup without overwriting the first.
    res_new = install_mcp_config(
        ide="opencode",
        url="http://127.0.0.1:18765/mcp",
        config_path=opencode_path,
    )
    assert res_new[0].status == "updated"
    assert res_new[0].backup_path is not None
    assert len(list(tmp_path.glob("opencode.json.bak.*"))) == 2
    updated = json.loads(opencode_path.read_text(encoding="utf-8"))
    assert updated["mcp"]["taproot"]["url"] == "http://127.0.0.1:18765/mcp"


def test_install_codex_toml_preserves_comments_sections_and_custom_keys(tmp_path: Path) -> None:
    codex_path = tmp_path / "config.toml"
    original = (
        "# Global Codex config\n"
        'model = "glm-5.3"\n'
        "\n"
        "[model_providers.internal]\n"
        'base_url = "http://10.6.6.6:3000/v1"\n'
        "\n"
        "[mcp_servers.other]\n"
        'url = "http://10.0.0.9:8000/mcp"\n'
    )
    codex_path.write_text(original, encoding="utf-8")

    # Append new section with blank line separator.
    res1 = install_mcp_config(ide="codex", config_path=codex_path)
    assert res1[0].status == "updated"
    assert res1[0].backup_path is not None
    after_append = codex_path.read_text(encoding="utf-8")
    assert after_append == (
        original
        + "\n"
        + f'[mcp_servers.taproot]\nurl = "{DEFAULT_MCP_URL}"\n'
    )

    # Idempotent re-run does not modify or create another backup.
    res2 = install_mcp_config(ide="codex", config_path=codex_path)
    assert res2[0].status == "unchanged"
    assert res2[0].backup_path is None

    # Existing quoted section [mcp_servers."foo-bar"] without url: prepend url & keep custom keys.
    quoted_path = tmp_path / "quoted.toml"
    quoted_original = (
        "# Header comment\n"
        '[mcp_servers."foo-bar"]  # custom server\n'
        "enabled = true\n"
        "startup_timeout_sec = 30\n"
        "\n"
        '[mcp_servers."foo-bar".http_headers]\n'
        'X-Env = "prod"\n'
    )
    quoted_path.write_text(quoted_original, encoding="utf-8")
    res_q1 = install_mcp_config(
        ide="codex",
        name="foo-bar",
        url="http://127.0.0.1:8765/mcp",
        config_path=quoted_path,
    )
    assert res_q1[0].status == "updated"
    text_q1 = quoted_path.read_text(encoding="utf-8")
    assert text_q1 == (
        "# Header comment\n"
        '[mcp_servers."foo-bar"]  # custom server\n'
        'url = "http://127.0.0.1:8765/mcp"\n'
        "enabled = true\n"
        "startup_timeout_sec = 30\n"
        "\n"
        '[mcp_servers."foo-bar".http_headers]\n'
        'X-Env = "prod"\n'
    )

    # Updating url in-place preserves inline comment and other keys.
    with_inline = text_q1.replace(
        'url = "http://127.0.0.1:8765/mcp"\n',
        'url = "http://127.0.0.1:8765/mcp"  # keep inline comment\n',
    )
    quoted_path.write_text(with_inline, encoding="utf-8")
    res_q2 = install_mcp_config(
        ide="codex",
        name="foo-bar",
        url="http://127.0.0.1:9000/mcp",
        config_path=quoted_path,
    )
    assert res_q2[0].status == "updated"
    text_q2 = quoted_path.read_text(encoding="utf-8")
    assert 'url = "http://127.0.0.1:9000/mcp"  # keep inline comment\n' in text_q2
    assert "enabled = true\n" in text_q2
    assert "startup_timeout_sec = 30\n" in text_q2
    assert '[mcp_servers."foo-bar".http_headers]\nX-Env = "prod"\n' in text_q2

    # Same URL again -> unchanged.
    res_q3 = install_mcp_config(
        ide="codex",
        name="foo-bar",
        url="http://127.0.0.1:9000/mcp",
        config_path=quoted_path,
    )
    assert res_q3[0].status == "unchanged"


def test_install_dry_run_does_not_write_to_disk(tmp_path: Path, capsys) -> None:
    target = tmp_path / "nonexistent" / "mcp.json"
    code = main(
        [
            "install",
            "--ide",
            "vscode",
            "--config-path",
            str(target),
            "--dry-run",
        ]
    )
    assert code == 0
    assert not target.exists()
    assert not target.parent.exists()
    out = capsys.readouterr().out
    assert "vscode" in out
    assert "dry-run" in out
    assert str(target) in out
    assert DEFAULT_MCP_URL in out


def test_install_ide_all_updates_only_detected_ides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")

    # 1. No IDE directories exist -> print guidance, do not create any directory.
    assert main(["install", "--ide", "all"]) == 0
    out_empty = capsys.readouterr().out
    assert "--ide" in out_empty
    assert list(fake_home.iterdir()) == []

    # 2. Only opencode and codex directories exist -> only those two are configured.
    (fake_home / ".config" / "opencode").mkdir(parents=True)
    (fake_home / ".codex").mkdir(parents=True)

    assert main(["install", "--ide", "all", "--url", "http://127.0.0.1:8765/mcp"]) == 0
    out = capsys.readouterr().out
    assert "opencode: created" in out
    assert "codex: created" in out
    assert "vscode" not in out
    assert "cursor" not in out
    assert "qoder" not in out

    assert (fake_home / ".config" / "opencode" / "opencode.json").is_file()
    assert (fake_home / ".codex" / "config.toml").is_file()
    assert not (fake_home / ".config" / "Code").exists()
    assert not (fake_home / ".cursor").exists()
    assert not (fake_home / ".qoder").exists()


def test_install_rejects_invalid_arguments_and_corrupt_files(tmp_path: Path, capsys) -> None:
    # --config-path with --ide all -> exit 2
    code = main(["install", "--ide", "all", "--config-path", str(tmp_path / "x.json")])
    assert code == 2
    assert "--config-path" in capsys.readouterr().err

    # Invalid URL -> exit 2
    code = main(["install", "--ide", "cursor", "--url", "not-a-url", "--config-path", str(tmp_path / "c.json")])
    assert code == 2
    assert "URL" in capsys.readouterr().err

    # Empty server name -> exit 2
    code = main(["install", "--ide", "cursor", "--name", "   ", "--config-path", str(tmp_path / "c.json")])
    assert code == 2
    assert "name" in capsys.readouterr().err

    # Target path is a directory -> exit 2
    dir_path = tmp_path / "a-dir"
    dir_path.mkdir()
    code = main(["install", "--ide", "vscode", "--config-path", str(dir_path)])
    assert code == 2
    assert "directory" in capsys.readouterr().err

    # Malformed JSON -> exit 2
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{broken", encoding="utf-8")
    code = main(["install", "--ide", "vscode", "--config-path", str(bad_json)])
    assert code == 2
    assert "parse JSON" in capsys.readouterr().err

    # Non-dict section -> exit 2
    wrong_shape = tmp_path / "wrong.json"
    wrong_shape.write_text('{"servers": []}', encoding="utf-8")
    code = main(["install", "--ide", "vscode", "--config-path", str(wrong_shape)])
    assert code == 2
    assert "servers" in capsys.readouterr().err
