"""Collection, hysteresis and scoring."""

import pytest

from shms.collect import FixtureReader, collect_all, unit_for
from shms.health import (
    HYSTERESIS,
    THRESHOLDS,
    apply_hysteresis,
    evaluate,
    health_score,
    raw_state,
    worst_state,
)
from shms.models import State

STAT_A = "cpu  100 0 100 800 0 0 0 0 0 0\ncpu0 100 0 100 800 0 0 0 0 0 0\n"
STAT_B = "cpu  300 0 100 1000 0 0 0 0 0 0\ncpu0 300 0 100 1000 0 0 0 0 0 0\n"

MEM = """MemTotal:       16000000 kB
MemFree:         2000000 kB
MemAvailable:    4000000 kB
SwapTotal:       2000000 kB
SwapFree:        1000000 kB
"""

LOAD = "0.75 0.50 0.25 2/345 6789\n"
NET_A = "Inter-|   Receive\n"
NET_A += " face |bytes    packets errs drop fifo frame compressed multicast|bytes\n"
NET_A += "    lo: 1000 10 0 0 0 0 0 0 1000 10 0 0 0 0 0 0\n"
NET_A += "  eth0: 1000000 500 0 0 0 0 0 0 2000000 800 3 0 0 0 0 0\n"
NET_B = "Inter-|   Receive\n face |bytes\n"
NET_B += "    lo: 2000 20 0 0 0 0 0 0 2000 20 0 0 0 0 0 0\n"
NET_B += "  eth0: 2250000 600 0 0 0 0 0 0 2000000 900 5 0 0 0 0 0\n"
UPTIME = "7200.00 10000.00\n"


def _reader(stat=STAT_B, net=NET_B) -> FixtureReader:
    return FixtureReader(
        {
            "/proc/stat": stat,
            "/proc/meminfo": MEM,
            "/proc/loadavg": LOAD,
            "/proc/net/dev": net,
            "/proc/uptime": UPTIME,
        },
        disk={"/": (100, 75)},
        cpus=2,
    )


# --- collection --------------------------------------------------------------


def test_collects_expected_metrics():
    metrics, _ = collect_all(_reader(), interval=1.0)
    for name in ("mem_percent", "disk_percent", "load1", "load_per_core",
                 "net_rx_mbps", "net_tx_mbps", "net_errors", "uptime_hours"):
        assert name in metrics


def test_memory_percent_uses_available():
    metrics, _ = collect_all(_reader(), interval=1.0)
    # 16 GB total, 4 GB available → 75%
    assert metrics["mem_percent"] == pytest.approx(75.0)


def test_swap_percent():
    metrics, _ = collect_all(_reader(), interval=1.0)
    assert metrics["swap_percent"] == pytest.approx(50.0)


def test_disk_percent_from_mount():
    metrics, _ = collect_all(_reader(), interval=1.0)
    assert metrics["disk_percent"] == pytest.approx(75.0)


def test_load_per_core_divides_by_cpu_count():
    metrics, _ = collect_all(_reader(), interval=1.0)
    assert metrics["load1"] == pytest.approx(0.75)
    assert metrics["load_per_core"] == pytest.approx(0.375)


def test_uptime_hours():
    metrics, _ = collect_all(_reader(), interval=1.0)
    assert metrics["uptime_hours"] == pytest.approx(2.0)


def test_cpu_needs_a_previous_sample():
    metrics, snapshot = collect_all(_reader(STAT_A), previous=None)
    assert "cpu_percent" not in metrics
    assert snapshot["cpu_total"] > 0


def test_cpu_percent_from_delta():
    _, snapshot = collect_all(_reader(STAT_A), previous=None, interval=1.0)
    metrics, _ = collect_all(_reader(STAT_B), previous=snapshot, interval=1.0)
    # A: busy 200 total 1000; B: busy 400 total 1400 → delta busy 200 / 400
    assert metrics["cpu_percent"] == pytest.approx(50.0)


def test_network_rates_from_delta():
    _, snapshot = collect_all(_reader(net=NET_A), previous=None, interval=1.0)
    metrics, _ = collect_all(_reader(net=NET_B), previous=snapshot, interval=1.0)
    # 1_250_000 bytes delta over 1s → 10 Mbit/s
    assert metrics["net_rx_mbps"] == pytest.approx(10.0, rel=0.01)


def test_loopback_is_excluded_from_network():
    _, snapshot = collect_all(_reader(net=NET_A), previous=None, interval=1.0)
    assert snapshot["net_rx"] == pytest.approx(1_000_000)


def test_missing_proc_files_do_not_crash():
    metrics, _ = collect_all(FixtureReader({}), interval=1.0)
    # Missing data is omitted rather than reported as a healthy zero.
    assert "mem_percent" not in metrics
    assert metrics["disk_percent"] == 0.0


def test_unit_lookup():
    assert unit_for("cpu_percent") == "%"
    assert unit_for("uptime_hours") == "h"
    assert unit_for("unknown") == ""


# --- thresholds and hysteresis ----------------------------------------------


def test_raw_state_boundaries():
    assert raw_state(10, 80, 95) is State.OK
    assert raw_state(80, 80, 95) is State.WARNING
    assert raw_state(95, 80, 95) is State.CRITICAL


def test_hysteresis_prevents_flapping():
    """A value bouncing around 80% must not toggle every sample."""
    warn, crit, margin = 80.0, 95.0, 5.0
    state = State.OK
    transitions = 0

    for value in (81, 79, 82, 78, 83, 77, 84, 76):
        new = apply_hysteresis(value, state, warn, crit, margin)
        if new is not state:
            transitions += 1
        state = new

    # One entry into WARNING; it must not clear until below 75.
    assert transitions == 1
    assert state is State.WARNING


def test_hysteresis_clears_when_far_enough_below():
    assert apply_hysteresis(70, State.WARNING, 80, 95, 5) is State.OK


def test_hysteresis_holds_warning_just_below_threshold():
    assert apply_hysteresis(78, State.WARNING, 80, 95, 5) is State.WARNING


def test_hysteresis_holds_critical_until_well_below():
    assert apply_hysteresis(92, State.CRITICAL, 80, 95, 5) is State.CRITICAL
    assert apply_hysteresis(85, State.CRITICAL, 80, 95, 5) is State.WARNING


def test_evaluate_reports_every_thresholded_metric():
    metrics = {"cpu_percent": 10, "mem_percent": 20, "disk_percent": 95}
    states = {s.name: s.state for s in evaluate(metrics)}
    assert states["disk_percent"] is State.CRITICAL
    assert states["cpu_percent"] is State.OK


def test_evaluate_skips_missing_metrics():
    assert evaluate({"cpu_percent": 10})[0].name == "cpu_percent"


def test_evaluate_includes_reason():
    state = evaluate({"disk_percent": 85})[0]
    assert "warning threshold" in state.reason


def test_worst_state_aggregation():
    metrics = {"cpu_percent": 99, "mem_percent": 50}
    assert worst_state(evaluate(metrics)) is State.CRITICAL
    assert worst_state([]) is State.UNKNOWN


def test_thresholds_cover_hysteresis_metrics():
    assert set(THRESHOLDS) >= set(HYSTERESIS)


# --- scoring -----------------------------------------------------------------


def test_healthy_machine_scores_high():
    score = health_score({"cpu_percent": 5, "mem_percent": 20, "disk_percent": 30,
                          "load_per_core": 0.2, "swap_percent": 0})
    assert score.total >= 85
    assert score.grade == "healthy"


def test_full_disk_dominates_the_score():
    score = health_score({"cpu_percent": 5, "mem_percent": 20, "disk_percent": 100,
                          "load_per_core": 0.2, "swap_percent": 0})
    assert score.total < 70
    assert score.components["disk_percent"] == 0


def test_score_is_bounded():
    score = health_score({"cpu_percent": 100, "mem_percent": 100, "disk_percent": 100,
                          "load_per_core": 50, "swap_percent": 100})
    assert 0 <= score.total <= 100


def test_empty_metrics_score_100():
    assert health_score({}).total == 100
