"""
Pool replenishment manager.

Handles background pool filling, startup blocking, advisory lock
coordination across pods, and exhaustion detection.
"""

import asyncio
import logging
import zlib
from dataclasses import dataclass

from sqlalchemy import text

from ..config import Settings
from ..db import get_engine, get_session
from ..generator.engine import all_valid_ids, generate_batch
from ..models import table_name

logger = logging.getLogger(__name__)

# Random candidates tried per generation step (about one second of work).
# The IDs found are saved after every step.
CANDIDATES_PER_STEP = 200_000

# Candidates that may fail the filters in a row before we conclude that the
# configured filters allow no ID at all. About 1 in 145,000 candidates passes
# the default filters at 32 digits, the longest length allowed.
MAX_REJECTED_IN_A_ROW = 10_000_000

# Up to this length, every possible ID is checked before the space is declared
# exhausted, so that no ID is left unissued. Takes a few seconds, once.
FULL_CHECK_MAX_LENGTH = 7

# IDs generated during an issue request when the pool is empty
IMMEDIATE_BATCH_SIZE = 100


@dataclass
class _SpaceStatus:
    """What generation has shown so far about an ID type's space."""

    used_in_a_row: int = 0  # valid candidates since the last new ID
    rejected_in_a_row: int = 0  # candidates since the last valid one
    checking_all: bool = False  # a full check of a short length is running
    exhausted: bool = False


_space: dict[str, _SpaceStatus] = {}


def is_exhausted(id_type: str) -> bool:
    """Check if an ID type's space is exhausted."""
    status = _space.get(id_type)
    return status is not None and status.exhausted


def _advisory_lock_key(id_type: str) -> int:
    """Generate a consistent advisory lock key for an ID type.

    Uses CRC32 to convert the ID type string to a 32-bit integer,
    which PostgreSQL accepts as an advisory lock key.
    """
    return zlib.crc32(id_type.encode()) & 0x7FFFFFFF


async def count_available(id_type: str) -> int:
    """Count AVAILABLE IDs in an ID type's pool."""
    tbl = table_name(id_type)
    sql = text(f"SELECT COUNT(*) FROM {tbl} WHERE status = 'AVAILABLE'")

    async with get_session() as session:
        result = await session.execute(sql)
        return result.scalar_one()


async def _insert_batch(id_type: str, ids: list[str]) -> int:
    """Insert a batch of IDs into the pool, skipping duplicates.

    Inserts in chunks of about 1000 ids. Each chunk is one multi-row
    INSERT in its own short transaction, so the insert does not hold
    long-running locks that can cause deadlocks with concurrent
    issue requests.

    Args:
        id_type: Target ID type.
        ids: List of ID strings to insert.

    Returns:
        Number of IDs actually inserted (excluding duplicates).
    """
    if not ids:
        return 0

    tbl = table_name(id_type)
    inserted = 0
    chunk_size = 1000

    for i in range(0, len(ids), chunk_size):
        chunk = ids[i : i + chunk_size]
        placeholders = ", ".join(f"(:id_{index})" for index in range(len(chunk)))
        params = {
            f"id_{index}": id_val for index, id_val in enumerate(chunk)
        }
        async with get_session() as session:
            async with session.begin():
                result = await session.execute(
                    text(
                        f"INSERT INTO {tbl} (id_value) VALUES {placeholders} "
                        f"ON CONFLICT DO NOTHING"
                    ),
                    params,
                )
                inserted += result.rowcount

    return inserted


async def _generate_step(
    id_type: str, count: int, settings: Settings
) -> tuple[int, int]:
    """Generate up to count IDs, insert them, and update exhaustion status.

    The space is exhausted when exhaustion_max_attempts valid candidates in a
    row turn out to be in the database already. Candidates that fail the
    filters say nothing about exhaustion, so they are not counted. For short
    IDs, any valid ID still missing is then added, so that none is left over.

    Generation runs in a worker thread so that the service keeps answering
    requests and health checks.

    Returns:
        Tuple of (IDs generated, IDs that were new and inserted).
    """
    cfg = settings.id_generator
    limit = cfg.exhaustion_max_attempts
    id_length = cfg.id_types[id_type].id_length
    filter_config = cfg.get_filter_config()

    ids, valid = await asyncio.to_thread(
        generate_batch,
        count=count,
        id_length=id_length,
        config=filter_config,
        max_candidates=CANDIDATES_PER_STEP,
        max_repeats=limit,
    )
    inserted = await _insert_batch(id_type, ids)

    status = _space.setdefault(id_type, _SpaceStatus())

    if valid == 0:
        status.rejected_in_a_row += CANDIDATES_PER_STEP
        if status.rejected_in_a_row >= MAX_REJECTED_IN_A_ROW:
            status.exhausted = True
            logger.error(
                "ID type '%s': none of the last %d candidates passed the "
                "filters. Check id_length and the filter settings.",
                id_type,
                status.rejected_in_a_row,
            )
        return 0, 0

    status.rejected_in_a_row = 0

    if inserted > 0:
        status.used_in_a_row = 0
        return len(ids), inserted

    status.used_in_a_row += valid
    if limit <= 0 or status.used_in_a_row < limit or status.checking_all:
        return len(ids), 0

    if id_length <= FULL_CHECK_MAX_LENGTH:
        status.checking_all = True
        try:
            every_id = await asyncio.to_thread(
                all_valid_ids, id_length, filter_config
            )
            inserted = await _insert_batch(id_type, every_id)
        finally:
            status.checking_all = False

    status.exhausted = True
    logger.warning(
        "ID type '%s': ID space exhausted. The last %d valid IDs generated "
        "all existed already.",
        id_type,
        status.used_in_a_row,
    )
    return len(ids), inserted


async def fill_pool(id_type: str, settings: Settings) -> None:
    """Fill the pool for an ID type up to the configured batch size.

    Generates and inserts IDs in steps. Stops early if the ID space is
    exhausted.

    Args:
        id_type: Target ID type.
        settings: Application settings.
    """
    cfg = settings.id_generator
    target = cfg.pool_generation_batch_size
    generated = 0

    while generated < target and not is_exhausted(id_type):
        count = min(cfg.sub_batch_size, target - generated)
        found, inserted = await _generate_step(id_type, count, settings)

        # Track by number of IDs generated (not just inserted) to avoid
        # looping for very long when most IDs are duplicates
        generated += found
        logger.info(
            "ID type '%s': generated %d, inserted %d "
            "(batch progress: %d/%d)",
            id_type,
            found,
            inserted,
            generated,
            target,
        )


async def try_immediate_replenish(id_type: str, settings: Settings) -> bool:
    """Attempt immediate replenishment when pool is empty during an
    issue request.

    Starts with a small batch. If all of it exists already, tries once more
    with enough IDs to tell whether the space is exhausted.

    Args:
        id_type: Target ID type.
        settings: Application settings.

    Returns:
        True if at least one new ID was added. False if not: call
        is_exhausted() to tell a permanent failure from a temporary one.
    """
    limit = settings.id_generator.exhaustion_max_attempts

    for count in (IMMEDIATE_BATCH_SIZE, max(IMMEDIATE_BATCH_SIZE, limit)):
        if is_exhausted(id_type):
            break
        _, inserted = await _generate_step(id_type, count, settings)
        if inserted > 0:
            return True

    return False


async def ensure_minimum_pool(id_type: str, settings: Settings) -> None:
    """Ensure an ID type has at least pool_min_threshold AVAILABLE IDs.

    Called at startup (blocking). Generates IDs until the threshold is met
    or the space is exhausted.
    """
    cfg = settings.id_generator
    threshold = cfg.pool_min_threshold

    available = await count_available(id_type)
    logger.info(
        "ID type '%s': %d AVAILABLE IDs (threshold: %d)",
        id_type,
        available,
        threshold,
    )

    while available < threshold and not is_exhausted(id_type):
        await fill_pool(id_type, settings)
        available = await count_available(id_type)

    if is_exhausted(id_type):
        logger.warning(
            "ID type '%s': space exhausted with %d AVAILABLE IDs "
            "(threshold was %d)",
            id_type,
            available,
            threshold,
        )
    else:
        logger.info(
            "ID type '%s': pool ready with %d AVAILABLE IDs",
            id_type,
            available,
        )


async def check_and_replenish(id_type: str, settings: Settings) -> None:
    """Check pool level and replenish if below threshold.

    Uses PostgreSQL advisory locks to ensure only one pod generates
    at a time per ID type. The lock is held on a single session
    throughout the entire generation process.
    """
    if is_exhausted(id_type):
        return

    cfg = settings.id_generator
    available = await count_available(id_type)

    if available >= cfg.pool_min_threshold:
        return

    lock_key = _advisory_lock_key(id_type)

    # Use a single session for the entire lock lifecycle:
    # acquire lock -> fill pool -> release lock
    async with get_session() as session:
        # Try to acquire advisory lock (non-blocking)
        result = await session.execute(
            text(f"SELECT pg_try_advisory_lock({lock_key})")
        )
        acquired = result.scalar_one()

        if not acquired:
            logger.debug(
                "ID type '%s': advisory lock not acquired, "
                "another pod is generating",
                id_type,
            )
            return

        try:
            logger.info(
                "ID type '%s': pool below threshold (%d < %d), "
                "starting replenishment",
                id_type,
                available,
                cfg.pool_min_threshold,
            )
            await fill_pool(id_type, settings)
        finally:
            # Release the advisory lock on the SAME session
            await session.execute(
                text(f"SELECT pg_advisory_unlock({lock_key})")
            )


async def pool_replenishment_loop(settings: Settings) -> None:
    """Background loop that periodically checks and replenishes all
    ID type pools.

    Runs indefinitely until cancelled.
    """
    interval = settings.id_generator.pool_check_interval_seconds

    while True:
        await asyncio.sleep(interval)

        for id_type in settings.id_generator.id_types:
            try:
                await check_and_replenish(id_type, settings)
            except Exception:
                logger.exception(
                    "Error during pool replenishment for ID type '%s'",
                    id_type,
                )
