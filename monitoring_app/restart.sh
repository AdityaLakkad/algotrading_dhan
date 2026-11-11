#!/usr/bin/env bash
# Kill and restart the IOF Live Monitor in a detached tmux session "iofmon".
# Used by cron at 08:00 so every day starts from a fresh process.
# MONITOR_MODE=split (default since F-122): data service + ladder + hold executors + UI, see run_split.sh.
# MONITOR_MODE=single: the old one-process monitor (engine + ladder book + UI in serve.py).
set -u
cd "$(dirname "$0")"
tmux kill-session -t iofmon 2>/dev/null
pkill -f "streamlit run app.py" 2>/dev/null   # any copy started outside tmux
pkill -f "python serve.py" 2>/dev/null
pkill -f "python data_service.py" 2>/dev/null
pkill -f "python executor.py" 2>/dev/null
sleep 2
if [ "${MONITOR_MODE:-split}" = "split" ]; then
  ./run_split.sh
else
  tmux new-session -d -s iofmon "./run.sh 2>&1 | tee -a restart.log"
fi
echo "$(date '+%F %T') restarted (${MONITOR_MODE:-split})" >> restart.log
