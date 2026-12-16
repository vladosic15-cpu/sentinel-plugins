"""
Снимки плагинов для README.

Запуск (нужен установленный Sentinel OS из исходников или сама программа):

    python tools/make_screenshots.py --sentinel C:\\путь\\к\\sentinel

Что снимается:
  • docs/screenshots/page_<плагин>.png      — страница плагина в настоящем
                                              окне Sentinel OS: рейка
                                              разделов, шапка, статус-строка;
  • docs/screenshots/settings_<плагин>.png  — окно «⚙ Настройки»;
  • docs/screenshots/card_<плагин>.png      — карточка на «Обзоре»;
  • docs/screenshots/hud_<плагин>.png       — плавающий оверлей, если плагин
                                              его умеет (метод
                                              screenshot_targets()).

Почему снимки делает скрипт, а не человек: картинки в README стареют молча.
Через месяц на странице репозитория висит интерфейс прошлой версии, и никто
этого не замечает. Здесь же всё перерисовывается одной командой.

Два приёма, без которых снимок не получится:

  1. QT_QPA_PLATFORM=offscreen — интерфейс строится без рабочего стола,
     окно не появляется, а grab() отдаёт кадр. Переменную надо выставить
     до импорта PySide6: Qt читает её при создании QApplication.
  2. APPDATA подменяется на временную папку ДО импорта core.paths. Иначе
     снимок работал бы с настоящим %APPDATA% пользователя: подхватил бы его
     конфиг, его плагины и записал бы в его журнал чужие строки. Временная
     папка удаляется в конце, а вместе с ней — config.json и данные
     плагинов, созданные за время съёмки.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PLUGINS_DIR = REPO / "plugins"

WINDOW_SIZE = (1400, 880)      # окно целиком, как в README программы
SETTINGS_SIZE = (560, 460)     # окно настроек плагина
CARD_SIZE = (360, 118)         # карточка на «Обзоре»: она не выше 100 px
HUD_MARGIN = 14                # поля вокруг оверлея на снимке


def _pump(app, ms: int = 350):
    """Прокручивает цикл событий: без него таймеры и анимации не идут."""
    from PySide6.QtCore import QEventLoop, QTimer

    loop = QEventLoop()
    QTimer.singleShot(max(1, int(ms)), loop.quit)
    loop.exec()
    app.processEvents()


def _save_image(image, path: Path, note: str = "") -> bool:
    """Сохраняет кадр и печатает строку отчёта."""
    if image is None or image.isNull() or image.width() < 2:
        print(f"  FAIL {path.name}: кадр пустой")
        return False
    if not image.save(str(path), "PNG"):
        print(f"  FAIL {path.name}: не сохранился")
        return False
    size_kb = path.stat().st_size // 1024
    tail = f"  {note}" if note else ""
    print(f"  OK   {path.name:32} {image.width()}x{image.height()}, "
          f"{size_kb} КБ{tail}")
    return True


def _close_log_handlers():
    """Закрывает файловые обработчики журнала перед удалением папки.

    Журнал Sentinel OS пишется в файл и держит его открытым до конца
    работы процесса, а Windows не удаляет папку, в которой есть открытый
    файл. Без этого временная папка съёмки оставалась в %TEMP% после
    каждого запуска.
    """
    try:
        import logging

        for name in ("Sentinel", "root"):
            logger = logging.getLogger(name)
            for handler in list(logger.handlers):
                try:
                    handler.close()
                    logger.removeHandler(handler)
                except Exception:
                    pass
        logging.shutdown()
    except Exception:
        pass


def _plugin_files(only=None):
    """Файлы плагинов репозитория по алфавиту."""
    files = sorted(p for p in PLUGINS_DIR.glob("*.py")
                   if not p.name.startswith("_"))
    if only:
        want = {name if name.endswith(".py") else f"{name}.py" for name in only}
        files = [p for p in files if p.name in want]
    return files


def _standalone_shot(app, theme, widget, width: int, height: int,
                     backdrop: bool = True):
    """Кадр отдельного виджета на фоне темы.

    Страницы и оверлеи рисуются на прозрачном фоне: снимок «как есть»
    получился бы с чёрными полями вместо панели. Поэтому виджет
    кладётся в контейнер с цветом фона темы.
    """
    from PySide6.QtGui import QColor, QPainter, QPixmap
    from PySide6.QtWidgets import QWidget, QVBoxLayout

    from ui.theme.themes import color as theme_color

    host = QWidget()
    host.setStyleSheet(
        "background: {};".format(
            theme_color(theme.get("bg_dark", "#0b0f18"), "#0b0f18").name()
        )
    )
    lay = QVBoxLayout(host)
    lay.setContentsMargins(0, 0, 0, 0)
    widget.setParent(host)
    lay.addWidget(widget)
    host.resize(width, height)
    host.show()
    _pump(app, 260)

    shot = host.grab()
    if not backdrop:
        canvas = QPixmap(shot.size())
        canvas.fill(QColor(theme.get("bg_dark", "#0b0f18")))
        p = QPainter(canvas)
        p.drawPixmap(0, 0, shot)
        p.end()
        shot = canvas
    result = shot
    widget.setParent(None)
    host.hide()
    host.deleteLater()
    return result


def _seed(app, plug, win=None):
    """Готовит данные для снимка страницы.

    Плагин может объявить метод screenshot_seed(). Если он вернёт список
    строк — они по очереди кладутся в буфер обмена и плагин подхватывает
    их своим обычным опросом (так снимается история буфера). Если он
    вернёт что-то иное — считается, что данные уже готовы внутри плагина
    (так снимаются графики сети, которым нужен простой канала).

    Это единственный компромисс инструмента: без подготовки на снимках
    были бы пустые списки — на простое машины ни буфер, ни сеть ничего
    не показывают. Каждый плагин, у которого такой метод есть,
    помечает его комментарием.
    """
    seed = getattr(plug, "screenshot_seed", None) if plug is not None else None
    if not callable(seed):
        return
    try:
        result = seed()
    except Exception as e:
        print(f"  (подготовка данных не удалась: {e.__class__.__name__}: {e})")
        return

    if isinstance(result, (list, tuple)):
        from PySide6.QtWidgets import QApplication

        for text in result:
            QApplication.clipboard().setText(str(text))
            # Опрос буфера в плагине идёт раз в 0.9 с — без паузы
            # строка не успела бы попасть в историю.
            _pump(app, 1150)
        return
    _pump(app, 600)


def main() -> int:
    ap = argparse.ArgumentParser(description="Снимки плагинов Sentinel OS")
    ap.add_argument("--sentinel", required=True,
                    help="папка проекта Sentinel OS (там, где main.pyw)")
    ap.add_argument("--out", default=str(REPO / "docs" / "screenshots"),
                    help="папка для снимков")
    ap.add_argument("--theme", default="graphite",
                    help="ключ темы: graphite, paper или ice")
    ap.add_argument("--only", nargs="*", default=None,
                    help="снять только эти плагины (имена файлов или основы)")
    args = ap.parse_args()

    sentinel = Path(args.sentinel).expanduser().resolve()
    if not (sentinel / "main.pyw").exists():
        print(f"Не похоже на Sentinel OS: {sentinel}")
        print("В папке нет main.pyw. Укажите путь к корню проекта.")
        return 2

    out_dir = Path(args.out).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    plugins = _plugin_files(args.only)
    if not plugins:
        print("В plugins/ нет ни одного плагина")
        return 2

    # ── Окружение: offscreen + временный APPDATA ────────────────────────
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    temp_root = Path(tempfile.mkdtemp(prefix="sentinel-shots-"))
    os.environ["APPDATA"] = str(temp_root)
    sys.dont_write_bytecode = True
    if str(sentinel) not in sys.path:
        sys.path.insert(0, str(sentinel))

    # Плагины кладём туда, откуда их читает загрузчик: %APPDATA%\SentinelOS\plugins
    user_dir = temp_root / "SentinelOS" / "plugins"
    user_dir.mkdir(parents=True, exist_ok=True)
    for path in plugins:
        shutil.copy2(path, user_dir / path.name)

    # Конфигурация для сессии съёмки. Главное здесь — выключенный
    # сортировщик: программа запускает его вместе с окном, а работает он
    # с НАСТОЯЩЕЙ папкой «Загрузки» пользователя. Снимок — это показ
    # интерфейса, и наводить порядок в чужих файлах он не имеет права.
    # Раньше сортировщик стартовал: файлов в «Загрузках» не оказалось,
    # и обошлось, но полагаться на это нельзя.
    (temp_root / "SentinelOS" / "config.json").write_text(
        json.dumps({
            "sorter_enabled": False,
            "shade_enabled": False,
            "terminal_open": False,
            "inspector_open": False,
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(f"Sentinel OS: {sentinel}")
    print(f"Временные данные: {temp_root}")
    print(f"Тема: {args.theme}, плагинов: {len(plugins)}\n")

    try:
        from PySide6.QtWidgets import QApplication
    except Exception as e:
        print(f"PySide6 недоступен: {e}")
        print("Снимки делаются из исходников: pip install -r requirements.txt")
        shutil.rmtree(temp_root, ignore_errors=True)
        return 1

    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)

    failed = 0
    try:
        from core.config import CONFIG
        from ui.theme import fonts, qss
        from ui.theme.themes import get_theme

        fonts.load()
        fonts.apply_to(app)
        theme = get_theme(args.theme)
        app.setStyleSheet(qss.build(theme))

        from plugins.loader import plugin_loader
        from ui.main_window import MainWindow

        win = MainWindow()
        win.resize(*WINDOW_SIZE)
        win.show()
        # Датчики опрашиваются раз в две секунды: без паузы строки панели
        # «Система» остались бы с прочерками.
        for _ in range(4):
            _pump(app, 800)

        # ── 1. Страницы плагинов ────────────────────────────────────────
        print("Страницы плагинов")
        for path in plugins:
            key = f"plugin:{path.name}"
            if key not in win.pages:
                lp = plugin_loader.plugins.get(path.name)
                reason = getattr(lp, "error", None) or "страница не создана"
                print(f"  FAIL {path.name}: {reason}")
                failed += 1
                continue

            lp = plugin_loader.plugins.get(path.name)
            plug = getattr(lp, "plugin", None) if lp is not None else None

            try:
                win.sidebar.select(key)
            except Exception as e:
                print(f"  FAIL {path.name}: страница не открылась: {e}")
                failed += 1
                continue
            _pump(app, 500)
            # Данные готовятся В САМЫЙ ПОСЛЕДНИЙ МОМЕНТ, перед щелчком
            # затвора: плагины живут по таймерам (опрос буфера раз в 0.9 с,
            # счётчики сети раз в секунду), и наполненные заранее цифры
            # к моменту снимка успевали смениться на нули.
            _seed(app, plug, win)
            if not _save_image(win.grab(), out_dir / f"page_{path.stem}.png"):
                failed += 1

        # ── 2. Окна настроек ───────────────────────────────────────────
        print("\nНастройки")
        for path in plugins:
            lp = plugin_loader.plugins.get(path.name)
            plug = getattr(lp, "plugin", None) if lp is not None else None
            if plug is None or not getattr(plug, "HAS_SETTINGS", False):
                continue
            # Кнопка настроек появляется только у того плагина, который
            # реально переопределил get_settings_widget: заглушка базового
            # класса возвращает None, и окно вышло бы пустым.
            from plugins.base import SentinelPlugin

            if plug.__class__.get_settings_widget is \
                    SentinelPlugin.get_settings_widget:
                continue
            try:
                from ui.widgets.plugin_settings_dialog import (
                    PluginSettingsDialog,
                )

                dlg = PluginSettingsDialog(win, plug, path.name, theme)
                dlg.resize(*SETTINGS_SIZE)
                dlg.show()
                _pump(app, 380)
                if not _save_image(dlg.grab(),
                                   out_dir / f"settings_{path.stem}.png"):
                    failed += 1
                dlg.close()
                dlg.deleteLater()
            except Exception as e:
                print(f"  FAIL настройки {path.name}: "
                      f"{e.__class__.__name__}: {e}")
                failed += 1

        # ── 3. Карточки на «Обзоре» ────────────────────────────────────
        print("\nКарточки на «Обзоре»")
        for path in plugins:
            lp = plugin_loader.plugins.get(path.name)
            plug = getattr(lp, "plugin", None) if lp is not None else None
            if plug is None or not getattr(plug, "HAS_DASHBOARD", False):
                continue
            # Карточка по умолчанию выключена — включаем на время снимка,
            # в конфиге она появляется только у временной папки данных.
            CONFIG.set_plugin_on_dashboard(path.name, True)
            host = plug.get_dashboard_widget(None)
            if host is None:
                continue
            shot = _standalone_shot(app, theme, host, *CARD_SIZE)
            if not _save_image(shot, out_dir / f"card_{path.stem}.png"):
                failed += 1

        # ── 4. Плавающие оверлеи ───────────────────────────────────────
        # Плагин отдаёт их сам методом screenshot_targets(): окно оверлея
        # живёт вне иерархии главного окна, и «заглянуть» в него снаружи
        # нельзя, не зная имени приватного поля.
        print("\nОверлеи")
        hud_dir = out_dir
        for path in plugins:
            lp = plugin_loader.plugins.get(path.name)
            plug = getattr(lp, "plugin", None) if lp is not None else None
            fn = getattr(plug, "screenshot_targets", None) if plug else None
            if fn is None:
                continue
            try:
                targets = fn() or {}
            except Exception as e:
                print(f"  FAIL оверлей {path.name}: {e}")
                failed += 1
                continue
            for name, widget in targets.items():
                if widget is None:
                    continue
                hint = widget.sizeHint()
                w = max(120, widget.width() or hint.width())
                h = max(60, widget.height() or hint.height())
                shot = _standalone_shot(app, theme, widget,
                                        w + HUD_MARGIN * 2,
                                        h + HUD_MARGIN * 2)
                target = hud_dir / f"hud_{name}.png"
                if not _save_image(shot, target):
                    failed += 1

        plugin_loader.unload_all()
        win.hide()
    finally:
        # Временная папка со своим config.json удаляется: после снимков
        # в системе не остаётся ни настроек, ни данных плагинов.
        #
        # Перед удалением закрываем файловые обработчики журнала: файл
        # sentinel.log остаётся открытым до конца работы процесса, и Windows
        # не даёт удалить папку с ним (WinError 32). Раньше из-за этого
        # папки копились в %TEMP%, а ошибка гасилась флагом ignore_errors.
        _close_log_handlers()
        try:
            shutil.rmtree(temp_root)
        except OSError as e:
            print(f"\nВременную папку убрать не удалось: {temp_root}")
            print(f"  ({e.__class__.__name__}: {e})")
            print("  Её можно удалить вручную — программа уже закрыта.")

    print()
    if failed:
        print(f"Не снято кадров: {failed}")
        return 1
    print(f"Готово. Снимки в {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
