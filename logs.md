# Project log

Newest entries first. Each entry: date, who, what changed, and what's still open.

---

## 2026-11-28 — Ramsha
- Added `claude_driver/`: drive the robot from plain-English prompts through the Claude API (tool use, `claude-opus-5-5`). Claude calls tools (`move_straight`, `rotate`, `look`, `distance_at`, ...); the node runs them closed-loop on `/odom` with a lidar stop at 0.22 m. Browser UI on port 8080 with live camera, Claude's trace and a Stop button. Setup and run steps are in `claude_driver/README.md`.
- Tested on the robot: manual moves land within 5 mm / 0.4°; Claude drove "forward 30 cm, turn around, come back" and ended about 1 cm from the start.
- Found: `/cmd_vel` is `TwistStamped` on this bringup. rclpy's `MultiThreadedExecutor` dropped most `/odom` messages on the Pi; switched to `SingleThreadedExecutor`.
- Found: the Pi has a Camera Module 3 (IMX708). ROS's `camera_ros` crashes (isolated IPA module, `ControlInfoMap` FATAL), so the driver uses Ubuntu's libcamera via GStreamer instead.
- Pi changes: installed `python3-venv` and `python3-pip`; venv at `~/claude_venv`; API key in `~/.anthropic_env` (chmod 600, loaded from `~/.bashrc`).
- **Open:** the Pi's `~/.bashrc` now has `ROS_DOMAIN_ID=47`, not 30 as in the guide, `Dockerfile` and `compose.yaml`. I didn't change it (it was 47 when I started), but the laptop container won't see the robot until they match. Whoever changed it: please set it back or update every place listed in `CLAUDE.md`.
- **Open:** "go to the red bag" not yet confirmed end to end; camera field of view (66°) not measured.

## 2026-10-17 — Tanay
- Added Option C (macOS laptop + Ubuntu 24.04 VM, VMware Fusion) to `setup-guide.md` section 1, with placeholders and my VM (`cortex`) as the example. Native ROS 2 Jazzy in the VM, no Docker needed.

## 2026-10-09 — Jimmy
- Section 4: `robot.launch.py` running on the Pi; laptop container sees all robot topics over the hotspot (`/odom`, `/scan`, `/cmd_vel`, `/imu`, ...).
- LiDAR confirmed as **LDS-02** (no sticker on the unit). With the wrong `LDS_MODEL`, bringup started the LDS-01 driver (`hlds_laser_publisher`) and `/scan` stayed silent. With `LDS-02`, `ld08_driver` publishes ranges. Tip: `ros2 topic info /scan -v` shows which driver is running.
- RViz (`ros2 launch turtlebot3_bringup rviz2.launch.py` in the container) shows the robot model and live LiDAR scan.
- Section 5: mapped the room with Cartographer + teleop; saved as `maps/Jimmys_room.{pgm,yaml}` (125×111 @ 0.05 m, about 6.3 × 5.6 m, closed outline). `maps/` is git-ignored, so the map lives only on this laptop.
- Nav2 started with `navigation2.launch.py map:=/root/maps/Jimmys_room.yaml`; amcl, planner, controller, bt_navigator and waypoint_follower all up.
  - Gotcha: when switching from mapping to Nav2, make sure Cartographer is fully stopped. A leftover `cartographer_occupancy_grid_node` keeps publishing `/map` alongside `map_server`. Check with `ros2 topic info /map -v` (should show 1 publisher). Also close teleop: it publishes zero `cmd_vel` continuously and fights Nav2.
- **Open:** set initial pose and run waypoint following in RViz; SW1/SW2 motor test result. Friends who already started the container need `git pull && docker compose up -d`.

## 2026-10-04 — Jimmy
- Set up this repo with `CLAUDE.md`, `logs.md` and `.gitignore` (ignores `maps/` and colcon build output), and published it as a private GitHub repo: https://github.com/koustubh1012/tb3
- Updated `setup-guide.md` 1B to point to the repo root instead of a `docker/` folder, and to say "clone" instead of "copy".
- Guide section 1B on the laptop (Ubuntu 26.04):
  - Installed `docker.io` + `docker-compose-v2` and added the user to the `docker` group.
  - Started `sudo docker compose up -d --build`, since the group needs a re-login to take effect.
- Build finished; `tb3` container (image `tb3-jazzy`) is up.
- Gotcha: logging out did **not** apply the new `docker` group. User lingering is enabled (`loginctl show-user $USER -p Linger`), so the systemd user manager from boot survives logout and terminals inherit the old groups. Fix: reboot. Until then, use `sudo docker ...`.
- Verified inside the container: `ROS_DOMAIN_ID=30`, `TURTLEBOT3_MODEL=burger`, `DISPLAY=:0`; turtlebot3_*, cartographer_ros and nav2_bringup packages present.
- Rebooted: `docker` now works without sudo; `tb3` came back up on its own.
- Bug fixed: RViz hung on its splash screen (`failed to load driver: iris`) because the container had no GPU access. Added `devices: /dev/dri` to `compose.yaml`; RViz now runs with OpenGL 4.6 on the Intel iGPU. Added this and the lingering gotcha to the guide's Common problems table.
- **Section 1B done.**
- Section 2a/2b: flashed Ubuntu Server 24.04 (hostname `turtlebot`, SSH password auth). First flash never joined Wi-Fi: the iPhone hotspot name had a curly apostrophe. Renamed the phone hotspot to `koustubhiPhone` and reflashed; the Pi joined at `172.20.10.7`, `turtlebot.local` resolves, SSH port open. Added the apostrophe gotcha to guide 2b.
- Pi: Ubuntu 24.04.5 aarch64, 4 GB RAM, 16 GB SD (12 GB free). Section 2c done: auto-updates off, sleep targets masked, 2 GB `/swapfile` in fstab, verified after reboot.
- Section 2d done: ROS 2 Jazzy ros-base on the Pi; `colcon build` of the robot workspace finished 8/8 packages in 4m37s.
  - Bug fixed in guide: the build failed on missing `urdf`, because ros-base plus the guide's apt list isn't enough. Added a `rosdep install` step to 2d. `rosdep` itself was missing because `ros-dev-tools` hadn't been installed, so the guide now says to install it explicitly (not Ubuntu's `python3-rosdep2`).
- 2e in progress: `ROS_DOMAIN_ID=30` and `TURTLEBOT3_MODEL=burger` are in the Pi's `~/.bashrc`.
  - Found that `ros-jazzy-ros-base` had never actually installed (`ros2: command not found`). Installing it failed: `liblz4-dev`/`libzstd-dev` unmet dependencies. Cause: the Pi image's `ubuntu.sources` lacked `noble-updates`. Added it, ran `full-upgrade`, and ros-base installed. Added a check to guide 2c and two rows to Common problems.
- Section 2e done: udev rule `99-turtlebot3-cdc.rules` installed; Pi env is `ROS_DOMAIN_ID=30`, `TURTLEBOT3_MODEL=burger`, `LDS_MODEL=LDS-02`.
- Section 3: flashed OpenCR R1.0 with `burger` firmware V230127R1 (CRC OK, jump_to_fw OK).
