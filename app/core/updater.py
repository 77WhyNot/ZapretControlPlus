"""Обновления: ядра zapret и самого приложения.

Проверка версии идёт через raw-файл в репозитории, а не через api.github.com:
raw отлично проксируется публичными зеркалами, а API — нет. Ссылка на архив
релиза собирается по неизменному шаблону имени ассета.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from app.core import engine as engine_module
from app.core import lists, logs, net, paths, strategies, winapi
from app.core.config import config
from app.core.constants import (
    APP_ID,
    APP_REPO,
    APP_VERSION,
    SERVICE_NAME,
    UPSTREAM_ASSET_TEMPLATE,
    UPSTREAM_BRANCH,
    UPSTREAM_REPO,
    UPSTREAM_VERSION_PATH,
    WINWS_EXES,
)

Progress = Callable[[str, int], None]

# Файлы, которые обновление не имеет права затирать.
PRESERVED = (
    "lists/list-general-user.txt",
    "lists/list-exclude-user.txt",
    # В старых установках исключения могли править прямо в этом файле.
    "lists/list-exclude.txt",
    "lists/ipset-exclude-user.txt",
    "lists/ipset-all.txt",
    "lists/ipset-all.txt.backup",
    "utils/game_filter.enabled",
    "utils/check_updates.enabled",
    "utils/youtube_ws.enabled",
    # Списки Telegram добавлены нами — в релизах апстрима их нет.
    "lists/ipset-telegram.txt",
    "lists/list-telegram.txt",
)


@dataclass(frozen=True)
class UpdateInfo:
    current: str
    latest: str
    available: bool
    notes: str = ""
    download_url: str = ""
    error: str = ""


def _clean_version(raw: str) -> str:
    """Обрезать BOM, кавычки и пробелы.

    PowerShell и текстовые редакторы дописывают в начало файла невидимый
    маркер U+FEFF. Из-за него версия перестаёт начинаться с цифры, и
    проверка обновлений считает ответ сервера мусором.
    """
    return raw.replace("\ufeff", "").strip().strip('"').strip()


def parse_version(value: str) -> tuple[int, ...]:
    numbers = re.findall(r"\d+", value or "")
    return tuple(int(n) for n in numbers[:4]) or (0,)


def is_newer(candidate: str, baseline: str) -> bool:
    return parse_version(candidate) > parse_version(baseline)


# =========================================================================
# Ядро zapret
# =========================================================================


def core_version() -> str:
    return strategies.local_core_version()


def check_core_update() -> UpdateInfo:
    current = core_version()
    url = (
        f"https://raw.githubusercontent.com/{UPSTREAM_REPO}/"
        f"{UPSTREAM_BRANCH}/{UPSTREAM_VERSION_PATH}"
    )
    try:
        latest = _clean_version(net.fetch_text(url))
    except net.NetworkError as exc:
        return UpdateInfo(current, "—", False, error=str(exc))

    if not re.match(r"^\d", latest):
        return UpdateInfo(current, "—", False, error="Некорректный ответ сервера версий.")

    asset = UPSTREAM_ASSET_TEMPLATE.format(version=latest)
    download = f"https://github.com/{UPSTREAM_REPO}/releases/download/{latest}/{asset}"
    return UpdateInfo(
        current=current,
        latest=latest,
        available=is_newer(latest, current),
        download_url=download,
        notes=fetch_release_notes(UPSTREAM_REPO, latest),
    )


def fetch_release_notes(repo: str, tag: str) -> str:
    """Описание релиза — приятный бонус, без него обновление всё равно работает."""
    try:
        data = net.fetch_json(f"https://api.github.com/repos/{repo}/releases/tags/{tag}")
    except (net.NetworkError, ValueError):
        return ""
    body = str(data.get("body") or "").strip()
    return body[:4000]


def _find_payload_root(extracted: Path) -> Path:
    """В архиве апстрима содержимое лежит внутри одной папки."""
    for candidate in (extracted, *extracted.iterdir()):
        if paths.core_is_valid(candidate) and (candidate / "general.bat").is_file():
            return candidate
    raise RuntimeError("В архиве нет полного комплекта файлов ядра zapret.")


def _install_core_payload(payload: Path, report: Progress) -> None:
    core = paths.core_dir()
    engine = engine_module.engine
    with engine.exclusive():
        if engine.testing:
            raise RuntimeError("Идёт проверка стратегий — обновление ядра поставлю позже.")

        with tempfile.TemporaryDirectory(prefix="core-update-", dir=core.parent,
                                         ignore_cleanup_errors=True) as tmp:
            replacement = Path(tmp) / "new"
            previous = Path(f"{tmp}.previous")
            report("Сохранение ваших списков…", 75)
            if core.is_dir():
                _copy_tree(core, replacement)
                for old in replacement.glob("*.bat"):
                    old.unlink()
                for name in WINWS_EXES:
                    (replacement / "bin" / name).unlink(missing_ok=True)
            _copy_tree(payload, replacement, preserve_existing=PRESERVED)

            status = engine.status()
            image = str(winapi.service_binpath(SERVICE_NAME) or "").lower()
            own_service = any(
                image.startswith((f'"{exe}"', f'{exe} ')) or image == exe
                for exe in (str(core / "bin" / name).lower() for name in WINWS_EXES)
            )
            own_process = any(
                status.pid in winapi.find_processes_by_path(name, str(core / "bin" / name))
                for name in WINWS_EXES
            ) if status.external else status.mode == engine_module.MODE_PROCESS
            was_running = status.running and (own_service or own_process)
            previous_mode = status.mode
            previous_strategy = status.strategy_id or str(config.get("last_strategy"))
            if was_running:
                report("Остановка обхода…", 78)
                engine.stop(quiet=True)
            elif own_service:
                # У остановленной службы остаётся командная строка старого ядра.
                winapi.service_delete(SERVICE_NAME)

            switched = False
            try:
                report("Установка файлов…", 80)
                if core.exists():
                    core.rename(previous)
                replacement.rename(core)
                switched = True
                strategies.invalidate_cache()
                lists.ensure_user_lists()
                if was_running:
                    report("Перезапуск обхода…", 96)
                    _restart_after_update(engine, previous_strategy, previous_mode)
            except (OSError, RuntimeError):
                if switched and was_running:
                    engine.stop(quiet=True)
                if switched:
                    core.rename(replacement)
                if previous.exists():
                    previous.rename(core)
                strategies.invalidate_cache()
                if was_running:
                    try:
                        _restart_after_update(engine, previous_strategy, previous_mode)
                    except engine_module.EngineError as exc:
                        logs.warn(f"Не удалось перезапустить прежнее ядро: {exc}")
                raise
            else:
                shutil.rmtree(previous, ignore_errors=True)


def install_core_update(info: UpdateInfo, progress: Progress | None = None) -> str:
    """Скачать и установить обновление ядра, сохранив пользовательские данные."""

    def report(text: str, percent: int) -> None:
        logs.info(text)
        if progress:
            progress(text, percent)

    if not info.download_url:
        raise RuntimeError("Неизвестен адрес загрузки обновления.")

    with tempfile.TemporaryDirectory(prefix="zapret-update-") as tmp:
        tmpdir = Path(tmp)
        archive = tmpdir / "core.zip"

        report("Скачивание обновления…", 5)

        def on_progress(done: int, total: int) -> None:
            percent = 5 + int(done / total * 55) if total else 30
            if progress:
                progress("Скачивание обновления…", min(percent, 60))

        net.download(info.download_url, archive, progress=on_progress)

        report("Проверка архива…", 65)
        if not zipfile.is_zipfile(archive):
            raise RuntimeError("Скачанный файл не является ZIP-архивом.")
        unpacked = tmpdir / "unpacked"
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(unpacked)
        _install_core_payload(_find_payload_root(unpacked), report)

    report("Готово", 100)
    new_version = core_version()
    logs.info(f"Ядро zapret обновлено до версии {new_version}")
    return new_version


def _restart_after_update(engine, previous_strategy: str, previous_mode: str) -> None:
    game_filter = strategies.read_game_filter()
    strategy = strategies.find_strategy(previous_strategy, game_filter)
    if strategy is None:
        # Стратегию могли переименовать в новом ядре — обход всё равно
        # должен вернуться, а не остаться молча выключенным.
        strategy = strategies.find_strategy("general", game_filter)
        if strategy is None:
            fallback = strategies.load_strategies(game_filter)
            strategy = fallback[0] if fallback else None
    if strategy is None:
        raise engine_module.EngineError("В ядре нет стратегии для запуска.")
    engine.start(strategy, previous_mode)
    if strategy.id != previous_strategy:
        config.set("last_strategy", strategy.id)


def _copy_tree(source: Path, destination: Path, preserve_existing: tuple[str, ...] = ()) -> None:
    for item in source.rglob("*"):
        relative = item.relative_to(source)
        target = destination / relative
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        if relative.as_posix() in preserve_existing and target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(item, target)
        except OSError as exc:
            raise RuntimeError(
                f"Не удалось записать {relative}: {exc}. "
                "Закройте программу, которая держит файл (например, антивирус)."
            ) from exc


def restore_core_from_bundle() -> bool:
    """Установить комплект из установщика при первом запуске или обновлении."""
    fallback = paths.app_dir() / "core-backup"
    if not paths.core_is_valid(fallback) or not (fallback / "general.bat").is_file():
        return False
    if paths.core_is_valid() and not is_newer(strategies.local_core_version(fallback), core_version()):
        return False
    _install_core_payload(fallback, lambda text, _: logs.info(text))
    logs.info(f"Установлено встроенное ядро zapret {core_version()}")
    return True


# =========================================================================
# Само приложение
# =========================================================================


def app_version() -> str:
    return APP_VERSION


def check_app_update() -> UpdateInfo:
    if not APP_REPO or "/" not in APP_REPO:
        return UpdateInfo(
            APP_VERSION, "—", False,
            error="Репозиторий приложения не указан, поэтому обновляться неоткуда. "
                  "Впишите APP_REPO в app/core/constants.py.",
        )
    url = f"https://raw.githubusercontent.com/{APP_REPO}/main/version.txt"
    try:
        latest = _clean_version(net.fetch_text(url))
    except net.NetworkError as exc:
        return UpdateInfo(APP_VERSION, "—", False, error=str(exc))
    if not re.match(r"^\d", latest):
        return UpdateInfo(APP_VERSION, "—", False, error="Некорректный ответ сервера версий.")

    asset = f"{APP_ID}-Setup-{latest}.exe"
    download = f"https://github.com/{APP_REPO}/releases/download/v{latest}/{asset}"
    return UpdateInfo(
        current=APP_VERSION,
        latest=latest,
        available=is_newer(latest, APP_VERSION),
        download_url=download,
        notes=fetch_release_notes(APP_REPO, f"v{latest}"),
    )


def install_app_update(info: UpdateInfo, progress: Progress | None = None) -> Path:
    """Скачать установщик новой версии и запустить его в тихом режиме."""
    if not info.download_url:
        raise RuntimeError("Неизвестен адрес загрузки установщика.")
    target = paths.cache_dir() / f"{APP_ID}-Setup-{info.latest}.exe"

    def on_progress(done: int, total: int) -> None:
        if progress and total:
            progress("Скачивание установщика…", int(done / total * 100))

    net.download(info.download_url, target, progress=on_progress)
    if target.stat().st_size < 1_000_000:
        target.unlink(missing_ok=True)
        raise RuntimeError("Установщик скачался не полностью, попробуйте ещё раз.")
    return target


def launch_installer(installer: Path) -> None:
    """Запустить установщик и выйти — обновление продолжится без нас."""
    logs.info(f"Запуск установщика {installer.name}")
    subprocess.Popen(
        [str(installer), "/SILENT", "/NORESTART", "/SUPPRESSMSGBOXES"],
        cwd=str(installer.parent),
        creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        close_fds=True,
    )


def uninstall_leftovers() -> None:
    """Убрать скачанные установщики старых версий."""
    for item in paths.cache_dir().glob(f"{APP_ID}-Setup-*.exe"):
        try:
            if item.stem.endswith(APP_VERSION):
                continue
            item.unlink()
        except OSError:
            continue


def is_check_due() -> bool:
    import time

    interval = float(config.get("update_check_interval_hours", 12)) * 3600
    last = float(config.get("last_update_check", 0))
    return (time.time() - last) > interval


# Если проверить не удалось (нет сети — например, сразу после сна), не ждём
# полсуток до следующей попытки, а пробуем снова примерно через полчаса.
RETRY_AFTER_FAILURE = 25 * 60


def mark_checked(failed: bool = False) -> None:
    import time

    now = time.time()
    if failed:
        interval = float(config.get("update_check_interval_hours", 12)) * 3600
        # Проверка «наступит» через RETRY_AFTER_FAILURE: отметку ставим в прошлое.
        now -= max(0.0, interval - RETRY_AFTER_FAILURE)
    config.set("last_update_check", int(now))


def should_notify_app(version: str) -> bool:
    """Напоминать о новой версии стоит, но раз в сутки, а не каждый час."""
    import time

    if not version or version == "—":
        return False
    if version == str(config.get("skipped_app_version", "")):
        return False
    hours = float(config.get("update_notice_interval_hours", 24) or 24)
    last = float(config.get("last_update_notice", 0))
    same = version == str(config.get("notified_app_version", ""))
    if same and (time.time() - last) < hours * 3600:
        return False
    return True


def mark_notified(version: str) -> None:
    import time

    config.update({
        "notified_app_version": version,
        "last_update_notice": int(time.time()),
    })


def running_from_installed_copy() -> bool:
    """В dev-режиме автообновление приложения смысла не имеет."""
    return getattr(sys, "frozen", False) and os.path.exists(sys.executable)
