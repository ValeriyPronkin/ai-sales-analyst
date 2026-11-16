"""Голос видео (D-77, D-78): фразы по шагам из docs/VIDEO.md, тишина, сведение без монтажа картинки. Без сети."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import voice


def test_voice_steps_cover_scenario() -> None:
    texts = voice.voice_texts()
    need = {
        "1",
        "2q",
        "2a",
        "2p",
        "3q1",
        "3a1",
        "3q2",
        "3a2",
        "3q3",
        "3a3",
        "4q",
        "4a",
        "5q",
        "5a",
        "6q",
        "6a",
        "7q",
        "7a",
        "8",
        "f1",
    }
    assert need <= set(texts)
    # цифр в голосе нет — числа словами (ударения и чтение задаёт текст); кадр 6 и заполнители — без чисел
    for k, t in texts.items():
        assert not re.search(r"\d", voice.plain(t)), k
    numbers = re.compile(r"миллион|тысяч|сорок|пятьдесят|двадцать|семь", re.IGNORECASE)
    for k in ("6q", "6a", "f1", "f2", "f3", "f4"):
        assert not numbers.search(texts.get(k, "")), k


def test_plain_strips_yandex_markup() -> None:
    assert voice.plain("Ошибки в+ыгрузки. sil<[300]> Здесь — данные.") == "Ошибки выгрузки. Здесь — данные."
    assert voice.words("Св+одку недели sil<[300]> два") == 3


def test_silences_over_two_seconds() -> None:
    v = {"a": (Path("a"), 3.0), "b": (Path("b"), 2.0)}
    assert voice.silences([("a", 1.0), ("b", 5.5)], v, 0.0, 8.0) == []  # 1 с в начале, 1,5 с между, 0,5 в конце
    assert voice.silences([("a", 1.0), ("b", 7.0)], v, 0.0, 12.0) == [(4.0, 3.0), (9.0, 3.0)]


def test_engine_without_key_falls_back_to_edge(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("YANDEX_TTS_API_KEY", raising=False)
    monkeypatch.delenv("VOICE_ENGINE", raising=False)
    assert voice.engine().name == "edge"
    monkeypatch.setenv("YANDEX_TTS_API_KEY", "test")
    monkeypatch.delenv("YANDEX_VOICE", raising=False)
    monkeypatch.delenv("YANDEX_EMOTION", raising=False)
    e = voice.engine()
    assert (e.name, e.ext, e.voice, e.emotion) == ("yandex", "wav", "ermil", "good")  # выбор человека, #21
    monkeypatch.setenv("YANDEX_EMOTION", "")
    assert voice.engine().emotion is None  # пусто — нейтральный


def test_mix_keeps_video_and_adds_one_track(tmp_path: Path) -> None:
    ff = voice.ffmpeg()
    silent, a1, a2, out = (tmp_path / n for n in ("s.mp4", "a1.wav", "a2.mp3", "v.mp4"))

    def run(*a: str) -> None:
        subprocess.run([ff, "-y", "-loglevel", "error", *a], check=True)  # noqa: S603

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
    run("-f", "lavfi", "-i", "sine=frequency=440:duration=0.5", "-ar", "48000", str(a1))
    run("-f", "lavfi", "-i", "sine=frequency=660:duration=0.5", str(a2))
    v = {"x": (a1, 0.5), "y": (a2, 0.5)}
    voice.mix(silent, [("x", 0.0), ("y", 1.5), ("x", 2.2)], v, out)  # wav и mp3 вместе, фраза дважды
    info = subprocess.run([ff, "-hide_banner", "-i", str(out)], capture_output=True, text=True).stderr  # noqa: S603
    assert info.count("Stream #") == 2 and "Audio: aac" in info and "Video: h264" in info
    assert abs(voice.duration(out) - 3.0) < 0.3  # длина дубля не изменилась


def test_audio_silences_measured_from_sound(tmp_path: Path) -> None:
    ff = voice.ffmpeg()
    out = tmp_path / "gap.wav"
    # 1 с звука, 3 с тишины, 1 с звука
    subprocess.run(  # noqa: S603
        [
            ff,
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=mono:d=3",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-filter_complex",
            "[0:a]aresample=48000,aformat=channel_layouts=mono[a];[2:a]aresample=48000,aformat=channel_layouts=mono[c];"
            "[a][1:a][c]concat=n=3:v=0:a=1",
            str(out),
        ],
        check=True,
    )
    gaps = voice.audio_silences(out, 0.0, 5.0)
    assert len(gaps) == 1 and abs(gaps[0][0] - 1.0) < 0.2 and abs(gaps[0][1] - 3.0) < 0.2
    assert voice.audio_silences(out, 2.5, 5.0) == []  # пауза вне окна дубля (до первого кадра) не считается
