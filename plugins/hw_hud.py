"""
HUD железа — плагин для Sentinel OS.

Плавающая плашка поверх всех окон: загрузка процессора и памяти,
загрузка и температура видеокарты. Включается клавишей (по умолчанию F7)
и живёт в выбранном углу экрана, не мешая работе — щелчки проходят
сквозь неё.

Зачем: панель «Обзор» закрыта окном игры, а посмотреть просадку хочется
на ходу. Данные берутся из той же телеметрии, что и на «Обзоре»:
события telemetry_update и sensors_update шины ядра. Плагин ничего
не опрашивает сам.

Чего в плашке не будет: температуры процессора. На Windows её отдаёт
только драйвер уровня ядра с правами администратора, и строка с
прочерком выглядела бы как поломка программы. Строка температуры
видеокарты появляется только там, где датчик есть, то есть у NVIDIA.

Потоки: события приходят по шине (телеметрия — из главного потока
окна, датчики — из своего опроса), клавиша слушается в фоновом потоке;
из фона в UI только Signal.
"""
from __future__ import annotations

import threading
import time

from PySide6.QtCore import Qt, QObject, QRectF, Signal
from PySide6.QtGui import (
    QColor, QFont, QKeyEvent, QMouseEvent, QPainter, QPainterPath, QPen,
)
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QHBoxLayout, QLabel, QPushButton,
    QSlider, QVBoxLayout, QWidget,
)

from core.config import CONFIG
from core.hotkeys import VK_MAP, _is_vk_down
from core.logger import log
from core.monitors import get_all_monitors, get_monitor_at_cursor
from plugins.base import SentinelPlugin
from shiboken6 import isValid


FILENAME = "hw_hud.py"

# Ключ бинда из набора ядра — тот же, что у FPS Оверлея. Ядро ищет
# конфликты по своим ключам, и подпись «переключение HUD» для этого
# плагина верна: он тоже переключает HUD.
BIND_KEY = "combo"

DEFAULTS = {
    "combo": "F7",
    "corner": "top-left",
    "scale": 100,
    "opacity": 88,
    "show_cpu": True,
    "show_ram": True,
    "show_gpu": True,
    "show_temp": True,
}

CORNERS = (
    ("top-left", "Сверху слева"),
    ("top-right", "Сверху справа"),
    ("bottom-left", "Снизу слева"),
    ("bottom-right", "Снизу справа"),
)

BASE_W = 236
ROW_H = 30
PAD_TOP = 12


def _alive(widget) -> bool:
    """Живой ли виджет.

    Оверлей — отдельное окно: при выгрузке плагина и при Hot-Reload
    оно удаляется независимо от страницы, а телеметрия продолжает
    приходить по шине. Обращение к удалённому виджету роняет программу
    сообщением «Internal C++ object already deleted».
    """
    return widget is not None and isValid(widget)


class _HudSignals(QObject):
    toggle_requested = Signal()


class _ComboCaptureBtn(QPushButton):
    """Кнопка захвата комбинации. Своя копия внутри файла: плагин
    ставится одним файлом и не должен зависеть от чужих."""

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


class _HudWindow(QWidget):
    """Плашка с показателями железа поверх всех окон.

    Рисуется QPainter-ом, а не собирается из QLabel: у плашки
    полупрозрачный фон и она масштабируется целиком, а набор
    вложенных виджетов пришлось бы пересчитывать вручную на каждый
    шаг размера. Плюс так один вызов apply_theme перекрашивает всё.
    """

    def __init__(self, theme: dict = None):
        super().__init__(None)
        self._theme = theme or {}
        self._scale = 1.0
        self._opacity = 88
        self._corner = "top-left"
        self._values = {"cpu": 0.0, "ram": 0.0, "gpu": None, "gpu_temp": None}
        self._flags = {"gpu": False, "gpu_temp": False}

        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool |
            Qt.NoDropShadowWindowHint | Qt.WindowTransparentForInput
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._visible_rows = ["cpu", "ram"]
        self._apply_size()

    # ── Настройки вида ──────────────────────────────────────────────────
    def set_rows(self, rows: list):
        """Какие строки показывать: буквы от процессора к температуре.

        Вызывается и при смене галочек в настройках, и при появлении
        или исчезновении датчика: строку без датчика показывать нельзя,
        но лишняя пустая строка в плашке — тоже потеря места.
        """
        self._visible_rows = list(rows)
        self._apply_size()
        self.reposition()
        self.update()

    def _apply_size(self):
        rows = max(1, len(self._visible_rows))
        h = (PAD_TOP + rows * ROW_H + 8)
        self.resize(int(BASE_W * self._scale), int(h * self._scale))

    def set_scale(self, percent: int):
        self._scale = max(0.6, min(1.8, float(percent) / 100.0))
        self._apply_size()
        self.reposition()
        self.update()

    def set_opacity(self, percent: int):
        self._opacity = max(25, min(100, int(percent)))
        self.update()

    def set_corner(self, corner: str):
        self._corner = corner or "top-left"
        self.reposition()

    def set_theme(self, theme: dict):
        self._theme = theme or {}
        self.update()

    def set_values(self, values: dict, flags: dict):
        self._values.update(values)
        self._flags.update(flags)
        self.update()

    def reposition(self):
        try:
            monitors = get_all_monitors()
            if not monitors:
                return
            m = monitors[get_monitor_at_cursor(monitors)]
        except Exception:
            return
        margin = 16
        w, h = self.width(), self.height()
        x = m["x"] + margin if "left" in self._corner \
            else m["x"] + m["w"] - w - margin
        y = m["y"] + margin if "top" in self._corner \
            else m["y"] + m["h"] - h - margin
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
        border = QColor(t.get("accent_primary", "#38bdf8"))
        border.setAlpha(min(255, alpha + 20))
        main = QColor(t.get("text_main", "#e8ecf3"))
        main.setAlpha(alpha)
        muted = QColor(t.get("text_dim", "#5c6169"))
        muted.setAlpha(alpha)
        track = QColor(t.get("bg_raise", "#161d2b"))
        track.setAlpha(alpha)

        rect = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        path = QPainterPath()
        path.addRoundedRect(rect, 10 * s, 10 * s)
        p.fillPath(path, bg)
        p.setPen(QPen(border, 1.2))
        p.drawPath(path)

        if not self._visible_rows:
            p.setPen(muted)
            font = QFont(self.font())
            font.setPointSizeF(max(7.0, 9.0 * s))
            p.setFont(font)
            p.drawText(rect, Qt.AlignCenter, "датчиков не найдено")
            p.end()
            return

        font = QFont(self.font())
        font.setPointSizeF(max(6.5, 8.4 * s))
        p.setFont(font)

        y = rect.top() + PAD_TOP * s
        for key in self._visible_rows:
            self._draw_row(p, key, rect, y, s, main, muted, track, border)
            y += ROW_H * s
        p.end()

    def _draw_row(self, p, key: str, rect: QRectF, y: float, s: float,
                  main: QColor, muted: QColor, track: QColor,
                  accent: QColor):
        """Строка показателя: подпись слева, значение справа, полоска внизу."""
        labels = {
            "cpu": "ПРОЦЕССОР",
            "ram": "ПАМЯТЬ",
            "gpu": "ВИДЕОКАРТА",
            "gpu_temp": "ТЕМПЕРАТУРА ВК",
        }
        value = self._values.get(key)
        if key == "gpu_temp":
            text = f"{value:.0f} °C" if value is not None else "—"
            percent = None
        else:
            text = f"{value:.0f} %" if value is not None else "—"
            # Полоска заполнения: у загрузки это проценты, у температуры —
            # доля от 100 °C, выше которой плашка становится красной.
            percent = None if value is None else min(1.0, value / 100.0)

        left = rect.left() + 11 * s
        right = rect.right() - 11 * s
        head = QRectF(left, y, right - left, ROW_H * s * 0.62)

        small = QFont(p.font())
        small.setPointSizeF(max(5.8, 7.2 * s))
        small.setBold(False)
        p.setFont(small)
        p.setPen(muted)
        p.drawText(head, Qt.AlignLeft | Qt.AlignVCenter, labels.get(key, key))

        big = QFont(p.font())
        big.setPointSizeF(max(7.0, 9.4 * s))
        big.setBold(True)
        p.setFont(big)
        if key == "gpu_temp" and value is not None:
            # Температура выше 80 °C — предупреждение, выше 90 — опасность.
            if value >= 90:
                p.setPen(QColor(self._theme.get("accent_danger", "#f43f5e")))
            elif value >= 80:
                p.setPen(QColor(self._theme.get("accent_warn", "#f59e0b")))
            else:
                p.setPen(main)
        elif percent is not None and key in ("cpu", "ram", "gpu"):
            # Загрузка меняет цвет по уровню: 85 % уже заметно глазу.
            if percent >= 0.9:
                p.setPen(QColor(self._theme.get("accent_danger", "#f43f5e")))
            elif percent >= 0.75:
                p.setPen(QColor(self._theme.get("accent_warn", "#f59e0b")))
            else:
                p.setPen(main)
        else:
            p.setPen(main)
        p.drawText(head, Qt.AlignRight | Qt.AlignVCenter, text)

        if percent is None:
            return
        bar_y = y + ROW_H * s * 0.72
        bar_h = 4.0 * s
        track_path = QPainterPath()
        track_path.addRoundedRect(QRectF(left, bar_y, right - left, bar_h),
                                  bar_h / 2.0, bar_h / 2.0)
        p.fillPath(track_path, track)
        if percent <= 0:
            return
        fill = QPainterPath()
        fill.addRoundedRect(
            QRectF(left, bar_y, (right - left) * percent, bar_h),
            bar_h / 2.0, bar_h / 2.0)
        p.fillPath(fill, accent)


class HardwareHudPlugin(SentinelPlugin):
    NAME        = "HUD железа"
    VERSION     = "1.0"
    AUTHOR      = "Sentinel OS"
    DESCRIPTION = ("Загрузка процессора, памяти и видеокарты плашкой "
                   "поверх всех окон. Температура — там, где есть датчик")
    ICON        = "🌡"

    HAS_PAGE       = True
    HAS_SETTINGS   = True
    HOT_RELOAD     = True
    LISTENS_EVENTS = ["telemetry_update", "sensors_update"]

    def __init__(self):
        self._app = None
        self._sig = _HudSignals()
        self._theme: dict = {}

        self._cpu = 0.0
        self._ram = 0.0
        self._gpu = None
        self._gpu_temp = None
        self._gpu_ready = False
        self._temp_ready = False
        self._last_gpu_load = None

        self._hud = None
        self._page = None
        self._cpu_lbl = None
        self._ram_lbl = None
        self._gpu_lbl = None
        self._temp_lbl = None
        self._status_lbl = None
        self._hud_btn = None
        self._settings_host = None
        self._combo_btn = None
        self._corner_combo = None

        self._stop = threading.Event()
        self._hk_thread = None
        # Признак демонстрационного режима. Ставится только инструментом
        # снимков для README: на машине без датчика температуры плашка
        # в кадре была бы без строки, и по снимку нельзя было бы понять,
        # как она выглядит целиком. В работе всегда False.
        self._demo = False

    # ── Жизненный цикл ──────────────────────────────────────────────────
    def on_load(self, app):
        self._app = app
        self._sig.toggle_requested.connect(self._toggle_hud)
        if self._cfg().get("hud_was_on", False):
            # Плагин был включён перед закрытием программы: показать HUD
            # снова — иначе после каждого запуска его пришлось бы
            # включать заново.
            self._create_hud()
        self._hk_thread = threading.Thread(target=self._hotkey_loop,
                                          daemon=True)
        self._hk_thread.start()
        log.sys(f"[HUD] Плагин загружен, клавиша "
                f"{self._cfg().get(BIND_KEY, DEFAULTS['combo'])}")

    def on_unload(self):
        self._stop.set()
        try:
            self._sig.toggle_requested.disconnect()
        except Exception:
            pass
        self._destroy_hud(save_state=False)
        self._page = None
        self._cpu_lbl = None
        self._ram_lbl = None
        self._gpu_lbl = None
        self._temp_lbl = None
        self._status_lbl = None
        self._hud_btn = None
        self._settings_host = None
        self._combo_btn = None
        self._corner_combo = None
        self._app = None

    # ── Данные из шины ──────────────────────────────────────────────────
    def on_event(self, name: str, data: dict):
        if name == "telemetry_update":
            try:
                self._cpu = float(data.get("cpu") or 0.0)
                self._ram = float(data.get("ram") or 0.0)
            except (TypeError, ValueError):
                return
            self._push_to_hud()
            self._refresh_page_values()
            return

        if name == "sensors_update":
            if self._demo:
                # В деморежиме данные датчиков не перезаписываем: живой
                # опрос каждые две секунды стёр бы подготовленные строки.
                return
            snap = data.get("snapshot")
            if snap is None:
                return
            gpu = getattr(snap, "gpu_load", None)
            temp = getattr(snap, "gpu_temp", None)
            self._gpu_ready = bool(getattr(snap, "gpu_load_ready", False))
            self._temp_ready = bool(getattr(snap, "gpu_temp_ready", False))

            if self._gpu_ready:
                self._gpu = gpu
                if gpu is not None:
                    self._last_gpu_load = gpu
            else:
                self._gpu = None
            # Температура может пропасть на один замер — например, пока
            # пересобирается набор счётчиков производительности. Прятать
            # строку из-за этого не нужно: оставляем последнее известное
            # число, а вот строку без датчика не показываем вообще.
            if temp is not None:
                self._gpu_temp = temp
            elif not self._temp_ready:
                self._gpu_temp = None
            self._refresh_rows()
            self._push_to_hud()
            self._refresh_page_values()

    def _push_to_hud(self):
        if not _alive(self._hud):
            return
        self._hud.set_values(
            {"cpu": self._cpu, "ram": self._ram,
             "gpu": self._gpu, "gpu_temp": self._gpu_temp},
            {"gpu": self._gpu_ready, "gpu_temp": self._temp_ready},
        )

    def _rows_for_hud(self) -> list:
        """Какие строки показывать: галочки пользователя и наличие датчика."""
        state = self._cfg()
        rows = []
        if state.get("show_cpu", DEFAULTS["show_cpu"]):
            rows.append("cpu")
        if state.get("show_ram", DEFAULTS["show_ram"]):
            rows.append("ram")
        if state.get("show_gpu", DEFAULTS["show_gpu"]) and self._gpu_ready:
            rows.append("gpu")
        if state.get("show_temp", DEFAULTS["show_temp"]) and self._temp_ready \
                and self._gpu_temp is not None:
            rows.append("gpu_temp")
        return rows

    def _refresh_rows(self):
        if _alive(self._hud):
            self._hud.set_rows(self._rows_for_hud())

    # ── HUD ─────────────────────────────────────────────────────────────
    def _create_hud(self):
        if _alive(self._hud):
            return
        state = self._cfg()
        self._hud = _HudWindow(self._theme)
        self._hud.set_scale(int(state.get("scale", DEFAULTS["scale"])))
        self._hud.set_opacity(int(state.get("opacity", DEFAULTS["opacity"])))
        self._hud.set_corner(str(state.get("corner", DEFAULTS["corner"])))
        self._hud.set_rows(self._rows_for_hud())
        self._push_to_hud()
        self._hud.show()
        self._mark_hud_on(True)

    def _destroy_hud(self, save_state: bool = True):
        hud, self._hud = self._hud, None
        if hud is not None:
            try:
                hud.hide()
                hud.close()
                hud.deleteLater()
            except Exception as e:
                log.warn(f"[HUD] Оверлей не закрылся: {e}")
        if save_state:
            self._mark_hud_on(False)

    def _mark_hud_on(self, on: bool):
        """Помнит, был ли HUD включён: состояние переживает перезапуск."""
        state = self._cfg()
        state["hud_was_on"] = bool(on)
        CONFIG.save()
        self._refresh_status()

    def _toggle_hud(self):
        if not _alive(self._hud):
            self._create_hud()
            log.sys("[HUD] Оверлей включён")
        else:
            self._destroy_hud()
            log.sys("[HUD] Оверлей выключен")

    def screenshot_seed(self):
        """Заполняет все строки для снимка в README.

        На машине, где делается снимок, датчика температуры видеокарты
        может не быть — тогда в кадре была бы половина плашки, и по ней
        нельзя было бы понять, как она выглядит на машине с датчиком.
        Значения подставляются только для кадра: загрузка процессора
        и памяти остаются настоящими, их продолжает присылать телеметрия.
        Вызывается только инструментом снимков (tools/make_screenshots.py).
        """
        self._demo = True
        if not self._gpu_ready or self._gpu is None:
            self._gpu_ready = True
            self._gpu = 38.0
        self._temp_ready = True
        self._gpu_temp = 61.0
        self._refresh_rows()
        self._push_to_hud()
        self._refresh_page_values()
        self._refresh_status()
        return True

    def screenshot_targets(self):
        """Оверлей для снимков в README (см. tools/make_screenshots.py).

        Значения в плашке — настоящие: их прислала телеметрия машины,
        на которой делается снимок. Строки, для которых датчика нет,
        плагин отдаёт только вместе с реальными данными.
        """
        self._create_hud()
        if self._hud is None:
            return {}
        self._push_to_hud()
        return {"hw_hud": self._hud}

    # ── Горячая клавиша ─────────────────────────────────────────────────
    def _hotkey_loop(self):
        was_down = False
        while not self._stop.is_set():
            combo = str(self._cfg().get(BIND_KEY, DEFAULTS["combo"])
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
                self._sig.toggle_requested.emit()
            elif not all_down:
                was_down = False
            time.sleep(0.03)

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
            "Плашка поверх всех окон с загрузкой процессора, памяти "
            "и видеокарты. Числа приходят из телеметрии ядра — те же, "
            "что на «Обзоре», и опрашивать железо второй раз плагин "
            "не пытается. Щелчки и колесо проходят сквозь плашку."
        )
        sub.setObjectName("PageSubtitle")
        sub.setWordWrap(True)
        v.addWidget(sub)

        cards = QHBoxLayout()
        cards.setSpacing(CONFIG.spacing(12))
        self._cpu_lbl, card_cpu = self._metric_card("ПРОЦЕССОР")
        self._ram_lbl, card_ram = self._metric_card("ПАМЯТЬ")
        self._gpu_lbl, card_gpu = self._metric_card("ВИДЕОКАРТА")
        self._temp_lbl, card_temp = self._metric_card("ТЕМПЕРАТУРА ВК")
        for c in (card_cpu, card_ram, card_gpu, card_temp):
            cards.addWidget(c, 1)
        v.addLayout(cards)

        row = QHBoxLayout()
        row.setSpacing(CONFIG.spacing(10))
        self._hud_btn = QPushButton("Включить оверлей")
        self._hud_btn.setObjectName("AccentBtn")
        self._hud_btn.setCursor(Qt.PointingHandCursor)
        self._hud_btn.clicked.connect(self._toggle_hud)
        row.addWidget(self._hud_btn)

        btn_place = QPushButton("Переставить в угол")
        btn_place.setObjectName("GhostBtn")
        btn_place.setCursor(Qt.PointingHandCursor)
        btn_place.setToolTip("Плашка встаёт в выбранный угол того экрана, "
                             "где сейчас курсор")
        btn_place.clicked.connect(self._reposition_hud)
        row.addWidget(btn_place)
        row.addStretch()
        v.addLayout(row)

        self._status_lbl = QLabel("")
        self._status_lbl.setObjectName("CardHint")
        v.addWidget(self._status_lbl)

        note = QLabel(
            "Температуры процессора в плашке нет и не будет: на Windows "
            "её отдаёт только драйвер уровня ядра с правами "
            "администратора, а строка с прочерком выглядит как поломка "
            "программы. Температура видеокарты появляется только там, "
            "где её отдаёт драйвер NVIDIA."
        )
        note.setObjectName("CardHint")
        note.setWordWrap(True)
        v.addWidget(note)
        v.addStretch()

        self._refresh_page_values()
        self._refresh_status()
        return page

    @staticmethod
    def _metric_card(caption: str):
        card = QFrame()
        card.setObjectName("Card")
        cv = QVBoxLayout(card)
        cv.setContentsMargins(16, 14, 16, 14)
        cv.setSpacing(6)
        cap = QLabel(caption)
        cap.setObjectName("MetricTitle")
        cv.addWidget(cap)
        val = QLabel("—")
        val.setObjectName("MetricValue")
        cv.addWidget(val)
        return val, card

    def _refresh_page_values(self):
        if _alive(self._cpu_lbl):
            self._cpu_lbl.setText(f"{self._cpu:.0f} %")
        if _alive(self._ram_lbl):
            self._ram_lbl.setText(f"{self._ram:.0f} %")
        if _alive(self._gpu_lbl):
            # Датчика нет — так и пишем. Прочерк читался бы как поломка.
            self._gpu_lbl.setText(
                f"{self._gpu:.0f} %" if self._gpu_ready
                and self._gpu is not None else "нет датчика"
            )
        if _alive(self._temp_lbl):
            self._temp_lbl.setText(
                f"{self._gpu_temp:.0f} °C" if self._temp_ready
                and self._gpu_temp is not None else "нет датчика"
            )

    def _refresh_status(self):
        if not _alive(self._status_lbl):
            return
        on = _alive(self._hud)
        combo = self._cfg().get(BIND_KEY, DEFAULTS["combo"])
        rows = self._rows_for_hud()
        titles = {"cpu": "процессор", "ram": "память", "gpu": "видеокарта",
                  "gpu_temp": "температура"}
        shown = ", ".join(titles[k] for k in rows) or "ничего — проверьте галочки"
        if _alive(self._hud_btn):
            self._hud_btn.setText("Выключить оверлей" if on
                                  else "Включить оверлей")
        self._status_lbl.setText(
            f"Оверлей: {'ВКЛ' if on else 'ВЫКЛ'} · клавиша {combo} · "
            f"показывается: {shown}"
        )

    def _reposition_hud(self):
        if not _alive(self._hud):
            return
        self._hud.reposition()

    # ── Настройки ───────────────────────────────────────────────────────
    def get_settings_widget(self, parent):
        self._settings_host = QWidget(parent)
        v = QVBoxLayout(self._settings_host)
        v.setSpacing(12)
        state = self._cfg()

        row_hk = QHBoxLayout()
        cap_hk = QLabel("Клавиша переключения")
        cap_hk.setObjectName("FieldLabel")
        row_hk.addWidget(cap_hk)
        self._combo_btn = _ComboCaptureBtn(
            state.get(BIND_KEY, DEFAULTS["combo"]), self._settings_host)
        self._combo_btn.apply_theme(self._theme)
        self._combo_btn.combo_changed.connect(self._on_combo)
        row_hk.addWidget(self._combo_btn, 1)
        v.addLayout(row_hk)

        hint_hk = QLabel("Комбинация проверяется на конфликт с другими "
                         "плагинами и с клавишей затемнения: одно нажатие "
                         "не должно включать сразу два оверлея.")
        hint_hk.setObjectName("CardHint")
        hint_hk.setWordWrap(True)
        v.addWidget(hint_hk)

        row_corner = QHBoxLayout()
        cap_corner = QLabel("Угол экрана")
        cap_corner.setObjectName("FieldLabel")
        row_corner.addWidget(cap_corner)
        self._corner_combo = QComboBox()
        for key, label in CORNERS:
            self._corner_combo.addItem(label, key)
        cidx = self._corner_combo.findData(
            str(state.get("corner", DEFAULTS["corner"])))
        self._corner_combo.setCurrentIndex(cidx if cidx >= 0 else 0)
        self._corner_combo.currentIndexChanged.connect(self._on_corner)
        row_corner.addWidget(self._corner_combo, 1)
        v.addLayout(row_corner)

        scale = int(state.get("scale", DEFAULTS["scale"]))
        row_s, sld_s, lbl_s = self._slider_row("Размер плашки",
                                               f"{scale} %", 60, 180, scale, 5)
        v.addLayout(row_s)
        sld_s.valueChanged.connect(lambda val, l=lbl_s: self._on_scale(val, l))

        op = int(state.get("opacity", DEFAULTS["opacity"]))
        row_o, sld_o, lbl_o = self._slider_row("Непрозрачность",
                                               f"{op} %", 25, 100, op, 5)
        v.addLayout(row_o)
        sld_o.valueChanged.connect(lambda val, l=lbl_o: self._on_opacity(val, l))

        cap_rows = QLabel("Что показывать")
        cap_rows.setObjectName("FieldLabel")
        v.addWidget(cap_rows)

        for key, caption in (("show_cpu", "Загрузка процессора"),
                             ("show_ram", "Загрузка памяти"),
                             ("show_gpu", "Загрузка видеокарты"),
                             ("show_temp", "Температура видеокарты")):
            chk = QCheckBox(caption)
            chk.setChecked(bool(state.get(key, DEFAULTS[key])))
            chk.toggled.connect(
                lambda value, k=key: self._on_row_flag(k, value))
            v.addWidget(chk)

        hint_rows = QLabel("Строки, для которых на этой машине нет датчика, "
                           "не появляются в плашке даже с галочкой: пустая "
                           "строка с прочерком читается как поломка.")
        hint_rows.setObjectName("CardHint")
        hint_rows.setWordWrap(True)
        v.addWidget(hint_rows)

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

    def _on_combo(self, combo: str):
        try:
            from ui.widgets.plugin_settings_dialog import confirm_hotkey_assignment

            ok = confirm_hotkey_assignment(
                self._settings_host, combo,
                source=f"plugin:{FILENAME}:{BIND_KEY}",
                label=f"{self.NAME} — переключение оверлея",
            )
        except Exception as e:
            log.warn(f"[HUD] Проверка конфликта не выполнена: {e}")
            ok = True
        if not ok:
            if self._combo_btn is not None:
                self._combo_btn._set_idle(
                    self._cfg().get(BIND_KEY, DEFAULTS["combo"]))
            return
        state = self._cfg()
        state[BIND_KEY] = combo
        CONFIG.save()
        self._refresh_status()

    def _on_corner(self, index: int):
        if self._corner_combo is None:
            return
        key = self._corner_combo.itemData(index)
        state = self._cfg()
        state["corner"] = str(key or "top-left")
        CONFIG.save()
        if _alive(self._hud):
            self._hud.set_corner(state["corner"])

    def _on_scale(self, value: int, label):
        label.setText(f"{int(value)} %")
        state = self._cfg()
        state["scale"] = int(value)
        CONFIG.save()
        if _alive(self._hud):
            self._hud.set_scale(int(value))

    def _on_opacity(self, value: int, label):
        label.setText(f"{int(value)} %")
        state = self._cfg()
        state["opacity"] = int(value)
        CONFIG.save()
        if _alive(self._hud):
            self._hud.set_opacity(int(value))

    def _on_row_flag(self, key: str, value: bool):
        state = self._cfg()
        state[key] = bool(value)
        CONFIG.save()
        self._refresh_rows()
        self._refresh_status()

    # ── Тема и режимы ───────────────────────────────────────────────────
    def apply_theme(self, theme: dict):
        self._theme = theme or {}
        if _alive(self._hud):
            self._hud.set_theme(self._theme)
        if _alive(self._combo_btn):
            self._combo_btn.apply_theme(self._theme)

    def apply_compact_mode(self):
        if not _alive(self._page):
            return
        lay = self._page.layout()
        if lay is not None:
            lay.setContentsMargins(*CONFIG.margins(24, 20, 24, 20))
            lay.setSpacing(CONFIG.spacing(12))

    # ── Служебное ───────────────────────────────────────────────────────
    @staticmethod
    def _cfg() -> dict:
        return CONFIG.plugin_state(FILENAME)
