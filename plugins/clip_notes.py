"""
Буфер и заметки — плагин для Sentinel OS.

Собирает историю буфера обмена с поиском, закреплением и обратным
копированием в один щелчок, а рядом держит обычные заметки: то, что
не хочется искать в блокноте. Страница открывается клавишей
(по умолчанию CTRL+SHIFT+V) из любой программы.

Зачем: Windows хранит историю буфера только при включённом «Журнале
буфера обмена», без поиска и без закрепления, и обнуляет её при
перезагрузке. Здесь записи лежат в файле, переживают перезапуск
и умеют оставаться на месте пометкой «закреплено».

Где лежат данные:
    %APPDATA%\\SentinelOS\\plugin_data\\clip_notes.json

Приватность: плагин читает буфер обмена только когда включено слежение
(галочка в «Настройках»), пишет записи на диск пользователя и никуда
их не отправляет — ни в сеть, ни в журнал программы. Текст в sentinel.log
не попадает никогда.

Потоки: опрос буфера идёт в главном потоке (QTimer), клавиша —
в фоновом; из фонового потока в UI только Signal.
"""
from __future__ import annotations

import ctypes
import json
import os
import threading
import time
from pathlib import Path

from PySide6.QtCore import Qt, QObject, QTimer, Signal
from PySide6.QtGui import QKeyEvent, QMouseEvent
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QPushButton, QScrollArea, QSlider, QVBoxLayout, QWidget,
)

from core.config import CONFIG
from core.hotkeys import VK_MAP, _is_vk_down
from core.logger import log
from core.paths import APP_DATA
from plugins.base import SentinelPlugin
from shiboken6 import isValid


FILENAME = "clip_notes.py"

DEFAULTS = {
    "watch": True,                 # следить за буфером обмена
    "keep": 150,                   # сколько записей хранить
    "max_len": 4000,               # обрезать запись длиннее N знаков
    "page_rows": 60,               # сколько записей показывать на странице
    "combo": "CTRL+SHIFT+V",       # клавиша открытия страницы
    "only_in_app": False,          # срабатывать только когда окно активно
}

# Ключ бинда в состоянии плагина. Имя своё, а не из набора ядра
# (combo, bind_toggle_hud и прочие): ядро ищет конфликты по известным
# ему ключам, и чужое имя оно не увидит. Проверка при назначении
# всё равно работает — она смотрит на комбинацию, а не на имя ключа.
BIND_KEY = "bind_focus_notes"


def _alive(widget) -> bool:
    """Живой ли виджет.

    При выгрузке плагина и при Hot-Reload Qt удаляет C++-объекты,
    пока ссылки на них ещё лежат в Python: обращение к такому виджету
    роняет программу сообщением «Internal C++ object already deleted».
    Обновлять список записей может и событие шины, и щелчок — оба
    могут прийти уже после закрытия страницы.
    """
    return widget is not None and isValid(widget)


def _own_window_active() -> bool:
    """Активно ли окно самой программы.

    Нужно для режима «клавиша работает только в Sentinel OS»: без него
    CTRL+SHIFT+V перехватывался бы при наборе текста в любой программе
    и вытаскивал окно Sentinel наверх.
    """
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value) == os.getpid()
    except Exception:
        return False


class _NoteSignals(QObject):
    clipboard_taken = Signal()
    hotkey_pressed = Signal()


class _ComboCaptureBtn(QPushButton):
    """Кнопка захвата комбинации: нажал — и она записала клавиши.

    Своя копия, а не импорт из другого плагина: файл плагина ставится
    отдельно, и зависимость от чужого файла сломала бы установку
    в один клик.
    """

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

    # ── Вид ─────────────────────────────────────────────────────────────
    def _restyle(self):
        t = self._theme or {}
        acc = t.get("accent_primary", "#38bdf8")
        on_acc = t.get("text_on_accent", "#061019")
        warn = t.get("accent_warn", "#f59e0b")
        if self._listening:
            self.setStyleSheet(
                f"background: {warn}; color: {on_acc}; "
                "border-radius: 6px; padding: 6px 12px; font-weight: 700;"
            )
        else:
            self.setStyleSheet(
                f"background: {t.get('bg_card', '#111a2e')}; color: {acc}; "
                f"border: 1px solid {t.get('border', 'rgba(120,160,220,0.35)')}; "
                "border-radius: 6px; padding: 6px 12px; font-weight: 700;"
            )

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


class _NoteRow(QFrame):
    """Строка записи: щелчок копирует, кнопки — закрепить и удалить."""

    def __init__(self, parent, entry: dict, index: int,
                 on_copy, on_pin, on_delete, is_note: bool = False):
        super().__init__(parent)
        self.setObjectName("CatalogRow")
        self._on_copy = on_copy
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("Щелчок — скопировать запись обратно в буфер")

        row = QHBoxLayout(self)
        row.setContentsMargins(12, 8, 12, 8)
        row.setSpacing(10)

        left = QVBoxLayout()
        left.setSpacing(2)

        text = (entry.get("text") or "").strip()
        preview = " ".join(text.split())
        if len(preview) > 120:
            preview = preview[:120] + "…"

        lbl = QLabel(preview or "(пустая строка)")
        lbl.setObjectName("RowLabel")
        # Многострочный текст показываем одной строкой: строка списка
        # должна быть одной высоты, иначе список превращается в кашу.
        lbl.setWordWrap(False)
        left.addWidget(lbl)

        meta = QLabel(self._meta_text(entry, is_note))
        meta.setObjectName("RowHint")
        left.addWidget(meta)

        row.addLayout(left, 1)

        btn_pin = QPushButton("Открепить" if entry.get("pinned") else "Закрепить")
        btn_pin.setObjectName("GhostBtn")
        btn_pin.setCursor(Qt.PointingHandCursor)
        btn_pin.setToolTip("Закреплённая запись не удаляется при чистке")
        btn_pin.clicked.connect(lambda: on_pin(entry))
        row.addWidget(btn_pin)

        btn_del = QPushButton("Удалить")
        btn_del.setObjectName("DangerBtn")
        btn_del.setCursor(Qt.PointingHandCursor)
        btn_del.clicked.connect(lambda: on_delete(entry))
        row.addWidget(btn_del)

    @staticmethod
    def _meta_text(entry: dict, is_note: bool) -> str:
        kind = "заметка" if is_note or entry.get("note") else "буфер"
        stamp = time.strftime("%d.%m %H:%M", time.localtime(
            float(entry.get("ts") or 0)))
        signs = len(entry.get("text") or "")
        pinned = " · закреплено" if entry.get("pinned") else ""
        return f"{kind} · {stamp} · {signs} знаков{pinned}"

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.LeftButton:
            self._on_copy()
            event.accept()
            return
        super().mousePressEvent(event)


class ClipNotesPlugin(SentinelPlugin):
    NAME        = "Буфер и заметки"
    VERSION     = "1.0"
    AUTHOR      = "Sentinel OS"
    DESCRIPTION = ("История буфера обмена с поиском и закреплением плюс "
                   "свои заметки. Открывается клавишей из любой программы")
    ICON        = "📑"

    HAS_PAGE     = True
    HAS_SETTINGS = True
    HOT_RELOAD   = True

    def __init__(self):
        self._app = None
        self._sig = _NoteSignals()

        self._entries: list = []
        self._last_clip = ""
        self._dirty = False

        self._page = None
        self._rows_host = None
        self._search = None
        self._editor = None
        self._count_lbl = None
        self._chk_pinned = None
        self._settings_host = None
        self._combo_btn = None

        self._timer = None
        self._save_timer = None
        self._stop = threading.Event()
        self._hk_thread = None
        self._next_id = 1
        self._theme: dict = {}

    # ── Жизненный цикл ──────────────────────────────────────────────────
    def on_load(self, app):
        self._app = app
        self._sig.clipboard_taken.connect(self._on_clipboard)
        self._sig.hotkey_pressed.connect(self._on_hotkey)
        self._load()

        # Опрос буфера — в главном потоке: QClipboard не потокобезопасен,
        # а сама операция дешёвая (сравнение строки раз в секунду).
        self._timer = QTimer()
        self._timer.timeout.connect(self._poll_clipboard)
        self._timer.start(900)

        # Запись на диск — с задержкой: копирование идёт пачками,
        # и сохранять файл на каждую строку значит писать его десятки раз
        # в секунду.
        self._save_timer = QTimer()
        self._save_timer.setSingleShot(True)
        self._save_timer.timeout.connect(self._save)

        self._hk_thread = threading.Thread(target=self._hotkey_loop, daemon=True)
        self._hk_thread.start()

        log.sys(f"[БУФЕР] Записей загружено: {len(self._entries)}, "
                f"слежение: {'вкл' if self._cfg().get('watch', DEFAULTS['watch']) else 'выкл'}")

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
            self._sig.clipboard_taken.disconnect()
            self._sig.hotkey_pressed.disconnect()
        except Exception:
            pass
        self._save()
        self._entries = []
        self._page = None
        self._rows_host = None
        self._search = None
        self._editor = None
        self._count_lbl = None
        self._chk_pinned = None
        self._settings_host = None
        self._combo_btn = None
        self._app = None

    # ── Хранилище ───────────────────────────────────────────────────────
    @property
    def _file(self) -> Path:
        d = APP_DATA / "plugin_data"
        d.mkdir(parents=True, exist_ok=True)
        return d / "clip_notes.json"

    def _load(self):
        try:
            raw = json.loads(self._file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception as e:
            log.warn(f"[БУФЕР] Файл записей не прочитан: {e}")
            return
        entries = raw.get("entries") if isinstance(raw, dict) else None
        if not isinstance(entries, list):
            return
        clean = []
        for e in entries:
            if not isinstance(e, dict) or not (e.get("text") or "").strip():
                continue
            clean.append({
                "id": int(e.get("id") or 0),
                "ts": float(e.get("ts") or 0),
                "text": str(e.get("text") or ""),
                "pinned": bool(e.get("pinned")),
                "note": bool(e.get("note")),
            })
        # Свежие сверху: файл читается как лента и порядок должен
        # совпадать с тем, что видит пользователь.
        clean.sort(key=lambda e: e["ts"], reverse=True)
        self._entries = clean
        self._next_id = max([e["id"] for e in clean] + [0]) + 1

    def _save(self):
        if not self._dirty:
            return
        try:
            self._file.write_text(
                json.dumps({"entries": self._entries}, ensure_ascii=False,
                           indent=1),
                encoding="utf-8",
            )
            self._dirty = False
        except Exception as e:
            log.warn(f"[БУФЕР] Записи не сохранены: {e}")

    def _schedule_save(self):
        self._dirty = True
        if self._save_timer is not None:
            self._save_timer.start(1500)

    # ── Буфер обмена ────────────────────────────────────────────────────
    def _poll_clipboard(self):
        if not self._cfg().get("watch", DEFAULTS["watch"]):
            return
        try:
            text = QApplication.clipboard().text() or ""
        except Exception:
            return
        if not text.strip() or text == self._last_clip:
            return
        self._last_clip = text
        self._sig.clipboard_taken.emit()

    def _on_clipboard(self):
        """Кладёт текущий буфер в историю. Вызывается в главном потоке."""
        text = self._last_clip
        if not text.strip():
            return
        limit = int(self._cfg().get("max_len", DEFAULTS["max_len"]))
        if len(text) > limit:
            text = text[:limit] + "…"
        self._add(text, note=False)

    def _add(self, text: str, note: bool):
        text = (text or "").strip()
        if not text:
            return
        # Такая запись уже есть — поднимаем её наверх вместо дубликата:
        # один и тот же пароль или ссылку копируют много раз, и история
        # из двадцати одинаковых строк бесполезна.
        for i, e in enumerate(self._entries):
            if e["text"] == text:
                if i > 0:
                    self._entries.insert(0, self._entries.pop(i))
                if note:
                    e["note"] = True
                self._schedule_save()
                self._refresh_rows()
                return

        self._entries.insert(0, {
            "id": self._next_id,
            "ts": time.time(),
            "text": text,
            "pinned": False,
            "note": bool(note),
        })
        self._next_id += 1
        self._trim()
        self._schedule_save()
        self._refresh_rows()

    def _trim(self):
        """Держит размер истории в границах настройки.

        Закреплённые записи не выкидываются: пользователь отметил их
        именно для того, чтобы они не пропадали при чистке.
        """
        keep = int(self._cfg().get("keep", DEFAULTS["keep"]))
        pinned = [e for e in self._entries if e.get("pinned")]
        loose = [e for e in self._entries if not e.get("pinned")]
        limit = max(0, keep - len(pinned))
        if len(loose) > limit:
            del loose[limit:]
        self._entries = sorted(pinned + loose,
                               key=lambda e: e["ts"], reverse=True)

    # ── Горячая клавиша ─────────────────────────────────────────────────
    def _hotkey_loop(self):
        was_down = False
        while not self._stop.is_set():
            combo = str(self._cfg().get(BIND_KEY, DEFAULTS["combo"]) or "").upper()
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
                if not self._cfg().get("only_in_app", DEFAULTS["only_in_app"]) \
                        or _own_window_active():
                    self._sig.hotkey_pressed.emit()
            elif not all_down:
                was_down = False

            time.sleep(0.03)

    def _on_hotkey(self):
        """Открывает страницу плагина и поднимает окно программы."""
        app = self._app
        if app is None:
            return
        try:
            app.show()
            app.setWindowState(app.windowState() & ~Qt.WindowMinimized)
            app.raise_()
            app.activateWindow()
            key = f"plugin:{FILENAME}"
            if key in getattr(app, "pages", {}):
                app.sidebar.select(key)
            if _alive(self._search):
                self._search.setFocus()
                self._search.selectAll()
        except Exception as e:
            log.warn(f"[БУФЕР] Клавиша: не удалось открыть страницу: {e}")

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
            "История буфера обмена и свои заметки. Щелчок по записи "
            "возвращает её в буфер, «Закрепить» защищает от чистки, "
            f"клавиша {self._cfg().get(BIND_KEY, DEFAULTS['combo'])} "
            "открывает эту страницу из любой программы."
        )
        sub.setObjectName("PageSubtitle")
        sub.setWordWrap(True)
        v.addWidget(sub)

        # ── Своя заметка ────────────────────────────────────────────────
        card = QFrame()
        card.setObjectName("Card")
        cv = QVBoxLayout(card)
        cv.setContentsMargins(16, 14, 16, 14)
        cv.setSpacing(8)

        cap = QLabel("НОВАЯ ЗАМЕТКА")
        cap.setObjectName("MetricTitle")
        cv.addWidget(cap)

        self._editor = QPlainTextEdit()
        self._editor.setPlaceholderText(
            "Текст заметки. Длинные строки сохраняются целиком "
            "(до предела в настройках)."
        )
        self._editor.setFixedHeight(84)
        cv.addWidget(self._editor)

        row_save = QHBoxLayout()
        btn_save = QPushButton("Сохранить заметку")
        btn_save.setObjectName("AccentBtn")
        btn_save.setCursor(Qt.PointingHandCursor)
        btn_save.clicked.connect(self._save_note)
        row_save.addWidget(btn_save)
        hint = QLabel("Заметка хранится в файле на диске и переживает "
                      "перезапуск программы.")
        hint.setObjectName("CardHint")
        row_save.addWidget(hint)
        row_save.addStretch()
        cv.addLayout(row_save)
        v.addWidget(card)

        # ── Поиск и чистка ──────────────────────────────────────────────
        row_find = QHBoxLayout()
        row_find.setSpacing(CONFIG.spacing(10))

        self._search = QLineEdit()
        self._search.setPlaceholderText("Поиск по записям…")
        self._search.setClearButtonEnabled(True)
        self._search.textChanged.connect(lambda _: self._refresh_rows())
        row_find.addWidget(self._search, 1)

        self._chk_pinned = QCheckBox("Только закреплённые")
        self._chk_pinned.toggled.connect(lambda _: self._refresh_rows())
        row_find.addWidget(self._chk_pinned)

        btn_clear = QPushButton("Очистить незакреплённые")
        btn_clear.setObjectName("GhostBtn")
        btn_clear.setCursor(Qt.PointingHandCursor)
        btn_clear.clicked.connect(self._clear_unpinned)
        row_find.addWidget(btn_clear)
        v.addLayout(row_find)

        head = QHBoxLayout()
        cap2 = QLabel("ЗАПИСИ")
        cap2.setObjectName("SectionLabel")
        head.addWidget(cap2)
        self._count_lbl = QLabel("")
        self._count_lbl.setObjectName("CardHint")
        head.addWidget(self._count_lbl)
        head.addStretch()
        v.addLayout(head)

        scroll = QScrollArea()
        scroll.setObjectName("PageScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        self._rows_host = QWidget()
        rh = QVBoxLayout(self._rows_host)
        rh.setContentsMargins(0, 0, 6, 0)
        rh.setSpacing(6)
        rh.addStretch(1)
        scroll.setWidget(self._rows_host)
        v.addWidget(scroll, 1)

        self.apply_theme(self._theme)
        self._refresh_rows()
        return page

    def _refresh_rows(self):
        """Пересобирает список записей под текущий поиск и фильтр."""
        host = self._rows_host
        if not _alive(host):
            return

        lay = host.layout()
        # Чистим всё, кроме растяжки в конце.
        while lay.count() > 1:
            item = lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()

        needle = (self._search.text() if _alive(self._search)
                  else "").strip().lower()
        only_pinned = bool(_alive(self._chk_pinned)
                           and self._chk_pinned.isChecked())
        page_rows = int(self._cfg().get("page_rows", DEFAULTS["page_rows"]))

        shown = []
        for e in self._entries:
            if only_pinned and not e.get("pinned"):
                continue
            if needle and needle not in (e.get("text") or "").lower():
                continue
            shown.append(e)
            if len(shown) >= page_rows:
                break

        for e in shown:
            row = _NoteRow(host, e, 0,
                           on_copy=lambda ent=e: self._copy_back(ent),
                           on_pin=lambda ent=e: self._toggle_pin(ent),
                           on_delete=lambda ent=e: self._delete(ent))
            lay.insertWidget(lay.count() - 1, row)

        if _alive(self._count_lbl):
            total = len(self._entries)
            if shown:
                extra = "" if len(shown) >= total else f" (всего {total})"
                self._count_lbl.setText(f"показано {len(shown)}{extra}")
            else:
                self._count_lbl.setText(
                    "ничего не найдено" if (needle or only_pinned)
                    else "записей пока нет — скопируйте что-нибудь"
                )

    def _copy_back(self, entry: dict):
        try:
            QApplication.clipboard().setText(entry.get("text") or "")
            # Своё же копирование не должно попадать в историю как новая
            # запись: иначе список бесконечно растёт от собственных щелчков.
            self._last_clip = entry.get("text") or ""
            self._entries.insert(0, self._entries.pop(
                self._entries.index(entry)))
            entry["ts"] = time.time()
            self._schedule_save()
            self._refresh_rows()
        except Exception as e:
            log.warn(f"[БУФЕР] Не удалось скопировать запись: {e}")

    def _toggle_pin(self, entry: dict):
        entry["pinned"] = not entry.get("pinned")
        self._schedule_save()
        self._refresh_rows()

    def _delete(self, entry: dict):
        try:
            self._entries.remove(entry)
        except ValueError:
            pass
        self._schedule_save()
        self._refresh_rows()

    def _save_note(self):
        text = self._editor.toPlainText() if _alive(self._editor) else ""
        if not text.strip():
            return
        self._add(text, note=True)
        if _alive(self._editor):
            self._editor.clear()

    def _clear_unpinned(self):
        before = len(self._entries)
        self._entries = [e for e in self._entries if e.get("pinned")]
        removed = before - len(self._entries)
        self._schedule_save()
        self._refresh_rows()
        log.sys(f"[БУФЕР] Удалено незакреплённых записей: {removed}")

    # ── Настройки ───────────────────────────────────────────────────────
    def get_settings_widget(self, parent):
        self._settings_host = QWidget(parent)
        v = QVBoxLayout(self._settings_host)
        v.setSpacing(12)
        state = self._cfg()

        chk_watch = QCheckBox("Следить за буфером обмена")
        chk_watch.setChecked(bool(state.get("watch", DEFAULTS["watch"])))
        chk_watch.toggled.connect(self._on_watch)
        v.addWidget(chk_watch)

        hint = QLabel("Выключенное слежение значит, что плагин не читает "
                      "буфер вообще: остаются только заметки, сохранённые "
                      "вручную.")
        hint.setObjectName("CardHint")
        hint.setWordWrap(True)
        v.addWidget(hint)

        chk_app = QCheckBox("Клавиша срабатывает только в окне Sentinel OS")
        chk_app.setChecked(bool(state.get("only_in_app", DEFAULTS["only_in_app"])))
        chk_app.toggled.connect(self._on_only_in_app)
        v.addWidget(chk_app)

        hint_app = QLabel("Без этой галочки клавиша перехватывается в любой "
                          "программе и вытаскивает окно Sentinel наверх — "
                          "это мешает, если вы набираете текст в редакторе.")
        hint_app.setObjectName("CardHint")
        hint_app.setWordWrap(True)
        v.addWidget(hint_app)

        keep = int(state.get("keep", DEFAULTS["keep"]))
        row1, sld1, lbl1 = self._slider_row("Сколько записей хранить",
                                            str(keep), 20, 500, keep, 10)
        v.addLayout(row1)
        sld1.valueChanged.connect(lambda val, l=lbl1: self._on_keep(val, l))

        max_len = int(state.get("max_len", DEFAULTS["max_len"]))
        row2, sld2, lbl2 = self._slider_row("Обрезать запись длиннее",
                                            f"{max_len} знаков",
                                            200, 10000, max_len, 100)
        v.addLayout(row2)
        sld2.valueChanged.connect(lambda val, l=lbl2: self._on_max_len(val, l))

        rows = int(state.get("page_rows", DEFAULTS["page_rows"]))
        row3, sld3, lbl3 = self._slider_row("Показывать записей на странице",
                                            str(rows), 20, 200, rows, 10)
        v.addLayout(row3)
        sld3.valueChanged.connect(lambda val, l=lbl3: self._on_page_rows(val, l))

        row_hk = QHBoxLayout()
        cap = QLabel("Клавиша открытия страницы")
        cap.setObjectName("FieldLabel")
        row_hk.addWidget(cap)
        self._combo_btn = _ComboCaptureBtn(
            state.get(BIND_KEY, DEFAULTS["combo"]), self._settings_host)
        self._combo_btn.apply_theme(self._theme)
        self._combo_btn.combo_changed.connect(self._on_combo)
        row_hk.addWidget(self._combo_btn, 1)
        v.addLayout(row_hk)

        hint_hk = QLabel("Клавиша срабатывает целиком: сначала модификаторы, "
                         "потом буква или цифра. Кнопки мыши MOUSE3–MOUSE5 "
                         "тоже подходят.")
        hint_hk.setObjectName("CardHint")
        hint_hk.setWordWrap(True)
        v.addWidget(hint_hk)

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
        val.setMinimumWidth(90)
        val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(val)
        return row, sld, val

    def _on_watch(self, value: bool):
        state = self._cfg()
        state["watch"] = bool(value)
        CONFIG.save()
        log.sys(f"[БУФЕР] Слежение за буфером: "
                f"{'включено' if value else 'выключено'}")

    def _on_only_in_app(self, value: bool):
        state = self._cfg()
        state["only_in_app"] = bool(value)
        CONFIG.save()

    def _on_keep(self, value: int, label):
        label.setText(str(int(value)))
        state = self._cfg()
        state["keep"] = int(value)
        CONFIG.save()
        self._trim()
        self._refresh_rows()

    def _on_max_len(self, value: int, label):
        label.setText(f"{int(value)} знаков")
        state = self._cfg()
        state["max_len"] = int(value)
        CONFIG.save()

    def _on_page_rows(self, value: int, label):
        label.setText(str(int(value)))
        state = self._cfg()
        state["page_rows"] = int(value)
        CONFIG.save()
        self._refresh_rows()

    def _on_combo(self, combo: str):
        """Сохраняет бинд, спросив про конфликт.

        Без проверки два плагина занимают одну клавишу, и одно нажатие
        срабатывает у обоих — предупреждение есть в ядре, им и пользуемся.
        """
        try:
            from ui.widgets.plugin_settings_dialog import confirm_hotkey_assignment

            ok = confirm_hotkey_assignment(
                self._settings_host, combo,
                source=f"plugin:{FILENAME}:{BIND_KEY}",
                label=f"{self.NAME} — открытие страницы",
            )
        except Exception as e:
            log.warn(f"[БУФЕР] Проверка конфликта не выполнена: {e}")
            ok = True
        if not ok:
            if self._combo_btn is not None:
                self._combo_btn._set_idle(
                    self._cfg().get(BIND_KEY, DEFAULTS["combo"]))
            return

        state = self._cfg()
        state[BIND_KEY] = combo
        CONFIG.save()
        log.sys(f"[БУФЕР] Клавиша открытия страницы: {combo}")

    # ── Тема и режимы окна ──────────────────────────────────────────────
    def apply_theme(self, theme: dict):
        """Красит поля ввода, которые тема не оформляет сама.

        QLineEdit и QPlainTextEdit в дизайн-системе правил не имеют:
        без этого на светлой теме поле осталось бы белым прямоугольником
        с чёрным текстом посреди тёмной страницы. Цвета берутся
        из словаря темы, а не задаются числами.
        """
        self._theme = theme or {}
        t = self._theme
        field = (
            "QLineEdit, QPlainTextEdit {{"
            " background: {bg}; color: {fg};"
            " border: 1px solid {br}; border-radius: 8px;"
            " padding: 6px 8px;"
            " selection-background-color: {acc};"
            " selection-color: {on_acc}; }}"
            "QLineEdit:focus, QPlainTextEdit:focus {{ border: 1px solid {acc}; }}"
        ).format(
            bg=t.get("bg_panel", "#0d1524"),
            fg=t.get("text_main", "#e8ecf3"),
            br=t.get("border", "rgba(120,160,220,0.25)"),
            acc=t.get("accent_primary", "#38bdf8"),
            on_acc=t.get("text_on_accent", "#061019"),
        )
        # Правило ставится на контейнеры, а не на сами поля: QSS
        # родителя сам расходится по дочерним виджетам и не сбивает
        # каскад стилей темы у соседей.
        for w in (self._settings_host, self._page):
            if _alive(w):
                w.setStyleSheet(field)
        if _alive(self._combo_btn):
            self._combo_btn.apply_theme(self._theme)

    def apply_compact_mode(self):
        if self._page is None:
            return
        lay = self._page.layout()
        if lay is not None:
            lay.setContentsMargins(*CONFIG.margins(24, 20, 24, 20))
            lay.setSpacing(CONFIG.spacing(12))

    # ── Служебное ───────────────────────────────────────────────────────
    def screenshot_seed(self):
        """Строки для снимка страницы в README.

        Возвращает список текстов: инструмент снимков кладёт их
        в буфер обмена по одному, и плагин подхватывает их своим
        обычным опросом — в кадре получается настоящая история,
        а не нарисованная. В самой программе метод не вызывается.
        """
        return [
            "https://github.com/vladosic15-cpu/sentinel-os",
            "Собрать релиз: python tools\\sync_version.py, потом ISCC "
            "/DSourceDir=..\\dist\\SentinelOS",
            "Заявка №1482 — проверить до среды",
        ]

    @staticmethod
    def _cfg() -> dict:
        return CONFIG.plugin_state(FILENAME)
