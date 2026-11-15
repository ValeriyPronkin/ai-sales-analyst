"""Задание 16 (D-77): голос видео — текст из docs/VIDEO.md, сведение без монтажа картинки. Без сети."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import voice


def test_voice_text_for_every_frame() -> None:
    texts = voice.voice_texts()
    assert sorted(texts) == list(range(1, 9))
    assert "заготовлен" in texts[6] and not any(ch.isdigit() for ch in texts[6])  # кадр 6 — без чисел
    # числа в голосе — только стабильные во всех прогонах
    stable = {"7,36", "41", "54", "26,05", "47", "278"}
    for f, t in texts.items():
        for n in __import__("re").findall(r"\d+(?:,\d+)?", t):
            assert n in stable, (f, n)


def test_sentences_split() -> None:
    assert voice.sentences("Раз. Два — три! Четыре?") == ["Раз.", "Два — три!", "Четыре?"]


def test_mix_keeps_video_and_adds_one_track(tmp_path: Path) -> None:
    ff = voice.ffmpeg()
    silent, a1, a2, out = (tmp_path / n for n in ("s.mp4", "a1.mp3", "a2.mp3", "v.mp4"))
    run = lambda *a: subprocess.run([ff, "-y", "-loglevel", "error", *a], check=True)  # noqa: E731, S603
    run(
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=160x120:rate=10:duration=3",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        str(silent),
    )
    run("-f", "lavfi", "-i", "sine=frequency=440:duration=0.5", str(a1))
    run("-f", "lavfi", "-i", "sine=frequency=660:duration=0.5", str(a2))
    voice.mix(silent, {1: 0.0, 2: 1.5}, {1: (a1, 0.5), 2: (a2, 0.5)}, out)
    info = subprocess.run([ff, "-hide_banner", "-i", str(out)], capture_output=True, text=True).stderr  # noqa: S603
    assert info.count("Stream #") == 2 and "Audio: aac" in info and "Video: h264" in info
    assert abs(voice.duration(out) - 3.0) < 0.3  # длина дубля не изменилась
