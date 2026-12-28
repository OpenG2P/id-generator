"""
Core ID generation engine.

Generates random numeric IDs with Verhoeff checksum, filtered through
all 10 validation rules.
"""

import secrets

from .verhoeff import verhoeff_checksum
from .filters import (
    filter_length,
    filter_not_start_with,
    filter_sequence,
    filter_repeating_digit,
    filter_repeating_block,
    filter_conjugative_even_digits,
    filter_first_equals_last,
    filter_first_equals_reverse_last,
    filter_restricted_numbers,
    filter_cyclic_numbers,
)


def generate_candidate(id_length: int) -> str:
    """Generate a single random candidate ID with Verhoeff checksum.

    Args:
        id_length: Total ID length (including checksum digit).

    Returns:
        A candidate ID string (may or may not pass filters).
    """
    base_length = id_length - 1
    upper_bound = 10**base_length
    raw = secrets.randbelow(upper_bound)
    base_str = str(raw).zfill(base_length)
    return base_str + verhoeff_checksum(base_str)


def passes_all_filters(candidate: str, id_length: int, config: dict) -> bool:
    """Check if a candidate ID passes all 10 filters.

    Filters are ordered cheapest-first for early rejection.

    Args:
        candidate: The candidate ID string.
        id_length: Expected length for this ID type.
        config: Filter configuration dict.

    Returns:
        True if all filters pass.
    """
    # Cheapest filters first
    if not filter_not_start_with(candidate, config["not_start_with"]):
        return False
    if not filter_length(candidate, id_length):
        return False
    if not filter_sequence(candidate, config["sequence_limit"]):
        return False
    if not filter_repeating_digit(candidate, config["repeating_limit"]):
        return False
    if not filter_repeating_block(candidate, config["repeating_block_limit"]):
        return False
    if not filter_conjugative_even_digits(
        candidate, config["conjugative_even_digits_limit"]
    ):
        return False
    if not filter_first_equals_last(candidate, config["digits_group_limit"]):
        return False
    if not filter_first_equals_reverse_last(
        candidate, config["reverse_digits_group_limit"]
    ):
        return False
    if not filter_restricted_numbers(candidate, config["restricted_numbers"]):
        return False
    if not filter_cyclic_numbers(candidate):
        return False

    return True


def all_valid_ids(id_length: int, config: dict) -> list[str]:
    """Return every valid ID of a given length.

    Checks all 10^(id_length - 1) candidates, so it is only practical for
    short IDs.
    """
    base_length = id_length - 1
    result = []
    for number in range(10**base_length):
        base_str = str(number).zfill(base_length)
        candidate = base_str + verhoeff_checksum(base_str)
        if passes_all_filters(candidate, id_length, config):
            result.append(candidate)
    return result


def generate_batch(
    count: int,
    id_length: int,
    config: dict,
    max_candidates: int = 0,
    max_repeats: int = 0,
) -> tuple[list[str], int]:
    """Generate a batch of valid IDs that are unique within the batch.

    Stops early, with fewer than count IDs, when a limit is reached. A short
    batch does not by itself mean that the ID space is exhausted: at long
    lengths most random candidates fail the filters.

    Args:
        count: Target number of IDs to generate.
        id_length: Total ID length (including checksum).
        config: Filter configuration dict.
        max_candidates: Maximum random candidates to try. 0 means no limit.
        max_repeats: Maximum valid candidates in a row that are already in
            this batch. 0 means no limit.

    Returns:
        Tuple of (list of valid IDs, number of candidates that passed the
        filters, counting repeats).
    """
    results = []
    seen = set()
    tried = 0
    valid = 0
    repeats = 0

    while len(results) < count:
        if max_candidates > 0 and tried >= max_candidates:
            break
        tried += 1

        candidate = generate_candidate(id_length)
        if not passes_all_filters(candidate, id_length, config):
            continue
        valid += 1

        if candidate in seen:
            repeats += 1
            if max_repeats > 0 and repeats >= max_repeats:
                break
            continue

        repeats = 0
        seen.add(candidate)
        results.append(candidate)

    return results, valid
