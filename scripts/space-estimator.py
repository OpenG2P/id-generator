#!/usr/bin/env python3
"""Estimate how many valid IDs exist for a given ID length.

Runs the service's own generator and filters with the service's own
configuration, so the result always follows the rules the service applies.

Up to 7 digits every possible ID is checked and the count is exact. For longer
IDs a random sample is checked, and the 95% margin of error is shown.

Usage:
    python scripts/space-estimator.py                      # 6 to 16 digits
    python scripts/space-estimator.py 10 12                # chosen lengths
    python scripts/space-estimator.py 16 --samples 20000000

Filter settings are read from config/default.yaml. Set CONFIG_PATH to use
another file.
"""

import argparse
import math
import os
import sys
from multiprocessing import Pool

# Ensure the source is importable
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from id_generator.config import get_settings  # noqa: E402
from id_generator.generator.engine import (  # noqa: E402
    generate_candidate,
    passes_all_filters,
)
from id_generator.generator.verhoeff import verhoeff_checksum  # noqa: E402

EXACT_MAX_LENGTH = 7
CHUNKS = 64


def count_exact(task):
    """Count the valid IDs whose digits before the checksum are in a range."""
    id_length, start, stop = task
    config = get_settings().id_generator.get_filter_config()
    valid = 0
    for number in range(start, stop):
        base = str(number).zfill(id_length - 1)
        candidate = base + verhoeff_checksum(base)
        valid += passes_all_filters(candidate, id_length, config)
    return valid


def count_sample(task):
    """Count the valid IDs among randomly generated candidates."""
    id_length, samples = task
    config = get_settings().id_generator.get_filter_config()
    return sum(
        passes_all_filters(generate_candidate(id_length), id_length, config)
        for _ in range(samples)
    )


def estimate(pool, id_length, samples):
    """Return (number of valid IDs, 95% margin as a fraction of it).

    The margin is 0 for an exact count and None if no sample was valid.
    """
    # The checksum is derived from the other digits, so it adds no choices
    candidates = 10 ** (id_length - 1)

    if id_length <= EXACT_MAX_LENGTH:
        bounds = [candidates * i // CHUNKS for i in range(CHUNKS + 1)]
        tasks = [(id_length, a, b) for a, b in zip(bounds, bounds[1:])]
        return sum(pool.map(count_exact, tasks)), 0.0

    per_chunk = math.ceil(samples / CHUNKS)
    samples = per_chunk * CHUNKS
    valid = sum(pool.map(count_sample, [(id_length, per_chunk)] * CHUNKS))
    if valid == 0:
        return 0, None

    rate = valid / samples
    margin = 1.96 * math.sqrt((1 - rate) / valid)
    return round(rate * candidates), margin


def main():
    parser = argparse.ArgumentParser(
        description="Estimate how many valid IDs exist for a given ID length."
    )
    parser.add_argument(
        "lengths",
        nargs="*",
        type=int,
        default=list(range(6, 17)),
        help="ID lengths, including the checksum digit (default: 6 to 16)",
    )
    parser.add_argument(
        "--samples",
        type=int,
        default=2_000_000,
        help="random candidates to check per length (default: 2000000)",
    )
    args = parser.parse_args()
    if any(not 2 <= n <= 32 for n in args.lengths):
        parser.error("lengths must be from 2 to 32")
    if args.samples < 1:
        parser.error("--samples must be at least 1")

    print(f"{'Digits':>6}  {'Valid IDs':>36}  Accuracy")
    with Pool() as pool:
        for id_length in args.lengths:
            count, margin = estimate(pool, id_length, args.samples)
            if margin is None:
                print(f"{id_length:>6}  {'-':>36}  none found, raise --samples")
                continue
            accuracy = "exact" if margin == 0 else f"+/- {margin:.1%}"
            print(f"{id_length:>6}  {count:>36,}  {accuracy}", flush=True)


if __name__ == "__main__":
    main()
