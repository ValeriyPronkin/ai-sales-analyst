"""Названия городов и клиентов в вопросе: падежи, опечатки, латиница, сокращения, часть названия (I-14, D-40).

Похожее значение находит код, не модель, и молча не подставляет (как год в D-31):
- одно похожее → вопрос переписывается на точное название, ответ начинается с допущения
  «„Казан“ в данных нет — считаю: Казань»;
- несколько похожих → переспрашиваем, модель не вызывается;
- падеж («в Казани») — не допущение, это то же название.

Справочники — из самих данных (clean.db) и словаря синонимов; литералов из данных в коде нет (D-11).
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from kp_analyst.etl.normalize import Dictionaries

_LAT2CYR = [
    ("shch", "щ"), ("sch", "щ"), ("yo", "ё"), ("zh", "ж"), ("kh", "х"), ("ts", "ц"), ("ch", "ч"), ("sh", "ш"),
    ("yu", "ю"), ("ya", "я"), ("a", "а"), ("b", "б"), ("v", "в"), ("g", "г"), ("d", "д"), ("e", "е"), ("z", "з"),
    ("i", "и"), ("y", "ы"), ("k", "к"), ("l", "л"), ("m", "м"), ("n", "н"), ("o", "о"), ("p", "п"), ("r", "р"),
    ("s", "с"), ("t", "т"), ("u", "у"), ("f", "ф"), ("h", "х"), ("c", "к"), ("w", "в"), ("x", "кс"), ("j", "й"),
]  # fmt: skip
_TOKEN_RE = re.compile(r"[a-zа-яё0-9]+", re.IGNORECASE)
_QUOTED_RE = re.compile(r"[«\"“]([^»\"”]+)[»\"”]")
GENERIC_SHARE = 0.02  # слово клиента, которое есть больше чем у 2 % клиентов, — тип («ООО», «Ресторан»), не имя
MAX_OPTIONS = 5


def norm(text: str) -> str:
    return text.lower().replace("ё", "е")


def tokens(text: str) -> list[str]:
    return [norm(t) for t in _TOKEN_RE.findall(text)]


def translit(word: str) -> str:
    out = word.lower()
    for lat, cyr in _LAT2CYR:
        out = out.replace(lat, cyr)
    return norm(out)


def forms(word: str) -> set[str]:
    """Падежные формы слова названия: «казань» → казани, казанью; «челны» → челнах, челнам…"""
    w = norm(word)
    out = {w}
    if w.endswith("ь"):
        b = w[:-1]
        out |= {b + "и", b + "ью"}
    elif w.endswith(("а", "я")):
        b = w[:-1]
        out |= {b + e for e in ("ы", "и", "е", "у", "ю", "ой", "ей")}
    elif w.endswith(("ий", "ый")):
        b = w[:-2]
        out |= {b + e for e in ("его", "ем", "ему", "им", "ого", "ом", "ому", "ым")}
    elif w.endswith(("ые", "ие")):
        b = w[:-2]
        out |= {b + e for e in ("ых", "ым", "ыми", "их", "им", "ими")}
    elif w.endswith(("ы", "и")):
        b = w[:-1]
        out |= {b + e for e in ("ах", "ам", "ами", "ов")}
    elif w[-1:].isalpha() and w[-1] not in "аеёиоуыэюя":
        out |= {w + e for e in ("а", "е", "у", "ом")}
    return out


def _distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _typo(word: str, target_forms: set[str]) -> bool:
    if len(word) < 4:
        return False
    limit = 1 if len(word) <= 6 else 2
    return any(abs(len(word) - len(f)) <= limit and _distance(word, f) <= limit for f in target_forms)


@dataclass(frozen=True)
class Mention:
    raw: str  # как написано в вопросе
    kind: str  # region | client
    options: tuple[str, ...]  # точные названия из данных
    exact: bool  # то же название (падеж) — не допущение


@dataclass
class Index:
    regions: list[str]
    synonyms: dict[str, str]  # norm(написание из словаря) → регион
    clients: dict[str, set[str]]  # имя клиента → его слова
    client_vocab: set[str] = field(default_factory=set)  # слова имён, кроме типовых

    @classmethod
    def load(cls, db: Path, dicts: Dictionaries | None = None) -> Index:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            regions = sorted(r[0] for r in conn.execute("SELECT DISTINCT region FROM clients WHERE region IS NOT NULL"))
            names = [str(r[0]).strip() for r in conn.execute("SELECT client_name FROM clients WHERE client_name <> ''")]
        finally:
            conn.close()
        synonyms: dict[str, str] = {}
        for key, canon in (dicts.regions if dicts else {}).items():
            spelled = " ".join(tokens(key))
            if spelled and spelled != " ".join(tokens(canon)):
                synonyms[spelled] = canon
        clients = {n: set(tokens(n)) for n in names}
        # Имя — часть в кавычках («Уют-5»); вне кавычек — тип и форма («ООО», «Ресторан»). Без кавычек — все слова,
        # кроме самых частых (они тоже тип).
        df: dict[str, int] = {}
        for toks in clients.values():
            for t in toks:
                df[t] = df.get(t, 0) + 1
        generic = {t for t, n in df.items() if n > GENERIC_SHARE * max(len(clients), 1)}
        vocab: set[str] = set()
        for n in names:
            quoted = _QUOTED_RE.findall(n)
            words = tokens(" ".join(quoted)) if quoted else [t for t in tokens(n) if t not in generic]
            vocab |= {t for t in words if not t.isdigit()}
        return cls(regions, synonyms, clients, vocab)

    # --- города ---------------------------------------------------------------------------------------------

    def _region_hits(self, q_tokens: list[str], raw_tokens: list[str]) -> list[Mention]:
        hits: list[Mention] = []
        used: set[int] = set()
        words = {r: [norm(w) for w in tokens(r)] for r in self.regions}
        # 1) полное название в любом падеже — точное; синоним из словаря — другое написание
        for r, ws in sorted(words.items(), key=lambda x: -len(x[1])):
            n = len(ws)
            for i in range(len(q_tokens) - n + 1):
                span = set(range(i, i + n))
                if used & span:
                    continue
                if all(q_tokens[i + k] in forms(ws[k]) for k in range(n)):
                    hits.append(Mention(" ".join(raw_tokens[i : i + n]), "region", (r,), exact=True))
                    used |= span
        for syn, canon in sorted(self.synonyms.items(), key=lambda x: -len(x[0].split())):
            st = syn.split()
            for i in range(len(q_tokens) - len(st) + 1):
                span = set(range(i, i + len(st)))
                if not used & span and q_tokens[i : i + len(st)] == st:
                    hits.append(Mention(" ".join(raw_tokens[i : i + len(st)]), "region", (canon,), exact=False))
                    used |= span
        # 2) отдельное слово: сокращение, часть составного названия, латиница, опечатка
        for i, (t, raw) in enumerate(zip(q_tokens, raw_tokens, strict=True)):
            if i in used:
                continue
            options: list[str] = []
            for r, ws in words.items():
                initials = "".join(w[0] for w in ws)
                if len(ws) > 1 and raw.isupper() and t == initials:
                    options.append(r)
                elif len(ws) > 1 and len(t) >= 4 and any(t in forms(w) for w in ws):
                    options.append(r)  # «Челны», «Новгороде»
                elif re.fullmatch(r"[a-z]+", t) and any(
                    translit(t) in forms(w) or _typo(translit(t), forms(w)) for w in ws
                ):
                    options.append(r)  # латиница
                elif any(_typo(t, forms(w)) for w in ws) and t not in self.client_vocab:
                    options.append(r)  # опечатка
            if options:
                hits.append(Mention(raw, "region", tuple(sorted(set(options))), exact=False))
                used.add(i)
        return hits

    # --- клиенты --------------------------------------------------------------------------------------------

    def _client_hits(self, q_tokens: list[str], raw_text: str) -> list[Mention]:
        """Имя клиента: подряд идущие слова вопроса, среди них есть число и слово имени («Уют 5», «Сеть Уют-5»)."""
        hits: list[Mention] = []
        i = 0
        while i < len(q_tokens):
            best: tuple[int, list[str]] | None = None
            for n in range(min(5, len(q_tokens) - i), 1, -1):
                gram = q_tokens[i : i + n]
                if not any(g.isdigit() for g in gram) or not any(g in self.client_vocab for g in gram):
                    continue
                found = [name for name, toks in self.clients.items() if set(gram) <= toks]
                if found:
                    best = (n, found)
                    break
            if best is None:
                i += 1
                continue
            n, found = best
            raw = _raw_span(raw_text, q_tokens[i : i + n])
            exact = len(found) == 1 and found[0] in raw_text  # имя целиком, как в данных, — защита скроет его сама
            hits.append(Mention(raw, "client", tuple(sorted(found)), exact=exact))
            i += n
        return hits

    def find(self, question: str) -> list[Mention]:
        raw_tokens = _TOKEN_RE.findall(question)
        q_tokens = [norm(t) for t in raw_tokens]
        return self._client_hits(q_tokens, question) + self._region_hits(q_tokens, raw_tokens)


def _raw_span(text: str, toks: list[str]) -> str:
    pattern = r"[\W_]*".join(re.escape(t) for t in toks)
    m = re.search(pattern, norm(text))
    return text[m.start() : m.end()] if m else " ".join(toks)


@dataclass
class Resolution:
    question: str  # вопрос для модели: другое написание заменено точным названием
    assumptions: list[str]  # строки допущений — первыми в ответе
    clarify: str | None  # переспрос, если вариантов несколько
    hint: str | None = None  # подсказка модели (тёзки среди менеджеров)


def resolve(question: str, index: Index) -> Resolution:
    assumptions: list[str] = []
    ambiguous: list[Mention] = []
    q = question
    for m in index.find(question):
        if m.exact:
            continue
        if len(m.options) > 1:
            ambiguous.append(m)
            continue
        canon = m.options[0]
        q = re.sub(rf"(?<!\w){re.escape(m.raw)}(?!\w)", canon.replace("\\", "\\\\"), q, count=1)
        what = "города" if m.kind == "region" else "клиента"
        assumptions.append(f"«{m.raw}» — такого {what} в данных нет, считаю: {m.options[0]}.")
    if ambiguous:
        parts = []
        for m in ambiguous:
            opts = list(m.options[:MAX_OPTIONS])
            more = f" и ещё {len(m.options) - MAX_OPTIONS}" if len(m.options) > MAX_OPTIONS else ""
            parts.append(f"«{m.raw}» — в данных несколько похожих: {'; '.join(opts)}{more}.")
        return Resolution(question, [], " ".join(parts) + " Уточните, какой имеется в виду.")
    return Resolution(q, assumptions, None)


# --- менеджер по фамилии (П-13, D-57): человек кодов не знает -------------------------------------------------

_SURNAME_LIKE = re.compile(
    r"(?<![А-ЯЁа-яё])([А-ЯЁ][а-яё]+(?:ов|ев|ёв|ин|ын|ск|цк)(?:а|у|ой|ым|е|ом|ого|ой|ую|ая|ий|ой)?)(?![а-яё])"
)


_CAPITALIZED = re.compile(r"(?<![А-ЯЁа-яё])([А-ЯЁ][а-яё]{2,})(?![а-яё])")
_GENITIVE_PREP = {"у", "от", "для", "без", "до", "из", "около", "после", "кроме"}


def surname_lemmas(word: str, prev: str = "") -> set[str]:
    """Начальные формы фамилии обоих родов по слову в любом падеже (07, п.2, D-63): «Петровой» → петрова, петров;
    «Петрову» → петров, петрова; «Шаблоновым» → шаблонов; «Сосновского» → сосновский."""
    w = norm(word)
    out = set()
    for end, repl in (
        ("ского", ("ский",)),
        ("скому", ("ский",)),
        ("ским", ("ский",)),
        ("ском", ("ский",)),
        ("ской", ("ская", "ский")),
        ("скую", ("ская",)),
        ("ого", ("ий", "ой", "ый")),
        ("ому", ("ий", "ой", "ый")),
        ("ная", ("ная",)),
        ("ную", ("ная",)),
        ("ной", ("ная", "на")),
        # «-ой/-ою» у фамилий на -ов/-ин — только женская (мужская — «-ым»)
        ("ой", ("а",)),
        ("ым", ("",)),
        ("ом", ("",)),
        ("ою", ("а",)),
        ("у", ("", "а")),
        ("е", ("",)),
        # «-а» после «у/от/для…» — родительный мужской (женский был бы «-ой»)
        ("а", ("",) if norm(prev) in _GENITIVE_PREP else ("", "а")),
        ("ы", ("",)),
    ):
        if w.endswith(end) and len(w) - len(end) >= 3:
            out |= {w[: len(w) - len(end)] + r for r in repl}
            break
    return out or {w}


def _surname_forms(surname: str) -> set[str]:
    """Падежные формы фамилии обоих родов: «Петрова» ↔ «Петров», «Петровой», «Петрову»…"""
    w = norm(surname)
    base = w[:-1] if w.endswith("а") and w[-2:-1] in ("в", "н") else w
    if base.endswith(("ский", "цкий")):
        b = base[:-2]
        return {b + e for e in ("ий", "ого", "ому", "им", "ом", "ая", "ой", "ую")}
    if base.endswith("ская") or base.endswith("цкая"):
        b = base[:-2]
        return {b + e for e in ("ий", "ого", "ому", "им", "ом", "ая", "ой", "ую")}
    return {base + e for e in ("", "а", "у", "ым", "е", "ом", "ой", "ых", "ы")}


@dataclass(frozen=True)
class ManagerRef:
    code: str
    fio: str
    region: str
    fire_date: str | None

    def label(self) -> str:
        parts = self.fio.split()
        short = parts[0] + " " + "".join(p[0] + "." for p in parts[1:3]) if len(parts) > 1 else self.fio
        fired = f", увольнение {self.fire_date}" if self.fire_date else ""
        return f"{self.code} {short} ({self.region}{fired})"


def load_managers(db: Path) -> list[ManagerRef]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT manager_code, fio, COALESCE(region, region_raw, ''), NULLIF(fire_date, '') FROM managers "
            "WHERE fio <> '' ORDER BY manager_code"
        ).fetchall()
    finally:
        conn.close()
    return [ManagerRef(str(c), str(f).strip(), str(r), d) for c, f, r, d in rows]


def _nominative(word: str, lemmas: set[str]) -> str:
    """Для текста переспроса: женская форма на «-а» по слову в «-ой/-у», иначе слово как есть."""
    w = norm(word)
    fem = next((lm for lm in lemmas if lm.endswith("а") and lm != w), None)
    base = fem if w.endswith(("ой", "ою", "у")) and fem else w
    return base.capitalize()


def known_word_forms(names: list[str]) -> set[str]:
    """Слова названий (города, категории, каналы) во всех падежах — не фамилии: «Набережных Челнов» ≠ «Челнов»."""
    out: set[str] = set()
    for name in names:
        for t in tokens(name):
            out |= forms(t)
    return out


def resolve_manager(question: str, managers: list[ManagerRef], known_words: set[str]) -> Resolution:
    """Фамилия менеджера в вопросе → ФИО (дальше его скрывает псевдонимизатор); тёзки — переспрос; фамилии нет
    в справочнике, но есть похожие (фамилия или отчество от неё) — переспрос со списком, без вызова модели."""
    q = question
    for m in _CAPITALIZED.finditer(question):
        word = m.group(1)
        if norm(word) in known_words:
            continue  # город, клиент, категория — не фамилия
        before = question[: m.start(1)].split()
        lemmas = surname_lemmas(word, before[-1] if before else "")
        hits = [r for r in managers if norm(r.fio.split()[0]) in lemmas]
        if len(hits) == 1:
            q = q.replace(word, hits[0].fio, 1)
            continue
        if len(hits) > 1:
            # тёзки: решает модель по смыслу вопроса (отказ на запись — не переспрос); список — от кода
            listed = "; ".join(r.label() for r in hits)
            return Resolution(
                question,
                [],
                None,
                f"«{word}» — в справочнике несколько менеджеров: {listed}. Если вопросу нужен один из них — "
                "переспроси, кого имели в виду, назвав их так же (код, фамилия, город).",
            )
        if not _SURNAME_LIKE.fullmatch(word):
            continue  # не похоже на фамилию — «такой нет, похожие» не предлагаем
        stems = {lm[:-1] if lm.endswith("а") else lm for lm in lemmas}
        similar = [
            r
            for r in managers
            if any(norm(p).startswith(st) for p in r.fio.split()[1:] for st in stems if len(st) >= 4)
            or any(_distance(norm(r.fio.split()[0]), lm) <= 1 for lm in lemmas)
        ]
        if not similar and re.search(r"менедж", question, re.IGNORECASE):
            return Resolution(
                question,
                [],
                f"Менеджера с фамилией {sorted(lemmas, key=len)[-1].capitalize()} в справочнике нет. Назовите, "
                "пожалуйста, город или код менеджера — или спросите «какие менеджеры работают в …».",
            )
        if similar:
            listed = "; ".join(r.label() for r in similar)
            return Resolution(
                question,
                [],
                f"Менеджера с фамилией {_nominative(word, lemmas)} в справочнике нет. Похожие: {listed}. "
                "Кого имели в виду?",
            )
    return Resolution(q, [], None)
