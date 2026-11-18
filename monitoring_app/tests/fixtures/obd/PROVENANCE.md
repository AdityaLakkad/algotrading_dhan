# OBD replay fixture (acceptance test 3a, FINDINGS F-126)

`both_sides_20261005_20261113.csv.gz` — every row of the monitor's
`iof_both_sides_<YYYYMMDD>.csv` for 2026-10-05 → 2026-11-13 (30 trading days,
2,151 scans), reduced to the columns the OBD trigger and feed guard read:
`ts_ist, dte, atm_strike, spot, vix_chg, ce_hard_skips, pe_hard_skips, ce_adj,
pe_adj, ce_d9, pe_d9, ce_d11, pe_d11`.

Source: `iof_paper_logs_20261005_20261115_v2.zip`, exported by the operator
from the monitor's Analysis page on 2026-11-15. Rows are copied verbatim (no
filtering, no re-scoring); the gzip is written with mtime 0 so it is reproducible.

Expected (task spec v0.8.0 s.8 item 3a): 28 tradeable signals on 10 days in the
09:30–11:59 non-expiry window, plus 14 SHADOW_TREND in that window. Measured
with the reference gate order: NO_BEARISH_CANDLE 1657, SHADOW_CONFIRM 334,
SHADOW_TREND 82 (14 in the window, 55 outside it, 13 on expiry days — the trend
gate is checked before the window and expiry gates), SHADOW_OUTSIDE_WINDOW 32,
SHADOW_EXPIRY_DAY 18, OK 28 on 10 days.
