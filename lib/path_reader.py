"""Backward-compatible shim over `flux_player.loader`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from flux_player.loader import (
    export_python_to_yaml,
    read_raw_python,
    read_raw_yaml,
    resolve_cartridge_path,
)


def read_yaml_cartridge(path: str | Path) -> Any:
    return read_raw_yaml(resolve_cartridge_path(path))


def read_python_cartridge(path: str | Path) -> Any:
    return read_raw_python(resolve_cartridge_path(path))


def find_cartridge(path: str | Path | None = None) -> Any:
    resolved = resolve_cartridge_path(path)
    return read_raw_python(resolved) if resolved.suffix == ".py" else read_raw_yaml(resolved)


def convert_and_save_python_to_yaml(path: str | Path) -> str:
    return str(export_python_to_yaml(path))
