"""OBD on the dashboard (F-126, v0.8.0): a section of the Paper page (s.7c) and
its own report page (s.7). Read-only; never pooled with IOF, across stamps or
across books."""

from __future__ import annotations

import json
from typing import Any

import pandas as pd
import streamlit as st

from monitor import obd
from monitor.config import REPO_DIR, Settings, load_params
from monitor.obd_book import report

_EMPTY_IS_N0 = ("target_share", "sl_share", "time_share", "eod_share", "expectancy_pts", "expectancy_rupees",
                "total_net_rupees", "avg_mfe_pts", "avg_mae_pts")


def paper_section(engine: Any) -> None:
    """s.7c: today's cards, the open position with live bid/ask, shadow lines,
    the s.7a block, and a red banner when halted or a feed code is active."""
    st.divider()
    st.header("OBD — opposite-side bearish divergence (separate paper book)")

    @st.fragment(run_every="2s")
    def board() -> None:
        book = engine.obd
        if book is None:
            if engine.obd_halted:
                st.error(f"OBD HALTED by an internal error: {engine.obd_halted}")
            else:
                st.info("OBD is off (config/obd.yaml missing, or the paper book is off).")
            return
        snap = book.snapshot()
        st.caption(f"stamp {snap['stamp']} · PAPER / LOG-ONLY · trades today {snap['trades_today']}"
                   f"{' · DAILY_STOP armed' if snap['stopped_out_today'] else ''}")
        if snap["dry_run"]:
            st.info("DRY RUN (dry_run: true) — signals and shadows are logged; no OBD paper position is opened.")
        if snap["halted"]:
            st.error(f"OBD HALTED — review required. Sequential score {snap['seq_score']:+.2f}.")
        if snap["feed_codes"]:
            st.error("Feed guard active on the last scan: " + ", ".join(snap["feed_codes"]))
        pos = snap["position"]
        if pos:
            st.markdown("**Open position**")
            st.dataframe(pd.DataFrame([pos]), hide_index=True, width="stretch")
        st.markdown("**Statistics (s.7a, traded book, this stamp)**")
        stats = snap["stats"]
        if stats["n"] == 0:
            st.caption("n = 0 closed trades on this stamp.")
        else:
            st.dataframe(pd.DataFrame([stats]).T.rename(columns={0: "value"}), width="stretch")
        st.markdown("**Today's cards** (newest first)")
        for c in reversed(snap["cards"][-30:]):
            st.code(c["text"], language=None)

    board()


def obd_page() -> None:
    st.title("OBD — report")
    st.caption("PAPER / LOG-ONLY. Per stamp: the traded book first, then each shadow cohort, then the no-signal "
               "BASELINE — the edge is the difference from the baseline line, not the raw number.")
    s = Settings.from_env()
    params = obd.load_params(REPO_DIR / "config" / "obd.yaml")
    lot = int(load_params(s)["indices"][s.underlying]["lot_size"])
    state = s.paper_log_dir / "iof_obd_state.json"
    scores = json.loads(state.read_text())["seq_scores"] if state.exists() else {}
    rep = report(s.paper_log_dir, params, lot, scores)
    st.info(rep["note"])
    if not rep["stamps"]:
        st.info(f"No OBD files yet under {s.paper_log_dir}/<YYYYMMDD>/.")
        return
    for blk in rep["stamps"]:
        st.subheader(f"Stamp {blk['stamp']}")
        c = st.columns(5)
        c[0].metric("Evaluations", blk["evaluations"])
        c[1].metric("Days", blk["days"])
        c[2].metric("Bearish-flag scans", blk["flagged_scans"])
        c[3].metric("Traded signals (days)", f"{blk['signals_traded']} ({blk['signal_days']})")
        c[4].metric("Shadow signals", blk["signals_shadow"])
        df = pd.DataFrame(blk["books"])
        for col in _EMPTY_IS_N0:  # n = 0 shown plainly, not as 0%
            df[col] = [("n = 0" if n == 0 else v) for n, v in zip(df["closed"], df[col], strict=True)]
        st.dataframe(df.set_index("book").T, width="stretch")
        st.caption(blk["splits"])
        st.markdown("**Statistics (s.7a, traded book)**")
        st.dataframe(pd.DataFrame([blk["stats"]]).T.rename(columns={0: "value"}), width="stretch")
        st.markdown("**Reasons**")
        st.dataframe(pd.DataFrame(blk["reasons"]), hide_index=True, width="stretch")
