"""Видео автоматической записью (задание 14): сценарий `docs/VIDEO.md` одним непрерывным дублем в браузере.

    VIDEO_Q6="вопрос со стороны" make video          # или: uv run --env-file .env python scripts/record_video.py

Скрипт поднимает сервис на отдельном порту (по умолчанию 8010), проходит 8 кадров в Chromium (Playwright) с записью
окна, останавливает сервис по PID и переводит запись webm → mp4 без правки содержимого (тот же дубль, другой
контейнер). Титры кадров — плашкой вверху страницы. Вопросы набираются видимо. Вопрос кадра 6 даёт
человек перед запуском (`VIDEO_Q6`, D-27); в скрипте и в git его нет. Дубль длиннее 2:58 помечается «не годен» —
резать нельзя, только переснять. Результат: `build/video/take-<время>.mp4` и журнал кадров `.json` рядом.

Голос (задание 16, D-77): синтезируется до записи (`scripts/voice.py`, текст — `docs/VIDEO.md`); запись ждёт голос —
кадр не кончается раньше, чем отзвучит его голос. После записи голос кладётся на фактическое время старта кадров
одной дорожкой, видео копируется без перекодирования: `take-<время>-voice.mp4` рядом с немым. `VOICE=0` — без голоса;
нет сети — немой дубль с предупреждением.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import voice as voice_mod

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "build" / "video"
LIMIT_S = 178.0  # 2:58 — с запасом до 3:00 (бриф: до 3 минут)
SLOW_S = 25.0  # ответ дольше — титр «агент пересчитывает…», не прерываем
TYPE_DELAY_MS = 35
READ_S = 5.0
W, H = 1440, 900

FRAMES: list[dict[str, Any]] = [
    {
        "id": 1,
        "title": "Сводку недели два аналитика собирают полтора дня, разовый вопрос ждёт от дня до недели. "
        "Это — данные заказчика, только чтение; качество проверено автоматически",
        "kind": "quality",
    },
    {
        "id": 2,
        "title": "Кадр 2 · Руководитель филиала спрашивает о своём городе — число, источник и оговорка о сбое",
        "questions": ["Сколько Казань наторговала в феврале 2026?"],
        "passport": True,
    },
    {
        "id": 3,
        "title": "Кадр 3 · Агентность: почему просела Самара → кто ушёл → на кого записаны",
        "questions": [
            "Почему Самара с лета просела?",
            "Сколько её клиентов ушло и на сколько денег?",
            "А на кого они сейчас записаны?",
        ],
    },
    {
        "id": 4,
        "title": "Кадр 4 · Сбой выгрузки раздул цифру — агент отличает ошибку данных от бизнеса",
        "questions": ["В выгрузке у меня февраль 278 миллионов — это мы так выстрелили?"],
        "reset": True,
    },
    {
        "id": 5,
        "title": "Кадр 5 · Данных нет — агент не выдумывает и говорит, что может",
        "questions": ["Какая у нас маржа по кофе в этом году?"],
        "reset": True,
    },
    {
        "id": 6,
        "title": "Кадр 6 · Вопрос задан человеком перед записью — ответ не заготовлен",
        "questions": ["<VIDEO_Q6>"],
        "reset": True,
    },
    {
        "id": 7,
        "title": "Кадр 7 · Сводка недели для коммерческого директора — одна кнопка",
        "kind": "summary",
        "reset": True,
    },
    {
        "id": 8,
        "title": "Кадр 8 · Как в проде: только чтение, российская модель в контуре; ≈ 47 тыс. ₽ в месяц",
        "kind": "prod",
        "reset": True,
    },
]

VIDEO_CSS = """
html, body { font-size: 19px !important; }
main { max-width: 1240px !important; }
textarea, button { font-size: 18px !important; }
#video-title { position: fixed; top: 0; left: 0; right: 0; z-index: 1000; padding: 12px 24px;
  background: #1d2330; color: #fff; font: 600 20px/1.35 system-ui, sans-serif; box-shadow: 0 2px 8px rgba(0,0,0,.25); }
main { padding-top: 84px !important; }
#video-note { position: fixed; bottom: 6px; right: 14px; z-index: 1000; font: 13px/1.3 system-ui, sans-serif;
  color: #6b7280; background: rgba(255,255,255,.85); padding: 2px 8px; border-radius: 4px; }
.prod { font-size: 17px !important; }
.prod pre { font: 16px/1.4 Menlo, "DejaVu Sans Mono", Consolas, monospace !important; color: var(--text); }
"""


def free_port(preferred: int) -> int:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])


def start_service(port: int) -> subprocess.Popen[bytes]:
    proc = subprocess.Popen(  # noqa: S603 — фиксированная команда, без ввода пользователя
        [sys.executable, "-m", "uvicorn", "kp_analyst.app:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    import urllib.request

    for _ in range(60):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                if json.loads(r.read()).get("data_ready"):
                    return proc
        except OSError:
            time.sleep(0.5)
    proc.terminate()
    raise SystemExit("сервис не поднялся: нет data_ready — сначала `make build`")


def set_title(page: Any, text: str) -> None:
    page.evaluate(
        """(t) => { let el = document.getElementById('video-title');
        if (!el) { el = document.createElement('div'); el.id = 'video-title'; document.body.prepend(el); }
        el.textContent = t; }""",
        text,
    )


def wait_enabled(page: Any, button_id: str, title: str, limit_s: float = 150.0) -> float:
    """Ждать, пока кнопка снова доступна (ответ пришёл). Дольше SLOW_S — титр «агент пересчитывает…»."""
    started = time.monotonic()
    slow_shown = False
    while True:
        if page.evaluate(f"!document.getElementById('{button_id}').disabled"):
            return time.monotonic() - started
        waited = time.monotonic() - started
        if waited > SLOW_S and not slow_shown:
            set_title(page, title + " · агент пересчитывает…")
            slow_shown = True
        if waited > limit_s:
            return waited
        page.wait_for_timeout(250)


def ask(page: Any, question: str, title: str) -> float:
    page.click("#question")
    page.keyboard.type(question, delay=TYPE_DELAY_MS)
    page.wait_for_timeout(300)
    page.click("#send")
    page.wait_for_timeout(200)
    waited = wait_enabled(page, "send", title)
    set_title(page, title)
    last = page.locator("#results .card").last
    last.scroll_into_view_if_needed()
    page.wait_for_timeout(int(READ_S * 1000))
    return waited


VOICE_NOTE = "Голос — синтез речи; видео — один дубль без монтажа"


def set_note(page: Any, text: str | None) -> None:
    """Мелкая строка внизу кадра 1: честно о голосе и о дубле."""
    page.evaluate(
        """(t) => { let el = document.getElementById('video-note');
        if (!t) { if (el) el.remove(); return; }
        if (!el) { el = document.createElement('div'); el.id = 'video-note'; document.body.append(el); }
        el.textContent = t; }""",
        text,
    )


def run_take(q6: str, base: str, voice: dict[int, tuple[Path, float]] | None = None) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    raw_dir = OUT_DIR / f"raw-{stamp}"
    log: dict[str, Any] = {"take": stamp, "frames": [], "q6_len": len(q6)}
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(
            viewport={"width": W, "height": H},
            record_video_dir=str(raw_dir),
            record_video_size={"width": W, "height": H},
        )
        page = ctx.new_page()
        rec_start = time.monotonic()  # запись видео идёт с открытия страницы: от него — таймкоды голоса
        page.goto(base)
        page.add_style_tag(content=VIDEO_CSS)
        page.wait_for_selector("#quality:not([hidden])", timeout=20000)
        take_start = time.monotonic()
        for fr in FRAMES:
            t0 = time.monotonic()
            set_title(page, fr["title"])
            set_note(page, VOICE_NOTE if voice and fr["id"] == 1 else None)
            waits: list[float] = []
            if fr.get("reset"):
                page.click("#reset")
                page.wait_for_timeout(400)
            kind = fr.get("kind")
            if kind == "quality":
                page.wait_for_timeout(3500)
                page.click("#quality-title")
                page.wait_for_timeout(5500)
                page.click("#quality-title")
                page.wait_for_timeout(600)
            elif kind == "summary":
                page.click("#weekly")
                page.wait_for_timeout(200)
                waits.append(wait_enabled(page, "weekly", fr["title"]))
                set_title(page, fr["title"])
                card = page.locator("#results .card").last
                card.scroll_into_view_if_needed()
                page.wait_for_timeout(3000)
                # прокрутка: таблица плана → «Главное»
                page.mouse.wheel(0, 420)
                page.wait_for_timeout(5000)
                page.mouse.wheel(0, 520)
                page.wait_for_timeout(5000)
            elif kind == "prod":
                page.click(".prod summary")
                page.wait_for_timeout(300)
                page.locator(".prod").scroll_into_view_if_needed()
                page.wait_for_timeout(9000)
            else:
                for q in fr["questions"]:
                    waits.append(ask(page, q6 if q == "<VIDEO_Q6>" else q, fr["title"]))
                if fr.get("passport"):
                    card = page.locator("#results .card").last
                    card.locator("details summary", has_text="Считал так").first.click()
                    page.wait_for_timeout(500)
                    page.mouse.wheel(0, 380)
                    page.wait_for_timeout(4500)
            if voice and fr["id"] in voice:
                # запись ждёт голос: кадр не кончается раньше, чем отзвучит его голос (+ пауза)
                left = t0 + voice[fr["id"]][1] + voice_mod.TAIL_S - time.monotonic()
                if left > 0:
                    page.wait_for_timeout(int(left * 1000))
            log["frames"].append(
                {
                    "frame": fr["id"],
                    "start_s": round(t0 - rec_start, 2),
                    "seconds": round(time.monotonic() - t0, 1),
                    "waits": [round(w, 1) for w in waits],
                    **({"voice_s": round(voice[fr["id"]][1], 1)} if voice and fr["id"] in voice else {}),
                }
            )
        total = time.monotonic() - take_start
        page.wait_for_timeout(1500)
        video = page.video
        ctx.close()
        browser.close()
        webm = Path(video.path()) if video else None
    log["total_s"] = round(total, 1)
    log["fit"] = total <= LIMIT_S
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    mp4 = OUT_DIR / f"take-{stamp}.mp4"
    if webm and webm.exists():
        import imageio_ffmpeg  # type: ignore[import-untyped]

        subprocess.run(  # noqa: S603 — перевод контейнера/кодека, без монтажа
            [
                imageio_ffmpeg.get_ffmpeg_exe(),
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(webm),
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-crf",
                "20",
                "-movflags",
                "+faststart",
                str(mp4),
            ],
            check=True,
        )
        log["video"] = str(mp4.relative_to(ROOT))
        if voice:
            voiced = OUT_DIR / f"take-{stamp}-voice.mp4"
            starts = {f["frame"]: f["start_s"] for f in log["frames"]}
            try:
                voice_mod.mix(mp4, starts, voice, voiced)
                log["video_voice"] = str(voiced.relative_to(ROOT))
            except (voice_mod.VoiceError, subprocess.CalledProcessError) as exc:
                log["voice_error"] = str(exc)
    (OUT_DIR / f"take-{stamp}.json").write_text(json.dumps(log, ensure_ascii=False, indent=1), encoding="utf-8")
    return log


def main() -> int:
    q6 = os.environ.get("VIDEO_Q6", "").strip()
    if not q6:
        print("нужен VIDEO_Q6: вопрос кадра 6 даёт человек прямо перед записью (D-27)", file=sys.stderr)
        return 2
    voice = None
    if os.environ.get("VOICE", "1") != "0":
        try:
            voice = voice_mod.prepare([fr["id"] for fr in FRAMES])
            print("голос: " + ", ".join(f"кадр {f} — {d:.1f} с" for f, (_p, d) in sorted(voice.items())))
        except voice_mod.VoiceError as exc:
            print(f"ВНИМАНИЕ: голоса не будет ({exc}) — пишу немой дубль", file=sys.stderr)
    port = free_port(int(os.environ.get("VIDEO_PORT", "8010")))
    proc = start_service(port)
    try:
        log = run_take(q6, f"http://127.0.0.1:{port}/", voice)
    finally:
        proc.terminate()  # остановка по PID дочернего процесса (CLAUDE.md: не pkill)
        proc.wait(timeout=10)
    for f in log["frames"]:
        print(
            f"кадр {f['frame']}: {f['seconds']:5.1f} с" + (f"  (ожидание ответов: {f['waits']})" if f["waits"] else "")
        )
    verdict = "годен" if log["fit"] else "НЕ ГОДЕН — длиннее 2:58, переснимите (резать нельзя)"
    print(f"дубль {log['take']}: {log['total_s']} с — {verdict}; {log.get('video', 'видео не записано')}")
    if voice:
        print(f"с голосом: {log.get('video_voice') or 'не сведено — ' + log.get('voice_error', '?')}")
    return 0 if log["fit"] else 1


if __name__ == "__main__":
    sys.exit(main())
