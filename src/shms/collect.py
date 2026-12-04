"""Metric collection from /proc and statvfs.

Every collector reads through a ``Reader`` rather than touching the filesystem
directly. That is what makes the tool testable: the test suite feeds real
``/proc`` content as strings, so the parsers are exercised without depending on
the machine running them.

Counters (CPU time, network bytes) are deltas, so collection needs the previous
snapshot. ``collect_all`` returns both the metrics and the snapshot to pass in
next time.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Protocol

__all__ = [
    "Reader",
    "ProcReader",
    "FixtureReader",
    "collect_all",
    "METRICS",
]

METRICS: tuple[str, ...] = (
    "cpu_percent",
    "mem_percent",
    "swap_percent",
    "disk_percent",
    "load1",
    "load_per_core",
    "net_rx_mbps",
    "net_tx_mbps",
    "net_errors",
    "uptime_hours",
)

_UNITS = {
    "cpu_percent": "%",
    "mem_percent": "%",
    "swap_percent": "%",
    "disk_percent": "%",
    "load1": "",
    "load_per_core": "",
    "net_rx_mbps": "Mbit/s",
    "net_tx_mbps": "Mbit/s",
    "net_errors": "",
    "uptime_hours": "h",
}


class Reader(Protocol):
    """Anything that can supply /proc text and disk usage."""

    def read(self, path: str) -> str: ...

    def disk_usage(self, path: str) -> tuple[int, int]: ...

    def cpu_count(self) -> int: ...


class ProcReader:
    """The real thing."""

    def read(self, path: str) -> str:
        try:
            return Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def disk_usage(self, path: str) -> tuple[int, int]:
        try:
            usage = shutil.disk_usage(path)
        except OSError:
            return (0, 0)
        return (usage.total, usage.used)

    def cpu_count(self) -> int:
        return os.cpu_count() or 1


class FixtureReader:
    """In-memory /proc, for tests and replays."""

    def __init__(self, files: dict[str, str], disk: dict[str, tuple[int, int]] | None = None,
                 cpus: int = 1) -> None:
        self.files = files
        self.disk = disk or {}
        self.cpus = cpus

    def read(self, path: str) -> str:
        return self.files.get(path, "")

    def disk_usage(self, path: str) -> tuple[int, int]:
        return self.disk.get(path, (0, 0))

    def cpu_count(self) -> int:
        return self.cpus


# -- parsers ------------------------------------------------------------------


def _cpu_totals(stat: str) -> tuple[float, float]:
    """Return (busy, total) jiffies from the aggregate 'cpu' line."""
    for line in stat.splitlines():
        if line.startswith("cpu "):
            parts = [float(p) for p in line.split()[1:]]
            idle = parts[3] + (parts[4] if len(parts) > 4 else 0.0)
            total = sum(parts)
            return (total - idle, total)
    return (0.0, 0.0)


def _meminfo(text: str) -> dict[str, float]:
    values: dict[str, float] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts:
            try:
                values[key.strip()] = float(parts[0])
            except ValueError:
                continue
    return values


def _net_totals(text: str) -> tuple[float, float, float]:
    """(rx_bytes, tx_bytes, errors) across all interfaces except loopback."""
    rx = tx = errors = 0.0
    for line in text.splitlines():
        if ":" not in line:
            continue
        name, _, rest = line.partition(":")
        if name.strip() == "lo":
            continue
        fields = rest.split()
        if len(fields) < 11:
            continue
        try:
            rx += float(fields[0])
            tx += float(fields[8])
            errors += float(fields[2]) + float(fields[3])
        except ValueError:
            continue
    return (rx, tx, errors)


def _loadavg(text: str) -> tuple[float, float, float]:
    parts = text.split()
    if len(parts) < 3:
        return (0.0, 0.0, 0.0)
    try:
        return (float(parts[0]), float(parts[1]), float(parts[2]))
    except ValueError:
        return (0.0, 0.0, 0.0)


def _uptime_hours(text: str) -> float:
    parts = text.split()
    try:
        return float(parts[0]) / 3600.0
    except (IndexError, ValueError):
        return 0.0


# -- collection ---------------------------------------------------------------


def collect_all(
    reader: Reader,
    *,
    mounts: tuple[str, ...] = ("/",),
    previous: dict[str, float] | None = None,
    interval: float = 1.0,
) -> tuple[dict[str, float], dict[str, float]]:
    """Collect one sample. Returns (metrics, snapshot-for-next-call)."""
    metrics: dict[str, float] = {}
    snapshot: dict[str, float] = {}

    # CPU: needs a delta between two /proc/stat reads.
    busy, total = _cpu_totals(reader.read("/proc/stat"))
    prev_busy = (previous or {}).get("cpu_busy", 0.0)
    prev_total = (previous or {}).get("cpu_total", 0.0)
    delta_total = total - prev_total
    if previous is not None and delta_total > 0:
        metrics["cpu_percent"] = max(0.0, min(100.0, 100.0 * (busy - prev_busy) / delta_total))
    snapshot["cpu_busy"] = busy
    snapshot["cpu_total"] = total

    # Memory
    mem = _meminfo(reader.read("/proc/meminfo"))
    mem_total = mem.get("MemTotal", 0.0)
    mem_available = mem.get("MemAvailable", mem.get("MemFree", 0.0))
    if mem_total > 0:
        used = mem_total - mem_available
        metrics["mem_percent"] = max(0.0, min(100.0, 100.0 * used / mem_total))
    swap_total = mem.get("SwapTotal", 0.0)
    if swap_total > 0:
        metrics["swap_percent"] = 100.0 * (swap_total - mem.get("SwapFree", 0.0)) / swap_total
    else:
        metrics["swap_percent"] = 0.0

    # Disk: worst mount wins.
    worst = 0.0
    for mount in mounts:
        total_b, used_b = reader.disk_usage(mount)
        if total_b > 0:
            worst = max(worst, 100.0 * used_b / total_b)
    metrics["disk_percent"] = worst

    # Load
    load1, _, _ = _loadavg(reader.read("/proc/loadavg"))
    cpus = max(1, reader.cpu_count())
    metrics["load1"] = load1
    metrics["load_per_core"] = load1 / cpus

    # Network: deltas in bytes → Mbit/s
    rx, tx, errors = _net_totals(reader.read("/proc/net/dev"))
    prev_rx = (previous or {}).get("net_rx", rx)
    prev_tx = (previous or {}).get("net_tx", tx)
    seconds = interval if interval > 0 else 1.0
    metrics["net_rx_mbps"] = max(0.0, (rx - prev_rx) * 8 / seconds / 1_000_000)
    metrics["net_tx_mbps"] = max(0.0, (tx - prev_tx) * 8 / seconds / 1_000_000)
    metrics["net_errors"] = errors
    snapshot["net_rx"] = rx
    snapshot["net_tx"] = tx

    metrics["uptime_hours"] = _uptime_hours(reader.read("/proc/uptime"))

    return (metrics, snapshot)


def unit_for(metric: str) -> str:
    return _UNITS.get(metric, "")
