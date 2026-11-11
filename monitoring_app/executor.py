"""Split mode, processes 2 and 3: one paper book per process (F-122).

    python executor.py ladder    # averaging ladder, +3 / -8, 3 adds (F-120) -- unchanged
    python executor.py hold      # hold book: bid/ask fills, stop -8, 120-min exit (F-126)

Needs the data service (`data_service.py`) running. Simulated fills only.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from monitor.executor import KINDS, Executor  # noqa: E402

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in KINDS:
        sys.exit(f"usage: python executor.py {{{'|'.join(KINDS)}}}")
    ex = Executor(sys.argv[1])
    print(f"executor {ex.kind}: hub {ex.client.url}, logs {ex.book.paths}", flush=True)
    try:
        asyncio.run(ex.run())
    except KeyboardInterrupt:
        pass
