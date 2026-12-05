"""Точка входа Zapret Control."""

from __future__ import annotations

import ctypes
import sys
import threading
import traceback

from PySide6.QtCore import QLibraryInfo, Qt, QTimer, QTranslator
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QMessageBox

from app.core import lists, logs, parallel, paths, updater, winapi
from app.core.config import config
from app.core.constants import APP_ID, APP_NAME, APP_VERSION

IPC_KEY = f"{APP_ID}-single-instance"


def _install_excepthook() -> None:
    def handler(kind, value, tb) -> None:
        text = "".join(traceback.format_exception(kind, value, tb))
        logs.error(f"Необработанная ошибка:\n{text}")
        try:
            QMessageBox.critical(
                None,
                f"{APP_NAME} — ошибка",
                f"Произошла непредвиденная ошибка:\n\n{value}\n\n"
                f"Подробности записаны в журнал:\n{paths.log_path()}",
            )
        except Exception:  # noqa: BLE001 — окна может ещё не быть
            pass

    sys.excepthook = handler


def _already_running() -> bool:
    """Вторая копия просто показывает окно уже запущенной."""
    socket = QLocalSocket()
    socket.connectToServer(IPC_KEY)
    if socket.waitForConnected(300):
        socket.write(b"show")
        socket.flush()
        socket.waitForBytesWritten(500)
        socket.disconnectFromServer()
        return True
    return False


def _start_ipc_server(window) -> QLocalServer:
    QLocalServer.removeServer(IPC_KEY)
    server = QLocalServer()
    server.listen(IPC_KEY)

    def on_connection() -> None:
        connection = server.nextPendingConnection()
        if connection is None:
            return
        connection.readyRead.connect(lambda: window.show_normal())
        connection.disconnected.connect(connection.deleteLater)

    server.newConnection.connect(on_connection)
    return server


def _ensure_admin() -> bool:
    """В собранной версии запрашиваем повышение прав, если его почему-то нет."""
    if winapi.is_admin():
        return True
    if not getattr(sys, "frozen", False):
        return True  # в dev-режиме просто предупредим баннером в окне
    if winapi.relaunch_as_admin():
        return False
    return True


def _selftest() -> int:
    """Проверка собранного бандла: --selftest строит окно и выходит."""
    import os

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    application = QApplication(sys.argv)
    from app.ui import fonts

    print(f"шрифты: {'ок' if fonts.load() else 'НЕ НАЙДЕНЫ'}")
    if not fonts.load():
        raise SystemExit("шрифты оформления не попали в сборку")

    from app.core import autotest, diagnostics, strategies
    from app.ui.window import PAGES, MainWindow

    items = strategies.load_strategies("off")
    if not paths.core_is_valid() or not items:
        raise SystemExit("комплект ядра zapret неполный")
    print(f"стратегий: {len(items)}")

    # Сеть подгружается отложенно — убеждаемся, что библиотека попала в сборку.
    from app.core.lazy import requests as lazy_requests

    print(f"сеть: {'ок' if lazy_requests.Session else 'НЕТ'}")
    print(f"версия ядра: {strategies.local_core_version()}")
    print(f"целей: {len(autotest.load_targets())}")
    print(f"проверок: {len(diagnostics.ALL_CHECKS)}")

    # Прокси Telegram: в собранном виде должны найтись и вшитое ядро, и AES.
    # Порт берём свободный: обычный 1443 может держать установленная копия.
    import socket

    from app.core import tgws

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        config.set("tg_ws_port", probe.getsockname()[1], save=False)
    tgws.tgws_engine.start()
    print(f"прокси Telegram: {'ок' if tgws.tgws_engine.is_running() else 'НЕ ЗАПУСТИЛСЯ'}")
    tgws.tgws_engine.stop()
    if tgws.tgws_engine.is_running():
        raise SystemExit("прокси Telegram не остановился")

    # Движок VPN: должен лежать рядом и принимать наш конфиг.
    import json

    from app.core.vpn import config as vpn_config
    from app.core.vpn.engine import singbox_path, vpn_engine
    from app.core.vpn.links import parse_link

    probe = parse_link("vless://11111111-2222-3333-4444-555555555555@example.org:443"
                       "?security=tls&type=tcp&sni=example.org#Проверка")
    if not singbox_path().exists():
        raise SystemExit("движок VPN (sing-box.exe) не найден")
    vpn_engine.config_path.write_text(json.dumps(vpn_config.build_config(
        [probe], transport=vpn_config.TRANSPORT_PROXY, clash_secret="t", proxy_port=18080,
    )), encoding="utf-8")
    problem = vpn_engine.validate_config()
    print(f"движок VPN: {'ок' if not problem else problem}")
    if problem:
        raise SystemExit(problem)

    # «Российские сайты — напрямую»: вшитые списки на месте, и движок
    # принимает туннель с этими правилами.
    from app.core.vpn import routing

    ru_sets = routing.prepare()
    if len(ru_sets) < len(routing.ALL_SETS):
        raise SystemExit(f"списки «российские сайты напрямую» неполные: {sorted(ru_sets)}")
    vpn_engine.config_path.write_text(json.dumps(vpn_config.build_config(
        [probe], mode=vpn_config.MODE_ALL, clash_secret="t", probe_port=18081,
        dns_through_tunnel=True, ru_direct=ru_sets,
    )), encoding="utf-8")
    problem = vpn_engine.validate_config()
    print(f"российские сайты напрямую: {'ок' if not problem else problem}")
    if problem:
        raise SystemExit(problem)

    window = MainWindow()
    for key, title, _ in PAGES:
        window.show_page(key)
        print(f"страница {title}: ок")
    for theme_key in ("dark", "system", "light"):
        config.set("theme", theme_key, save=False)
        window.apply_theme()
    print("темы: ок")

    # Знакомство и «что нового»: модуль подтягивается только при показе,
    # поэтому в собранном виде их нужно проверить отдельно — вместе со
    # снимками прежнего облика, которые лежат в ресурсах.
    from app.core import paths as paths_module, whatsnew
    from app.ui.tour import Tour, WhatsNew

    for name in ("home-light.png", "home-dark.png"):
        if not paths_module.resource_path("legacy", name).exists():
            raise SystemExit(f"нет снимка прежнего облика: {name}")
    tour = Tour(window, window.context)
    tour.start()
    for index in range(len(tour.steps)):
        tour.go(index)
        application.processEvents()
    tour.finish(skipped=True)
    news = WhatsNew(window, window.context, whatsnew.changes_for(), "4.0.0")
    news.start()
    application.processEvents()
    news.close_animated("close")
    application.processEvents()
    print("знакомство и «что нового»: ок")

    from app.ui.clown import ClownScreen

    joke = ClownScreen(window)
    joke.grab()  # только рисуем, показывать в проверке нечего
    joke.close()
    application.processEvents()
    print("клоун: ок")
    window.close()
    application.processEvents()
    print("SELFTEST OK")
    return 0


def main() -> int:
    if "--selftest" in sys.argv:
        return _selftest()

    if not _ensure_admin():
        return 0

    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings)

    application = QApplication(sys.argv)
    application.setApplicationName(APP_NAME)
    application.setApplicationVersion(APP_VERSION)
    application.setOrganizationName(APP_ID)
    application.setQuitOnLastWindowClosed(False)

    # Шрифты оформления вшиты в программу: Literata, Geist, Geist Mono.
    from app.ui import fonts

    if fonts.load():
        application.setFont(fonts.sans(13.5))

    # Отдельный AppUserModelID — иначе Windows группирует окно с python.exe.
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except (AttributeError, OSError):
        pass

    # Русские надписи в стандартных диалогах Qt («Да», «Отмена» и т.п.).
    translator = QTranslator()
    translations = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
    if translator.load("qtbase_ru", translations):
        application.installTranslator(translator)
        application.setProperty("translator", translator)

    _install_excepthook()

    if _already_running():
        return 0

    logs.info(f"Запуск {APP_NAME} {APP_VERSION} (admin={winapi.is_admin()})")

    start_hidden = "--tray" in sys.argv and config.get("start_minimized", False)

    from app.ui import theme
    from app.ui.splash import Splash

    tokens = theme.build_tokens(str(config.get("theme")), str(config.get("accent")))
    splash = None if start_hidden else Splash(tokens)
    if splash is not None:
        splash.show()
        application.processEvents()

    def step(message: str, value: float) -> None:
        if splash is not None:
            splash.step(message, value)

    # Версии 2.x умели временно отключать чужой сетевой адаптер и при
    # падении оставляли его выключенным. Возвращаем до всего остального,
    # иначе у человека не поднимется его VPN-клиент.
    try:
        from app.core.netadapters import restore_paused_adapters

        restored = restore_paused_adapters()
        if restored:
            logs.info("Возвращены сетевые адаптеры: " + ", ".join(restored))
    except Exception as exc:  # noqa: BLE001
        logs.warn(f"Не удалось вернуть сетевые адаптеры: {exc}")

    # Своё наследство прошлого запуска: движок VPN, свой адаптер,
    # системный прокси. Чужое не трогаем.
    try:
        from app.core.vpn.engine import vpn_engine

        fixed = vpn_engine.restore_leftovers()
        if fixed:
            logs.info("Прибрано после прошлого запуска: " + ", ".join(fixed))
    except Exception as exc:  # noqa: BLE001
        logs.warn(f"Не удалось прибрать за прошлым запуском: {exc}")

    # Копии winws от проверки стратегий, если программа упала посреди неё:
    # они держат фильтры перехвата и память. Снимаем только свои.
    try:
        parallel.cleanup_leftovers()
    except Exception as exc:  # noqa: BLE001
        logs.warn(f"Не удалось прибрать за проверкой стратегий: {exc}")

    step("Проверка файлов ядра…", 0.15)
    if paths.is_frozen():
        try:
            updater.restore_core_from_bundle()
        except (OSError, RuntimeError) as exc:
            logs.warn(f"Не удалось установить встроенное ядро: {exc}")
    if not paths.core_is_valid():
        logs.warn(f"Ядро zapret не найдено в {paths.core_dir()}")
    lists.ensure_user_lists()
    # Службу, снятую при прошлой проверке, поднимаем после обновления файлов.
    threading.Thread(target=parallel.restore_interrupted, daemon=True,
                     name="restore-after-check").start()
    updater.uninstall_leftovers()

    step("Сборка интерфейса…", 0.45)
    from app.ui.window import MainWindow

    window = MainWindow(on_progress=step)
    # Собираем все страницы сразу: иначе первое открытие каждой вкладки
    # заметно подвисает, а недостроенные виджеты мигают отдельными окнами.
    window.build_all_pages()

    step("Готово", 1.0)
    server = _start_ipc_server(window)
    application.setProperty("ipc_server", server)

    if splash is not None:
        # Небольшая пауза, иначе полоса не успевает доехать и это заметно.
        QTimer.singleShot(220, splash.finish)
        QTimer.singleShot(240, window.show)
    elif not start_hidden:
        window.show()

    return application.exec()


if __name__ == "__main__":
    sys.exit(main())
