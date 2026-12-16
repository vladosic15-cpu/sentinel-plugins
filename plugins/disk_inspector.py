"""
Инспектор диска — плагин для Sentinel OS.

Показывает то, что рядом с сортировщиком важнее всего: сколько места
осталось на дисках, сколько занимают карантин и буфер сортировщика,
какие крупные файлы лежат в «Загрузках». Карантин и буфер чистятся
из плагина — но только после предпросмотра: сначала видно список
файлов и освобождаемый объём, потом кнопка «Удалить».

Зачем: размер карантина растёт молча. Сортировщик убирает оттуда
файлы только по своему расписанию, а «Загрузки» тем временем
продолжают наполняться — и через месяц окажется, что десять
гигабайт заняты копиями файлов, о которых никто не помнит.

Что плагин НЕ делает: не удаляет ничего без подтверждения и не
трогает файлы вне карантина и буфера сортировщика. Крупные файлы
в «Загрузках» только показываются — удалять их пользователь должен
сам, в проводнике.

Потоки: обход папок и опрос дисков идут в рабочем потоке
(на большой «Загрузках» это секунды), результат приходит в главный
поток через Signal.
"""
from __future__ import annotations

import os
import shutil
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import psutil
from PySide6.QtCore import Qt, QObject, QRectF, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QPushButton, QSlider, QVBoxLayout, QWidget,
)

from core.config import CONFIG
from core.logger import log
from core.paths import APP_DATA, DOWNLOADS, QUARANTINE_DIR, RECENT_DIR
from plugins.base import SentinelPlugin
from shiboken6 import isValid


FILENAME = "disk_inspector.py"

DEFAULTS = {
    "days": 30,          # возраст файлов в карантине, которые можно чистить
    "depth": 1,          # глубина обхода папок при поиске крупных файлов
    "big_mb": 200,       # от какого размера файл считается крупным
    "big_rows": 15,      # сколько крупных файлов показывать
    "auto_scan": True,   # сканировать при открытии страницы
    "extra_dir": "",     # вторая папка для обзора (по умолчанию пусто)
}

# Сколько файлов помнить из последнего сканирования. Превью чистит
# только их, и держать в памяти список на сотни тысяч записей незачем.
KEEP_FILES = 800


def _alive(widget) -> bool:
    """Живой ли виджет.

    Сканирование идёт в рабочем потоке, а результат приходит в главный
    уже после того, как страницу могли закрыть (выгрузка плагина,
    Hot-Reload). Обращение к удалённому виджету роняет программу
    сообщением «Internal C++ object already deleted».
    """
    return widget is not None and isValid(widget)


def _sorter():
    """Живой объект автосортировщика ядра (или None).

    Нужен, чтобы чистка карантина и буфера не шла вразрез с его циклами:
    он может прямо сейчас разбирать буфер, и удалённый из-под него файл
    даст ошибку в журнале программы.
    """
    try:
        from core.sorter import sorter

        return sorter
    except Exception:
        return None


@contextmanager
def _sorter_idle():
    """Не даёт сортировщику трогать папки, пока мы их чистим.

    Берём тот же замок файловых операций, которым пользуется сам
    сортировщик: пока он в работе, мы ждём (не больше пяти секунд),
    потом действуем сами. Замок берётся через getattr: если в следующей
    версии программы его переименуют, плагин продолжит работать — просто
    без этой защиты, а не с ошибкой.
    """
    lock = getattr(_sorter(), "_fs_lock", None)
    if lock is None:
        yield False
        return
    taken = False
    try:
        taken = lock.acquire(timeout=5)
    except Exception:
        taken = False
    try:
        yield taken
    finally:
        if taken:
            try:
                lock.release()
            except Exception:
                pass


def human_bytes(n) -> str:
    """Байты в читаемую строку."""
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "—"
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if abs(n) < 1024 or unit == "ТБ":
            if unit == "Б":
                return f"{int(n)} {unit}"
            return f"{n:.1f} {unit}"
        n /= 1024
    return "—"


def dir_files(root: Path, limit: int = KEEP_FILES) -> dict:
    """Размер, количество и список файлов папки.

    Обход в один поток и без сортировки на ходу: список нужен
    для предпросмотра, а не для отчёта, и на десяти тысячах файлов
    сортировка каждого нового стоит дороже самого обхода.
    """
    info = {"size": 0, "count": 0, "oldest": None, "newest": None,
            "files": [], "missing": False}
    root = Path(root)
    if not root.exists():
        info["missing"] = True
        return info
    try:
        for entry in root.rglob("*"):
            try:
                if not entry.is_file():
                    continue
                st = entry.stat()
            except OSError:
                continue
            info["size"] += st.st_size
            info["count"] += 1
            oldest = info["oldest"]
            newest = info["newest"]
            info["oldest"] = st.st_mtime if oldest is None else min(oldest, st.st_mtime)
            info["newest"] = st.st_mtime if newest is None else max(newest, st.st_mtime)
            if len(info["files"]) < limit:
                info["files"].append((str(entry), st.st_size, st.st_mtime))
    except OSError as e:
        log.warn(f"[ДИСК] Папка {root} обойдена не полностью: {e}")
    return info


class _DiskSignals(QObject):
    scan_done = Signal(object)


class _Bar(QWidget):
    """Полоска заполнения диска.

    Своя отрисовка, а не QProgressBar: у QProgressBar в теме Sentinel OS
    оформления нет, и он рисуется системным стилем — светлым
    прямоугольником посреди тёмной карточки.
    """

    def __init__(self, parent=None, theme: dict = None):
        super().__init__(parent)
        self._value = 0.0
        self._theme = theme or {}
        self.setFixedHeight(6)
        self.setMinimumWidth(80)

    def set_value(self, value: float):
        self._value = max(0.0, min(1.0, float(value)))
        self.update()

    def set_theme(self, theme: dict):
        self._theme = theme or {}
        self.update()

    def paintEvent(self, event):
        t = self._theme or {}
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        w, h = self.width(), self.height()
        radius = h / 2.0
        track = QColor(t.get("bg_raise", "#161d2b"))
        path = QPainterPath()
        path.addRoundedRect(QRectF(0, 0, w, h), radius, radius)
        p.fillPath(path, track)

        if self._value <= 0:
            return
        # Цвет меняется по мере заполнения: зелёный акцент темы до 85 %,
        # предупреждение до 95 %, дальше — опасность. Так забитый диск
        # видно, не читая цифры.
        if self._value >= 0.95:
            color = QColor(t.get("accent_danger", "#f43f5e"))
        elif self._value >= 0.85:
            color = QColor(t.get("accent_warn", "#f59e0b"))
        else:
            color = QColor(t.get("accent_primary", "#38bdf8"))

        fill = QPainterPath()
        fill.addRoundedRect(QRectF(0, 0, max(h, w * self._value), h),
                            radius, radius)
        p.fillPath(fill, color)
        p.end()


class _DeletePreview(QDialog):
    """Окно предпросмотра: список файлов, объём и выбор действия.

    Действий может быть два. Удаление — единственное, что есть в карантине:
    файл оттуда уже отложен как подозрительный. У буфера файлы другие —
    они ещё не разложены, и самый частый случай не «удалить», а «отпустить
    обратно»: сортировщик унёс из «Загрузок» файл, с которым ещё работают.
    """

    def __init__(self, parent, title: str, subtitle: str, files: list,
                 theme: dict = None, allow_return: bool = False):
        super().__init__(parent)
        self.setObjectName("Root")
        self.setModal(True)
        self.setMinimumSize(620, 460)
        self.setWindowTitle(title)
        self._theme = theme or {}
        self.enabled_paths: list = []
        # Что выбрал пользователь: "cancel", "delete" или "return".
        self.choice = "cancel"

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        head = QFrame()
        head.setObjectName("DialogHead")
        head.setAttribute(Qt.WA_StyledBackground, True)
        hl = QVBoxLayout(head)
        hl.setContentsMargins(18, 12, 18, 12)
        hl.setSpacing(4)
        t = QLabel(title)
        t.setObjectName("CardTitle")
        hl.addWidget(t)
        s = QLabel(subtitle)
        s.setObjectName("CardHint")
        s.setWordWrap(True)
        hl.addWidget(s)
        outer.addWidget(head)

        self._list = QListWidget()
        self._list.setObjectName("PreviewList")
        total = 0
        for path, size, mtime in files:
            total += size
            when = datetime.fromtimestamp(mtime).strftime("%d.%m.%Y")
            item = QListWidgetItem(f"{when}   {human_bytes(size):>10}   "
                                   f"{Path(path).name}")
            item.setToolTip(path)
            self._list.addItem(item)
            self.enabled_paths.append(path)
        if not files:
            self._list.addItem(QListWidgetItem("Нечего удалять — файлов нет."))
        outer.addWidget(self._list, 1)

        foot = QFrame()
        foot.setObjectName("DialogFoot")
        foot.setAttribute(Qt.WA_StyledBackground, True)
        fl = QHBoxLayout(foot)
        fl.setContentsMargins(18, 10, 18, 10)
        fl.setSpacing(10)

        info = QLabel(f"Файлов: {len(files)} · общий объём: "
                      f"{human_bytes(total)}")
        info.setObjectName("RowValue")
        fl.addWidget(info)
        fl.addStretch(1)

        btn_cancel = QPushButton("Отмена")
        btn_cancel.setObjectName("GhostBtn")
        btn_cancel.setCursor(Qt.PointingHandCursor)
        btn_cancel.clicked.connect(self.reject)
        fl.addWidget(btn_cancel)

        if allow_return:
            btn_back = QPushButton("Вернуть в «Загрузки»")
            btn_back.setObjectName("GhostBtn")
            btn_back.setCursor(Qt.PointingHandCursor)
            btn_back.setToolTip("Файл вернётся в папку «Загрузки» "
                                "и останется целым")
            btn_back.setEnabled(bool(files))
            btn_back.clicked.connect(lambda: self._choose("return"))
            fl.addWidget(btn_back)

        self.btn_ok = QPushButton(f"Удалить: {len(files)}")
        self.btn_ok.setObjectName("DangerBtn")
        self.btn_ok.setCursor(Qt.PointingHandCursor)
        self.btn_ok.setEnabled(bool(files))
        self.btn_ok.clicked.connect(lambda: self._choose("delete"))
        fl.addWidget(self.btn_ok)

        outer.addWidget(foot)

    def _choose(self, kind: str):
        self.choice = kind
        self.accept()


class DiskInspectorPlugin(SentinelPlugin):
    NAME        = "Инспектор диска"
    VERSION     = "1.0"
    AUTHOR      = "Sentinel OS"
    DESCRIPTION = ("Место на дисках, вес карантина и буфера сортировщика, "
                   "крупные файлы в «Загрузках». Чистка — с предпросмотром")
    ICON        = "💾"

    HAS_PAGE     = True
    HAS_SETTINGS = True
    HOT_RELOAD   = True
    # События сортировщика: пока он работает в фоне, цифры на странице
    # устаревают за минуту. По ним плагин пересканирует папки сам.
    LISTENS_EVENTS = ["file_sorted", "file_buffered", "duplicate_removed",
                      "sorter_toggled"]

    def __init__(self):
        self._app = None
        self._sig = _DiskSignals()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._scanning = False
        self._scan_thread = None
        self._data = {}
        self._theme: dict = {}
        # Что изменилось у сортировщика с прошлого сканирования и когда
        # мы сканировали в последний раз: по этим двум числам решается,
        # нужен ли новый проход (см. on_tick).
        self._dirty = False
        self._last_scan_ts = 0.0

        self._page = None
        self._disks_host = None
        self._quar_size = None
        self._quar_hint = None
        self._recent_size = None
        self._recent_hint = None
        self._big_list = None
        self._status = None
        self._settings_host = None
        self._field_extra = None
        self._btn_quar = None
        self._btn_recent = None

    # ── Жизненный цикл ──────────────────────────────────────────────────
    def on_load(self, app):
        self._app = app
        self._sig.scan_done.connect(self._on_scan_done)
        # Первое сканирование сразу: страница может открыться в любой
        # момент, и цифры уже должны быть готовы.
        if self._cfg().get("auto_scan", DEFAULTS["auto_scan"]):
            self.scan()

    def on_unload(self):
        self._stop.set()
        try:
            self._sig.scan_done.disconnect()
        except Exception:
            pass
        self._page = None
        self._disks_host = None
        self._quar_size = None
        self._quar_hint = None
        self._recent_size = None
        self._recent_hint = None
        self._big_list = None
        self._status = None
        self._settings_host = None
        self._field_extra = None
        self._btn_quar = None
        self._btn_recent = None
        self._app = None

    def on_tick(self):
        """Раз в секунду: обновляем цифры, но не чаще раза в 20 секунд.

        Сортировщик работает сам по себе: он переносит файлы из «Загрузок»
        в буфер, вызревает их в папки категорий и убирает за собой. Если
        не слушать его события, страница показывала бы состояние на момент
        открытия — а это как раз то, ради чего в неё смотрят.
        Автообход при этом остаётся редким: каждое сканирование — это
        чтение диска, и гонять его на каждое событие нельзя.
        """
        if self._page is None or not self._page.isVisible():
            return
        if self._scanning:
            return
        now = time.time()
        if self._dirty and now - self._last_scan_ts > 20:
            self._dirty = False
            self.scan()
            return
        # Плюс редкий страховочный проход, даже если событий не было:
        # сортировщик может работать с версией программы, где этих
        # событий ещё нет.
        if now - self._last_scan_ts > 120:
            self.scan()

    def on_event(self, name: str, data: dict):
        """События сортировщика: помечаем цифры устаревшими.

        Само сканирование запускается из on_tick: здесь мы в потоке
        шины, и обход папок прямо в обработчике задержал бы того, кто
        событие испустил.
        """
        self._dirty = True

    # ── Сканирование ────────────────────────────────────────────────────
    def scan(self):
        """Запускает сканирование в рабочем потоке."""
        with self._lock:
            if self._scanning:
                return
            self._scanning = True
        self._stop.clear()
        self._scan_thread = threading.Thread(target=self._scan_worker,
                                             daemon=True)
        self._scan_thread.start()
        if _alive(self._status):
            self._status.setText("Сканирование…")

    def _scan_worker(self):
        started = time.time()
        data = {"disks": [], "quarantine": {}, "recent": {}, "big": [],
                "files": {"quarantine": [], "recent": []},
                "took": 0.0}
        try:
            data["disks"] = self._collect_disks()
            q = dir_files(QUARANTINE_DIR)
            r = dir_files(RECENT_DIR)
            data["quarantine"] = {k: q[k] for k in
                                  ("size", "count", "oldest", "newest", "missing")}
            data["recent"] = {k: r[k] for k in
                              ("size", "count", "oldest", "newest", "missing")}
            data["files"]["quarantine"] = q["files"]
            data["files"]["recent"] = r["files"]
            data["big"] = self._collect_big()
        except Exception as e:
            log.warn(f"[ДИСК] Сканирование прервано: {e}")
        data["took"] = time.time() - started
        data["at"] = datetime.now().strftime("%H:%M:%S")
        if not self._stop.is_set():
            self._sig.scan_done.emit(data)

    @staticmethod
    def _collect_disks() -> list:
        """Занято/свободно по каждому подключённому диску."""
        out = []
        try:
            parts = psutil.disk_partitions(all=False)
        except Exception as e:
            log.warn(f"[ДИСК] Список дисков недоступен: {e}")
            return out
        for p in parts:
            try:
                usage = psutil.disk_usage(p.mountpoint)
            except (PermissionError, OSError):
                # Пустой кард-ридер и привод без диска отвечают ошибкой —
                # это не поломка, такой диск просто пропускаем.
                continue
            out.append({
                "mount": p.mountpoint,
                "fs": p.fstype,
                "total": usage.total,
                "free": usage.free,
                "used": usage.used,
                "percent": usage.percent,
            })
        out.sort(key=lambda d: d["mount"])
        return out

    def _collect_big(self) -> list:
        """Крупные файлы в «Загрузках» и дополнительной папке."""
        state = self._cfg()
        depth = int(state.get("depth", DEFAULTS["depth"]))
        threshold = int(state.get("big_mb", DEFAULTS["big_mb"])) * 1024 * 1024
        rows = int(state.get("big_rows", DEFAULTS["big_rows"]))

        roots = [DOWNLOADS]
        extra = str(state.get("extra_dir", DEFAULTS["extra_dir"]) or "").strip()
        if extra:
            extra_path = Path(extra).expanduser()
            if extra_path.exists() and extra_path.is_dir():
                roots.append(extra_path)

        found = []
        for root in roots:
            found.extend(self._walk_big(Path(root), depth, threshold))
            if self._stop.is_set():
                break
        found.sort(key=lambda item: item[1], reverse=True)
        return found[:rows]

    @staticmethod
    def _walk_big(root: Path, depth: int, threshold: int) -> list:
        """Ищет файлы крупнее порога до указанной глубины.

        Обход своей рекурсией, а не rglob: os.scandir отдаёт размер
        файла без отдельного stat (он есть в записи каталога), и на
        папке в десять тысяч файлов это разница в разы.
        """
        out = []
        if not root.exists():
            return out

        def walk(folder: Path, level: int):
            try:
                with os.scandir(folder) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if level < depth:
                                    walk(Path(entry.path), level + 1)
                                continue
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if st.st_size >= threshold:
                            out.append((entry.path, st.st_size, st.st_mtime))
            except OSError:
                return

        walk(root, 0)
        return out

    def _on_scan_done(self, data: dict):
        with self._lock:
            self._scanning = False
        self._data = data
        self._last_scan_ts = time.time()
        self._refresh_disks(data.get("disks") or [])
        self._refresh_quarantine(data.get("quarantine") or {})
        self._refresh_recent(data.get("recent") or {})
        self._refresh_big(data.get("big") or [])
        if _alive(self._status):
            self._status.setText(
                f"Обновлено {data.get('at', '—')} · "
                f"сканирование {data.get('took', 0):.1f} с · "
                f"{self._sorter_state()}"
            )

    @staticmethod
    def _sorter_state() -> str:
        """Состояние автосортировщика для строки состояния.

        Без него непонятно, отчего цифры меняются сами: буфер и карантин
        разбирает именно он, и пользователь должен видеть, включён ли он
        и с каким интервалом.
        """
        if not CONFIG.sorter_enabled:
            return "автосортировщик выключен"
        interval = int(getattr(CONFIG, "sorter_interval_sec", 60) or 60)
        return f"автосортировщик включён, цикл каждые {interval} с"

    # ── Отрисовка данных ────────────────────────────────────────────────
    def _refresh_disks(self, disks: list):
        host = self._disks_host
        if not _alive(host):
            return
        lay = host.layout()
        while lay.count():
            item = lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()

        if not disks:
            lbl = QLabel("Диски не найдены.")
            lbl.setObjectName("CardHint")
            lay.addWidget(lbl)
            return

        last = len(disks) - 1
        for i, d in enumerate(disks):
            row = QFrame()
            row.setObjectName("RowLast" if i == last else "Row")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(12, 8, 12, 8)
            rl.setSpacing(12)

            left = QVBoxLayout()
            left.setSpacing(2)
            name = QLabel(f"{d['mount'].rstrip(os.sep) or d['mount']}  ·  {d['fs']}")
            name.setObjectName("RowLabel")
            left.addWidget(name)

            hint = QLabel(f"свободно {human_bytes(d['free'])} из "
                          f"{human_bytes(d['total'])}")
            hint.setObjectName("RowHint")
            left.addWidget(hint)
            rl.addLayout(left, 1)

            bar = _Bar(row, self._theme)
            bar.setFixedWidth(180)
            bar.set_value(d["percent"] / 100.0)
            rl.addWidget(bar)

            val = QLabel(f"{d['percent']:.0f}%")
            val.setObjectName("RowValue")
            val.setMinimumWidth(48)
            val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            rl.addWidget(val)

            lay.addWidget(row)

    @staticmethod
    def _age_text(mtime) -> str:
        if not mtime:
            return "—"
        days = int((time.time() - mtime) / 86400)
        stamp = datetime.fromtimestamp(mtime).strftime("%d.%m.%Y")
        if days <= 0:
            return f"{stamp} (сегодня)"
        return f"{stamp} ({days} дн. назад)"

    def _refresh_quarantine(self, info: dict):
        if not _alive(self._quar_size):
            return
        if info.get("missing"):
            self._quar_size.setText("папки нет")
            self._quar_hint.setText("Карантин ещё не создавался.")
            if _alive(self._btn_quar):
                self._btn_quar.setEnabled(False)
            return
        self._quar_size.setText(human_bytes(info.get("size", 0)))
        self._quar_hint.setText(
            f"файлов: {info.get('count', 0)} · самый старый: "
            f"{self._age_text(info.get('oldest'))}"
        )
        if _alive(self._btn_quar):
            self._btn_quar.setEnabled(bool(info.get("count")))

    def _refresh_recent(self, info: dict):
        if not _alive(self._recent_size):
            return
        if info.get("missing"):
            self._recent_size.setText("папки нет")
            self._recent_hint.setText("Буфер ещё не создавался.")
            if _alive(self._btn_recent):
                self._btn_recent.setEnabled(False)
            return
        self._recent_size.setText(human_bytes(info.get("size", 0)))
        self._recent_hint.setText(
            f"файлов: {info.get('count', 0)} · самый старый: "
            f"{self._age_text(info.get('oldest'))}"
        )
        if _alive(self._btn_recent):
            self._btn_recent.setEnabled(bool(info.get("count")))

    def _refresh_big(self, items: list):
        if not _alive(self._big_list):
            return
        self._big_list.clear()
        if not items:
            self._big_list.addItem(QListWidgetItem(
                "Крупных файлов нет — либо папка «Загрузки» пуста, "
                "либо порог размера слишком высокий (он меняется "
                "в настройках плагина)."
            ))
            return
        for path, size, mtime in items:
            when = datetime.fromtimestamp(mtime).strftime("%d.%m.%Y")
            item = QListWidgetItem(
                f"{human_bytes(size):>10}   {when}   {Path(path).name}"
            )
            item.setToolTip(path)
            self._big_list.addItem(item)

    # ── Страница ────────────────────────────────────────────────────────
    def get_page_widget(self, parent):
        page = QWidget(parent)
        self._page = page
        v = QVBoxLayout(page)
        v.setContentsMargins(*CONFIG.margins(24, 20, 24, 20))
        v.setSpacing(CONFIG.spacing(12))

        title = QLabel(self.NAME)
        title.setObjectName("PageTitle")
        v.addWidget(title)

        sub = QLabel(
            "Место на дисках, вес карантина и буфера сортировщика, "
            "крупные файлы в «Загрузках». Чистка удаляет только то, "
            "что показано в предпросмотре."
        )
        sub.setObjectName("PageSubtitle")
        sub.setWordWrap(True)
        v.addWidget(sub)

        head = QHBoxLayout()
        cap = QLabel("ДИСКИ")
        cap.setObjectName("SectionLabel")
        head.addWidget(cap)
        head.addStretch()

        btn_scan = QPushButton("Обновить")
        btn_scan.setObjectName("AccentBtn")
        btn_scan.setCursor(Qt.PointingHandCursor)
        btn_scan.clicked.connect(self.scan)
        head.addWidget(btn_scan)

        self._status = QLabel("")
        self._status.setObjectName("CardHint")
        head.addWidget(self._status)
        v.addLayout(head)

        disks_card = QFrame()
        disks_card.setObjectName("Card")
        self._disks_host = QWidget(disks_card)
        dl = QVBoxLayout(self._disks_host)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(0)
        card_lay = QVBoxLayout(disks_card)
        card_lay.setContentsMargins(0, 0, 0, 0)
        card_lay.addWidget(self._disks_host)
        v.addWidget(disks_card)

        # ── Карантин и буфер ────────────────────────────────────────────
        row_cards = QHBoxLayout()
        row_cards.setSpacing(CONFIG.spacing(12))

        self._quar_size, card_q, self._quar_hint = self._storage_card(
            "КАРАНТИН", "Вынесенные файлы лежат здесь, пока их не уберёт "
                        "сортировщик или эта кнопка.")
        self._btn_quar = QPushButton("Проверить карантин…")
        self._btn_quar.setObjectName("GhostBtn")
        self._btn_quar.setCursor(Qt.PointingHandCursor)
        self._btn_quar.clicked.connect(
            lambda: self._preview_delete("quarantine"))
        card_q.layout().addWidget(self._btn_quar)
        row_cards.addWidget(card_q, 1)

        self._recent_size, card_r, self._recent_hint = self._storage_card(
            "БУФЕР СОРТИРОВЩИКА", "Свежие файлы из «Загрузок» ждут в буфере, "
                                  "пока не перестанут меняться.")
        self._btn_recent = QPushButton("Проверить буфер…")
        self._btn_recent.setObjectName("GhostBtn")
        self._btn_recent.setCursor(Qt.PointingHandCursor)
        self._btn_recent.clicked.connect(lambda: self._preview_delete("recent"))
        card_r.layout().addWidget(self._btn_recent)
        row_cards.addWidget(card_r, 1)

        v.addLayout(row_cards)

        # ── Крупные файлы ───────────────────────────────────────────────
        head2 = QLabel("КРУПНЫЕ ФАЙЛЫ В «ЗАГРУЗКАХ»")
        head2.setObjectName("SectionLabel")
        v.addWidget(head2)

        self._big_list = QListWidget()
        self._big_list.setSelectionMode(QListWidget.NoSelection)
        self._big_list.setFocusPolicy(Qt.NoFocus)
        self._big_list.setToolTip("Полный путь — в подсказке строки. "
                                  "Удаление — в проводнике")
        v.addWidget(self._big_list, 1)

        hint = QLabel("Порог размера и глубину обхода можно поменять "
                      "в «Настройках» плагина.")
        hint.setObjectName("CardHint")
        v.addWidget(hint)

        self.apply_theme(self._theme)
        # Данные могли быть собраны до создания страницы — показываем их
        # сразу, а не ждём следующего сканирования.
        if self._data:
            self._on_scan_done(self._data)
        return page

    def _storage_card(self, caption: str, hint_text: str):
        """Карточка «карантин» или «буфер»: подпись, объём, пояснение."""
        card = QFrame()
        card.setObjectName("Card")
        cv = QVBoxLayout(card)
        cv.setContentsMargins(16, 14, 16, 14)
        cv.setSpacing(6)

        cap = QLabel(caption)
        cap.setObjectName("MetricTitle")
        cv.addWidget(cap)

        size = QLabel("—")
        size.setObjectName("MetricValue")
        cv.addWidget(size)

        hint = QLabel(hint_text)
        hint.setObjectName("CardHint")
        hint.setWordWrap(True)
        cv.addWidget(hint)

        cv.addStretch()
        return size, card, hint

    # ── Чистка ──────────────────────────────────────────────────────────
    def _preview_delete(self, which: str):
        """Показывает список файлов к удалению и спрашивает подтверждение.

        Правило простое: сначала видно, что именно исчезнет и сколько
        это освободит. Удаление без предпросмотра в папке с файлами
        пользователя недопустимо — цена ошибки необратима.
        """
        files = ((self._data.get("files") or {}).get(which) or [])
        if not files:
            log.warn(f"[ДИСК] Превью пустое: {which}")
            return

        if which == "quarantine":
            days = int(self._cfg().get("days", DEFAULTS["days"]))
            edge = time.time() - days * 86400
            chosen = [f for f in files if f[2] <= edge]
            title = "Удалить файлы из карантина"
            if days > 0:
                subtitle = (f"Показаны файлы старше {days} дн. "
                            f"Более свежие остаются: их ещё может вернуть "
                            f"пользователь. Срок меняется в настройках.")
            else:
                subtitle = "Срок в настройках равен нулю — показан весь карантин."
            path = QUARANTINE_DIR
        else:
            chosen = list(files)
            title = "Что делать с буфером сортировщика"
            subtitle = ("Буфер — временное хранилище: сюда попадают файлы "
                        "из «Загрузок» на время докачки. «Вернуть в «Загрузки»» "
                        "отпускает файлы обратно — но сортировщик увидит их "
                        "снова на следующем цикле. «Удалить» убирает их "
                        "окончательно, без карантина.")
            path = RECENT_DIR

        if not chosen:
            # Отдельное сообщение вместо пустого окна: «нечего удалять» —
            # это результат, а не ошибка.
            from ui.widgets.dialog import SentinelDialog

            SentinelDialog.notify(
                self._page, "Удалять нечего",
                f"Среди файлов нет подходящих по сроку "
                f"({int(self._cfg().get('days', DEFAULTS['days']))} дн.). "
                "Уменьшите срок хранения в настройках плагина, "
                "если нужно удалить и свежие файлы.",
                theme=self._theme,
            )
            return

        dlg = _DeletePreview(self._page, title, subtitle, chosen, self._theme,
                             allow_return=(which == "recent"))
        if dlg.exec() != QDialog.Accepted:
            return
        if dlg.choice == "return":
            self._return_files(dlg.enabled_paths)
        else:
            self._delete_files(path, dlg.enabled_paths)

    @staticmethod
    def _unique_target(folder: Path, name: str) -> Path:
        """Имя, которого в папке ещё нет.

        Без этого возврат файла с существующим именем перезаписал бы
        тот файл, что уже лежит в «Загрузках».
        """
        target = folder / name
        if not target.exists():
            return target
        stem, suffix = Path(name).stem, Path(name).suffix
        i = 1
        while True:
            candidate = folder / f"{stem} ({i}){suffix}"
            if not candidate.exists():
                return candidate
            i += 1

    def _return_files(self, paths: list):
        """Возвращает файлы из буфера в «Загрузки».

        Сортировщик при этом стоит: без этого он может держать файл
        открытым. Куда файл попадёт дальше — его дело: буфер для того
        и нужен, чтобы дожидаться, пока файл перестанет меняться,
        а потом уехать в папку категории.
        """
        moved = 0
        failed = 0
        with _sorter_idle():
            for p in paths:
                src = Path(p)
                try:
                    target = self._unique_target(DOWNLOADS, src.name)
                    shutil.move(str(src), str(target))
                    moved += 1
                except FileNotFoundError:
                    continue
                except OSError as e:
                    failed += 1
                    log.warn(f"[ДИСК] Файл не возвращён: {src.name}: {e}")

        if moved:
            log.ok(f"[ДИСК] Возвращено в «Загрузки»: {moved}"
                   + (f", не удалось: {failed}" if failed else ""))
        self._dirty = False
        self.scan()

    def _delete_files(self, root: Path, paths: list):
        freed = 0
        removed = 0
        failed = 0
        # Пока чистим, сортировщик стоит: он работает с теми же папками,
        # и удаление файла из-под его цикла — это ошибка в журнале
        # программы и, хуже того, «воскресший» файл: он успевает уйти
        # в папку категорий, пока мы считаем, что удалили его.
        with _sorter_idle() as idle:
            for p in paths:
                try:
                    size = Path(p).stat().st_size
                    Path(p).unlink()
                    freed += size
                    removed += 1
                except FileNotFoundError:
                    continue
                except OSError as e:
                    failed += 1
                    log.warn(f"[ДИСК] Файл не удалён: {Path(p).name}: {e}")
            # Пустые подпапки после чистки убираем: иначе карантин остаётся
            # набором пустых папок и в отчёте выглядит непустым.
            try:
                for sub in sorted(root.rglob("*"), reverse=True):
                    if sub.is_dir():
                        try:
                            sub.rmdir()
                        except OSError:
                            pass
            except OSError:
                pass
        if not idle:
            log.warn("[ДИСК] Замок сортировщика занять не удалось: "
                     "чистка прошла без остановки его цикла")

        log.ok(f"[ДИСК] Удалено файлов: {removed}, освобождено "
               f"{human_bytes(freed)}"
               + (f", не удалось: {failed}" if failed else ""))
        # Сканирование сразу: цифры на странице не должны ждать
        # следующего события сортировщика.
        self._dirty = False
        self.scan()

    # ── Настройки ───────────────────────────────────────────────────────
    def get_settings_widget(self, parent):
        self._settings_host = QWidget(parent)
        v = QVBoxLayout(self._settings_host)
        v.setSpacing(12)
        state = self._cfg()

        days = int(state.get("days", DEFAULTS["days"]))
        row1, sld1, lbl1 = self._slider_row(
            "Удалять из карантина старше", "0 дн. — всё" if days == 0
            else f"{days} дн.", 0, 180, days, 5)
        v.addLayout(row1)
        sld1.valueChanged.connect(lambda val, l=lbl1: self._on_days(val, l))

        depth = int(state.get("depth", DEFAULTS["depth"]))
        row2, sld2, lbl2 = self._slider_row(
            "Глубина обхода папок", f"{depth} ур.", 0, 4, depth, 1)
        v.addLayout(row2)
        sld2.valueChanged.connect(lambda val, l=lbl2: self._on_depth(val, l))

        big = int(state.get("big_mb", DEFAULTS["big_mb"]))
        row3, sld3, lbl3 = self._slider_row(
            "Крупным считать файл от", f"{big} МБ", 10, 2000, big, 10)
        v.addLayout(row3)
        sld3.valueChanged.connect(lambda val, l=lbl3: self._on_big(val, l))

        rows = int(state.get("big_rows", DEFAULTS["big_rows"]))
        row4, sld4, lbl4 = self._slider_row(
            "Сколько крупных файлов показывать", str(rows), 5, 50, rows, 5)
        v.addLayout(row4)
        sld4.valueChanged.connect(lambda val, l=lbl4: self._on_big_rows(val, l))

        row_dir = QHBoxLayout()
        cap = QLabel("Вторая папка для обзора")
        cap.setObjectName("FieldLabel")
        row_dir.addWidget(cap)
        self._field_extra = QLineEdit(
            str(state.get("extra_dir", DEFAULTS["extra_dir"]) or ""))
        self._field_extra.setPlaceholderText(
            "например: D:\\Files — можно оставить пустым")
        self._field_extra.editingFinished.connect(self._on_extra_dir)
        row_dir.addWidget(self._field_extra, 1)
        v.addLayout(row_dir)

        chk = QCheckBox("Сканировать при загрузке плагина")
        chk.setChecked(bool(state.get("auto_scan", DEFAULTS["auto_scan"])))
        chk.toggled.connect(self._on_auto_scan)
        v.addWidget(chk)

        v.addStretch()
        return self._settings_host

    @staticmethod
    def _slider_row(caption: str, value_text: str, lo: int, hi: int,
                    value: int, step: int):
        row = QHBoxLayout()
        row.setSpacing(10)
        cap = QLabel(caption)
        cap.setObjectName("FieldLabel")
        row.addWidget(cap)

        sld = QSlider(Qt.Horizontal)
        sld.setMinimum(lo)
        sld.setMaximum(hi)
        sld.setSingleStep(step)
        sld.setPageStep(step)
        sld.setValue(value)
        row.addWidget(sld, 1)

        val = QLabel(value_text)
        val.setObjectName("RowValue")
        val.setMinimumWidth(96)
        val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(val)
        return row, sld, val

    def _on_days(self, value: int, label):
        value = int(value)
        label.setText("0 дн. — всё" if value == 0 else f"{value} дн.")
        state = self._cfg()
        state["days"] = value
        CONFIG.save()

    def _on_depth(self, value: int, label):
        label.setText(f"{int(value)} ур.")
        state = self._cfg()
        state["depth"] = int(value)
        CONFIG.save()
        self.scan()

    def _on_big(self, value: int, label):
        label.setText(f"{int(value)} МБ")
        state = self._cfg()
        state["big_mb"] = int(value)
        CONFIG.save()
        self.scan()

    def _on_big_rows(self, value: int, label):
        label.setText(str(int(value)))
        state = self._cfg()
        state["big_rows"] = int(value)
        CONFIG.save()
        self.scan()

    def _on_extra_dir(self):
        text = self._field_extra.text().strip() if self._field_extra else ""
        state = self._cfg()
        state["extra_dir"] = text
        CONFIG.save()
        if text:
            p = Path(text).expanduser()
            if not p.exists() or not p.is_dir():
                log.warn(f"[ДИСК] Папка не найдена, обзор только по «Загрузкам»: {text}")
        self.scan()

    def _on_auto_scan(self, value: bool):
        state = self._cfg()
        state["auto_scan"] = bool(value)
        CONFIG.save()

    # ── Тема и режимы ───────────────────────────────────────────────────
    def apply_theme(self, theme: dict):
        self._theme = theme or {}
        # Полоски диска рисуются вручную — им тема нужна явно.
        if _alive(self._disks_host):
            for bar in self._disks_host.findChildren(_Bar):
                bar.set_theme(self._theme)
        t = self._theme
        field = (
            "QLineEdit {{ background: {bg}; color: {fg};"
            " border: 1px solid {br}; border-radius: 8px; padding: 6px 8px;"
            " selection-background-color: {acc};"
            " selection-color: {on_acc}; }}"
            "QLineEdit:focus {{ border: 1px solid {acc}; }}"
        ).format(
            bg=t.get("bg_panel", "#0d1524"),
            fg=t.get("text_main", "#e8ecf3"),
            br=t.get("border", "rgba(120,160,220,0.25)"),
            acc=t.get("accent_primary", "#38bdf8"),
            on_acc=t.get("text_on_accent", "#061019"),
        )
        if _alive(self._settings_host):
            self._settings_host.setStyleSheet(field)

    def apply_compact_mode(self):
        if not _alive(self._page):
            return
        lay = self._page.layout()
        if lay is not None:
            lay.setContentsMargins(*CONFIG.margins(24, 20, 24, 20))
            lay.setSpacing(CONFIG.spacing(12))

    # ── Служебное ───────────────────────────────────────────────────────
    def screenshot_seed(self):
        """Готовит данные для снимка в README.

        Создаёт НАСТОЯЩИЕ файлы в карантине, в буфере сортировщика
        и в отдельной папке для крупных файлов, затем запускает обычное
        сканирование. Цифры в кадре — результат работы плагина, просто
        на подготовленных файлах.

        Безопасно потому, что в сессии снимков %APPDATA% подменён
        инструментом на временную папку: чужие карантин и «Загрузки»
        не затрагиваются, а размер файлов задаётся через truncate —
        диск не забивается гигабайтами нулей.
        """
        demo_dir = APP_DATA / "screenshot_demo"
        demo_dir.mkdir(parents=True, exist_ok=True)

        # (имя, размер в байтах, возраст в днях)
        quarantine = (
            ("Подозрительный установщик.exe", 12_400_000, 47),
            ("setup_(1).tmp", 3_200_000, 33),
            ("patch_old.dll", 880_000, 21),
        )
        recent = (
            ("лекция по сетям.mp4", 268_000_000, 0.02),
            ("презентация финал.pptx", 42_000_000, 0.05),
            ("смета.xlsx", 1_800_000, 0.08),
        )
        big = (
            ("фильм 1080p.mkv", 1_920_000_000, 62),
            ("образ системы.iso", 640_000_000, 118),
            ("архив проектов.zip", 214_000_000, 9),
        )
        for folder, specs in ((QUARANTINE_DIR, quarantine),
                              (RECENT_DIR, recent),
                              (demo_dir, big)):
            for name, size, days in specs:
                path = folder / name
                try:
                    with open(path, "wb") as f:
                        f.truncate(size)
                    stamp = time.time() - days * 86400
                    os.utime(path, (stamp, stamp))
                except OSError as e:
                    log.warn(f"[ДИСК] Демонстрационный файл не создан: {e}")

        # Крупные файлы ищем и во второй папке: в настоящих «Загрузках»
        # на машине снимка их может не быть вовсе, и список был бы пуст.
        state = self._cfg()
        state["extra_dir"] = str(demo_dir)
        CONFIG.save()
        self.scan()
        return True

    @staticmethod
    def _cfg() -> dict:
        return CONFIG.plugin_state(FILENAME)
