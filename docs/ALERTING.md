# Alerting and hysteresis

## The flapping problem

A metric at 81% against an 80% warning threshold fires. The next sample is 79% — it clears. Then
81% again. That is **four alerts in four samples** for a disk that has not changed meaningfully.

Every monitoring system has this, and the usual response is to mute the channel. Once muted, the
monitoring is decoration.

## Hysteresis

Entering a state uses the threshold. Leaving it requires falling **clearly below** it.

| Metric | Enter WARNING | Leave WARNING | Enter CRITICAL | Leave CRITICAL |
|---|---|---|---|---|
| `cpu_percent` | 80 | below 75 | 95 | below 90 |
| `mem_percent` | 85 | below 80 | 95 | below 90 |
| `swap_percent` | 50 | below 40 | 90 | below 80 |
| `disk_percent` | 80 | below 77 | 90 | below 87 |
| `load_per_core` | 1.5 | below 1.2 | 3.0 | below 2.7 |
| `net_errors` | 100 | below 80 | 1000 | below 980 |

The margins are per metric and absolute, because two percentage points means something different
for disk than for a load average.

## Worked example

Disk usage sampled eight times:

```
81  79  82  78  83  77  84  76
```

| Sample | Value | Previous | State | Alert |
|---|---|---|---|---|
| 1 | 81 | OK | **WARNING** | yes — entered |
| 2 | 79 | WARNING | WARNING | no — 79 is not below 77 |
| 3 | 82 | WARNING | WARNING | no |
| 4 | 78 | WARNING | WARNING | no |
| 5 | 83 | WARNING | WARNING | no |
| 6 | 77 | WARNING | WARNING | no — 77 is not *below* 77 |
| 7 | 84 | WARNING | WARNING | no |
| 8 | 76 | WARNING | **OK** | yes — cleared |

**Two transitions, not eight.** That is what `test_hysteresis_prevents_flapping` asserts.

## Why the state is persisted

The previous state has to survive a restart. If it does not, the first sample after every restart
sees "previous = OK" and re-alerts on every currently-bad metric — exactly the flapping hysteresis
exists to prevent.

The `states` table in SQLite is therefore not a cache; it is part of the algorithm.

## Alert records

An alert is written only on a **transition**, never on a steady state:

```
2026-12-03 09:12:04  WARNING  disk_percent  disk_percent OK → WARNING
2026-12-03 11:47:31  OK       disk_percent  disk_percent WARNING → OK
```

Two rows for a two-hour incident. That is the shape you want in a notification channel.

## Tuning

| Symptom | Change |
|---|---|
| Alerts still too frequent | increase the margin for that metric in `HYSTERESIS` |
| Slow to notice a real problem | decrease the margin, or lower the `warn` threshold |
| A metric sits permanently at WARNING | the machine genuinely runs hot — raise the threshold rather than muting |
| Alert never clears | the metric is genuinely above `warn - margin`; check whether it is real |

Margins are a trade between responsiveness and noise, and the right value depends on the metric's
normal variance. A disk changes slowly and tolerates a 3-point margin; network errors are spiky and
need a wider one.
