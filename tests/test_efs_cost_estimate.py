# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Unit tests for efs_cost_estimate. Run from the project folder:

python -m unittest discover -s tests -v
"""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import efs_cost_estimate as e  # noqa: E402

G = 2**30
NOW = datetime(2025, 6, 15, 12, tzinfo=timezone.utc)


def mountstats(
    mp,
    age=100,
    read_bytes=0,
    write_bytes=0,
    read_ops=0,
    write_ops=0,
    getattr_ops=0,
    setattr_ops=0,
    device="127.0.0.1:/",
    fstype="nfs4",
):
    return (
        "device %s mounted on %s with fstype %s statvers=1.1\n"
        "\topts:\trw\n"
        "\tage:\t%d\n"
        "\tbytes:\t0 0 0 0 %d %d 0 0\n"
        "\tper-op statistics\n"
        "\t        NULL: 0 0 0 0 0 0 0 0\n"
        "\t        READ: %d 0 0 0 0 0 0 0\n"
        "\t        WRITE: %d 0 0 0 0 0 0 0\n"
        "\t        GETATTR: %d 0 0 0 0 0 0 0\n"
        "\t        SETATTR: %d 0 0 0 0 0 0 0\n"
        "\t        SEQUENCE: 99 0 0 0 0 0 0 0\n"
    ) % (
        device,
        mp,
        fstype,
        age,
        read_bytes,
        write_bytes,
        read_ops,
        write_ops,
        getattr_ops,
        setattr_ops,
    )


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        with open(os.path.join(self.dir, "f"), "wb") as fh:
            fh.write(b"x" * 100000)
        self.mp = os.path.realpath(self.dir)
        self.state = os.path.join(self.dir, "state.json")
        self.node = "node-A"
        patcher = mock.patch.object(e, "_node_key", lambda _counters: self.node)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self.dir, True)

    def run_est(self, text=None, **kw):
        kw.setdefault("path", self.dir)
        kw.setdefault("state_file", self.state)
        kw.setdefault("_now", NOW)
        return e.get_efs_cost(_mountstats_text=text, **kw)


class ParseMountstats(unittest.TestCase):
    def test_finds_mount_holding_path_and_reads_counters(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        mp = os.path.realpath(d)
        c = e.parse_mountstats(
            mountstats(
                mp,
                age=7,
                read_bytes=10,
                write_bytes=20,
                read_ops=1,
                write_ops=2,
                getattr_ops=5,
                setattr_ops=3,
            ),
            d,
        )
        self.assertEqual(c["device"], "127.0.0.1:/")  # proxy-style device name
        self.assertEqual((c["read_bytes"], c["write_bytes"]), (10, 20))
        self.assertEqual((c["read_ops"], c["write_ops"]), (1, 2))
        self.assertEqual(c["meta_read_ops"], 5)  # GETATTR (SEQUENCE ignored)
        self.assertEqual(c["meta_write_ops"], 3)  # SETATTR
        self.assertEqual(c["age"], 7)

    def test_ignores_non_nfs_mounts(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        text = mountstats(os.path.realpath(d), fstype="ext4")
        self.assertIsNone(e.parse_mountstats(text, d))


class Throughput(Base):
    def test_accumulates_and_resets(self):
        r = self.run_est(mountstats(self.mp, 100, 1 * G, 0, 10, 0))
        self.assertAlmostEqual(r["throughput"]["read_gb"], 1.0, places=2)
        r = self.run_est(mountstats(self.mp, 200, 3 * G, 0, 20, 0))
        self.assertAlmostEqual(r["throughput"]["read_gb"], 3.0, places=2)
        # remount: age and counters go down, new activity counts in full
        r = self.run_est(mountstats(self.mp, 5, 1 * G, 0, 5, 0))
        self.assertAlmostEqual(r["throughput"]["read_gb"], 4.0, places=2)

    def test_per_node_baselines(self):
        self.run_est(mountstats(self.mp, 100, 1 * G, 0, 10, 0))
        self.node = "node-B"
        r = self.run_est(mountstats(self.mp, 50, 1 * G, 0, 5, 0))
        self.assertAlmostEqual(r["throughput"]["read_gb"], 2.0, places=2)
        self.node = "node-A"
        r = self.run_est(mountstats(self.mp, 300, 4 * G, 0, 30, 0))
        self.assertAlmostEqual(r["throughput"]["read_gb"], 5.0, places=2)  # +3 on A

    def test_legacy_single_baseline_is_migrated(self):
        self.run_est(mountstats(self.mp, 100, 1 * G, 0, 10, 0))
        with open(self.state) as fh:
            s = json.load(fh)
        s["last_counters"] = s["last_counters_by_node"].pop("node-A")
        with open(self.state, "w") as fh:
            json.dump(s, fh)
        r = self.run_est(mountstats(self.mp, 200, 2 * G, 0, 20, 0))
        self.assertAlmostEqual(r["throughput"]["read_gb"], 2.0, places=2)

    def test_minimum_operation_sizes(self):
        # 1000 tiny reads (1 KiB each) are billed at the 32 KiB minimum
        r = self.run_est(mountstats(self.mp, 100, 1000 * 1024, 0, 1000, 0))
        self.assertAlmostEqual(r["throughput"]["read_data_gb"], 1000 * 32 * 1024 / G, places=6)
        # metadata operations are billed at 4 KiB each
        self.assertAlmostEqual(r["throughput"]["read_meta_gb"], 0.0, places=9)

    def test_new_month_resets_totals(self):
        self.run_est(mountstats(self.mp, 100, 1 * G, 0, 10, 0))
        july = datetime(2025, 7, 2, tzinfo=timezone.utc)
        r = self.run_est(mountstats(self.mp, 200, 2 * G, 0, 20, 0), _now=july)
        self.assertAlmostEqual(r["throughput"]["read_gb"], 1.0, places=2)  # only July


class Modes(Base):
    def test_bursting_has_no_throughput_cost(self):
        r = self.run_est(mountstats(self.mp, 100, 5 * G, 5 * G, 10, 10), throughput_mode="bursting")
        self.assertIsNone(r["throughput"])
        self.assertEqual(r["throughput_status"], "not_estimated")
        self.assertAlmostEqual(r["total_month_to_date"], r["storage"]["month_to_date"])
        self.assertIn("Bursting", e.format_report(r))

    def test_provisioned_is_not_estimated(self):
        r = self.run_est(mountstats(self.mp), throughput_mode="provisioned")
        self.assertEqual(r["throughput_status"], "not_estimated")
        self.assertIn("allocation rule", r["throughput_unavailable_reason"])

    def test_invalid_mode_and_price_key(self):
        with self.assertRaises(ValueError):
            self.run_est(throughput_mode="turbo")
        with self.assertRaises(ValueError):
            self.run_est(prices={"storage": 1})


class Prices(Base):
    def test_region_warning_when_prices_not_overridden(self):
        r = self.run_est(mountstats(self.mp), region="eu-west-1")
        self.assertTrue(any("eu-west-1" in w for w in r["warnings"]))
        self.assertIn("Region eu-west-1", e.format_report(r))

    def test_no_warning_when_all_used_prices_given(self):
        r = self.run_est(
            mountstats(self.mp),
            region="eu-west-1",
            prices={"storage_gb_month": 0.33, "read_gb": 0.033, "write_gb": 0.066},
        )
        self.assertEqual(r["warnings"], [])
        self.assertEqual(r["prices"]["storage_gb_month"], 0.33)

    def test_default_region_has_no_warning(self):
        r = self.run_est(mountstats(self.mp))
        self.assertEqual(r["warnings"], [])


class Storage(Base):
    def test_counts_objects_and_size(self):
        total, objects, skipped = e.measure_storage(self.dir)
        self.assertGreaterEqual(objects, 2)
        self.assertGreater(total, 100000)
        self.assertEqual(skipped, 0)

    def test_unreadable_folder_is_reported(self):
        os.mkdir(os.path.join(self.dir, "locked"))
        real_open = e._open_folder

        def fake(folder, expected):
            if os.path.basename(folder) == "locked":
                return None
            return real_open(folder, expected)

        with mock.patch.object(e, "_open_folder", fake):
            r = self.run_est(mountstats(self.mp), refresh=True)
        self.assertEqual(r["storage"]["skipped"], 1)
        self.assertTrue(any("could not be read" in w for w in r["warnings"]))

    @unittest.skipUnless(e._SCANDIR_TAKES_FD, "needs os.scandir on a file descriptor (Linux)")
    def test_folder_swapped_for_link_is_not_followed(self):
        other = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, other, True)
        with open(os.path.join(other, "big"), "wb") as fh:
            fh.write(b"z" * 5_000_000)
        sub = os.path.join(self.dir, "sub")
        os.mkdir(sub)
        real_scan = e._scan_folder

        def swap_then_scan(item, root_dev, seen):
            if item[0].endswith(os.sep + "sub"):
                os.rmdir(sub)
                os.symlink(other, sub)  # swapped after it was listed
            return real_scan(item, root_dev, seen)

        with mock.patch.object(e, "_scan_folder", swap_then_scan):
            total, _objects, skipped = e.measure_storage(self.dir)
        self.assertEqual(skipped, 1)
        self.assertLess(total, 1_000_000)  # nothing from the 5 MB folder

    @unittest.skipUnless(hasattr(os, "link") and os.name == "posix", "needs POSIX hard links")
    def test_hard_links_counted_once(self):
        before, objects_before, _ = e.measure_storage(self.dir)
        os.mkdir(os.path.join(self.dir, "d"))
        os.link(os.path.join(self.dir, "f"), os.path.join(self.dir, "d", "f2"))
        after, objects_after, _ = e.measure_storage(self.dir)
        folder_bytes = after - before - e.META_BYTES_PER_OBJECT  # new folder "d" only
        self.assertEqual(objects_after, objects_before + 1)
        self.assertLess(folder_bytes, 100000)

    def test_missing_path_and_file_path_raise_clear_errors(self):
        with self.assertRaises(RuntimeError):
            e.measure_storage(os.path.join(self.dir, "nope"))
        with self.assertRaises(RuntimeError):
            e.measure_storage(os.path.join(self.dir, "f"))

    def test_scan_is_cached_until_refresh(self):
        self.run_est(mountstats(self.mp))
        with open(os.path.join(self.dir, "g"), "wb") as fh:
            fh.write(b"y" * 1000000)
        cached = self.run_est(mountstats(self.mp))
        fresh = self.run_est(mountstats(self.mp), refresh=True)
        self.assertLess(cached["storage"]["gb"], fresh["storage"]["gb"])


class NotOnNfs(Base):
    def test_elastic_reports_unavailable_with_warning(self):
        r = self.run_est("")  # no NFS mounts at all
        self.assertEqual(r["throughput_status"], "unavailable")
        self.assertTrue(any("may not be on EFS" in w for w in r["warnings"]))


class Cli(Base):
    def setUp(self):
        super().setUp()
        quiet = contextlib.ExitStack()
        quiet.enter_context(contextlib.redirect_stdout(io.StringIO()))
        quiet.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.addCleanup(quiet.close)

    def test_cli_error_exit_code_and_version(self):
        self.assertEqual(
            e.main(["--path", os.path.join(self.dir, "nope"), "--state-file", self.state]), 2
        )
        with self.assertRaises(SystemExit) as cm:
            e.main(["--version"])
        self.assertEqual(cm.exception.code, 0)

    def test_cli_rejects_bad_prices_and_region(self):
        base = ["--path", self.dir, "--state-file", self.state]
        for extra in (
            ["--storage-price", "nan"],
            ["--read-price", "-1"],
            ["--write-price", "inf"],
            ["--region", "us east 1"],
        ):
            with self.subTest(extra=extra):
                self.assertEqual(e.main(base + extra), 2)

    def test_cli_runs_with_all_options(self):
        argv = [
            "--path",
            self.dir,
            "--state-file",
            self.state,
            "--region",
            "eu-west-1",
            "--throughput-mode",
            "bursting",
            "--storage-price",
            "0.33",
            "--max-scan-age-hours",
            "1",
            "--refresh",
        ]
        self.assertEqual(e.main(argv), 0)


class Validation(Base):
    def test_bad_prices_are_rejected(self):
        for bad in (
            {"read_gb": float("nan")},
            {"read_gb": float("inf")},
            {"read_gb": -0.01},
            {"read_gb": True},
            {"read_gb": "0.03"},
            {"read_gb": None},
            {"read_gb": 10**400},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.run_est(prices=bad)

    def test_bad_region_is_rejected(self):
        for bad in ("", "us east 1", "us-east-1\n", "x" * 33, "US_EAST_1", None, 5):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.run_est(region=bad)

    def test_bad_scan_age_is_rejected(self):
        for bad in (-1, float("nan"), float("inf"), True, "6", 10**400):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.run_est(max_scan_age_hours=bad)

    def test_integer_prices_are_accepted(self):
        r = self.run_est(mountstats(self.mp), prices={"storage_gb_month": 1})
        self.assertEqual(r["prices"]["storage_gb_month"], 1.0)


class HostileState(Base):
    """The state file is untrusted input: bad content must never crash or mislead."""

    def write_state(self, content, binary=False):
        with open(self.state, "wb" if binary else "w") as fh:
            fh.write(content)

    def assert_runs_clean(self):
        r = self.run_est(mountstats(self.mp, 100, 1 * G, 0, 10, 0))
        self.assertAlmostEqual(r["throughput"]["read_gb"], 1.0, places=2)
        return r

    def test_garbage_and_wrong_shapes(self):
        for content in ("not json", "[]", "null", "123", '"text"', "{", ""):
            with self.subTest(content=content):
                self.write_state(content)
                self.assert_runs_clean()

    def test_deeply_nested_json(self):
        self.write_state("[" * 50000 + "]" * 50000)
        self.assert_runs_clean()

    def test_binary_garbage(self):
        self.write_state(b"\xff\xfe\x00\x01" * 100, binary=True)
        self.assert_runs_clean()

    def test_oversized_file_is_ignored(self):
        filler = '{"month": "2025-06", "totals": {"read_bytes": 999}, "pad": "%s"}' % (
            "x" * (e.MAX_STATE_BYTES + 10)
        )
        self.write_state(filler)
        r = self.assert_runs_clean()
        self.assertLess(r["throughput"]["read_gb"], 1.1)  # the planted 999 bytes were ignored

    def test_wrong_types_and_negative_numbers(self):
        hostile = {
            "month": "2025-06",
            "totals": {
                "read_bytes": -5,
                "write_bytes": "lots",
                "read_ops": None,
                "write_ops": float("inf") if False else 1e999,
                "meta_read_ops": True,
            },
            "totals_since": 12345,
            "storage": {"bytes": "big", "objects": -1, "time": "yesterday", "path": 7},
            "last_counters_by_node": {"n": "x", 5: {"read_bytes": 1}, "m": []},
            "last_counters": "oops",
        }
        self.write_state(json.dumps(hostile))
        r = self.assert_runs_clean()
        self.assertGreaterEqual(r["storage"]["gb"], 0)

    def test_negative_totals_cannot_reduce_cost(self):
        self.write_state(
            json.dumps(
                {"month": "2025-06", "totals": {"read_bytes": -(10**12), "write_bytes": -(10**12)}}
            )
        )
        r = self.run_est(mountstats(self.mp, 100, 0, 0, 0, 0))
        self.assertGreaterEqual(r["throughput"]["read_gb"], 0)
        self.assertGreaterEqual(r["total_month_to_date"], 0)

    def test_many_nodes_are_capped(self):
        nodes = {"n%d" % i: {"age": 1, "read_bytes": 1} for i in range(500)}
        self.write_state(json.dumps({"month": "2025-06", "last_counters_by_node": nodes}))
        self.run_est(mountstats(self.mp, 100, 1 * G, 0, 10, 0))
        with open(self.state) as fh:
            saved = json.load(fh)
        self.assertLessEqual(len(saved["last_counters_by_node"]), e.MAX_NODES)

    def test_future_scan_time_forces_rescan(self):
        self.run_est(mountstats(self.mp))
        with open(self.state) as fh:
            s = json.load(fh)
        s["storage"]["time"] = "2099-01-01T00:00:00+00:00"
        s["storage"]["bytes"] = 123
        with open(self.state, "w") as fh:
            json.dump(s, fh)
        r = self.run_est(mountstats(self.mp))
        self.assertGreater(r["storage"]["gb"] * e.GIB, 123)  # rescanned, not the planted value

    def test_naive_timestamp_is_accepted(self):
        self.run_est(mountstats(self.mp))
        with open(self.state) as fh:
            s = json.load(fh)
        s["storage"]["time"] = "2025-06-15T11:00:00"  # no timezone
        with open(self.state, "w") as fh:
            json.dump(s, fh)
        self.run_est(mountstats(self.mp))  # must not raise

    @unittest.skipIf(os.name == "nt", "POSIX permissions only")
    def test_state_file_is_private(self):
        self.run_est(mountstats(self.mp))
        self.assertEqual(os.stat(self.state).st_mode & 0o777, 0o600)

    def test_unwritable_state_location_is_reported_not_raised(self):
        r = self.run_est(
            mountstats(self.mp), state_file=os.path.join(self.dir, "missing", "dir", "s.json")
        )
        self.assertFalse(r["state_saved"])
        self.assertIn("Could not save the state file", e.format_report(r))

    def test_huge_integers_do_not_crash(self):
        huge = 10**400
        self.write_state(
            json.dumps(
                {
                    "month": "2025-06",
                    "totals": {"read_bytes": huge, "read_ops": huge},
                    "storage": {"bytes": huge, "objects": huge},
                    "last_counters_by_node": {"node-A": {"age": 1, "read_bytes": huge}},
                }
            )
        )
        self.assert_runs_clean()
        self.assertEqual(e._count(e.MAX_COUNT), e.MAX_COUNT)
        self.assertEqual(e._count(e.MAX_COUNT + 1), 0)
        self.assertEqual(e._count(1e300), 0)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs FIFOs (POSIX)")
    def test_fifo_state_file_does_not_hang(self):
        fifo = os.path.join(self.dir, "fifo")
        os.mkfifo(fifo)
        self.assertEqual(e._load_state(fifo), {})

    @unittest.skipUnless(os.path.exists("/dev/zero"), "needs /dev/zero")
    def test_device_state_file_is_not_read(self):
        self.assertEqual(e._load_state("/dev/zero"), {})

    def test_state_file_is_read_with_a_hard_limit(self):
        real_fdopen = os.fdopen
        sizes = []

        def spy(fd, *args, **kwargs):
            handle = real_fdopen(fd, *args, **kwargs)
            real_read = handle.read

            def read(n=-1):
                sizes.append(n)
                return real_read(n)

            handle.read = read
            return handle

        self.write_state("{}")
        with mock.patch.object(e.os, "fdopen", spy):
            e._load_state(self.state)
        self.assertEqual(sizes, [e.MAX_STATE_BYTES + 1])

    def test_no_temp_files_left_behind(self):
        self.run_est(mountstats(self.mp))
        self.assertEqual([n for n in os.listdir(self.dir) if n.startswith(".efs_cost_")], [])


class OutputSafety(Base):
    def test_control_characters_are_not_printed(self):
        r = self.run_est(mountstats(self.mp))
        r["path"] = "/data/\x1b[31mred\x07\r"
        r["warnings"] = ["bad \x1b]0;title\x07 warning"]
        r["region"] = "us-east-1\x1b"
        r["throughput_unavailable_reason"] = "reason \x1b[2J"
        text = e.format_report(r)
        for ch in ("\x1b", "\x07", "\r"):
            self.assertNotIn(ch, text)

    def test_error_messages_do_not_echo_control_characters(self):
        with self.assertRaises(RuntimeError) as cm:
            e.measure_storage(os.path.join(self.dir, "no\x1b[2Jpe"))
        self.assertNotIn("\x1b", str(cm.exception))

    def test_bidirectional_and_invisible_characters_are_replaced(self):
        self.assertEqual(e._printable("a\u202eb\x1b[31mc\u2067d"), "a?b?[31mc?d")
        for ch in ("\u200b", "\u200f", "\u061c", "\u2028", "\u2029", "\ufeff"):
            with self.subTest(ch=hex(ord(ch))):
                self.assertEqual(e._printable("x" + ch), "x?")
        self.assertEqual(e._printable("caf\u00e9 \u4e2d"), "caf\u00e9 \u4e2d")  # normal text kept


class RealNodeKey(unittest.TestCase):
    def test_node_key_is_bounded_string(self):
        key = e._node_key({"device": "d" * 1000})
        self.assertIsInstance(key, str)
        self.assertLessEqual(len(key), e.MAX_KEY_CHARS)


class MalformedMountstats(unittest.TestCase):
    def test_truncated_and_odd_lines_do_not_crash(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        mp = os.path.realpath(d)
        text = (
            "device x mounted on %s with fstype nfs4 statvers=1.1\n"
            "\tage:\n\tbytes:\t1 2\n\tper-op statistics\n\t READ:\n"
            "\t WRITE: abc\n\t GETATTR: -5 x\n\t:\n" % mp
        )
        c = e.parse_mountstats(text, d)
        self.assertIsNotNone(c)
        self.assertEqual(c["read_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
