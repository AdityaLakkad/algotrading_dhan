# Dhan payload fixtures — provenance

All pulled live on **2026-08-27 ~12:05 IST**, mid-session, NIFTY. Unedited.
Re-pull with `python -m algoframework.cli.dump <what>`.

| File | Endpoint | Notes |
|---|---|---|
| `expirylist.json` | `POST /v2/optionchain/expirylist` | 18 expiries; nearest 2026-09-01 |
| `chain_nifty_20260901.json` | `POST /v2/optionchain` | 231 strikes, spot 24153.3. Rate limit **1 req / 3 s** |
| `intraday_index_5m.json` | `POST /v2/charts/intraday` | NIFTY INDEX, 110 bars over 2 sessions |
| `intraday_option_5m.json` | `POST /v2/charts/intraday` | NIFTY 24150 CE (`security_id` 46991), 112 bars |

## What reading them revealed

Documentation would not have told you any of this.

1. **The chain carries NO timestamp.** `data` has exactly `last_price` and `oc`.
   There is no exchange time anywhere, per-quote or per-payload, so
   `OptionQuote.ts_exchange` cannot be populated from this source. See
   FINDINGS.md F-084.
2. **`last_price` is `0` for untraded strikes** — 252 of 462 legs in this
   payload. Zero is "did not trade", not "worth zero". Taken literally it makes
   `ltp_change_pct` read −100% and feeds a fabricated D2/D5. Normalised to
   `None`. See F-085.
3. **A chain-wide LTP sanity gate would FATAL every scan.** The manual's
   §6.2 `LTP outside [0.5, 5000] → FATAL` must be scoped to the ATM/candidate
   leg. Now settled empirically rather than by argument — F-027.
4. **`security_id` is an `int` here** and a `str` in the scrip master.
5. **Chart timestamps are genuine Unix epoch, stamped at bar OPEN.**
   `1787715900` → 03:45 UTC → 09:15 IST. The 64200 s gap between the last bar
   of one day and the first of the next confirms open-stamping (15:25 → 09:15).
6. **Option candles ARE fetchable** — a previously unverified capability.
   `vol_velocity` and candle-based features have a real source. See F-086.
7. **INDEX bars carry a non-zero `volume`**, contrary to what I assumed when
   writing F-017.
