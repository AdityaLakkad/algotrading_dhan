"""TradingView Lightweight Charts, embedded through a Streamlit HTML component.

The library is loaded from unpkg (v4.2, standalone build); no Python package is
needed. Times are shifted to IST wall-clock because the library renders UTC.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import streamlit as st

LWC = "https://unpkg.com/lightweight-charts@4.2.0/dist/lightweight-charts.standalone.production.js"
IST_SHIFT = 19800

PALETTE = {
    "light": {"bg": "#ffffff", "text": "#334155", "grid": "#eef2f7", "border": "#e2e8f0"},
    "dark": {"bg": "#0e1117", "text": "#cbd5e1", "grid": "#1e2430", "border": "#2a3140"},
}
CE_COLOR, PE_COLOR, NEUTRAL = "#16a34a", "#dc2626", "#64748b"
DECISION_COLORS = {
    "TAKE": "#16a34a",
    "LOG-ONLY": "#d97706",
    "WATCH": "#2563eb",
    "SKIP": "#64748b",
    "SIT-OUT": "#dc2626",
}


def to_time(ts: str) -> int:
    return int(datetime.fromisoformat(ts).timestamp()) + IST_SHIFT


def line_points(rows: list[dict[str, Any]], field: str) -> list[dict[str, float]]:
    """Ascending, one point per second, skipping missing values."""
    pts: dict[int, float] = {}
    for r in rows:
        v = r.get(field)
        if v is None or v == "":
            continue
        pts[to_time(r["ts"])] = float(v)
    return [{"time": t, "value": v} for t, v in sorted(pts.items())]


def transition_markers(rows: list[dict[str, Any]], field: str = "ce_adj") -> list[dict[str, Any]]:
    out, prev = [], None
    for r in rows:
        key = (r.get("decision"), r.get("chosen"))
        if prev is not None and key != prev:
            out.append({
                "time": to_time(r["ts"]),
                "position": "aboveBar",
                "color": DECISION_COLORS.get(r.get("decision", ""), NEUTRAL),
                "shape": "circle",
                "text": f"{r.get('decision')} {r.get('chosen') or ''}".strip(),
            })
        prev = key
    # lightweight-charts needs unique ascending marker times
    dedup: dict[int, dict[str, Any]] = {m["time"]: m for m in out}
    return [dedup[t] for t in sorted(dedup)]


def render(series: list[dict[str, Any]], *, height: int = 300, theme: str = "light",
           price_lines: list[dict[str, Any]] | None = None, markers: list[dict[str, Any]] | None = None,
           left_scale: bool = False) -> None:
    """series: [{"name", "data", "color", "scale": "right"|"left", "style": 0|2, "width"}]"""
    pal = PALETTE.get(theme, PALETTE["light"])
    spec = {
        "series": series,
        "priceLines": price_lines or [],
        "markers": markers or [],
        "pal": pal,
        "left": left_scale,
        "height": height,
    }
    legend = "".join(
        f'<span style="margin-right:14px"><b style="color:{s["color"]}">&#9632;</b> {s["name"]}</span>'
        for s in series
    )
    html = f"""
<div style="font:12px system-ui,-apple-system,sans-serif;color:{pal['text']};background:{pal['bg']};padding:2px 4px">{legend}</div>
<div id="c" style="width:100%;height:{height}px;background:{pal['bg']}"></div>
<script src="{LWC}"></script>
<script>
const S = {json.dumps(spec).replace("</", "<\\/")};
const el = document.getElementById('c');
if (!window.LightweightCharts) {{
  el.innerHTML = '<p style="color:' + S.pal.text + ';font:13px system-ui">Chart library could not load (no internet access to unpkg.com?)</p>';
}} else {{
const chart = LightweightCharts.createChart(el, {{
  height: S.height, autoSize: true,
  layout: {{ background: {{ color: S.pal.bg }}, textColor: S.pal.text, fontSize: 11, fontFamily: 'system-ui, -apple-system, Segoe UI, Roboto, sans-serif' }},
  grid: {{ vertLines: {{ color: S.pal.grid }}, horzLines: {{ color: S.pal.grid }} }},
  rightPriceScale: {{ borderColor: S.pal.border }},
  leftPriceScale: {{ visible: S.left, borderColor: S.pal.border }},
  timeScale: {{ timeVisible: true, secondsVisible: true, borderColor: S.pal.border }},
  crosshair: {{ mode: 0 }},
}});
let first = null;
for (const s of S.series) {{
  const line = chart.addLineSeries({{
    color: s.color, lineWidth: s.width || 2, lineStyle: s.style || 0,
    priceScaleId: s.scale || 'right', title: s.name, lastValueVisible: true, priceLineVisible: false,
  }});
  line.setData(s.data);
  if (!first) first = line;
}}
if (first) {{
  for (const p of S.priceLines) first.createPriceLine({{ price: p.price, color: p.color, lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: p.title }});
  if (S.markers.length) first.setMarkers(S.markers);
}}
chart.timeScale().fitContent();
}}
</script>"""
    st.iframe(html, height=height + 28)
