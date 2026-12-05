"""Runtime configuration shared by the local CLI and MCP adapters."""
from __future__ import annotations

import os
from pathlib import Path
from collections.abc import Mapping


class ConfigError(ValueError):
    pass


def app_dir(env: Mapping[str, str], xdg: str) -> Path:
    if os.name == "nt":
        return Path(env.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "attune-memory"
    default = Path.home() / (".config" if xdg == "XDG_CONFIG_HOME" else ".local/share")
    return Path(env.get(xdg) or default) / "attune-memory"


class Settings:
    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        self.environ = dict(os.environ if environ is None else environ)
        explicit = self.environ.get("ATTUNE_ENV_FILE")
        env_file = (Path(explicit).expanduser() if explicit
                    else app_dir(self.environ, "XDG_CONFIG_HOME") / ".env")
        self.file_values: Mapping[str, str | None] = {}
        if explicit or env_file.exists():
            if not env_file.is_file():
                raise ConfigError("ATTUNE_ENV_FILE must point to an existing dotenv file")
            try:
                from dotenv import dotenv_values
            except ImportError as exc:
                raise ConfigError("Install the 'dotenv' extra to use a dotenv file") from exc
            try:
                self.file_values = dotenv_values(env_file, encoding="utf-8-sig", interpolate=False)
            except (OSError, UnicodeError) as exc:
                raise ConfigError("Could not read the dotenv configuration") from exc

    def get(self, name: str, default: str = "") -> str:
        return (self.environ.get(name) or "").strip() or (self.file_values.get(name) or "").strip() or default

    def integer(self, name: str, default: int, lower: int, upper: int) -> int:
        try:
            value = int(self.get(name, str(default)))
        except ValueError:
            raise ConfigError(f"{name} must be an integer") from None
        if not lower <= value <= upper:
            raise ConfigError(f"{name} must be within {lower}–{upper}")
        return value

    def database(self, explicit: str | None = None, *, legacy_dsh: bool = False) -> str:
        path = explicit or self.get("ATTUNE_DB_PATH") or self.get("DSH_ATTUNE_MEMORY_DB")
        if path == ":memory:":
            return path
        if path:
            return str(Path(path).expanduser().absolute())
        dsh_home = self.get("DSH_HOME")
        if legacy_dsh and dsh_home:
            root = Path(dsh_home).expanduser().absolute()
            legacy = root / "memory" / "memory.db"
            current = root / "attune-memory" / "memory.db"
            return str(legacy if legacy.is_file() and not current.exists() else current)
        return str(app_dir(self.environ, "XDG_DATA_HOME") / "memory.db")


def validate_bearer(value: str) -> str:
    if len(value) < 24 or not value.isascii() or not value.isprintable() or " " in value:
        raise ConfigError("HTTP authentication requires a printable ASCII bearer token of at least 24 characters")
    return value


def read_bearer(path: Path) -> str:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        raise ConfigError("Unable to read ATTUNE_HTTP_TOKEN_FILE") from None
    return validate_bearer(value)
