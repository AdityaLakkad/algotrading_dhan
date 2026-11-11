#!/usr/bin/env bash
# Split mode (F-122): four processes in tmux session "${MONITOR_TMUX:-iofmon}", one window each.
#   data    data_service.py      Dhan feed / chain / candles / scoring / 5m scan -> local hub
#   ladder  executor.py ladder   averaging-ladder paper book (unchanged rule)
#   hold    executor.py hold     hold book: same ENTER scans, bid/ask fills, stop / 120-min exit (F-126)
#   ui      serve.py             Streamlit, reads the hub
# Each window restarts its process if it dies (books restore open positions from their CSVs).
# Nothing here can place an order.
set -euo pipefail
cd "$(dirname "$0")"
[ -x .venv/bin/streamlit ] || { echo "no .venv -- run ./run.sh once to create it" >&2; exit 1; }
S="${MONITOR_TMUX:-iofmon}"
export MONITOR_MODE=split
loop() {  # loop <logfile> <cmd...>
  printf 'export MONITOR_MODE=split; while true; do %s 2>&1 | tee -a %s; echo "$(date "+%%F %%T") exited, restarting in 3s" >> %s; sleep 3; done' "$2" "$1" "$1"
}
tmux new-session -d -s "$S" -n data "$(loop data_service.log '.venv/bin/python data_service.py')"
sleep 3  # let the hub bind before the clients start (they retry anyway)
tmux new-window -t "$S" -n ladder "$(loop executor_ladder.log '.venv/bin/python executor.py ladder')"
tmux new-window -t "$S" -n hold "$(loop executor_hold.log '.venv/bin/python executor.py hold')"
tmux new-window -t "$S" -n ui "$(loop restart.log "./run.sh $*")"
echo "split mode up in tmux session $S (tmux attach -t $S)"
