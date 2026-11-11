"""Start the engine at boot, then the Streamlit server, in ONE process.

`streamlit run app.py` only executes the app when a browser opens a page, so
an engine created there would not scan (or paper-trade) with nobody watching.
Here the engine starts first; the pages pick up the same instance via
`monitor.engine.shared()`.
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from monitor.config import ConfigError  # noqa: E402
from monitor.engine import shared  # noqa: E402

from monitor.config import Settings  # noqa: E402

if Settings.from_env().mode != "split":  # split mode: data_service.py owns the engine (F-122)
    try:
        shared()
    except ConfigError as exc:  # the UI shows the same error on first page load
        print(f"engine not started: {exc}", file=sys.stderr)

from streamlit.web import cli  # noqa: E402

sys.argv = ["streamlit", "run", str(HERE / "app.py"), *sys.argv[1:]]
sys.exit(cli.main())
