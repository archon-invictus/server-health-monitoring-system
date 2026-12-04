# server-health-monitoring-system

**Server health monitoring with hysteresis-based alerting.**

```bash
pip install server-health-monitoring-system

shms collect --count 1     # take a sample
shms status                # what does this machine look like
shms serve                 # status page on http://127.0.0.1:8080
```

Zero dependencies. `/proc`, `sqlite3` and `http.server` are all standard library.

---

## The problem this solves

Naive thresholding flaps. A disk sitting at 81% against an 80% warning line generates an alert on
**every single sample**. Within a day someone mutes the channel, and the monitoring is now
decoration.

`shms` uses **hysteresis**: entering a state uses one threshold, leaving it uses a lower one.

```
enter WARNING at 80%      →  leave only below 75%
enter CRITICAL at 95%     →  leave only below 92%
```

A metric oscillating around the line produces **one** alert, not one per sample. The test suite
asserts exactly that: eight values bouncing between 76 and 84 yield a single transition.

That is the whole point of the project, and it is measurable rather than claimed.

---

## Real output

From this machine:

```
$ shms collect --count 1 --quiet && shms status

host      : cybronium
health    : 71/100 (degraded)
  [OK      ] cpu_percent           10.35%      10.4 is within limits (warning at 80)
  [OK      ] mem_percent           56.68%      56.7 is within limits (warning at 85)
  [OK      ] swap_percent           9.98%      10.0 is within limits (warning at 50)
  [OK      ] disk_percent          79.01%      79.0 is within limits (warning at 80)
  [OK      ] load_per_core          0.16       0.2 is within limits (warning at 1.5)
  [OK      ] net_errors             0.00       0.0 is within limits (warning at 100)
  [OK      ] uptime_hours         708.70h      708.7 is within limits (warning at 100000)
```

Everything is OK and the score is 71 — because disk is at 79%, one point from the warning line.
That is the score doing its job: it reflects headroom, not just current state.

---

## Metrics

| Metric | Source | Warning | Critical |
|---|---|---|---|
| `cpu_percent` | `/proc/stat` delta | 80 | 95 |
| `mem_percent` | `/proc/meminfo` (uses `MemAvailable`) | 85 | 95 |
| `swap_percent` | `/proc/meminfo` | 50 | 90 |
| `disk_percent` | `statvfs` on watched mounts | 80 | 90 |
| `load_per_core` | `/proc/loadavg` ÷ CPU count | 1.5 | 3.0 |
| `net_errors` | `/proc/net/dev` (errors + drops, no loopback) | 100 | 1000 |
| `uptime_hours` | `/proc/uptime` | 100000 | 200000 |

Rates (`cpu_percent`, network throughput) are deltas, so a sample needs a previous reading. The
collector primes itself and waits briefly before the first real sample — otherwise both reads land
in the same jiffy, the delta is zero, and CPU is silently missing. That bug is why the code sleeps.

---

## Health score

`0–100`, weighted, with every point attributable:

| Component | Weight | 100 points at or below | 0 points at or above |
|---|---|---|---|
| disk | 35% | 40% | 95% |
| memory | 25% | 50% | 95% |
| cpu | 20% | 40% | 95% |
| load/core | 15% | 1.0 | 4.0 |
| swap | 5% | 20% | 90% |

Linear between the two points. Disk dominates because a full disk is an outage, not a slowdown.

**Why not `100 − value`?** Because that scores a healthy server at 84 — it treats 30% disk usage
as a fault. Usage below the free band is simply fine. This was a real bug caught by a test.

| Grade | Score |
|---|---|
| healthy | 90+ |
| degraded | 70–89 |
| poor | 40–69 |
| critical | 0–39 |

---

## Commands

```bash
shms [--db shms.db] [--host-label NAME] [--mount PATH] <command>

collect [--interval 5] [--count N] [--quiet]   sample continuously (count 0 = forever)
check [--fail-on warning|critical]             one-shot, for cron or CI
status                                          current health
report [--format md,json] [--out DIR]           write a report
serve [--port 8080] [--bind ADDR]               status page + JSON API
alerts [--limit N]                              recent state transitions
```

### Cron

```bash
# every 5 minutes, alert on transitions
*/5 * * * * cd /srv/shms && shms collect --count 1 --quiet && shms check --fail-on critical
```

`check` exits `0` when healthy and `1` when a metric is at or above `--fail-on`, so it works as a
CI gate or a cron failure.

### API

| Route | Returns |
|---|---|
| `GET /` | status page |
| `GET /api/status` | health score, components, per-metric state |
| `GET /api/history?limit=N` | recent samples |

```json
{"host": "web01", "health": {"score": 71, "grade": "degraded", "components": {...}},
 "metrics": [{"name": "disk_percent", "value": 79.01, "state": "OK", "warn": 80, "crit": 90}],
 "worst": "OK"}
```

---

## Design notes

**States are persisted.** The hysteresis needs the previous state, and storing it means a restart
does not re-alert on everything that is already bad. Without that table, every restart would
replay the whole alert history.

**Collectors read through a `Reader` interface.** The test suite feeds real `/proc` content as
strings, so the parsers are exercised without depending on the machine running them — and a
regression in `/proc` parsing fails CI rather than production.

**Missing data is omitted, not zeroed.** If `/proc/meminfo` cannot be read, `mem_percent` is absent
rather than reported as a healthy `0.0`. A monitor that reports a fake zero is worse than one that
reports nothing.

**The status page polls its own API.** One source of truth, no server-side templating, and the page
keeps working if you open it after the last sample.

## Limitations

- **Single host, no agent.** It reads the local `/proc`. Remote hosts need an agent or a puller;
  neither exists yet.
- **Linux only.** There is no `/proc` on macOS or Windows.
- **No notification channels.** Alerts land in SQLite and the status page. Slack, email and PagerDuty
  are roadmap, not implemented.
- **Thresholds are static.** No seasonal baselining, so a machine that is legitimately at 80% all
  day will sit permanently at the warning line.
- **`disk_percent` covers only the mounts you pass.** Pass `--mount /var` too if it is a separate
  filesystem, or a full `/var` will be invisible.

## Roadmap

- [ ] Rolling-baseline thresholds (median + MAD) instead of fixed numbers
- [ ] Notification channels (webhook, Slack, email)
- [ ] Remote collection over SSH
- [ ] Prometheus `/metrics` exposition
- [ ] Per-process top-N when CPU or memory is high

## Development

```bash
python3 -m venv .venv
./.venv/bin/pip install -e ".[dev]"
./.venv/bin/pytest -q      # 49 tests, no network, no root
./.venv/bin/ruff check src tests
```

## License

MIT — see [LICENSE](LICENSE).
