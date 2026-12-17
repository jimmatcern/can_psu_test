#!/usr/bin/env python3
"""
Live temperature page - "elmbpsu-web".

A very small HTTP server (Python standard library only) that

  * reads the temperature ELMB through the CanOpenOpcUa server, using the same
    TempMonitor as `elmbpsu-temp` (lib/elmbpsu_temp.py),
  * names and describes the sensors from config/temperature-sensors.xml
    (label, location, warn/alarm limits),
  * plots them live in the browser, and
  * saves every sample to a CSV file (one new file per run: data/temps-<time>.csv).

    source .venv/bin/activate
    elmbpsu-web                       # http://<this host>:8080/
    elmbpsu-web --port 8000 --csv /path/run.csv --period 2
    elmbpsu-web --demo                # simulated sensors, no OPC-UA server needed

The page is plain HTTP, no login, read-only, and needs nothing from the internet
(no CDN) - the lab network may not have any. It listens on all interfaces by
default; use --host 127.0.0.1 to keep it local. Reaching it from another machine
needs the port open in the firewall:

    sudo firewall-cmd --add-port=8080/tcp --permanent && sudo firewall-cmd --reload

Endpoints:  /  the page   /api/config  /api/data?since=N  /download.csv
"""

import argparse
import datetime as dt
import json
import math
import os
import signal
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import elmbpsu_temp as et

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_PORT = 8080


class DemoReader:
    """Stand-in for the OPC-UA reader: slow drifts, a new 'sweep' every few seconds."""

    def __init__(self, names, sweep_s=3.0):
        self.names, self.sweep_s = list(names), sweep_s

    def read(self):
        now = time.time()
        tick = int(now // self.sweep_s)
        ts = dt.datetime.fromtimestamp(tick * self.sweep_s, dt.timezone.utc)
        return [et.Reading(n, 22 + 2.5 * i + 3 * math.sin(tick / 20.0 + i), True, ts)
                for i, n in enumerate(self.names)]

    def close(self):
        pass


def build_state(tm, csv_path, endpoint):
    return {"tm": tm, "csv": csv_path, "endpoint": endpoint}


def api_config(st):
    tm = st["tm"]
    return {
        "sensors": [{"name": s.name, "label": s.label, "location": s.location, "channel": s.channel,
                     "warn": s.warn, "alarm": s.alarm} for s in tm.smap.sensors],
        "csv": os.path.abspath(st["csv"]),
        "endpoint": st["endpoint"],
        "period": tm.period,
        "host": socket.gethostname(),
    }


def api_data(st, since):
    """Rows from index `since` on. A row is {t (ms), e (event text or ""), v {name: degC|null}}."""
    tm = st["tm"]
    with tm._lock:                        # rows is appended to by the sampler thread
        rows = tm.rows[since:]
        nxt = since + len(rows)
        errors = list(tm.errors[-3:])
        connected = tm.connected
        alarms = len(tm.alarms)
    return {
        "next": nxt,
        "rows": [{"t": int(t * 1000), "e": ev, "v": v} for (t, ev, v) in rows],
        "connected": connected,
        "errors": [{"t": int(t * 1000), "text": x} for t, x in errors],
        "alarms": alarms,
        "now": int(time.time() * 1000),
    }


def make_handler(st):
    class Handler(BaseHTTPRequestHandler):
        server_version = "elmbpsu-web"

        def _send(self, code, body, ctype, extra=None):
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, obj):
            self._send(200, json.dumps(obj), "application/json")

        def do_GET(self):
            url = urlparse(self.path)
            try:
                if url.path in ("/", "/index.html"):
                    self._send(200, PAGE, "text/html; charset=utf-8")
                elif url.path == "/api/config":
                    self._json(api_config(st))
                elif url.path == "/api/data":
                    try:
                        since = max(0, int(parse_qs(url.query).get("since", ["0"])[0]))
                    except ValueError:
                        since = 0
                    self._json(api_data(st, since))
                elif url.path == "/download.csv":
                    with open(st["csv"], "rb") as fh:
                        body = fh.read()
                    name = os.path.basename(st["csv"])
                    self._send(200, body, "text/csv; charset=utf-8",
                               {"Content-Disposition": 'attachment; filename="%s"' % name})
                else:
                    self._send(404, "not found", "text/plain")
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:          # never kill the server thread over one request
                self._send(500, "%s: %s" % (type(exc).__name__, exc), "text/plain")

        do_HEAD = do_GET

        def log_message(self, fmt, *args):    # keep the terminal for real news
            pass

    return Handler


def default_csv_path():
    d = os.path.join(REPO, "data")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "temps-%s.csv" % time.strftime("%Y%m%d-%H%M%S"))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="elmbpsu-web", description="Live temperature page + CSV log.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help="HTTP port (default %(default)s)")
    ap.add_argument("--host", default="0.0.0.0", help="address to listen on (default all; 127.0.0.1 = local only)")
    ap.add_argument("--endpoint", default="opc.tcp://%s:48012" % socket.gethostname(),
                    help="OPC-UA server (default %(default)s)")
    ap.add_argument("--sensors", default=None, help="sensor map (default config/temperature-sensors.xml)")
    ap.add_argument("--csv", default=None, help="CSV file to write (default data/temps-<time>.csv)")
    ap.add_argument("--period", type=float, default=et.DEFAULT_PERIOD_S, help="poll period in s (default %(default)s)")
    ap.add_argument("--demo", action="store_true", help="simulated sensors; no OPC-UA server needed")
    args = ap.parse_args(argv)

    try:
        smap = et.load_sensors(args.sensors)
    except et.SensorMapError as exc:
        sys.exit("error: %s" % exc)
    csv_path = args.csv or default_csv_path()
    os.makedirs(os.path.dirname(os.path.abspath(csv_path)), exist_ok=True)

    if args.demo:
        tm = et.TempMonitor(smap, DemoReader(smap.names), period=args.period, csv_path=csv_path)
        endpoint = "(demo - simulated)"
    else:
        try:
            tm = et.TempMonitor.connect(args.endpoint, smap, period=args.period, csv_path=csv_path, start=False)
        except ImportError as exc:
            sys.exit("error: %s (activate the venv: source .venv/bin/activate)" % exc)
        endpoint = args.endpoint

    try:                                  # bind first: a taken port must not leave an empty CSV behind
        httpd = ThreadingHTTPServer((args.host, args.port), make_handler(build_state(tm, csv_path, endpoint)))
    except OSError as exc:
        sys.exit("error: cannot listen on %s:%d: %s" % (args.host, args.port, exc))
    httpd.daemon_threads = True
    tm.start()

    print("sensors   %s" % ", ".join("%s (%s)" % (s.name, s.label) for s in smap.sensors))
    print("OPC-UA    %s" % endpoint)
    print("CSV       %s" % os.path.abspath(csv_path))
    print("page      http://%s:%d/" % (socket.gethostname() if args.host == "0.0.0.0" else args.host, args.port))
    if args.host == "0.0.0.0":
        print("          from another machine the firewall must allow it:")
        print("          sudo firewall-cmd --add-port=%d/tcp --permanent && sudo firewall-cmd --reload" % args.port)
    print("Ctrl-C to stop", flush=True)

    def _term(signum, frame):             # `kill` / elmbpsu-web.sh stop: shut down like Ctrl-C
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _term)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        tm.stop()
    print(tm.summary_text())
    return 0


# --------------------------------------------------------------------- the page
PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Temperature monitor</title>
<style>
:root {
  color-scheme: light dark;
  --surface: #ffffff; --page: #f6f6f6; --grid: #e6e6e6; --axis: #9c9c9c;
  --text: #191919; --text2: #666666; --border: #dcdcdc;
  --s1: #257de0; --s2: #f47230; --s3: #00b894; --s4: #f2a600;
  --s5: #ee7fac; --s6: #008a17; --s7: #6a4ce2; --s8: #ec4647;
  --good: #008a17; --warn: #b87a00; --crit: #d12c2d;
}
@media (prefers-color-scheme: dark) {
  :root {
    --surface: #191919; --page: #101010; --grid: #2c2c2c; --axis: #6a6a6a;
    --text: #efefef; --text2: #9c9c9c; --border: #333333;
    --s1: #338ced; --s2: #e76624; --s3: #00a888; --s4: #d28e05;
    --s5: #e24d8b; --s6: #0aac23; --s7: #9887ef; --s8: #eb6263;
    --good: #0aac23; --warn: #d28e05; --crit: #eb6263;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--page); color: var(--text);
       font: 14px/1.4 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
main { max-width: 1100px; margin: 0 auto; padding: 20px 16px 40px; }
header { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px 16px; margin-bottom: 14px; }
h1 { font-size: 20px; margin: 0; font-weight: 600; }
.sub { color: var(--text2); }
.pill { display: inline-flex; align-items: center; gap: 6px; padding: 2px 10px; border-radius: 999px;
        border: 1px solid var(--border); background: var(--surface); font-size: 13px; }
.dot { width: 8px; height: 8px; border-radius: 50%; background: var(--axis); }
.pill.ok .dot { background: var(--good); } .pill.bad .dot { background: var(--crit); }
.card { background: var(--surface); border: 1px solid var(--border); border-radius: 10px; padding: 14px; margin-bottom: 14px; }
table { width: 100%; border-collapse: collapse; }
th { text-align: left; font-weight: 500; color: var(--text2); font-size: 12px; padding: 0 8px 6px; }
td { padding: 7px 8px; border-top: 1px solid var(--border); }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
td.val { font-size: 18px; font-weight: 600; }
.swatch { display: inline-block; width: 18px; height: 3px; border-radius: 2px; vertical-align: middle; margin-right: 8px; }
tr.sensor { cursor: pointer; } tr.sensor.off { opacity: .45; }
.badge { font-size: 12px; padding: 1px 8px; border-radius: 999px; border: 1px solid currentColor; }
.badge.good { color: var(--good); } .badge.warn { color: var(--warn); } .badge.alarm, .badge.bad { color: var(--crit); }
.toolbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 8px; }
.toolbar .grow { flex: 1; }
button, a.btn { font: inherit; color: var(--text); background: var(--surface); border: 1px solid var(--border);
                border-radius: 6px; padding: 4px 12px; cursor: pointer; text-decoration: none; }
button[aria-pressed="true"] { background: var(--text); color: var(--surface); border-color: var(--text); }
#chartwrap { position: relative; }
svg { width: 100%; height: 360px; display: block; }
svg text { fill: var(--text2); font-size: 12px; }
#tip { position: absolute; pointer-events: none; display: none; background: var(--surface); color: var(--text);
       border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; box-shadow: 0 4px 14px rgba(0,0,0,.18);
       font-size: 13px; white-space: nowrap; z-index: 2; }
#tip .t { color: var(--text2); margin-bottom: 4px; }
#tip .r { display: flex; justify-content: space-between; gap: 18px; font-variant-numeric: tabular-nums; }
#msg { color: var(--crit); margin: 6px 0 0; min-height: 1.4em; }
footer { color: var(--text2); font-size: 12px; }
</style>
</head>
<body>
<main>
  <header>
    <h1>Temperature monitor</h1>
    <span class="pill" id="conn"><span class="dot"></span><span id="conntext">connecting…</span></span>
    <span class="sub" id="host"></span>
  </header>

  <section class="card">
    <table>
      <thead><tr><th>Sensor</th><th>Location</th><th class="num">Now (°C)</th>
        <th class="num">Min</th><th class="num">Max</th><th>Status</th></tr></thead>
      <tbody id="rows"></tbody>
    </table>
    <div class="sub" style="margin-top:8px">Click a row to hide or show its line.</div>
  </section>

  <section class="card">
    <div class="toolbar">
      <span class="sub">Show</span>
      <button data-range="600" type="button">10 min</button>
      <button data-range="3600" type="button">1 h</button>
      <button data-range="21600" type="button">6 h</button>
      <button data-range="0" type="button">All</button>
      <span class="grow"></span>
      <a class="btn" href="/download.csv" id="dl">Download CSV</a>
    </div>
    <div id="chartwrap">
      <svg id="chart" role="img" aria-label="Temperature of each sensor over time"></svg>
      <div id="tip"></div>
    </div>
    <div id="msg"></div>
  </section>

  <footer>Saved to <code id="csv"></code> on the server. OPC-UA: <span id="ep"></span>.</footer>
</main>

<script>
"use strict";
const NS = "http://www.w3.org/2000/svg";
const $ = id => document.getElementById(id);
let cfg = null, next = 0, range = 600, tipX = null;
const times = [];             // ms
const series = {};            // name -> [value|null]
const hidden = new Set();
let marks = [];               // {t, text}

function color(i) { return "var(--s" + ((i % 8) + 1) + ")"; }
function el(tag, attrs, parent) {
  const e = document.createElementNS(NS, tag);
  for (const k in attrs) e.setAttribute(k, attrs[k]);
  if (parent) parent.appendChild(e);
  return e;
}
const fmtTime = (t, withSec) => new Date(t).toLocaleTimeString([], withSec ? {} : {hour: "2-digit", minute: "2-digit"});

function niceTicks(lo, hi, n) {
  const span = Math.max(hi - lo, 0.5), raw = span / n, p = Math.pow(10, Math.floor(Math.log10(raw)));
  const step = [1, 2, 5, 10].map(m => m * p).find(s => s >= raw);
  const out = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(+v.toFixed(6));
  return out;
}

async function init() {
  cfg = await (await fetch("/api/config")).json();
  cfg.sensors.forEach(s => series[s.name] = []);
  $("host").textContent = cfg.host;
  $("csv").textContent = cfg.csv;
  $("ep").textContent = cfg.endpoint;
  document.title = "Temperature monitor – " + cfg.host;
  const tb = $("rows");
  cfg.sensors.forEach((s, i) => {
    const tr = document.createElement("tr");
    tr.className = "sensor"; tr.id = "r-" + s.name;
    tr.innerHTML = '<td><span class="swatch" style="background:' + color(i) + '"></span><b></b> <span class="sub"></span></td>' +
      '<td class="loc"></td><td class="num val">–</td><td class="num mn">–</td><td class="num mx">–</td>' +
      '<td><span class="badge">–</span></td>';
    tr.querySelector("b").textContent = s.label;
    tr.querySelector(".sub").textContent = s.name + " · ch" + s.channel;
    tr.querySelector(".loc").textContent = s.location || "";
    tr.onclick = () => { hidden.has(s.name) ? hidden.delete(s.name) : hidden.add(s.name); tr.classList.toggle("off"); draw(); };
    tb.appendChild(tr);
  });
  document.querySelectorAll("[data-range]").forEach(b => b.onclick = () => { range = +b.dataset.range; draw(); });
  poll();
  setInterval(poll, Math.max(1000, cfg.period * 1000));
}

async function poll() {
  let d;
  try { d = await (await fetch("/api/data?since=" + next)).json(); }
  catch (e) { setConn(false, "page cannot reach the server"); return; }
  next = d.next;
  for (const r of d.rows) {
    if (r.e) { marks.push({t: r.t, text: r.e}); if (!Object.keys(r.v).length) continue; }
    times.push(r.t);
    cfg.sensors.forEach(s => series[s.name].push(r.v[s.name] == null ? null : r.v[s.name]));
  }
  const err = d.errors.length ? d.errors[d.errors.length - 1].text : "";
  const fresh = times.length && d.now - times[times.length - 1] < 120000;
  if (!d.connected) setConn(false, "OPC-UA server not reachable");
  else if (!fresh && times.length) setConn(false, "no new data");
  else setConn(true, "live");
  $("msg").textContent = (!d.connected || !fresh) && err ? err : "";
  table(); draw();
}

function setConn(ok, text) {
  $("conn").className = "pill " + (ok ? "ok" : "bad");
  $("conntext").textContent = text;
}

function status(s, v) {
  if (v == null) return ["bad", "Bad"];
  if (s.alarm != null && v >= s.alarm) return ["alarm", "Alarm ≥ " + s.alarm];
  if (s.warn != null && v >= s.warn) return ["warn", "Warn ≥ " + s.warn];
  return ["good", "OK"];
}

function table() {
  cfg.sensors.forEach(s => {
    const xs = series[s.name], v = xs.length ? xs[xs.length - 1] : null, good = xs.filter(x => x != null);
    const tr = $("r-" + s.name), st = status(s, v);
    tr.querySelector(".val").textContent = v == null ? "–" : v.toFixed(2);
    tr.querySelector(".mn").textContent = good.length ? Math.min(...good).toFixed(2) : "–";
    tr.querySelector(".mx").textContent = good.length ? Math.max(...good).toFixed(2) : "–";
    const b = tr.querySelector(".badge");
    b.className = "badge " + st[0]; b.textContent = xs.length ? st[1] : "–";
  });
}

function draw() {
  document.querySelectorAll("[data-range]").forEach(b => b.setAttribute("aria-pressed", +b.dataset.range === range));
  const svg = $("chart"), W = svg.clientWidth || 900, H = 360;
  const m = {l: 48, r: 14, t: 10, b: 28};
  svg.setAttribute("viewBox", "0 0 " + W + " " + H);
  svg.replaceChildren();
  if (!times.length) {
    el("text", {x: W / 2, y: H / 2, "text-anchor": "middle"}, svg).textContent = "waiting for the first reading…";
    return;
  }
  const tEnd = times[times.length - 1], tStart = range ? Math.max(times[0], tEnd - range * 1000) : times[0];
  let i0 = times.findIndex(t => t >= tStart); if (i0 < 0) i0 = 0;
  const shown = cfg.sensors.filter(s => !hidden.has(s.name));
  let lo = Infinity, hi = -Infinity;
  shown.forEach(s => { for (let i = i0; i < times.length; i++) { const v = series[s.name][i]; if (v != null) { lo = Math.min(lo, v); hi = Math.max(hi, v); } } });
  if (lo === Infinity) { lo = 20; hi = 25; }
  const pad = Math.max((hi - lo) * 0.1, 0.5); lo -= pad; hi += pad;
  const tSpan = Math.max(tEnd - tStart, 1000);
  const X = t => m.l + (t - tStart) / tSpan * (W - m.l - m.r);
  const Y = v => H - m.b - (v - lo) / (hi - lo) * (H - m.t - m.b);

  niceTicks(lo, hi, 5).forEach(v => {
    el("line", {x1: m.l, x2: W - m.r, y1: Y(v), y2: Y(v), stroke: "var(--grid)", "stroke-width": 1}, svg);
    el("text", {x: m.l - 8, y: Y(v) + 4, "text-anchor": "end"}, svg).textContent = v.toFixed(v % 1 ? 1 : 0);
  });
  el("text", {x: 4, y: 12}, svg).textContent = "°C";
  for (let k = 0; k <= 5; k++) {
    const t = tStart + tSpan * k / 5;
    el("text", {x: X(t), y: H - 8, "text-anchor": k == 0 ? "start" : k == 5 ? "end" : "middle"}, svg).textContent = fmtTime(t, tSpan < 1200000);
  }
  marks.filter(mk => mk.t >= tStart).forEach(mk => {
    el("line", {x1: X(mk.t), x2: X(mk.t), y1: m.t, y2: H - m.b, stroke: "var(--axis)", "stroke-dasharray": "3 3"}, svg);
  });
  const stride = Math.max(1, Math.floor((times.length - i0) / 1200));
  cfg.sensors.forEach((s, ci) => {
    if (hidden.has(s.name)) return;
    let d = "", pen = false;
    for (let i = i0; i < times.length; i += stride) {
      const v = series[s.name][i];
      if (v == null) { pen = false; continue; }
      d += (pen ? "L" : "M") + X(times[i]).toFixed(1) + " " + Y(v).toFixed(1); pen = true;
    }
    el("path", {d, fill: "none", stroke: color(ci), "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round"}, svg);
  });

  const cross = el("line", {y1: m.t, y2: H - m.b, stroke: "var(--axis)", "stroke-width": 1, visibility: "hidden"}, svg);
  const dots = cfg.sensors.map((s, ci) => el("circle", {r: 4, fill: color(ci), stroke: "var(--surface)", "stroke-width": 2, visibility: "hidden"}, svg));
  const tip = $("tip");
  const hide = () => { cross.setAttribute("visibility", "hidden"); dots.forEach(c => c.setAttribute("visibility", "hidden")); tip.style.display = "none"; };
  svg.onmouseleave = hide;
  svg.onmousemove = ev => {
    const box = svg.getBoundingClientRect(), px = (ev.clientX - box.left) * W / box.width;
    const t = tStart + (px - m.l) / (W - m.l - m.r) * tSpan;
    let best = i0;
    for (let i = i0; i < times.length; i++) if (Math.abs(times[i] - t) < Math.abs(times[best] - t)) best = i;
    const x = X(times[best]);
    cross.setAttribute("x1", x); cross.setAttribute("x2", x); cross.setAttribute("visibility", "visible");
    let html = '<div class="t">' + new Date(times[best]).toLocaleString() + "</div>";
    cfg.sensors.forEach((s, ci) => {
      const v = series[s.name][best];
      if (hidden.has(s.name) || v == null) { dots[ci].setAttribute("visibility", "hidden"); return; }
      dots[ci].setAttribute("cx", x); dots[ci].setAttribute("cy", Y(v)); dots[ci].setAttribute("visibility", "visible");
      html += '<div class="r"><span><span class="swatch" style="background:' + color(ci) + '"></span>' +
              s.label.replace(/</g, "&lt;") + "</span><b>" + v.toFixed(2) + " °C</b></div>";
    });
    tip.innerHTML = html; tip.style.display = "block";
    const left = x * box.width / W;
    tip.style.left = (left + 14 + tip.offsetWidth > box.width ? left - 14 - tip.offsetWidth : left + 14) + "px";
    tip.style.top = "10px";
  };
}
window.addEventListener("resize", draw);
init().catch(e => { $("msg").textContent = "failed to load: " + e; });
</script>
</body>
</html>
"""

if __name__ == "__main__":
    sys.exit(main())
