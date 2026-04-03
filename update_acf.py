#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import shutil
import struct
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


RETRY_INTERVAL_SECONDS = 10
RETRY_TIMEOUT_SECONDS = 120
APPINFO_MAGIC_VALUES = {0x07564427, 0x07564429}
STRING_TABLE_MARKER = b"appinfo\x00appid\x00public_only\x00"
STEAM_ID64_BASE = 76561197960265728
DEFAULT_STEAM_LANGUAGE = "english"


class ConfigError(Exception):
    pass


class AppInfoError(Exception):
    pass


class ACFParseError(Exception):
    pass


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def timestamp_for_filename() -> str:
    return utc_now().strftime("%Y%m%d_%H%M%S_%f")


def escape_acf_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


class ACFNode:
    def __init__(self) -> None:
        self.entries: list[tuple[str, str | ACFNode]] = []

    def find_index(self, key: str) -> int | None:
        for index, (entry_key, _) in enumerate(self.entries):
            if entry_key == key:
                return index
        return None

    def get(self, key: str) -> str | ACFNode | None:
        index = self.find_index(key)
        if index is None:
            return None
        return self.entries[index][1]

    def ensure_object(self, key: str) -> "ACFNode":
        current = self.get(key)
        if isinstance(current, ACFNode):
            return current
        if current is None:
            child = ACFNode()
            self.entries.append((key, child))
            return child
        raise ACFParseError(f"Key {key!r} exists but is not an object")

    def set_string(self, key: str, value: str) -> str | None:
        index = self.find_index(key)
        if index is None:
            self.entries.append((key, value))
            return None
        _, existing = self.entries[index]
        if isinstance(existing, ACFNode):
            raise ACFParseError(f"Key {key!r} exists but is not a string")
        self.entries[index] = (key, value)
        return existing


def tokenize_acf(text: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char.isspace():
            index += 1
            continue
        if char in "{}":
            tokens.append((char, char))
            index += 1
            continue
        if char != '"':
            raise ACFParseError(f"Unexpected character {char!r} at offset {index}")
        index += 1
        buffer: list[str] = []
        while index < length:
            char = text[index]
            if char == "\\":
                index += 1
                if index >= length:
                    raise ACFParseError("Unterminated escape sequence in quoted string")
                buffer.append(text[index])
                index += 1
                continue
            if char == '"':
                index += 1
                break
            buffer.append(char)
            index += 1
        else:
            raise ACFParseError("Unterminated quoted string in ACF")
        tokens.append(("STRING", "".join(buffer)))
    return tokens


def parse_acf_tokens(tokens: list[tuple[str, str]], position: int = 0) -> tuple[ACFNode, int]:
    node = ACFNode()
    while position < len(tokens):
        token_type, token_value = tokens[position]
        if token_type == "}":
            return node, position + 1
        if token_type != "STRING":
            raise ACFParseError(f"Expected string key, got {token_type!r}")
        key = token_value
        position += 1
        if position >= len(tokens):
            raise ACFParseError(f"Missing value for key {key!r}")
        value_type, value_token = tokens[position]
        if value_type == "STRING":
            node.entries.append((key, value_token))
            position += 1
            continue
        if value_type == "{":
            child, position = parse_acf_tokens(tokens, position + 1)
            node.entries.append((key, child))
            continue
        raise ACFParseError(f"Unexpected token {value_type!r} after key {key!r}")
    return node, position


def parse_acf(text: str) -> ACFNode:
    if text.startswith("\ufeff"):
        text = text.lstrip("\ufeff")
    tokens = tokenize_acf(text)
    node, position = parse_acf_tokens(tokens)
    if position != len(tokens):
        raise ACFParseError("Unexpected trailing tokens while parsing ACF")
    return node


def render_acf(node: ACFNode, indent: int = 0) -> list[str]:
    lines: list[str] = []
    prefix = "\t" * indent
    for key, value in node.entries:
        if isinstance(value, ACFNode):
            lines.append(f'{prefix}"{escape_acf_string(key)}"')
            lines.append(f"{prefix}{{")
            lines.extend(render_acf(value, indent + 1))
            lines.append(f"{prefix}}}")
        else:
            lines.append(
                f'{prefix}"{escape_acf_string(key)}"\t\t"{escape_acf_string(value)}"'
            )
    return lines


def render_acf_text(node: ACFNode) -> str:
    return "\n".join(render_acf(node)) + "\n"


def get_required_object(node: ACFNode, key: str) -> ACFNode:
    value = node.get(key)
    if not isinstance(value, ACFNode):
        raise ACFParseError(f"Expected object at key {key!r}")
    return value


def get_required_string(node: ACFNode, key: str) -> str:
    value = node.get(key)
    if not isinstance(value, str):
        raise ACFParseError(f"Expected string at key {key!r}")
    return value


@dataclass(frozen=True)
class TargetConfig:
    name: str
    app_id: int
    acf_path: Path
    depot_ids: list[int]
    game_root: str | None
    launch_options: str | None


@dataclass(frozen=True)
class LoadedConfig:
    config_path: Path
    config_dir: Path
    steam_root: Path | None
    log_dir: Path
    backup_dir: Path
    targets: list[TargetConfig]


@dataclass(frozen=True)
class SteamUserContext:
    steam_id64: str
    account_id: str
    app_language: str
    last_played: str
    localconfig_path: Path
    launch_options: str | None


def load_config(config_path: Path) -> LoadedConfig:
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise ConfigError(f"Config file does not exist: {config_path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Config file is not valid JSON: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("Config root must be a JSON object")

    config_dir = config_path.parent
    steam_root_value = raw.get("steam_root")
    if steam_root_value is None:
        steam_root = None
    elif isinstance(steam_root_value, str) and steam_root_value.strip():
        steam_root = resolve_path(config_dir, steam_root_value)
    else:
        raise ConfigError("steam_root must be null or a non-empty string")

    log_dir = resolve_path(config_dir, expect_string(raw, "log_dir"))
    backup_dir = resolve_path(config_dir, expect_string(raw, "backup_dir"))

    raw_targets = raw.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        raise ConfigError("targets must be a non-empty array")

    targets: list[TargetConfig] = []
    for index, item in enumerate(raw_targets):
        if not isinstance(item, dict):
            raise ConfigError(f"targets[{index}] must be an object")
        name = expect_string(item, "name")
        app_id = expect_int(item, "app_id")
        acf_path = resolve_path(config_dir, expect_string(item, "acf_path"))
        raw_depot_ids = item.get("depot_ids")
        if not isinstance(raw_depot_ids, list) or not raw_depot_ids:
            raise ConfigError(f"targets[{index}].depot_ids must be a non-empty array")
        depot_ids: list[int] = []
        for depot_index, depot_id in enumerate(raw_depot_ids):
            if not isinstance(depot_id, int):
                raise ConfigError(
                    f"targets[{index}].depot_ids[{depot_index}] must be an integer"
                )
            depot_ids.append(depot_id)
        launch_options = item.get("launch_options")
        if launch_options is not None and not isinstance(launch_options, str):
            raise ConfigError(f"targets[{index}].launch_options must be a string or null")
        game_root = item.get("game_root")
        if game_root is not None and not isinstance(game_root, str):
            raise ConfigError(f"targets[{index}].game_root must be a string or null")
        targets.append(
            TargetConfig(
                name=name,
                app_id=app_id,
                acf_path=acf_path,
                depot_ids=depot_ids,
                game_root=game_root,
                launch_options=launch_options,
            )
        )

    return LoadedConfig(
        config_path=config_path,
        config_dir=config_dir,
        steam_root=steam_root,
        log_dir=log_dir,
        backup_dir=backup_dir,
        targets=targets,
    )


def expect_string(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{key} must be a non-empty string")
    return value


def expect_int(data: dict[str, Any], key: str) -> int:
    value = data.get(key)
    if not isinstance(value, int):
        raise ConfigError(f"{key} must be an integer")
    return value


def resolve_path(base_dir: Path, value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = base_dir / path
    return path.resolve()


class AppInfoCache:
    def __init__(self, steam_root: Path) -> None:
        self.steam_root = steam_root
        self.appinfo_path = steam_root / "appcache" / "appinfo.vdf"
        self.data: bytes | None = None
        self.string_table_start: int | None = None
        self.strings: list[str] | None = None

    def load_with_retry(self) -> None:
        deadline = time.time() + RETRY_TIMEOUT_SECONDS
        last_error: Exception | None = None
        while True:
            try:
                self._load_once()
                return
            except AppInfoError as exc:
                last_error = exc
                if time.time() >= deadline:
                    raise AppInfoError(str(exc)) from last_error
                time.sleep(RETRY_INTERVAL_SECONDS)

    def _load_once(self) -> None:
        if not self.appinfo_path.exists():
            raise AppInfoError(f"appinfo.vdf not found: {self.appinfo_path}")
        data = self.appinfo_path.read_bytes()
        if len(data) < 8:
            raise AppInfoError(f"appinfo.vdf is too small: {self.appinfo_path}")
        magic = struct.unpack_from("<I", data, 0)[0]
        if magic not in APPINFO_MAGIC_VALUES:
            raise AppInfoError(
                f"Unexpected appinfo.vdf magic 0x{magic:08x} in {self.appinfo_path}"
            )
        string_table_start = data.find(STRING_TABLE_MARKER)
        if string_table_start < 0:
            raise AppInfoError("Could not locate the appinfo string table marker")
        strings = [item.decode("utf-8", "replace") for item in data[string_table_start:].split(b"\x00")]
        self.data = data
        self.string_table_start = string_table_start
        self.strings = strings

    def get_app_metadata(self, app_id: int, depot_ids: list[int]) -> dict[str, Any]:
        if self.data is None or self.string_table_start is None or self.strings is None:
            raise AppInfoError("appinfo.vdf has not been loaded")

        record_start, record_end = self._find_record(app_id)
        body_start = self._find_keyvalues_start(record_start, record_end)
        parsed, _ = self._parse_object(body_start, record_end)

        depots = parsed.get("depots")
        if not isinstance(depots, dict):
            raise AppInfoError(f"App {app_id} does not contain a depots block")
        common = parsed.get("common")
        if not isinstance(common, dict):
            raise AppInfoError(f"App {app_id} does not contain a common block")
        config = parsed.get("config")
        if not isinstance(config, dict):
            raise AppInfoError(f"App {app_id} does not contain a config block")

        branches = depots.get("branches")
        if not isinstance(branches, dict):
            raise AppInfoError(f"App {app_id} does not contain depots.branches")
        public = branches.get("public")
        if not isinstance(public, dict):
            raise AppInfoError(f"App {app_id} does not contain depots.branches.public")
        build_id = public.get("buildid")
        if not isinstance(build_id, int):
            raise AppInfoError(f"App {app_id} does not contain an integer public buildid")
        time_updated = public.get("timeupdated")
        if not isinstance(time_updated, int):
            raise AppInfoError(f"App {app_id} does not contain an integer public timeupdated")
        name = common.get("name")
        if not isinstance(name, str) or not name:
            raise AppInfoError(f"App {app_id} does not contain a common name")
        install_dir = config.get("installdir")
        if not isinstance(install_dir, str) or not install_dir:
            install_dir = name

        depots_result: dict[str, dict[str, str]] = {}
        total_size = 0
        for depot_id in depot_ids:
            depot = depots.get(str(depot_id))
            if not isinstance(depot, dict):
                raise AppInfoError(f"App {app_id} does not contain depot {depot_id}")
            manifests = depot.get("manifests")
            if not isinstance(manifests, dict):
                raise AppInfoError(f"Depot {depot_id} does not contain manifests")
            depot_public = manifests.get("public")
            if not isinstance(depot_public, dict):
                raise AppInfoError(f"Depot {depot_id} does not contain manifests.public")
            manifest = depot_public.get("gid")
            size = depot_public.get("size")
            if not isinstance(manifest, str) or not manifest:
                raise AppInfoError(f"Depot {depot_id} does not contain a manifest gid")
            if not isinstance(size, str) or not size:
                raise AppInfoError(f"Depot {depot_id} does not contain a manifest size")
            depots_result[str(depot_id)] = {"manifest": manifest, "size": size}
            total_size += int(size)

        return {
            "name": name,
            "installdir": install_dir,
            "buildid": str(build_id),
            "last_updated": str(time_updated),
            "size_total": str(total_size),
            "depots": depots_result,
        }

    def _find_record(self, app_id: int) -> tuple[int, int]:
        assert self.data is not None
        assert self.string_table_start is not None

        position = 8
        while position + 8 <= self.string_table_start:
            current_app_id = struct.unpack_from("<I", self.data, position)[0]
            if current_app_id == 0:
                break
            size = struct.unpack_from("<I", self.data, position + 4)[0]
            next_position = position + 8 + size
            if next_position > self.string_table_start:
                raise AppInfoError(
                    f"Record for app {current_app_id} overruns the string table boundary"
                )
            if current_app_id == app_id:
                return position, next_position
            position = next_position
        raise AppInfoError(f"App {app_id} was not found in {self.appinfo_path}")

    def _find_keyvalues_start(self, record_start: int, record_end: int) -> int:
        assert self.data is not None
        common_marker = b"\x00\x03\x00\x00\x00"
        search_start = record_start + 32
        search_end = min(record_end, record_start + 128)
        body_start = self.data.find(common_marker, search_start, search_end)
        if body_start < 0:
            raise AppInfoError("Could not locate the root KeyValues body in appinfo.vdf")
        return body_start

    def _parse_object(self, position: int, record_end: int) -> tuple[dict[str, Any], int]:
        assert self.data is not None
        assert self.strings is not None

        result: dict[str, Any] = {}
        while position < record_end:
            value_type = self.data[position]
            position += 1
            if value_type == 0x08:
                return result, position

            key_id = struct.unpack_from("<I", self.data, position)[0]
            position += 4
            if key_id >= len(self.strings):
                raise AppInfoError(f"Invalid key id {key_id} in appinfo.vdf")
            key = self.strings[key_id]

            if value_type == 0x00:
                value, position = self._parse_object(position, record_end)
            elif value_type == 0x01:
                value, position = self._read_cstring(position, record_end)
            elif value_type == 0x02:
                if position + 4 > record_end:
                    raise AppInfoError("Unexpected end of appinfo.vdf while reading int32")
                value = struct.unpack_from("<i", self.data, position)[0]
                position += 4
            else:
                raise AppInfoError(
                    f"Unsupported KeyValues type 0x{value_type:02x} while parsing appinfo.vdf"
                )
            result[key] = value
        return result, position

    def _read_cstring(self, position: int, record_end: int) -> tuple[str, int]:
        assert self.data is not None
        end = self.data.find(b"\x00", position, record_end)
        if end < 0:
            raise AppInfoError("Unterminated string while parsing appinfo.vdf")
        value = self.data[position:end].decode("utf-8", "replace")
        return value, end + 1


def infer_steam_root_from_acf(acf_path: Path) -> Path:
    text = acf_path.read_text(encoding="utf-8")
    parsed = parse_acf(text)
    app_state = get_required_object(parsed, "AppState")
    launcher_path = Path(get_required_string(app_state, "LauncherPath"))
    if launcher_path.name.lower() == "steam.exe":
        return launcher_path.parent.resolve()
    return launcher_path.resolve()


def detect_steam_root() -> Path:
    candidates: list[Path] = []

    if os.name == "nt":
        try:
            import winreg

            for root, subkey, value_name in (
                (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
                (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamExe"),
            ):
                try:
                    with winreg.OpenKey(root, subkey) as key:
                        value, _ = winreg.QueryValueEx(key, value_name)
                    path = Path(value)
                    candidates.append(path.parent if path.name.lower() == "steam.exe" else path)
                except OSError:
                    continue
        except ImportError:
            pass

    for env_name in ("PROGRAMFILES(X86)", "PROGRAMFILES"):
        base = os.environ.get(env_name)
        if base:
            candidates.append(Path(base) / "Steam")

    candidates.extend(
        [
            Path(r"C:\Program Files (x86)\Steam"),
            Path(r"C:\Program Files\Steam"),
        ]
    )

    seen: set[Path] = set()
    for candidate in candidates:
        candidate = candidate.resolve()
        if candidate in seen:
            continue
        seen.add(candidate)
        if (candidate / "steam.exe").exists() and (candidate / "appcache" / "appinfo.vdf").exists():
            return candidate

    raise ConfigError(
        "Could not determine Steam root automatically. Set steam_root in targets.json."
    )


def get_optional_object(node: ACFNode, key: str) -> ACFNode | None:
    value = node.get(key)
    return value if isinstance(value, ACFNode) else None


def get_optional_string(node: ACFNode, key: str) -> str | None:
    value = node.get(key)
    return value if isinstance(value, str) else None


def steam_id64_to_account_id(steam_id64: str) -> str:
    return str(int(steam_id64) - STEAM_ID64_BASE)


def select_steam_user_id64(steam_root: Path) -> str:
    loginusers_path = steam_root / "config" / "loginusers.vdf"
    if loginusers_path.exists():
        root = parse_acf(loginusers_path.read_text(encoding="utf-8", errors="replace"))
        users = get_required_object(root, "users")
        fallback: str | None = None
        for key, value in users.entries:
            if not isinstance(value, ACFNode):
                continue
            if fallback is None:
                fallback = key
            if get_optional_string(value, "MostRecent") == "1":
                return key
        if fallback is not None:
            return fallback

    userdata_dir = steam_root / "userdata"
    if userdata_dir.exists():
        for child in userdata_dir.iterdir():
            if child.is_dir() and child.name.isdigit():
                return str(int(child.name) + STEAM_ID64_BASE)

    raise ConfigError(f"Could not determine a Steam user from {steam_root}")


def decode_user_app_language(blob_hex: str | None) -> str:
    if not blob_hex:
        return DEFAULT_STEAM_LANGUAGE
    try:
        blob = bytes.fromhex(blob_hex)
    except ValueError:
        return DEFAULT_STEAM_LANGUAGE
    marker = b"language\x00"
    index = blob.find(marker)
    if index < 0:
        return DEFAULT_STEAM_LANGUAGE
    start = index + len(marker)
    end = blob.find(b"\x00", start)
    if end < 0:
        return DEFAULT_STEAM_LANGUAGE
    value = blob[start:end].decode("utf-8", "replace").strip()
    return value or DEFAULT_STEAM_LANGUAGE


def load_steam_user_context(steam_root: Path, app_id: int) -> SteamUserContext:
    steam_id64 = select_steam_user_id64(steam_root)
    account_id = steam_id64_to_account_id(steam_id64)
    localconfig_path = get_localconfig_path(steam_root, account_id)
    if not localconfig_path.exists():
        return SteamUserContext(
            steam_id64=steam_id64,
            account_id=account_id,
            app_language=DEFAULT_STEAM_LANGUAGE,
            last_played="0",
            localconfig_path=localconfig_path,
            launch_options=None,
        )

    root = parse_acf(localconfig_path.read_text(encoding="utf-8", errors="replace"))
    store = get_required_object(root, "UserLocalConfigStore")
    software = get_required_object(store, "Software")
    valve = get_required_object(software, "Valve")
    steam = get_required_object(valve, "Steam")
    apps = get_required_object(steam, "apps")
    app_entry = get_optional_object(apps, str(app_id))
    last_played = "0"
    launch_options = None
    if app_entry is not None:
        last_played = get_optional_string(app_entry, "LastPlayed") or "0"
        launch_options = get_optional_string(app_entry, "LaunchOptions")

    user_app_config = get_optional_object(store, "UserAppConfig")
    app_language = DEFAULT_STEAM_LANGUAGE
    if user_app_config is not None:
        app_language = decode_user_app_language(get_optional_string(user_app_config, str(app_id)))

    return SteamUserContext(
        steam_id64=steam_id64,
        account_id=account_id,
        app_language=app_language,
        last_played=last_played,
        localconfig_path=localconfig_path,
        launch_options=launch_options,
    )


def get_localconfig_path(steam_root: Path, account_id: str) -> Path:
    return steam_root / "userdata" / account_id / "config" / "localconfig.vdf"


def sync_launch_options(
    target: TargetConfig,
    user_context: SteamUserContext,
    metadata: dict[str, Any],
    backup_dir: Path,
    dry_run: bool,
    verbose: bool,
    result: dict[str, Any],
) -> bool:
    desired_launch_options = resolve_target_launch_options(target, metadata)
    if desired_launch_options is None:
        return False

    localconfig_path = user_context.localconfig_path
    if not localconfig_path.exists():
        raise ConfigError(f"localconfig.vdf not found: {localconfig_path}")

    root = parse_acf(localconfig_path.read_text(encoding="utf-8", errors="replace"))
    store = get_required_object(root, "UserLocalConfigStore")
    software = store.ensure_object("Software")
    valve = software.ensure_object("Valve")
    steam = valve.ensure_object("Steam")
    apps = steam.ensure_object("apps")
    app_entry = apps.ensure_object(str(target.app_id))

    previous = app_entry.set_string("LaunchOptions", desired_launch_options)
    if previous == desired_launch_options:
        return False

    result["changes"].append(
        {
            "path": f"localconfig.apps.{target.app_id}.LaunchOptions",
            "before": previous,
            "after": desired_launch_options,
        }
    )

    if dry_run:
        if verbose:
            print(f"[{target.name}] dry-run: launch options would be updated")
        return True

    backup_path = create_backup(backup_dir, localconfig_path)
    extra_backups = result.setdefault("extra_backup_paths", [])
    extra_backups.append(str(backup_path))
    atomic_write_text(localconfig_path, render_acf_text(root))
    if verbose:
        print(f"[{target.name}] updated launch options in {localconfig_path}")
    return True


def build_default_launch_options(game_root: str, metadata: dict[str, Any]) -> str:
    game_name = metadata["name"]
    return f'"{game_root}\\{game_name} Game\\{game_name}.exe" %command%'


def resolve_target_launch_options(target: TargetConfig, metadata: dict[str, Any]) -> str | None:
    template = target.launch_options
    game_root = target.game_root

    if template is None and game_root is None:
        return None

    if template is None and game_root is not None:
        return build_default_launch_options(game_root, metadata)

    assert template is not None
    if "{game_root}" in template:
        if game_root is None:
            raise ConfigError(
                f"Target {target.name} uses {{game_root}} in launch_options but game_root is not set"
            )
        return template.replace("{game_root}", game_root)

    return template


def append_string_entry(node: ACFNode, key: str, value: str) -> None:
    node.entries.append((key, value))


def append_object_entry(node: ACFNode, key: str) -> ACFNode:
    child = ACFNode()
    node.entries.append((key, child))
    return child


def build_default_acf(
    target: TargetConfig,
    steam_root: Path,
    metadata: dict[str, Any],
    user_context: SteamUserContext,
) -> ACFNode:
    root = ACFNode()
    app_state = append_object_entry(root, "AppState")

    append_string_entry(app_state, "appid", str(target.app_id))
    append_string_entry(app_state, "universe", "1")
    append_string_entry(app_state, "LauncherPath", str((steam_root / "steam.exe").resolve()))
    append_string_entry(app_state, "name", metadata["name"])
    append_string_entry(app_state, "StateFlags", "4")
    append_string_entry(app_state, "installdir", metadata["installdir"])
    append_string_entry(app_state, "LastUpdated", metadata["last_updated"])
    append_string_entry(app_state, "LastPlayed", user_context.last_played)
    append_string_entry(app_state, "SizeOnDisk", metadata["size_total"])
    append_string_entry(app_state, "StagingSize", metadata["size_total"])
    append_string_entry(app_state, "buildid", metadata["buildid"])
    append_string_entry(app_state, "LastOwner", user_context.steam_id64)
    append_string_entry(app_state, "DownloadType", "4")
    append_string_entry(app_state, "UpdateResult", "0")
    append_string_entry(app_state, "BytesToDownload", "0")
    append_string_entry(app_state, "BytesDownloaded", "0")
    append_string_entry(app_state, "BytesToStage", "0")
    append_string_entry(app_state, "BytesStaged", "0")
    append_string_entry(app_state, "TargetBuildID", metadata["buildid"])
    append_string_entry(app_state, "AutoUpdateBehavior", "1")
    append_string_entry(app_state, "AllowOtherDownloadsWhileRunning", "0")

    installed_depots = append_object_entry(app_state, "InstalledDepots")
    for depot_id in target.depot_ids:
        depot_key = str(depot_id)
        depot_node = append_object_entry(installed_depots, depot_key)
        depot_metadata = metadata["depots"][depot_key]
        append_string_entry(depot_node, "manifest", depot_metadata["manifest"])
        append_string_entry(depot_node, "size", depot_metadata["size"])

    user_config = append_object_entry(app_state, "UserConfig")
    append_string_entry(user_config, "language", user_context.app_language)

    mounted_config = append_object_entry(app_state, "MountedConfig")
    append_string_entry(mounted_config, "language", user_context.app_language)

    return root


def ensure_install_directory(target: TargetConfig, install_dir_name: str) -> Path | None:
    steamapps_dir = target.acf_path.parent
    if steamapps_dir.name.lower() != "steamapps":
        return None
    install_dir = steamapps_dir / "common" / install_dir_name
    ensure_directory(install_dir)
    return install_dir


def ensure_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def write_json_log(log_dir: Path, payload: dict[str, Any]) -> Path:
    ensure_directory(log_dir)
    log_path = log_dir / f"update_acf_{timestamp_for_filename()}.json"
    log_path.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    return log_path


def create_backup(backup_dir: Path, acf_path: Path) -> Path:
    ensure_directory(backup_dir)
    backup_path = backup_dir / f"{acf_path.stem}_{timestamp_for_filename()}{acf_path.suffix}.bak"
    shutil.copy2(acf_path, backup_path)
    return backup_path


def atomic_write_text(path: Path, content: str) -> None:
    ensure_directory(path.parent)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        newline="\n",
        dir=path.parent,
        delete=False,
    ) as handle:
        handle.write(content)
        temp_path = Path(handle.name)
    temp_path.replace(path)


def update_target(
    target: TargetConfig,
    config: LoadedConfig,
    cache_by_root: dict[Path, AppInfoCache],
    dry_run: bool,
    verbose: bool,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "name": target.name,
        "app_id": target.app_id,
        "acf_path": str(target.acf_path),
        "status": "failed",
        "changed": False,
        "source": {},
        "changes": [],
        "backup_path": None,
        "error": None,
        "created": False,
        "install_dir_path": None,
        "extra_backup_paths": [],
    }

    acf_exists = target.acf_path.exists()
    if config.steam_root is not None:
        steam_root = config.steam_root
    elif acf_exists:
        steam_root = infer_steam_root_from_acf(target.acf_path)
    else:
        steam_root = detect_steam_root()
    cache = cache_by_root.get(steam_root)
    if cache is None:
        cache = AppInfoCache(steam_root)
        cache.load_with_retry()
        cache_by_root[steam_root] = cache

    metadata = cache.get_app_metadata(target.app_id, target.depot_ids)
    user_context = load_steam_user_context(steam_root, target.app_id)
    install_dir_path = ensure_install_directory(target, metadata["installdir"])
    result["source"] = {
        "steam_root": str(steam_root),
        "last_owner": user_context.steam_id64,
        "last_played": user_context.last_played,
        "language": user_context.app_language,
        "launch_options": user_context.launch_options,
        "desired_launch_options": resolve_target_launch_options(target, metadata),
        "buildid": metadata["buildid"],
        "depots": metadata["depots"],
    }
    if install_dir_path is not None:
        result["install_dir_path"] = str(install_dir_path)

    if acf_exists:
        original_text = target.acf_path.read_text(encoding="utf-8")
        parsed = parse_acf(original_text)
    else:
        original_text = ""
        parsed = build_default_acf(target, steam_root, metadata, user_context)
        result["created"] = True
        result["changes"].append({"path": "ACF", "before": None, "after": "created"})
    app_state = get_required_object(parsed, "AppState")
    installed_depots = app_state.ensure_object("InstalledDepots")

    def record_change(path: str, before: str | None, after: str) -> None:
        if before == after:
            return
        result["changes"].append({"path": path, "before": before, "after": after})

    previous = app_state.set_string("StateFlags", "4")
    record_change("AppState.StateFlags", previous, "4")

    previous = app_state.set_string("buildid", metadata["buildid"])
    record_change("AppState.buildid", previous, metadata["buildid"])

    previous = app_state.set_string("TargetBuildID", metadata["buildid"])
    record_change("AppState.TargetBuildID", previous, metadata["buildid"])

    for depot_id in target.depot_ids:
        depot_key = str(depot_id)
        depot_node = installed_depots.ensure_object(depot_key)
        depot_metadata = metadata["depots"][depot_key]

        previous = depot_node.set_string("manifest", depot_metadata["manifest"])
        record_change(
            f"AppState.InstalledDepots.{depot_key}.manifest",
            previous,
            depot_metadata["manifest"],
        )

        previous = depot_node.set_string("size", depot_metadata["size"])
        record_change(
            f"AppState.InstalledDepots.{depot_key}.size",
            previous,
            depot_metadata["size"],
        )

    launch_options_changed = sync_launch_options(
        target=target,
        user_context=user_context,
        metadata=metadata,
        backup_dir=config.backup_dir,
        dry_run=dry_run,
        verbose=verbose,
        result=result,
    )

    result["changed"] = result["created"] or bool(result["changes"]) or launch_options_changed
    result["status"] = "ok"

    if verbose:
        print(f"[{target.name}] source buildid={metadata['buildid']}")
        for depot_key, depot_metadata in metadata["depots"].items():
            print(
                f"[{target.name}] depot {depot_key} manifest={depot_metadata['manifest']} "
                f"size={depot_metadata['size']}"
            )

    if result["changed"]:
        if dry_run:
            if verbose:
                print(f"[{target.name}] dry-run: {len(result['changes'])} change(s) detected")
        else:
            rendered = render_acf_text(parsed)
            if acf_exists:
                backup_path = create_backup(config.backup_dir, target.acf_path)
                result["backup_path"] = str(backup_path)
            atomic_write_text(target.acf_path, rendered)
            if verbose:
                action = "created" if result["created"] else "wrote"
                print(f"[{target.name}] {action} {target.acf_path}")
    else:
        if verbose:
            print(f"[{target.name}] no changes")

    return result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Synchronize Steam appmanifest ACF fields from Steam appinfo.vdf."
    )
    parser.add_argument("--config", required=True, help="Path to the targets JSON file.")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without writing files.")
    parser.add_argument("--verbose", action="store_true", help="Print per-target details.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    config_path = resolve_path(Path.cwd(), args.config)

    try:
        config = load_config(config_path)
    except (ConfigError, OSError) as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2

    results: list[dict[str, Any]] = []
    cache_by_root: dict[Path, AppInfoCache] = {}

    for target in config.targets:
        try:
            result = update_target(
                target=target,
                config=config,
                cache_by_root=cache_by_root,
                dry_run=args.dry_run,
                verbose=args.verbose,
            )
        except (ConfigError, AppInfoError, ACFParseError, OSError) as exc:
            result = {
                "name": target.name,
                "app_id": target.app_id,
                "acf_path": str(target.acf_path),
                "status": "failed",
                "changed": False,
                "source": {},
                "changes": [],
                "backup_path": None,
                "error": str(exc),
            }
            if args.verbose:
                print(f"[{target.name}] error: {exc}", file=sys.stderr)
        results.append(result)

    changed_count = sum(1 for item in results if item["changed"])
    failed_count = sum(1 for item in results if item["status"] != "ok")
    payload = {
        "timestamp_utc": utc_now().isoformat(),
        "dry_run": bool(args.dry_run),
        "config_path": str(config.config_path),
        "results": results,
    }
    log_path = write_json_log(config.log_dir, payload)

    print(
        f"Processed {len(results)} target(s): {changed_count} changed, "
        f"{failed_count} failed. Log: {log_path}"
    )

    if failed_count == len(results):
        return 2
    if failed_count:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
