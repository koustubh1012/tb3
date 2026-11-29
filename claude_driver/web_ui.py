"""Browser UI for the Claude TurtleBot driver.

Serves one page with the live camera, the Claude trace (via Server-Sent Events),
a prompt box and a Stop button. Started by `claude_driver.py --web`.
"""

import json
import queue
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

MAX_EVENTS = 400


class Trace:
    def __init__(self):
        self.events = []
        self.next_id = 0
        self.cond = threading.Condition()

    def emit(self, kind, **data):
        with self.cond:
            ev = {"id": self.next_id, "t": time.time(), "kind": kind, **data}
            self.next_id += 1
            self.events.append(ev)
            if len(self.events) > MAX_EVENTS:
                self.events = self.events[-MAX_EVENTS:]
            self.cond.notify_all()
        if kind not in ("tool_result",) or "image" not in data:
            short = {k: v for k, v in data.items() if k != "image"}
            print(f"[{kind}] {json.dumps(short)[:200]}", flush=True)

    def since(self, last_id, timeout):
        with self.cond:
            self.cond.wait_for(lambda: self.next_id > last_id + 1, timeout=timeout)
            return [e for e in self.events if e["id"] > last_id]


class Driver:
    """Runs prompts one at a time on a worker thread."""

    def __init__(self, robot, client, claude_turn, trace):
        self.robot, self.client, self.claude_turn, self.trace = robot, client, claude_turn, trace
        self.messages = []
        self.busy = False
        self.lock = threading.Lock()
        self.q = queue.Queue()
        threading.Thread(target=self._work, daemon=True).start()

    def submit(self, text):
        with self.lock:
            if self.busy:
                return False
            self.busy = True
        self.trace.emit("status", busy=True)
        self.q.put(text)
        return True

    def stop(self):
        self.robot.abort.set()
        self.robot.stop()
        self.trace.emit("notice", text="Stop pressed.")

    def reset(self):
        with self.lock:
            if self.busy:
                return False
            self.messages = []
        self.trace.emit("reset", text="Conversation cleared. Claude no longer remembers earlier commands.")
        return True

    def _work(self):
        import anthropic
        while True:
            text = self.q.get()
            try:
                self.claude_turn(self.client, self.robot, self.messages, text, emit=self.trace.emit)
            except anthropic.APIConnectionError:
                self.trace.emit("error", text="Can't reach the Claude API. Check the robot's internet connection.")
            except anthropic.APIStatusError as e:
                self.trace.emit("error", text=f"Claude API returned {e.status_code}: {e.message}")
            except Exception as e:
                traceback.print_exc()
                self.trace.emit("error", text=f"{type(e).__name__}: {e}")
            finally:
                self.robot.stop()
                with self.lock:
                    self.busy = False
                self.trace.emit("status", busy=False)


def serve(robot, client, claude_turn, port=8080, camera_cls=None):
    trace = Trace()
    driver = Driver(robot, client, claude_turn, trace)
    cam = robot.camera
    config = {"hfov": camera_cls.HFOV_DEG if camera_cls else 66.0,
              "w": camera_cls.W if camera_cls else 768, "h": camera_cls.H if camera_cls else 432}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _json_body(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                return json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return {}

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/":
                return self._send(200, PAGE, "text/html; charset=utf-8")
            if path == "/config":
                return self._send(200, json.dumps(config))
            if path == "/state":
                st = {"busy": driver.busy}
                try:
                    st["pose"] = robot.pose_dict()
                except Exception:
                    st["pose"] = None
                try:
                    st["sectors"] = {k: (round(v, 2) if v is not None else None) for k, v in robot.sectors().items()}
                except Exception:
                    st["sectors"] = None
                return self._send(200, json.dumps(st))
            if path == "/stream.mjpg":
                return self._mjpeg()
            if path == "/events":
                return self._sse()
            self._send(404, '{"error":"not found"}')

        def do_POST(self):
            path = urlparse(self.path).path
            if path == "/prompt":
                text = str(self._json_body().get("text", "")).strip()
                if not text:
                    return self._send(400, '{"error":"empty prompt"}')
                if not driver.submit(text[:2000]):
                    return self._send(409, '{"error":"busy"}')
                return self._send(202, '{"ok":true}')
            if path == "/stop":
                driver.stop()
                return self._send(200, '{"ok":true}')
            if path == "/reset":
                return self._send(200 if driver.reset() else 409, '{}')
            self._send(404, '{"error":"not found"}')

        def _mjpeg(self):
            if cam is None:
                return self._send(503, '{"error":"camera not running"}')
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                while True:
                    jpg = cam.jpeg_bytes()
                    if jpg:
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                         + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")
                        self.wfile.flush()
                    time.sleep(0.1)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _sse(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            last = int(self.headers.get("Last-Event-ID", -1))
            try:
                while True:
                    evs = trace.since(last, timeout=15)
                    if not evs:
                        self.wfile.write(b": ping\n\n")
                    for ev in evs:
                        self.wfile.write(f"id: {ev['id']}\ndata: {json.dumps(ev)}\n\n".encode())
                        last = ev["id"]
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    srv.daemon_threads = True
    trace.emit("notice", text="Robot ready. Type a command below.")
    print(f"UI running at http://<robot-ip>:{port}  (Ctrl-C to quit)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        robot.abort.set()
        robot.stop()
        srv.server_close()


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>TurtleBot Console</title>
<style>
:root {
  --bg: #0d1117; --panel: #151b24; --panel-2: #1b2330; --line: #283244;
  --fg: #e4e9f1; --muted: #8a96a8; --accent: #6ea8ff; --accent-soft: #1d2b44;
  --ok: #4fc38a; --warn: #f0a04b; --stop: #e5484d; --stop-hover: #f2555a;
  --mono: ui-monospace, "SF Mono", Menlo, Consolas, monospace;
  --sans: -apple-system, "Segoe UI", system-ui, Roboto, sans-serif;
}
* { box-sizing: border-box; }
html, body { height: 100%; margin: 0; }
body { background: var(--bg); color: var(--fg); font: 14px/1.5 var(--sans); }
.app { display: grid; grid-template-columns: minmax(0, 1.25fr) minmax(340px, 1fr); gap: 16px; height: 100%; padding: 16px; }
.col { display: flex; flex-direction: column; gap: 12px; min-height: 0; min-width: 0; }
header { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
h1 { margin: 0; font-size: 16px; font-weight: 650; letter-spacing: .01em; }
.pill { font: 600 11px var(--mono); letter-spacing: .06em; text-transform: uppercase; padding: 3px 9px; border-radius: 99px; border: 1px solid var(--line); color: var(--muted); }
.pill.busy { color: var(--warn); border-color: var(--warn); }
.pill.idle { color: var(--ok); border-color: var(--ok); }
.pill.offline { color: var(--stop); border-color: var(--stop); }

.cam { position: relative; background: #000; border: 1px solid var(--line); border-radius: 10px; overflow: hidden; aspect-ratio: 16 / 9; }
.cam img { width: 100%; height: 100%; object-fit: contain; display: block; }
.cam .ticks { position: absolute; inset: 0; pointer-events: none; }
.tick { position: absolute; top: 0; transform: translateX(-50%); display: flex; flex-direction: column; align-items: center; }
.tick i { width: 2px; height: 12px; background: #fff; box-shadow: 0 0 0 1px rgba(0,0,0,.6); }
.tick b { font: 600 11px var(--mono); color: #fff; text-shadow: 0 0 3px #000, 0 0 2px #000; margin-top: 2px; }
.cam .nocam { position: absolute; inset: 0; display: none; place-items: center; color: var(--muted); }

.telemetry { display: grid; grid-template-columns: 1fr auto; gap: 12px; }
.card { background: var(--panel); border: 1px solid var(--line); border-radius: 10px; padding: 12px 14px; min-width: 0; }
.label { font: 600 11px var(--mono); letter-spacing: .06em; text-transform: uppercase; color: var(--muted); }
.pose { display: flex; gap: 22px; margin-top: 6px; flex-wrap: wrap; }
.pose div { display: flex; flex-direction: column; }
.pose span { font: 600 18px var(--mono); font-variant-numeric: tabular-nums; }
.radar { display: grid; grid-template-columns: repeat(3, 62px); grid-template-rows: repeat(3, 26px); gap: 2px; margin-top: 6px; font: 600 12px var(--mono); text-align: center; }
.radar div { display: grid; place-items: center; border-radius: 5px; background: var(--panel-2); font-variant-numeric: tabular-nums; }
.radar .bot { background: var(--accent-soft); color: var(--accent); font-size: 10px; }
.radar .near { background: rgba(229,72,77,.22); color: #ff8f92; }
.radar .mid { background: rgba(240,160,75,.18); color: var(--warn); }

.trace { flex: 1; overflow-y: auto; background: var(--panel); border: 1px solid var(--line); border-radius: 10px; padding: 12px; display: flex; flex-direction: column; gap: 8px; min-height: 200px; }
.ev { display: grid; grid-template-columns: 74px minmax(0, 1fr); gap: 10px; align-items: start; }
.ev .k { font: 600 10.5px var(--mono); letter-spacing: .05em; text-transform: uppercase; color: var(--muted); padding-top: 2px; }
.ev .v { min-width: 0; overflow-wrap: anywhere; }
.ev.user .v { background: var(--accent-soft); color: #cfe0ff; padding: 6px 10px; border-radius: 8px; font-weight: 550; }
.ev.user .k { color: var(--accent); }
.ev.claude .v { font-size: 14.5px; }
.ev.claude .k { color: var(--ok); }
.ev.thinking .v { color: var(--muted); font-style: italic; font-size: 13px; white-space: pre-wrap; }
.ev.tool_call .v, .ev.tool_result .v { font: 12.5px/1.5 var(--mono); }
.ev.tool_call .v b { color: var(--accent); font-weight: 600; }
.ev.tool_result .v { color: var(--muted); }
.ev.tool_result img { width: 100%; max-width: 360px; border-radius: 6px; border: 1px solid var(--line); display: block; cursor: zoom-in; }
.ev.error .v, .ev.error .k { color: #ff8f92; }
.ev.stopped .v, .ev.stopped .k, .ev.notice .k { color: var(--warn); }
.ev.notice .v, .ev.reset .v { color: var(--muted); }
.divider { border-top: 1px dashed var(--line); margin: 4px 0; }
.waiting { color: var(--muted); font-size: 13px; display: none; align-items: center; gap: 8px; }
.waiting.on { display: flex; }
.dot { width: 8px; height: 8px; border-radius: 50%; background: var(--warn); animation: pulse 1s infinite ease-in-out; }
@keyframes pulse { 50% { opacity: .25; } }
@media (prefers-reduced-motion: reduce) { .dot { animation: none; } }

.composer { display: flex; flex-direction: column; gap: 8px; }
.chips { display: flex; gap: 6px; flex-wrap: wrap; }
.chip { font: 12.5px var(--sans); background: var(--panel-2); color: var(--fg); border: 1px solid var(--line); border-radius: 99px; padding: 4px 11px; cursor: pointer; }
.chip:hover { border-color: var(--accent); }
.row { display: flex; gap: 8px; }
textarea { flex: 1; min-width: 0; resize: none; height: 58px; background: var(--panel); color: var(--fg); border: 1px solid var(--line); border-radius: 10px; padding: 10px 12px; font: 14px/1.4 var(--sans); }
textarea:focus { outline: 2px solid var(--accent); outline-offset: -1px; }
button { font: 600 14px var(--sans); border-radius: 10px; border: 0; cursor: pointer; padding: 0 18px; }
button:focus-visible { outline: 2px solid var(--fg); outline-offset: 2px; }
.send { background: var(--accent); color: #0b1220; }
.send:disabled { opacity: .4; cursor: not-allowed; }
.stop { background: var(--stop); color: #fff; font-size: 15px; letter-spacing: .04em; padding: 0 22px; }
.stop:hover { background: var(--stop-hover); }
.ghost { background: transparent; color: var(--muted); border: 1px solid var(--line); padding: 6px 12px; font-size: 12.5px; font-weight: 500; }
.ghost:hover { color: var(--fg); }

.lightbox { position: fixed; inset: 0; background: rgba(0,0,0,.85); display: none; place-items: center; padding: 24px; z-index: 5; cursor: zoom-out; }
.lightbox.on { display: grid; }
.lightbox img { max-width: 100%; max-height: 100%; border-radius: 8px; }

@media (max-width: 900px) {
  html, body { height: auto; }
  .app { grid-template-columns: 1fr; height: auto; }
  .trace { max-height: 60vh; }
}
</style>
</head>
<body>
<div class="app">
  <div class="col">
    <header>
      <h1>TurtleBot Console</h1>
      <span id="status" class="pill">connecting</span>
    </header>
    <div class="cam">
      <img id="cam" src="/stream.mjpg" alt="Live camera view from the robot">
      <div class="ticks" id="ticks"></div>
      <div class="nocam" id="nocam">Camera not available</div>
    </div>
    <div class="telemetry">
      <div class="card">
        <div class="label">Position (odometry)</div>
        <div class="pose">
          <div><small class="label">x</small><span id="px">–</span></div>
          <div><small class="label">y</small><span id="py">–</span></div>
          <div><small class="label">heading</small><span id="ph">–</span></div>
        </div>
      </div>
      <div class="card">
        <div class="label">Lidar, nearest (m)</div>
        <div class="radar">
          <div style="visibility:hidden"></div><div id="sf">–</div><div style="visibility:hidden"></div>
          <div id="sl">–</div><div class="bot">ROBOT</div><div id="sr">–</div>
          <div style="visibility:hidden"></div><div id="sb">–</div><div style="visibility:hidden"></div>
        </div>
      </div>
    </div>
  </div>

  <div class="col">
    <header>
      <div class="label">Trace</div>
      <button class="ghost" id="reset" title="Claude forgets earlier commands">Clear conversation</button>
    </header>
    <div class="trace" id="trace" aria-live="polite"></div>
    <div class="waiting" id="waiting"><span class="dot"></span><span id="waitText">Working…</span></div>
    <div class="composer">
      <div class="chips">
        <button class="chip" type="button">go to the red bag</button>
        <button class="chip" type="button">look around and tell me what you see</button>
        <button class="chip" type="button">turn around</button>
        <button class="chip" type="button">drive forward 30 cm</button>
      </div>
      <form class="row" id="form">
        <textarea id="prompt" placeholder="Tell the robot what to do…  (Enter to send, Shift+Enter for a new line)"></textarea>
        <button class="send" id="send" type="submit">Send</button>
        <button class="stop" id="stop" type="button">STOP</button>
      </form>
    </div>
  </div>
</div>
<div class="lightbox" id="lightbox"><img alt="What Claude saw"></div>

<script>
const $ = (id) => document.getElementById(id);
const trace = $("trace");
let busy = false;

// --- bearing ticks over the live view (positive = left, same as rotate())
fetch("/config").then(r => r.json()).then(cfg => {
  const half = Math.tan(cfg.hfov / 2 * Math.PI / 180);
  for (let b = -30; b <= 30; b += 10) {
    const x = 50 - 50 * Math.tan(b * Math.PI / 180) / half;
    const t = document.createElement("div");
    t.className = "tick"; t.style.left = x + "%";
    t.innerHTML = `<i></i><b>${b === 0 ? "0" : (b > 0 ? "+" : "") + b}</b>`;
    $("ticks").appendChild(t);
  }
});
$("cam").addEventListener("error", () => { $("nocam").style.display = "grid"; });

// --- telemetry
function fmt(v) { return v == null ? "clear" : v.toFixed(2); }
function shade(el, v) { el.className = v == null ? "" : v < 0.3 ? "near" : v < 0.6 ? "mid" : ""; }
async function poll() {
  try {
    const s = await (await fetch("/state")).json();
    if (s.pose) { $("px").textContent = s.pose.x_m.toFixed(2); $("py").textContent = s.pose.y_m.toFixed(2); $("ph").textContent = s.pose.heading_deg.toFixed(0) + "°"; }
    if (s.sectors) {
      [["sf","front"],["sl","left"],["sr","right"],["sb","back"]].forEach(([id,k]) => { const el = $(id); el.textContent = fmt(s.sectors[k]); shade(el, s.sectors[k]); });
    }
    setBusy(s.busy);
  } catch (e) { setStatus("offline"); }
  setTimeout(poll, 500);
}
poll();

function setStatus(s) { const p = $("status"); p.textContent = s; p.className = "pill " + s; }
function setBusy(b) {
  busy = b; setStatus(b ? "busy" : "idle");
  $("send").disabled = b; $("reset").disabled = b;
  if (!b) $("waiting").classList.remove("on");
}

// --- trace
function esc(s) { return String(s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c])); }
function row(kind, label, html) {
  const atBottom = trace.scrollHeight - trace.scrollTop - trace.clientHeight < 60;
  const d = document.createElement("div");
  d.className = "ev " + kind;
  d.innerHTML = `<div class="k">${label}</div><div class="v">${html}</div>`;
  trace.appendChild(d);
  if (atBottom) trace.scrollTop = trace.scrollHeight;
}
function argStr(o) { return Object.entries(o || {}).map(([k, v]) => `${k}=${JSON.stringify(v)}`).join(", "); }
function resultStr(r) {
  if (r && typeof r === "object") {
    const parts = [];
    if (r.result) parts.push(r.result);
    if ("moved_m" in r) parts.push(`moved ${r.moved_m} m`);
    if ("turned_deg" in r) parts.push(`turned ${r.turned_deg}°`);
    if ("distance_m" in r) parts.push(`${r.distance_m}${typeof r.distance_m === "number" ? " m" : ""} at ${r.bearing_deg}°`);
    if ("front_m" in r) parts.push(`front ${r.front_m}, left ${r.left_m}, right ${r.right_m}, back ${r.back_m}`);
    if ("x_m" in r) parts.push(`x ${r.x_m}, y ${r.y_m}, heading ${r.heading_deg}°`);
    return parts.length ? parts.join(" · ") : JSON.stringify(r);
  }
  return String(r);
}

const es = new EventSource("/events");
es.onopen = () => {};
es.onmessage = (m) => {
  const e = JSON.parse(m.data);
  switch (e.kind) {
    case "user":
      if (trace.children.length) trace.insertAdjacentHTML("beforeend", '<div class="divider"></div>');
      row("user", "you", esc(e.text)); break;
    case "thinking": row("thinking", "thinking", esc(e.text)); break;
    case "claude": row("claude", "claude", esc(e.text)); break;
    case "tool_call": row("tool_call", "tool", `<b>${esc(e.name)}</b>(${esc(argStr(e.input))})`); break;
    case "tool_result":
      if (e.image) row("tool_result", "saw", `<img src="data:image/jpeg;base64,${e.image}" alt="Photo Claude took">`);
      else row("tool_result", "result", esc(resultStr(e.result)));
      break;
    case "waiting": $("waitText").textContent = e.text; $("waiting").classList.add("on"); break;
    case "error": row("error", "error", esc(e.text)); break;
    case "stopped": row("stopped", "stopped", esc(e.text)); break;
    case "notice": row("notice", "robot", esc(e.text)); break;
    case "reset": row("reset", "reset", esc(e.text)); break;
    case "status": setBusy(e.busy); break;
  }
  if (["tool_call", "claude", "thinking"].includes(e.kind) && busy) {
    $("waitText").textContent = e.kind === "tool_call" ? "Running " + e.name + "…" : "Working…";
  }
};

// --- actions
async function send(text) {
  text = text.trim();
  if (!text || busy) return;
  const r = await fetch("/prompt", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text }) });
  if (r.status === 409) { row("error", "busy", "The robot is still working on the last command. Press STOP first."); return; }
  $("prompt").value = "";
  $("waiting").classList.add("on");
}
$("form").addEventListener("submit", (ev) => { ev.preventDefault(); send($("prompt").value); });
$("prompt").addEventListener("keydown", (ev) => { if (ev.key === "Enter" && !ev.shiftKey) { ev.preventDefault(); send($("prompt").value); } });
document.querySelectorAll(".chip").forEach(c => c.addEventListener("click", () => send(c.textContent)));
$("stop").addEventListener("click", () => fetch("/stop", { method: "POST" }));
document.addEventListener("keydown", (ev) => { if (ev.key === "Escape") fetch("/stop", { method: "POST" }); });
$("reset").addEventListener("click", () => fetch("/reset", { method: "POST" }));
trace.addEventListener("click", (ev) => {
  if (ev.target.tagName === "IMG") { const lb = $("lightbox"); lb.querySelector("img").src = ev.target.src; lb.classList.add("on"); }
});
$("lightbox").addEventListener("click", () => $("lightbox").classList.remove("on"));
</script>
</body>
</html>
"""
