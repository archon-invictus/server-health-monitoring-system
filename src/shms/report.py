"""Reports: Markdown and JSON."""

from __future__ import annotations

import json
from typing import Any

from shms import __version__
from shms.models import HealthScore, MetricState, Sample, State

__all__ = ["render_markdown", "render_json", "render_text"]


def render_text(host: str, states: list[MetricState], score: HealthScore) -> str:
    lines = [f"host      : {host}", f"health    : {score.total}/100 ({score.grade})"]
    for state in states:
        lines.append(
            f"  [{state.state.label:<8}] {state.name:<16} {state.value:>10.2f}{state.unit:<6}"
            f" {state.reason}"
        )
    return "\n".join(lines)


def render_markdown(host: str, states: list[MetricState], score: HealthScore,
                    samples: list[Sample] | None = None) -> str:
    lines: list[str] = []
    add = lines.append

    add("# Server Health Report")
    add("")
    add(f"**Host:** `{host}`")
    add("")
    add(f"## Health: {score.total}/100 — {score.grade}")
    add("")
    add("| Component | Score |")
    add("|---|---|")
    for name, component in sorted(score.components.items(), key=lambda kv: kv[1]):
        add(f"| {name} | {component} |")
    add("")

    add("## Metrics")
    add("")
    add("| Metric | Value | State | Warning | Critical |")
    add("|---|---|---|---|---|")
    for state in states:
        add(
            f"| {state.name} | {state.value:.2f}{state.unit} | {state.state.label} | "
            f"{state.warn:g} | {state.crit:g} |"
        )
    add("")

    problems = [s for s in states if s.state is not State.OK]
    add("## Attention")
    add("")
    if not problems:
        add("All metrics are within their thresholds.")
    else:
        for state in problems:
            add(f"- **{state.name}** ({state.state.label}): {state.reason}")
    add("")

    if samples:
        add("## Recent history")
        add("")
        add("| Time | Health inputs |")
        add("|---|---|")
        for sample in samples[:10]:
            summary = ", ".join(
                f"{k}={v:.1f}" for k, v in list(sample.metrics.items())[:4]
            )
            add(f"| {sample.ts:.0f} | {summary} |")
        add("")

    add("---")
    add("")
    add(
        "States use hysteresis: a metric must fall clearly below a threshold before "
        "the alert clears, so a value hovering at the line does not flap."
    )
    add("")
    return "\n".join(lines)


def render_json(host: str, states: list[MetricState], score: HealthScore,
                samples: list[Sample] | None = None) -> str:
    payload: dict[str, Any] = {
        "tool": {"name": "shms", "version": __version__},
        "host": host,
        "health": {"score": score.total, "grade": score.grade, "components": score.components},
        "metrics": [state.to_dict() for state in states],
        "history": [sample.to_dict() for sample in (samples or [])],
    }
    return json.dumps(payload, indent=2)
