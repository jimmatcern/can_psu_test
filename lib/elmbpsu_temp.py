#!/usr/bin/env python3
"""
Temperature monitoring through the CanOpenOpcUa server - "elmbpsu-temp".

The temperature ELMB (4 NTC thermistors on ADC channels 0-3, see
docs/TEMPERATURE.md) is read by the same OPC-UA server that drives the PSU
crate, so a test can log temperatures while it switches branches without a
second CANopen master on the bus. This module is the client side:

  * the SENSOR MAP  config/temperature-sensors.xml - which ELMB channel is which
    sensor, with a label, a location and warn/alarm limits. The server config
    can only carry a *name* per sensor (the OPC-UA variable name; CalculatedVariable
    has no description attribute and the nodes publish no Description), so
    everything else about a sensor lives in this file. `elmb-config
    apply-sensors` turns the map into the server's calculated variables, so the
    two cannot drift apart;
  * TempMonitor     a background sampler: CSV log, per-sensor statistics,
    markers for test steps, warn/alarm limits with a callback and a flag a test
    can poll to stop;
  * a CLI           elmbpsu-temp sensors | read | log

Use it next to a test:

    from elmbpsu_temp import TempMonitor
    with TempMonitor.connect(endpoint, csv_path="run.csv") as tm:
        tm.mark("all branches ON")
        ...                                  # the PSU test
        if tm.tripped.is_set():              # an alarm limit was crossed
            abort()
    print(tm.summary_text())

The monitor never raises into the test: a server that cannot be reached, a Bad
sensor or a dropped session is recorded in tm.errors and the sampler keeps
trying. Pass required=True to TempMonitor.connect() to fail fast instead.

Importing this module needs only the standard library; asyncua is imported when
a connection is opened.
"""

import argparse
import csv
import datetime as dt
import os
import re
import socket
import sys
import threading
import time
import xml.etree.ElementTree as ET
from collections import namedtuple

NS_URI = "OPCUASERVER"
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")     # becomes an OPC-UA name AND a formula token

# The ELMB converts all 64 channels once per SYNC; the server's cache only changes then.
DEFAULT_PERIOD_S = 2.0
DEFAULT_STALE_S = 60.0
HYSTERESIS_C = 1.0          # a limit re-arms this far below itself


class SensorMapError(Exception):
    pass


# ----------------------------------------------------------------- sensor map
class Sensor:
    __slots__ = ("name", "channel", "label", "location", "warn", "alarm")

    def __init__(self, name, channel, label="", location="", warn=None, alarm=None):
        self.name, self.channel = name, channel
        self.label = label or name
        self.location = location
        self.warn, self.alarm = warn, alarm

    def __repr__(self):
        return "Sensor(%s ch%d %r)" % (self.name, self.channel, self.label)


class SensorMap:
    """bus/node name of the temperature ELMB in config-elmbpsu.xml, the NTC circuit
    and the sensors. `path` is where it was read from (None if built in code)."""

    def __init__(self, sensors, bus="psuCtrlBus", node="tempElmb", series_ohm=1e6, vref=2.5,
                 serial="", note="", path=None):
        self.sensors, self.bus, self.node = list(sensors), bus, node
        self.series_ohm, self.vref, self.serial, self.note, self.path = series_ohm, vref, serial, note, path
        self.validate()

    def validate(self):
        if not self.sensors:
            raise SensorMapError("no <sensor> entries")
        seen_n, seen_c = {}, {}
        for s in self.sensors:
            if not NAME_RE.match(s.name):
                raise SensorMapError("sensor name %r: use letters, digits and _, starting with a letter "
                                     "(it is the OPC-UA variable name and appears in server formulas)" % s.name)
            if not 0 <= s.channel <= 63:
                raise SensorMapError("sensor %s: ADC channel %d is not 0..63" % (s.name, s.channel))
            if s.name in seen_n:
                raise SensorMapError("sensor name %s used twice" % s.name)
            if s.channel in seen_c:
                raise SensorMapError("ADC channel %d is mapped to both %s and %s"
                                     % (s.channel, seen_c[s.channel], s.name))
            if s.warn is not None and s.alarm is not None and s.alarm < s.warn:
                raise SensorMapError("sensor %s: alarm (%g) is below warn (%g)" % (s.name, s.alarm, s.warn))
            seen_n[s.name], seen_c[s.channel] = s, s.name

    def by_name(self, name):
        for s in self.sensors:
            if s.name == name:
                return s
        raise KeyError(name)

    @property
    def names(self):
        return [s.name for s in self.sensors]

    @property
    def channels(self):
        return [s.channel for s in self.sensors]


def default_sensors_path():
    base = os.environ.get("CAN_PSU_CONFIG")
    if not base:
        base = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config")
    return os.path.join(base, "temperature-sensors.xml")


def _float(el, attr, default=None):
    v = el.get(attr)
    if v is None or v.strip() == "":
        return default
    try:
        return float(v)
    except ValueError:
        raise SensorMapError("<%s %s=%r>: not a number" % (el.tag, attr, v))


def parse_sensors(text, path=None):
    try:
        root = ET.fromstring(text.encode("utf-8"))
    except ET.ParseError as exc:
        raise SensorMapError("%s is not well-formed XML: %s" % (path or "sensor map", exc))
    if root.tag != "temperatureSensors":
        raise SensorMapError("root element is <%s>, expected <temperatureSensors>" % root.tag)
    elmb = root.find("elmb")
    if elmb is None or not elmb.get("bus") or not elmb.get("node"):
        raise SensorMapError('missing <elmb bus="..." node="..."/> (names from config-elmbpsu.xml)')
    ntc = root.find("ntc")
    series = _float(ntc, "seriesOhm", 1e6) if ntc is not None else 1e6
    vref = _float(ntc, "vref", 2.5) if ntc is not None else 2.5
    sensors = []
    for el in root.findall("sensor"):
        try:
            ch = int(el.get("channel", ""), 0)
        except ValueError:
            raise SensorMapError("<sensor name=%r>: channel %r is not an integer" % (el.get("name"), el.get("channel")))
        sensors.append(Sensor(el.get("name") or "", ch, el.get("label", ""), el.get("location", ""),
                              _float(el, "warn"), _float(el, "alarm")))
    return SensorMap(sensors, elmb.get("bus"), elmb.get("node"), series, vref,
                     elmb.get("serial", ""), elmb.get("note", ""), path)


def load_sensors(path=None):
    path = path or default_sensors_path()
    try:
        with open(path) as fh:
            return parse_sensors(fh.read(), path)
    except OSError as exc:
        raise SensorMapError("cannot read sensor map %s: %s" % (path, exc))


def check_against_config(smap, config_text):
    """Problems (list of str) between the sensor map and the server config text: node
    missing, a variable missing, a variable reading another channel. Empty = consistent."""
    try:
        root = ET.fromstring(config_text.encode("utf-8"))
    except ET.ParseError as exc:
        return ["server config is not well-formed XML: %s" % exc]
    q = "{http://cern.ch/quasar/Configuration}"
    problems = []
    bus = [b for b in root.findall(q + "Bus") if b.get("name") == smap.bus]
    if not bus:
        return ["bus %r is not in the server config" % smap.bus]
    if not [n for n in bus[0].findall(q + "Node") if n.get("name") == smap.node]:
        problems.append("node %r is not on bus %r in the server config" % (smap.node, smap.bus))
    calc = {c.get("name"): c.get("value", "") for c in root.findall(q + "CalculatedVariable")}
    for s in smap.sensors:
        if s.name not in calc:
            problems.append("%s is not a calculated variable in the server config "
                            "(elmb-config apply-sensors)" % s.name)
        elif "%s.%s.TPDO3.ch%d.value" % (smap.bus, smap.node, s.channel) not in calc[s.name]:
            problems.append("%s in the server config reads another channel than ch%d"
                            % (s.name, s.channel))
    mine = set(smap.names)
    for name, val in calc.items():
        if name not in mine and "%s.%s.TPDO3" % (smap.bus, smap.node) in val:
            problems.append("server config has %s on %s.%s, not in the sensor map" % (name, smap.bus, smap.node))
    return problems


# -------------------------------------------------------------------- reading
# value in degC (None when Bad), ok, the server's SourceTimestamp (datetime or None),
# and the OPC-UA status name when the reader knows it ("Good", "BadNodeIdUnknown", ...)
Reading = namedtuple("Reading", "name value ok ts status", defaults=(None,))


class OpcUaReader:
    """Reads the sensors' calculated variables in ONE OPC-UA call (a coherent
    snapshot, one round trip). Owns its own session unless a connected asyncua
    sync Client is passed in."""

    def __init__(self, endpoint, names, client=None, ns_uri=NS_URI, timeout=5.0):
        self.endpoint, self.names, self.ns_uri, self.timeout = endpoint, list(names), ns_uri, timeout
        self.client, self._own = client, client is None
        self._nodes = None

    def connect(self):
        from asyncua.sync import Client
        from asyncua import ua
        if self.client is None:
            client = Client(url=self.endpoint, timeout=self.timeout)
            client.connect()            # on failure nothing is kept, so close() has nothing to disconnect
            self.client = client
        try:
            ns = self.client.get_namespace_index(self.ns_uri)
        except Exception:
            ns = 2
        self._nodes = [self.client.get_node(ua.NodeId(n, ns)) for n in self.names]

    def read(self):
        if self._nodes is None:
            self.connect()
        out = []
        for name, dv in zip(self.names, self.client.read_attributes(self._nodes)):
            ok = dv.StatusCode is None or dv.StatusCode.is_good()
            val = dv.Value.Value if (ok and dv.Value is not None) else None
            out.append(Reading(name, None if val is None else float(val), ok and val is not None,
                               dv.SourceTimestamp, getattr(dv.StatusCode, "name", None)))
        return out

    def close(self):
        client, self._nodes = self.client, None
        if client is not None and self._own:
            self.client = None
            try:
                client.disconnect()
            except Exception:
                pass


# -------------------------------------------------------------------- monitor
Alarm = namedtuple("Alarm", "time sensor level value limit")      # level: 'warn' | 'alarm'


class TempMonitor:
    """Background sampler. `reader` is anything with read() -> [Reading] (and optionally
    close()); TempMonitor.connect() builds the OPC-UA one. A row is logged whenever
    any sensor's source timestamp changes (a fresh TPDO3 sweep) and for each mark()."""

    def __init__(self, smap, reader, period=DEFAULT_PERIOD_S, csv_path=None, on_alarm=None,
                 stale_s=DEFAULT_STALE_S, required=False, clock=time.time):
        self.smap, self.reader, self.period = smap, reader, period
        self.csv_path, self.on_alarm, self.stale_s, self.clock = csv_path, on_alarm, stale_s, clock
        self.required = required
        self.rows = []                 # (t, event, {name: value-or-None})
        self.alarms = []
        self.errors = []               # (t, text), de-duplicated while the same
        self.tripped = threading.Event()       # an ALARM limit was crossed
        self.warned = threading.Event()        # a WARN limit was crossed
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._latest = {}
        self._last_ts = {}
        self._last_change = None
        self._level = {}               # sensor -> 'warn' | 'alarm' | None  (edge detection)
        self._t0 = self._t_last = None
        self._csv = self._writer = None
        self.connected = False

    # -- construction -------------------------------------------------------
    @classmethod
    def connect(cls, endpoint=None, sensors=None, client=None, required=False, start=True, **kw):
        """Build a monitor on an OPC-UA endpoint (default: this host, port 48012) and start it.
        `sensors` is a SensorMap, a path to one, or None for config/temperature-sensors.xml.
        required=True raises if the first read fails; otherwise the failure is recorded and the
        sampler keeps retrying."""
        smap = sensors if isinstance(sensors, SensorMap) else load_sensors(sensors)
        endpoint = endpoint or "opc.tcp://%s:48012" % socket.gethostname()
        tm = cls(smap, OpcUaReader(endpoint, smap.names, client=client), required=required, **kw)
        if start:
            tm.start()
        return tm

    # -- lifecycle ------------------------------------------------------------
    def start(self):
        if self._thread is not None:
            return self
        self._t0 = self.clock()
        if self.csv_path:
            self._csv = open(self.csv_path, "w", newline="")
            self._writer = csv.writer(self._csv)
            self._writer.writerow(["time", "elapsed_s", "event"] + self.smap.names)
        if self.required:                        # fail fast, in the caller's thread
            try:
                self._sample()
            except Exception as exc:
                self.stop()
                raise RuntimeError("temperature monitor: first read failed: %s: %s" % (type(exc).__name__, exc))
        self._thread = threading.Thread(target=self._run, name="TempMonitor", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.period + 10)
            self._thread = None
        close = getattr(self.reader, "close", None)
        if close:
            close()
        if self._csv:
            self._csv.close()
            self._csv = self._writer = None
        self.connected = False

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
        return False

    def _run(self):
        while not self._stop.is_set():
            try:
                self._sample()
            except Exception as exc:
                self._error("%s: %s" % (type(exc).__name__, exc))
                self.connected = False
                close = getattr(self.reader, "close", None)
                if close:
                    close()                      # reconnect on the next pass
            self._stop.wait(self.period)

    # -- sampling -------------------------------------------------------------
    def _error(self, text):
        with self._lock:
            # de-duplicate against the last few: several sensors failing alike alternate, so
            # comparing with the last one only would log every pass (and grow without bound)
            recent = [x for _, x in self.errors[-(len(self.smap.sensors) + 1):]]
            if text not in recent:
                self.errors.append((self.clock(), text))

    def read_once(self):
        """Take one sample now (also used by the thread). Returns [Reading]."""
        return self._sample()

    def _sample(self):
        readings = self.reader.read()
        now = self.clock()
        self.connected = True
        with self._lock:
            self._t_last = now
            fresh = False
            for r in readings:
                self._latest[r.name] = r
                if r.ts != self._last_ts.get(r.name):
                    fresh = True
                    self._last_ts[r.name] = r.ts
                if not r.ok:
                    if r.status == "BadNodeIdUnknown":
                        self._error("%s: not in the OPC-UA server's address space - the server was not "
                                    "restarted after the sensors were renamed (elmb-config apply-sensors "
                                    "-> elmbpsu-server restart)" % r.name)
                    else:
                        self._error("%s: Bad%s (no valid ADC reading)"
                                    % (r.name, " (%s)" % r.status if r.status else ""))
            if fresh:
                self._last_change = now
                self._append(now, "", {r.name: r.value for r in readings})
                for r in readings:
                    self._limits(now, r)
            elif self._last_change is not None and now - self._last_change > self.stale_s:
                self._error("no new data for more than %.0f s (is the ELMB OPERATIONAL and SYNC running?)"
                            % self.stale_s)
            if self._last_change is None:
                self._last_change = now
        return readings

    def _append(self, t, event, values):
        self.rows.append((t, event, values))
        if self._writer:
            self._writer.writerow([dt.datetime.fromtimestamp(t).isoformat(timespec="milliseconds"),
                                   "%.1f" % (t - self._t0), event]
                                  + ["" if values.get(n) is None else "%.3f" % values[n] for n in self.smap.names])
            self._csv.flush()

    def _limits(self, now, r):
        s = self.smap.by_name(r.name)
        if r.value is None:
            return
        prev = self._level.get(r.name)
        level = None
        if s.alarm is not None and r.value >= s.alarm - (HYSTERESIS_C if prev == "alarm" else 0):
            level = "alarm"
        elif s.warn is not None and r.value >= s.warn - (HYSTERESIS_C if prev in ("warn", "alarm") else 0):
            level = "warn"
        self._level[r.name] = level
        rank = {None: 0, "warn": 1, "alarm": 2}
        if rank[level] > rank[prev]:
            ev = Alarm(now, r.name, level, r.value, s.alarm if level == "alarm" else s.warn)
            self.alarms.append(ev)
            (self.tripped if level == "alarm" else self.warned).set()
            self._append(now, "%s %s %.1f >= %g" % (level.upper(), r.name, r.value, ev.limit), {})
            if self.on_alarm:
                try:
                    self.on_alarm(ev)
                except Exception as exc:
                    self._error("on_alarm callback raised %s: %s" % (type(exc).__name__, exc))

    # -- for the test ---------------------------------------------------------
    def mark(self, text):
        """Put a labelled row in the log ("branch 3 ON") - correlate temperature with test steps."""
        with self._lock:
            now = self.clock()
            self._append(now, text, {n: (self._latest[n].value if n in self._latest else None)
                                     for n in self.smap.names})

    def latest(self):
        """{name: Reading} of the last successful read."""
        with self._lock:
            return dict(self._latest)

    def wait_first(self, timeout=30.0):
        """Block until the first reading arrived (the thread's first pass). True if it did."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            with self._lock:
                if self._latest:
                    return True
            time.sleep(0.1)
        return False

    def stats(self):
        """{name: dict(n, min, max, mean, first, last, rise)} over the logged data rows
        (marks and alarms carry no new data and are skipped)."""
        out = {}
        with self._lock:
            rows = [v for (_, ev, v) in self.rows if v and not ev]
        for s in self.smap.sensors:
            xs = [v[s.name] for v in rows if v.get(s.name) is not None]
            if xs:
                out[s.name] = dict(n=len(xs), min=min(xs), max=max(xs), mean=sum(xs) / len(xs),
                                   first=xs[0], last=xs[-1], rise=xs[-1] - xs[0])
            else:
                out[s.name] = dict(n=0, min=None, max=None, mean=None, first=None, last=None, rise=None)
        return out

    def summary_text(self):
        st = self.stats()
        lines = ["temperatures over %.0f s (%d samples)" %
                 ((self._t_last - self._t0) if self._t_last and self._t0 else 0,
                  max(d["n"] for d in st.values())),
                 "  %-9s %-24s %7s %7s %7s %7s %7s" % ("sensor", "label", "first", "last", "min", "max", "rise")]
        for s in self.smap.sensors:
            d = st[s.name]
            if d["n"] == 0:
                lines.append("  %-9s %-24s   no valid reading" % (s.name, s.label[:24]))
            else:
                lines.append("  %-9s %-24s %7.2f %7.2f %7.2f %7.2f %+7.2f"
                             % (s.name, s.label[:24], d["first"], d["last"], d["min"], d["max"], d["rise"]))
        for a in self.alarms:
            lines.append("  %s %s: %.1f degC >= %g degC" % (a.level.upper(), a.sensor, a.value, a.limit))
        if self.errors:
            lines.append("  problems: " + "; ".join(e[1] for e in self.errors[:3])
                         + (" (+%d more)" % (len(self.errors) - 3) if len(self.errors) > 3 else ""))
        return "\n".join(lines)

    def to_dict(self):
        """JSON-friendly record for a test report."""
        return {
            "sensors": [{"name": s.name, "channel": s.channel, "label": s.label, "location": s.location,
                         "warn": s.warn, "alarm": s.alarm} for s in self.smap.sensors],
            "stats": self.stats(),
            "alarms": [a._asdict() for a in self.alarms],
            "errors": [{"time": t, "text": x} for t, x in self.errors],
            "marks": [{"time": t, "event": ev} for t, ev, _ in self.rows if ev],
            "samples": len([1 for _, ev, v in self.rows if v and not ev]),
        }


# ------------------------------------------------------------------------ CLI
def _fmt(v):
    return "   --  " if v is None else "%6.2f " % v


def cmd_sensors(args, smap):
    print("sensor map %s" % smap.path)
    print("ELMB  bus %s  node %s%s   NTC: %g ohm series, Vref %g V"
          % (smap.bus, smap.node, ("  serial " + smap.serial) if smap.serial else "", smap.series_ohm, smap.vref))
    print("  %-9s %-3s %-24s %-24s %5s %5s" % ("name", "ch", "label", "location", "warn", "alarm"))
    for s in smap.sensors:
        print("  %-9s %-3d %-24s %-24s %5s %5s" % (s.name, s.channel, s.label[:24], s.location[:24],
                                                  "-" if s.warn is None else "%g" % s.warn,
                                                  "-" if s.alarm is None else "%g" % s.alarm))
    cfg = args.config
    if cfg and os.path.exists(cfg):
        with open(cfg) as fh:
            problems = check_against_config(smap, fh.read())
        print("server config %s: %s" % (cfg, "consistent" if not problems else "DOES NOT MATCH the map"))
        for p in problems:
            print("  PROBLEM: " + p)
        return 1 if problems else 0
    return 0


def cmd_read(args, smap):
    reader = OpcUaReader(args.endpoint, smap.names)
    try:
        readings = reader.read()
    finally:
        reader.close()
    bad = 0
    print("%-9s %-24s %8s  %s" % ("sensor", "label", "degC", "status"))
    for r in readings:
        s = smap.by_name(r.name)
        status = "Good" if r.ok else "BAD"
        if r.ok and s.alarm is not None and r.value >= s.alarm:
            status = "ALARM >= %g" % s.alarm
        elif r.ok and s.warn is not None and r.value >= s.warn:
            status = "warn >= %g" % s.warn
        bad += status not in ("Good",) and not status.startswith("warn")
        print("%-9s %-24s %s  %s%s" % (r.name, s.label[:24], _fmt(r.value), status,
                                       "   " + r.ts.astimezone().strftime("%H:%M:%S") if r.ts else ""))
    return 1 if bad else 0


def cmd_log(args, smap):
    def show(ev):
        print("%s %s: %.1f degC >= %g" % (ev.level.upper(), ev.sensor, ev.value, ev.limit), flush=True)

    tm = TempMonitor.connect(args.endpoint, smap, period=args.period, csv_path=args.csv, on_alarm=show)
    print("logging %s every %g s%s (Ctrl-C to stop)" % (", ".join(smap.names), args.period,
                                                     " -> " + args.csv if args.csv else ""))
    print("%-8s " % "time" + " ".join("%7s" % n for n in smap.names))
    end = time.monotonic() + args.duration if args.duration else None
    shown = 0
    try:
        while end is None or time.monotonic() < end:
            time.sleep(0.5)
            with tm._lock:
                new = [r for r in tm.rows[shown:] if r[2] and not r[1]]
                shown = len(tm.rows)
            for t, _, v in new:
                print("%-8s " % time.strftime("%H:%M:%S", time.localtime(t))
                      + " ".join("%7s" % ("--" if v.get(n) is None else "%.2f" % v[n]) for n in smap.names),
                      flush=True)
            if tm.errors and not tm.connected and args.fail_after and \
                    time.time() - tm.errors[0][0] > args.fail_after:
                break
    except KeyboardInterrupt:
        pass
    finally:
        tm.stop()
    print(tm.summary_text())
    return 1 if tm.tripped.is_set() or (not tm.rows and tm.errors) else 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="elmbpsu-temp", description="Read the temperature ELMB through the OPC-UA server.",
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    p.add_argument("--sensors", default=None, help="sensor map (default $CAN_PSU_CONFIG/temperature-sensors.xml)")
    p.add_argument("--endpoint", default="opc.tcp://%s:48012" % socket.gethostname())
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sensors", help="list the map and check it against the server config")
    s.add_argument("--config", default=os.path.join(os.path.dirname(default_sensors_path()), "config-elmbpsu.xml"))
    sub.add_parser("read", help="one reading of every sensor; exit 1 if any is Bad or past its alarm limit")
    s = sub.add_parser("log", help="sample until Ctrl-C / --duration, optionally to CSV")
    s.add_argument("--period", type=float, default=DEFAULT_PERIOD_S)
    s.add_argument("--duration", type=float, default=0, help="seconds (0 = until Ctrl-C)")
    s.add_argument("--csv", default=None)
    s.add_argument("--fail-after", type=float, default=60.0,
                   help="give up when the server has been unreachable this long (0 = never)")
    args = p.parse_args(argv)
    try:
        smap = load_sensors(args.sensors)
        return {"sensors": cmd_sensors, "read": cmd_read, "log": cmd_log}[args.cmd](args, smap)
    except SensorMapError as exc:
        sys.exit("error: %s" % exc)
    except ImportError as exc:
        sys.exit("error: %s (activate the venv: source .venv/bin/activate)" % exc)
    except Exception as exc:
        sys.exit("error: %s: %s\n       is the server running? (elmbpsu-server status)" % (type(exc).__name__, exc))


if __name__ == "__main__":
    sys.exit(main())
