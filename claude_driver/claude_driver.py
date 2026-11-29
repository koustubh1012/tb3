#!/usr/bin/env python3
"""Drive a TurtleBot3 Burger from plain-English prompts using Claude tool use.

Claude plans; this node executes closed-loop motion primitives on /odom with a
lidar safety check on /scan, publishing geometry_msgs/TwistStamped on /cmd_vel.

Usage (on the robot, with bringup running) - see README.md:
    run.sh             terminal prompt (Ctrl-C stops a move)
    run.sh --web       browser UI on port 8080
    run.sh --manual    test primitives without Claude
"""

import argparse
import base64
import glob
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time

import cv2

import rclpy
from rclpy.executors import ExternalShutdownException, SingleThreadedExecutor
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from geometry_msgs.msg import Twist, TwistStamped
from nav_msgs.msg import Odometry
from sensor_msgs.msg import LaserScan

# ---- Burger limits and safety settings ------------------------------------
MAX_LIN = 0.20          # m/s (hardware max 0.22)
MIN_LIN = 0.03
MAX_ANG = 1.5           # rad/s (hardware max 2.84)
MIN_ANG = 0.15
MAX_DIST = 2.0          # m per move_straight call
STOP_DIST = 0.22        # m: halt if an obstacle is this close in the direction of travel
RATE_HZ = 20
MAX_TOOL_CALLS = 40     # per prompt
SENSOR_STALE_S = 1.0

MODEL = "claude-opus-5-5"


def norm_angle(a):
    return math.atan2(math.sin(a), math.cos(a))


def yaw_from_quat(q):
    return math.atan2(2.0 * (q.w * q.z + q.x * q.y), 1.0 - 2.0 * (q.y * q.y + q.z * q.z))


class StopRequested(Exception):
    pass


class Camera:
    """Pi Camera Module 3 (IMX708) via Ubuntu's libcamera + GStreamer.

    ROS's bundled libcamera crashes on this Pi, so a background gst-launch writes
    JPEG frames to RAM and look() reads the newest complete one.
    """
    W, H = 768, 432          # 16:9 keeps the sensor's full horizontal field of view
    HFOV_DEG = 66.0          # Camera Module 3 standard lens
    DIR = "/dev/shm/claude_cam"

    def __init__(self):
        shutil.rmtree(self.DIR, ignore_errors=True)
        os.makedirs(self.DIR)
        # Clean env: keep ROS's libcamera off the library path.
        env = {"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "/tmp")}
        cmd = ["gst-launch-1.0", "-q", "libcamerasrc", "!",
               f"video/x-raw,width={self.W},height={self.H}", "!",
               "videorate", "!", "video/x-raw,framerate=10/1", "!",
               "videoconvert", "!", "jpegenc", "quality=85", "!",
               "multifilesink", f"location={self.DIR}/f_%06d.jpg", "max-files=4"]
        self._log = open("/tmp/claude_cam.log", "w")
        self.proc = subprocess.Popen(cmd, env=env, stdout=self._log, stderr=subprocess.STDOUT)
        self.focal_px = (self.W / 2) / math.tan(math.radians(self.HFOV_DEG / 2))

    def frame(self):
        if self.proc.poll() is not None:
            raise RuntimeError("camera process exited - see /tmp/claude_cam.log")
        files = sorted(glob.glob(f"{self.DIR}/f_*.jpg"))
        # newest file may still be mid-write; take the one before it
        for path in reversed(files[:-1]):
            if time.time() - os.path.getmtime(path) > 2.0:
                break
            img = cv2.imread(path)
            if img is not None:
                return img
        raise RuntimeError("no fresh camera frame")

    def jpeg_bytes(self):
        """Newest complete JPEG as raw bytes (for the live video stream)."""
        files = sorted(glob.glob(f"{self.DIR}/f_*.jpg"))
        for path in reversed(files[:-1]):
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except FileNotFoundError:
                continue  # rotated out by multifilesink
            if data.endswith(b"\xff\xd9"):
                return data
        return None

    def x_for_bearing(self, bearing_deg):
        return int(round(self.W / 2 - self.focal_px * math.tan(math.radians(bearing_deg))))

    def annotated(self):
        img = self.frame()
        for b in range(-30, 31, 10):
            x = self.x_for_bearing(b)
            for y0, y1 in ((0, 16), (self.H - 16, self.H)):
                cv2.line(img, (x, y0), (x, y1), (0, 0, 0), 4)
                cv2.line(img, (x, y0), (x, y1), (255, 255, 255), 2)
            label = "0" if b == 0 else f"{b:+d}"
            org = (x - 6 * len(label), 34)
            cv2.putText(img, label, org, cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 0), 4, cv2.LINE_AA)
            cv2.putText(img, label, org, cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1, cv2.LINE_AA)
        return img

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()


class Robot(Node):
    def __init__(self, stamped=True):
        super().__init__("claude_driver")
        self.stamped = stamped
        msg_type = TwistStamped if stamped else Twist
        self.cmd_pub = self.create_publisher(msg_type, "/cmd_vel", 10)
        self.create_subscription(Odometry, "/odom", self._on_odom, 10)
        self.create_subscription(LaserScan, "/scan", self._on_scan, qos_profile_sensor_data)
        self._lock = threading.Lock()
        self._pose = None      # (x, y, yaw, t)
        self._scan = None      # (LaserScan, t)
        self.abort = threading.Event()   # set by the UI's Stop button
        self.camera = None

    # ---- sensor callbacks
    def _on_odom(self, msg):
        p = msg.pose.pose
        with self._lock:
            self._pose = (p.position.x, p.position.y, yaw_from_quat(p.orientation), time.monotonic())

    def _on_scan(self, msg):
        with self._lock:
            self._scan = (msg, time.monotonic())

    def pose(self):
        with self._lock:
            p = self._pose
        if p is None or time.monotonic() - p[3] > SENSOR_STALE_S:
            raise RuntimeError("no fresh /odom data - is bringup running?")
        return p[:3]

    def fresh_pose(self, max_age=0.25, hold_s=2.0):
        """Pose no older than max_age. If odom is late, hold zero velocity and wait up to hold_s."""
        t0 = time.monotonic()
        held = False
        while True:
            with self._lock:
                p = self._pose
            if p is not None and time.monotonic() - p[3] <= max_age:
                return p[:3]
            if time.monotonic() - t0 > hold_s:
                raise RuntimeError("lost /odom for over 2 s - robot stopped")
            if not held:
                self.send(0.0, 0.0)
                held = True
            time.sleep(0.02)

    def sectors(self):
        """Nearest obstacle (m) in front/left/right/back; None means nothing seen."""
        with self._lock:
            s = self._scan
        if s is None or time.monotonic() - s[1] > SENSOR_STALE_S:
            raise RuntimeError("no fresh /scan data - is the lidar running?")
        scan = s[0]
        bounds = {"front": (-20, 20), "left": (70, 110), "right": (-110, -70), "back": (160, 200)}
        out = {k: None for k in bounds}
        for i, r in enumerate(scan.ranges):
            if not math.isfinite(r) or r < max(scan.range_min, 0.05) or r > scan.range_max:
                continue
            deg = math.degrees(norm_angle(scan.angle_min + i * scan.angle_increment))
            for name, (lo, hi) in bounds.items():
                d = deg % 360 if name == "back" else deg
                if lo <= d <= hi and (out[name] is None or r < out[name]):
                    out[name] = r
        return out

    def range_at(self, bearing_deg, half_width_deg=4.0):
        """Nearest lidar return within +/-half_width of a bearing (0 = ahead, + = left)."""
        with self._lock:
            s = self._scan
        if s is None or time.monotonic() - s[1] > SENSOR_STALE_S:
            raise RuntimeError("no fresh /scan data - is the lidar running?")
        scan = s[0]
        best = None
        for i, r in enumerate(scan.ranges):
            if not math.isfinite(r) or r < max(scan.range_min, 0.05) or r > scan.range_max:
                continue
            deg = math.degrees(norm_angle(scan.angle_min + i * scan.angle_increment))
            if abs(math.degrees(norm_angle(math.radians(deg - bearing_deg)))) <= half_width_deg:
                best = r if best is None else min(best, r)
        return best

    # ---- commands
    def send(self, v, w):
        t = Twist()
        t.linear.x = float(v)
        t.angular.z = float(w)
        if self.stamped:
            m = TwistStamped()
            m.header.stamp = self.get_clock().now().to_msg()
            m.header.frame_id = "base_link"
            m.twist = t
            self.cmd_pub.publish(m)
        else:
            self.cmd_pub.publish(t)

    def stop(self):
        for _ in range(3):
            self.send(0.0, 0.0)
            time.sleep(0.02)

    # ---- motion primitives
    def move_straight(self, distance_m, speed_mps):
        distance_m = max(-MAX_DIST, min(MAX_DIST, float(distance_m)))
        speed = max(MIN_LIN, min(MAX_LIN, abs(float(speed_mps))))
        sign = 1.0 if distance_m >= 0 else -1.0
        target = abs(distance_m)
        x0, y0, _ = self.fresh_pose()
        timeout = target / speed * 2.0 + 3.0
        t0 = time.monotonic()
        travelled, reason = 0.0, "reached target"
        try:
            while True:
                x, y, _ = self.fresh_pose()
                travelled = math.hypot(x - x0, y - y0)
                remaining = target - travelled
                if remaining <= 0.01:
                    break
                if self.abort.is_set():
                    reason = "stopped by user"
                    break
                near = self.sectors()["front" if sign > 0 else "back"]
                if near is not None and near < STOP_DIST:
                    reason = f"stopped early: obstacle {near:.2f} m {'ahead' if sign > 0 else 'behind'}"
                    break
                if time.monotonic() - t0 > timeout:
                    reason = "stopped: timed out"
                    break
                v = min(speed, max(MIN_LIN, 1.5 * remaining))
                self.send(sign * v, 0.0)
                time.sleep(1.0 / RATE_HZ)
        finally:
            self.stop()
        time.sleep(0.2)
        x, y, _ = self.fresh_pose()
        travelled = math.hypot(x - x0, y - y0)
        return {"requested_m": round(distance_m, 3), "moved_m": round(sign * travelled, 3), "result": reason,
                "pose": self.pose_dict()}

    def rotate(self, angle_deg):
        angle = math.radians(max(-360.0, min(360.0, float(angle_deg))))
        _, _, last = self.fresh_pose()
        turned = 0.0
        timeout = abs(angle) / 0.5 + 3.0
        t0 = time.monotonic()
        reason = "reached target"
        try:
            while True:
                _, _, yaw = self.fresh_pose()
                turned += norm_angle(yaw - last)
                last = yaw
                remaining = angle - turned
                if abs(remaining) < math.radians(1.5):
                    break
                if self.abort.is_set():
                    reason = "stopped by user"
                    break
                if time.monotonic() - t0 > timeout:
                    reason = "stopped: timed out"
                    break
                w = max(MIN_ANG, min(MAX_ANG, 2.0 * abs(remaining)))
                self.send(0.0, math.copysign(w, remaining))
                time.sleep(1.0 / RATE_HZ)
        finally:
            self.stop()
        time.sleep(0.2)
        _, _, yaw = self.fresh_pose()
        turned += norm_angle(yaw - last)
        return {"requested_deg": round(math.degrees(angle), 1), "turned_deg": round(math.degrees(turned), 1),
                "result": reason, "pose": self.pose_dict()}

    def pose_dict(self):
        x, y, yaw = self.pose()
        return {"x_m": round(x, 3), "y_m": round(y, 3), "heading_deg": round(math.degrees(yaw), 1)}

    def surroundings(self):
        s = self.sectors()
        return {f"{k}_m": (round(v, 2) if v is not None else "clear (nothing within range)") for k, v in s.items()}


# ---- Claude tool definitions ----------------------------------------------
TOOLS = [
    {
        "name": "move_straight",
        "description": "Drive straight forward (positive distance) or backward (negative). Blocks until done. "
                       f"Distance is clamped to +/-{MAX_DIST} m and speed to {MIN_LIN}-{MAX_LIN} m/s. Stops early "
                       f"if an obstacle is closer than {STOP_DIST} m in the direction of travel. Returns how far "
                       "the robot actually moved and why it stopped.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "distance_m": {"type": "number", "description": "Meters; negative reverses."},
                "speed_mps": {"type": "number", "description": f"Meters per second, {MIN_LIN}-{MAX_LIN}. Use 0.15 unless told otherwise."},
            },
            "required": ["distance_m", "speed_mps"],
            "additionalProperties": False,
        },
    },
    {
        "name": "rotate",
        "description": "Turn in place by an angle in degrees. Positive turns left (counter-clockwise), negative "
                       "turns right. Clamped to +/-360. Returns the angle actually turned.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {"angle_deg": {"type": "number"}},
            "required": ["angle_deg"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_pose",
        "description": "Current odometry pose: x and y in meters and heading in degrees (0 = the direction the "
                       "robot faced at startup, positive = counter-clockwise).",
        "strict": True,
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    },
    {
        "name": "get_surroundings",
        "description": "Nearest lidar obstacle distance in meters in four sectors: front (+/-20 deg), left, "
                       "right and back (each +/-20 deg around its direction).",
        "strict": True,
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    },
    {
        "name": "stop",
        "description": "Stop all motion immediately.",
        "strict": True,
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    },
    {
        "name": "look",
        "description": f"Take a photo with the forward-facing camera (horizontal field of view about "
                       f"{Camera.HFOV_DEG:.0f} degrees, so about +/-{Camera.HFOV_DEG / 2:.0f} degrees either side "
                       "of straight ahead). White ticks along the top and bottom edges are labeled with bearings "
                       "in degrees: 0 is straight ahead, positive is to the LEFT, matching rotate(). To face "
                       "something, read its bearing off the ticks and rotate by that amount.",
        "strict": True,
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    },
    {
        "name": "distance_at",
        "description": "Lidar distance in meters to the nearest thing within +/-4 degrees of a bearing "
                       "(0 = straight ahead, positive = left). The lidar sits about 18 cm above the floor, so "
                       "low objects (a bag lying flat, a shoe) may not show up; it then reports whatever is "
                       "behind them, or nothing.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {"bearing_deg": {"type": "number"}},
            "required": ["bearing_deg"],
            "additionalProperties": False,
        },
    },
]

SYSTEM = f"""You control a TurtleBot3 Burger, a small two-wheeled differential-drive robot, through the tools provided.
The user gives commands in plain English. Turn each command into a short sequence of tool calls, then reply with one or two plain sentences saying what the robot did.

- Distances are in meters and angles in degrees; positive rotation is to the left.
- Every motion tool blocks until the move ends and reports what actually happened. If a move stopped early, account for it before continuing; don't assume the plan succeeded.
- For commands like "go until something is in the way", call get_surroundings, then move up to the free distance minus about 0.3 m, in steps of at most {MAX_DIST} m.
- Use speed 0.15 m/s unless the user asks for faster or slower.
- If a command is unclear, physically impossible, or unsafe (for example driving into a reported obstacle), don't move. Say why instead.
- Shapes are fine: a square is four rounds of move then a 90 degree turn.

Going to an object you can see (for example "go to the red bag"):
1. look(). If the object isn't in view, rotate about 50 degrees (the camera sees about 66 degrees) and look() again. After a full turn with no sighting, say so and stop.
2. When you see it, read its bearing from the ticks at its horizontal center and rotate by that bearing so it is straight ahead.
3. Estimate the distance: call distance_at(0) and compare it with how far the object looks in the photo. If the lidar distance is clearly farther than the object (the object is too low for the lidar), trust your visual estimate instead.
4. Drive toward it in steps of at most 0.6 m, calling look() after each step to re-center it (small rotates) and re-estimate the distance.
5. Stop about 0.3 m in front of it, then confirm with one last look(). If it leaves the view, search again starting with small turns.
If more than one object matches, go to the nearest and mention the others."""


def run_tool(robot, name, args):
    if name == "move_straight":
        return robot.move_straight(args["distance_m"], args["speed_mps"])
    if name == "rotate":
        return robot.rotate(args["angle_deg"])
    if name == "get_pose":
        return robot.pose_dict()
    if name == "get_surroundings":
        return robot.surroundings()
    if name == "stop":
        robot.stop()
        return {"result": "stopped"}
    if name == "look":
        if robot.camera is None:
            raise RuntimeError("camera is not running")
        img = robot.camera.annotated()
        ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if not ok:
            raise RuntimeError("could not encode camera frame")
        cv2.imwrite("/tmp/claude_look.jpg", img)  # last view, for debugging
        return [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                         "data": base64.standard_b64encode(jpg.tobytes()).decode()}},
            {"type": "text", "text": json.dumps({"pose": robot.pose_dict(),
                                                 "note": "tick labels = bearing in degrees, positive = left"})},
        ]
    if name == "distance_at":
        b = float(args["bearing_deg"])
        r = robot.range_at(b)
        return {"bearing_deg": round(b, 1),
                "distance_m": round(r, 2) if r is not None else "no lidar return in that direction"}
    raise ValueError(f"unknown tool {name}")


def console_emit(kind, **d):
    """Default trace sink for the terminal UI."""
    if kind == "claude":
        print(f"claude> {d['text']}")
    elif kind == "thinking":
        print(f"  (thinking) {d['text']}")
    elif kind == "tool_call":
        print(f"  -> {d['name']}({json.dumps(d['input'])})")
    elif kind == "tool_result":
        print("     [photo saved to /tmp/claude_look.jpg]" if d.get("image") else f"     {json.dumps(d['result'])}")
    elif kind in ("error", "stopped", "notice"):
        print(f"  [{kind}] {d['text']}")


def claude_turn(client, robot, messages, prompt, emit=console_emit):
    """Run one user prompt through the tool loop.

    Mutates `messages` append-only. Every tool_use always gets a tool_result,
    even when the Stop button interrupts, so the history stays valid.
    """
    robot.abort.clear()
    messages.append({"role": "user", "content": prompt})
    emit("user", text=prompt)
    calls = 0
    while True:
        if robot.abort.is_set():
            emit("stopped", text="Stopped by user.")
            return
        emit("waiting", text="Asking Claude...")
        resp = client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            thinking={"type": "adaptive", "display": "summarized"},
            output_config={"effort": "low"},
            system=SYSTEM,
            tools=TOOLS,
            messages=messages,
        )
        messages.append({"role": "assistant", "content": resp.content})

        for block in resp.content:
            if block.type == "thinking" and (block.thinking or "").strip():
                emit("thinking", text=block.thinking.strip())
            elif block.type == "text" and block.text.strip():
                emit("claude", text=block.text.strip())

        if resp.stop_reason == "refusal":
            robot.stop()
            emit("error", text="Claude declined this request.")
            return
        if resp.stop_reason != "tool_use":
            if resp.stop_reason == "max_tokens":
                emit("error", text="Claude's response was cut off.")
            emit("done", text="")
            return

        results = []
        for block in resp.content:
            if block.type != "tool_use":
                continue
            if robot.abort.is_set():
                results.append({"type": "tool_result", "tool_use_id": block.id, "is_error": True,
                                "content": "Not run: the user pressed Stop. The robot is stopped."})
                continue
            calls += 1
            if calls > MAX_TOOL_CALLS:
                robot.stop()
                results.append({"type": "tool_result", "tool_use_id": block.id, "is_error": True,
                                "content": "Tool-call limit for this command reached. Robot stopped. Report to the user."})
                continue
            emit("tool_call", name=block.name, input=block.input)
            try:
                out = run_tool(robot, block.name, block.input)
                if isinstance(out, list):  # content blocks (camera image + text)
                    img = next(b["source"]["data"] for b in out if b["type"] == "image")
                    emit("tool_result", name=block.name, image=img)
                    results.append({"type": "tool_result", "tool_use_id": block.id, "content": out})
                else:
                    emit("tool_result", name=block.name, result=out)
                    results.append({"type": "tool_result", "tool_use_id": block.id, "content": json.dumps(out)})
            except Exception as e:  # sensor dropout, bad args
                robot.stop()
                emit("error", text=f"{block.name} failed: {e}")
                results.append({"type": "tool_result", "tool_use_id": block.id, "is_error": True, "content": str(e)})
        messages.append({"role": "user", "content": results})
        if robot.abort.is_set():
            robot.stop()
            emit("stopped", text="Stopped by user.")
            return


def manual_loop(robot):
    print("manual mode: fwd <m> [speed] | rot <deg> | pose | scan | look | range <deg> | quit")
    while True:
        try:
            line = input("manual> ").strip().split()
        except EOFError:
            return
        if not line:
            continue
        try:
            cmd = line[0]
            if cmd == "quit":
                return
            elif cmd == "fwd":
                print(robot.move_straight(float(line[1]), float(line[2]) if len(line) > 2 else 0.15))
            elif cmd == "rot":
                print(robot.rotate(float(line[1])))
            elif cmd == "pose":
                print(robot.pose_dict())
            elif cmd == "scan":
                print(robot.surroundings())
            elif cmd == "look":
                run_tool(robot, "look", {})
                print("saved /tmp/claude_look.jpg")
            elif cmd == "range":
                print(run_tool(robot, "distance_at", {"bearing_deg": float(line[1])}))
            else:
                print("unknown command")
        except KeyboardInterrupt:
            robot.stop()
            print("\nstopped")
        except Exception as e:
            robot.stop()
            print(f"error: {e}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--manual", action="store_true", help="test primitives without Claude")
    ap.add_argument("--unstamped", action="store_true", help="publish Twist instead of TwistStamped")
    ap.add_argument("--web", action="store_true", help="serve the browser UI instead of the terminal prompt")
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args()

    rclpy.init()
    robot = Robot(stamped=not args.unstamped)
    try:
        robot.camera = Camera()
    except Exception as e:
        print(f"warning: camera unavailable ({e}); look() will fail")
    executor = SingleThreadedExecutor()
    executor.add_node(robot)
    def spin():
        try:
            executor.spin()
        except ExternalShutdownException:
            pass

    spin_thread = threading.Thread(target=spin, daemon=True)
    spin_thread.start()

    try:
        t0 = time.monotonic()
        while True:  # wait for sensors
            try:
                robot.pose(); robot.sectors()
                break
            except RuntimeError as e:
                if time.monotonic() - t0 > 10:
                    sys.exit(f"error: {e}")
                time.sleep(0.2)
        while robot.camera is not None:  # wait for the first frame, but don't require the camera
            try:
                robot.camera.frame()
                break
            except RuntimeError as e:
                if robot.camera.proc.poll() is not None or time.monotonic() - t0 > 15:
                    print(f"warning: camera unavailable ({e}). Is another driver running? look() will fail.", flush=True)
                    robot.camera.close()
                    robot.camera = None
                    break
                time.sleep(0.2)

        if args.manual:
            manual_loop(robot)
            return

        import anthropic
        client = anthropic.Anthropic()
        if args.web:
            import web_ui
            web_ui.serve(robot, client, claude_turn, port=args.port, camera_cls=Camera)
            return
        messages = []
        print("Claude driver ready. Type a command (Ctrl-C stops a move, 'quit' exits).")
        while True:
            try:
                prompt = input("you> ").strip()
            except EOFError:
                break
            if not prompt:
                continue
            if prompt in ("quit", "exit"):
                break
            try:
                claude_turn(client, robot, messages, prompt)
            except KeyboardInterrupt:
                robot.stop()
                print("\nstopped")
                # keep history valid: drop the unfinished exchange back to the last complete turn
                while messages and not (messages[-1]["role"] == "assistant"
                                        and all(getattr(b, "type", None) != "tool_use" for b in messages[-1]["content"])):
                    messages.pop()
            except anthropic.APIConnectionError:
                robot.stop()
                print("error: can't reach the Claude API - check the robot's internet connection")
            except anthropic.APIStatusError as e:
                robot.stop()
                print(f"error: Claude API returned {e.status_code}: {e.message}")
    finally:
        robot.stop()
        if robot.camera is not None:
            robot.camera.close()
        rclpy.try_shutdown()          # wakes the executor so spin() returns
        spin_thread.join(timeout=2.0)
        executor.shutdown(timeout_sec=1.0)
        robot.destroy_node()


if __name__ == "__main__":
    main()
