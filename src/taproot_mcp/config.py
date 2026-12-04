"""Configuration loading and validation for taproot-mcp."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml


ProtocolType = Literal["ssh", "telnet"]
VALID_PROTOCOLS: frozenset[str] = frozenset({"ssh", "telnet"})
DEFAULT_PORTS: dict[ProtocolType, int] = {"ssh": 22, "telnet": 23}


class ConfigError(ValueError):
    """Raised when nodes.yaml is missing or invalid."""


@dataclass(frozen=True)
class NodeConfig:
    """Effective connection configuration for one cluster node."""

    name: str
    host: str
    protocol: ProtocolType = "ssh"
    user: str | None = None
    port: int = 22
    key: Path | None = None
    password: str | None = None
    sudo_password: str | None = None
    jump_host: str | None = None
    tags: list[str] = field(default_factory=list)
    prompt_regex: str | None = None


@dataclass(frozen=True)
class ClusterConfig:
    """Validated cluster configuration."""

    nodes: dict[str, NodeConfig]
    path: Path | None = None


def default_config_path() -> Path:
    """Resolve the config path using the PRD-defined precedence."""

    env_path = os.environ.get("TAPROOT_CONFIG")
    if env_path:
        return Path(env_path).expanduser()

    cwd_path = Path.cwd() / "nodes.yaml"
    if cwd_path.exists():
        return cwd_path

    return Path("~/.config/taproot/nodes.yaml").expanduser()


def load_config(path: str | Path | None = None, *, allow_empty_nodes: bool = False) -> ClusterConfig:
    """Load and validate nodes.yaml, merging defaults into each node."""

    config_path = Path(path).expanduser() if path is not None else default_config_path()
    if not config_path.exists():
        raise ConfigError(f"config file does not exist: {config_path}")

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"failed to parse YAML config {config_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("config root must be a mapping")

    defaults = raw.get("defaults") or {}
    nodes_raw = raw.get("nodes")
    if not isinstance(defaults, dict):
        raise ConfigError("defaults must be a mapping")
    if nodes_raw is None and allow_empty_nodes:
        nodes_raw = {}
    if not isinstance(nodes_raw, dict):
        raise ConfigError("nodes must be a mapping")
    if not nodes_raw and not allow_empty_nodes:
        raise ConfigError("nodes must be a non-empty mapping")

    default_protocol = _parse_protocol(defaults.get("protocol"), "defaults")
    nodes: dict[str, NodeConfig] = {}
    for node_name, node_data in nodes_raw.items():
        if not isinstance(node_name, str) or not node_name:
            raise ConfigError("node names must be non-empty strings")
        if not isinstance(node_data, dict):
            raise ConfigError(f"node {node_name} must be a mapping")
        nodes[node_name] = _build_node(node_name, defaults, node_data, default_protocol)

    _validate_jump_topology(nodes)
    return ClusterConfig(nodes=nodes, path=config_path)


def _parse_protocol(raw: Any, context: str) -> ProtocolType:
    """Parse and normalize a protocol string, defaulting to 'ssh'."""

    if raw is None:
        return "ssh"
    if not isinstance(raw, str):
        raise ConfigError(f"{context} protocol must be 'ssh' or 'telnet'")
    normalized = raw.strip().lower()
    if normalized not in VALID_PROTOCOLS:
        raise ConfigError(f"{context} protocol must be 'ssh' or 'telnet', got {raw!r}")
    return normalized  # type: ignore[return-value]


def _build_node(
    name: str,
    defaults: dict[str, Any],
    node_data: dict[str, Any],
    default_protocol: ProtocolType,
) -> NodeConfig:
    """Build one NodeConfig by merging defaults with per-node overrides."""

    merged = {**defaults, **node_data}

    host = merged.get("host")
    if not isinstance(host, str) or not host:
        raise ConfigError(f"node {name} requires a non-empty host")

    if "protocol" in node_data and node_data["protocol"] is not None:
        protocol = _parse_protocol(node_data["protocol"], f"node {name}")
    else:
        protocol = default_protocol

    user = _optional_str(merged, "user", name)
    password = _optional_str(merged, "password", name)
    sudo_password = _optional_str(merged, "sudo_password", name)

    if "port" in node_data and node_data["port"] is not None:
        port_raw = node_data["port"]
    elif protocol == default_protocol and defaults.get("port") is not None:
        port_raw = defaults["port"]
    else:
        port_raw = DEFAULT_PORTS[protocol]

    if isinstance(port_raw, bool):
        raise ConfigError(f"node {name} port must be an integer")
    try:
        port = int(port_raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"node {name} port must be an integer") from exc
    if port <= 0 or port > 65535:
        raise ConfigError(f"node {name} port must be in 1..65535")

    key: Path | None = None
    if "key" in node_data:
        key_raw = node_data["key"]
    elif protocol == "telnet":
        # Ignore defaults.key for telnet nodes so global SSH keys do not fail validation.
        key_raw = None
    else:
        key_raw = defaults.get("key")

    if key_raw is not None:
        if not isinstance(key_raw, str) or not key_raw:
            raise ConfigError(f"node {name} key must be a non-empty string")
        key = Path(key_raw).expanduser()
        if not key.exists():
            raise ConfigError(f"node {name} key file does not exist: {key}")

    if "jump_host" in node_data:
        jump_raw = node_data["jump_host"]
    else:
        jump_raw = defaults.get("jump_host")

    jump_host: str | None
    if jump_raw is None:
        jump_host = None
    elif isinstance(jump_raw, str):
        stripped = jump_raw.strip()
        jump_host = stripped if stripped else None
    else:
        raise ConfigError(f"node {name} jump_host must be a string")

    prompt_regex = _optional_str(merged, "prompt_regex", name)
    if prompt_regex is not None:
        if prompt_regex == "":
            prompt_regex = None
        else:
            try:
                re.compile(prompt_regex)
            except re.error as exc:
                raise ConfigError(f"node {name} prompt_regex is invalid: {exc}") from exc

    tags_raw = merged.get("tags", [])
    if tags_raw is None:
        tags_raw = []
    if not isinstance(tags_raw, list) or not all(isinstance(tag, str) for tag in tags_raw):
        raise ConfigError(f"node {name} tags must be a list of strings")

    return NodeConfig(
        name=name,
        host=host,
        protocol=protocol,
        user=user,
        port=port,
        key=key,
        password=password,
        sudo_password=sudo_password,
        jump_host=jump_host,
        tags=list(tags_raw),
        prompt_regex=prompt_regex,
    )


def _validate_jump_topology(nodes: dict[str, NodeConfig]) -> None:
    """Validate jump_host references, protocol eligibility, and absence of cycles."""

    for node in nodes.values():
        if node.jump_host is None:
            continue
        if node.jump_host == node.name:
            raise ConfigError(f"node {node.name} cannot use itself as jump_host")
        target = nodes.get(node.jump_host)
        if target is None:
            raise ConfigError(f"node {node.name} references unknown jump_host: {node.jump_host}")
        if target.protocol != "ssh":
            raise ConfigError(
                f"node {node.name} jump_host {node.jump_host} uses protocol "
                f"'{target.protocol}'; only 'ssh' nodes can be jump_host"
            )

    # Three-color DFS to detect any cycle and report its full path.
    # 0 = unvisited, 1 = visiting (on current path), 2 = visited (acyclic)
    state: dict[str, int] = {name: 0 for name in nodes}
    for start in nodes:
        if state[start] != 0:
            continue
        path: list[str] = []
        current: str | None = start
        while current is not None:
            if state[current] == 1:
                idx = path.index(current)
                cycle = " -> ".join(path[idx:] + [current])
                raise ConfigError(f"jump_host cycle detected: {cycle}")
            if state[current] == 2:
                break
            state[current] = 1
            path.append(current)
            current = nodes[current].jump_host
        for visited in path:
            state[visited] = 2


def _optional_str(data: dict[str, Any], key: str, node_name: str) -> str | None:
    """Read an optional string field from raw node data."""

    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"node {node_name} {key} must be a string")
    return value
