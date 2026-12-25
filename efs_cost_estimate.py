# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
r"""Estimate the Amazon EFS cost of one user or folder on a shared EFS file system.

Run it from a Jupyter notebook, a terminal or a scheduled job.

Usage in a notebook cell:

    import efs_cost_estimate as efs
    efs.show_efs_cost()                 # print the estimate for the home folder (~)
    efs.show_efs_cost(refresh=True)     # force a fresh storage scan
    data = efs.get_efs_cost()           # same numbers as a dict

Usage from a terminal:

    python efs_cost_estimate.py [--path ~] [--refresh]
    python efs_cost_estimate.py --region eu-west-1 --storage-price 0.33 \
        --read-price 0.03 --write-price 0.06

What it does
  Storage     Scans the folder (default: ~) and sizes it the way EFS meters it,
              using the size EFS reports for each object (data in 4 KiB steps)
              plus 2 KiB of metadata per object. Cost = GB * Standard price per
              GB-month. The month-to-date figure assumes the current size for the
              part of the month that has passed. The scan is cached for 6 hours
              (use refresh=True to rescan). GB means 2^30 bytes, as EFS bills.
  Throughput  Reads the NFS client counters in /proc/self/mountstats for the EFS mount
              that holds the folder. This assumes each node serves one user, so the
              node's counters are that user's activity. Changes since the last run are
              added to monthly totals in a state file (default ~/.efs_cost_estimate.json),
              kept with a separate baseline per node, so node restarts and remounts
              do not lose or double count activity. The state file needs a home folder
              that persists between sessions. Under Elastic throughput EFS bills per
              GB read and per GB written, metadata included. Data operations count at
              a minimum of 32 KiB and metadata operations at 4 KiB.

Settings
  region, prices       Prices differ by Region. The built-in prices are us-east-1
                       (On-Demand, EFS Regional, Standard storage, Elastic throughput).
                       For any other Region, pass your own prices (see the AWS pricing
                       page for Amazon EFS) or the report warns that they are us-east-1.
  throughput_mode      "elastic" (default), "bursting" or "provisioned".
                       Elastic: throughput is estimated from usage.
                       Bursting: throughput has no per-GB charge, so only storage is
                       estimated.
                       Provisioned: billed per MiB/s provisioned for the whole file
                       system, not per GB transferred, so a per-user figure needs an
                       allocation rule. Only storage is estimated.

Assumptions: Linux, Python 3.9 or later, Standard storage
class (no Lifecycle tiering to IA or Archive), and a folder on an EFS mount. Reading
other users' folders needs read permission on them.

Security: the script makes no network calls, runs no other programs and needs no AWS
permissions. It reads the folder you point it at, /proc/self/mountstats and its own
state file, and writes only that state file (mode 0600). The state file is treated as
untrusted input: it is size-limited and every field is validated before use.

This is an ESTIMATE, not the bill. See the notes printed at the end of the report.
Requires only the Python standard library.
"""

from __future__ import annotations

import argparse
import calendar
import contextlib
import json
import math
import os
import re
import stat
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

__version__ = "1.1.1"
__all__ = [
    "PRICES",
    "REGION",
    "THROUGHPUT_MODES",
    "__version__",
    "format_report",
    "get_efs_cost",
    "main",
    "measure_storage",
    "show_efs_cost",
]

# ----------------------------------------------------------------------------
# Configuration. Default unit prices are On-Demand, us-east-1, EFS Regional with
# Elastic throughput and Standard storage. Override them with the `prices` argument
# (or the --storage-price, --read-price and --write-price options) and set `region`
# to match. Source: AWS Price List for AmazonEFS (us-east-1), checked December 2026.
# ----------------------------------------------------------------------------
REGION = "us-east-1"
PRICES: dict[str, float] = {
    "storage_gb_month": 0.30,  # EFS Standard storage, per GB-month
    "read_gb": 0.03,  # Elastic throughput, per GB read (data and metadata)
    "write_gb": 0.06,  # Elastic throughput, per GB written (data and metadata)
}
THROUGHPUT_MODES = ("elastic", "bursting", "provisioned")

GIB = 1024**3
KIB = 1024
DATA_OP_MIN_BYTES = 32 * KIB  # Elastic: data operations metered at 32 KiB minimum
META_OP_MIN_BYTES = 4 * KIB  # Elastic: metadata operations metered at 4 KiB minimum
META_BYTES_PER_OBJECT = 2 * KIB  # EFS meters 2 KiB of inode metadata per object
DATA_BLOCK = 4 * KIB  # EFS meters data in 4 KiB increments
ST_BLOCK_BYTES = 512  # unit of st_blocks

DEFAULT_STATE_FILE = "~/.efs_cost_estimate.json"
DEFAULT_MAX_SCAN_AGE_HOURS = 6.0  # reuse the last storage scan if it is newer than this
MAX_STATE_BYTES = 1_000_000  # refuse to read a larger state file
MAX_NODES = 20  # remember the counters of at most this many nodes
MAX_KEY_CHARS = 200
MAX_COUNT = 2**63 - 1  # above any real counter; keeps later float maths in range
SECONDS_PER_HOUR = 3600
SECONDS_PER_DAY = 86400

# Positions on the "bytes:" line of /proc/self/mountstats (after the "bytes:" label):
# normalread normalwrite directread directwrite serverread serverwrite readpages writepages
_BYTES_FIELDS_NEEDED = 6
_BYTES_SERVER_READ = 4
_BYTES_SERVER_WRITE = 5

# NFS operations that this script treats as metadata WRITES (billed at the write
# rate). Every other metadata operation is treated as a metadata READ. AWS does not
# publish which NFS operation counts as which, so this split is an approximation.
_WRITE_META_OPS = {
    "SETATTR", "CREATE", "REMOVE", "RENAME", "LINK", "SYMLINK", "MKDIR",
    "RMDIR", "MKNOD", "COMMIT", "SETACL",
}  # fmt: skip
# Protocol housekeeping that is not file system data or metadata access.
_IGNORED_OPS = {
    "NULL", "READ", "WRITE", "RENEW", "SETCLIENTID", "SETCLIENTID_CONFIRM",
    "EXCHANGE_ID", "CREATE_SESSION", "DESTROY_SESSION", "DESTROY_CLIENTID",
    "SEQUENCE", "RECLAIM_COMPLETE", "BIND_CONN_TO_SESSION", "GET_LEASE_TIME",
    "SERVER_CAPS", "FSINFO", "PATHCONF", "SECINFO", "SECINFO_NO_NAME",
    "TEST_STATEID", "FREE_STATEID", "LOOKUP_ROOT",
}  # fmt: skip

_COUNTER_KEYS = (
    "read_bytes",
    "write_bytes",
    "read_ops",
    "write_ops",
    "meta_read_ops",
    "meta_write_ops",
)
_MODE_NOTES = {
    "bursting": (
        "Bursting throughput has no per-GB charge (it is included in the "
        "storage price), so no throughput cost is estimated."
    ),
    "provisioned": (
        "Provisioned throughput is billed for the whole file system by the "
        "MiB/s provisioned, not per GB transferred. A per-user share needs "
        "an allocation rule, so no throughput cost is estimated."
    ),
}

_DEVICE_RE = re.compile(r"^device (\S+) mounted on (\S+) with fstype (\S+)")
# C0 and C1 control characters, plus Unicode bidirectional, invisible format and
# line separator characters that can make a printed path look different from the
# real one.
_CONTROL_CHARS_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2066-\u2069\ufeff]"
)
_REGION_RE = re.compile(r"[a-z0-9-]{1,32}")  # always used with fullmatch
_MONTH_RE = re.compile(r"[0-9]{4}-[0-9]{2}")  # always used with fullmatch


# ----------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------
def _printable(value: object) -> str:
    """Return str(value) with control characters replaced, safe to print."""
    return _CONTROL_CHARS_RE.sub("?", str(value))


def _real_path(path: str) -> str:
    """Return the absolute, symlink-free form of a path (with ~ expanded)."""
    return os.path.realpath(Path(path).expanduser())


def _to_int(value: object) -> int:
    """Convert a value to int, or 0 if it is not a number."""
    try:
        return int(str(value))
    except ValueError:
        return 0


def _count(value: object) -> int:
    """Return value as a non-negative int, or 0 if it is not a sane number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if isinstance(value, int):  # check ints directly: a huge int cannot become a float
        return value if 0 <= value <= MAX_COUNT else 0
    if not math.isfinite(value) or not 0 <= value <= MAX_COUNT:
        return 0
    return int(value)


def _is_bad_number(value: float) -> bool:
    """Return True if value is NaN, infinite, negative or too large for a float."""
    try:
        return not math.isfinite(value) or value < 0
    except OverflowError:  # an int too large to convert to float
        return True


def _parse_time(text: object) -> datetime | None:
    """Parse an ISO timestamp into an aware datetime, or None if it is invalid."""
    if not isinstance(text, str):
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


# ----------------------------------------------------------------------------
# Storage
# ----------------------------------------------------------------------------
def _data_bytes(st: os.stat_result, *, is_symlink: bool = False) -> int:
    """Return the metered data size of one object, in bytes."""
    if is_symlink:
        return DATA_BLOCK
    blocks = getattr(st, "st_blocks", None)
    if blocks is not None:
        return int(blocks) * ST_BLOCK_BYTES
    # No st_blocks (for example on Windows): round the logical size up to 4 KiB.
    return max(DATA_BLOCK, -(-st.st_size // DATA_BLOCK) * DATA_BLOCK)


_Folder = tuple[str, tuple[int, int]]  # (path, (st_dev, st_ino) seen when it was listed)
_SCANDIR_TAKES_FD = os.scandir in os.supports_fd  # True on Linux


def _open_folder(folder: str, expected: tuple[int, int]) -> int | str | None:
    """Open a folder for listing without following a symbolic link.

    Return a file descriptor, or None if the folder cannot be opened or is no
    longer the folder that was listed (for example, it was swapped for a link).
    Where os.scandir cannot list a file descriptor (Windows, used only to run the
    tests), return the path and list by path.
    """
    if not _SCANDIR_TAKES_FD:
        return folder
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(folder, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None
    if (st.st_dev, st.st_ino) != expected:
        os.close(fd)
        return None
    return fd


def _sum_entries(
    entries: Iterable[os.DirEntry[str]],
    folder: str,
    root_dev: int,
    seen_links: set[tuple[int, int]],
    subfolders: list[_Folder],
) -> tuple[int, int, int]:
    """Size the entries of one folder listing. Return (bytes, objects, skipped)."""
    size = count = skipped = 0
    for entry in entries:
        try:
            st = entry.stat(follow_symlinks=False)
            is_folder = entry.is_dir(follow_symlinks=False)
            is_link = entry.is_symlink()
        except OSError:
            skipped += 1
            continue
        # Skip other file systems mounted below the folder. (st_dev is not
        # populated by scandir on Windows, so only compare real values.)
        if st.st_dev and root_dev and st.st_dev != root_dev:
            continue
        if not is_folder and st.st_nlink > 1:
            # A file with several hard links is stored once: count it once.
            if (st.st_dev, st.st_ino) in seen_links:
                continue
            seen_links.add((st.st_dev, st.st_ino))
        size += _data_bytes(st, is_symlink=is_link) + META_BYTES_PER_OBJECT
        count += 1
        if is_folder:
            subfolders.append((str(Path(folder, entry.name)), (st.st_dev, st.st_ino)))
    return size, count, skipped


def _scan_folder(
    item: _Folder, root_dev: int, seen_links: set[tuple[int, int]]
) -> tuple[int, int, int, list[_Folder]]:
    """Scan one folder. Return (bytes, objects, skipped, subfolders)."""
    folder, expected = item
    subfolders: list[_Folder] = []
    handle = _open_folder(folder, expected)
    if handle is None:
        return 0, 0, 1, subfolders  # unreadable, or replaced since it was listed
    try:
        try:
            entries = os.scandir(handle)
        except OSError:
            return 0, 0, 1, subfolders
        with entries:
            # Entries look up their details through the descriptor, so it stays
            # open until the listing is done.
            size, count, skipped = _sum_entries(entries, folder, root_dev, seen_links, subfolders)
    finally:
        if isinstance(handle, int):
            os.close(handle)  # scandir works on its own copy of the descriptor
    return size, count, skipped, subfolders


def measure_storage(path: str) -> tuple[int, int, int]:
    """Return (metered_bytes, object_count, skipped_count) for everything under path.

    Mirrors how EFS meters objects: data size from st_blocks (EFS reports the
    metered, 4 KiB rounded size there) plus 2 KiB metadata per object.
    Symbolic links are not followed, and a folder that is swapped for a link
    during the scan is skipped. A file with several hard links is counted once.
    Other file systems mounted below the folder are skipped. skipped_count is
    the number of folders or files that could not be read (for example because
    of permissions) and are left out of the total.
    """
    root = _real_path(path)
    try:
        root_stat = os.lstat(root)
    except OSError as exc:
        msg = f"Cannot read {_printable(root)}: {exc}"
        raise RuntimeError(msg) from exc
    if not stat.S_ISDIR(root_stat.st_mode):
        msg = f"{_printable(root)} is not a folder."
        raise RuntimeError(msg)

    total = _data_bytes(root_stat) + META_BYTES_PER_OBJECT  # the root folder itself
    objects = 1
    skipped = 0
    seen_links: set[tuple[int, int]] = set()
    pending: list[_Folder] = [(root, (root_stat.st_dev, root_stat.st_ino))]
    while pending:
        size, count, bad, subfolders = _scan_folder(pending.pop(), root_stat.st_dev, seen_links)
        total += size
        objects += count
        skipped += bad
        pending.extend(subfolders)
    return total, objects, skipped


# ----------------------------------------------------------------------------
# Throughput counters (NFS client statistics)
# ----------------------------------------------------------------------------
def _split_mounts(text: str) -> list[dict[str, Any]]:
    """Split /proc/self/mountstats text into one block per mount."""
    blocks: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in text.splitlines():
        match = _DEVICE_RE.match(line)
        if match:
            current = {
                "device": match.group(1),
                "mount_point": match.group(2),
                "fstype": match.group(3),
                "lines": [],
            }
            blocks.append(current)
        elif current is not None:
            current["lines"].append(line)
    return blocks


def _find_mount(blocks: list[dict[str, Any]], target: str) -> dict[str, Any] | None:
    """Return the NFS mount block with the longest mount point that holds target."""
    best: dict[str, Any] | None = None
    best_len = -1
    for block in blocks:
        if not str(block["fstype"]).startswith("nfs"):
            continue
        mount = str(block["mount_point"]).rstrip("/") or "/"
        holds = mount in ("/", target) or target.startswith(mount + "/")
        if holds and len(mount) >= best_len:
            best, best_len = block, len(mount)
    return best


def _first_int(line: str) -> int:
    """Return the first number after the label on a 'label: number' line."""
    parts = line.split()
    return _to_int(parts[1]) if len(parts) > 1 else 0


def _apply_bytes(out: dict[str, Any], line: str) -> None:
    """Read the server read and write byte counters from the 'bytes:' line."""
    nums = [_to_int(x) for x in line.split()[1:]]
    if len(nums) >= _BYTES_FIELDS_NEEDED:
        out["read_bytes"] = nums[_BYTES_SERVER_READ]  # bytes actually read from the server
        out["write_bytes"] = nums[_BYTES_SERVER_WRITE]  # bytes actually written to the server


def _apply_op(out: dict[str, Any], line: str) -> None:
    """Add the operation count on one 'per-op statistics' line to the counters."""
    name, _, rest = line.partition(":")
    name = name.strip().upper()
    fields = rest.split()
    if not fields:
        return
    ops = _to_int(fields[0])
    if name == "READ":
        out["read_ops"] = ops
    elif name == "WRITE":
        out["write_ops"] = ops
    elif name in _IGNORED_OPS:
        return
    elif name in _WRITE_META_OPS:
        out["meta_write_ops"] += ops
    else:
        out["meta_read_ops"] += ops


def _parse_block(block: dict[str, Any]) -> dict[str, Any]:
    """Turn one mount block into the counters dictionary."""
    out: dict[str, Any] = {
        "device": block["device"],
        "mount_point": block["mount_point"],
        "age": 0,
        "read_bytes": 0,
        "write_bytes": 0,
        "read_ops": 0,
        "write_ops": 0,
        "meta_read_ops": 0,
        "meta_write_ops": 0,
    }
    in_ops = False
    for raw in block["lines"]:
        line = raw.strip()
        if line.startswith("age:"):
            out["age"] = _first_int(line)
        elif line.startswith("bytes:"):
            _apply_bytes(out, line)
        elif line.startswith("per-op statistics"):
            in_ops = True
        elif in_ops and ":" in line:
            _apply_op(out, line)
    return out


def parse_mountstats(text: str, path: str) -> dict[str, Any] | None:
    """Find the NFS mount that holds `path` and return its counters, or None.

    Returned keys: device, mount_point, age, read_bytes, write_bytes, read_ops,
    write_ops, meta_read_ops, meta_write_ops.
    """
    block = _find_mount(_split_mounts(text), _real_path(path))
    return _parse_block(block) if block is not None else None


def read_counters(
    path: str, mountstats_text: str | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    """Return (counters, None) for the NFS mount holding `path`, or (None, reason)."""
    if mountstats_text is None:
        try:
            mountstats_text = Path("/proc/self/mountstats").read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            return None, "/proc/self/mountstats is not available on this system"
    counters = parse_mountstats(mountstats_text, path)
    if counters is None:
        return None, "the folder is not on an NFS (EFS) mount"
    return counters, None


def _node_key(counters: dict[str, Any]) -> str:
    """Identify the node whose NFS counters these are.

    boot_id is shared by all containers on one host and changes on reboot, so pods
    on the same node use the same baseline and a rebooted node starts a new one.
    """
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii", errors="replace")
    except OSError:
        boot = "unknown"
    return f"{boot.strip()}|{counters['device']}"[:MAX_KEY_CHARS]


def _delta(current: dict[str, Any], last: dict[str, Any] | None) -> dict[str, int]:
    """Return the activity since the last snapshot.

    A counter reset (remount or node restart) is detected when a counter or the
    mount age goes down; then the current values count in full.
    """
    if not last:
        return {k: current[k] for k in _COUNTER_KEYS}
    reset = current["age"] < last.get("age", 0) or any(
        current[k] < last.get(k, 0) for k in _COUNTER_KEYS
    )
    if reset:
        return {k: current[k] for k in _COUNTER_KEYS}
    return {k: current[k] - last.get(k, 0) for k in _COUNTER_KEYS}


# ----------------------------------------------------------------------------
# State file (untrusted input: size-limited, every field validated)
# ----------------------------------------------------------------------------
def _clean_counters(raw: object) -> dict[str, Any] | None:
    """Validate one saved counter snapshot, or return None if it is not usable."""
    if not isinstance(raw, dict):
        return None
    clean: dict[str, Any] = {k: _count(raw.get(k)) for k in _COUNTER_KEYS}
    clean["age"] = _count(raw.get("age"))
    seen = raw.get("seen")
    if _parse_time(seen) is not None:
        clean["seen"] = seen
    return clean


def _clean_scan(raw: object) -> dict[str, Any] | None:
    """Validate a saved storage scan, or return None if it is not usable."""
    if not isinstance(raw, dict):
        return None
    if _parse_time(raw.get("time")) is None or not isinstance(raw.get("path"), str):
        return None
    return {
        "bytes": _count(raw.get("bytes")),
        "objects": _count(raw.get("objects")),
        "skipped": _count(raw.get("skipped")),
        "time": raw["time"],
        "path": raw["path"],
    }


def _clean_baselines(raw: object) -> dict[str, dict[str, Any]]:
    """Validate the per-node counter snapshots."""
    baselines: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return baselines
    for key, value in list(raw.items())[:MAX_NODES]:
        snapshot = _clean_counters(value)
        if isinstance(key, str) and snapshot is not None:
            baselines[key[:MAX_KEY_CHARS]] = snapshot
    return baselines


def _clean_state(data: object) -> dict[str, Any]:
    """Keep only the valid, correctly typed parts of a loaded state file."""
    if not isinstance(data, dict):
        return {}
    clean: dict[str, Any] = {}
    month = data.get("month")
    if isinstance(month, str) and _MONTH_RE.fullmatch(month):
        clean["month"] = month
    totals = data.get("totals")
    if isinstance(totals, dict):
        clean["totals"] = {k: _count(totals.get(k)) for k in _COUNTER_KEYS}
    if _parse_time(data.get("totals_since")) is not None:
        clean["totals_since"] = data["totals_since"]
    scan = _clean_scan(data.get("storage"))
    if scan is not None:
        clean["storage"] = scan
    baselines = _clean_baselines(data.get("last_counters_by_node"))
    if baselines:
        clean["last_counters_by_node"] = baselines
    legacy = _clean_counters(data.get("last_counters"))  # older single-baseline format
    if legacy is not None:
        clean["last_counters"] = legacy
    return clean


def _load_state(state_file: str) -> dict[str, Any]:
    """Load the state file, returning an empty state if it is missing or invalid."""
    target = Path(state_file).expanduser()
    try:
        # O_NONBLOCK: opening a FIFO must not hang. Then check the open file itself
        # and read at most one byte more than the limit, so a special file or a file
        # that grows after the check cannot make the read unbounded.
        fd = os.open(target, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return {}
            raw = handle.read(MAX_STATE_BYTES + 1)
        if len(raw) > MAX_STATE_BYTES:
            return {}
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return _clean_state(data)


def _save_state(state_file: str, state: dict[str, Any]) -> bool:
    """Write the state file atomically with owner-only permissions."""
    target = Path(state_file).expanduser()
    tmp_name: str | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".efs_cost_")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        Path(tmp_name).replace(target)
    except OSError:
        if tmp_name is not None:
            with contextlib.suppress(OSError):
                Path(tmp_name).unlink()
        return False
    return True


def _empty_totals() -> dict[str, int]:
    """Return zeroed monthly totals."""
    return dict.fromkeys(_COUNTER_KEYS, 0)


# ----------------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------------
def _validated_prices(overrides: dict[str, float] | None) -> dict[str, float]:
    """Return the default prices with the caller's overrides applied and checked."""
    given = dict(overrides or {})
    unknown = set(given) - set(PRICES)
    if unknown:
        msg = f"unknown price keys: {', '.join(sorted(unknown))} (use {', '.join(sorted(PRICES))})"
        raise ValueError(msg)
    for key, value in given.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            msg = f"price {key} must be a number"
            raise ValueError(msg)  # noqa: TRY004 - one error type for all bad settings
        if _is_bad_number(value):
            msg = f"price {key} must be zero or more"
            raise ValueError(msg)
    return {**PRICES, **{k: float(v) for k, v in given.items()}}


def _validated_mode(throughput_mode: str | None) -> str:
    """Return the throughput mode in lower case, or raise ValueError."""
    mode = (throughput_mode or "elastic").lower()
    if mode not in THROUGHPUT_MODES:
        msg = f"throughput_mode must be one of: {', '.join(THROUGHPUT_MODES)}"
        raise ValueError(msg)
    return mode


def _validated_region(region: str) -> str:
    """Return the Region label, or raise ValueError if it looks wrong."""
    if not isinstance(region, str) or not _REGION_RE.fullmatch(region):
        msg = "region must be a Region code such as us-east-1"
        raise ValueError(msg)
    return region


def _validated_age(hours: float) -> float:
    """Return the maximum scan age, or raise ValueError."""
    if isinstance(hours, bool) or not isinstance(hours, (int, float)):
        msg = "max_scan_age_hours must be a number"
        raise ValueError(msg)  # noqa: TRY004 - one error type for all bad settings
    if _is_bad_number(hours):
        msg = "max_scan_age_hours must be zero or more"
        raise ValueError(msg)
    return float(hours)


# ----------------------------------------------------------------------------
# Cost calculation
# ----------------------------------------------------------------------------
def throughput_cost(totals: dict[str, int], prices: dict[str, float]) -> dict[str, float]:
    """Convert accumulated counters into billed GB and dollars (Elastic throughput)."""
    read_data = max(totals["read_bytes"], totals["read_ops"] * DATA_OP_MIN_BYTES)
    write_data = max(totals["write_bytes"], totals["write_ops"] * DATA_OP_MIN_BYTES)
    read_meta = totals["meta_read_ops"] * META_OP_MIN_BYTES
    write_meta = totals["meta_write_ops"] * META_OP_MIN_BYTES
    read_gb = (read_data + read_meta) / GIB
    write_gb = (write_data + write_meta) / GIB
    read_cost = read_gb * prices["read_gb"]
    write_cost = write_gb * prices["write_gb"]
    return {
        "read_data_gb": read_data / GIB,
        "write_data_gb": write_data / GIB,
        "read_meta_gb": read_meta / GIB,
        "write_meta_gb": write_meta / GIB,
        "read_gb": read_gb,
        "write_gb": write_gb,
        "read_cost": read_cost,
        "write_cost": write_cost,
        "cost": read_cost + write_cost,
    }


def _roll_month(state: dict[str, Any], now: datetime) -> str:
    """Start new monthly totals when the month changes. Return the month."""
    month = now.strftime("%Y-%m")
    if state.get("month") != month:
        state["month"] = month
        state["totals"] = _empty_totals()
        state["totals_since"] = now.isoformat()
    return month


def _storage_scan(
    state: dict[str, Any], path: str, now: datetime, *, refresh: bool, max_age_hours: float
) -> dict[str, Any]:
    """Return the cached storage scan, or run a new one if it is missing or old."""
    real = _real_path(path)
    scan = state.get("storage")
    if not refresh and scan is not None and scan["path"] == real:
        scanned = _parse_time(scan["time"])
        if scanned is not None:
            age_hours = (now - scanned).total_seconds() / SECONDS_PER_HOUR
            if 0 <= age_hours <= max_age_hours:
                return dict(scan)
    size_bytes, objects, skipped = measure_storage(path)
    scan = {
        "bytes": size_bytes,
        "objects": objects,
        "skipped": skipped,
        "time": now.isoformat(),
        "path": real,
    }
    state["storage"] = scan
    return dict(scan)


def _storage_cost(scan: dict[str, Any], prices: dict[str, float], now: datetime) -> dict[str, Any]:
    """Return the storage figures for the month so far."""
    size_gb = scan["bytes"] / GIB
    monthly_rate = size_gb * prices["storage_gb_month"]
    days_in_month = calendar.monthrange(now.year, now.month)[1]
    month_start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    fraction = min(1.0, (now - month_start).total_seconds() / (days_in_month * SECONDS_PER_DAY))
    return {
        "gb": size_gb,
        "objects": scan["objects"],
        "scanned_at": scan["time"],
        "skipped": scan.get("skipped", 0),
        "monthly_rate": monthly_rate,
        "month_to_date": monthly_rate * fraction,
        "month_fraction": fraction,
    }


def _accumulate(state: dict[str, Any], counters: dict[str, Any], now: datetime) -> dict[str, int]:
    """Add this node's new activity to the monthly totals. Return the totals."""
    # Baselines are kept per node (and mount), because the state file lives on the
    # shared EFS and the same user can run on different nodes over time.
    baselines = state.get("last_counters_by_node")
    if not isinstance(baselines, dict):
        baselines = {}
    legacy = state.pop("last_counters", None)  # older single-baseline format
    key = _node_key(counters)
    if legacy and key not in baselines:
        baselines[key] = legacy
    delta = _delta(counters, baselines.get(key))
    totals = state.get("totals") or _empty_totals()
    for name in _COUNTER_KEYS:
        totals[name] = totals.get(name, 0) + delta[name]
    state["totals"] = totals
    snapshot = {k: counters[k] for k in _COUNTER_KEYS}
    snapshot["age"] = counters["age"]
    snapshot["seen"] = now.isoformat()
    baselines[key] = snapshot
    if len(baselines) > MAX_NODES:  # keep the state file small
        newest = sorted(baselines.items(), key=lambda kv: str(kv[1].get("seen", "")))
        baselines = dict(newest[-MAX_NODES:])
    state["last_counters_by_node"] = baselines
    return dict(totals)


@dataclass
class _Settings:
    """Validated settings for one run, plus any warnings found while validating."""

    mode: str
    region: str
    prices: dict[str, float]
    max_age_hours: float
    warnings: list[str] = field(default_factory=list)


@dataclass
class _Throughput:
    """Outcome of the throughput part of the estimate."""

    cost: dict[str, float] | None
    status: str
    reason: str | None
    counters: dict[str, Any] | None
    warnings: list[str] = field(default_factory=list)


def _make_settings(
    prices: dict[str, float] | None,
    region: str,
    throughput_mode: str,
    max_scan_age_hours: float,
) -> _Settings:
    """Validate the caller's settings and warn when the prices may not fit the Region."""
    settings = _Settings(
        mode=_validated_mode(throughput_mode),
        region=_validated_region(region),
        prices=_validated_prices(prices),
        max_age_hours=_validated_age(max_scan_age_hours),
    )
    used = ["storage_gb_month"] + (["read_gb", "write_gb"] if settings.mode == "elastic" else [])
    given = prices or {}
    if settings.region != REGION and any(k not in given for k in used):
        settings.warnings.append(
            f"Region is {settings.region} but some prices are the {REGION} defaults. "
            "Prices differ by Region; pass your own prices."
        )
    return settings


def _throughput_estimate(
    state: dict[str, Any],
    path: str,
    settings: _Settings,
    now: datetime,
    mountstats_text: str | None,
) -> _Throughput:
    """Estimate the throughput cost, or explain why it is not estimated."""
    counters, reason = read_counters(path, mountstats_text)
    if settings.mode != "elastic":
        result = _Throughput(None, "not_estimated", _MODE_NOTES[settings.mode], counters)
        if counters is None:
            result.warnings.append("Could not confirm the folder is on an EFS (NFS) mount.")
        return result
    if counters is None:
        message = (
            f"Storage is estimated for {_real_path(path)}, which may not be on EFS ({reason})."
        )
        return _Throughput(None, "unavailable", reason, None, [message])
    totals = _accumulate(state, counters, now)
    return _Throughput(throughput_cost(totals, settings.prices), "estimated", None, counters)


def get_efs_cost(  # noqa: PLR0913  # pylint: disable=too-many-arguments
    path: str = "~",
    *,
    refresh: bool = False,
    max_scan_age_hours: float = DEFAULT_MAX_SCAN_AGE_HOURS,
    state_file: str = DEFAULT_STATE_FILE,
    prices: dict[str, float] | None = None,
    region: str = REGION,
    throughput_mode: str = "elastic",
    _mountstats_text: str | None = None,
    _now: datetime | None = None,
) -> dict[str, Any]:
    """Compute the estimate and return it as a dict. Updates the state file."""
    settings = _make_settings(prices, region, throughput_mode, max_scan_age_hours)
    now = _now or datetime.now(timezone.utc)
    state = _load_state(state_file)
    _roll_month(state, now)

    scan = _storage_scan(state, path, now, refresh=refresh, max_age_hours=settings.max_age_hours)
    storage = _storage_cost(scan, settings.prices, now)
    if storage["skipped"]:
        settings.warnings.append(
            f"{storage['skipped']} folder(s) or file(s) could not be read and are left out "
            "of the storage figure (check permissions)."
        )

    tput = _throughput_estimate(state, path, settings, now, _mountstats_text)
    settings.warnings.extend(tput.warnings)
    saved = _save_state(state_file, state)

    return {
        "version": __version__,
        "path": _real_path(path),
        "month": state["month"],
        "region": settings.region,
        "throughput_mode": settings.mode,
        "prices": settings.prices,
        "storage": storage,
        "throughput": tput.cost,
        "throughput_status": tput.status,
        "throughput_unavailable_reason": tput.reason,
        "counters_since": state.get("totals_since"),
        "total_month_to_date": storage["month_to_date"] + (tput.cost["cost"] if tput.cost else 0.0),
        "warnings": settings.warnings,
        "state_saved": saved,
        "mount": f"{tput.counters['device']} on {tput.counters['mount_point']}"
        if tput.counters
        else None,
    }


# ----------------------------------------------------------------------------
# Report
# ----------------------------------------------------------------------------
def _storage_lines(r: dict[str, Any]) -> list[str]:
    """Return the report lines for the storage section."""
    s = r["storage"]
    price = r["prices"]["storage_gb_month"]
    when = s["scanned_at"][:16].replace("T", " ") + " UTC"
    return [
        "STORAGE",
        f"  Current size          {s['gb']:10.2f} GB   ({s['objects']:,} objects, scanned {when})",
        f"  Full-month rate       ${s['monthly_rate']:9.2f}      (${price:.2f} per GB-month)",
        (
            f"  Month to date         ${s['month_to_date']:9.2f}      "
            f"(current size x {s['month_fraction'] * 100:.0f}% of the month)"
        ),
    ]


def _throughput_lines(r: dict[str, Any]) -> list[str]:
    """Return the report lines for the throughput section."""
    t = r["throughput"]
    p = r["prices"]
    reason = _printable(r["throughput_unavailable_reason"])
    if r["throughput_status"] == "not_estimated":
        return ["THROUGHPUT", f"  Not estimated: {reason}"]
    if t is None:
        return [
            "THROUGHPUT",
            f"  Not available: {reason}.",
            "  Run this on the node where the EFS is mounted to include it.",
        ]
    since = (r["counters_since"] or "")[:10]
    return [
        "THROUGHPUT",
        (
            f"  Read  (data + metadata) {t['read_gb']:8.3f} GB billed   "
            f"${t['read_cost']:9.4f}  (${p['read_gb']:.2f} per GB)"
        ),
        (
            f"  Write (data + metadata) {t['write_gb']:8.3f} GB billed   "
            f"${t['write_cost']:9.4f}  (${p['write_gb']:.2f} per GB)"
        ),
        f"  Month to date         ${t['cost']:9.2f}      (counted since {since})",
    ]


def _note_lines(r: dict[str, Any]) -> list[str]:
    """Return the warnings and notes at the end of the report."""
    lines = [f"WARNING: {_printable(w)}" for w in r.get("warnings", [])]
    if lines:
        lines.append("")
    lines += [
        "Notes",
        "  - Estimate only. The AWS bill is the source of truth.",
        "  - Storage uses the current size for the whole month so far.",
    ]
    if r["throughput_mode"] == "elastic":
        lines += [
            "  - Throughput counts this node's activity from the first run of the month.",
            "    That first run also includes everything since the node mounted the",
            "    file system. Per-operation minimums and the metadata read/write split",
            "    are approximated. Cross-AZ data transfer charges are not included.",
        ]
    if not r["state_saved"]:
        lines.append("  - Could not save the state file; throughput totals will not carry over.")
    return lines


def format_report(r: dict[str, Any]) -> str:
    """Format the result of get_efs_cost() as a text report."""
    rule = "-" * 72
    lines = [
        f"EFS cost estimate for {_printable(r['path'])}",
        (
            f"Region {_printable(r['region'])} | Standard storage | "
            f"{r['throughput_mode'].capitalize()} throughput | month {r['month']} (UTC)"
        ),
        rule,
        *_storage_lines(r),
        "",
        *_throughput_lines(r),
        rule,
        f"TOTAL MONTH TO DATE     ${r['total_month_to_date']:9.2f}   (estimate)",
        "",
        *_note_lines(r),
    ]
    return "\n".join(lines)


def show_efs_cost(
    path: str = "~",
    *,
    refresh: bool = False,
    **kwargs: Any,  # noqa: ANN401 - passed through to get_efs_cost
) -> None:
    """Print the estimate. Use refresh=True to rescan storage now."""
    print(format_report(get_efs_cost(path=path, refresh=refresh, **kwargs)))  # noqa: T201


# ----------------------------------------------------------------------------
# Command line
# ----------------------------------------------------------------------------
def _build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser."""
    ap = argparse.ArgumentParser(description="Estimate the EFS cost of one user or folder.")
    ap.add_argument("--path", default="~", help="folder to measure (default: ~)")
    ap.add_argument("--refresh", action="store_true", help="rescan storage now")
    ap.add_argument(
        "--region", default=REGION, help=f"Region the prices apply to (default: {REGION})"
    )
    ap.add_argument(
        "--throughput-mode",
        default="elastic",
        choices=THROUGHPUT_MODES,
        help="throughput mode of the file system (default: elastic)",
    )
    ap.add_argument("--storage-price", type=float, help="Standard storage, $ per GB-month")
    ap.add_argument("--read-price", type=float, help="Elastic throughput, $ per GB read")
    ap.add_argument("--write-price", type=float, help="Elastic throughput, $ per GB written")
    ap.add_argument(
        "--state-file",
        default=DEFAULT_STATE_FILE,
        help=f"where running totals are kept (default: {DEFAULT_STATE_FILE})",
    )
    ap.add_argument(
        "--max-scan-age-hours",
        type=float,
        default=DEFAULT_MAX_SCAN_AGE_HOURS,
        help=f"reuse the last storage scan if newer than this (default: "
        f"{DEFAULT_MAX_SCAN_AGE_HOURS:g})",
    )
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return ap


def main(argv: list[str] | None = None) -> int:
    """Run the command-line tool. Return the process exit code."""
    args = _build_parser().parse_args(argv)
    chosen = {
        "storage_gb_month": args.storage_price,
        "read_gb": args.read_price,
        "write_gb": args.write_price,
    }
    prices = {k: v for k, v in chosen.items() if v is not None}
    try:
        show_efs_cost(
            path=args.path,
            refresh=args.refresh,
            region=args.region,
            throughput_mode=args.throughput_mode,
            prices=prices,
            state_file=args.state_file,
            max_scan_age_hours=args.max_scan_age_hours,
        )
    except (RuntimeError, ValueError) as exc:
        print(f"error: {_printable(exc)}", file=sys.stderr)  # noqa: T201
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
