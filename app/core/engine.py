"""Запуск и остановка zapret: как обычный процесс либо как служба Windows.

Два режима отличаются временем жизни:
  * ``process`` — winws.exe живёт, пока открыто приложение;
  * ``service`` — служба ``zapret`` работает всегда, в том числе до входа
    в систему и после перезагрузки.
"""

from __future__ import annotations

import subprocess
import threading
import time
import winreg
from dataclasses import dataclass
from typing import Callable

from app.core import logs, paths, strategies, winapi
from app.core.constants import (
    SERVICE_DESCRIPTION,
    SERVICE_DISPLAY,
    SERVICE_NAME,
    SERVICE_REG_PATH,
    SERVICE_REG_VALUE,
    WINDIVERT_SERVICES,
    WINWS_EXES,
)
from app.core.strategies import Strategy

MODE_PROCESS = "process"
MODE_SERVICE = "service"

# Строки вывода winws, которые в журнал не пишем: см. _pump_output.
WINWS_NOISE = ("Loading hostlist", "Loading ipset", "loading plain text list")


@dataclass(frozen=True)
class Status:
    running: bool
    mode: str                    # process | service | none
    strategy_id: str = ""
    pid: int | None = None
    external: bool = False       # запущено не нашим приложением
    detail: str = ""

    @property
    def mode_label(self) -> str:
        if not self.running:
            return "остановлено"
        if self.mode == MODE_SERVICE:
            return "служба Windows"
        return "процесс" + (" (внешний)" if self.external else "")


class EngineError(RuntimeError):
    pass


class Engine:
    """Единая точка управления обходом."""

    def __init__(self) -> None:
        self._process: subprocess.Popen[bytes] | None = None
        self._process_strategy: str = ""
        self._reader: threading.Thread | None = None
        self._lock = threading.RLock()
        self._started_at: float = 0.0
        # Пока идёт проверка стратегий, обход принадлежит ей. Любой чужой
        # запуск или остановка снимает все winws.exe — и проверочные копии
        # вместе с ними, поэтому без её ключа они отклоняются.
        self._test_token: object | None = None
        # Запуск и остановка идут строго по одному. Иначе проверка могла
        # начаться посреди чужого запуска (и служба появлялась бы прямо во
        # время замеров), а два «Применить» подряд удаляли друг у друга
        # службу. _lock для этого не годится: его на мгновение берёт
        # status(), который опрашивается постоянно.
        self._op_lock = threading.RLock()
        self.on_state_change: Callable[[], None] | None = None

    # --- проверка стратегий ------------------------------------------------

    @property
    def testing(self) -> bool:
        return self._test_token is not None

    def exclusive(self) -> threading.RLock:
        """Ничего не запускать и не останавливать, пока держим: with engine.exclusive()."""
        return self._op_lock

    def begin_test(self) -> object:
        """Захватить обход на время проверки. Возвращает ключ для start/stop.

        Запуск или остановка, которые уже идут, сначала доделываются.
        """
        with self._op_lock, self._lock:
            if self._test_token is not None:
                raise EngineError("Проверка стратегий уже идёт.")
            token = object()
            self._test_token = token
        self._notify()
        return token

    def end_test(self, token: object) -> None:
        with self._lock:
            if self._test_token is token:
                self._test_token = None
        self._notify()

    def _check_owner(self, token: object | None) -> None:
        if self._test_token is not None and token is not self._test_token:
            raise EngineError("Идёт проверка стратегий — подождите несколько секунд.")

    # --- состояние -------------------------------------------------------

    def status(self) -> Status:
        if self._test_token is not None:
            # Проверочные копии winws — не работающий обход, а часть проверки.
            return Status(running=False, mode="none", detail="идёт проверка стратегий")
        state = winapi.service_state(SERVICE_NAME)
        if state in ("running", "start_pending"):
            return Status(
                running=True,
                mode=MODE_SERVICE,
                strategy_id=self.service_strategy() or "",
                detail="служба запущена",
            )

        with self._lock:
            process = self._process
            strategy_id = self._process_strategy
        if process is not None and process.poll() is None:
            return Status(
                running=True,
                mode=MODE_PROCESS,
                strategy_id=strategy_id,
                pid=process.pid,
            )

        for name in WINWS_EXES:
            external = winapi.find_processes(name)
            if external:
                return Status(
                    running=True,
                    mode=MODE_PROCESS,
                    strategy_id="",
                    pid=external[0],
                    external=True,
                    detail=f"{name} запущен вне приложения",
                )

        detail = ""
        if state is not None:
            detail = f"служба установлена, состояние: {state}"
        return Status(running=False, mode="none", detail=detail)

    def uptime_seconds(self) -> int:
        if not self._started_at:
            return 0
        return int(time.time() - self._started_at)

    def service_installed(self) -> bool:
        return winapi.service_exists(SERVICE_NAME)

    def service_strategy(self) -> str | None:
        return winapi.reg_read(
            winreg.HKEY_LOCAL_MACHINE, SERVICE_REG_PATH, SERVICE_REG_VALUE
        )

    # --- запуск ----------------------------------------------------------

    def start(self, strategy: Strategy, mode: str, quick: bool = False,
              token: object | None = None) -> None:
        """quick — для автоподбора: не ждём лишнего и не трогаем драйвер.

        При переборе стратегий запуск и остановка повторяются два десятка раз,
        и каждая лишняя секунда превращается в полминуты ожидания.
        """
        with self._op_lock:
            self._check_owner(token)
            self._start(strategy, mode, quick, token)

    def _start(self, strategy: Strategy, mode: str, quick: bool,
               token: object | None) -> None:
        if not paths.core_is_valid():
            raise EngineError(
                "Файлы ядра zapret отсутствуют или повреждены. "
                "Переустановите программу или восстановите ядро на вкладке «Обновления»."
            )
        if not winapi.is_admin():
            raise EngineError(
                "Нужны права администратора: WinDivert загружает драйвер режима ядра."
            )

        self.stop(quiet=True, keep_driver=quick, token=token)
        winapi.enable_tcp_timestamps()

        if mode == MODE_SERVICE:
            self._start_service(strategy)
        else:
            self._start_process(strategy, quick=quick)

        self._started_at = time.time()
        self._notify()

    def _start_process(self, strategy: Strategy, quick: bool = False) -> None:
        command = strategies.build_command_line(strategy)
        logs.info(f"Запуск процесса: стратегия «{strategy.title}»")
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        try:
            process = subprocess.Popen(
                command,
                cwd=str(paths.bin_dir()),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                startupinfo=startupinfo,
                creationflags=winapi.CREATE_NO_WINDOW,
            )
        except OSError as exc:
            raise EngineError(f"Не удалось запустить {paths.winws_path().name}: {exc}") from exc

        with self._lock:
            self._process = process
            self._process_strategy = strategy.id

        self._reader = threading.Thread(
            target=self._pump_output, args=(process,), daemon=True
        )
        self._reader.start()

        # Даём процессу мгновение упасть, если аргументы неверные. Ждём не
        # «на всякий случай», а ровно до падения: живой winws стартует сразу.
        deadline = time.time() + (0.5 if quick else 1.2)
        while time.time() < deadline:
            if process.poll() is not None:
                break
            time.sleep(0.1)
        if process.poll() is not None:
            with self._lock:
                self._process = None
            raise EngineError(
                f"{paths.winws_path().name} завершился сразу после запуска (код {process.returncode}). "
                "Подробности — в журнале."
            )

    def _pump_output(self, process: subprocess.Popen[bytes]) -> None:
        stream = process.stdout
        if stream is None:
            return
        try:
            for raw in iter(stream.readline, b""):
                line = winapi.decode_console(raw).rstrip()
                # На каждый список winws пишет три строки: «Loading…»,
                # «loading plain text list» и «Loaded N». Смысл только в
                # последней, а при автоподборе списки грузятся десятки раз.
                if line and not line.startswith(WINWS_NOISE):
                    logs.write(line, "WINWS")
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass
            code = process.poll()
            if code not in (None, 0):
                logs.warn(f"winws завершился с кодом {code}")
            self._notify()

    def _start_service(self, strategy: Strategy) -> None:
        command = strategies.build_command_line(strategy)
        logs.info(f"Установка службы: стратегия «{strategy.title}»")
        try:
            winapi.service_stop(SERVICE_NAME)
            winapi.service_delete(SERVICE_NAME)
        except winapi.ServiceError:
            pass

        # Windows может держать удалённую службу до закрытия последнего
        # дескриптора — коротко подождём, иначе CreateService вернёт 1072.
        for _ in range(12):
            if not winapi.service_exists(SERVICE_NAME):
                break
            time.sleep(0.25)

        try:
            winapi.service_create(
                SERVICE_NAME, SERVICE_DISPLAY, command,
                description=SERVICE_DESCRIPTION, autostart=True,
            )
            winapi.reg_write(
                winreg.HKEY_LOCAL_MACHINE, SERVICE_REG_PATH,
                SERVICE_REG_VALUE, strategy.id,
            )
            winapi.service_start(SERVICE_NAME)
        except winapi.ServiceError as exc:
            raise EngineError(str(exc)) from exc

        time.sleep(1.0)
        state = winapi.service_state(SERVICE_NAME)
        if state not in ("running", "start_pending"):
            raise EngineError(
                "Служба установлена, но не запустилась. "
                "Проверьте диагностику — обычно мешает другой обходчик DPI."
            )

    # --- остановка -------------------------------------------------------

    def stop(self, quiet: bool = False, remove_service: bool = True,
             keep_driver: bool = False, token: object | None = None) -> None:
        """keep_driver — не выгружать WinDivert: пригодится через секунду.

        Выгрузка и повторная загрузка драйвера занимают больше времени, чем
        сам запуск, а при автоподборе стратегия меняется каждые пару секунд.
        """
        with self._op_lock:
            self._check_owner(token)
            self._stop(quiet, remove_service, keep_driver)

    def _stop(self, quiet: bool, remove_service: bool, keep_driver: bool) -> None:
        stopped_something = False

        with self._lock:
            process = self._process
            self._process = None
            self._process_strategy = ""
        if process is not None and process.poll() is None:
            stopped_something = True
            try:
                process.terminate()
                process.wait(timeout=6)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    process.kill()
                except OSError:
                    pass

        if winapi.service_exists(SERVICE_NAME):
            stopped_something = True
            try:
                winapi.service_stop(SERVICE_NAME)
                if remove_service:
                    winapi.service_delete(SERVICE_NAME)
            except winapi.ServiceError as exc:
                if not quiet:
                    raise EngineError(str(exc)) from exc

        for name in WINWS_EXES:
            if winapi.process_running(name):
                stopped_something = True
                winapi.kill_processes(name)

        if not keep_driver:
            self._cleanup_windivert()
        self._started_at = 0.0

        if stopped_something and not quiet:
            logs.info("Обход остановлен")
        self._notify()

    def _cleanup_windivert(self) -> None:
        """Драйвер иногда остаётся висеть и мешает следующему запуску."""
        if any(winapi.process_running(name) for name in WINWS_EXES):
            return
        for name in WINDIVERT_SERVICES:
            if not winapi.service_exists(name):
                continue
            try:
                winapi.service_stop(name, timeout=6)
                winapi.service_delete(name)
            except winapi.ServiceError:
                continue

    def restart(self, strategy: Strategy, mode: str, token: object | None = None) -> None:
        with self._op_lock:
            self.stop(quiet=True, token=token)
            self.start(strategy, mode, token=token)

    # --- служебное -------------------------------------------------------

    def _notify(self) -> None:
        callback = self.on_state_change
        if callback is not None:
            try:
                callback()
            except Exception:  # noqa: BLE001
                pass

    def shutdown(self, stop_running: bool) -> None:
        """Вызывается при выходе из приложения."""
        if self._test_token is not None:
            # Выход посреди проверки. Служба на её время удалена, и вернуть
            # её может только сама проверка — отменяем и ждём, пока она
            # уберёт копии winws и поставит обход как был.
            from app.core import parallel

            if not parallel.cancel_active(timeout=20.0, quitting=True):
                logs.warn("Проверка стратегий не завершилась вовремя — снимаю её копии")
                parallel.kill_running()
                # Службу вернёт следующий запуск: см. parallel.restore_interrupted.
                return
        if stop_running:
            self.stop(quiet=True)
            return
        # Служба переживает выход, а дочерний процесс — нет.
        with self._lock:
            process = self._process
        if process is not None and process.poll() is None:
            logs.info("Приложение закрыто, останавливаю winws.exe")
            self.stop(quiet=True)


engine = Engine()
