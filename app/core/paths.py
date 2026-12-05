"""Пути приложения.

В собранном виде рядом с exe лежит папка ``core`` — это обычная установка
zapret (bin / lists / utils / *.bat). Она обновляется из GitHub, поэтому
намеренно вынесена наружу, а не внутрь бандла PyInstaller.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from app.core.constants import APP_ID, WINWS_EXES


def is_frozen() -> bool:
    return getattr(sys, "frozen", False)


def app_dir() -> Path:
    """Папка, где лежит исполняемый файл (или корень проекта в dev-режиме)."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def core_dir() -> Path:
    """Папка с ядром zapret."""
    if is_frozen():
        return app_dir() / "core"
    return app_dir() / "payload" / "zapret"


def bin_dir() -> Path:
    return core_dir() / "bin"


def lists_dir() -> Path:
    return core_dir() / "lists"


def utils_dir() -> Path:
    return core_dir() / "utils"


def winws_path(core: Path | None = None) -> Path:
    binaries = (core if core is not None else core_dir()) / "bin"
    for name in WINWS_EXES:
        candidate = binaries / name
        if candidate.is_file():
            return candidate
    return binaries / WINWS_EXES[0]


def resource_path(*parts: str) -> Path:
    """Ресурс, вшитый в бандл (иконки и т.п.)."""
    if is_frozen():
        base = Path(getattr(sys, "_MEIPASS", app_dir()))
        return base.joinpath("resources", *parts)
    return app_dir().joinpath("app", "resources", *parts)


def data_dir() -> Path:
    """Пользовательские данные: конфиг, логи, кэш."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    path = Path(base) / APP_ID
    path.mkdir(parents=True, exist_ok=True)
    return path


def config_path() -> Path:
    return data_dir() / "config.json"


def log_path() -> Path:
    return data_dir() / "zapret-control.log"


def cache_dir() -> Path:
    path = data_dir() / "cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def backup_dir() -> Path:
    path = data_dir() / "backup"
    path.mkdir(parents=True, exist_ok=True)
    return path


def missing_core_files(core: Path | None = None) -> list[Path]:
    root = core if core is not None else core_dir()
    exe = winws_path(root)
    files = [exe, *(exe.parent / name for name in ("WinDivert64.sys", "WinDivert.dll", "cygwin1.dll"))]
    if exe.name == WINWS_EXES[0]:
        files.extend(root / "lua" / name for name in (
            "blobs.lua", "zapret-lib.lua", "zapret-antidpi.lua",
            "wssize-compensate.lua", "wssize-retry.lua",
        ))
    return [path.relative_to(root) for path in files if not path.is_file()]


def core_is_valid(core: Path | None = None) -> bool:
    """Ядро на месте и пригодно к запуску."""
    return not missing_core_files(core)
