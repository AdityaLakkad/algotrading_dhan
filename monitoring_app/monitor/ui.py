"""Shared UI for both screens. Imported by the page scripts in `views/`."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import altair as alt
import pandas as pd
import streamlit as st

from monitor import charts
from monitor.config import ConfigError, Settings
from monitor.dhan import IST
from monitor.engine import Engine, market_open, shared
from monitor.scoring import DIM_LABELS, DIMS
from monitor.store import db_path, read_history

DC = charts.DECISION_COLORS


@st.cache_resource(show_spinner="Connecting to Dhan…")
def get_engine() -> Engine:
    if Settings.from_env().mode == "split":  # F-122: the data service runs in its own process
        from monitor.remote import RemoteEngine

        return RemoteEngine()  # type: ignore[return-value]  # same read surface as Engine
    return shared()


SPLIT = Settings.from_env().mode == "split"


def theme() -> str:
    try:
        return "dark" if st.context.theme.type == "dark" else "light"
    except AttributeError:
        return "light"


def age(iso: str | None) -> str:
    if not iso:
        return "—"
    s = (datetime.now(IST) - datetime.fromisoformat(iso)).total_seconds()
    return f"{s:.0f}s ago" if s < 120 else f"{s / 60:.0f}m ago"


def fmt(v: Any, nd: int = 2) -> str:
    if v is None or v == "":
        return "—"
    if isinstance(v, float):
        return f"{v:,.{nd}f}"
    if isinstance(v, int):
        return f"{v:,}"
    return str(v)


def badge(text: str, color: str) -> str:
    return (f'<span style="background:{color}1f;color:{color};border:1px solid {color}55;'
            f'border-radius:6px;padding:2px 8px;margin:0 6px 6px 0;display:inline-block;'
            f'font-size:0.82rem;font-weight:600">{text}</span>')


try:
    engine = get_engine()
except ConfigError as exc:
    st.error(f"Monitor cannot start: {exc}")
    st.stop()

MAX = engine.cfg["dims"]["dim_max"]


# ---------------------------------------------------------------------------
# Screen 1 -- live
# ---------------------------------------------------------------------------


def status_strip() -> None:
    s = engine.status
    now = datetime.now(IST)
    feed_ok = s.get("feed_connected")
    parts = [
        badge("● FEED LIVE" if feed_ok else "○ FEED DOWN", "#16a34a" if feed_ok else "#dc2626"),
        badge("MARKET OPEN" if market_open(now) else "MARKET CLOSED", "#2563eb" if market_open(now) else "#64748b"),
        badge(f"{engine.ticks_per_sec():.1f} ticks/s", "#64748b"),
        badge(f"last tick {age(s.get('last_tick_at'))}", "#64748b"),
        badge(f"chain {age(s.get('last_chain_at'))}", "#64748b"),
        badge(f"candles {age(s.get('last_candles_at'))}", "#64748b"),
        badge(f"eval {fmt(s.get('eval_ms'))} ms", "#64748b"),
        badge(f"{s.get('subscribed', 0)} instruments", "#64748b"),
    ]
    if SPLIT:
        hub_ok = engine.hub_connected  # type: ignore[attr-defined]
        parts.append(badge("● DATA SERVICE" if hub_ok else "○ DATA SERVICE DOWN", "#16a34a" if hub_ok else "#dc2626"))
        for name in ("ladder", "hold"):
            ok = engine.executor_connected(name)  # type: ignore[attr-defined]
            parts.append(badge(f"{'●' if ok else '○'} {name} executor", "#16a34a" if ok else "#dc2626"))
    b = engine.baseline
    if b is None:
        parts.append(badge("BASELINE PENDING (captured from 09:15)", "#d97706"))
    else:
        parts.append(badge(f"baseline {b.captured_at:%H:%M:%S}" + (" LATE" if b.base_late else ""),
                           "#d97706" if b.base_late else "#16a34a"))
    st.markdown("".join(parts), unsafe_allow_html=True)
    errs = {k: v for k, v in s.get("errors", {}).items() if v}
    if s.get("feed_error") and not feed_ok:
        errs["feed"] = s["feed_error"]
    if errs:
        with st.expander(f"⚠ {len(errs)} data issue(s)", expanded=not engine.latest):
            for k, v in errs.items():
                st.caption(f"**{k}** — {v}")
    if b is not None and b.base_late:
        st.caption("Baseline captured after 09:30 — D1 (IV change) is measured from that moment, not the open, "
                   "so scores can differ from the paper runner's. Set MONITOR_BASELINE_SOURCE=framework to reuse its baseline.")


def verdict_hero(row: dict[str, Any], card: dict[str, Any]) -> None:
    d = row["decision"]
    color = DC.get(d, "#64748b")
    side = row.get("chosen") or "—"
    adj = row.get(f"{side.lower()}_adj") if side in ("CE", "PE") else None
    sub = " · ".join(x for x in [
        f"side {side}", f"adj {fmt(adj)}", f"tier {row.get('tier') or '—'}",
        f"lots {row['lots']}", f"regime {row.get('regime') or '—'}",
        "spread rule fired" if row.get("spread_rule_fired") else "",
    ] if x)
    reasons = card.get("reasons") or []
    items = "".join(f"<li>{r}</li>" for r in reasons) or "<li>no blocking reasons</li>"
    st.markdown(
        f"""<div style="border-left:8px solid {color};background:{color}14;border-radius:10px;padding:14px 18px;margin:6px 0 10px">
        <div style="font-size:0.8rem;opacity:.7">VERDICT · {row['time']} IST</div>
        <div style="font-size:2.3rem;font-weight:800;color:{color};line-height:1.1">{d} {side if side != '—' else ''}</div>
        <div style="font-size:0.95rem;margin-top:4px">{sub}</div>
        <ul style="margin:8px 0 0 18px;font-size:0.85rem">{items}</ul></div>""",
        unsafe_allow_html=True,
    )


def kpis(row: dict[str, Any]) -> None:
    top, bottom = st.columns(4), st.columns(4)
    c = [*top, *bottom]
    b = engine.baseline
    c[0].metric("NIFTY spot", fmt(row["spot"]), None if not (b and b.y_close) else f"{(row['spot'] / b.y_close - 1) * 100:+.2f}%")
    c[1].metric("India VIX", fmt(row["vix"]), None if row.get("vix_chg") is None else f"{row['vix_chg']:+.2f}%", delta_color="inverse")
    c[2].metric("ATM", fmt(row["atm"], 0))
    c[3].metric("Expiry / DTE", f"{engine.expiry:%d %b}" if engine.expiry else "—", f"{row['dte']} d", delta_color="off")
    c[4].metric("PCR", fmt(row.get("pcr")))
    c[5].metric("Max pain", fmt(row.get("max_pain"), 0))
    c[6].metric("|CE − PE| spread", fmt(row.get("spread")))
    c[7].metric("Shadow weighted", fmt(row.get("weighted_adj"), 1), row.get("shadow_verdict"), delta_color="off")


def side_panel(row: dict[str, Any], side: str) -> None:
    p = side.lower()
    color = charts.CE_COLOR if side == "CE" else charts.PE_COLOR
    chosen = row.get("chosen") == side
    vetoes = row.get(f"{p}_vetoes")
    head = f"{side}  ·  adj {fmt(row.get(f'{p}_adj'))}  (raw {fmt(row.get(f'{p}_raw'))} {fmt(row.get(f'{p}_disc'))} cluster)"
    st.markdown(f"<h4 style='color:{color};margin:0'>{'★ ' if chosen else ''}{head}</h4>", unsafe_allow_html=True)
    if vetoes:
        st.markdown(badge(f"HARD SKIP: {vetoes}", "#dc2626"), unsafe_allow_html=True)
    if f"{p}_d1" in row:
        df = pd.DataFrame([
            {"dim": k.upper(), "question": DIM_LABELS[k], "score": row[f"{p}_{k}"], "max": MAX[k], "note": row.get(f"{p}_{k}_note", "")}
            for k in DIMS
        ])
        st.dataframe(
            df, hide_index=True, width="stretch", height=458,
            column_config={
                "score": st.column_config.ProgressColumn("score", min_value=-3, max_value=5, format="%d"),
                "max": st.column_config.NumberColumn("max", width="small"),
            },
        )
    else:
        st.info("Not scored this cycle (a gate stopped evaluation — see the verdict reasons).")
    inputs = {
        "LTP": fmt(row.get(f"{p}_ltp")), "LTP chg %": fmt(row.get(f"{p}_ltp_chg")),
        "OI": fmt(row.get(f"{p}_oi"), 0), "OI chg % (guarded)": fmt(row.get(f"{p}_oi_chg")),
        "Volume": fmt(row.get(f"{p}_volume"), 0), "Vol velocity": fmt(row.get(f"{p}_vv")),
        "IV": fmt(row.get(f"{p}_iv")), "IV chg % vs base": fmt(row.get(f"{p}_iv_chg")),
        "Delta": fmt(row.get(f"{p}_delta"), 3), "Bid / Ask": f"{fmt(row.get(f'{p}_bid'))} / {fmt(row.get(f'{p}_ask'))}",
    }
    st.dataframe(pd.DataFrame(inputs.items(), columns=["input", "value"]), hide_index=True, width="stretch")
    if row.get(f"{p}_missing"):
        st.caption(f"⚠ not supplied by Dhan (scored as 0): {row[f'{p}_missing']}")


def gates_panel(row: dict[str, Any], card: dict[str, Any]) -> None:
    at = card.get("at") or {}
    chips = "".join(badge(f"{k} {'FIRED' if v else 'clear'}", "#dc2626" if v else "#16a34a") for k, v in at.items())
    st.markdown("**Anti-traps** &nbsp;" + (chips or "—"), unsafe_allow_html=True)
    extra = []
    if row.get("risk_flags"):
        extra.append(badge(f"risk: {row['risk_flags']}", "#d97706"))
    if row.get("dq_flags"):
        extra.append(badge(f"dq: {row['dq_flags']}", "#d97706"))
    if row.get("gate"):
        extra.append(badge(f"gate: {row['gate']}", "#dc2626"))
    if row.get("live_min") is not None:
        extra.append(badge(f"live needs adj ≥ {row['live_min']} & T1", "#2563eb"))
    sr = engine.cfg.get("spread_rule") or {}
    if sr.get("enabled"):
        extra.append(badge(f"spread rule: |Δ|≥{sr['min_spread']} & adj>{sr['min_side_score']}"
                           + (" → FIRED" if row.get("spread_rule_fired") else ""),
                           "#16a34a" if row.get("spread_rule_fired") else "#64748b"))
    if row.get("flags"):
        extra.append(badge(f"context: {row['flags']}", "#64748b"))
    st.markdown("".join(extra), unsafe_allow_html=True)
    tg = card.get("targets")
    if tg:
        st.markdown(
            f"**Native targets** ({tg['method']}) — entry {fmt(card.get('entry_ref'))} · T1 {tg['t1']} · T2 {tg['t2']} · "
            f"T3 {tg['t3']} · SL {tg['sl']} · spot SL {tg['spot_sl']} ({tg['spot_sl_basis']})"
        )
    if card.get("at5_trigger"):
        st.caption(f"WATCH trigger (AT5): {card['at5_trigger']}")


def score_chart(rows: list[dict[str, Any]], height: int = 300) -> None:
    ce, pe = charts.line_points(rows, "ce_adj"), charts.line_points(rows, "pe_adj")
    ce_times = {p["time"] for p in ce}
    markers = [m for m in charts.transition_markers(rows) if m["time"] in ce_times]
    lc = engine.cfg["conviction"]["live_min"]
    table = engine.cfg["tiers"]["table"]
    enter_lo = min(r[0] for r in table if r[2] == "ENTER")
    watch_lo = min(r[0] for r in table if r[2] == "WATCH")
    charts.render(
        [
            {"name": "CE adj", "data": ce, "color": charts.CE_COLOR},
            {"name": "PE adj", "data": pe, "color": charts.PE_COLOR},
            {"name": "|CE−PE|", "data": charts.line_points(rows, "spread"), "color": charts.NEUTRAL, "style": 2, "width": 1},
        ],
        height=height, theme=theme(), markers=markers,
        price_lines=[
            {"price": lc, "color": "#16a34a", "title": f"live {lc}"},
            {"price": enter_lo, "color": "#d97706", "title": f"ENTER {enter_lo}"},
            {"price": watch_lo, "color": "#2563eb", "title": f"WATCH {watch_lo}"},
        ],
    )


def market_chart(rows: list[dict[str, Any]], height: int = 240) -> None:
    charts.render(
        [
            {"name": "Spot", "data": charts.line_points(rows, "spot"), "color": "#2563eb"},
            {"name": "VIX (left)", "data": charts.line_points(rows, "vix"), "color": "#9333ea", "scale": "left", "width": 1},
        ],
        height=height, theme=theme(), left_scale=True,
    )


def premium_chart(rows: list[dict[str, Any]], height: int = 240) -> None:
    charts.render(
        [
            {"name": "ATM CE LTP", "data": charts.line_points(rows, "ce_ltp"), "color": charts.CE_COLOR},
            {"name": "ATM PE LTP", "data": charts.line_points(rows, "pe_ltp"), "color": charts.PE_COLOR},
        ],
        height=height, theme=theme(),
    )


def live_page() -> None:
    st.title("IOF Live Monitor")
    st.caption("Monitor only — scores the IOF checklist live from Dhan data. Places no orders. "
               "Thresholds read from config/framework.yaml.")

    @st.fragment(run_every="1s")
    def board() -> None:
        status_strip()
        row, card = engine.latest, engine.latest_card
        if not row or not card:
            st.info("Warming up — waiting for the option chain, 5m candles and today's baseline "
                    "before publishing a verdict…" if engine.status.get("warming_up")
                    else "Waiting for the first option chain…")
            return
        if row.get("inputs_missing"):
            st.warning(f"Degraded evaluation — not yet available: {row['inputs_missing']}. "
                       "The strategy scores these as neutral/0, exactly as the paper runner would.")
        verdict_hero(row, card)
        kpis(row)
        left, right = st.columns(2)
        with left:
            side_panel(row, "CE")
        with right:
            side_panel(row, "PE")
        gates_panel(row, card)

    board()

    st.divider()
    minutes = st.segmented_control("Chart window", [5, 15, 30, 60, 120], default=15, format_func=lambda m: f"{m} min")

    @st.fragment(run_every="3s")
    def live_charts() -> None:
        rows = engine.series()
        if not rows:
            return
        cut = datetime.now(IST).timestamp() - (minutes or 15) * 60
        rows = [r for r in rows if datetime.fromisoformat(r["ts"]).timestamp() >= cut]
        st.markdown("**Score flow** — adj per side, with decision-band lines and verdict-change markers")
        score_chart(rows)
        a, b = st.columns(2)
        with a:
            st.markdown("**Spot & VIX**")
            market_chart(rows)
        with b:
            st.markdown("**ATM premiums**")
            premium_chart(rows)

    live_charts()

    @st.fragment(run_every="1s")
    def flow() -> None:
        a, b = st.columns([3, 2])
        with a:
            st.markdown("**Live tick flow** (WebSocket, newest first)")
            tape = engine.tape()[:25]
            if tape:
                st.dataframe(pd.DataFrame(tape), hide_index=True, width="stretch", height=390)
            else:
                st.caption("No ticks yet — the feed only streams during market hours.")
        with b:
            st.markdown("**Verdict changes** (this session)")
            tr = list(engine.transitions)[:25]
            if tr:
                st.dataframe(pd.DataFrame(tr), hide_index=True, width="stretch", height=390)
            else:
                st.caption("No verdict change yet.")

    flow()


# ---------------------------------------------------------------------------
# Screen 2 -- today's history
# ---------------------------------------------------------------------------


@st.cache_data(ttl=5, show_spinner=False)
def load_today(path: str) -> pd.DataFrame:
    rows = read_history(Path(path))
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    df["dt"] = pd.to_datetime(df["ts"])
    df["decision"] = df["decision"].replace("SIT-OUT", "SKIP")  # rows stored before 2026-11-13
    return df


def history_page() -> None:
    today = engine.day
    st.title(f"Today's history — {today:%a %d %b %Y}")
    st.caption("Every evaluation persisted today (every "
               f"{engine.s.history_every_s:g}s, plus every verdict change). Earlier days are purged automatically each morning.")
    df = load_today(str(db_path(engine.s.data_dir, today)))
    if df.empty:
        st.info("Nothing recorded yet today.")
        return

    t0, t1 = df["dt"].min().to_pydatetime(), df["dt"].max().to_pydatetime()
    f1, f2, f3 = st.columns([3, 2, 1])
    if t1 > t0:
        lo, hi = f1.slider("Time window", min_value=t0, max_value=t1, value=(t0, t1), format="HH:mm:ss")
    else:
        lo, hi = t0, t1
    decisions = f2.multiselect("Decisions", list(DC), default=list(DC))
    only_changes = f3.toggle("Changes only")
    view = df[(df["dt"] >= lo) & (df["dt"] <= hi) & df["decision"].isin(decisions)]
    if only_changes:
        view = view[view["verdict_changed"]]

    m = st.columns(6)
    m[0].metric("Evaluations", f"{len(view):,}")
    m[1].metric("Verdict changes", int(view["verdict_changed"].sum()))
    for i, d in enumerate(["TAKE", "LOG-ONLY", "WATCH"]):
        n = int((view["decision"] == d).sum())
        first = view.loc[view["decision"] == d, "time"].min() if n else None
        m[2 + i].metric(d, f"{n / max(len(view), 1):.0%}", f"first {first}" if first else None, delta_color="off")
    m[5].metric("Peak adj CE / PE", f"{fmt(view.get('ce_adj', pd.Series(dtype=float)).max(), 0)} / {fmt(view.get('pe_adj', pd.Series(dtype=float)).max(), 0)}")

    rows = view.to_dict("records")
    st.markdown("**Scores through the day**")
    score_chart(rows, height=320)
    st.markdown("**Decision timeline**")
    strip = view[["dt", "decision", "chosen"]].copy()
    strip["next"] = strip["dt"].shift(-1).fillna(strip["dt"] + pd.Timedelta(seconds=engine.s.history_every_s))
    st.altair_chart(
        alt.Chart(strip).mark_rect(height=36).encode(
            y=alt.value(18),
            x=alt.X("dt:T", title=None, axis=alt.Axis(format="%H:%M")), x2="next:T",
            color=alt.Color("decision:N", scale=alt.Scale(domain=list(DC), range=list(DC.values())), legend=alt.Legend(orient="bottom", direction="horizontal")),
            tooltip=[alt.Tooltip("dt:T", format="%H:%M:%S", title="time"), "decision", "chosen"],
        ).properties(height=40),
        width="stretch",
    )
    a, b = st.columns(2)
    with a:
        st.markdown("**Spot & VIX**")
        market_chart(rows)
    with b:
        st.markdown("**ATM premiums**")
        premium_chart(rows)

    st.markdown("**Dimension scores over time**")
    side = st.segmented_control("Side", ["CE", "PE"], default="CE", key="hm_side") or "CE"
    cols = [f"{side.lower()}_{k}" for k in DIMS if f"{side.lower()}_{k}" in view]
    if cols:
        hm = view[["dt", *cols]].melt("dt", var_name="dim", value_name="score").dropna()
        hm["dim"] = hm["dim"].str.split("_").str[1].str.upper()
        st.altair_chart(
            alt.Chart(hm).mark_rect().encode(
                x=alt.X("dt:T", title=None, axis=alt.Axis(format="%H:%M")),
                y=alt.Y("dim:N", sort=[d.upper() for d in DIMS], title=None),
                color=alt.Color("score:Q", scale=alt.Scale(scheme="redyellowgreen", domain=[-3, 5])),
                tooltip=[alt.Tooltip("dt:T", format="%H:%M:%S"), "dim", "score"],
            ).properties(height=300),
            width="stretch",
        )

    st.markdown("**Every value, every evaluation**")
    groups = {
        "Verdict": ["time", "decision", "chosen", "tier", "lots", "regime", "spread", "spread_rule_fired", "anti_traps",
                    "risk_flags", "gate", "weighted_adj", "shadow_verdict", "reasons"],
        "Market": ["inputs_missing", "spot", "vix", "vix_chg", "atm", "dte", "pcr", "max_pain", "avg_iv_chg", "flags", "dq_flags"],
        "CE scores": ["ce_adj", "ce_raw", "ce_disc", "ce_vetoes", *[f"ce_{k}" for k in DIMS]],
        "PE scores": ["pe_adj", "pe_raw", "pe_disc", "pe_vetoes", *[f"pe_{k}" for k in DIMS]],
        "CE inputs": [f"ce_{k}" for k in ("ltp", "ltp_chg", "oi", "oi_prev", "oi_chg", "volume", "vv", "iv", "iv_chg", "delta", "bid", "ask", "missing")],
        "PE inputs": [f"pe_{k}" for k in ("ltp", "ltp_chg", "oi", "oi_prev", "oi_chg", "volume", "vv", "iv", "iv_chg", "delta", "bid", "ask", "missing")],
        "Notes": [f"{s}_{k}_note" for s in ("ce", "pe") for k in DIMS],
        "Targets": ["entry_ref", "target_method", "t1", "t2", "t3", "sl", "at7_dislocation_pct"],
    }
    chosen_groups = st.pills("Columns", list(groups), default=["Verdict", "Market", "CE scores", "PE scores"], selection_mode="multi")
    cols = ["time"] + [c for g in (chosen_groups or []) for c in groups[g] if c in view.columns and c != "time"]
    table = view.iloc[::-1][list(dict.fromkeys(cols))]
    st.dataframe(
        table, hide_index=True, width="stretch", height=520,
        column_config={"decision": st.column_config.TextColumn("decision", pinned=True),
                       "time": st.column_config.TextColumn("time", pinned=True)},
    )
    st.download_button("Download today's full history (CSV)",
                       view.drop(columns=["dt"]).to_csv(index=False).encode(),
                       file_name=f"iof_monitor_{today:%Y%m%d}.csv", mime="text/csv")

    st.markdown("**Inspect one evaluation**")
    pick = st.selectbox("Time", view["time"].iloc[::-1].tolist(), index=0)
    if pick:
        r = view[view["time"] == pick].iloc[-1].to_dict()
        c1, c2 = st.columns(2)
        for col, side in ((c1, "ce"), (c2, "pe")):
            with col:
                st.markdown(f"**{side.upper()}** — adj {fmt(r.get(f'{side}_adj'))}, vetoes: {r.get(f'{side}_vetoes') or 'none'}")
                st.dataframe(pd.DataFrame([
                    {"dim": k.upper(), "score": r.get(f"{side}_{k}"), "max": MAX[k], "note": r.get(f"{side}_{k}_note")}
                    for k in DIMS
                ]), hide_index=True, width="stretch")
        st.caption(f"Decision **{r['decision']}** {r.get('chosen') or ''} · reasons: {r.get('reasons') or '—'}")



# ---------------------------------------------------------------------------
# Screen 3 -- paper trading
# ---------------------------------------------------------------------------


def _pnl_color(v: float | None) -> str:
    return "#64748b" if not v else "#16a34a" if v > 0 else "#dc2626"


def paper_page() -> None:
    st.title("Paper trading")
    book = engine.paper
    if book is None:
        st.warning("Ladder executor not connected (`python executor.py ladder`)." if SPLIT
                   else "Paper book is off (MONITOR_PAPER=0).")
        return
    c = book.cfg
    st.caption(
        f"Simulated fills only — no order can be placed from this app. Scans at {c.first_scan:%H:%M}–"
        f"{c.last_scan:%H:%M} every {c.every_min} min; ENTER opens {c.lots} lots × {c.lot_size} of the "
        f"{c.strike_selection} leg; target avg+{c.target_pts:g}, stop avg−{c.stop_pts:g} checked on every tick; "
        f"{c.max_adds} averages, stop #{c.max_adds + 1} closes; no new entry after {c.last_entry:%H:%M}; "
        f"everything closed at {c.eod_flat:%H:%M}."
    )

    @st.fragment(run_every="1s")
    def board() -> None:
        snap = (engine.paper or book).snapshot()
        trades = snap["trades"]
        closed = [t for t in trades if t.pnl_rupees is not None]
        realized = round(sum(t.pnl_rupees or 0.0 for t in closed), 2)
        pos = snap["position"]
        unreal = pos["unrealized"] if pos else None
        nxt = engine.next_paper_scan
        m = st.columns(6)
        m[0].metric("Realized P&L (₹)", fmt(realized))
        m[1].metric("Open P&L (₹)", fmt(unreal))
        m[2].metric("Trades", f"{len(trades)}")
        m[3].metric("Wins / losses", f"{sum(t.status == 'WIN' for t in closed)} / {sum(t.status == 'LOSS' for t in closed)}")
        m[4].metric("Next scan", f"{nxt:%H:%M:%S}" if nxt else "—")
        m[5].metric("Feed", "LIVE" if engine.status.get("feed_connected") else "DOWN")

        if pos:
            color = _pnl_color(unreal)
            st.markdown(
                f"""<div style="border-left:8px solid {color};background:{color}14;border-radius:10px;padding:12px 18px;margin:6px 0 10px">
                <div style="font-size:0.8rem;opacity:.7">OPEN POSITION · last tick {age(pos['ltp_at'])}</div>
                <div style="font-size:1.9rem;font-weight:800">{pos['side']} {int(pos['strike'])} · {pos['total_lots']} lots ({pos['qty']} qty)</div>
                <div style="font-size:1rem;margin-top:4px">avg {fmt(pos['avg_entry'])} · LTP <b>{fmt(pos['ltp'])}</b> ·
                target {fmt(pos['target'])} · stop {fmt(pos['stop'])} · averages used {pos['adds_used']}/{c.max_adds} ·
                open P&L <b style="color:{color}">₹{fmt(unreal)}</b></div></div>""",
                unsafe_allow_html=True,
            )
        else:
            st.info("No open position." + (" EOD flat done for today." if snap["flattened"] else
                                             " Waiting for an ENTER on the next 5-minute scan."))

        st.markdown("**Trades today**")
        if trades:
            df = pd.DataFrame([{
                "#": t.no, "side": t.side, "strike": None if t.strike is None else int(t.strike),
                "entry": t.entry_ts[11:19], "entry_px": t.entry_price, "averages": t.adds,
                "lots": t.total_lots, "avg": t.avg_entry, "target": t.target, "stop": t.stop,
                "exit": (t.exit_ts or "")[11:19], "exit_event": t.exit_event, "exit_px": t.exit_price,
                "pnl ₹": t.pnl_rupees, "status": t.status, "fills": " → ".join(t.fills),
            } for t in reversed(trades)])
            st.dataframe(df, hide_index=True, width="stretch")
        else:
            st.caption("No trades yet.")

    board()

    @st.fragment(run_every="5s")
    def logs() -> None:
        snap = (engine.paper or book).snapshot()
        a, b = st.columns([3, 2])
        with a:
            st.markdown("**5-minute scans** (newest first)")
            if snap["scans"]:
                st.dataframe(pd.DataFrame(list(reversed(snap["scans"]))), hide_index=True, width="stretch", height=380)
            else:
                st.caption("No scan yet this session.")
        with b:
            st.markdown("**Ladder events** (newest first)")
            if snap["events"]:
                st.dataframe(pd.DataFrame(list(reversed(snap["events"]))), hide_index=True, width="stretch", height=380)
            else:
                st.caption("No ladder events yet.")
        with st.expander("Log files"):
            for k, p in snap["paths"].items():
                st.code(f"{k:<11} {p}", language=None)
            pnl = [(t.exit_ts, t.pnl_rupees) for t in snap["trades"] if t.pnl_rupees is not None]
            if pnl:
                cum = pd.DataFrame(pnl, columns=["exit", "pnl"]).assign(cum_pnl=lambda d: d["pnl"].cumsum())
                st.line_chart(cum.set_index("exit")["cum_pnl"])

    logs()


# ---------------------------------------------------------------------------
# Screen -- the hold book (F-126, split mode): same ENTER scans, bid/ask fills, time exit
# ---------------------------------------------------------------------------


def hold_page() -> None:
    st.title("Hold book")
    book = getattr(engine, "hold", None)
    if book is None:
        st.warning("Hold executor not connected (`python executor.py hold`)." if SPLIT
                   else "The hold book runs in split mode only (MONITOR_MODE=split, see README).")
        return
    c = book.cfg
    st.caption(
        f"Simulated fills only — no order can be placed from this app. Same ENTER scans and leg as the ladder "
        f"({c.lots} lots × {c.lot_size}), but BOUGHT AT THE ASK and SOLD AT THE BID; no averaging; exit when the "
        f"bid is {c.stop_pts:g} below the entry, or {c.hold_minutes:g} min after entry, or EOD {c.eod_flat:%H:%M}. "
        f"Net = bid/ask P&L minus brokerage, STT, exchange, SEBI, stamp and GST."
    )

    @st.fragment(run_every="2s")
    def board() -> None:
        b = getattr(engine, "hold", None) or book
        snap = b.snapshot()
        trades = snap["trades"]
        num = lambda k: sum(float(t[k]) for t in trades if t.get(k) not in (None, ""))  # noqa: E731
        pos = snap["position"]
        m = st.columns(6)
        m[0].metric("Net P&L (₹)", fmt(round(num("net_rupees"), 2)))
        m[1].metric("Gross at bid/ask (₹)", fmt(round(num("pnl_rupees"), 2)))
        m[2].metric("Gross at LTP (₹)", fmt(round(num("pnl_ltp_rupees"), 2)))
        m[3].metric("Charges (₹)", fmt(round(num("charges_rupees"), 2)))
        m[4].metric("Trades", f"{len(trades)}")
        m[5].metric("Open P&L at bid (₹)", fmt(pos["unrealized"] if pos else None))
        if pos:
            st.markdown(
                f"**OPEN** {pos['side']} {int(pos['strike'])} · {pos['lots']} lots · bought at ask "
                f"{fmt(pos['entry_ask'])} · bid {fmt(pos['bid'])} / LTP {fmt(pos['ltp'])} · stop (bid) "
                f"{fmt(pos['stop'])} · time exit {pos['deadline'][11:19]}"
            )
        else:
            st.info("No open position." + (" EOD flat done for today." if snap["flattened"] else
                                             " Waiting for an ENTER on the next 5-minute scan."))
        if trades:
            st.dataframe(pd.DataFrame(list(reversed(trades))), hide_index=True, width="stretch")
        if snap["events"]:
            with st.expander("Events (newest first)"):
                st.dataframe(pd.DataFrame(list(reversed(snap["events"]))).replace("", None),
                             hide_index=True, width="stretch")
        with st.expander("Log files"):
            for k, p in snap["paths"].items():
                st.code(f"{k:<7} {p}", language=None)

    board()
