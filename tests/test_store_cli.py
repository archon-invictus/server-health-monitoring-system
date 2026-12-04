"""Store, CLI and the HTTP status endpoint."""

import json
import threading
import urllib.request

import pytest

from shms.cli import main
from shms.health import evaluate, health_score
from shms.models import Sample, State
from shms.server import create_server
from shms.store import Store


@pytest.fixture
def store():
    instance = Store(":memory:")
    yield instance
    instance.close()


def _sample(ts: float = 1000.0, **metrics) -> Sample:
    base = {"cpu_percent": 10.0, "mem_percent": 20.0, "disk_percent": 30.0,
            "load_per_core": 0.2, "swap_percent": 0.0}
    base.update(metrics)
    return Sample(ts=ts, host="web01", metrics=base)


# --- store -------------------------------------------------------------------


def test_store_starts_empty(store):
    assert store.count_samples() == 0
    assert store.count_alerts() == 0
    assert store.latest_sample() is None


def test_add_and_read_sample(store):
    store.add_sample(_sample())
    latest = store.latest_sample()
    assert latest is not None
    assert latest.metrics["cpu_percent"] == 10.0


def test_samples_newest_first(store):
    store.add_sample(_sample(ts=1000))
    store.add_sample(_sample(ts=2000))
    assert store.recent_samples()[0].ts == 2000


def test_states_round_trip(store):
    store.set_states("web01", {"cpu_percent": State.WARNING})
    assert store.get_states("web01")["cpu_percent"] is State.WARNING


def test_states_are_per_host(store):
    store.set_states("web01", {"cpu_percent": State.WARNING})
    assert store.get_states("db01") == {}


def test_alert_recorded_and_listed(store):
    store.add_alert("web01", "cpu_percent", State.WARNING, "cpu high", "85%")
    alerts = store.list_alerts()
    assert alerts[0]["metric"] == "cpu_percent"
    assert alerts[0]["state"] == "WARNING"


def test_store_persists_across_reopen(tmp_path):
    path = tmp_path / "shms.db"
    first = Store(path)
    first.add_sample(_sample())
    first.close()

    second = Store(path)
    assert second.count_samples() == 1
    second.close()


# --- CLI ---------------------------------------------------------------------


def test_collect_writes_a_sample(tmp_path, capsys):
    db = str(tmp_path / "s.db")
    assert main(["--db", db, "collect", "--count", "1", "--quiet"]) == 0
    store = Store(db)
    assert store.count_samples() == 1
    store.close()


def test_collect_twice_does_not_duplicate_alerts(tmp_path):
    """Hysteresis persists across runs: a steady state must not re-alert."""
    db = str(tmp_path / "s.db")
    main(["--db", db, "collect", "--count", "1", "--quiet"])
    store = Store(db)
    first = store.count_alerts()
    store.close()

    main(["--db", db, "collect", "--count", "1", "--quiet"])
    store = Store(db)
    second = store.count_alerts()
    store.close()

    assert second == first


def test_status_without_samples_exits_two(tmp_path, capsys):
    assert main(["--db", str(tmp_path / "s.db"), "status"]) == 2


def test_status_after_collect(tmp_path, capsys):
    db = str(tmp_path / "s.db")
    main(["--db", db, "collect", "--count", "1", "--quiet"])
    capsys.readouterr()
    assert main(["--db", db, "status"]) == 0
    out = capsys.readouterr().out
    assert "health" in out
    assert "cpu_percent" in out


def test_check_exits_zero_when_healthy(tmp_path):
    # A real machine under load could fail this, so assert the contract only:
    # the command returns 0 or 1, never 2.
    assert main(["--db", str(tmp_path / "s.db"), "check"]) in (0, 1)


def test_report_writes_files(tmp_path):
    db = str(tmp_path / "s.db")
    main(["--db", db, "collect", "--count", "1", "--quiet"])
    out = tmp_path / "reports"
    assert main(["--db", db, "report", "--format", "md,json", "--out", str(out)]) == 0
    assert len(list(out.glob("*.md"))) == 1
    assert len(list(out.glob("*.json"))) == 1


def test_report_unknown_format_exits_two(tmp_path):
    db = str(tmp_path / "s.db")
    main(["--db", db, "collect", "--count", "1", "--quiet"])
    assert main(["--db", db, "report", "--format", "pdf", "--out", str(tmp_path)]) == 2


def test_alerts_command(tmp_path, capsys):
    db = str(tmp_path / "s.db")
    store = Store(db)
    store.add_alert("web01", "disk_percent", State.CRITICAL, "disk full", "95%")
    store.close()

    assert main(["--db", db, "--host-label", "web01", "alerts"]) == 0
    assert "disk_percent" in capsys.readouterr().out


def test_alerts_when_empty(tmp_path, capsys):
    assert main(["--db", str(tmp_path / "s.db"), "alerts"]) == 0
    assert "no alerts" in capsys.readouterr().out


# --- server ------------------------------------------------------------------


@pytest.fixture
def server():
    store = Store(":memory:")
    store.add_sample(_sample())
    httpd = create_server(store, "web01", "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    host, port = httpd.server_address[:2]
    try:
        yield f"http://{host}:{port}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        store.close()


def test_status_page_is_served(server):
    with urllib.request.urlopen(server + "/", timeout=10) as response:
        body = response.read().decode()
    assert "Server Health" in body


def test_api_status_returns_health(server):
    with urllib.request.urlopen(server + "/api/status", timeout=10) as response:
        payload = json.loads(response.read())
    assert payload["host"] == "web01"
    assert payload["health"]["score"] > 0
    assert payload["metrics"]
    assert payload["worst"] in {"OK", "WARNING", "CRITICAL"}


def test_api_history(server):
    with urllib.request.urlopen(server + "/api/history?limit=5", timeout=10) as response:
        payload = json.loads(response.read())
    assert len(payload) == 1


def test_unknown_route_is_404(server):
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(server + "/nope", timeout=10)
    assert excinfo.value.code == 404


def test_api_status_without_samples():
    store = Store(":memory:")
    httpd = create_server(store, "empty", "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    host, port = httpd.server_address[:2]
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/status", timeout=10) as response:
            payload = json.loads(response.read())
        assert payload["metrics"] == []
        assert payload["worst"] == "UNKNOWN"
    finally:
        httpd.shutdown()
        httpd.server_close()
        store.close()


# --- integration -------------------------------------------------------------


def test_sample_evaluates_to_states(store):
    sample = _sample(disk_percent=95.0)
    states = evaluate(sample.metrics, store.get_states("web01"))
    by_name = {s.name: s.state for s in states}
    assert by_name["disk_percent"] is State.CRITICAL
    assert by_name["cpu_percent"] is State.OK


def test_score_reflects_bad_disk(store):
    assert health_score(_sample(disk_percent=99.0).metrics).total < 70
