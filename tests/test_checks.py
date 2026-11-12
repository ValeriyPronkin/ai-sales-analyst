"""Скрипты-сверки сами умеют падать: иначе зелёный CI ничего не доказывает."""

from pathlib import Path

import check_stubs
import check_third_party

ROOT = Path(__file__).resolve().parents[1]
MARK = "STUB" + ":"


def test_undocumented_stub_is_found(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text(f"x = 1  # {MARK} no-auth — вход без авторизации\n", encoding="utf-8")
    found = check_stubs.code_stubs(tmp_path, ["a.py"])
    assert found == {"no-auth": ["a.py:1"]}
    assert "no-auth" not in check_stubs.readme_stubs("# README\n\n## Ограничения\n\nничего\n")


def test_documented_stub_passes() -> None:
    readme = f"## Запуск\n\n{MARK} other\n\n## Ограничения\n\n| {MARK} no-auth | вход |\n\n## Ещё\n"
    assert check_stubs.readme_stubs(readme) == {"no-auth"}  # вне раздела не считается


def test_tests_and_markdown_are_not_scanned(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "t.py").write_text(f"# {MARK} fake\n", encoding="utf-8")
    (tmp_path / "doc.md").write_text(f"{MARK} fake\n", encoding="utf-8")
    assert check_stubs.code_stubs(tmp_path, ["tests/t.py", "doc.md"]) == {}


def test_repo_stubs_are_documented() -> None:
    assert check_stubs.check(ROOT) == []


PYPROJECT = """
[project]
dependencies = ["fastapi>=0.1", "Uvicorn[standard]>=0.30"]
[dependency-groups]
dev = ["pytest>=8"]
"""


def test_missing_and_extra_third_party_rows(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
    (tmp_path / "THIRD_PARTY.md").write_text(
        "## Python-зависимости\n\n| Пакет | Версия | Лицензия | Зачем |\n|---|---|---|---|\n"
        "| fastapi | >=0.1 | MIT | API |\n"
        "| uvicorn | >=0.30 |  | сервер |\n"
        "| requests | 2 | Apache-2.0 | — |\n",
        encoding="utf-8",
    )
    errors = check_third_party.check(tmp_path)
    assert "нет в THIRD_PARTY.md: pytest" in errors
    assert "лишняя строка в THIRD_PARTY.md (нет в pyproject): requests" in errors
    assert "не указана лицензия: uvicorn" in errors


def test_repo_third_party_is_complete() -> None:
    assert check_third_party.check(ROOT) == []
