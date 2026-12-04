"""One-click MCP client configuration installer for supported IDEs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from typing import Any, Mapping
from urllib.parse import urlsplit

DEFAULT_MCP_URL = "http://127.0.0.1:8765/mcp"
DEFAULT_SERVER_NAME = "taproot"
SUPPORTED_IDES: tuple[str, ...] = ("vscode", "opencode", "codex", "cursor", "qoder")

_BARE_TOML_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_URL_ASSIGN_RE = re.compile(r'^(\s*)(url|"url"|\'url\')(\s*=\s*)(.*)$')


class InstallError(ValueError):
    """Raised when IDE MCP configuration cannot be resolved or applied."""


@dataclass(frozen=True)
class InstallResult:
    """Outcome of configuring one IDE."""

    ide: str
    path: Path
    status: str  # "created" | "updated" | "unchanged" | "dry-run"
    planned_action: str  # "create" | "update" | "unchanged"
    snippet: str
    backup_path: Path | None = None


def validate_install_options(
    ide: str,
    url: str,
    name: str,
    config_path: str | Path | None = None,
) -> tuple[str, str]:
    """Validate install options and return normalized (url, name)."""

    if ide != "all" and ide not in SUPPORTED_IDES:
        raise InstallError(
            f"unsupported IDE {ide!r}; expected one of {', '.join((*SUPPORTED_IDES, 'all'))}"
        )
    if ide == "all" and config_path is not None:
        raise InstallError("--config-path cannot be used with --ide all")

    normalized_name = name.strip()
    if not normalized_name:
        raise InstallError("server name must not be empty")
    if any(ch in normalized_name for ch in ("\r", "\n", "\x00")):
        raise InstallError("server name must not contain control characters or newlines")

    normalized_url = url.strip()
    if not normalized_url or any(ch.isspace() for ch in normalized_url):
        raise InstallError(f"invalid MCP URL: {url!r}")
    parsed = urlsplit(normalized_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise InstallError(f"MCP URL must be an http:// or https:// URL: {url!r}")

    return normalized_url, normalized_name


def default_config_path(
    ide: str,
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Path:
    """Resolve the default MCP configuration file path for a supported IDE."""

    if ide not in SUPPORTED_IDES:
        raise InstallError(f"unsupported IDE: {ide!r}")

    resolved_home = Path.home() if home is None else home
    resolved_env = os.environ if env is None else env
    resolved_platform = sys.platform if platform is None else platform

    if ide == "vscode":
        if resolved_platform.startswith("win"):
            appdata = resolved_env.get("APPDATA", "").strip()
            base = Path(appdata) if appdata else resolved_home / "AppData" / "Roaming"
            return base / "Code" / "User" / "mcp.json"
        if resolved_platform == "darwin":
            return resolved_home / "Library" / "Application Support" / "Code" / "User" / "mcp.json"
        return resolved_home / ".config" / "Code" / "User" / "mcp.json"

    if ide == "opencode":
        xdg = resolved_env.get("XDG_CONFIG_HOME", "").strip()
        base = Path(xdg).expanduser() if xdg else resolved_home / ".config"
        return base / "opencode" / "opencode.json"

    if ide == "codex":
        codex_home = resolved_env.get("CODEX_HOME", "").strip()
        base = Path(codex_home).expanduser() if codex_home else resolved_home / ".codex"
        return base / "config.toml"

    if ide == "cursor":
        return resolved_home / ".cursor" / "mcp.json"

    # qoder
    primary_dir = resolved_home / ".qoder"
    fallback_dir = resolved_home / ".config" / "qoder"
    if primary_dir.exists():
        return primary_dir / "mcp.json"
    if fallback_dir.exists():
        return fallback_dir / "mcp.json"
    return primary_dir / "mcp.json"


def detect_installed_ides(
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> list[tuple[str, Path]]:
    """Detect IDEs whose config directories already exist on this machine."""

    detected: list[tuple[str, Path]] = []
    for ide in SUPPORTED_IDES:
        cfg_path = default_config_path(ide, home=home, env=env, platform=platform)
        if cfg_path.parent.is_dir() or cfg_path.exists():
            detected.append((ide, cfg_path))
    return detected


def install_mcp_config(
    *,
    ide: str,
    url: str = DEFAULT_MCP_URL,
    name: str = DEFAULT_SERVER_NAME,
    config_path: str | Path | None = None,
    dry_run: bool = False,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> list[InstallResult]:
    """Install or update Taproot MCP configuration for one IDE or all detected IDEs."""

    normalized_url, normalized_name = validate_install_options(ide, url, name, config_path)

    if ide == "all":
        targets = detect_installed_ides(home=home, env=env, platform=platform)
        if not targets:
            return []
    else:
        resolved_path = (
            Path(config_path).expanduser()
            if config_path is not None
            else default_config_path(ide, home=home, env=env, platform=platform)
        )
        targets = [(ide, resolved_path)]

    return [
        _install_single_ide(
            ide=target_ide,
            path=target_path,
            url=normalized_url,
            name=normalized_name,
            dry_run=dry_run,
        )
        for target_ide, target_path in targets
    ]


def format_install_report(results: list[InstallResult], *, ide: str, dry_run: bool) -> str:
    """Format a human-readable CLI summary for install results."""

    if not results:
        supported = "|".join(SUPPORTED_IDES)
        return (
            "No installed IDE configuration directories were detected.\n"
            f"Specify an IDE explicitly with: taproot-mcp install --ide <{supported}>"
        )

    lines: list[str] = []
    for item in results:
        if item.status == "dry-run":
            action_label = f"would {item.planned_action}"
            lines.append(f"{item.ide}: dry-run ({action_label}) {item.path}")
            lines.append("  config snippet:")
            for snippet_line in item.snippet.rstrip("\n").splitlines():
                lines.append(f"    {snippet_line}")
        elif item.backup_path is not None:
            lines.append(f"{item.ide}: {item.status} {item.path} (backup: {item.backup_path})")
        else:
            lines.append(f"{item.ide}: {item.status} {item.path}")
            if dry_run and item.status == "unchanged":
                lines.append("  (already up to date; no changes required)")
    return "\n".join(lines)


def _install_single_ide(
    *,
    ide: str,
    path: Path,
    url: str,
    name: str,
    dry_run: bool,
) -> InstallResult:
    if path.exists() and path.is_dir():
        raise InstallError(f"target config path is a directory, not a file: {path}")

    existed = path.exists()
    existing_text = path.read_text(encoding="utf-8") if existed else None

    if ide == "codex":
        new_text, changed, snippet = _render_codex_toml(existing_text, name=name, url=url)
    else:
        new_text, changed, snippet = _render_ide_json(
            ide=ide,
            existing_text=existing_text,
            path=path,
            name=name,
            url=url,
        )

    if existed and not changed:
        return InstallResult(
            ide=ide,
            path=path,
            status="unchanged",
            planned_action="unchanged",
            snippet=snippet,
        )

    planned_action = "update" if existed else "create"
    if dry_run:
        return InstallResult(
            ide=ide,
            path=path,
            status="dry-run",
            planned_action=planned_action,
            snippet=snippet,
        )

    backup_path: Path | None = None
    if existed:
        backup_path = _create_backup(path)

    _write_text_safely(path, new_text)
    return InstallResult(
        ide=ide,
        path=path,
        status="updated" if existed else "created",
        planned_action=planned_action,
        snippet=snippet,
        backup_path=backup_path,
    )


def _json_section_and_entry(ide: str, url: str) -> tuple[str, dict[str, Any]]:
    if ide == "vscode":
        return "servers", {"type": "http", "url": url}
    if ide == "opencode":
        return (
            "mcp",
            {
                "type": "remote",
                "url": url,
                "enabled": True,
                "oauth": False,
                "timeout": 10000,
            },
        )
    if ide in {"cursor", "qoder"}:
        return "mcpServers", {"url": url}
    raise InstallError(f"unsupported JSON IDE: {ide!r}")


def _render_ide_json(
    *,
    ide: str,
    existing_text: str | None,
    path: Path,
    name: str,
    url: str,
) -> tuple[str, bool, str]:
    section_key, entry = _json_section_and_entry(ide, url)
    snippet = json.dumps({section_key: {name: entry}}, indent=2, ensure_ascii=False) + "\n"

    if existing_text is None or not existing_text.strip():
        data: dict[str, Any] = {}
    else:
        data = parse_jsonc_object(existing_text, source=str(path))

    section = data.get(section_key)
    if section is None:
        section = {}
        data[section_key] = section
    elif not isinstance(section, dict):
        raise InstallError(
            f"expected {section_key!r} to be a JSON object in {path}, got {type(section).__name__}"
        )

    if _strict_json_equal(section.get(name), entry):
        return existing_text or "", False, snippet

    section[name] = entry
    rendered = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    return rendered, True, snippet


def _strict_json_equal(left: Any, right: Any) -> bool:
    """Compare decoded JSON values without treating bools as ints."""

    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        if left.keys() != right.keys():
            return False
        return all(_strict_json_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _strict_json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


def parse_jsonc_object(text: str, *, source: str = "<json>") -> dict[str, Any]:
    """Parse a JSON/JSONC document (comments and trailing commas allowed) as a dict."""

    cleaned = strip_jsonc(text)
    if not cleaned.strip():
        return {}
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise InstallError(f"failed to parse JSON config {source}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise InstallError(f"expected a JSON object at root of {source}")
    return parsed


def strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments and trailing commas from JSONC without touching strings."""

    if text.startswith("\ufeff"):
        text = text[1:]
    without_comments = _strip_jsonc_comments(text)
    return _strip_trailing_commas(without_comments)


def _strip_jsonc_comments(text: str) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False

    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in ("\r", "\n"):
                i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            closed = False
            while i + 1 < n:
                if text[i] == "*" and text[i + 1] == "/":
                    i += 2
                    closed = True
                    break
                if text[i] == "\n":
                    out.append("\n")
                i += 1
            if not closed:
                raise InstallError("unterminated block comment in JSONC config")
            out.append(" ")
        else:
            out.append(ch)
            i += 1

    return "".join(out)


def _strip_trailing_commas(text: str) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False

    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
        elif ch == ",":
            j = i + 1
            while j < n and text[j] in (" ", "\t", "\r", "\n"):
                j += 1
            if j < n and text[j] in ("}", "]"):
                i += 1
            else:
                out.append(ch)
                i += 1
        else:
            out.append(ch)
            i += 1

    return "".join(out)


def _format_toml_key(key: str) -> str:
    if _BARE_TOML_KEY_RE.fullmatch(key):
        return key
    return _toml_quote_string(key)


def _toml_quote_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _render_codex_toml(
    existing_text: str | None,
    *,
    name: str,
    url: str,
) -> tuple[str, bool, str]:
    eol = "\r\n" if (existing_text and "\r\n" in existing_text) else "\n"
    quoted_url = _toml_quote_string(url)
    formatted_key = _format_toml_key(name)
    snippet = f"[mcp_servers.{formatted_key}]\nurl = {quoted_url}\n"

    if existing_text is None or not existing_text.strip():
        rendered = f"[mcp_servers.{formatted_key}]{eol}url = {quoted_url}{eol}"
        return rendered, True, snippet

    lines = existing_text.splitlines(keepends=True)
    target_segments = ["mcp_servers", name]

    section_start: int | None = None
    section_end = len(lines)
    ml_state: str | None = None

    for idx, line in enumerate(lines):
        if ml_state is None:
            header = _parse_toml_table_header(line)
            is_boundary = header is not None or _is_toml_array_table_header(line)
            if section_start is None:
                if header == target_segments:
                    section_start = idx
            elif is_boundary:
                section_end = idx
                break
        ml_state = _advance_toml_multiline_state(line, ml_state)

    if section_start is None:
        base = existing_text.rstrip("\r\n")
        block = f"[mcp_servers.{formatted_key}]{eol}url = {quoted_url}{eol}"
        rendered = f"{base}{eol}{eol}{block}"
        return rendered, True, snippet

    # Scan inside the matched section for an existing `url = ...` assignment.
    ml_state = None
    for idx in range(section_start + 1, section_end):
        line = lines[idx]
        if ml_state is None:
            line_no_eol, line_eol = _split_line_ending(line)
            match = _URL_ASSIGN_RE.match(line_no_eol)
            if match:
                indent, key_token, eq_part, rhs = match.groups()
                end_idx = idx
                next_state = _advance_toml_multiline_state(line, None)
                while next_state is not None and end_idx + 1 < section_end:
                    end_idx += 1
                    next_state = _advance_toml_multiline_state(lines[end_idx], next_state)
                parsed_value, trailing = _parse_toml_value_and_comment(rhs)
                if end_idx == idx and parsed_value == url:
                    return existing_text, False, snippet
                replacement_eol = line_eol or eol
                if end_idx > idx:
                    _, last_eol = _split_line_ending(lines[end_idx])
                    replacement_eol = last_eol or eol
                    trailing = ""
                lines[idx : end_idx + 1] = [
                    f"{indent}{key_token}{eq_part}{quoted_url}{trailing}{replacement_eol}"
                ]
                return "".join(lines), True, snippet
        ml_state = _advance_toml_multiline_state(line, ml_state)

    # Section exists without a `url` key: insert `url = ...` at top of section.
    header_no_eol, header_eol = _split_line_ending(lines[section_start])
    if not header_eol:
        lines[section_start] = f"{header_no_eol}{eol}"
    lines.insert(section_start + 1, f"url = {quoted_url}{eol}")
    return "".join(lines), True, snippet


def _split_line_ending(line: str) -> tuple[str, str]:
    if line.endswith("\r\n"):
        return line[:-2], "\r\n"
    if line.endswith("\n"):
        return line[:-1], "\n"
    return line, ""


def _is_toml_array_table_header(line: str) -> bool:
    stripped = line.lstrip(" \t\ufeff")
    if not stripped.startswith("[["):
        return False
    # Look for closing `]]` outside quotes.
    i = 2
    n = len(stripped)
    quote: str | None = None
    while i < n:
        ch = stripped[i]
        if quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = None
            i += 1
        elif quote == "'":
            if ch == "'":
                quote = None
            i += 1
        else:
            if ch in ('"', "'"):
                quote = ch
                i += 1
            elif ch == "]" and i + 1 < n and stripped[i + 1] == "]":
                rest = stripped[i + 2 :].strip()
                return rest == "" or rest.startswith("#")
            elif ch == "#":
                return False
            else:
                i += 1
    return False


def _parse_toml_table_header(line: str) -> list[str] | None:
    stripped = line.lstrip(" \t\ufeff")
    if not stripped.startswith("[") or stripped.startswith("[["):
        return None

    segments: list[str] = []
    i = 1
    n = len(stripped)

    while i < n:
        while i < n and stripped[i] in (" ", "\t"):
            i += 1
        if i >= n:
            return None

        ch = stripped[i]
        if ch == '"':
            segment, next_i = _read_toml_basic_string(stripped, i)
            if segment is None:
                return None
            segments.append(segment)
            i = next_i
        elif ch == "'":
            end = stripped.find("'", i + 1)
            if end == -1:
                return None
            segments.append(stripped[i + 1 : end])
            i = end + 1
        else:
            start = i
            while i < n and _BARE_TOML_KEY_RE.fullmatch(stripped[i]):
                i += 1
            if i == start:
                return None
            segments.append(stripped[start:i])

        while i < n and stripped[i] in (" ", "\t"):
            i += 1
        if i >= n:
            return None
        if stripped[i] == ".":
            i += 1
            continue
        if stripped[i] == "]":
            rest = stripped[i + 1 :].strip()
            if rest == "" or rest.startswith("#"):
                return segments
            return None
        return None

    return None


def _read_toml_basic_string(text: str, start: int) -> tuple[str | None, int]:
    """Read a single-line TOML basic string starting at `start` (pointing at `"`)."""

    i = start + 1
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == '"':
            raw = text[start : i + 1]
            try:
                return json.loads(raw), i + 1
            except json.JSONDecodeError:
                return None, i + 1
        i += 1
    return None, n


def _parse_toml_value_and_comment(rhs: str) -> tuple[str | None, str]:
    """Parse a single-line TOML string RHS and return (decoded_value_or_None, trailing_comment)."""

    stripped = rhs.lstrip(" \t")
    if stripped.startswith('"""') or stripped.startswith("'''"):
        return None, ""
    if stripped.startswith('"'):
        value, end_idx = _read_toml_basic_string(stripped, 0)
        if value is not None:
            trailing = stripped[end_idx:]
            if not trailing.strip() or trailing.lstrip(" \t").startswith("#"):
                return value, trailing
        return None, ""
    if stripped.startswith("'"):
        end_idx = stripped.find("'", 1)
        if end_idx != -1:
            value = stripped[1:end_idx]
            trailing = stripped[end_idx + 1 :]
            if not trailing.strip() or trailing.lstrip(" \t").startswith("#"):
                return value, trailing
        return None, ""
    comment_idx = stripped.find("#")
    if comment_idx != -1:
        ws_start = comment_idx
        while ws_start > 0 and stripped[ws_start - 1] in (" ", "\t"):
            ws_start -= 1
        return None, stripped[ws_start:]
    return None, ""


def _advance_toml_multiline_state(line: str, state: str | None) -> str | None:
    """Track TOML multi-line string delimiter state across lines."""

    i = 0
    n = len(line)
    while i < n:
        if state == '"""':
            if line[i] == "\\" and i + 1 < n:
                i += 2
                continue
            if line.startswith('"""', i):
                i += 3
                extra = 0
                while i < n and line[i] == '"' and extra < 2:
                    i += 1
                    extra += 1
                state = None
                continue
            i += 1
            continue

        if state == "'''":
            if line.startswith("'''", i):
                i += 3
                extra = 0
                while i < n and line[i] == "'" and extra < 2:
                    i += 1
                    extra += 1
                state = None
                continue
            i += 1
            continue

        ch = line[i]
        if ch == "#":
            break
        if line.startswith('"""', i):
            state = '"""'
            i += 3
        elif line.startswith("'''", i):
            state = "'''"
            i += 3
        elif ch == '"':
            i += 1
            while i < n:
                if line[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if line[i] == '"':
                    i += 1
                    break
                i += 1
        elif ch == "'":
            end = line.find("'", i + 1)
            i = n if end == -1 else end + 1
        else:
            i += 1

    return state


def _create_backup(path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base_name = f"{path.name}.bak.{stamp}"
    backup_path = path.parent / base_name
    counter = 1
    while backup_path.exists():
        backup_path = path.parent / f"{base_name}.{counter}"
        counter += 1
    shutil.copy2(path, backup_path)
    return backup_path


def _write_text_safely(path: Path, content: str) -> None:
    target = path.resolve() if path.is_symlink() else path
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = target.stat().st_mode if target.exists() else None

    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
