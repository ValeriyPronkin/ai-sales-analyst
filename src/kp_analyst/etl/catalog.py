"""Что есть в выгрузке: таблицы, поля и их описания — только схема, без строк данных.

Нужно агенту, чтобы различать «в выгрузке этого нет» и «есть, но я это пока не считаю» (решение человека 13.11,
D-46). Поля — из самой выгрузки (схема SQLite, заголовок CSV), описания — из документации рядом с выгрузкой
(`DATA.md`: таблицы «Поле | Описание» под заголовком таблицы или файла). Если поле описано, но в выгрузке
его нет — его нет в каталоге: правда — выгрузка, а не документация.

Ни таблиц, ни полей в коде нет (D-11): всё читается из файлов.
"""

from __future__ import annotations

import csv
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

DOC_NAME = "DATA.md"
_HEADING = re.compile(r"^#{2,4}\s+`?([\w.]+)`?\s*(?:[—-]\s*(.*))?$")
_ROW = re.compile(r"^\|\s*`?(\w+)`?\s*\|\s*(.*?)\s*\|\s*$")


def parse_doc(text: str) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Из документации: описание таблицы/файла по имени и описания полей «Поле | Описание» по имени таблицы."""
    titles: dict[str, str] = {}
    fields: dict[str, dict[str, str]] = {}
    current: str | None = None
    para: list[str] = []
    for line in text.splitlines():
        h = _HEADING.match(line.strip())
        if h:
            current = h.group(1)
            if h.group(2):
                titles[current] = h.group(2).strip()
            para = []
            continue
        if current is None:
            continue
        r = _ROW.match(line.strip())
        if r and set(r.group(2)) - set("-: "):
            name, desc = r.group(1), r.group(2)
            if name.lower() not in {"поле", "field"}:
                fields.setdefault(current, {})[name] = desc
        elif line.strip() and not line.startswith("|") and current not in titles and not para:
            para.append(line.strip())
            titles[current] = line.strip()
    return titles, fields


def _sqlite_tables(path: Path) -> dict[str, list[str]]:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        conn.execute("PRAGMA query_only = ON")
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        return {n: [c[1] for c in conn.execute(f"PRAGMA table_info('{n}')")] for n in names}
    finally:
        conn.close()


def _csv_header(path: Path) -> list[str]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        sample = f.readline()
    delim = ";" if sample.count(";") >= sample.count(",") else ","
    return [c.strip() for c in next(csv.reader([sample], delimiter=delim)) if c.strip()]


def describe_sources(sources: list[Path]) -> list[dict[str, Any]]:
    """Каталог выгрузки: [{file, table, title, fields: [{name, desc}]}] — таблицы SQLite и CSV рядом с ними."""
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    dirs: list[Path] = []
    for src in sources:
        if src.parent not in dirs:
            dirs.append(src.parent)
    for d in dirs:
        doc = d / DOC_NAME
        titles, docs = parse_doc(doc.read_text(encoding="utf-8")) if doc.exists() else ({}, {})
        files = [s for s in sources if s.parent == d] + sorted(d.glob("*.csv"))
        for f in files:
            tables = {f.name: _csv_header(f)} if f.suffix.lower() == ".csv" else _sqlite_tables(f)
            for table, cols in tables.items():
                if (f.name, table) in seen:
                    continue
                seen.add((f.name, table))
                described = docs.get(table, {})
                out.append(
                    {
                        "file": f.name,
                        "table": table,
                        "title": titles.get(table, ""),
                        "fields": [{"name": c, "desc": described.get(c, "")} for c in cols],
                    }
                )
    return out


def render(catalog: list[dict[str, Any]]) -> str:
    """Каталог одной строкой на таблицу — для системного промпта."""
    lines = []
    for t in catalog:
        name = t["table"] if t["table"] == t["file"] else f"{t['file']} / {t['table']}"
        title = f" ({t['title']})" if t.get("title") else ""
        cols = ", ".join(f"{c['name']} — {c['desc']}" if c["desc"] else c["name"] for c in t["fields"])
        lines.append(f"- {name}{title}: {cols}")
    return "\n".join(lines)


def load_catalog(clean_db: Path) -> list[dict[str, Any]]:
    """Каталог из build_meta собранной clean.db; пусто, если базы нет или она собрана до D-46."""
    if not clean_db.exists():
        return []
    conn = sqlite3.connect(f"{clean_db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT value FROM build_meta WHERE key = 'catalog'").fetchone()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return list(json.loads(row[0])) if row else []
