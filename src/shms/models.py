"""Core model."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum

__all__ = ["HealthScore", "MetricState", "Sample", "State"]


class State(IntEnum):
    """Ordered so comparisons and aggregation work naturally."""

    OK = 0
    WARNING = 1
    CRITICAL = 2
    UNKNOWN = 3

    @property
    def label(self) -> str:
        return self.name

    @classmethod
    def parse(cls, value: object) -> State:
        if isinstance(value, State):
            return value
        text = str(value).strip().upper()
        try:
            return cls[text]
        except KeyError:
            return cls.UNKNOWN


@dataclass
class MetricState:
    """One metric's value, its state, and why."""

    name: str
    value: float
    unit: str
    state: State
    warn: float | None = None
    crit: float | None = None
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "value": round(self.value, 2),
            "unit": self.unit,
            "state": self.state.label,
            "warn": self.warn,
            "crit": self.crit,
            "reason": self.reason,
        }


@dataclass
class Sample:
    """A point-in-time reading from one host."""

    ts: float
    host: str
    metrics: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"ts": self.ts, "host": self.host, "metrics": self.metrics}


@dataclass
class HealthScore:
    """0-100, where every point is attributable to a component."""

    total: int
    components: dict[str, int] = field(default_factory=dict)

    @property
    def grade(self) -> str:
        if self.total >= 90:
            return "healthy"
        if self.total >= 70:
            return "degraded"
        if self.total >= 40:
            return "poor"
        return "critical"
