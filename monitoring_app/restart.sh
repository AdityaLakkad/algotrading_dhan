#!/usr/bin/env bash
# Kill and restart the IOF Live Monitor in a detached tmux session "iofmon".
# Used by cron at 08:00 so every day starts from a fresh process.
set -u
cd "$(dirname "$0")"
tmux kill-session -t iofmon 2>/dev/null
pkill -f "streamlit run app.py" 2>/dev/null   # any copy started outside tmux
pkill -f "python serve.py" 2>/dev/null
sleep 2
tmux new-session -d -s iofmon "./run.sh 2>&1 | tee -a restart.log"
echo "$(date '+%F %T') restarted" >> restart.log
