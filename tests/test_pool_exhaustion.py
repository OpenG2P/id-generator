"""
Category 6: Exhaustion Detection Unit Tests (UNT-001 through UNT-007)

These run against the service's Python code with an in-memory stand-in for
the database, so they need neither a running service nor PostgreSQL. They are
skipped if the service's dependencies are not installed.
"""

import os
import sys

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("pydantic_settings")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from id_generator.config import IdGeneratorConfig, Settings  # noqa: E402
from id_generator.generator.engine import generate_batch  # noqa: E402
from id_generator.pool import manager  # noqa: E402

pytestmark = [pytest.mark.unit, pytest.mark.order(0)]

ID_TYPE = "unit_type"


@pytest.fixture
def pool(monkeypatch):
    """The set of IDs already in the database for ID_TYPE."""
    stored = set()

    async def insert(id_type, ids):
        new = set(ids) - stored
        stored.update(new)
        return len(new)

    async def count(id_type):
        return len(stored)

    monkeypatch.setattr(manager, "_insert_batch", insert)
    monkeypatch.setattr(manager, "count_available", count)
    monkeypatch.setattr(manager, "_space", {})
    return stored


def make_settings(id_length, **overrides):
    return Settings(
        id_generator=IdGeneratorConfig(
            id_types={ID_TYPE: {"id_length": id_length}}, **overrides
        )
    )


class TestUNT001:
    """A long ID type is not exhausted just because most candidates fail."""

    async def test_long_ids_not_reported_exhausted(self, pool):
        settings = make_settings(
            20, pool_min_threshold=200, pool_generation_batch_size=200
        )
        await manager.ensure_minimum_pool(ID_TYPE, settings)
        assert len(pool) >= 200
        assert not manager.is_exhausted(ID_TYPE)


class TestUNT002:
    """Filling a small space finds all of it, then reports exhaustion."""

    async def test_small_space_filled_then_exhausted(self, pool):
        await manager.ensure_minimum_pool(ID_TYPE, make_settings(4))
        assert manager.is_exhausted(ID_TYPE)

        # Every valid 4-digit ID, found by checking all of them
        config = IdGeneratorConfig().get_filter_config()
        from id_generator.generator.filters import check_all_filters

        every_id = {
            f"{n:04d}"
            for n in range(10_000)
            if check_all_filters(f"{n:04d}", 4, config)
        }
        assert pool == every_id


class TestUNT003:
    """Startup finishes when every ID was already used before a restart."""

    async def test_startup_ends_when_all_ids_used(self, pool, monkeypatch):
        settings = make_settings(4)
        await manager.ensure_minimum_pool(ID_TYPE, settings)

        # Restart: status is forgotten and no ID is AVAILABLE any more
        monkeypatch.setattr(manager, "_space", {})

        async def none_available(id_type):
            return 0

        monkeypatch.setattr(manager, "count_available", none_available)
        await manager.ensure_minimum_pool(ID_TYPE, settings)
        assert manager.is_exhausted(ID_TYPE)


class TestUNT004:
    """One batch of used IDs does not make a request report exhaustion."""

    async def test_few_used_ids_is_not_exhaustion(self, pool, monkeypatch):
        batches = [["1"] * 100, ["2"]]  # all used, then one new

        def fake_batch(**kwargs):
            ids = batches.pop(0)
            return ids, len(ids)

        pool.add("1")
        monkeypatch.setattr(manager, "generate_batch", fake_batch)
        settings = make_settings(10)
        assert await manager.try_immediate_replenish(ID_TYPE, settings)
        assert not manager.is_exhausted(ID_TYPE)


class TestUNT005:
    """A request finding no valid candidate is a temporary failure."""

    async def test_no_candidate_found_is_temporary(self, pool, monkeypatch):
        monkeypatch.setattr(manager, "generate_batch", lambda **kw: ([], 0))
        settings = make_settings(32)
        assert not await manager.try_immediate_replenish(ID_TYPE, settings)
        assert not manager.is_exhausted(ID_TYPE)


class TestUNT006:
    """Filters that allow no ID at all end in exhaustion, not a hang."""

    async def test_impossible_filters_end(self, pool, monkeypatch):
        monkeypatch.setattr(manager, "generate_batch", lambda **kw: ([], 0))
        await manager.ensure_minimum_pool(ID_TYPE, make_settings(10))
        assert manager.is_exhausted(ID_TYPE)


class TestUNT007:
    """generate_batch respects its limits and counts repeats."""

    def test_generate_batch_limits(self):
        config = IdGeneratorConfig().get_filter_config()

        ids, valid = generate_batch(10, 12, config)
        assert len(set(ids)) == len(ids) == valid == 10

        # Far more IDs requested than exist at 3 digits
        ids, valid = generate_batch(5000, 3, config, max_repeats=500)
        assert len(set(ids)) == len(ids) < 100
        assert valid >= len(ids) + 500

        impossible = {**config, "not_start_with": list("0123456789")}
        assert generate_batch(1, 10, impossible, max_candidates=1000) == ([], 0)
