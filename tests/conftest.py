import sys
from pathlib import Path

import pytest

FAKE_CLAUDE = (sys.executable, str(Path(__file__).with_name("fake_claude.py")))


@pytest.fixture
def fake_claude() -> tuple[str, ...]:
    return FAKE_CLAUDE


@pytest.fixture(autouse=True)
def isolated_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    return cache
