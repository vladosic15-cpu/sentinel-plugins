"""
Сетевой монитор — плагин для Sentinel OS.

Скорость приёма и отдачи в реальном времени, график за минуту, столбики
по минутам за два часа, итоги за сессию и за день. Клавишей в углу экрана
включается индикатор скорости — маленькая плашка поверх всех окон,
сквозь которую проходят щелчки.

Зачем: диспетчер задач показывает сеть только пока он открыт и только
по процессам. Здесь видно, что происходит с каналом прямо сейчас, сколько
скачано за день и куда ушёл трафик в моменты пиков.

Где лежат данные:
    %APPDATA%\\SentinelOS\\plugin_data\\net_monitor.json

Счётчики берутся у Windows через psutil (net_io_counters). Это те же
числа, что в диспетчере задач: плагин ничего не измеряет сам, а считает
разницу между двумя опросами. Поэтому первая секунда после запуска
всегда нулевая, а разрыв соединения может дать ноль в счётчике — такой
случай отдельно обрабатывается, чтобы в статистику не попал
отрицательный «прирост».

Потоки: опрос идёт в главном потоке по таймеру (одна операция раз
в секунду), клавиша — в фоновом; из фона в UI только Signal.
"""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from datetime import date
from pathlib import Path

import psutil
from PySide6.QtCore import Qt, QObject, QPointF, QRectF, Signal
from PySide6.QtGui import QColor, QFont, QKeyEvent, QMouseEvent, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QHBoxLayout, QLabel, QPushButton,
    QSlider, QVBoxLayout, QWidget,
)

from core.config import CONFIG
from core.hotkeys import VK_MAP, _is_vk_down
from core.logger import log
from core.monitors import get_all_monitors, get_monitor_at_cursor
from core.paths import APP_DATA
from plugins.base import SentinelPlugin
from shiboken6 import isValid
from ui.widgets.sparkline import Sparkline


FILENAME = "net_monitor.py"

# Ключ бинда из набора ядра: он же используется оверлеями FPS и музыки,
# поэтому подпись «показать/скрыть HUD» в предупреждении о конфликте
# описывает индикатор скорости верно, и ядро видит эту клавишу.
BIND_KEY = "bind_toggle_hud"

DEFAULTS = {
    "nic": "__all__",       # интерфейс: сумма по всем или конкретный
    "bind_toggle_hud": "F6",
    "hud_enabled": False,
    "corner": "top-right",
    "scale": 100,           # размер индикатора, %
    "opacity": 88,          # непрозрачность плашки, %
}

CORNERS = (
    ("top-left", "Сверху слева"),
    ("top-right", "Сверху справа"),
    ("bottom-left", "Снизу слева"),
    ("bottom-right", "Снизу справа"),
)

# История по минутам: два часа. Больше не нужно — это оперативная
# картина, а не архив трафика.
MINUTES_KEEP = 120
SECONDS_KEEP = 60

HUD_BASE_W = 232
HUD_BASE_H = 62


def _alive(widget) -> bool:
    """Живой ли виджет.

    При выгрузке плагина и при Hot-Reload Qt удаляет C++-объекты,
    пока ссылки на них ещё лежат в Python: обращение к такому виджету
    роняет программу сообщением «Internal C++ object already deleted»,
    и происходит это уже из таймера опроса.
    """
    return widget is not None and isValid(widget)


def human_bytes(n, per_sec: bool = False) -> str:
    """Байты (или байты в секунду) в читаемую строку."""
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "—"
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if abs(n) < 1024 or unit == "ТБ":
            if unit == "Б":
                text = f"{int(n)} {unit}"
            else:
                text = f"{n:.1f} {unit}"
            return f"{text}/с" if per_sec else text
        n /= 1024
    return "—"


class _NetSignals(QObject):
    hotkey_pressed = Signal()


class _ComboCaptureBtn(QPushButton):
    """Кнопка захвата комбинации. Своя копия внутри файла плагина:
    плагин ставится одним файлом и не должен зависеть от чужих."""

    combo_changed = Signal(str)

    MOUSE_MAP = {
        Qt.MiddleButton: "MOUSE3",
        Qt.XButton1:     "MOUSE4",
        Qt.XButton2:     "MOUSE5",
    }
    NAV_KEYS = {
        Qt.Key_Left:  "LEFT",
        Qt.Key_Right: "RIGHT",
        Qt.Key_Up:    "UP",
        Qt.Key_Down:  "DOWN",
        Qt.Key_Space: "SPACE",
    }

    def __init__(self, current_combo: str, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.PointingHandCursor)
        self._listening = False
        self._tokens: list = []
        self._active_btns: set = set()
        self._theme: dict = {}
        self._set_idle(current_combo or "")
        self.clicked.connect(self._start)

    def apply_theme(self, theme: dict):
        self._theme = theme or {}
        self._restyle()

    def _restyle(self):
        t = self._theme or {}
        acc = t.get("accent_primary", "#38bdf8")
        on_acc = t.get("text_on_accent", "#061019")
        warn = t.get("accent_warn", "#f59e0b")
        if self._listening:
            self.setStyleSheet(
                f"background: {warn}; color: {on_acc}; "
                "border-radius: 6px; padding: 6px 12px; font-weight: 700;")
        else:
            self.setStyleSheet(
                f"background: {t.get('bg_card', '#111a2e')}; color: {acc}; "
                f"border: 1px solid {t.get('border', 'rgba(120,160,220,0.35)')}; "
                "border-radius: 6px; padding: 6px 12px; font-weight: 700;")

    def _set_idle(self, text: str):
        self.setText(text or "не назначена")
        self._listening = False
        self._restyle()

    def _start(self):
        if self._listening:
            return
        self._listening = True
        self._tokens.clear()
        self._active_btns.clear()
        self.setText("Нажмите клавиши...")
        self._restyle()
        self.setFocus()
        self.grabMouse()

    def _finish(self, combo: str = None):
        self._listening = False
        self.releaseMouse()
        if combo:
            self._set_idle(combo)
            self.combo_changed.emit(combo)
        else:
            self._restyle()

    def mousePressEvent(self, event: QMouseEvent):
        if not self._listening:
            super().mousePressEvent(event)
            return
        event.accept()
        btn = event.button()
        if btn == Qt.LeftButton:
            if self._tokens:
                self._finish("+".join(self._tokens))
            return
        tok = self.MOUSE_MAP.get(btn)
        if tok:
            self._active_btns.add(btn)
            if tok not in self._tokens:
                self._tokens.append(tok)
            self.setText(" + ".join(self._tokens) + " ...")

    def mouseReleaseEvent(self, event: QMouseEvent):
        if not self._listening:
            super().mouseReleaseEvent(event)
            return
        event.accept()
        btn = event.button()
        if btn in self._active_btns:
            self._active_btns.discard(btn)
            if not self._active_btns and self._tokens:
                self._finish("+".join(self._tokens))

    def keyPressEvent(self, event: QKeyEvent):
        if not self._listening:
            super().keyPressEvent(event)
            return
        event.accept()
        key = event.key()
        mods = event.modifiers()

        if key == Qt.Key_Escape:
            self._finish()
            self._set_idle("Отменено")
            return
        if key in (Qt.Key_Control, Qt.Key_Shift, Qt.Key_Alt):
            return

        parts = []
        if mods & Qt.ControlModifier:
            parts.append("CTRL")
        if mods & Qt.ShiftModifier:
            parts.append("SHIFT")
        if mods & Qt.AltModifier:
            parts.append("ALT")

        if Qt.Key_A <= key <= Qt.Key_Z or Qt.Key_0 <= key <= Qt.Key_9:
            key_str = chr(key)
        elif Qt.Key_F1 <= key <= Qt.Key_F12:
            key_str = f"F{key - Qt.Key_F1 + 1}"
        else:
            key_str = self.NAV_KEYS.get(key, "")

        if key_str:
            for t in self._tokens:
                if t not in parts:
                    parts.append(t)
            parts.append(key_str)
            self._finish("+".join(parts))
        else:
            self._finish()
            self._set_idle("Не поддерживается")


class _Bars(QWidget):
    """Столбики по минутам: приём снизу, отдача сверху.

    Своя отрисовка вместо готового виджета: составного графика
    с двумя сериями в дизайн-системе нет, а собирать его из двух
    спарклайнов значит потерять общее время по оси — по двум отдельным
    кривым нельзя понять, что в минуту пика канал был загружен целиком.
    """

    def __init__(self, parent=None, theme: dict = None):
        super().__init__(parent)
        self._rows: list = []
        self._theme = theme or {}
        self.setMinimumHeight(88)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)

    def set_rows(self, rows: list):
        self._rows = list(rows or [])
        self.update()

    def set_theme(self, theme: dict):
        self._theme = theme or {}
        self.update()

    def paintEvent(self, event):
        t = self._theme or {}
        w, h = self.width(), self.height()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, False)

        base = QColor(t.get("bg_raise", "#161d2b"))
        p.fillRect(0, 0, w, h, base)

        if not self._rows:
            p.setPen(QColor(t.get("text_dim", "#5c6169")))
            p.drawText(self.rect(), Qt.AlignCenter, "данных пока нет")
            p.end()
            return

        peak = max((r[1] + r[2]) for r in self._rows) or 1
        n = len(self._rows)
        # Ширина столбика считается от места, а не задаётся числом:
        # на узком окне график ужимается, на широком не растягивается
        # в редкие толстые полосы.
        slot = w / max(1, MINUTES_KEEP)
        bar_w = max(1.0, slot - 1.0)
        start = w - n * slot

        c_rx = QColor(t.get("accent_primary", "#38bdf8"))
        c_tx = QColor(t.get("accent_purple", t.get("accent_second", "#22c55e")))

        for i, (_ts, rx, tx) in enumerate(self._rows):
            x = start + i * slot
            total = rx + tx
            bar_h = (h - 4) * (total / peak)
            rx_h = bar_h * (rx / total) if total else 0.0
            tx_h = bar_h - rx_h
            y_bottom = h - 2
            p.fillRect(QRectF(x, y_bottom - rx_h, bar_w, rx_h), c_rx)
            p.fillRect(QRectF(x, y_bottom - rx_h - tx_h, bar_w, tx_h), c_tx)

        p.setPen(QPen(QColor(t.get("border_soft", "rgba(120,160,220,0.2)")), 1))
        p.drawLine(0, h - 1, w, h - 1)
        p.end()


class _SpeedHud(QWidget):
    """Индикатор скорости поверх всех окон.

    Плашка ничего не принимает: щелчки и колесо проходят сквозь неё
    в игру или в окно под ней — иначе индикатор мешал бы там, ради
    чего он и включён.
    """

    def __init__(self, theme: dict = None):
        super().__init__(None)
        self._theme = theme or {}
        self._rx = 0.0
        self._tx = 0.0
        self._day = 0
        self._scale = 1.0
        self._opacity = 88
        self._corner = "top-right"

        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool |
            Qt.NoDropShadowWindowHint | Qt.WindowTransparentForInput
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._apply_size()

    # ── Настройки вида ──────────────────────────────────────────────────
    def _apply_size(self):
        self.resize(int(HUD_BASE_W * self._scale),
                    int(HUD_BASE_H * self._scale))

    def set_scale(self, percent: int):
        self._scale = max(0.6, min(1.8, float(percent) / 100.0))
        self._apply_size()
        self.reposition()
        self.update()

    def set_opacity(self, percent: int):
        self._opacity = max(25, min(100, int(percent)))
        self.update()

    def set_corner(self, corner: str):
        self._corner = corner or "top-right"
        self.reposition()

    def set_theme(self, theme: dict):
        self._theme = theme or {}
        self.update()

    def set_values(self, rx: float, tx: float, day_total: int):
        self._rx = float(rx)
        self._tx = float(tx)
        self._day = int(day_total)
        self.update()

    def seed_demo(self, rx: float, tx: float, day_total: int):
        """Показывает демонстрационные числа.

        Нужно только инструменту снимков для README: на простое машины
        канал ничего не передаёт, и индикатор в кадре был бы нулевым.
        В самой программе не вызывается никогда.
        """
        self.set_values(rx, tx, day_total)

    def reposition(self):
        """Ставит плашку в выбранный угол экрана под курсором."""
        try:
            monitors = get_all_monitors()
            if not monitors:
                return
            m = monitors[get_monitor_at_cursor(monitors)]
        except Exception:
            return
        margin = 16
        w, h = self.width(), self.height()
        left = m["x"] + margin
        right = m["x"] + m["w"] - w - margin
        top = m["y"] + margin
        bottom = m["y"] + m["h"] - h - margin
        x = left if "left" in self._corner else right
        y = top if "top" in self._corner else bottom
        self.move(int(x), int(y))

    # ── Отрисовка ───────────────────────────────────────────────────────
    def paintEvent(self, event):
        t = self._theme or {}
        s = self._scale
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)

        alpha = int(255 * (self._opacity / 100.0))
        bg = QColor(t.get("term_bg", "#060913"))
        bg.setAlpha(alpha)
        accent = QColor(t.get("accent_primary", "#38bdf8"))
        accent.setAlpha(min(255, alpha + 20))
        main = QColor(t.get("text_main", "#e8ecf3"))
        main.setAlpha(alpha)
        muted = QColor(t.get("text_muted", "#9ba1ab"))
        muted.setAlpha(alpha)

        rect = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        path = QPainterPath()
        path.addRoundedRect(rect, 9 * s, 9 * s)
        p.fillPath(path, bg)
        p.setPen(QPen(accent, 1.2))
        p.drawPath(path)

        font = QFont(self.font())
        font.setPointSizeF(max(6.5, 9.0 * s))
        font.setBold(True)
        p.setFont(font)

        # Три строки считаются от кромок, а не делятся пополам: при
        # делении пополам третья строка налезала на вторую — числа
        # скорости и «за сегодня» читались как одна строка.
        pad_x = 11 * s
        line_h = 15 * s
        inner_w = rect.width() - pad_x * 2
        row1 = QRectF(rect.left() + pad_x, rect.top() + 4 * s,
                      inner_w, line_h)
        row2 = QRectF(rect.left() + pad_x, rect.top() + 4 * s + line_h,
                      inner_w, line_h)
        day_row = QRectF(rect.left() + pad_x,
                         rect.bottom() - 3 * s - line_h - 2 * s,
                         inner_w, line_h)

        # Стрелки рисуются линиями, а не символами «↓»/«↑»: в шрифте
        # программы этих глифов нет, и вместо стрелки был бы квадратик.
        self._draw_row(p, row1, s, accent, main, self._rx, True)
        self._draw_row(p, row2, s, accent, muted, self._tx, False)

        small = QFont(self.font())
        small.setPointSizeF(max(6.0, 7.6 * s))
        p.setFont(small)
        p.setPen(muted)
        p.drawText(day_row, Qt.AlignLeft | Qt.AlignVCenter,
                   f"за сегодня {human_bytes(self._day)}")
        p.end()

    def _draw_row(self, p, rect, s, accent, text_color, value, down: bool):
        """Строка индикатора: стрелка, подпись скорости."""
        size = 6.0 * s
        x = rect.left() + 6 * s
        y = rect.center().y()
        p.setPen(Qt.NoPen)
        p.setBrush(accent)
        if down:
            p.drawPolygon([
                QPointF(x, y - size / 2), QPointF(x + size, y - size / 2),
                QPointF(x + size / 2, y + size / 2),
            ])
        else:
            p.drawPolygon([
                QPointF(x, y + size / 2), QPointF(x + size, y + size / 2),
                QPointF(x + size / 2, y - size / 2),
            ])
        p.setPen(text_color)
        p.drawText(rect.adjusted(size + 12 * s, 0, 0, 0),
                   Qt.AlignLeft | Qt.AlignVCenter,
                   human_bytes(value, per_sec=True))


class NetMonitorPlugin(SentinelPlugin):
    NAME        = "Сетевой монитор"
    VERSION     = "1.0"
    AUTHOR      = "Sentinel OS"
    DESCRIPTION = ("Скорость приёма и отдачи, графики за минуту и два часа, "
                   "итоги за день. Индикатор скорости в углу экрана")
    ICON        = "📡"

    HAS_PAGE      = True
    HAS_DASHBOARD = True
    HAS_SETTINGS  = True
    HOT_RELOAD    = True
    DEFAULT_ON_DASHBOARD = False

    def __init__(self):
        self._app = None
        self._sig = _NetSignals()
        self._theme: dict = {}

        self._last = None
        self._sec_rx = deque(maxlen=SECONDS_KEEP)
        self._sec_tx = deque(maxlen=SECONDS_KEEP)
        self._rows: list = []              # [[минута, rx, tx], ...]
        self._acc = None                   # накопитель текущей минуты
        self._day = {"date": date.today().isoformat(), "rx": 0, "tx": 0}
        self._session = {"rx": 0, "tx": 0}
        self._peak = {"rx": 0.0, "tx": 0.0}
        self._hud = None

        self._page = None
        self._rx_lbl = None
        self._tx_lbl = None
        self._rx_spark = None
        self._tx_spark = None
        self._bars = None
        self._session_lbl = None
        self._day_lbl = None
        self._peak_lbl = None
        self._iface_lbl = None
        self._dash_value = None
        self._dash_hint = None
        self._settings_host = None
        self._combo_btn = None
        self._hud_btn = None
        self._status_lbl = None
        self._iface_combo = None
        self._corner_combo = None
        self._timer = None
        self._save_timer = None
        self._dirty = False
        self._stop = threading.Event()
        self._hk_thread = None

    # ── Жизненный цикл ──────────────────────────────────────────────────
    def on_load(self, app):
        self._app = app
        self._sig.hotkey_pressed.connect(self._toggle_hud)
        self._load()

        from PySide6.QtCore import QTimer

        # Опрос раз в секунду: счётчики Windows обновляются с той же
        # частотой, чаще спрашивать нечего.
        self._timer = QTimer()
        self._timer.timeout.connect(self._poll)
        self._timer.start(1000)

        # Запись на диск раз в полминуты: каждый тик писать файл — это
        # сотни записей в минуту ради тех же чисел.
        self._save_timer = QTimer()
        self._save_timer.setSingleShot(True)
        self._save_timer.timeout.connect(self._save)

        if self._cfg().get("hud_enabled", DEFAULTS["hud_enabled"]):
            self._create_hud()

        self._hk_thread = threading.Thread(target=self._hotkey_loop,
                                          daemon=True)
        self._hk_thread.start()

        log.sys(f"[СЕТЬ] Монитор запущен, интерфейс: {self._iface_title()}")

    def on_unload(self):
        self._stop.set()
        for t in (self._timer, self._save_timer):
            try:
                if t is not None:
                    t.stop()
            except Exception:
                pass
        self._timer = None
        self._save_timer = None
        try:
            self._sig.hotkey_pressed.disconnect()
        except Exception:
            pass
        self._destroy_hud()
        self._save(force=True)
        self._page = None
        self._rx_lbl = None
        self._tx_lbl = None
        self._rx_spark = None
        self._tx_spark = None
        self._bars = None
        self._session_lbl = None
        self._day_lbl = None
        self._peak_lbl = None
        self._iface_lbl = None
        self._dash_value = None
        self._dash_hint = None
        self._settings_host = None
        self._combo_btn = None
        self._hud_btn = None
        self._status_lbl = None
        self._iface_combo = None
        self._corner_combo = None
        self._app = None

    def on_tick(self):
        """Смена суток: итоги «за сегодня» начинаются заново."""
        today = date.today().isoformat()
        if self._day.get("date") != today:
            self._day = {"date": today, "rx": 0, "tx": 0}
            self._rows = []
            self._acc = None
            self._dirty = True
            self._refresh_totals()

    # ── Счётчики ────────────────────────────────────────────────────────
    def _counters(self):
        """(принято, отдано) в байтах для выбранного интерфейса."""
        nic = str(self._cfg().get("nic", DEFAULTS["nic"]))
        try:
            if nic == "__all__":
                c = psutil.net_io_counters()
                return int(c.bytes_recv), int(c.bytes_sent)
            per = psutil.net_io_counters(pernic=True)
            c = per.get(nic)
            if c is None:
                return None
            return int(c.bytes_recv), int(c.bytes_sent)
        except Exception as e:
            log.warn(f"[СЕТЬ] Счётчики недоступны: {e}")
            return None

    def _poll(self):
        cur = self._counters()
        now = time.time()
        if cur is None:
            return
        if self._last is None:
            # Первый опрос даёт только точку отсчёта: прирост считать
            # не от чего.
            self._last = (now, cur[0], cur[1])
            return

        prev_ts, prev_rx, prev_tx = self._last
        self._last = (now, cur[0], cur[1])
        dt = max(0.05, now - prev_ts)
        # Отрицательный прирост — это не «минус скачано», а сброс
        # счётчика: так бывает при переподключении адаптера или смене
        # VPN. Ноль вместо отрицательного числа.
        d_rx = max(0, cur[0] - prev_rx)
        d_tx = max(0, cur[1] - prev_tx)
        rx_s = d_rx / dt
        tx_s = d_tx / dt

        self._sec_rx.append(rx_s)
        self._sec_tx.append(tx_s)
        self._session["rx"] += d_rx
        self._session["tx"] += d_tx
        self._day["rx"] += d_rx
        self._day["tx"] += d_tx
        self._peak["rx"] = max(self._peak["rx"], rx_s)
        self._peak["tx"] = max(self._peak["tx"], tx_s)

        minute = int(now // 60) * 60
        if self._acc is None or self._acc[0] != minute:
            if self._acc is not None:
                self._rows.append(list(self._acc))
                del self._rows[:-MINUTES_KEEP]
            self._acc = [minute, 0, 0]
        self._acc[1] += d_rx
        self._acc[2] += d_tx

        self._dirty = True
        if self._save_timer is not None and not self._save_timer.isActive():
            self._save_timer.start(30000)

        self._refresh_live(rx_s, tx_s)
        if _alive(self._hud):
            self._hud.set_values(rx_s, tx_s, self._day["rx"] + self._day["tx"])

    def _rows_with_current(self) -> list:
        rows = list(self._rows)
        if self._acc is not None:
            rows.append(list(self._acc))
        return rows[-MINUTES_KEEP:]

    # ── Хранилище ───────────────────────────────────────────────────────
    @property
    def _file(self) -> Path:
        d = APP_DATA / "plugin_data"
        d.mkdir(parents=True, exist_ok=True)
        return d / "net_monitor.json"

    def _load(self):
        try:
            raw = json.loads(self._file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception as e:
            log.warn(f"[СЕТЬ] Файл статистики не прочитан: {e}")
            return
        if not isinstance(raw, dict):
            return
        if raw.get("date") == date.today().isoformat():
            self._day = {"date": raw["date"],
                         "rx": int(raw.get("rx") or 0),
                         "tx": int(raw.get("tx") or 0)}
            rows = raw.get("rows")
            if isinstance(rows, list):
                clean = []
                for r in rows:
                    try:
                        clean.append([float(r[0]), int(r[1]), int(r[2])])
                    except (TypeError, IndexError, ValueError):
                        continue
                self._rows = clean[-MINUTES_KEEP:]

    def _save(self, force: bool = False):
        if not self._dirty and not force:
            return
        payload = {
            "date": self._day.get("date"),
            "rx": int(self._day.get("rx") or 0),
            "tx": int(self._day.get("tx") or 0),
            "rows": self._rows_with_current()[-MINUTES_KEEP:],
        }
        try:
            self._file.write_text(json.dumps(payload, ensure_ascii=False),
                                  encoding="utf-8")
            self._dirty = False
        except Exception as e:
            log.warn(f"[СЕТЬ] Статистика не сохранена: {e}")

    # ── Горячая клавиша ─────────────────────────────────────────────────
    def _hotkey_loop(self):
        was_down = False
        while not self._stop.is_set():
            combo = str(self._cfg().get(BIND_KEY, DEFAULTS["bind_toggle_hud"])
                        or "").upper()
            tokens = [t.strip() for t in combo.split("+") if t.strip()]
            if not tokens:
                self._stop.wait(0.25)
                continue
            all_down = True
            for tok in tokens:
                vk = {"MOUSE3": 0x04, "MOUSE4": 0x05, "MOUSE5": 0x06}.get(tok)
                if vk is None:
                    vk = VK_MAP.get(tok, 0)
                if not vk or not _is_vk_down(vk):
                    all_down = False
                    break
            if all_down and not was_down:
                was_down = True
                self._sig.hotkey_pressed.emit()
            elif not all_down:
                was_down = False
            time.sleep(0.03)

    # ── Индикатор ───────────────────────────────────────────────────────
    def _create_hud(self):
        if _alive(self._hud):
            return
        state = self._cfg()
        self._hud = _SpeedHud(self._theme)
        self._hud.set_scale(int(state.get("scale", DEFAULTS["scale"])))
        self._hud.set_opacity(int(state.get("opacity", DEFAULTS["opacity"])))
        self._hud.set_corner(str(state.get("corner", DEFAULTS["corner"])))
        self._hud.show()

    def _destroy_hud(self):
        hud, self._hud = self._hud, None
        if hud is None:
            return
        try:
            hud.hide()
            hud.close()
            hud.deleteLater()
        except Exception as e:
            log.warn(f"[СЕТЬ] Индикатор не закрылся: {e}")

    def _toggle_hud(self):
        state = self._cfg()
        state["hud_enabled"] = not bool(
            state.get("hud_enabled", DEFAULTS["hud_enabled"]))
        CONFIG.save()
        if state["hud_enabled"]:
            self._create_hud()
        else:
            self._destroy_hud()
        self._refresh_status()

    def screenshot_targets(self):
        """Виджеты для снимков в README (см. tools/make_screenshots.py).

        Индикатор живёт вне иерархии главного окна, и снаружи до него
        не добраться, не зная имени приватного поля. Плагин сам отдаёт
        его инструменту снимков. Числа — демонстрационные: на машине,
        где делается снимок, канал может быть простоем.
        """
        self._create_hud()
        if self._hud is None:
            return {}
        self._hud.seed_demo(1_240_000.0, 180_000.0, 1_480_000_000)
        return {"net_monitor": self._hud}

    def screenshot_seed(self):
        """Готовит данные для снимка страницы.

        Заполняет графики правдоподобной кривой: на простое счётчики
        Windows стоят, и на снимке были бы пустые места вместо графиков.
        Вызывается только инструментом снимков.
        """
        import math

        now = time.time()
        secs = [max(0.0, 900_000 * (0.5 + 0.5 * math.sin(i / 7.0))
                    + 40_000 * (i % 5)) for i in range(SECONDS_KEEP)]
        self._sec_rx.clear()
        self._sec_tx.clear()
        self._sec_rx.extend(secs)
        self._sec_tx.extend([v * 0.18 for v in secs])

        minute = int(now // 60) * 60
        self._rows = []
        for i in range(MINUTES_KEEP):
            ts = minute - (MINUTES_KEEP - i) * 60
            wave = 0.5 + 0.5 * math.sin(i / 9.0)
            rx = int(24_000_000 * wave * (1.0 + 0.4 * math.sin(i / 3.0)))
            self._rows.append([ts, max(0, rx), max(0, int(rx * 0.12))])
        self._acc = None
        self._session = {"rx": 3_900_000_000, "tx": 480_000_000}
        self._peak = {"rx": 11_900_000.0, "tx": 2_100_000.0}
        self._day = {"date": date.today().isoformat(),
                     "rx": 21_400_000_000, "tx": 2_800_000_000}
        self._refresh_live(1_240_000.0, 180_000.0)
        # Опрос перезапускается: иначе он мог сработать сразу после
        # подготовки и вернуть на место нули реального канала.
        if self._timer is not None:
            self._timer.start(1000)
        return True

    # ── Обновление интерфейса ───────────────────────────────────────────
    def _refresh_live(self, rx_s: float, tx_s: float):
        if _alive(self._rx_lbl):
            self._rx_lbl.setText(human_bytes(rx_s, per_sec=True))
        if _alive(self._tx_lbl):
            self._tx_lbl.setText(human_bytes(tx_s, per_sec=True))
        if _alive(self._rx_spark):
            self._rx_spark.set_values(list(self._sec_rx))
        if _alive(self._tx_spark):
            self._tx_spark.set_values(list(self._sec_tx))
        if _alive(self._bars):
            self._bars.set_rows(self._rows_with_current())
        self._refresh_totals()

    def _refresh_totals(self):
        if _alive(self._session_lbl):
            self._session_lbl.setText(
                f"принято {human_bytes(self._session['rx'])} · "
                f"отдано {human_bytes(self._session['tx'])}")
        if _alive(self._day_lbl):
            self._day_lbl.setText(
                f"принято {human_bytes(self._day['rx'])} · "
                f"отдано {human_bytes(self._day['tx'])}")
        if _alive(self._peak_lbl):
            self._peak_lbl.setText(
                f"приём {human_bytes(self._peak['rx'], per_sec=True)} · "
                f"отдача {human_bytes(self._peak['tx'], per_sec=True)}")
        if _alive(self._dash_value):
            self._dash_value.setText(
                human_bytes(self._day["rx"] + self._day["tx"]))
        if _alive(self._dash_hint):
            self._dash_hint.setText(
                f"принято {human_bytes(self._day['rx'])} · "
                f"отдано {human_bytes(self._day['tx'])}")
        if _alive(self._iface_lbl):
            self._iface_lbl.setText(self._iface_title())

    def _iface_title(self) -> str:
        nic = str(self._cfg().get("nic", DEFAULTS["nic"]))
        if nic == "__all__":
            return "все интерфейсы"
        return nic

    def _refresh_status(self):
        if self._page is None:
            return
        state = self._cfg()
        on = bool(state.get("hud_enabled", DEFAULTS["hud_enabled"]))
        combo = state.get(BIND_KEY, DEFAULTS["bind_toggle_hud"])
        if _alive(self._hud_btn):
            self._hud_btn.setText("Выключить индикатор" if on
                                  else "Включить индикатор")
        if _alive(self._status_lbl):
            self._status_lbl.setText(
                f"Индикатор: {'ВКЛ' if on else 'ВЫКЛ'} · клавиша {combo} · "
                f"{self._iface_title()}"
            )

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
            "Скорость приёма и отдачи прямо сейчас, график за минуту, "
            "столбики по минутам за два часа и итоги за сессию и за день. "
            "Числа те же, что в диспетчере задач: плагин считает разницу "
            "между опросами счётчиков Windows."
        )
        sub.setObjectName("PageSubtitle")
        sub.setWordWrap(True)
        v.addWidget(sub)

        # ── Скорость сейчас ─────────────────────────────────────────────
        cards = QHBoxLayout()
        cards.setSpacing(CONFIG.spacing(12))
        self._rx_lbl, card_rx = self._speed_card("ПРИЁМ")
        self._rx_spark = Sparkline(card_rx, theme=self._theme,
                                   max_points=SECONDS_KEEP)
        self._rx_spark.setMinimumHeight(40)
        card_rx.layout().addWidget(self._rx_spark)
        cards.addWidget(card_rx, 1)

        self._tx_lbl, card_tx = self._speed_card("ОТДАЧА")
        # Отдача — другим акцентом темы: две кривые одного цвета
        # сливаются, и по графику не понять, где приём, а где отдача.
        self._tx_spark = Sparkline(card_tx, theme=self._theme,
                                   color=self._theme.get("accent_purple"),
                                   max_points=SECONDS_KEEP)
        self._tx_spark.setMinimumHeight(40)
        card_tx.layout().addWidget(self._tx_spark)
        cards.addWidget(card_tx, 1)
        v.addLayout(cards)

        # ── Итоги ───────────────────────────────────────────────────────
        totals = QHBoxLayout()
        totals.setSpacing(CONFIG.spacing(12))
        self._session_lbl, card_s = self._total_card("ЗА СЕССИЮ")
        self._day_lbl, card_d = self._total_card("ЗА СЕГОДНЯ")
        self._peak_lbl, card_p = self._total_card("ПИК ЗА СЕССИЮ")
        for c in (card_s, card_d, card_p):
            totals.addWidget(c, 1)
        v.addLayout(totals)

        # ── Столбики по минутам ─────────────────────────────────────────
        head = QHBoxLayout()
        cap = QLabel("ПО МИНУТАМ, ПОСЛЕДНИЕ 2 ЧАСА")
        cap.setObjectName("SectionLabel")
        head.addWidget(cap)
        leg = QLabel("снизу — приём, сверху — отдача")
        leg.setObjectName("CardHint")
        head.addWidget(leg)
        head.addStretch()
        v.addLayout(head)

        bars_card = QFrame()
        bars_card.setObjectName("Card")
        bl = QVBoxLayout(bars_card)
        bl.setContentsMargins(10, 10, 10, 10)
        self._bars = _Bars(bars_card, self._theme)
        bl.addWidget(self._bars)
        v.addWidget(bars_card, 1)

        # ── Действия и статус ───────────────────────────────────────────
        row = QHBoxLayout()
        row.setSpacing(CONFIG.spacing(10))
        self._hud_btn = QPushButton("Включить индикатор")
        self._hud_btn.setObjectName("AccentBtn")
        self._hud_btn.setCursor(Qt.PointingHandCursor)
        self._hud_btn.clicked.connect(self._toggle_hud)
        row.addWidget(self._hud_btn)

        btn_reset = QPushButton("Сбросить статистику дня")
        btn_reset.setObjectName("GhostBtn")
        btn_reset.setCursor(Qt.PointingHandCursor)
        btn_reset.clicked.connect(self._reset_day)
        row.addWidget(btn_reset)

        btn_refresh = QPushButton("Обновить список интерфейсов")
        btn_refresh.setObjectName("GhostBtn")
        btn_refresh.setCursor(Qt.PointingHandCursor)
        btn_refresh.clicked.connect(self._rebuild_iface_combo)
        row.addWidget(btn_refresh)
        row.addStretch()
        v.addLayout(row)

        self._status_lbl = QLabel("")
        self._status_lbl.setObjectName("CardHint")
        v.addWidget(self._status_lbl)

        self._refresh_live(0.0, 0.0)
        self._refresh_status()
        return page

    @staticmethod
    def _speed_card(caption: str):
        card = QFrame()
        card.setObjectName("Card")
        cv = QVBoxLayout(card)
        cv.setContentsMargins(16, 14, 16, 14)
        cv.setSpacing(6)
        cap = QLabel(caption)
        cap.setObjectName("MetricTitle")
        cv.addWidget(cap)
        val = QLabel("0 Б/с")
        val.setObjectName("MetricValue")
        cv.addWidget(val)
        return val, card

    @staticmethod
    def _total_card(caption: str):
        card = QFrame()
        card.setObjectName("Card")
        cv = QVBoxLayout(card)
        cv.setContentsMargins(16, 14, 16, 14)
        cv.setSpacing(6)
        cap = QLabel(caption)
        cap.setObjectName("MetricTitle")
        cv.addWidget(cap)
        val = QLabel("—")
        val.setObjectName("RowValue")
        val.setWordWrap(True)
        cv.addWidget(val)
        return val, card

    def _reset_day(self):
        self._day = {"date": date.today().isoformat(), "rx": 0, "tx": 0}
        self._rows = []
        self._acc = None
        self._peak = {"rx": 0.0, "tx": 0.0}
        self._session = {"rx": 0, "tx": 0}
        self._dirty = True
        self._save(force=True)
        self._refresh_live(0.0, 0.0)
        log.sys("[СЕТЬ] Статистика дня сброшена")

    def _rebuild_iface_combo(self):
        """Обновляет список интерфейсов в открытом окне настроек.

        Wi-Fi и VPN появляются и исчезают на ходу, а окно настроек
        строится один раз — без этой кнопки новый адаптер пришлось бы
        ждать до перезапуска плагина.
        """
        combo = self._iface_combo
        if not _alive(combo):
            return
        current = str(self._cfg().get("nic", DEFAULTS["nic"]))
        combo.blockSignals(True)
        combo.clear()
        for name, label in self._iface_options():
            combo.addItem(label, name)
        idx = combo.findData(current)
        combo.setCurrentIndex(idx if idx >= 0 else 0)
        combo.blockSignals(False)

    @staticmethod
    def _iface_options() -> list:
        options = [("__all__", "Все интерфейсы (сумма)")]
        try:
            per = psutil.net_io_counters(pernic=True)
            for name in sorted(per):
                options.append((name, name))
        except Exception:
            pass
        return options

    # ── Карточка на «Обзор» ────────────────────────────────────────────
    def get_dashboard_widget(self, parent):
        host = QWidget(parent)
        v = QVBoxLayout(host)
        v.setContentsMargins(2, 2, 2, 2)
        v.setSpacing(4)
        cap = QLabel("ТРАФИК СЕГОДНЯ")
        cap.setObjectName("PluginCardTitle")
        v.addWidget(cap)
        self._dash_value = QLabel("0 Б")
        self._dash_value.setObjectName("PluginCardValue")
        v.addWidget(self._dash_value)
        self._dash_hint = QLabel("")
        self._dash_hint.setObjectName("CardHint")
        v.addWidget(self._dash_hint)
        v.addStretch()
        self._refresh_totals()
        return host

    # ── Настройки ───────────────────────────────────────────────────────
    def get_settings_widget(self, parent):
        self._settings_host = QWidget(parent)
        v = QVBoxLayout(self._settings_host)
        v.setSpacing(12)
        state = self._cfg()

        row_nic = QHBoxLayout()
        cap_nic = QLabel("Интерфейс")
        cap_nic.setObjectName("FieldLabel")
        row_nic.addWidget(cap_nic)
        self._iface_combo = QComboBox()
        for name, label in self._iface_options():
            self._iface_combo.addItem(label, name)
        idx = self._iface_combo.findData(
            str(state.get("nic", DEFAULTS["nic"])))
        self._iface_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._iface_combo.currentIndexChanged.connect(self._on_nic)
        row_nic.addWidget(self._iface_combo, 1)
        v.addLayout(row_nic)

        hint_nic = QLabel("Конкретный адаптер полезен, когда нужно видеть "
                          "только Wi-Fi: в сумме по всем в трафик попадает "
                          "и виртуальный адаптер VPN.")
        hint_nic.setObjectName("CardHint")
        hint_nic.setWordWrap(True)
        v.addWidget(hint_nic)

        chk = QCheckBox("Показывать индикатор скорости поверх окон")
        chk.setChecked(bool(state.get("hud_enabled", DEFAULTS["hud_enabled"])))
        chk.toggled.connect(self._on_hud_enabled)
        v.addWidget(chk)

        row_hk = QHBoxLayout()
        cap_hk = QLabel("Клавиша индикатора")
        cap_hk.setObjectName("FieldLabel")
        row_hk.addWidget(cap_hk)
        self._combo_btn = _ComboCaptureBtn(
            state.get(BIND_KEY, DEFAULTS["bind_toggle_hud"]),
            self._settings_host)
        self._combo_btn.apply_theme(self._theme)
        self._combo_btn.combo_changed.connect(self._on_combo)
        row_hk.addWidget(self._combo_btn, 1)
        v.addLayout(row_hk)

        row_corner = QHBoxLayout()
        cap_corner = QLabel("Угол экрана")
        cap_corner.setObjectName("FieldLabel")
        row_corner.addWidget(cap_corner)
        self._corner_combo = QComboBox()
        for key, label in CORNERS:
            self._corner_combo.addItem(label, key)
        cidx = self._corner_combo.findData(
            str(state.get("corner", DEFAULTS["corner"])))
        self._corner_combo.setCurrentIndex(cidx if cidx >= 0 else 1)
        self._corner_combo.currentIndexChanged.connect(self._on_corner)
        row_corner.addWidget(self._corner_combo, 1)
        v.addLayout(row_corner)

        scale = int(state.get("scale", DEFAULTS["scale"]))
        row_s, sld_s, lbl_s = self._slider_row("Размер индикатора",
                                               f"{scale} %", 60, 180, scale, 5)
        v.addLayout(row_s)
        sld_s.valueChanged.connect(lambda val, l=lbl_s: self._on_scale(val, l))

        op = int(state.get("opacity", DEFAULTS["opacity"]))
        row_o, sld_o, lbl_o = self._slider_row("Непрозрачность плашки",
                                               f"{op} %", 25, 100, op, 5)
        v.addLayout(row_o)
        sld_o.valueChanged.connect(lambda val, l=lbl_o: self._on_opacity(val, l))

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
        val.setMinimumWidth(70)
        val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(val)
        return row, sld, val

    def _on_nic(self, index: int):
        combo = self._iface_combo
        if not _alive(combo):
            return
        name = combo.itemData(index)
        state = self._cfg()
        state["nic"] = str(name or "__all__")
        CONFIG.save()
        # Базовая точка отсчёта сбрасывается: счётчики другого адаптера
        # считают с нуля, и разница дала бы «гигантскую скорость».
        self._last = None
        self._sec_rx.clear()
        self._sec_tx.clear()
        self._refresh_status()
        log.sys(f"[СЕТЬ] Интерфейс: {self._iface_title()}")

    def _on_hud_enabled(self, value: bool):
        state = self._cfg()
        state["hud_enabled"] = bool(value)
        CONFIG.save()
        if value:
            self._create_hud()
        else:
            self._destroy_hud()
        self._refresh_status()

    def _on_combo(self, combo: str):
        try:
            from ui.widgets.plugin_settings_dialog import confirm_hotkey_assignment

            ok = confirm_hotkey_assignment(
                self._settings_host, combo,
                source=f"plugin:{FILENAME}:{BIND_KEY}",
                label=f"{self.NAME} — показать/скрыть индикатор",
            )
        except Exception as e:
            log.warn(f"[СЕТЬ] Проверка конфликта не выполнена: {e}")
            ok = True
        if not ok:
            if self._combo_btn is not None:
                self._combo_btn._set_idle(
                    self._cfg().get(BIND_KEY, DEFAULTS["bind_toggle_hud"]))
            return
        state = self._cfg()
        state[BIND_KEY] = combo
        CONFIG.save()
        self._refresh_status()
        log.sys(f"[СЕТЬ] Клавиша индикатора: {combo}")

    def _on_corner(self, index: int):
        combo = self._corner_combo
        if not _alive(combo):
            return
        key = combo.itemData(index)
        state = self._cfg()
        state["corner"] = str(key or "top-right")
        CONFIG.save()
        if self._hud is not None:
            self._hud.set_corner(state["corner"])

    def _on_scale(self, value: int, label):
        label.setText(f"{int(value)} %")
        state = self._cfg()
        state["scale"] = int(value)
        CONFIG.save()
        if self._hud is not None:
            self._hud.set_scale(int(value))

    def _on_opacity(self, value: int, label):
        label.setText(f"{int(value)} %")
        state = self._cfg()
        state["opacity"] = int(value)
        CONFIG.save()
        if self._hud is not None:
            self._hud.set_opacity(int(value))

    # ── Тема и режимы ───────────────────────────────────────────────────
    def apply_theme(self, theme: dict):
        self._theme = theme or {}
        for spark in (self._rx_spark, self._tx_spark):
            if spark is not None:
                spark.set_theme(self._theme)
        if self._tx_spark is not None:
            self._tx_spark.set_color(self._theme.get("accent_purple"))
        if self._bars is not None:
            self._bars.set_theme(self._theme)
        if self._hud is not None:
            self._hud.set_theme(self._theme)
        if self._combo_btn is not None:
            self._combo_btn.apply_theme(self._theme)

    def apply_compact_mode(self):
        if self._page is None:
            return
        lay = self._page.layout()
        if lay is not None:
            lay.setContentsMargins(*CONFIG.margins(24, 20, 24, 20))
            lay.setSpacing(CONFIG.spacing(12))

    # ── Служебное ───────────────────────────────────────────────────────
    @staticmethod
    def _cfg() -> dict:
        return CONFIG.plugin_state(FILENAME)
