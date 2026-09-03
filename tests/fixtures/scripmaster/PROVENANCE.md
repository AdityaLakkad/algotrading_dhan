# Scrip master fixture — provenance

**Source:** `https://images.dhan.co/api-data/api-scrip-master.csv`
**Pulled:** 2026-08-26
**Full file:** 207,442 rows / 26 MB. Not committed.

**Filter applied** (this fixture):
  * `SEM_INSTRUMENT_NAME == INDEX` and `SEM_SMST_SECURITY_ID in (13, 21)`
    — NIFTY 50 and INDIA VIX underlyings;
  * `SEM_INSTRUMENT_NAME == OPTIDX` and `SEM_TRADING_SYMBOL` starting `NIFTY-`,
    for the two nearest weekly expiries (2026-09-01, 2026-09-08).

This is a **real payload**, unedited apart from row selection. WORKFLOW.md
section 1: "Never write a schema from documentation alone. Documentation lies
by omission." Three things in this file are not in any documentation and were
found only by reading it:

1. `SM_SYMBOL_NAME` is **blank** for NSE index options. Keying instrument
   lookup on it — the obvious choice — silently returns nothing for every
   NIFTY option. `SEM_TRADING_SYMBOL` carries the underlying instead.
2. NIFTY `SEM_LOT_UNITS` is **65**, not the 75 implied by older material.
   GUARDRAILS.md section 2 rule 3 exists for exactly this.
3. `SEM_TICK_SIZE` units are inconsistent across segments — see FINDINGS.md
   F-071. NIFTY INDEX rows carry `0.0500`; NIFTY OPTIDX rows carry `5.0000`
   for the same real tick of ₹0.05.

Re-pull with `python -m algoframework.cli.dump scripmaster`.
