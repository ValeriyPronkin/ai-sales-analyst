"""Что может уйти в LLM (CONSTRAINTS, D-5).

1. Сырые строки данных не уходят: в результатах инструментов запрещены поля уровня строки и ПДн.
   Нарушение — исключение до вызова провайдера, а не тихая чистка.
2. ПДн маскируются в любом тексте: телефоны, email, ИНН, ФИО (полные и с инициалами).
3. Известные имена клиентов и менеджеров заменяются псевдонимами `client#…` / `manager#…`;
   обратную подстановку делает UI после LLM (`Pseudonymizer.reveal`).
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kp_analyst.metrics.query import CLIENT_PREFIX, MANAGER_PREFIX

# Поля, которые означают «это строка данных или ПДн», где бы они ни встретились в результате инструмента.
FORBIDDEN_KEYS = frozenset(
    {"order_id", "line_no", "return_id", "phone", "inn", "client_name", "fio", "comment", "email"}
)
MAX_TOOL_ROWS = 60  # больше групп, чем отдаёт query(), — подозрительно похоже на выгрузку строк

MASK_PHONE = "[телефон]"
MASK_EMAIL = "[email]"
MASK_INN = "[ИНН]"
MASK_PERSON = "[ФИО]"

_UP = "А-ЯЁ"
_LO = "а-яё"
_SURNAME = rf"[{_UP}][{_LO}]+(?:-[{_UP}][{_LO}]+)?"
PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), MASK_EMAIL),
    (re.compile(r"(?<!\d)(?:\+7|8)[\s(-]*\d{3}[\s)-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}(?!\d)"), MASK_PHONE),
    # 10 или 12 цифр подряд; не часть десятичного числа (1234567890.45), но точка в конце фразы — не помеха
    (re.compile(r"(?<!\d)(?<!\d[.,])(?:\d{12}|\d{10})(?!\d|[.,]\d)"), MASK_INN),
    # Фамилия Имя Отчество
    (
        re.compile(rf"\b{_SURNAME}\s+[{_UP}][{_LO}]+\s+[{_UP}][{_LO}]+(?:вич|вна|ична|инична|кызы|оглы)\b"),
        MASK_PERSON,
    ),
    # Фамилия И.О. / Фамилия И. О. / И.О. Фамилия
    (re.compile(rf"\b{_SURNAME}\s+[{_UP}]\.\s?[{_UP}]\.?"), MASK_PERSON),
    (re.compile(rf"(?<![{_UP}{_LO}])[{_UP}]\.\s?[{_UP}]\.\s?{_SURNAME}\b"), MASK_PERSON),
]


class RawDataError(ValueError):
    """Попытка отправить в LLM строку данных или ПДн-поле."""


def mask_pii(text: str) -> str:
    for pattern, mask in PATTERNS:
        text = pattern.sub(mask, text)
    return text


def short_fio(fio: str) -> str:
    """«Выдумкина Ирина Петровна» → «Выдумкина И.П.»: форма без склонения, её можно вставить в любую фразу (П-5)."""
    parts = fio.split()
    if len(parts) < 2:
        return fio
    return parts[0] + " " + "".join(p[0] + "." for p in parts[1:3])


@dataclass
class Pseudonymizer:
    """Имя → псевдоним (в LLM) и псевдоним → подпись для человека (после LLM, П-1…П-5, D-57).

    Тёзки (одинаковое ФИО у разных кодов) в LLM не подставляются по имени — их нельзя различить; в подписи для
    человека у них код и город. Подписи собирает код по справочнику, а не модель.
    """

    forward: dict[str, str] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)  # псевдоним → подпись человеку
    manager_region: dict[str, str] = field(default_factory=dict)  # manager#КОД → регион по справочнику

    @classmethod
    def from_clean_db(cls, db: Path) -> Pseudonymizer:
        if not db.exists():
            return cls()
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
        try:
            forward: dict[str, str] = {}
            labels: dict[str, str] = {}
            for cid, name in conn.execute("SELECT client_id, client_name FROM clients WHERE client_name <> ''"):
                forward[str(name).strip()] = f"{CLIENT_PREFIX}{cid}"
                labels[f"{CLIENT_PREFIX}{cid}"] = str(name).strip()
            managers = conn.execute(
                "SELECT manager_code, fio, COALESCE(region, region_raw, '') FROM managers WHERE fio <> ''"
            ).fetchall()
        finally:
            conn.close()
        count: dict[str, int] = {}
        for _c, fio, _r in managers:
            count[str(fio).strip()] = count.get(str(fio).strip(), 0) + 1
        regions: dict[str, str] = {}
        for code, fio, region in managers:
            name, key = str(fio).strip(), f"{MANAGER_PREFIX}{code}"
            regions[key] = str(region)
            if count[name] == 1:
                forward[name] = key
                labels[key] = short_fio(name)
            else:  # тёзки: всегда с кодом и городом (П-1)
                labels[key] = f"{short_fio(name)} ({code}, {region})"
        return cls({k: v for k, v in forward.items() if len(k) >= 4}, labels, regions)

    def hide(self, text: str) -> str:
        for name in sorted(self.forward, key=len, reverse=True):
            if name in text:
                text = text.replace(name, self.forward[name])
        return text

    def label(self, pseudonym: str, region: str | None = None) -> str:
        """Подпись для человека. region — город среза: менеджер другого города — с пометкой города (П-4)."""
        if pseudonym in self.labels:
            text = self.labels[pseudonym]
            home = self.manager_region.get(pseudonym)
            if region and home and home != region and "(" not in text:
                text += f" ({home})"
            return text
        if pseudonym.startswith(MANAGER_PREFIX):
            code = pseudonym.removeprefix(MANAGER_PREFIX)
            return "без менеджера" if code in ("?", "") else f"{code} (нет в справочнике менеджеров)"
        if pseudonym.startswith(CLIENT_PREFIX):
            return f"клиент {pseudonym.removeprefix(CLIENT_PREFIX)} (нет в CRM)"
        return pseudonym

    def reveal(self, text: str, region: str | None = None) -> str:
        """Обратная подстановка — только для показа человеку, после LLM. Псевдонимов в тексте не остаётся (П-2)."""
        return re.sub(
            rf"(?:{re.escape(CLIENT_PREFIX)}|{re.escape(MANAGER_PREFIX)})(?:[\w-]+|\?)",
            lambda m: self.label(m.group(0), region),
            text,
        )


def _check_tool_payload(value: Any, path: str = "$") -> None:
    if isinstance(value, dict):
        bad = FORBIDDEN_KEYS.intersection(k.lower() for k in value)
        if bad:
            raise RawDataError(f"{path}: поля строк данных или ПДн не уходят в LLM: {', '.join(sorted(bad))}")
        for k, v in value.items():
            _check_tool_payload(v, f"{path}.{k}")
    elif isinstance(value, list):
        if len(value) > MAX_TOOL_ROWS:
            raise RawDataError(f"{path}: {len(value)} элементов — в LLM уходят только агрегаты (≤ {MAX_TOOL_ROWS})")
        for i, v in enumerate(value):
            _check_tool_payload(v, f"{path}[{i}]")


def _mask_strings(value: Any, pseudo: Pseudonymizer) -> Any:
    if isinstance(value, str):
        return mask_pii(pseudo.hide(value))
    if isinstance(value, dict):
        return {k: _mask_strings(v, pseudo) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_strings(v, pseudo) for v in value]
    return value


@dataclass
class Guard:
    pseudonymizer: Pseudonymizer = field(default_factory=Pseudonymizer)

    def prepare(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Сообщения → безопасные для отправки. Результаты инструментов: dict/list (проверяются) → JSON."""
        safe: list[dict[str, Any]] = []
        for msg in messages:
            out = dict(msg)
            content = msg.get("content")
            if msg.get("role") == "tool":
                if isinstance(content, str):
                    try:
                        content = json.loads(content)
                    except json.JSONDecodeError as exc:
                        raise RawDataError("результат инструмента должен быть структурой агрегатов") from exc
                _check_tool_payload(content)
                out["content"] = json.dumps(_mask_strings(content, self.pseudonymizer), ensure_ascii=False)
            elif isinstance(content, str):
                out["content"] = mask_pii(self.pseudonymizer.hide(content))
            safe.append(out)
        return safe
