"""
ID issuance logic.

Fetches one AVAILABLE ID from the pool and marks it as TAKEN using
SELECT ... FOR UPDATE SKIP LOCKED for zero-contention concurrency.
issue_many issues several IDs the same way, in one transaction.

Includes retry logic for transient database errors (e.g., deadlocks).
"""

import asyncio
import logging

from sqlalchemy import text

from ..db import get_session
from ..models import table_name

logger = logging.getLogger(__name__)

MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 0.1


class PoolEmptyError(Exception):
    """Raised when no AVAILABLE IDs exist in the pool."""

    pass


class InsufficientPoolError(Exception):
    """Raised when fewer than the requested AVAILABLE IDs can be locked."""

    pass


async def issue_one(id_type: str) -> str:
    """Issue a single ID from the ID type pool.

    Atomically selects an available ID and marks it as TAKEN.
    Uses FOR UPDATE SKIP LOCKED for zero contention between pods.

    Retries up to MAX_RETRIES times on transient database errors
    (e.g., deadlocks).

    Args:
        id_type: The ID type to issue from.

    Returns:
        The issued ID string.

    Raises:
        PoolEmptyError: If no AVAILABLE IDs are in the pool.
    """
    tbl = table_name(id_type)

    select_sql = text(f"""
        SELECT id_value FROM {tbl}
        WHERE status = 'AVAILABLE'
        LIMIT 1
        FOR UPDATE SKIP LOCKED
    """)

    update_sql = text(f"""
        UPDATE {tbl}
        SET status = 'TAKEN', issued_at = now()
        WHERE id_value = :id_value
    """)

    last_error = None

    for attempt in range(MAX_RETRIES):
        try:
            async with get_session() as session:
                async with session.begin():
                    result = await session.execute(select_sql)
                    row = result.fetchone()

                    if row is None:
                        raise PoolEmptyError(
                            f"No available IDs in ID type '{id_type}'"
                        )

                    id_value = row[0]
                    await session.execute(update_sql, {"id_value": id_value})

            return id_value

        except PoolEmptyError:
            raise
        except Exception as e:
            last_error = e
            logger.warning(
                "ID type '%s': issue attempt %d/%d failed: %s",
                id_type,
                attempt + 1,
                MAX_RETRIES,
                e,
            )
            if attempt < MAX_RETRIES - 1:
                await asyncio.sleep(RETRY_DELAY_SECONDS)

    raise last_error


async def issue_many(id_type: str, count: int) -> list[str]:
    """Issue ``count`` IDs from the ID type pool, or none.

    Selects that many AVAILABLE IDs and marks them TAKEN in one
    transaction. If fewer than ``count`` rows are free, the transaction
    rolls back and nothing becomes TAKEN.

    Retries up to MAX_RETRIES times on transient database errors
    (e.g., deadlocks).

    Args:
        id_type: The ID type to issue from.
        count: How many IDs to issue.

    Returns:
        The issued ID strings.

    Raises:
        InsufficientPoolError: If fewer than ``count`` AVAILABLE IDs
            can be locked.
    """
    tbl = table_name(id_type)

    select_sql = text(f"""
        SELECT id_value FROM {tbl}
        WHERE status = 'AVAILABLE'
        LIMIT :count
        FOR UPDATE SKIP LOCKED
    """)

    last_error = None

    for attempt in range(MAX_RETRIES):
        try:
            async with get_session() as session:
                async with session.begin():
                    result = await session.execute(select_sql, {"count": count})
                    rows = result.fetchall()

                    if len(rows) < count:
                        raise InsufficientPoolError(
                            f"Not enough available IDs in ID type '{id_type}' "
                            f"to issue {count}"
                        )

                    ids = [row[0] for row in rows]
                    placeholders = ", ".join(
                        f":id_{index}" for index in range(len(ids))
                    )
                    params = {
                        f"id_{index}": id_value
                        for index, id_value in enumerate(ids)
                    }
                    update_sql = text(f"""
                        UPDATE {tbl}
                        SET status = 'TAKEN', issued_at = now()
                        WHERE id_value IN ({placeholders})
                    """)
                    await session.execute(update_sql, params)

            return ids

        except InsufficientPoolError:
            raise
        except Exception as e:
            last_error = e
            logger.warning(
                "ID type '%s': issue_many attempt %d/%d failed: %s",
                id_type,
                attempt + 1,
                MAX_RETRIES,
                e,
            )
            if attempt < MAX_RETRIES - 1:
                await asyncio.sleep(RETRY_DELAY_SECONDS)

    raise last_error
