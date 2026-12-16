"""
Выпуск версии: каждый плагин — отдельный файл для скачивания.

Запуск из корня репозитория (нужен GitHub CLI, `gh`, и вход в него):

    python tools/make_release.py                  # тег v1.0
    python tools/make_release.py --tag v1.1       # новый тег
    python tools/make_release.py --dry-run        # показать, что будет сделано

Зачем выпуск, а не ссылка на файл в репозитории: пользователю нужен один
плагин, а не весь набор. Ассеты выпуска дают прямую ссылку вида

    https://github.com/<владелец>/<репозиторий>/releases/latest/download/disk_inspector.py

— она отдаёт ровно один .py и всегда указывает на последнюю версию. Ссылка
на файл внутри репозитория (raw) тоже работает, но не версионируется:
через полгода непонятно, что за версию скачал человек.

Что делает скрипт:
  1. читает метаданные плагинов (NAME, VERSION, описание) без импорта
     самих файлов — тянуть в память PySide6 ради двух строк незачем;
  2. проверяет, что каждый файл компилируется: выпускать файл с опечаткой
     не должно быть возможно;
  3. пишет заметки к выпуску таблицей «плагин — версия — что делает»;
  4. вызывает gh: создаёт выпуск с пятью ассетами или, если тег уже есть,
     перезаливает файлы поверх (--clobber), чтобы повтор не падал.
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PLUGINS_DIR = REPO / "plugins"

# Где искать gh: в PATH его может не быть сразу после установки —
# установщик правит переменные среды, а уже открытый терминал их не видит.
GH_CANDIDATES = (
    r"C:\Program Files\GitHub CLI\gh.exe",
    r"C:\Program Files (x86)\GitHub CLI\gh.exe",
)


def find_gh() -> str | None:
    found = shutil.which("gh")
    if found:
        return found
    for path in GH_CANDIDATES:
        if Path(path).exists():
            return path
    return None


def read_meta(path: Path) -> dict:
    """Вытаскивает NAME, VERSION и описание из файла плагина.

    Разбор текстом, а не импортом: у плагинов на уровне модуля стоит
    `from plugins.base import SentinelPlugin`, и импорт потребовал бы
    путей Sentinel OS и PySide6 — выпуск не должен зависеть от того,
    что установлено на машине.
    """
    text = path.read_text(encoding="utf-8")

    def grab(field: str) -> str:
        m = re.search(rf'^\s*{field}\s*=\s*"([^"]*)"', text, re.M)
        return m.group(1).strip() if m else ""

    name = grab("NAME") or path.stem
    version = grab("VERSION") or "—"

    # Описание: сначала DESCRIPTION, потом первая содержательная строка
    # докстроки — у части плагинов DESCRIPTION собран из нескольких строк
    # в скобках, и регулярка до первой кавычки поймала бы только её начало,
    # а у докстроки первая строка пустая: текст начинается со следующей.
    desc = grab("DESCRIPTION")
    if not desc:
        m = re.search(r'"""(.*?)"""', text, re.S)
        if m:
            for line in m.group(1).splitlines():
                line = line.strip()
                if line:
                    desc = line
                    break
    # «Журнал событий — плагин для Sentinel OS.» → «Журнал событий»
    desc = re.split(r"\s+—\s+", desc)[0].strip()
    return {"name": name, "version": version, "desc": desc}


def collect() -> list[dict]:
    items = []
    for path in sorted(PLUGINS_DIR.glob("*.py")):
        if path.name.startswith("_"):
            continue
        meta = read_meta(path)
        meta["file"] = path
        items.append(meta)
    return items


def check_compiles(path: Path) -> str | None:
    """Компилирует файл без запуска. Возвращает текст ошибки или None."""
    try:
        compile(path.read_text(encoding="utf-8"), str(path), "exec")
        return None
    except SyntaxError as e:
        return f"строка {e.lineno}: {e.msg}"


def notes(items: list[dict], tags_url: str) -> str:
    rows = ["| Плагин | Версия | Файл | Что делает |", "|---|---|---|---|"]
    for it in items:
        rows.append(
            f"| {it['name']} | {it['version']} | `{it['file'].name}` | "
            f"{it['desc']} |"
        )
    return (
        "Каждый плагин — отдельный файл: скачивайте нужный, остальные\n"
        "не обязательны. Установка в Sentinel OS: раздел «Плагины» →\n"
        "«📥 Загрузить плагин» → выбрать скачанный `.py`.\n\n"
        + "\n".join(rows)
        + "\n\nСторонних библиотек ни одному плагину не требуется.\n"
        + f"Исходники и описания: {tags_url}\n"
    )


def run(cmd: list[str], dry: bool, stdin_text: str | None = None) -> int:
    shown = " ".join(cmd)
    print("  $ " + (shown if stdin_text is None
                   else shown + "   (заметки — со стандартного ввода)"))
    if dry:
        return 0
    if stdin_text is None:
        return subprocess.call(cmd)
    # subprocess.call аргумента input не принимает: заметки идут
    # через run(), который умеет отдать их на стандартный ввод.
    # Кодировка задаётся явно: по умолчанию берётся кодировка консоли
    # (cp1251), а в заметках есть стрелки и тире, которых в ней нет —
    # выпуск падал с UnicodeEncodeError.
    return subprocess.run(cmd, input=stdin_text, text=True,
                          encoding="utf-8", errors="replace").returncode


def main() -> int:
    ap = argparse.ArgumentParser(description="Выпуск плагинов отдельными файлами")
    ap.add_argument("--tag", default="v1.0", help="тег выпуска, по умолчанию v1.0")
    ap.add_argument("--dry-run", action="store_true",
                    help="только показать, что будет сделано")
    args = ap.parse_args()

    items = collect()
    if not items:
        print("В plugins/ нет ни одного плагина")
        return 2

    print(f"Плагинов найдено: {len(items)}\n")
    bad = 0
    for it in items:
        err = check_compiles(it["file"])
        mark = "OK  " if not err else "FAIL"
        if err:
            bad += 1
        print(f"  {mark} {it['file'].name:22} v{it['version']:6} {it['name']}"
              + (f" — {err}" if err else ""))
    if bad:
        print(f"\nФайлов с ошибкой: {bad} — выпуск остановлен")
        return 1

    gh = find_gh()
    if gh is None and not args.dry_run:
        print("\nНе найден gh (GitHub CLI).")
        print("Установить: winget install --id GitHub.cli")
        print("Войти: gh auth login")
        return 2

    owner_repo = "vladosic15-cpu/sentinel-plugins"
    if gh is not None:
        try:
            out = subprocess.run(
                [gh, "repo", "view", "--json", "nameWithOwner",
                 "-q", ".nameWithOwner"],
                cwd=str(REPO), capture_output=True, text=True, timeout=60,
            )
            if out.returncode == 0 and out.stdout.strip():
                owner_repo = out.stdout.strip()
        except Exception:
            pass

    repo_url = f"https://github.com/{owner_repo}"
    body = notes(items, repo_url)
    files = [str(it["file"]) for it in items]

    print(f"\nРепозиторий: {owner_repo}")
    print(f"Тег: {args.tag}")
    print("Ассеты (по одному файлу на плагин):")
    for it in items:
        print(f"  {repo_url}/releases/latest/download/{it['file'].name}")

    print()
    # Если выпуск уже есть — не падаем, а догружаем файлы поверх:
    # повторный выпуск после правки плагина должен работать.
    #
    # Существование проверяется на СЕРВЕРЕ, а не по локальным ссылкам:
    # выпуск создаётся на GitHub, и локально тега может не быть вовсе —
    # тогда повторный запуск пытался бы создать его заново и падал
    # с «release already exists», а файлы в выпуске оставались бы старыми.
    # Заметки передаются через стандартный ввод (--notes-file -):
    # многострочный текст в аргументе командной строки Windows калечится
    # кодировкой консоли, а файл пришлось бы создавать и убирать.
    has_release = False
    if gh is not None:
        probe = subprocess.run([gh, "release", "view", args.tag],
                               cwd=str(REPO), capture_output=True,
                               text=True, encoding="utf-8",
                               errors="replace")
        has_release = probe.returncode == 0
    if not has_release:
        has_release = subprocess.run(
            ["git", "rev-parse", "-q", "--verify", f"refs/tags/{args.tag}"],
            cwd=str(REPO), capture_output=True, text=True).returncode == 0

    if has_release:
        code = run([gh or "gh", "release", "upload", args.tag, *files,
                    "--clobber"], args.dry_run)
        code2 = run([gh or "gh", "release", "edit", args.tag,
                     "--notes-file", "-"], args.dry_run, stdin_text=body)
        code = code or code2
    else:
        code = run([gh or "gh", "release", "create", args.tag,
                    "--title", args.tag, "--notes-file", "-", *files],
                   args.dry_run, stdin_text=body)

    print()
    if code:
        print(f"gh завершился с кодом {code}")
        return code
    print("Готово. Ссылки выше отдают по одному файлу каждая.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
