"""IOF Live Monitor -- Streamlit entry point.

    streamlit run app.py

Screens: the live decision board (views/live.py), today's full evaluation
history (views/history.py) and the historical analysis of the paper logs
(views/analysis.py). Paper trading (views/paper.py) and the hold
book (views/hold.py, split mode) simulate fills only -- nothing here can place an order.
"""

from __future__ import annotations

import sys
from pathlib import Path

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent))

st.set_page_config(page_title="IOF Live Monitor", page_icon="📈", layout="wide")

pg = st.navigation([
    st.Page("views/live.py", title="Live", icon="⚡", default=True),
    st.Page("views/paper.py", title="Paper trading", icon="💹", url_path="paper"),
    st.Page("views/hold.py", title="Hold book", icon="⏳", url_path="hold"),
    st.Page("views/analysis.py", title="Analysis", icon="🔍", url_path="analysis"),
    st.Page("views/history.py", title="Today's history", icon="🗂", url_path="history"),
])
pg.run()
