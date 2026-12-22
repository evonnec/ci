import pytest

from fixture_pkg import add
from fixture_pkg.cli import main


def test_add() -> None:
    assert add(2, 3) == 5


def test_main_writes_the_sum(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["2", "3"]) == 0
    assert capsys.readouterr().out == "5\n"
