# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Robustness tests: random and malformed input must never crash the script.

The state file and /proc/self/mountstats are treated as untrusted input. These tests feed
both of them thousands of random, truncated and hostile values (fixed seed, so runs repeat).
"""

import json
import os
import random
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import efs_cost_estimate as e  # noqa: E402

WORDS = [
    "device", "mounted", "on", "with", "fstype", "nfs4", "age:", "bytes:", "per-op",
    "statistics", "READ:", "WRITE:", "GETATTR:", "SETATTR:", "-1", "0", "99999999999999999999",
    "abc", "\t", " ", ":", "\x00", "\x1b[2J", "/mnt/x", "127.0.0.1:/", "1e999", "nan",
]  # fmt: skip
STATE_KEYS = [
    "month", "totals", "totals_since", "storage", "last_counters_by_node", "last_counters",
    "bytes", "objects", "time", "path", "age", "seen", "skipped", "read_bytes", "write_bytes",
    "read_ops", "write_ops", "meta_read_ops", "meta_write_ops", "node1",
]  # fmt: skip
LEAVES = [
    None, True, False, 0, -1, 1.5, 1e308, "x", "2025-06", "2025-06-15T00:00:00",
    "9999-12-31T23:59:59+00:00", "", "\x1b", [], {},
]  # fmt: skip


def random_mountstats(rng):
    lines = []
    for _ in range(rng.randint(0, 40)):
        if rng.random() < 0.3:
            mount = rng.choice(["/mnt/x", "/", "/data", ""])
            lines.append(
                f"device {rng.choice(WORDS)} mounted on {mount} with fstype nfs4 statvers=1.1"
            )
        else:
            lines.append(" ".join(rng.choice(WORDS) for _ in range(rng.randint(0, 8))))
    return "\n".join(lines)


def random_json(rng, depth=0):
    kind = rng.random()
    if depth > 4 or kind < 0.25:
        return rng.choice(LEAVES)
    if kind < 0.6:
        return {
            rng.choice(STATE_KEYS): random_json(rng, depth + 1) for _ in range(rng.randint(0, 6))
        }
    return [random_json(rng, depth + 1) for _ in range(rng.randint(0, 4))]


class Fuzz(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        with open(os.path.join(self.dir, "f"), "w", encoding="utf-8") as handle:
            handle.write("x")
        self.state = os.path.join(self.dir, "s.json")
        # Seeded on purpose: repeatable test data, not a security use of randomness.
        self.rng = random.Random(1234)  # nosec B311  # noqa: S311

    def test_random_mountstats_never_crashes(self):
        for _ in range(1500):
            counters = e.parse_mountstats(random_mountstats(self.rng), self.dir)
            if counters is not None:
                for key in e._COUNTER_KEYS:
                    self.assertIsInstance(counters[key], int)

    def test_random_state_is_always_cleaned(self):
        for _ in range(1500):
            cleaned = e._clean_state(random_json(self.rng))
            self.assertIsInstance(cleaned, dict)
            for value in cleaned.get("totals", {}).values():
                self.assertIsInstance(value, int)
                self.assertGreaterEqual(value, 0)

    def test_full_run_with_random_state_file(self):
        for _ in range(100):
            with open(self.state, "w", encoding="utf-8") as handle:
                json.dump(random_json(self.rng), handle)
            mode = self.rng.choice(e.THROUGHPUT_MODES)
            result = e.get_efs_cost(path=self.dir, state_file=self.state, throughput_mode=mode)
            self.assertGreaterEqual(result["total_month_to_date"], 0)
            self.assertIsInstance(e.format_report(result), str)


if __name__ == "__main__":
    unittest.main()
