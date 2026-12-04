"""Command line interface.

Exit codes:
  0  healthy (or no metric at or above --fail-on)
  1  a metric is at or above --fail-on
  2  usage error
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from shms import __version__
from shms.collect import ProcReader, collect_all
from shms.health import evaluate, health_score, worst_state
from shms.models import Sample, State
from shms.report import render_json, render_markdown, render_text
from shms.server import create_server
from shms.store import Store

DEFAULT_DB = "shms.db"
DEFAULT_MOUNTS = ("/",)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="shms",
        description="Server health monitoring with hysteresis-based alerting.",
    )
    parser.add_argument("--version", action="version", version=f"shms {__version__}")
    parser.add_argument("--db", default=DEFAULT_DB, help=f"state database (default: {DEFAULT_DB})")
    parser.add_argument("--host-label", default=None, help="host name recorded with samples")
    parser.add_argument(
        "--mount", action="append", default=[], help="filesystem to watch (repeatable)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    collect = sub.add_parser("collect", help="collect samples")
    collect.add_argument("--interval", type=float, default=5.0, help="seconds between samples")
    collect.add_argument("--count", type=int, default=1, help="number of samples (0 = forever)")
    collect.add_argument("--quiet", action="store_true")

    check = sub.add_parser("check", help="one-shot check, for cron or CI")
    check.add_argument(
        "--fail-on",
        choices=["warning", "critical"],
        default="critical",
        help="exit non-zero at or above this state (default: critical)",
    )

    sub.add_parser("status", help="print the current health")

    report = sub.add_parser("report", help="write a report")
    report.add_argument("--format", default="md", help="comma-separated: md,json")
    report.add_argument("--out", default="reports")

    serve = sub.add_parser("serve", help="start the status page and API")
    serve.add_argument("--port", type=int, default=8080)
    serve.add_argument("--bind", default="127.0.0.1")
    serve.add_argument("--verbose", action="store_true")

    alerts = sub.add_parser("alerts", help="list recent state transitions")
    alerts.add_argument("--limit", type=int, default=20)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    host = args.host_label or _hostname()
    mounts = tuple(args.mount) if args.mount else DEFAULT_MOUNTS
    store = Store(args.db)

    try:
        if args.command == "collect":
            return _collect(args, store, host, mounts)
        if args.command == "check":
            return _check(args, store, host, mounts)
        if args.command == "status":
            return _status(store, host)
        if args.command == "report":
            return _report(args, store, host)
        if args.command == "serve":
            return _serve(args, store, host)
        if args.command == "alerts":
            return _alerts(args, store, host)
    finally:
        if args.command != "serve":
            store.close()
    return 2


def _hostname() -> str:
    import socket

    return socket.gethostname() or "localhost"


def _collect_once(store: Store, reader: ProcReader, host: str, mounts: tuple[str, ...],
                  snapshot: dict[str, float], interval: float):
    metrics, snapshot = collect_all(
        reader, mounts=mounts, previous=snapshot or None, interval=interval
    )
    now = time.time()
    store.add_sample(Sample(ts=now, host=host, metrics=metrics))

    previous = store.get_states(host)
    states = evaluate(metrics, previous)

    for state in states:
        before = previous.get(state.name, State.OK)
        if state.state is before:
            continue
        store.add_alert(
            host,
            state.name,
            state.state,
            f"{state.name} {before.label} → {state.state.label}",
            state.reason,
            now=now,
        )

    store.set_states(host, {s.name: s.state for s in states}, now=now)
    return states, health_score(metrics), snapshot


def _collect(args, store: Store, host: str, mounts: tuple[str, ...]) -> int:
    reader = ProcReader()
    snapshot: dict[str, float] = {}
    remaining = args.count if args.count > 0 else None
    last = None

    # Prime the counters so the first CPU/network delta is meaningful. Without a
    # pause the two reads land in the same jiffy, the delta is zero, and
    # cpu_percent is silently omitted from the first sample.
    _, snapshot = collect_all(reader, mounts=mounts, previous=None, interval=args.interval)
    time.sleep(min(0.2, max(0.05, args.interval)))

    try:
        while remaining is None or remaining > 0:
            states, score, snapshot = _collect_once(
                store, reader, host, mounts, snapshot, args.interval
            )
            last = (states, score)
            if not args.quiet:
                print(
                    f"{datetime.now(UTC).strftime('%H:%M:%S')}  "
                    f"health {score.total:>3}/100  {worst_state(states).label}"
                )
            if remaining is not None:
                remaining -= 1
            if remaining is None or remaining > 0:
                time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nstopped", file=sys.stderr)

    if last:
        print(render_text(host, last[0], last[1]))
    return 0


def _check(args, store: Store, host: str, mounts: tuple[str, ...]) -> int:
    reader = ProcReader()
    _, snapshot = collect_all(reader, mounts=mounts, previous=None, interval=1.0)
    time.sleep(0.2)
    states, score, _ = _collect_once(store, reader, host, mounts, snapshot, 0.2)

    print(render_text(host, states, score))
    worst = worst_state(states)
    threshold = State.WARNING if args.fail_on == "warning" else State.CRITICAL
    return 1 if worst >= threshold else 0


def _status(store: Store, host: str) -> int:
    sample = store.latest_sample(host=host)
    if sample is None:
        print("no samples recorded yet; run `shms collect` first", file=sys.stderr)
        return 2
    states = evaluate(sample.metrics, store.get_states(host))
    print(render_text(host, states, health_score(sample.metrics)))
    return 0


def _report(args, store: Store, host: str) -> int:
    sample = store.latest_sample(host=host)
    if sample is None:
        print("no samples recorded yet; run `shms collect` first", file=sys.stderr)
        return 2

    states = evaluate(sample.metrics, store.get_states(host))
    score = health_score(sample.metrics)
    history = store.recent_samples(limit=20, host=host)

    formats = [f.strip().lower() for f in args.format.split(",") if f.strip()]
    unknown = [f for f in formats if f not in ("md", "json")]
    if unknown:
        print(f"unknown format(s): {', '.join(unknown)}", file=sys.stderr)
        return 2

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stem = f"health-{host}-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}"
    for name in formats:
        body = (
            render_markdown(host, states, score, history)
            if name == "md"
            else render_json(host, states, score, history)
        )
        path = out / f"{stem}.{name}"
        path.write_text(body, encoding="utf-8")
        print(f"report: {path}")
    return 0


def _serve(args, store: Store, host: str) -> int:
    server = create_server(store, host, args.bind, args.port, quiet=not args.verbose)
    bound_host, port = server.server_address[:2]
    print(f"status page on http://{bound_host}:{port}/  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        server.server_close()
        store.close()
    return 0


def _alerts(args, store: Store, host: str) -> int:
    rows = store.list_alerts(limit=args.limit, host=host)
    if not rows:
        print("no alerts recorded")
        return 0
    for row in rows:
        when = datetime.fromtimestamp(row["ts"], UTC).strftime("%Y-%m-%d %H:%M:%S")
        print(f"{when}  {row['state']:<8} {row['metric']:<16} {row['message']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
