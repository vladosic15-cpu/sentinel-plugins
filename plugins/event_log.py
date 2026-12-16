"""
Журнал событий — плагин для Sentinel OS.

Собирает в одну ленту всё, что делает программа: что отсортировано,
что ушло в карантин, сколько освободили найденные дубликаты, когда
включали сортировщик и затемнение, какие плагины загружались. Итоги
дня видны на «Обзоре» карточкой, полная лента — на своей странице.

Зачем: события ядра попадают только в sentinel.log, а он пишется для
отладки — строки там перемешаны со служебными. Через сутки по нему
уже не вспомнить, куда уехал файл из «Загрузок» и сколько места
освободила чистка дубликатов.

Где лежат данные (плагин пишет их сам, ядро об этом не знает):
    %APPDATA%\\SentinelOS\\plugin_data\\event_log.jsonl       — события
    %APPDATA%\\SentinelOS\\plugin_data\\event_log_stats.json  — итоги дня

Потоки: события шины приходят из тех потоков, где их испустили
(сортировщик работает в фоне), поэтому строки не трогаются напрямую —
обработчик шлёт Signal, а виджеты обновляет главный поток. Прямой вызов
setText() из чужого потока роняет Qt (см. docs/PLUGIN_GUIDE.md).
"""
from __future__ import annotations

import json
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from PySide6.QtCore import Qt, QObject, Signal
from PySide6.QtWidgets import (
    QCheckBox, QFrame, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QPushButton, QSlider, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from core.config import CONFIG
from core.logger import log
from core.paths import APP_DATA
from plugins.base import SentinelPlugin


# ── Что показывать по каждому событию шины ──────────────────────────────
# Ключ — имя события, значение — (короткая метка, ключ счётчика).
# Метка идёт в ленту перед текстом, счётчик собирает итоги дня.
KINDS = {
    "file_sorted":            ("Сортировка", "sorted"),
    "file_buffered":          ("Буфер",      "buffered"),
    "duplicate_removed":      ("Дубликат",   "dedup"),
    "sorter_toggled":         ("Сортировщик", "toggle"),
    "shade_module_toggled":   ("Затемнение", "toggle"),
    "shade_toggle_requested": ("Затемнение", "toggle"),
    "plugin_loaded":          ("Плагин",     "plugin"),
    "plugin_unloaded":        ("Плагин",     "plugin"),
}

# Действия по умолчанию. Всё, что здесь есть, пользователь меняет
# в окне «⚙ Настройки» на странице «Плагины».
DEFAULTS = {
    "days_keep": 14,          # сколько дней хранить события на диске
    "rows": 200,              # сколько строк держать в ленте
    "show_buffer": False,     # показывать file_buffered (шумный: раз в минуту)
    "to_log": False,          # дублировать события в sentinel.log
}


def _alive(widget) -> bool:
    """Живой ли виджет.

    При выгрузке плагина и при Hot-Reload Qt удаляет C++-объекты,
    пока ссылки на них ещё лежат в Python. Обращение к такому виджету
    роняет программу сообщением «Internal C++ object already deleted»:
    происходит это из таймера или из события шины, то есть уже после
    того, как страница закрыта. Поэтому перед каждым обновлением
    проверяем, а не только «не None».
    """
    return widget is not None and isValid(widget)


def human_bytes(n) -> str:
    """Байты в читаемую строку: 1.2 ГБ, 340 МБ, 12 КБ."""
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


def short_name(path: str, limit: int = 34) -> str:
    """Имя файла для ленты: длинные имена обрезаем по середине.

    Обрезать по краю нельзя: у файлов вида «2026-01-14 отчёт по проекту
    версия 3 финал.pdf» хвост важнее начала, и «2026-01-14 отчёт по...»
    у десятка строк выглядит одинаково.
    """
    name = Path(str(path or "")).name or str(path or "—")
    if len(name) <= limit:
        return name
    head = limit // 2 - 2
    tail = limit - head - 3
    return f"{name[:head]}…{name[-tail:]}"


class _LogSignals(QObject):
    """Мост из потока шины в главный поток.

    connect() без указания типа даёт Qt.AutoConnection: сигнал из
    чужого потока встаёт в очередь и вызывается в потоке получателя,
    а значит виджеты трогает только главный поток.
    """
    entry_added = Signal()
    stats_changed = Signal()


class EventLogPlugin(SentinelPlugin):
    NAME        = "Журнал событий"
    VERSION     = "1.0"
    AUTHOR      = "Sentinel OS"
    DESCRIPTION = ("Лента того, что делает программа: сортировка файлов, "
                   "карантин, дубликаты, включение модулей. Итоги дня — "
                   "карточкой на «Обзоре»")
    ICON        = "📋"

    HAS_PAGE       = True
    HAS_DASHBOARD  = True
    HAS_SETTINGS   = True
    HOT_RELOAD     = True
    LISTENS_EVENTS = list(KINDS.keys())

    # Карточка по умолчанию выключена: дашборд не должен забиваться
    # плагинами без согласия пользователя (так же ведут себя остальные
    # плагины репозитория). Включается галочкой в строке плагина.
    DEFAULT_ON_DASHBOARD = False

    # ── Жизненный цикл ──────────────────────────────────────────────────
    def __init__(self):
        self._app = None
        self._lock = threading.Lock()
        self._sig = _LogSignals()

        # Буфер строк, пришедших из чужих потоков, — разбирается
        # в главном потоке по сигналу.
        self._pending: list = []

        self._stats = self._empty_stats()
        self._feed: list = []          # список кортежей (время, вид, текст)
        self._paused = False

        # Ссылки на виджеты: нужны, чтобы обновлять их после создания
        # страницы и не падать, если страница ещё не открывалась.
        self._page = None
        self._list = None
        self._lbl_sorted = None
        self._lbl_freed = None
        self._lbl_events = None
        self._btn_pause = None
        self._dash_value = None
        self._dash_hint = None

    def on_load(self, app):
        self._app = app
        self._sig.entry_added.connect(self._flush_pending)
        self._sig.stats_changed.connect(self._refresh_counters)
        self._load_stats()
        self._load_feed()
        self._trim_by_days()
        log.sys(f"[ЖУРНАЛ] Загружено событий за сегодня: "
                f"{self._stats.get('events', 0)}")

    def on_unload(self):
        try:
            self._sig.entry_added.disconnect()
            self._sig.stats_changed.disconnect()
        except Exception:
            pass
        self._page = None
        self._list = None
        self._lbl_sorted = None
        self._lbl_freed = None
        self._lbl_events = None
        self._btn_pause = None
        self._dash_value = None
        self._dash_hint = None
        self._app = None

    def on_tick(self):
        """Раз в секунду: смена суток сбрасывает итоги.

        Без этого счётчики «сегодня» показывали бы вчерашние числа
        до перезапуска программы — окно-то не закрывается.
        """
        if self._stats.get("date") != date.today().isoformat():
            self._stats = self._empty_stats()
            self._save_stats()
            self._refresh_counters()

    # ── Приём событий ───────────────────────────────────────────────────
    def on_event(self, name: str, data: dict):
        meta = KINDS.get(name)
        if meta is None:
            return
        label, counter = meta
        state = self._cfg()
        if name == "file_buffered" and not state.get("show_buffer",
                                                    DEFAULTS["show_buffer"]):
            return

        text = self._describe(name, data)
        if not text:
            return
        stamp = datetime.now().strftime("%H:%M:%S")

        with self._lock:
            self._pending.append((stamp, label, text))
            self._stats["events"] = int(self._stats.get("events", 0)) + 1
            if counter == "sorted":
                self._stats["sorted"] = int(self._stats.get("sorted", 0)) + 1
            elif counter == "dedup":
                self._stats["dedup"] = int(self._stats.get("dedup", 0)) + 1
                self._stats["freed"] = int(self._stats.get("freed", 0)) + int(
                    data.get("freed") or 0
                )
            elif counter == "buffered":
                self._stats["buffered"] = int(self._stats.get("buffered", 0)) + 1

        self._append_to_disk(stamp, label, text, name, data)
        if state.get("to_log", DEFAULTS["to_log"]):
            log.info(f"[ЖУРНАЛ] {label}: {text}")

        # Сигнал — единственный безопасный путь к виджетам из чужого потока.
        self._sig.entry_added.emit()

    @staticmethod
    def _describe(name: str, data: dict) -> str:
        """Текст строки ленты по данным события."""
        if name in ("file_sorted", "file_buffered"):
            where = data.get("category") or "?"
            sub = data.get("sub")
            if sub:
                where = f"{where} / {sub}"
            tail = "отложен в буфер" if name == "file_buffered" else f"→ {where}"
            return f"{short_name(data.get('path'))}  {tail}"
        if name == "duplicate_removed":
            return (f"{short_name(data.get('path'))}  удалён, "
                    f"освобождено {human_bytes(data.get('freed'))}")
        if name == "sorter_toggled":
            return "сортировщик " + ("включён" if data.get("enabled") else "выключен")
        if name == "shade_module_toggled":
            return "модуль затемнения " + ("включён" if data.get("enabled") else "выключен")
        if name == "shade_toggle_requested":
            return "запрошено переключение затемнения"
        if name == "plugin_loaded":
            return f"загружен «{data.get('name') or data.get('filename')}»"
        if name == "plugin_unloaded":
            return f"выгружен «{data.get('name') or data.get('filename')}»"
        return ""

    # ── Хранилище ───────────────────────────────────────────────────────
    @staticmethod
    def _data_dir() -> Path:
        """Папка данных плагина.

        Лежит рядом с config.json в %APPDATA%\\SentinelOS: пользовательские
        данные не должны попадать в папку программы, которую перезаписывает
        установщик.
        """
        d = APP_DATA / "plugin_data"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def _events_file(self) -> Path:
        return self._data_dir() / "event_log.jsonl"

    @property
    def _stats_file(self) -> Path:
        return self._data_dir() / "event_log_stats.json"

    def _append_to_disk(self, stamp, label, text, name, data):
        """Дописывает событие в файл. Вызывается из потока шины.

        Одна строка JSON на событие (jsonl), а не один большой JSON:
        дописывание не требует читать и переписывать весь файл, и обрыв
        записи портит максимум последнюю строку, а не весь журнал.
        """
        rec = {
            "ts": time.time(),
            "t": stamp,
            "kind": label,
            "event": name,
            "text": text,
        }
        if name == "duplicate_removed":
            rec["freed"] = int(data.get("freed") or 0)
        try:
            with open(self._events_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception as e:
            log.warn(f"[ЖУРНАЛ] Не удалось записать событие: {e}")

    @staticmethod
    def _empty_stats() -> dict:
        return {
            "date": date.today().isoformat(),
            "sorted": 0, "buffered": 0, "dedup": 0,
            "freed": 0, "events": 0,
        }

    def _load_stats(self):
        try:
            raw = json.loads(self._stats_file.read_text(encoding="utf-8"))
        except Exception:
            raw = None
        if not isinstance(raw, dict) or raw.get("date") != date.today().isoformat():
            # Итоги считаются за сегодня: вчерашние либо уже показаны,
            # либо не нужны — история лежит в jsonl.
            self._stats = self._empty_stats()
            self._save_stats()
            return
        stats = self._empty_stats()
        stats.update({k: raw.get(k, stats[k]) for k in stats})
        self._stats = stats

    def _save_stats(self):
        try:
            self._stats_file.write_text(
                json.dumps(self._stats, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as e:
            log.warn(f"[ЖУРНАЛ] Итоги дня не сохранены: {e}")

    def _load_feed(self):
        """Читает хвост файла в ленту.

        Читаем только последние rows * 3 строк: файл растёт месяцами,
        и читать его целиком на старте незачем.
        """
        want = int(self._cfg().get("rows", DEFAULTS["rows"]))
        self._feed = []
        try:
            with open(self._events_file, "r", encoding="utf-8") as f:
                lines = f.readlines()[-(want * 3):]
        except FileNotFoundError:
            return
        except Exception as e:
            log.warn(f"[ЖУРНАЛ] Файл событий не прочитан: {e}")
            return

        for line in lines:
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if rec.get("event") == "file_buffered" and not self._cfg().get(
                    "show_buffer", DEFAULTS["show_buffer"]):
                continue
            self._feed.append((
                str(rec.get("t", "")),
                str(rec.get("kind", "")),
                str(rec.get("text", "")),
            ))
        self._feed = self._feed[-want:]

    def _trim_by_days(self):
        """Выкидывает события старше срока хранения.

        Файл перезаписывается целиком — это единственный случай, когда
        мы его читаем и пишем: делать это на каждом событии было бы
        квадратично по времени.
        """
        days = int(self._cfg().get("days_keep", DEFAULTS["days_keep"]))
        edge = time.time() - days * 86400
        try:
            with open(self._events_file, "r", encoding="utf-8") as f:
                lines = f.readlines()
        except FileNotFoundError:
            return
        except Exception:
            return

        keep = []
        dropped = 0
        for line in lines:
            try:
                rec = json.loads(line)
                ok = float(rec.get("ts", 0)) >= edge
            except Exception:
                ok = False
            if ok:
                keep.append(line)
            else:
                dropped += 1
        if not dropped:
            return
        try:
            with open(self._events_file, "w", encoding="utf-8") as f:
                f.writelines(keep)
            log.sys(f"[ЖУРНАЛ] Удалено старых событий: {dropped}")
        except Exception as e:
            log.warn(f"[ЖУРНАЛ] Чистка журнала не удалась: {e}")

    # ── Обновление интерфейса (главный поток) ───────────────────────────
    def _flush_pending(self):
        with self._lock:
            batch = self._pending
            self._pending = []
        for stamp, label, text in batch:
            self._feed.append((stamp, label, text))
        if not batch:
            return

        limit = int(self._cfg().get("rows", DEFAULTS["rows"]))
        overflow = len(self._feed) - limit
        if overflow > 0:
            del self._feed[:overflow]

        if self._paused or not _alive(self._list):
            # Пока лента на паузе, виджеты не трогаем: строки доедут
            # до них при снятии паузы — так прочитанное не сдвигается.
            self._refresh_counters()
            return

        for stamp, label, text in batch:
            self._add_row(stamp, label, text)
        while self._list.count() > limit:
            self._list.takeItem(self._list.count() - 1)
        self._refresh_counters()

    def _add_row(self, stamp: str, label: str, text: str):
        item = QListWidgetItem(f"{stamp}   {label:<12} {text}")
        item.setToolTip(f"{stamp}\n{label}\n{text}")
        self._list.insertItem(0, item)

    def _rebuild_list(self):
        """Перерисовывает ленту целиком — после паузы или смены настроек."""
        if not _alive(self._list):
            return
        self._list.clear()
        for stamp, label, text in reversed(self._feed):
            self._add_row(stamp, label, text)

    def _refresh_counters(self):
        st = self._stats
        if _alive(self._lbl_sorted):
            self._lbl_sorted.setText(str(st.get("sorted", 0)))
        if _alive(self._lbl_freed):
            self._lbl_freed.setText(human_bytes(st.get("freed", 0)))
        if _alive(self._lbl_events):
            self._lbl_events.setText(str(st.get("events", 0)))
        if _alive(self._dash_value):
            self._dash_value.setText(human_bytes(st.get("freed", 0)))
        if _alive(self._dash_hint):
            self._dash_hint.setText(
                f"отсортировано {st.get('sorted', 0)} · "
                f"дубликатов {st.get('dedup', 0)}"
            )

    # ── Страница плагина: статус и действия ────────────────────────────
    def get_page_widget(self, parent):
        page = QWidget(parent)
        page.setObjectName("Page")
        self._page = page
        v = QVBoxLayout(page)
        v.setContentsMargins(*CONFIG.margins(24, 20, 24, 20))
        v.setSpacing(CONFIG.spacing(14))

        title = QLabel(self.NAME)
        title.setObjectName("PageTitle")
        v.addWidget(title)

        sub = QLabel(
            "Всё, что делает программа: сортировка и карантин, найденные "
            "дубликаты, включение модулей, загрузка плагинов. События "
            "хранятся на диске, поэтому лента не пустеет после перезапуска."
        )
        sub.setObjectName("PageSubtitle")
        sub.setWordWrap(True)
        v.addWidget(sub)

        cards = QHBoxLayout()
        cards.setSpacing(CONFIG.spacing(12))
        self._lbl_sorted, card1 = self._metric_card("ОТСОРТИРОВАНО СЕГОДНЯ")
        self._lbl_freed, card2 = self._metric_card("ОСВОБОЖДЕНО ДУБЛИКАТАМИ")
        self._lbl_events, card3 = self._metric_card("СОБЫТИЙ ЗА СЕГОДНЯ")
        for c in (card1, card2, card3):
            cards.addWidget(c)
        v.addLayout(cards)

        head = QLabel("ЛЕНТА СОБЫТИЙ")
        head.setObjectName("SectionLabel")
        v.addWidget(head)

        row = QHBoxLayout()
        row.setSpacing(CONFIG.spacing(10))
        self._btn_pause = QPushButton("Пауза ленты")
        self._btn_pause.setObjectName("AccentBtn")
        self._btn_pause.setCursor(Qt.PointingHandCursor)
        self._btn_pause.clicked.connect(self._toggle_pause)
        row.addWidget(self._btn_pause)

        btn_clear = QPushButton("Очистить ленту")
        btn_clear.setObjectName("GhostBtn")
        btn_clear.setCursor(Qt.PointingHandCursor)
        btn_clear.clicked.connect(self._clear_feed)
        row.addWidget(btn_clear)

        hint = QLabel("Параметры ленты — в окне «Настройки» на странице "
                      "«Плагины».")
        hint.setObjectName("CardHint")
        row.addWidget(hint)
        row.addStretch()
        v.addLayout(row)

        self._list = QListWidget()
        self._list.setAlternatingRowColors(False)
        self._list.setSelectionMode(QListWidget.NoSelection)
        self._list.setFocusPolicy(Qt.NoFocus)
        self._list.setToolTip("Свежие события — сверху")
        v.addWidget(self._list, 1)

        self._rebuild_list()
        self._refresh_counters()
        return page

    @staticmethod
    def _metric_card(caption: str):
        """Карточка с одним числом. Возвращает (подпись значения, рамка)."""
        frame = QFrame()
        frame.setObjectName("Card")
        fl = QVBoxLayout(frame)
        fl.setContentsMargins(16, 14, 16, 14)
        fl.setSpacing(6)

        lbl = QLabel(caption)
        lbl.setObjectName("MetricTitle")
        fl.addWidget(lbl)

        val = QLabel("0")
        val.setObjectName("MetricValue")
        fl.addWidget(val)
        return val, frame

    def _toggle_pause(self):
        self._paused = not self._paused
        if _alive(self._btn_pause):
            self._btn_pause.setText("Продолжить" if self._paused
                                    else "Пауза ленты")
        if not self._paused:
            # Догоняем пропущенное: лента собирается заново из буфера.
            self._rebuild_list()
            self._refresh_counters()

    def _clear_feed(self):
        """Чистит ленту и файл — но НЕ итоги дня.

        Итоги сбрасывать вместе с лентой нельзя: «освобождено
        дубликатами» — это результат работы программы за день,
        и он не должен пропадать от того, что пользователь
        прибрал список строк.
        """
        self._feed.clear()
        if _alive(self._list):
            self._list.clear()
        try:
            self._events_file.write_text("", encoding="utf-8")
        except Exception as e:
            log.warn(f"[ЖУРНАЛ] Лента не очищена: {e}")
        log.sys("[ЖУРНАЛ] Лента очищена")

    # ── Карточка на «Обзор» ────────────────────────────────────────────
    def get_dashboard_widget(self, parent):
        host = QWidget(parent)
        v = QVBoxLayout(host)
        v.setContentsMargins(2, 2, 2, 2)
        v.setSpacing(4)

        title = QLabel("ОСВОБОЖДЕНО СЕГОДНЯ")
        title.setObjectName("PluginCardTitle")
        v.addWidget(title)

        self._dash_value = QLabel("0 Б")
        self._dash_value.setObjectName("PluginCardValue")
        v.addWidget(self._dash_value)

        self._dash_hint = QLabel("")
        self._dash_hint.setObjectName("CardHint")
        v.addWidget(self._dash_hint)

        v.addStretch()
        self._refresh_counters()
        return host

    # ── Настройки ──────────────────────────────────────────────────────
    def get_settings_widget(self, parent):
        box = QWidget(parent)
        v = QVBoxLayout(box)
        v.setSpacing(12)

        state = self._cfg()

        days = int(state.get("days_keep", DEFAULTS["days_keep"]))
        row1 = self._slider_row(
            "Сколько дней хранить события",
            f"{days} дн.", 1, 90, days, 1,
        )
        v.addLayout(row1[0])
        row1[1].valueChanged.connect(
            lambda val, lbl=row1[2]: self._on_days(val, lbl)
        )

        rows = int(state.get("rows", DEFAULTS["rows"]))
        row2 = self._slider_row(
            "Сколько строк показывать в ленте",
            f"{rows}", 50, 1000, rows, 50,
        )
        v.addLayout(row2[0])
        row2[1].valueChanged.connect(
            lambda val, lbl=row2[2]: self._on_rows(val, lbl)
        )

        chk_buf = QCheckBox("Показывать файлы, отложенные в буфер сортировщика")
        chk_buf.setChecked(bool(state.get("show_buffer", DEFAULTS["show_buffer"])))
        chk_buf.toggled.connect(self._on_show_buffer)
        v.addWidget(chk_buf)

        hint_buf = QLabel(
            "Сортировщик откладывает файл в буфер, пока тот ещё пишется "
            "и его нельзя трогать. Событие приходит каждую минуту, "
            "поэтому по умолчанию оно скрыто."
        )
        hint_buf.setObjectName("CardHint")
        hint_buf.setWordWrap(True)
        v.addWidget(hint_buf)

        chk_log = QCheckBox("Дублировать события в общий журнал sentinel.log")
        chk_log.setChecked(bool(state.get("to_log", DEFAULTS["to_log"])))
        chk_log.toggled.connect(self._on_to_log)
        v.addWidget(chk_log)

        v.addStretch()
        return box

    @staticmethod
    def _slider_row(caption: str, value_text: str, lo: int, hi: int,
                    value: int, step: int):
        """Строка «подпись + ползунок + значение».

        Ползунок вместо QSpinBox: у числового поля в теме Sentinel OS
        нет оформления, и на тёмном фоне оно выглядит чужим. Ползунок
        оформлен в qss и красится темой сам.
        """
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
        val.setMinimumWidth(64)
        val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(val)
        return row, sld, val

    def _on_days(self, value: int, label):
        label.setText(f"{int(value)} дн.")
        state = self._cfg()
        state["days_keep"] = int(value)
        CONFIG.save()
        self._trim_by_days()

    def _on_rows(self, value: int, label):
        label.setText(str(int(value)))
        state = self._cfg()
        state["rows"] = int(value)
        CONFIG.save()
        # Ограничение применяется сразу: иначе список остался бы
        # длинным до следующего события.
        limit = int(value)
        while len(self._feed) > limit:
            self._feed.pop(0)
        if _alive(self._list):
            while self._list.count() > limit:
                self._list.takeItem(self._list.count() - 1)

    def _on_show_buffer(self, value: bool):
        state = self._cfg()
        state["show_buffer"] = bool(value)
        CONFIG.save()
        # Лента пересобирается: скрытые строки исчезают, возвращённые
        # появляются заново из файла.
        self._load_feed()
        self._rebuild_list()

    def _on_to_log(self, value: bool):
        state = self._cfg()
        state["to_log"] = bool(value)
        CONFIG.save()
        log.sys(f"[ЖУРНАЛ] Запись в sentinel.log: "
                f"{'включена' if value else 'выключена'}")

    # ── Реакция на настройки окна ──────────────────────────────────────
    def apply_compact_mode(self):
        """Пересчитывает отступы страницы под компактный режим."""
        if self._page is None:
            return
        lay = self._page.layout()
        if lay is not None:
            lay.setContentsMargins(*CONFIG.margins(24, 20, 24, 20))
            lay.setSpacing(CONFIG.spacing(14))

    # ── Служебное ──────────────────────────────────────────────────────
    def screenshot_seed(self):
        """Наполняет ленту для снимка в README.

        События отправляются в шину ядра по-настоящему: плагин принимает
        их своим обычным обработчиком, пишет в файл и считает итоги дня.
        В кадре — настоящий результат работы, а не нарисованные числа.
        Вызывается только инструментом снимков (tools/make_screenshots.py).
        """
        from core.event_bus import bus

        # Путь в демонстрационных событиях безличный: в ленте видно
        # только имя файла, а полный путь попадает в подсказку строки.
        base = "C:\\Users\\username\\Downloads\\"
        events = (
            ("file_sorted", {"path": base + "Квартальный отчёт за март.xlsx",
                             "category": "Документы и Таблицы", "ext": ".xlsx"}),
            ("file_sorted", {"path": base + "обложка проекта.png",
                             "category": "Изображения", "ext": ".png"}),
            ("duplicate_removed", {"path": base + "обложка проекта (1).png",
                                   "freed": 4_512_000}),
            ("file_sorted", {"path": base + "дистрибутив драйвера.exe",
                             "category": "Программы и Скрипты", "ext": ".exe"}),
            ("duplicate_removed", {"path": base + "фильм (копия).mkv",
                                   "freed": 1_240_000_000}),
            ("file_sorted", {"path": base + "фотоотчёт.zip",
                             "category": "Архивы и Образы", "ext": ".zip"}),
            ("sorter_toggled", {"enabled": True}),
        )
        for name, data in events:
            bus.emit(name, **data)
        return True

    @staticmethod
    def _cfg() -> dict:
        """Состояние плагина в config.json.

        Имя файла — ключ в CONFIG.plugins: то же соглашение, что
        у плагинов комплекта (fps_overlay.py и остальные).
        """
        return CONFIG.plugin_state("event_log.py")
