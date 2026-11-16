"""Голос видео синтезом речи (D-77, D-78): фразы по шагам из `docs/VIDEO.md` → аудио на шаг и длительности.

    uv run --env-file .env python scripts/voice.py           # синтез всех фраз (кэш) и длительности
    uv run --env-file .env python scripts/voice.py --probe   # пробы голосов Яндекса: build/voice/probe-*.wav

Текст — один источник: блок «## Голос по шагам» в `docs/VIDEO.md`, строки `- **<шаг>.** текст` (шаг — `2q`, `3a1`,
`f1`…; какой шаг когда звучит, решает `scripts/record_video.py`). Разметка Яндекса в тексте: `+` перед ударной
гласной, `sil<[300]>` — пауза. Для edge разметка снимается.

Движок — `VOICE_ENGINE=yandex|edge` (по умолчанию yandex): Yandex SpeechKit API v1 `tts:synthesize`, ключ
`YANDEX_TTS_API_KEY` из окружения (в выводе и журналах его нет); без ключа — предупреждение и edge-tts. Наружу уходит
только текст фраз. Кэш — `build/video/voice/` по хэшу (движок, голос, скорость, текст). Сбой сети — до 4 попыток.
Сведение — `mix()`: каждая фраза на фактический таймкод своего шага, одна дорожка поверх; видео копируется без
перекодирования (не монтаж: картинка не меняется).
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import subprocess
import sys
import time
import wave
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VIDEO_MD = ROOT / "docs" / "VIDEO.md"
CACHE = ROOT / "build" / "video" / "voice"
PROBE_DIR = ROOT / "build" / "voice"
YANDEX_URL = "https://tts.api.cloud.yandex.net/speech/v1/tts:synthesize"
YANDEX_VOICE = "ermil"
YANDEX_EMOTION = "good"  # выбор человека на слух (#21, D-78)
YANDEX_SPEED = "1.0"
YANDEX_RATE = 48000
EDGE_VOICE = "ru-RU-DmitryNeural"
TAIL_S = 0.5  # кадр не кончается раньше голоса + эта пауза
GAP_S = 0.25  # пауза между фразами
SILENCE_MAX_S = 2.0  # тишина дольше — дефект дубля
REQ_TIMEOUT_S = 45.0
PROBE_VOICES = [("filipp", None), ("ermil", None), ("zahar", None), ("ermil", "good")]

_BLOCK = re.compile(r"^## Голос по шагам\s*$(.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL)
_LINE = re.compile(r"^- \*\*([0-9a-z]+)\.\*\*\s+(.+)$", re.MULTILINE)
_MARKUP = re.compile(r"\s*sil<\[\d+\]>\s*|\+(?=[аеёиоуыэюяАЕЁИОУЫЭЮЯ])")
_DURATION = re.compile(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)")


class VoiceError(RuntimeError):
    pass


class VoiceRejected(VoiceError):
    """Сервис отказал (400/401/403): повтор не поможет."""


@dataclass(frozen=True)
class Engine:
    name: str  # yandex | edge
    voice: str
    speed: str
    emotion: str | None = None

    @property
    def ext(self) -> str:
        return "wav" if self.name == "yandex" else "mp3"


def engine() -> Engine:
    """Движок из окружения: yandex по умолчанию; без ключа — edge с предупреждением."""
    want = os.environ.get("VOICE_ENGINE", "yandex").strip().lower()
    if want == "yandex":
        if os.environ.get("YANDEX_TTS_API_KEY", "").strip():
            return Engine(
                "yandex",
                os.environ.get("YANDEX_VOICE", YANDEX_VOICE),
                os.environ.get("YANDEX_SPEED", YANDEX_SPEED),
                os.environ.get("YANDEX_EMOTION", YANDEX_EMOTION) or None,
            )
        print("ВНИМАНИЕ: нет YANDEX_TTS_API_KEY — голос edge-tts (ударения не задать)", file=sys.stderr)
    return Engine("edge", EDGE_VOICE, "+0%")


def voice_texts(md: str | None = None) -> dict[str, str]:
    """Фразы по шагам из блока «## Голос по шагам»."""
    text = VIDEO_MD.read_text(encoding="utf-8") if md is None else md
    block = _BLOCK.search(text)
    if not block:
        return {}
    return {k: t.strip() for k, t in _LINE.findall(block.group(1))}


def plain(text: str) -> str:
    """Текст без разметки Яндекса — для edge и подсчёта слов."""
    return re.sub(r"\s{2,}", " ", _MARKUP.sub(lambda m: "" if m.group(0) == "+" else " ", text)).strip()


def words(text: str) -> int:
    return len(re.findall(r"[\wА-Яа-яЁё]+", plain(text)))


def ffmpeg() -> str:
    import imageio_ffmpeg  # type: ignore[import-untyped]

    return str(imageio_ffmpeg.get_ffmpeg_exe())


def duration(path: Path) -> float:
    """Длительность аудио по заголовку (ffmpeg -i пишет её в stderr)."""
    r = subprocess.run([ffmpeg(), "-hide_banner", "-i", str(path)], capture_output=True, text=True)  # noqa: S603
    m = _DURATION.search(r.stderr)
    if not m:
        raise VoiceError(f"не прочитать длительность {path.name}")
    h, mnt, sec = m.groups()
    return int(h) * 3600 + int(mnt) * 60 + float(sec)


def _yandex(text: str, out: Path, eng: Engine) -> None:
    import httpx

    data = {
        "text": text,
        "lang": "ru-RU",
        "voice": eng.voice,
        "speed": eng.speed,
        "format": "lpcm",
        "sampleRateHertz": str(YANDEX_RATE),
    }
    if eng.emotion:
        data["emotion"] = eng.emotion
    key = os.environ["YANDEX_TTS_API_KEY"].strip()
    r = httpx.post(YANDEX_URL, data=data, headers={"Authorization": f"Api-Key {key}"}, timeout=REQ_TIMEOUT_S)
    if r.status_code != 200:
        # тело ответа — только сообщение сервиса; ключа в нём нет
        err = VoiceRejected if r.status_code in (400, 401, 403) else VoiceError
        raise err(f"SpeechKit {r.status_code}: {r.text[:200]}")
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(YANDEX_RATE)
        w.writeframes(r.content)


def _edge(text: str, out: Path, eng: Engine) -> None:
    import edge_tts

    asyncio.run(
        asyncio.wait_for(edge_tts.Communicate(plain(text), eng.voice, rate=eng.speed).save(str(out)), REQ_TIMEOUT_S)
    )


def _tts(text: str, out: Path, eng: Engine, attempts: int = 4) -> None:
    last: Exception | None = None
    for i in range(attempts):
        try:
            (_yandex if eng.name == "yandex" else _edge)(text, out, eng)
            if out.exists() and out.stat().st_size > 1000:
                return
        except VoiceRejected:
            out.unlink(missing_ok=True)
            raise
        except Exception as exc:  # сеть, таймаут
            last = exc
        time.sleep(1.5 * (i + 1))
    out.unlink(missing_ok=True)
    raise VoiceError(f"синтез не удался ({type(last).__name__}: {last})")


def synth(key: str, text: str, eng: Engine | None = None) -> tuple[Path, float]:
    eng = eng or engine()
    CACHE.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha256(f"{eng.name}|{eng.voice}|{eng.speed}|{eng.emotion}|{text}".encode()).hexdigest()[:16]
    out = CACHE / f"{key}-{h}.{eng.ext}"
    if not out.exists():
        _tts(text, out, eng)
    return out, duration(out)


def prepare(keys: list[str] | None = None) -> dict[str, tuple[Path, float]]:
    """Голос всех шагов до записи."""
    texts = voice_texts()
    if not texts:
        raise VoiceError(f"в {VIDEO_MD.relative_to(ROOT)} нет блока «## Голос по шагам»")
    eng = engine()
    return {k: synth(k, t, eng) for k, t in texts.items() if keys is None or k in keys}


def silences(
    events: list[tuple[str, float]], voice: dict[str, tuple[Path, float]], start: float, end: float
) -> list[tuple[float, float]]:
    """Паузы без голоса дольше SILENCE_MAX_S в [start, end] дубля: (начало, длина)."""
    spans = sorted((t, t + voice[k][1]) for k, t in events if k in voice)
    gaps: list[tuple[float, float]] = []
    cur = start
    for a, b in spans:
        if a - cur > SILENCE_MAX_S:
            gaps.append((round(cur, 1), round(a - cur, 1)))
        cur = max(cur, b)
    if end - cur > SILENCE_MAX_S:
        gaps.append((round(cur, 1), round(end - cur, 1)))
    return gaps


def audio_silences(path: Path, start: float, end: float) -> list[tuple[float, float]]:
    """Паузы > SILENCE_MAX_S по самому звуку сведённого файла (ffmpeg silencedetect) в окне [start, end] дубля."""
    r = subprocess.run(  # noqa: S603
        [
            ffmpeg(),
            "-hide_banner",
            "-i",
            str(path),
            "-af",
            f"silencedetect=noise=-40dB:d={SILENCE_MAX_S}",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
    )
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", r.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", r.stderr)]
    gaps = []
    for i, a in enumerate(starts):
        b = ends[i] if i < len(ends) else end
        a, b = max(a, start), min(b, end)
        if b - a > SILENCE_MAX_S:
            gaps.append((round(a, 1), round(b - a, 1)))
    return gaps


def mix(silent: Path, events: list[tuple[str, float]], voice: dict[str, tuple[Path, float]], out: Path) -> None:
    """Фразы — на фактические таймкоды шагов; одна дорожка поверх; видео копируется как есть."""
    items = [(voice[k][0], t) for k, t in events if k in voice]
    if not items:
        raise VoiceError("нет шагов с голосом для сведения")
    cmd = [ffmpeg(), "-y", "-loglevel", "error", "-i", str(silent)]
    for path, _t in items:
        cmd += ["-i", str(path)]
    chains = [
        f"[{i + 1}:a]aresample=48000,aformat=channel_layouts=mono,adelay={round(t * 1000)}:all=1[a{i}]"
        for i, (_p, t) in enumerate(items)
    ]
    labels = "".join(f"[a{i}]" for i in range(len(items)))
    mixer = f"amix=inputs={len(items)}:duration=longest:normalize=0,loudnorm=I=-16:TP=-1.5"
    graph = ";".join(chains) + f";{labels}{mixer}[a]"
    cmd += [
        "-filter_complex",
        graph,
        "-map",
        "0:v",
        "-map",
        "[a]",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "-movflags",
        "+faststart",
        str(out),
    ]
    subprocess.run(cmd, check=True)  # noqa: S603 — сведение: видеодорожка без перекодирования


def probe() -> int:
    """Пробы голосов Яндекса одной фразой кадра 1 — человек выбирает на слух."""
    if not os.environ.get("YANDEX_TTS_API_KEY", "").strip():
        print("нет YANDEX_TTS_API_KEY в окружении (.env)", file=sys.stderr)
        return 2
    text = voice_texts().get("1")
    if not text:
        print("нет фразы шага 1 в docs/VIDEO.md", file=sys.stderr)
        return 2
    PROBE_DIR.mkdir(parents=True, exist_ok=True)
    for name, emotion in PROBE_VOICES:
        out = PROBE_DIR / f"probe-{name}{'-' + emotion if emotion else ''}.wav"
        try:
            _tts(text, out, Engine("yandex", name, YANDEX_SPEED, emotion))
            print(f"{out.relative_to(ROOT)}: {duration(out):.1f} с")
        except VoiceError as exc:
            print(f"{name}: {exc}", file=sys.stderr)
            return 1
    return 0


def main() -> int:
    if "--probe" in sys.argv:
        return probe()
    texts = voice_texts()
    if not texts:
        print("нет блока «## Голос по шагам» в docs/VIDEO.md", file=sys.stderr)
        return 2
    eng = engine()
    total = 0.0
    for k, t in texts.items():
        try:
            _path, d = synth(k, t, eng)
        except VoiceError as exc:
            print(f"шаг {k}: {exc}", file=sys.stderr)
            return 1
        total += d
        print(f"шаг {k:>4}: {d:5.1f} с, {words(t)} сл. ({words(t) / d:.1f} сл/с)")
    print(f"{eng.name} {eng.voice}: голос всего {total:.1f} с")
    return 0


if __name__ == "__main__":
    sys.exit(main())
