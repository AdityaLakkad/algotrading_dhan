"""Instrument resolution from the Dhan scrip master.

PLAN.md Phase 0 task 10. **Lot size is resolved at runtime, never hardcoded**
(GUARDRAILS.md section 2 rules 3 and 4).

The column names below were read off a real 207,442-row scrip master pulled on
2026-08-26, not off documentation (WORKFLOW.md section 1). Three things that
reading it revealed, none of which are obvious:

  * ``SM_SYMBOL_NAME`` is **blank** for every NSE index option. Resolving NIFTY
    options by that column -- the natural choice, and the one the column name
    invites -- silently returns nothing. ``SEM_TRADING_SYMBOL`` (``NIFTY-Sep2026-
    24500-CE``) carries the underlying, so that is what is parsed here.
  * NIFTY's lot size is currently **65**.
  * ``SEM_TICK_SIZE`` units are inconsistent across segments. See
    docs/FINDINGS.md F-071; nothing in Phase 0-2 consumes tick size, so the raw
    value is preserved alongside the normalised one rather than being silently
    converted.
"""

from __future__ import annotations

import csv
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date, datetime
from itertools import pairwise
from pathlib import Path
from typing import Literal

from algoframework.core.contracts import Instrument
from algoframework.core.errors import InstrumentNotFoundError, ScripMasterError

#: The public scrip master. No token required -- verified 2026-08-26.
SCRIP_MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"

# Column names, verbatim from the real file's header row.
C_EXCH = "SEM_EXM_EXCH_ID"
C_SEGMENT = "SEM_SEGMENT"
C_SECURITY_ID = "SEM_SMST_SECURITY_ID"
C_INSTRUMENT = "SEM_INSTRUMENT_NAME"
C_TRADING_SYMBOL = "SEM_TRADING_SYMBOL"
C_LOT_UNITS = "SEM_LOT_UNITS"
C_CUSTOM_SYMBOL = "SEM_CUSTOM_SYMBOL"
C_EXPIRY_DATE = "SEM_EXPIRY_DATE"
C_STRIKE = "SEM_STRIKE_PRICE"
C_OPTION_TYPE = "SEM_OPTION_TYPE"
C_TICK_SIZE = "SEM_TICK_SIZE"
C_SYMBOL_NAME = "SM_SYMBOL_NAME"

REQUIRED_COLUMNS = frozenset(
    {
        C_EXCH,
        C_SEGMENT,
        C_SECURITY_ID,
        C_INSTRUMENT,
        C_TRADING_SYMBOL,
        C_LOT_UNITS,
        C_EXPIRY_DATE,
        C_STRIKE,
        C_OPTION_TYPE,
        C_TICK_SIZE,
    }
)

#: ``NIFTY-Sep2026-24500-CE`` -> underlying / expiry token / strike / type.
_OPT_SYMBOL_RE = re.compile(
    r"^(?P<underlying>[A-Z0-9]+)-(?P<expiry>[A-Za-z0-9]+)-(?P<strike>[0-9.]+)-(?P<opt>CE|PE)$"
)

#: Derivative segments quote tick size in paise. See FINDINGS.md F-071.
_PAISE_SEGMENTS = frozenset({"D", "E"})


@dataclass(frozen=True, slots=True)
class ScripRow:
    """One parsed row, with the raw tick size preserved."""

    instrument: Instrument
    raw_tick_size: float
    trading_symbol: str
    custom_symbol: str
    instrument_name: str


def _parse_expiry(raw: str) -> date | None:
    """``2026-09-01 14:30:00`` -> ``date(2026, 9, 1)``.

    Only the DATE is taken. The file stamps expiry at 14:30:00, which is not
    the 15:30 IST market close; whether that is a timezone artefact or a Dhan
    convention is unresolved (docs/FINDINGS.md F-071), and DTE is a day count
    in every place the manual uses it.
    """
    raw = raw.strip()
    if not raw or raw.startswith("0001-01-01"):
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    raise ScripMasterError(f"unparseable expiry date: {raw!r}")


def _parse_float(raw: str) -> float | None:
    raw = raw.strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError as exc:
        raise ScripMasterError(f"unparseable number: {raw!r}") from exc


def _normalise_tick(raw_tick: float, segment: str) -> float:
    """Convert the file's tick size to rupees.

    Derivative and equity segments quote in paise (NIFTY OPTIDX carries
    ``5.0000`` for a real tick of Rs 0.05); INDEX rows carry rupees directly
    (``0.0500``). The conversion is explicit and the raw value is retained on
    ``ScripRow`` so a Phase 1 validation against a real order can settle it
    without re-parsing. FINDINGS.md F-071.
    """
    if segment in _PAISE_SEGMENTS and raw_tick >= 1.0:
        return raw_tick / 100.0
    return raw_tick


class ScripMaster:
    """Loaded scrip master, queryable by underlying / expiry / strike / type."""

    def __init__(self, rows: Iterable[ScripRow]) -> None:
        self._rows: tuple[ScripRow, ...] = tuple(rows)
        self._by_security_id: dict[str, ScripRow] = {
            r.instrument.security_id: r for r in self._rows
        }

    # -- construction --------------------------------------------------

    @classmethod
    def from_csv(cls, path: Path | str) -> ScripMaster:
        path = Path(path)
        if not path.exists():
            raise ScripMasterError(f"scrip master not found: {path}")
        with path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            if reader.fieldnames is None:
                raise ScripMasterError(f"{path} has no header row")
            missing = REQUIRED_COLUMNS - set(reader.fieldnames)
            if missing:
                raise ScripMasterError(
                    f"{path} is missing expected columns: {sorted(missing)}. "
                    "The scrip master layout changed; re-read a real payload "
                    "before adjusting this parser (WORKFLOW.md section 1)."
                )
            return cls(cls._parse_rows(reader))

    @staticmethod
    def _parse_rows(reader: Iterable[dict[str, str]]) -> Iterator[ScripRow]:
        for raw in reader:
            instrument_name = (raw.get(C_INSTRUMENT) or "").strip()
            trading_symbol = (raw.get(C_TRADING_SYMBOL) or "").strip()
            security_id = (raw.get(C_SECURITY_ID) or "").strip()
            if not security_id or not instrument_name:
                continue

            lot_units = _parse_float(raw.get(C_LOT_UNITS) or "")
            tick_raw = _parse_float(raw.get(C_TICK_SIZE) or "")
            if lot_units is None or lot_units <= 0 or tick_raw is None or tick_raw <= 0:
                # A row we cannot size or price is not a row we can trade.
                # Skipping is correct here; inventing a lot size is not.
                continue

            segment = (raw.get(C_SEGMENT) or "").strip()
            strike = _parse_float(raw.get(C_STRIKE) or "")
            option_type_raw = (raw.get(C_OPTION_TYPE) or "").strip().upper()
            option_type: Literal["CE", "PE"] | None = (
                option_type_raw if option_type_raw in ("CE", "PE") else None  # type: ignore[assignment]
            )

            underlying = (raw.get(C_SYMBOL_NAME) or "").strip()
            match = _OPT_SYMBOL_RE.match(trading_symbol)
            if match is not None:
                # Blank SM_SYMBOL_NAME on NSE index options; the trading symbol
                # is the reliable source. See the module docstring.
                underlying = match.group("underlying")
            elif not underlying:
                underlying = trading_symbol

            yield ScripRow(
                instrument=Instrument(
                    security_id=security_id,
                    symbol=trading_symbol,
                    underlying=underlying,
                    exchange_segment=f"{(raw.get(C_EXCH) or '').strip()}_{segment}",
                    instrument_type=instrument_name,
                    lot_size=int(lot_units),
                    tick_size=_normalise_tick(tick_raw, segment),
                    expiry=_parse_expiry(raw.get(C_EXPIRY_DATE) or ""),
                    strike=strike if strike else None,
                    option_type=option_type,
                ),
                raw_tick_size=tick_raw,
                trading_symbol=trading_symbol,
                custom_symbol=(raw.get(C_CUSTOM_SYMBOL) or "").strip(),
                instrument_name=instrument_name,
            )

    # -- queries -------------------------------------------------------

    def __len__(self) -> int:
        return len(self._rows)

    def by_security_id(self, security_id: str) -> Instrument:
        row = self._by_security_id.get(str(security_id))
        if row is None:
            raise InstrumentNotFoundError(f"no instrument with security_id={security_id!r}")
        return row.instrument

    def index(self, underlying: str) -> Instrument:
        """The spot index instrument, e.g. NIFTY -> security_id 13.

        Resolved, never assumed. the strategy spec lists ids to
        [VERIFY]; this is the verification, performed at runtime every session.
        """
        wanted = underlying.strip().upper()
        for row in self._rows:
            if row.instrument_name != "INDEX":
                continue
            if wanted in (row.instrument.underlying.upper(), row.trading_symbol.upper()):
                return row.instrument
        raise InstrumentNotFoundError(f"no INDEX instrument for underlying {underlying!r}")

    def lot_size(self, underlying: str) -> int:
        """Lot size for an underlying's options, from the file.

        There is no default and no fallback. If the scrip master cannot say,
        the session does not start -- a wrong lot size misprices every risk
        calculation in the system.
        """
        for row in self._options(underlying):
            return row.instrument.lot_size
        raise InstrumentNotFoundError(f"no option rows for underlying {underlying!r}")

    def _options(self, underlying: str) -> Iterator[ScripRow]:
        wanted = underlying.strip().upper()
        for row in self._rows:
            if row.instrument.option_type is None or row.instrument.expiry is None:
                continue
            if row.instrument.underlying.upper() == wanted:
                yield row

    def expiries(self, underlying: str) -> tuple[date, ...]:
        """All option expiries for an underlying, ascending."""
        return tuple(
            sorted({r.instrument.expiry for r in self._options(underlying) if r.instrument.expiry})
        )

    def nearest_expiry(self, underlying: str, on: date) -> date:
        """The nearest expiry on or after ``on``.

        NOTE: this is the *mechanical* nearest expiry. Which expiry the strategy
        should trade -- and whether it rolls on expiry day -- is unresolved
        (docs/FINDINGS.md F-014). This function does not answer that; it is the
        lookup the answer will be built on.
        """
        candidates = [e for e in self.expiries(underlying) if e >= on]
        if not candidates:
            raise InstrumentNotFoundError(
                f"no expiry for {underlying!r} on or after {on.isoformat()}"
            )
        return candidates[0]

    def option(
        self, underlying: str, expiry: date, strike: float, option_type: Literal["CE", "PE"]
    ) -> Instrument:
        for row in self._options(underlying):
            inst = row.instrument
            if inst.expiry == expiry and inst.option_type == option_type and inst.strike == strike:
                return inst
        raise InstrumentNotFoundError(
            f"no {option_type} for {underlying} {expiry.isoformat()} strike {strike}"
        )

    def strikes(self, underlying: str, expiry: date) -> tuple[float, ...]:
        return tuple(
            sorted(
                {
                    r.instrument.strike
                    for r in self._options(underlying)
                    if r.instrument.expiry == expiry and r.instrument.strike is not None
                }
            )
        )

    def strike_step(self, underlying: str, expiry: date) -> float:
        """Modal gap between adjacent strikes.

        Resolved from the ladder rather than hardcoded to 50: GUARDRAILS.md
        section 2 rule 4, and the step is what D2's "steps from ATM" counts.
        """
        ladder = self.strikes(underlying, expiry)
        if len(ladder) < 2:
            raise ScripMasterError(
                f"cannot infer strike step for {underlying} {expiry.isoformat()}: "
                f"{len(ladder)} strike(s) present"
            )
        gaps = Counter(round(hi - lo, 4) for lo, hi in pairwise(ladder))
        return gaps.most_common(1)[0][0]
