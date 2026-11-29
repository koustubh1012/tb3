# Claude driver

Drive the TurtleBot3 with plain-English commands ("go to the red bag", "drive a 0.5 m square"). Claude plans the moves through tool use; a ROS 2 node on the Pi carries them out with closed-loop control and its own safety checks.

Runs entirely on the robot. Needs bringup running and internet access (the hotspot is fine).

## How it works

```
prompt ──► Claude tool loop ──(tool calls)──► motion primitives ──► /cmd_vel (TwistStamped)
               ▲    (claude-opus-5-5)               │  ▲
               └──────── results, photos ◄──────────┘  └── /odom, /scan, Pi camera
```

Claude can't steer the wheels directly: each API call takes a second or more. It calls high-level tools, and the node runs each one at 20 Hz:

| Tool | What the node does |
|---|---|
| `move_straight(distance_m, speed_mps)` | Drives until odometry shows the distance covered; stops early for obstacles. |
| `rotate(angle_deg)` | Turns in place until the heading changes by that angle (positive = left). |
| `get_pose()` | Odometry x, y, heading. |
| `get_surroundings()` | Nearest lidar return front / left / right / back. |
| `distance_at(bearing_deg)` | Lidar distance in one direction. |
| `look()` | Camera photo with bearing ticks drawn on it, so Claude can read off how far to turn. |
| `stop()` | Zero velocity. |

Safety is enforced in the node, not left to Claude: speed and distance clamps (0.20 m/s, 2 m per move), a lidar stop at 0.22 m in the direction of travel, per-move timeouts, a 40-call cap per command, and zero velocity on any error, Stop, or exit. The lidar sits about 18 cm up, so it can miss low objects; Claude is told to fall back on the camera for those.

## Setup (on the Pi, once)

The `sudo` step has to be run by a person.

```bash
sudo apt install -y python3-venv python3-pip
python3 -m venv --system-site-packages ~/claude_venv   # system site-packages so rclpy and cv2 are visible
~/claude_venv/bin/pip install -r requirements.txt

# copy this folder to the robot
scp -r claude_driver turtlebot:~/        # from the laptop, in the repo root
ssh turtlebot 'chmod +x ~/claude_driver/*.sh'

# API key: keep it out of the repo and out of shell history
umask 077
read -rsp "Anthropic API key: " k; echo "export ANTHROPIC_API_KEY='$k'" > ~/.anthropic_env; unset k
```

## Run

Start bringup first (`ros2 launch turtlebot3_bringup robot.launch.py`, e.g. in a tmux session).

**Browser UI** (live camera, trace of Claude's reasoning and tool calls, prompt box, Stop button):

```bash
~/claude_driver/ui.sh                # starts it in tmux session "ui"
```

Then open `http://<robot-ip>:8080` (on the hotspot: `http://172.20.10.7:8080`). Stop button or Esc halts the robot. Anyone on the same network can open the page, so don't leave it running on a shared network.

**Terminal:**

```bash
~/claude_driver/run.sh               # type commands at "you>"; Ctrl-C stops a move
~/claude_driver/run.sh --manual      # fwd 0.2 / rot 90 / look / scan / range 0, no Claude
```

Only one driver can run at a time: they share the camera, and two would send conflicting `/cmd_vel`.

## Things we found

- **`/cmd_vel` is `TwistStamped`** on this Jazzy bringup. `--unstamped` switches to `Twist` if that ever changes.
- **Use `SingleThreadedExecutor`.** With rclpy's `MultiThreadedExecutor` on the Pi the node received only 20-40% of `/odom` messages, so moves aborted on stale data. The motion loops also hold zero velocity for up to 2 s if odometry is late, rather than aborting on one missed message.
- **Camera (Pi Camera Module 3, IMX708):** ROS's `camera_ros` crashes here. libcamera's IPA helper dies with `FATAL Serializer ... A list of V4L2 controls requires a ControlInfoMap`, because the ROS build's IPA module runs isolated (its signature doesn't verify). The node uses Ubuntu's libcamera through GStreamer instead (`libcamerasrc`, run with a clean environment so ROS's libcamera stays off the library path), writing JPEGs to `/dev/shm`.
- The 66° field of view is the spec for the standard lens; it hasn't been measured on this unit. If Claude keeps over- or under-turning toward things it sees, adjust `Camera.HFOV_DEG`.

## Files

- `claude_driver.py`: ROS node, tools, Claude loop, terminal and manual modes
- `web_ui.py`: browser UI (`--web`), stdlib HTTP server with MJPEG video and Server-Sent Events
- `run.sh`, `ui.sh`: launchers (read `ROS_DOMAIN_ID` from the Pi's `~/.bashrc`)
- `requirements.txt`
