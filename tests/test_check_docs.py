import pytest

import check_docs
from check_docs import main, undocumented

PAGE = "src/jobops/web/jobs.py"


@pytest.mark.parametrize(
    "name",
    [PAGE, "compose.prod.yaml", "Makefile", "Dockerfile", ".env.example", "scripts/server/a.sh"],
)
def test_an_app_change_needs_docs(name: str) -> None:
    assert undocumented([name, "tests/test_x.py"], "JOB-1: change it") == [name]
    assert undocumented([name, "README.md"], "JOB-1: change it") == []


@pytest.mark.parametrize("name", ["tests/test_x.py", ".github/workflows/ci.yml", "uv.lock"])
def test_other_changes_do_not(name: str) -> None:
    assert undocumented([name], "JOB-1: change it") == []


@pytest.mark.parametrize(
    ("message", "passes"),
    [
        ("JOB-1: faster query\n\nDocs: none, the page looks the same\n", True),
        ("JOB-1: faster query\n\ndocs: none - same page", True),
        ("JOB-1: faster query\n\nDocs: none\n", False),
        ("JOB-1: faster query\n\nDocs: none,\n\nAnother paragraph\n", False),
        ("JOB-1: none of the docs: none needed", False),
    ],
)
def test_only_a_reason_excuses_it(message: str, passes: bool) -> None:
    assert (undocumented([PAGE], message) == []) is passes


def test_main(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    asked: list[tuple[str, ...]] = []

    def git(*args: str) -> str:
        asked.append(args)
        return f"{PAGE}\n" if args[0] == "diff" else "JOB-1: change it\n"

    monkeypatch.setattr(check_docs, "git", git)
    assert main(["--range", "A...B"]) == 1
    assert PAGE in capsys.readouterr().err
    assert [args[-1] for args in asked] == ["A...B", "A..B"]
