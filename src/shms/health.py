"""Thresholds, hysteresis and the health score.

The reason this module exists: naive thresholding flaps. A metric hovering at 85%
against an 80% warning threshold generates an alert every sample, and within a day
everyone mutes the channel. **Hysteresis** fixes that — entering a state uses one
threshold, leaving it uses a lower one — so an alert fires once and clears once.

That is the differentiator, and it is measurable: the tests assert that a value
oscillating across the boundary produces exactly one transition.
"""

from __future__ import annotations

from shms.collect import unit_for
from shms.models import HealthScore, MetricState, State

__all__ = [
    "THRESHOLDS",
    "HYSTERESIS",
    "evaluate",
    "health_score",
    "raw_state",
    "apply_hysteresis",
]

# metric -> (warn, crit). Every metric here is "higher is worse".
THRESHOLDS: dict[str, tuple[float, float]] = {
    "cpu_percent": (80.0, 95.0),
    "mem_percent": (85.0, 95.0),
    "swap_percent": (50.0, 90.0),
    "disk_percent": (80.0, 90.0),
    "load_per_core": (1.5, 3.0),
    "net_errors": (100.0, 1000.0),
    "uptime_hours": (100_000.0, 200_000.0),
}

# How far below the entry threshold a value must fall to clear. Absolute, per
# metric, because 2 percentage points means something different for disk than
# for a load average.
HYSTERESIS: dict[str, float] = {
    "cpu_percent": 5.0,
    "mem_percent": 5.0,
    "swap_percent": 10.0,
    "disk_percent": 3.0,
    "load_per_core": 0.3,
    "net_errors": 20.0,
    "uptime_hours": 1000.0,
}

# Component weights for the score. Disk dominates because a full disk is an
# outage, not a slowdown.
_WEIGHTS: dict[str, float] = {
    "disk_percent": 0.35,
    "mem_percent": 0.25,
    "cpu_percent": 0.20,
    "load_per_core": 0.15,
    "swap_percent": 0.05,
}

# (free, danger): 100 points at or below `free`, 0 at or above `danger`.
# A linear 100-value curve is wrong — it scores a healthy server at 84 because
# 30% disk usage is normal, not a fault. Usage below `free` is simply fine.
_BANDS: dict[str, tuple[float, float]] = {
    "disk_percent": (40.0, 95.0),
    "mem_percent": (50.0, 95.0),
    "cpu_percent": (40.0, 95.0),
    "swap_percent": (20.0, 90.0),
    "load_per_core": (1.0, 4.0),
}


def raw_state(value: float, warn: float, crit: float) -> State:
    """The state a value would have with no history."""
    if value >= crit:
        return State.CRITICAL
    if value >= warn:
        return State.WARNING
    return State.OK


def apply_hysteresis(
    value: float, previous: State, warn: float, crit: float, margin: float
) -> State:
    """State given the previous state — the core anti-flap logic.

    Rising uses the raw thresholds. Falling requires clearing the threshold by
    ``margin``, so a value oscillating around 80% does not toggle every sample.
    """
    candidate = raw_state(value, warn, crit)

    # Only leave CRITICAL once it is meaningfully below the critical line.
    if previous is State.CRITICAL and candidate is not State.CRITICAL and value > crit - margin:
        return State.CRITICAL

    # Only clear to OK once it is meaningfully below the warning line.
    holding = previous in (State.CRITICAL, State.WARNING)
    if holding and candidate is State.OK and value > warn - margin:
        return State.WARNING

    return candidate


def evaluate(
    metrics: dict[str, float],
    previous: dict[str, State] | None = None,
    *,
    thresholds: dict[str, tuple[float, float]] | None = None,
    margins: dict[str, float] | None = None,
) -> list[MetricState]:
    """Evaluate every known metric against its thresholds."""
    limits = thresholds if thresholds is not None else THRESHOLDS
    hysteresis = margins if margins is not None else HYSTERESIS
    history = previous or {}

    results: list[MetricState] = []
    for name, (warn, crit) in limits.items():
        if name not in metrics:
            continue
        value = metrics[name]
        state = apply_hysteresis(
            value, history.get(name, State.OK), warn, crit, hysteresis.get(name, 0.0)
        )
        results.append(
            MetricState(
                name=name,
                value=value,
                unit=unit_for(name),
                state=state,
                warn=warn,
                crit=crit,
                reason=_reason(state, value, warn, crit),
            )
        )
    return results


def _reason(state: State, value: float, warn: float, crit: float) -> str:
    if state is State.CRITICAL:
        return f"{value:.1f} is at or above the critical threshold {crit:g}"
    if state is State.WARNING:
        return f"{value:.1f} is at or above the warning threshold {warn:g}"
    return f"{value:.1f} is within limits (warning at {warn:g})"


def health_score(metrics: dict[str, float]) -> HealthScore:
    """0-100, with every point attributable to a component."""
    components: dict[str, int] = {}
    weighted = 0.0
    used_weight = 0.0

    for name, weight in _WEIGHTS.items():
        if name not in metrics:
            continue
        component = _component(name, metrics[name])
        components[name] = component
        weighted += component * weight
        used_weight += weight

    total = round(weighted / used_weight) if used_weight else 100
    return HealthScore(total=max(0, min(100, total)), components=components)


def _component(name: str, value: float) -> int:
    """100 at or below the free band, 0 at or above danger, linear between."""
    free, danger = _BANDS.get(name, (50.0, 100.0))
    if value <= free:
        return 100
    if value >= danger:
        return 0
    return round(100 * (danger - value) / (danger - free))


def worst_state(states: list[MetricState]) -> State:
    if not states:
        return State.UNKNOWN
    if any(s.state is State.CRITICAL for s in states):
        return State.CRITICAL
    if any(s.state is State.WARNING for s in states):
        return State.WARNING
    return State.OK
