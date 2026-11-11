"""Settings, strategy thresholds and credentials for the monitor.

Thresholds are READ from the trading repo's `config/framework.yaml`
(`strategy_params.iof`) so the monitor scores with exactly the numbers the
strategy uses -- it never writes that file, and it never imports framework
code. Point `MONITOR_PARAMS_FILE` elsewhere to decouple completely.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from typing import Any

import yaml

APP_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = APP_DIR.parent

_REQUIRED = (
    "regime", "dq", "events", "oi_guard", "dims", "clusters", "tiers",
    "conviction", "antitrap", "targets", "context", "weights", "indices",
)


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    underlying: str = "NIFTY"
    underlying_scrip: int = 13
    vix_security_id: str = "21"
    ws_strike_width: int = 10  # CE+PE legs within +/- this many strikes of ATM
    score_every_s: float = 1.0  # live re-evaluation cadence
    history_every_s: float = 5.0  # persist cadence (plus every verdict change)
    candle_every_s: float = 15.0
    data_dir: Path = APP_DIR / "data"
    params_file: Path = REPO_DIR / "config" / "framework.yaml"
    env_file: Path = REPO_DIR / ".dhan_env"
    baseline_source: str = "own"  # "own" | "framework" (read state/session_<day>.json)
    # paper book (paper.py) -- operator 2026-10-05: +3 / -8, 3 adds, 4th stop flat
    paper: bool = True
    paper_target_pts: float = 3.0
    paper_stop_pts: float = 8.0
    paper_max_adds: int = 3
    paper_lots: int = 0  # 0 -> strategy_params.iof.ladder.lots
    paper_last_entry: time = time(15, 15)
    paper_eod_flat: time = time(15, 25)
    paper_log_dir: Path = REPO_DIR / "logs" / "streamlit"
    # split mode (F-122): data service + one process per executor + the UI, via hub.py
    mode: str = "single"  # "single" (everything in serve.py) | "split"
    hub_port: int = 8765
    # hold book (hold.py, F-126): ENTER scans, bought at the ask, no averaging, sold at the bid
    hold_stop_pts: float = 8.0
    hold_minutes: float = 120.0  # F-126 grid: plateau 75 min .. EOD, 120 = its middle
    hold_lots: int = 0  # 0 -> strategy_params.iof.ladder.lots

    @classmethod
    def from_env(cls) -> Settings:
        e = os.environ
        return cls(
            underlying=e.get("MONITOR_UNDERLYING", "NIFTY"),
            ws_strike_width=int(e.get("MONITOR_WS_WIDTH", "10")),
            score_every_s=float(e.get("MONITOR_SCORE_EVERY_S", "1.0")),
            history_every_s=float(e.get("MONITOR_HISTORY_EVERY_S", "5.0")),
            candle_every_s=float(e.get("MONITOR_CANDLE_EVERY_S", "15.0")),
            data_dir=Path(e.get("MONITOR_DATA_DIR", str(APP_DIR / "data"))),
            params_file=Path(e.get("MONITOR_PARAMS_FILE", str(REPO_DIR / "config" / "framework.yaml"))),
            env_file=Path(e.get("MONITOR_ENV_FILE", str(REPO_DIR / ".dhan_env"))),
            baseline_source=e.get("MONITOR_BASELINE_SOURCE", "own"),
            paper=e.get("MONITOR_PAPER", "1") not in ("0", "false", "off"),
            paper_target_pts=float(e.get("MONITOR_PAPER_TARGET", "3")),
            paper_stop_pts=float(e.get("MONITOR_PAPER_STOP", "8")),
            paper_max_adds=int(e.get("MONITOR_PAPER_MAX_ADDS", "3")),
            paper_lots=int(e.get("MONITOR_PAPER_LOTS", "0")),
            paper_last_entry=time.fromisoformat(e.get("MONITOR_PAPER_LAST_ENTRY", "15:15")),
            paper_eod_flat=time.fromisoformat(e.get("MONITOR_PAPER_EOD", "15:25")),
            paper_log_dir=Path(e.get("MONITOR_PAPER_LOG_DIR", str(REPO_DIR / "logs" / "streamlit"))),
            mode=e.get("MONITOR_MODE", "single"),
            hub_port=int(e.get("MONITOR_HUB_PORT", "8765")),
            hold_stop_pts=float(e.get("MONITOR_HOLD_STOP", "8")),
            hold_minutes=float(e.get("MONITOR_HOLD_MINUTES", "120")),
            hold_lots=int(e.get("MONITOR_HOLD_LOTS", "0")),
        )



def load_params(s: Settings) -> dict[str, Any]:
    if not s.params_file.exists():
        raise ConfigError(f"params file not found: {s.params_file}")
    raw = yaml.safe_load(s.params_file.read_text(encoding="utf-8")) or {}
    cfg = raw.get("strategy_params", {}).get("iof", raw)
    missing = [k for k in _REQUIRED if k not in cfg]
    if missing:
        raise ConfigError(f"IOF params incomplete in {s.params_file}: missing {', '.join(missing)}")
    idx = cfg["indices"].get(s.underlying)
    if not idx or "d11_threshold_pct" not in idx or "lot_size" not in idx:
        raise ConfigError(f"indices.{s.underlying} needs d11_threshold_pct and lot_size")
    return dict(cfg)


def load_credentials(s: Settings) -> tuple[str, str]:
    """(client_id, access_token) from the environment, else the repo's .dhan_env."""
    vals = {k: os.environ[k] for k in ("DHAN_CLIENT_ID", "DHAN_ACCESS_TOKEN") if os.environ.get(k)}
    if len(vals) < 2 and s.env_file.exists():
        for line in s.env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.removeprefix("export ").split("=", 1)
            vals.setdefault(k.strip(), v.strip().strip("'\""))
    cid, tok = vals.get("DHAN_CLIENT_ID"), vals.get("DHAN_ACCESS_TOKEN")
    if not cid or not tok:
        raise ConfigError(f"DHAN_CLIENT_ID / DHAN_ACCESS_TOKEN not set (env or {s.env_file})")
    return cid, tok
