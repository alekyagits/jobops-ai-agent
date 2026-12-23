import pytest

import jobops


def test_main_prints_version(capsys: pytest.CaptureFixture[str]) -> None:
    jobops.main()
    assert capsys.readouterr().out.strip() == f"jobops {jobops.__version__}"
