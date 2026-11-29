#!/usr/bin/env bash
# Start the Claude driver on the robot.
#   run.sh            terminal prompt
#   run.sh --web      browser UI on port 8080 (or use ui.sh to run it in tmux)
#   run.sh --manual   test motion primitives without Claude
source /opt/ros/jazzy/setup.bash
source ~/turtlebot3_ws/install/setup.bash
# Use the same ROS_DOMAIN_ID and model as the Pi's ~/.bashrc (non-interactive shells skip .bashrc).
export ROS_DOMAIN_ID="${ROS_DOMAIN_ID:-$(sed -n 's/^export ROS_DOMAIN_ID=\([0-9]*\).*/\1/p' ~/.bashrc | tail -1)}"
export TURTLEBOT3_MODEL="${TURTLEBOT3_MODEL:-burger}"
[ -f ~/.anthropic_env ] && . ~/.anthropic_env
exec ~/claude_venv/bin/python ~/claude_driver/claude_driver.py "$@"
