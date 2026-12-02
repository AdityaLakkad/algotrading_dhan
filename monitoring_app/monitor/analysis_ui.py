"""The Analysis screen: pick a day, see the signals, the paper P&L, and whether the logs verify.
Reads files only (`analysis.py`); it never touches the live engine or the feed."""

from __future__ import annotations

from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

from monitor.analysis import DayData, cumulative, list_days, load_day, summarize, verify_day
from monitor.config import Settings

CE, PE, UP, DOWN, INK = "#16a34a", "#dc2626", "#16a34a", "#dc2626", "#64748b"
LOG_BASE = Settings.from_env().paper_log_dir  # the monitor's own paper logs: logs/streamlit/<YYYYMMDD>/
# What each dimension scores, from monitor/scoring.py. Band edges live in framework.yaml, so none are repeated here.
DIM_HELP = {
    "d1": ("IV change", "How much the leg's implied volatility moved versus its baseline. Rising IV scores up to +5; "
           "an IV crush scores 0 and is a hard skip."),
    "d2": ("OI build-up", "Reads price change against open-interest change. Long build-up (price and OI up) scores "
           "highest (up to +4); short covering is capped at 3; short build-up scores 0; long unwinding is −1 and a "
           "hard skip. Capped when the ask side dominates the book, and capped at 2 if price is falling (AT1)."),
    "d3": ("Liquidity", "Open interest and volume of the leg. Deep +3, good +2, ok +1. Illiquid scores 0 and stale OI "
           "with no volume scores −1; both are hard skips."),
    "d4": ("PCR agreement", "Does the put-call ratio support the side? CE wants PCR below 1, PE wants it above 1. "
           "Scores 1 if it agrees, else 0."),
    "d5": ("LTP change", "The leg's own premium change today, 0 to +3. A big rise only scores full marks on enough "
           "volume; on thin volume it is capped."),
    "d6": ("Delta band", "Whether |delta| sits in the preferred band for a buy: full band +2, half band +1, outside 0."),
    "d7": ("Max-pain / PCR", "Before the noon switch: distance of max pain from spot, scored for this side "
           "(+3 close and on the right side, down to −3 when max pain is on the wrong side or far). Falls back to 0 "
           "when the chain is thin or OI is too concentrated. After the switch: PCR bands for the side, +3 down to −1."),
    "d8": ("Regime + time", "A fixed score from the day's volatility regime (A, B or C) and the time of day. "
           "Regime B steps down through the session; regime C changes at noon; a late-session override scores −1."),
    "d9": ("Own candles", "The last two closed 5-minute candles of the leg: green-green with rising volume is best, "
           "red-red is a hard skip. Reduced after a run of red candles, and capped on low volume velocity or near "
           "expiry. Uses a spot proxy if fewer than two candles exist."),
    "d10": ("Greeks", "Sum of three ±1 parts: vega (IV change is supportive), theta (days to expiry and time of "
            "day) and gamma (strike close to spot). Vega and theta both hostile is a hard skip."),
    "d11": ("Spot momentum", "Index move in the side's direction. A breakout of the day's high (CE) or low (PE) with "
            "enough move scores +2; with-trend +1; flat 0; against −1; strongly against −2."),
    "d12": ("VRP", "Volatility risk premium: India VIX minus 30-day historical volatility. Cheap options score up to "
            "+2; expensive options −1. Neutral 0 when either input is missing."),
    "raw": ("Raw total", "Sum of the 12 dimension scores before any discount."),
    "cluster_disc": ("Cluster discount", "A penalty (shown negative) applied when the dimensions in a group "
                     "(volatility, flow, momentum) are all at their maximum score, so one idea is not counted "
                     "several times."),
    "adj": ("Adjusted score", "Raw total plus the cluster discount. This is the number the tiers, the verdict and the "
            "CE/PE spread rule use."),
}
ICON = {"PASS": "✅", "FAIL": "❌", "WARN": "⚠️", "SKIP": "➖"}


@st.cache_data(ttl=10, show_spinner=False)
def _days(base: str) -> list[str]:
    return list_days(Path(base))


@st.cache_data(ttl=10, show_spinner=False)
def _load(base: str, day: str) -> DayData:
    return load_day(Path(base), day)


def _money(v: float | None) -> str:
    return "—" if v is None else f"₹{v:,.0f}"


def _dt(df: pd.DataFrame, col: str) -> pd.DataFrame:
    df[col] = pd.to_datetime(df[col], errors="coerce")
    return df


def analysis_page() -> None:
    st.title("Analysis")
    st.caption("Historical view of the paper logs: what the signals said, what the paper book made, and whether the "
               "files agree with each other and with the ladder rule. Read-only; nothing here trades.")
    s = Settings.from_env()
    base = LOG_BASE
    days = _days(str(base))
    if not days:
        st.info(f"No logs under {base}.")
        return
    st.caption(f"Source: {base}/<YYYYMMDD>/")
    day = st.selectbox("Day", days, format_func=lambda d: f"{d[:4]}-{d[4:6]}-{d[6:]}")
    d = _load(str(base), day)
    sm = summarize(d)
    if d.unreadable_rows:
        st.warning(f"{d.unreadable_rows} row(s) in this day's files are not log rows (no valid timestamp) and were ignored.")

    m = st.columns(6)
    m[0].metric("Paper P&L", _money(sm["pnl"]))
    m[1].metric("Trades", f"{sm['trades']}", f"{sm['wins']}W / {sm['losses']}L", delta_color="off")
    m[2].metric("Avg max upside", _money(sm["avg_max_upside"]))
    m[3].metric("Avg max drawdown", _money(sm["avg_max_drawdown"]))
    m[4].metric("Worst drawdown", _money(sm["worst_drawdown"]))
    m[5].metric("ENTER scans", f"{sm['enter_scans']} / {sm['scans']}")

    t_sig, t_trades, t_days, t_verify, t_files = st.tabs(["Signals", "Trades & P&L", "Cumulative", "Verify", "Files"])
    with t_sig:
        _signals_tab(d)
    with t_trades:
        _trades_tab(d)
    with t_days:
        _days_tab(str(base), days)
    with t_verify:
        _verify_tab(d, s)
    with t_files:
        for kind, p in d.paths.items():
            st.code(f"{kind:<11} {p}", language=None)
            if kind != "run":
                st.download_button(f"Download {p.name}", p.read_bytes(), file_name=p.name, key=f"dl-{kind}")


def _signals_tab(d: DayData) -> None:
    if not d.signals:
        st.info("No signals file for this day.")
        return
    df = _dt(pd.DataFrame(d.signals), "ts_ist")
    if "decision" in df:
        df["decision"] = df["decision"].replace("SIT-OUT", "SKIP")  # files written before 2026-11-13
    for c in ("ce_adj", "pe_adj", "adj", "spot"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    long = df.melt("ts_ist", ["ce_adj", "pe_adj"], "side", "score").replace({"ce_adj": "CE", "pe_adj": "PE"})
    lines = alt.Chart(long).mark_line(strokeWidth=2, point=alt.OverlayMarkDef(size=30)).encode(
        x=alt.X("ts_ist:T", title=None), y=alt.Y("score:Q", title="adjusted score"),
        color=alt.Color("side:N", scale=alt.Scale(domain=["CE", "PE"], range=[CE, PE]), legend=alt.Legend(title=None)),
        tooltip=[alt.Tooltip("ts_ist:T", format="%H:%M"), "side", "score"],
    )
    enters = df[df["verdict"] == "ENTER"]
    marks = alt.Chart(enters).mark_rule(strokeDash=[4, 3], color=INK).encode(x="ts_ist:T")
    st.markdown("**CE and PE score per 5-minute scan** (dashed line = ENTER)")
    st.altair_chart((lines + marks).properties(height=260), width="stretch")

    ev = _dt(pd.DataFrame(d.events), "ts_ist") if d.events else pd.DataFrame()
    spot = alt.Chart(df).mark_line(strokeWidth=2, color=INK).encode(
        x=alt.X("ts_ist:T", title=None), y=alt.Y("spot:Q", scale=alt.Scale(zero=False), title="NIFTY spot"),
        tooltip=[alt.Tooltip("ts_ist:T", format="%H:%M"), "spot"])
    layers = spot
    if not ev.empty:
        marks_ev = ev[ev["event"].isin(["ENTRY", "ADD", "TARGET", "STOP", "EOD"])].assign(
            slot=lambda x: x["ts_ist"].dt.floor("5min"))
        spots = df.assign(slot=df["ts_ist"].dt.floor("5min"))[["slot", "spot"]].drop_duplicates("slot")
        pts = marks_ev.merge(spots, on="slot", how="left")
        shape = alt.Shape("event:N", scale=alt.Scale(domain=["ENTRY", "ADD", "TARGET", "STOP", "EOD"],
                                                     range=["triangle-up", "diamond", "circle", "cross", "square"]))
        layers = spot + alt.Chart(pts).mark_point(size=90, filled=True, color="#2563eb").encode(
            x="ts_ist:T", y="spot:Q", shape=shape, tooltip=["ts_ist", "event", "side", "strike", "price", "pnl_rupees"])
    st.markdown("**Spot with ladder events**")
    st.altair_chart(layers.properties(height=220), width="stretch")

    st.markdown("**Scans**")
    f1, f2 = st.columns([2, 1])
    verdicts = sorted(df["verdict"].dropna().unique())
    pick = f1.multiselect("Verdict", verdicts, default=verdicts)
    only_chg = f2.checkbox("Only verdict changes")
    view = df[df["verdict"].isin(pick)]
    if only_chg:
        view = view[view["verdict"] != view["verdict"].shift()]
    cols = ["ts_ist", "spot", "chosen_side", "tier", "ce_adj", "pe_adj", "verdict", "decision", "anti_traps", "reasons"]
    st.dataframe(view[[c for c in cols if c in view]], hide_index=True, width="stretch", height=320)

    if not view.empty:
        i = st.selectbox("Drill into a scan", view.index, format_func=lambda i: f"{df.at[i, 'ts_ist']:%H:%M} {df.at[i, 'verdict']}")
        both = pd.DataFrame(d.both_sides)
        if not both.empty:
            both = _dt(both, "ts_ist")
            row = both[both["ts_ist"] == df.at[i, "ts_ist"]]
            if not row.empty:
                r = row.iloc[0]
                keys = [f"d{k}" for k in range(1, 13)] + ["raw", "cluster_disc", "adj"]
                dims = pd.DataFrame({"dimension": keys,
                                     "name": [DIM_HELP[k][0] for k in keys],
                                     "CE": [r.get(f"ce_d{k}") for k in range(1, 13)] + [r.get(f"ce_{c}") for c in ("raw", "cluster_disc", "adj")],
                                     "PE": [r.get(f"pe_d{k}") for k in range(1, 13)] + [r.get(f"pe_{c}") for c in ("raw", "cluster_disc", "adj")],
                                     "what it measures": [DIM_HELP[k][1] for k in keys]})
                st.dataframe(dims, hide_index=True, width="stretch", column_config={
                    "what it measures": st.column_config.TextColumn(width="large")})
                st.caption(f"spread {r.get('spread')} · spread rule fired {r.get('spread_rule_fired')} · "
                           f"trade strike {r.get('trade_strike') or '—'} @ {r.get('trade_entry') or '—'}")


def _trades_tab(d: DayData) -> None:
    if not d.trade_rows:
        st.info("No trades on this day.")
        return
    df = pd.DataFrame(d.trade_rows)
    show = df.rename(columns={"pnl": "pnl ₹", "max_upside": "max upside ₹", "max_drawdown": "max drawdown ₹"})
    st.dataframe(show.drop(columns=["day"]), hide_index=True, width="stretch")
    if df["max_upside"].isna().all():
        st.caption("This day has no per-trade file, so max upside / drawdown are unknown (not zero).")
    closed = df[df["pnl"].notna()].copy()
    if closed.empty:
        return
    closed["cum"] = closed["pnl"].cumsum()
    closed["trade"] = closed["no"].astype(str)
    st.markdown("**Each trade: worst point to best point, with the booked P&L (●)**")
    rng = closed.dropna(subset=["max_upside", "max_drawdown"])
    if not rng.empty:
        base = alt.Chart(rng).encode(y=alt.Y("trade:N", title="trade #", sort=None))
        bar = base.mark_bar(height=6, color=INK, opacity=0.45).encode(
            x=alt.X("max_drawdown:Q", title="₹"), x2="max_upside:Q")
        dot = base.mark_point(size=90, filled=True).encode(
            x="pnl:Q", color=alt.condition("datum.pnl >= 0", alt.value(UP), alt.value(DOWN)),
            tooltip=["trade", "side", "exit_event", "pnl", "max_upside", "max_drawdown"])
        zero = alt.Chart(pd.DataFrame({"z": [0]})).mark_rule(color=INK).encode(x="z:Q")
        st.altair_chart((bar + dot + zero).properties(height=max(120, 34 * len(rng))), width="stretch")
    st.markdown("**Cumulative paper P&L**")
    st.altair_chart(alt.Chart(closed).mark_line(strokeWidth=2, point=True, color="#2563eb").encode(
        x=alt.X("exit_ts:T", title=None), y=alt.Y("cum:Q", title="₹"),
        tooltip=["trade", alt.Tooltip("exit_ts:T", format="%H:%M:%S"), "pnl", "cum"]).properties(height=200),
        width="stretch")


def _days_tab(base: str, days: list[str]) -> None:
    st.caption("Days are pooled for reading only. If the strategy parameters changed between days they are "
               "different cohorts and their totals must not be compared (GUARDRAILS I8).")
    ds = sorted(pd.to_datetime(days, format="%Y%m%d").date)
    first, last = ds[0], ds[-1]
    preset = st.radio("Range", ["Max history", "Last 5 days", "Last 10 days", "Last 20 days", "Custom"],
                      horizontal=True)
    n = {"Last 5 days": 5, "Last 10 days": 10, "Last 20 days": 20}.get(preset)
    lo, hi = (ds[-n] if n and len(ds) >= n else first), last
    if preset == "Custom":
        picked = st.date_input("Dates", (first, last), min_value=first, max_value=last)
        if len(picked) != 2:
            st.info("Pick an end date.")
            return
        lo, hi = picked
    chosen = [x for x, dt in zip(sorted(days), sorted(ds), strict=True) if lo <= dt <= hi]
    loaded = [_load(base, x) for x in chosen]
    c = cumulative(loaded)
    st.caption(f"{lo:%d %b %Y} → {hi:%d %b %Y} · {c['days']} log day(s), {c['trading_days']} with closed trades")
    if not c["trades"]:
        st.info("No closed trades in this range.")
        return

    def pf(v: float | None) -> str:
        return "—" if v is None else f"{v:g}"

    m = st.columns(6)
    m[0].metric("Cumulative P&L", _money(c["pnl"]))
    m[1].metric("Win rate", f"{c['win_rate']}%", f"{c['wins']}W / {c['losses']}L / {c['flat']}F", delta_color="off")
    m[2].metric("Trades", c["trades"])
    m[3].metric("Profit factor", pf(c["profit_factor"]))
    m[4].metric("Avg win / avg loss", f"{_money(c['avg_win'])} / {_money(c['avg_loss'])}")
    m[5].metric("Max equity drawdown", _money(c["max_equity_drawdown"]))
    m = st.columns(6)
    m[0].metric("Avg P&L / trade", _money(c["avg_pnl"]))
    m[1].metric("Best / worst trade", f"{_money(c['best_trade'])} / {_money(c['worst_trade'])}")
    m[2].metric("Winning / losing days", f"{c['winning_days']} / {c['losing_days']}")
    m[3].metric("Best / worst day", f"{_money(c['best_day'])} / {_money(c['worst_day'])}")
    m[4].metric("Avg max upside / trade", _money(c["avg_max_upside"]))
    m[5].metric("Avg max drawdown / trade", _money(c["avg_max_drawdown"]))
    if c["with_excursions"] < c["trades"]:
        st.caption(f"Max upside / drawdown averages use the {c['with_excursions']} of {c['trades']} trades that "
                   "recorded them; earlier trades are unknown, not zero.")
    st.caption("Exits: " + " · ".join(f"{k} {v}" for k, v in sorted(c["by_exit"].items())) +
               " · max equity drawdown = worst peak-to-trough of the trade-by-trade P&L curve.")

    rows = [summarize(d) for d in loaded]
    df = pd.DataFrame(rows).sort_values("day")
    df["date"] = pd.to_datetime(df["day"])
    done = df[df["pnl"].notna()].copy()
    done["cum"] = done["pnl"].cumsum()
    bars = alt.Chart(done).mark_bar(cornerRadiusEnd=3).encode(
        x=alt.X("date:T", title=None), y=alt.Y("pnl:Q", title="₹ per day"),
        color=alt.condition("datum.pnl >= 0", alt.value(UP), alt.value(DOWN)),
        tooltip=["day", "pnl", "trades", "wins", "losses"])
    line = alt.Chart(done).mark_line(strokeWidth=2, point=True, color="#2563eb").encode(
        x="date:T", y=alt.Y("cum:Q", title="cumulative ₹"), tooltip=["day", "cum"])
    st.markdown("**Daily P&L (bars) and cumulative (line)**")
    st.altair_chart(alt.layer(bars, line).resolve_scale(y="shared").properties(height=240), width="stretch")
    cols = ["day", "scans", "enter_scans", "trades", "wins", "losses", "pnl", "best", "worst",
            "avg_max_upside", "avg_max_drawdown", "worst_drawdown", "refused"]
    st.dataframe(df[cols].sort_values("day", ascending=False), hide_index=True, width="stretch")


def _verify_tab(d: DayData, s: Settings) -> None:
    st.caption("Cross-checks between the signal, both-sides, ladder and per-trade files, and against the ladder rule "
               f"(target +{s.paper_target_pts:g}, stop −{s.paper_stop_pts:g}, {s.paper_max_adds} averages, last entry "
               f"{s.paper_last_entry:%H:%M}). Days run under a different rule will fail the level checks — that is the point.")
    checks = verify_day(d, target_pts=s.paper_target_pts, stop_pts=s.paper_stop_pts,
                        max_adds=s.paper_max_adds, last_entry=s.paper_last_entry)
    bad = sum(c.status == "FAIL" for c in checks)
    warn = sum(c.status == "WARN" for c in checks)
    (st.error if bad else st.warning if warn else st.success)(
        f"{bad} failed · {warn} warnings · {sum(c.status == 'PASS' for c in checks)} passed")
    st.dataframe(pd.DataFrame([{"": ICON[c.status], "check": c.name, "status": c.status, "detail": c.detail} for c in checks]),
                 hide_index=True, width="stretch")
