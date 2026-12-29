"""
Category 6: Configuration Unit Tests (UNT-008 through UNT-010)

These check how the YAML file and environment variables combine. They need
neither a running service nor PostgreSQL.
"""

import os
import sys

import pytest

pytest.importorskip("pydantic_settings")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from id_generator.config import get_settings  # noqa: E402

pytestmark = [pytest.mark.unit, pytest.mark.order(0)]

CONFIG = """
id_generator:
  sequence_limit: 3
  pool_min_threshold: 1000
  not_start_with: ["0", "1"]
  id_types:
    farmer:
      id_length: 6
    household:
      id_length: 8
"""


@pytest.fixture
def load(tmp_path, monkeypatch):
    """Load CONFIG with the given environment variables set."""
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG)
    for name in list(os.environ):
        if name.upper().startswith("ID_GENERATOR__"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("CONFIG_PATH", str(path))

    def _load(**env):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        get_settings.cache_clear()
        return get_settings().id_generator

    yield _load
    get_settings.cache_clear()


# UNT-008
def test_file_used_without_environment(load):
    """Settings come from the file, and defaults fill the rest."""
    config = load()
    assert config.pool_min_threshold == 1000
    assert config.not_start_with == ["0", "1"]
    assert config.max_issue_batch_size == 1000
    assert {n: t.id_length for n, t in config.id_types.items()} == {
        "farmer": 6,
        "household": 8,
    }


# UNT-009
def test_environment_overrides_file(load):
    """A variable replaces the value in the file and leaves others alone."""
    config = load(
        ID_GENERATOR__POOL_MIN_THRESHOLD="500",
        ID_GENERATOR__NOT_START_WITH='["0"]',
    )
    assert config.pool_min_threshold == 500
    assert config.not_start_with == ["0"]
    assert config.sequence_limit == 3


# UNT-010
def test_environment_changes_and_adds_id_types(load):
    """ID types from variables are merged with those in the file."""
    config = load(
        ID_GENERATOR__ID_TYPES__FARMER__ID_LENGTH="9",
        ID_GENERATOR__ID_TYPES__NATIONAL_ID__ID_LENGTH="12",
    )
    assert {n: t.id_length for n, t in config.id_types.items()} == {
        "farmer": 9,
        "household": 8,
        "national_id": 12,
    }
