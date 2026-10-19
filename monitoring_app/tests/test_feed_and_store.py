from __future__ import annotations

import struct
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from monitor.dhan import IST, DhanError, decode_frame, subscribe_messages
from monitor.models import DayBaseline
from monitor.store import History, baseline_path, db_path, load_baseline, purge_other_days, read_history, save_baseline

# Feed timestamps are IST wall-clock seconds labelled as epoch.
LTT = int(datetime(2026, 9, 30, 10, 0, 0, tzinfo=IST).timestamp()) + 19800


def full_packet(sid: int, ltp: float, vol: int, oi: int, bid: float, ask: float) -> bytes:
    body = struct.pack("<fhifiiiiiiffff", ltp, 75, LTT, ltp, vol, 1000, 2000, oi, oi, oi, 1.0, 2.0, 3.0, 0.5)
    depth = struct.pack("<iihhff", 650, 1300, 3, 4, bid, ask) + b"\0" * 20 * 4
    return struct.pack("<BhBi", 8, 162, 2, sid) + body + depth


def test_full_packet_decodes_fields() -> None:
    (t,) = decode_frame(full_packet(40123, 101.5, 5_000_000, 1_200_000, 101.45, 101.55))
    assert t.security_id == "40123" and t.segment == 2 and t.code == 8
    assert t.fields["ltp"] == pytest.approx(101.5)
    assert t.fields["volume"] == 5_000_000 and t.fields["oi"] == 1_200_000
    assert t.fields["bid_qty"] == 650 and t.fields["ask_qty"] == 1300
    assert t.fields["bid"] == pytest.approx(101.45) and t.fields["ask"] == pytest.approx(101.55)
    assert t.ltt == datetime(2026, 9, 30, 10, 0, 0, tzinfo=IST)


def test_multiple_packets_in_one_frame() -> None:
    ticker = struct.pack("<BhBi", 2, 16, 0, 13) + struct.pack("<fi", 22650.5, LTT)
    prev = struct.pack("<BhBi", 6, 16, 2, 40123) + struct.pack("<fi", 95.0, 1_000_000)
    ts = decode_frame(ticker + prev + full_packet(1, 1.0, 1, 1, 1.0, 1.0))
    assert [t.code for t in ts] == [2, 6, 8]
    assert ts[0].fields["ltp"] == pytest.approx(22650.5)
    assert ts[1].fields == {"prev_close": 95.0, "oi_prev": 1_000_000}


def test_misaligned_frame_raises_instead_of_guessing() -> None:
    with pytest.raises(DhanError):
        decode_frame(struct.pack("<BhBi", 99, 16, 0, 13) + b"\0" * 8)
    with pytest.raises(DhanError):
        decode_frame(full_packet(1, 1.0, 1, 1, 1.0, 1.0)[:100])


def test_subscribe_chunks_at_100() -> None:
    msgs = subscribe_messages([("NSE_FNO", str(i)) for i in range(250)])
    assert len(msgs) == 3 and '"RequestCode": 21' in msgs[0]


def test_purge_keeps_only_today(tmp_path: Path) -> None:
    today, old = date(2026, 9, 30), date(2026, 9, 29)
    for p in (db_path(tmp_path, old), baseline_path(tmp_path, old), db_path(tmp_path, today)):
        p.write_text("x")
    (tmp_path / "unrelated.txt").write_text("keep")
    removed = purge_other_days(tmp_path, today)
    assert sorted(removed) == ["baseline_20260929.json", "monitor_20260929.db"]
    assert db_path(tmp_path, today).exists() and (tmp_path / "unrelated.txt").exists()


def test_history_roundtrip_and_baseline(tmp_path: Path) -> None:
    h = History(db_path(tmp_path, date(2026, 9, 30)))
    h.append({"ts": "2026-09-30T10:00:00+05:30", "decision": "WATCH", "chosen": "PE", "pe_adj": 14}, changed=False)
    h.append({"ts": "2026-09-30T10:00:05+05:30", "decision": "TAKE", "chosen": "PE", "pe_adj": 22}, changed=True)
    rows = read_history(h.path)
    assert [r["decision"] for r in rows] == ["WATCH", "TAKE"] and rows[1]["verdict_changed"]
    b = DayBaseline(date(2026, 9, 30), datetime(2026, 9, 30, 9, 16, tzinfo=IST), 11.0, None, 13.0, 13.5,
                    9.2, 22753.0, 22569.0, 22716.0, "B", False)
    save_baseline(baseline_path(tmp_path, b.trade_date), b)
    assert load_baseline(baseline_path(tmp_path, b.trade_date)) == b
    assert load_baseline(tmp_path / "missing.json") is None
