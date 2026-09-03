# RUNBOOK

Operating procedures. PLAN.md Phase 5.

**Execution ships disarmed.** Nothing here places a real order unless all three
arming gates pass, and arming is an operator action, never a code change.

---

## Every morning

```bash
python autologin.py check          # token must OUTLIVE today's session
python -m algoframework.cli.preflight
```

Preflight is the gate. It refuses rather than warns, and collects every failure
so you fix them in one pass rather than one at a time.

| Failure | What to do |
|---|---|
| `host timezone is IST` | The host clock is wrong. Fix the host — do not adjust the app. Cron and every log timestamp depend on it (F-096). |
| `access token outlives the session` | `python autologin.py renew` (or `set` if it is already dead). A 24 h token minted at 11:27 dies **mid-session**. |
| `NIFTY lot size` | The scrip master could not be read. Re-pull: `python -m algoframework.cli.dump scripmaster`. |
| `database migrations` | `connect()` migrates on open; a failure here means a migration is broken, not missing. |
| `config stamp` | The config changed. **This starts a new cohort** — confirm that is intended before running. |

---

## Start a paper session

```bash
python -m algoframework.cli.run_paper \
    --strategy example_momentum \
    --eod-flat 15:15 \
    --iterations 200 --interval 3
```

`--eod-flat` is **required and has no default**: three documents disagree about
the flatten time (15:15 / 15:25 / 15:35 — F-007). The session will not start on
a guess.

---

## Stop

| Situation | Action |
|---|---|
| Graceful | `Ctrl-C`. The session writes `ended_at` and prints its summary. |
| **Stop orders NOW, keep scanning** | `touch state/KILL` |
| Stop everything | Kill the process. Positions survive at the broker; restart reconciles. |

`state/KILL` is checked **every loop iteration**, not at startup. Scanning,
scoring and card persistence continue under it — a locked session is still
generating evidence, and losing that evidence is the one thing you cannot
recover.

Remove the file to resume ordering. Nothing else needs restarting.

---

## Arm (live money)

Three gates, all required, in three different places:

```bash
# 1. config
#    execution.armed: true        in config/framework.yaml
#    NOTE: this RE-STAMPS the config -> new cohort -> Gate-1 count resets
# 2. environment
export ALGOFRAMEWORK_EXECUTION_ARMED=1
# 3. CLI
python -m algoframework.cli.run_live --armed ...
```

Any two of the three run **paper**. There is no override, no `--force`, and no
single flag that arms.

**Arming is blocked while any `[KD-CONFIRM]` item is unresolved.**
`config/framework.yaml` currently lists six; `resolve_armed()` raises rather
than arming.

### Disarm

Remove any one gate. Reverting `execution.armed` in config is the one that also
restores the previous config stamp.

---

## Recover from a crash

```bash
python -m algoframework.cli.preflight
python -m algoframework.cli.run_paper ...      # reconciles on startup
```

Positions are rebuilt from **broker fills**, never from local notes about what
we intended. If reconciliation disagrees with the broker it **halts orders and
alerts** — that is not a warning to click through: one of the two is wrong
about what you own, and placing another order while that is true is how a hedge
becomes a naked position.

---

## End of day

The session flattens at `--eod-flat` and stops at 15:30. After that:

```bash
sqlite3 state/algoframework.db \
  "SELECT verdict, COUNT(*) FROM decisions WHERE session_id='<id>' GROUP BY verdict;"
```

Every card is persisted, including SKIP and SIT_OUT, including under every lock
state. `snapshots` + `decisions` together are the replay substrate — never drop
`snapshots` to save space; at these volumes it is a few GB a year and without it
the first six months of live decisions become unverifiable.

---

## When something looks wrong

1. **Do not restart first.** Check whether a card was still produced — if cards
   exist, scanning worked and the problem is on the order path.
2. `python autologin.py check` — the token is the most common cause.
3. Check `state/autologin.log` for a gap. A missing rotation is silent.
4. `python -m tools.phase_gate 5` — the gate names what is verified.

**The dangerous state is not "crashed".** A crash is loud. The dangerous state
is "running, producing plausible output, quietly wrong" — a feed that stopped
delivering while the socket stayed open. The heartbeat alerts within 60 s of
feed loss; if you have alerts, believe them.

---

## Known operational gaps

| Gap | Ref |
|---|---|
| Token rotation runs under cron, which is **not wake-safe on macOS** and has already killed a token. Use `autologin.py install-launchd`. | F-096 |
| The chain throttle is **per-process**; the rate limit is per-account. Two processes can jointly breach it. | F-089 |
| `session.holidays` is **empty**, so the holiday branch is inert. Preflight says so rather than implying coverage. | PLAN open item 3 |
| Static IP is not registered with Dhan. | PLAN open item 5 |
