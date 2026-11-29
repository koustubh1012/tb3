#!/usr/bin/env bash
# Start the browser UI on port 8080 (in tmux session "ui"). Open http://<robot-ip>:8080
tmux kill-session -t ui 2>/dev/null
tmux new-session -d -s ui "~/claude_driver/run.sh --web 2>&1 | tee /tmp/claude_ui.log"
sleep 6; tail -3 /tmp/claude_ui.log
