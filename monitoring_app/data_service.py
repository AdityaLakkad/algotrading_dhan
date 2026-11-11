"""Split mode, process 1 of 4: the data service (F-122).

Owns the Dhan WebSocket, the option chain, the candles, the baseline, the live
scoring and the 5m scan grid -- the same `Engine` as single mode, with NO book
in it (MONITOR_PAPER is forced off). Scans, ticks and market state go out on
the local hub (ws://127.0.0.1:MONITOR_HUB_PORT) to:

    python executor.py ladder    # process 2
    python executor.py hold      # process 3
    MONITOR_MODE=split python serve.py ...   # process 4, the UI

Nothing here can place an order.
"""

from __future__ import annotations

import asyncio
import dataclasses
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from monitor.config import Settings  # noqa: E402
from monitor.engine import Engine  # noqa: E402
from monitor.hub import Hub  # noqa: E402


def main() -> None:
    s = dataclasses.replace(Settings.from_env(), paper=False, mode="split")
    engine = Engine(s, hub=Hub(port=s.hub_port))
    print(f"data service: hub on ws://127.0.0.1:{s.hub_port}", flush=True)
    asyncio.run(engine._main())


if __name__ == "__main__":
    main()
