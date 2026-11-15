"""Голос видео синтезом речи (задание 16, D-77): текст по кадрам из `docs/VIDEO.md` → mp3 на кадр и длительности.

    uv run python scripts/voice.py            # синтез (кэш по хэшу текста) и длительности кадров

Текст голоса — один источник: блок «## Голос по кадрам» в `docs/VIDEO.md`, строки `- **Кадр N.** текст`.
Синтез — edge-tts (онлайн-сервис Microsoft Edge, без ключа), голос `ru-RU-DmitryNeural`; уходит только этот текст.
Кэш — `build/video/voice/<хэш>.mp3`: тот же текст не синтезируется повторно. Сбой сети — до 4 попыток на предложение;
не вышло — `VoiceError`, запись идёт без голоса. Сведение с немым дублем — `mix()`: голос кадра кладётся на
фактическое время старта кадра, видеодорожка копируется без перекодирования (не монтаж: картинка не меняется).
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VIDEO_MD = ROOT / "docs" / "VIDEO.md"
CACHE = ROOT / "build" / "video" / "voice"
VOICE = "ru-RU-DmitryNeural"
RATE = "+0%"
TAIL_S = 0.5  # кадр не кончается раньше голоса + эта пауза
REQ_TIMEOUT_S = 45.0  # один запрос синтеза; висит дольше — повтор

_BLOCK = re.compile(r"^## Голос по кадрам\s*$(.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL)
_LINE = re.compile(r"^- \*\*Кадр (\d+)\.\*\*\s+(.+)$", re.MULTILINE)
_SENT = re.compile(r"[^.!?…]+[.!?…]*")
_DURATION = re.compile(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)")


class VoiceError(RuntimeError):
    pass


def voice_texts(md: str | None = None) -> dict[int, str]:
    """Текст голоса по кадрам из блока «## Голос по кадрам»."""
    text = VIDEO_MD.read_text(encoding="utf-8") if md is None else md
    block = _BLOCK.search(text)
    if not block:
        return {}
    return {int(n): t.strip() for n, t in _LINE.findall(block.group(1))}


def sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT.findall(text) if s.strip()]


def words(text: str) -> int:
    return len(re.findall(r"[\wА-Яа-яЁё]+(?:[.,]\d+)?", text))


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


def _tts(text: str, out: Path, attempts: int = 4) -> None:
    import edge_tts

    last: Exception | None = None
    for i in range(attempts):
        try:
            asyncio.run(asyncio.wait_for(edge_tts.Communicate(text, VOICE, rate=RATE).save(str(out)), REQ_TIMEOUT_S))
            if out.exists() and out.stat().st_size > 0:
                return
        except Exception as exc:
            last = exc
        time.sleep(1.5 * (i + 1))
    out.unlink(missing_ok=True)
    raise VoiceError(f"синтез не удался ({last})")


def synth(frame: int, text: str) -> tuple[Path, float]:
    """mp3 кадра: предложения синтезируются по одному (короткий запрос — реже сбой) и склеиваются в одну дорожку."""
    CACHE.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(f"{VOICE}|{RATE}|{text}".encode()).hexdigest()[:16]
    out = CACHE / f"frame{frame}-{key}.mp3"
    if not out.exists():
        parts = []
        for j, s in enumerate(sentences(text)):
            part = CACHE / f"part-{key}-{j}.mp3"
            if not part.exists():
                _tts(s, part)
            parts.append(part)
        if len(parts) == 1:
            parts[0].rename(out)
        else:
            lst = CACHE / f"list-{key}.txt"
            lst.write_text("".join(f"file '{p.name}'\n" for p in parts), encoding="utf-8")
            subprocess.run(  # noqa: S603 — склейка аудио одного кадра
                [
                    ffmpeg(),
                    "-y",
                    "-loglevel",
                    "error",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(lst),
                    "-c",
                    "copy",
                    str(out),
                ],
                check=True,
            )
            lst.unlink()
            for p in parts:
                p.unlink(missing_ok=True)
    return out, duration(out)


def prepare(frames: list[int]) -> dict[int, tuple[Path, float]]:
    """Голос всех кадров до записи. Нет текста кадра — кадр без голоса."""
    texts = voice_texts()
    if not texts:
        raise VoiceError(f"в {VIDEO_MD.relative_to(ROOT)} нет блока «## Голос по кадрам»")
    return {f: synth(f, texts[f]) for f in frames if f in texts}


def mix(silent: Path, starts: dict[int, float], voice: dict[int, tuple[Path, float]], out: Path) -> None:
    """Голос кадров — на их фактические таймкоды в дубле; одна дорожка поверх; видео копируется как есть."""
    items = [(f, voice[f][0], starts[f]) for f in sorted(voice) if f in starts]
    if not items:
        raise VoiceError("нет кадров с голосом для сведения")
    cmd = [ffmpeg(), "-y", "-loglevel", "error", "-i", str(silent)]
    for _f, mp3, _t in items:
        cmd += ["-i", str(mp3)]
    chains = [f"[{i + 1}:a]adelay={round(t * 1000)}:all=1[a{i}]" for i, (_f, _m, t) in enumerate(items)]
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


def main() -> int:
    texts = voice_texts()
    if not texts:
        print("нет блока «## Голос по кадрам» в docs/VIDEO.md", file=sys.stderr)
        return 2
    total = 0.0
    for f, t in sorted(texts.items()):
        try:
            _path, d = synth(f, t)
        except VoiceError as exc:
            print(f"кадр {f}: {exc}", file=sys.stderr)
            return 1
        total += d
        print(f"кадр {f}: {d:5.1f} с, {words(t)} сл. ({words(t) / d:.1f} сл/с)")
    print(f"голос всего: {total:.1f} с")
    return 0


if __name__ == "__main__":
    sys.exit(main())
